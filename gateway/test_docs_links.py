import re
import unittest
from pathlib import Path
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parents[1]
DOCS = ("README.md", "docs/how-to.md", "gateway/CHECKLIST.md")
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
