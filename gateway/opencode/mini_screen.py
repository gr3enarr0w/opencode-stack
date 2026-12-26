"""Small screen replay for synthetic Mini PTY fixtures (not a full emulator)."""
import codecs
import re
import unicodedata

ROWS, COLUMNS = 36, 120
SYNC_START, SYNC_END = "\x1b[?2026h", "\x1b[?2026l"
TERMINAL_TOKEN = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\].*?(?:\x07|\x1b\\)|"
    r"\x1b[P^_].*?\x1b\\|\x1b[ -/]*(?![P\[\]^_])[0-~]|[^\x1b]", re.S
)


class MiniScreen:
    """Replay Mini's cursor-addressed PTY updates without consulting UI traces."""

    def __init__(self):
        self.decode = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.pending = ""
        self.sync = False
        self.wrap = True
        self.row = self.column = 0
        self.top, self.bottom = 0, ROWS - 1
        self.lines = [self.blank() for _ in range(ROWS)]

    @staticmethod
    def blank():
        return [" "] * COLUMNS

    def contains(self, marker):
        return any(marker in "".join(line) for line in self.lines)

    @property
    def ready(self):
        return not self.sync and not self.pending and not self.decode.getstate()[0]

    def scroll_up(self, count):
        count = min(count, self.bottom - self.top + 1)
        self.lines[self.top:self.bottom + 1] = (
            self.lines[self.top + count:self.bottom + 1] + [self.blank() for _ in range(count)]
        )

    def newline(self):
        if self.row == self.bottom:
            self.scroll_up(1)
        else:
            self.row = min(ROWS - 1, self.row + 1)

    def csi(self, token):
        params, command = token[2:-1], token[-1]
        if any(c not in "0123456789;" for c in params):
            return
        first, *rest = [int(n or "0") for n in params.split(";")]
        step = first or 1
        if command in "Hf":
            self.row = min(ROWS, step) - 1
            self.column = min(COLUMNS, (rest[0] if rest else 0) or 1) - 1
        elif command == "G":
            self.column = min(COLUMNS, step) - 1
        elif command == "d":
            self.row = min(ROWS, step) - 1
        elif command == "A":
            self.row = max(0, self.row - step)
        elif command == "B":
            self.row = min(ROWS - 1, self.row + step)
        elif command == "C":
            self.column = min(COLUMNS - 1, self.column + step)
        elif command == "D":
            self.column = max(0, self.column - step)
        elif command in "JK" and first in (0, 1, 2):
            start = self.column if first == 0 else 0
            stop = min(COLUMNS, self.column + 1) if first == 1 else COLUMNS
            self.lines[self.row][start:stop] = [" "] * (stop - start)
            if command == "J":
                for row in range(self.row + 1 if first == 0 else 0,
                                 self.row if first == 1 else ROWS):
                    self.lines[row] = self.blank()
        elif command == "X":
            count = min(step, COLUMNS - self.column)
            self.lines[self.row][self.column:self.column + count] = [" "] * count
        elif command == "r":
            bottom = (rest[0] if rest else 0) or ROWS
            if step < bottom <= ROWS:
                self.top, self.bottom = step - 1, bottom - 1
                self.row = self.column = 0
        elif command == "S":
            self.scroll_up(step)

    def feed(self, chunk, marker=None):
        data = self.pending + self.decode.decode(chunk)
        offset = 0
        painted = False
        while match := TERMINAL_TOKEN.match(data, offset):
            token = match[0]
            offset = match.end()
            if token == SYNC_START:
                # Save visible output preceding a buffered redraw in this read.
                painted |= bool(marker and not self.sync and self.contains(marker))
                self.sync = True
            elif token == SYNC_END:
                self.sync = False
                painted |= bool(marker and self.contains(marker))
            elif token in ("\x1b[?7h", "\x1b[?7l"):
                self.wrap = token.endswith("h")
            elif token.startswith("\x1b["):
                if marker and not self.sync and token[-1] in "JKSX":
                    painted |= self.contains(marker)
                self.csi(token)
            elif token == "\r":
                self.column = 0
            elif token == "\n":
                if marker and not self.sync and self.row == self.bottom:
                    painted |= self.contains(marker)
                self.newline()
            elif token == "\b":
                self.column = max(0, self.column - 1)
            elif token == "\t":
                self.column = min(COLUMNS - 1, (self.column // 8 + 1) * 8)
            elif len(token) == 1 and token.isprintable() and not unicodedata.combining(token):
                width = 2 if unicodedata.east_asian_width(token) in "WF" else 1
                if self.column + width > COLUMNS:
                    if self.wrap:
                        if marker and not self.sync and self.row == self.bottom:
                            painted |= self.contains(marker)
                        self.column = 0
                        self.newline()
                    else:
                        self.column = COLUMNS - width
                self.lines[self.row][self.column:self.column + width] = [token] + [" "] * (width - 1)
                self.column += width
        self.pending = data[offset:]
        return painted or bool(marker and not self.sync and self.contains(marker))
