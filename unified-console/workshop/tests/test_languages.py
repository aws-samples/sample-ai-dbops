"""The English workshop (pages/en) is the Korean workshop (pages) chapter by chapter, block by block.

build.py renders both and links them. The English text is read next to the console in English, so it must follow the
Korean source exactly in structure: when a Korean chapter gets a new step, a new screenshot or a new table row, the
English chapter needs the same, and this test says where they differ.
"""
from pathlib import Path
import re
import unittest

WORKSHOP = Path(__file__).resolve().parents[1]
KOREAN, ENGLISH = WORKSHOP / "pages", WORKSHOP / "pages" / "en"
HANGUL = re.compile(r"[ㄱ-ㆎ가-힣]")


def shape(text):
    """The kind of every line: heading level, image, table row, list item, quote, code, paragraph, blank."""
    kinds, code = [], False
    for line in text.split("\n"):
        if line.startswith("```"):
            code = not code
            kinds.append("fence")
        elif code:
            kinds.append("code")
        elif not line.strip():
            kinds.append("blank")
        elif re.match(r"#{1,6} ", line):
            kinds.append("h%d" % len(line.split(" ")[0]))
        elif line.startswith("!["):
            kinds.append("image")
        elif line.startswith("|"):
            kinds.append("row:%d" % line.count("|"))
        elif re.match(r"\s*\d+\. ", line):
            kinds.append("step")
        elif re.match(r"\s*[-*] ", line):
            kinds.append("bullet")
        elif line.startswith(">"):
            kinds.append("quote")
        else:
            kinds.append("text")
    return kinds


class WorkshopLanguages(unittest.TestCase):
    def pairs(self):
        korean = sorted(KOREAN.glob("*.md"))
        self.assertEqual([p.name for p in korean], [p.name for p in sorted(ENGLISH.glob("*.md"))])
        self.assertGreaterEqual(len(korean), 9)
        return [(p, ENGLISH / p.name) for p in korean]

    def test_every_chapter_has_the_same_blocks_in_both_languages(self):
        for korean, english in self.pairs():
            ko, en = shape(korean.read_text(encoding="utf-8")), shape(english.read_text(encoding="utf-8"))
            differ = next((i + 1 for i, (a, b) in enumerate(zip(ko, en)) if a != b), None)
            self.assertIsNone(differ, f"{korean.name}: line {differ} is {ko[differ - 1] if differ else ''} in Korean "
                                      f"and {en[differ - 1] if differ else ''} in English")
            self.assertEqual(len(ko), len(en), korean.name)

    def test_headings_keep_their_numbers_and_screenshots_and_places_are_the_same(self):
        for korean, english in self.pairs():
            ko, en = korean.read_text(encoding="utf-8"), english.read_text(encoding="utf-8")
            number = r"^#{1,6} (\d+(?:-\d+)?)\."
            self.assertEqual(re.findall(number, ko, re.M), re.findall(number, en, re.M), korean.name)
            image = r"!\[[^\]]*\]\(([^)]+)\)"
            self.assertEqual(re.findall(image, ko), re.findall(image, en), korean.name)
            self.assertEqual(sorted(re.findall(r"\{\{\w+\}\}", ko)), sorted(re.findall(r"\{\{\w+\}\}", en)), korean.name)

    def test_the_english_chapters_have_no_korean(self):
        for _, english in self.pairs():
            left = [(i + 1, line[:80]) for i, line in enumerate(english.read_text(encoding="utf-8").split("\n")) if HANGUL.search(line)]
            self.assertEqual(left, [], english.name)


if __name__ == "__main__":
    unittest.main()
