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
DOCS = (
    "README.md",
    "docs/how-to.md",
    "gateway/CHECKLIST.md",
    INSTALL_GUIDE,
    "docs/reference/verification.md",
)
SAFE_PREVIEWS = (
    ("python3", "gateway/setup_mac.py"),
    ("python3", "gateway/preview_install.py", "--home", "$HOME"),
)
INLINE_LINK = re.compile(r"\[[^\]\n]+\]\((?:<([^>\n]+)>|([^\s)]+))(?:[ \t]+[^)\n]*)?\)")
ISSUE_LINK = re.compile(r"(?:\.\./)+issues/[0-9]+")


def relative_file_links(markdown):
    """Yield file paths from the inline links used in these docs, not heading IDs."""
    for angle, bare in INLINE_LINK.findall(markdown):
        url = urlsplit(angle or bare)
        path = unquote(url.path)
        # GitHub issue links are relative to the rendered page, not the checkout.
        if url.scheme or url.netloc or not path or path.startswith("/"):
            continue
        if ISSUE_LINK.fullmatch(path):
            continue
        yield path


class DocsLinksTest(unittest.TestCase):
    def test_relative_links_point_to_files(self):
        for name in DOCS:
            doc = ROOT / name
            for target in relative_file_links(doc.read_text(encoding="utf-8")):
                with self.subTest(document=name, target=target):
                    self.assertTrue((doc.parent / target).is_file(), f"{name}: missing file {target}")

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
