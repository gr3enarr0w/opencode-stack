import json
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parents[1]
INSTALL_GUIDE = "docs/how-to/set-up-a-new-mac.md"
EXCLUDED_PARTS = {".git", ".venv", "node_modules", "runtime"}
VENDORED_SKILLS = ("gateway", "opencode", "upstream-skills")
SAFE_PREVIEWS = (
    ("python3", "gateway/setup_mac.py"),
    ("python3", "gateway/preview_install.py", "--home", "$HOME"),
)
INLINE_LINK = re.compile(r"\[[^\]\n]+\]\((?:<([^>\n]+)>|([^\s)]+))(?:[ \t]+[^)\n]*)?\)")
ISSUE_LINK = re.compile(r"(?:\.\./)+issues/[0-9]+")
ATX_HEADING = re.compile(r"^#{1,6}[ \t]+(.+?)[ \t]*#*[ \t]*$")
FENCE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
PERSONAL_PATH = re.compile(r"/Users/[A-Za-z0-9._-]+")
HARDCODED_ACCOUNT = re.compile(r"\bfor account `[^`]+`")


def documentation_files():
    files = []
    for path in sorted(ROOT.rglob("*.md")):
        relative = path.relative_to(ROOT)
        if any(part in EXCLUDED_PARTS for part in relative.parts):
            continue
        if relative.parts[:3] == VENDORED_SKILLS:
            continue
        files.append(path)
    return tuple(files)


def relative_links(markdown):
    """Yield local relative links as (path, fragment), skipping URLs and issue links."""
    for angle, bare in INLINE_LINK.findall(markdown):
        url = urlsplit(angle or bare)
        path = unquote(url.path)
        if url.scheme or url.netloc or path.startswith("/"):
            continue
        if path and ISSUE_LINK.fullmatch(path):
            continue
        yield path, unquote(url.fragment)


def relative_file_links(markdown):
    """Yield file paths from the inline links used in these docs, not heading IDs."""
    for path, _ in relative_links(markdown):
        if path:
            yield path


def targets_local_runtime(doc, target):
    try:
        relative = (doc.parent / target).resolve().relative_to(ROOT)
    except ValueError:
        return False
    return "runtime" in relative.parts


def heading_anchors(markdown):
    """Return GitHub-style heading anchors, including duplicate suffixes."""
    anchors = set()
    counts = {}
    fence = None
    for line in markdown.splitlines():
        marker = FENCE.match(line)
        if marker:
            current = marker.group(1)[0]
            if fence is None:
                fence = current
            elif fence == current:
                fence = None
            continue
        if fence is not None:
            continue
        match = ATX_HEADING.match(line)
        if not match:
            continue
        text = match.group(1)
        text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
        text = re.sub(r"<[^>]+>", "", text)
        text = text.replace("`", "")
        slug = re.sub(r"[^\w\s-]", "", text.lower())
        slug = re.sub(r"\s+", "-", slug.strip())
        if not slug:
            continue
        count = counts.get(slug, 0)
        anchors.add(slug if count == 0 else f"{slug}-{count}")
        counts[slug] = count + 1
    return anchors


class DocsLinksTest(unittest.TestCase):
    def test_relative_links_point_to_existing_paths(self):
        for doc in documentation_files():
            name = doc.relative_to(ROOT).as_posix()
            for target in relative_file_links(doc.read_text(encoding="utf-8")):
                if targets_local_runtime(doc, target):
                    continue
                with self.subTest(document=name, target=target):
                    self.assertTrue(
                        (doc.parent / target).exists(),
                        f"{name}: missing path {target}",
                    )

    def test_markdown_anchors_point_to_headings(self):
        anchors = {}
        for doc in documentation_files():
            name = doc.relative_to(ROOT).as_posix()
            for target, fragment in relative_links(doc.read_text(encoding="utf-8")):
                if not fragment:
                    continue
                if target:
                    if targets_local_runtime(doc, target):
                        continue
                    target_path = (doc.parent / target).resolve()
                    if target_path.suffix.lower() != ".md" or not target_path.is_file():
                        continue
                else:
                    target_path = doc
                with self.subTest(document=name, target=target or name, anchor=fragment):
                    if target_path not in anchors:
                        anchors[target_path] = heading_anchors(
                            target_path.read_text(encoding="utf-8")
                        )
                    self.assertIn(fragment.lower(), anchors[target_path])

    def test_documentation_avoids_personal_paths_and_accounts(self):
        for doc in documentation_files():
            name = doc.relative_to(ROOT).as_posix()
            text = doc.read_text(encoding="utf-8")
            for pattern in (PERSONAL_PATH, HARDCODED_ACCOUNT):
                with self.subTest(document=name, pattern=pattern.pattern):
                    self.assertIsNone(
                        pattern.search(text),
                        f"{name} contains a personal path or hardcoded account example",
                    )

    def test_relative_file_links_ignore_anchors_and_urls(self):
        markdown = """
[guide](../docs/guide.md#setup) [data](catalog.json?raw=1)
[encoded](<with%20spaces.md#test>) [heading](#setup)
[external](https://example.com/guide.md#setup) [email](mailto:docs@example.com)
[external without scheme](//example.com/guide.md) [site path](/owner/repo)
[issue](../../../issues/13)
"""
        self.assertEqual(
            list(relative_file_links(markdown)),
            ["../docs/guide.md", "catalog.json", "with spaces.md"],
        )

    def test_documented_install_previews_leave_home_untouched(self):
        guide = (ROOT / INSTALL_GUIDE).read_text(encoding="utf-8")
        blocks = re.findall(r"^```sh\n(.*?)\n```$", guide, re.MULTILINE | re.DOTALL)
        # Match only the allowlisted single-line examples, never run a shell block.
        commands = [tuple(shlex.split(block)) for block in blocks if "\n" not in block]
        for expected in SAFE_PREVIEWS:
            with self.subTest(command=expected):
                matches = [command for command in commands if command == expected]
                self.assertEqual(len(matches), 1, "safe preview example missing or duplicated")
                with tempfile.TemporaryDirectory() as directory:
                    home = Path(directory).resolve()
                    marker = home / "unrelated.txt"
                    marker.write_bytes(b"leave untouched\n")
                    command = [str(home) if arg == "$HOME" else arg for arg in matches[0][1:]]
                    result = subprocess.run(
                        [sys.executable, "-B", *command],
                        cwd=ROOT,
                        env={"HOME": str(home)},
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertTrue(result.stdout.strip(), "preview did not report anything")
                    if expected[1] == "gateway/setup_mac.py":
                        self.assertIsInstance(json.loads(result.stdout), dict)
                    self.assertEqual(list(home.iterdir()), [marker])
                    self.assertEqual(marker.read_bytes(), b"leave untouched\n")
