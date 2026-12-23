"""The diagnosis · action catalog has an English text for every line its screen shows.

The catalog (data/diagnostic_action_catalog.json) is written in Korean. On the English screen the catalog page loads
peer-web/src/i18n-catalog-en.js and shows each Korean line in English (i18n-display.js). The entries are the lines of
the fields the page shows; a new or changed catalog line needs its English there, or it stays Korean on that screen.
"""
import json
from pathlib import Path
import re
import unittest

CONSOLE = Path(__file__).resolve().parents[1]
ENTRY = re.compile(r'^  ("(?:[^"\\]|\\.)*"): ("(?:[^"\\]|\\.)*"),$', re.M)
HANGUL = re.compile(r"[ㄱ-ㆎ가-힣]")
#: the fields pages/ActivityPolicies.jsx shows (the raw "실행 경로 근거와 실행 제한 원문" block is shown as it is)
FIELDS = (
    lambda item: item.get("title"), lambda item: item.get("case_title"), lambda item: item.get("action"),
    lambda item: (item.get("support") or {}).get("display_label_ko"),
    lambda item: item.get("reason"), lambda item: item.get("limitations"),
    lambda item: (item.get("evidence") or {}).get("case_checks"), lambda item: (item.get("evidence") or {}).get("case_logs"),
    lambda item: (item.get("evidence") or {}).get("case_no_logs"),
    lambda item: item.get("revised_action"), lambda item: item.get("corrected_action"),
    lambda item: (item.get("historical_support") or {}).get("decision_conditions"),
    lambda item: (item.get("historical_support") or {}).get("decision_outcomes"),
)


def shown_lines():
    catalog = json.loads((CONSOLE / "data/diagnostic_action_catalog.json").read_text(encoding="utf-8"))
    lines = set()
    for item in catalog["items"]:
        for field in FIELDS:
            value = field(item)
            for text in value if isinstance(value, list) else [value]:
                if isinstance(text, str):
                    lines.update(line.strip() for line in text.split("\n") if HANGUL.search(line))
    return lines


class CatalogEnglish(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = (CONSOLE / "peer-web/src/i18n-catalog-en.js").read_text(encoding="utf-8")
        cls.english = {json.loads(key): json.loads(value) for key, value in ENTRY.findall(source)}
        cls.lines = shown_lines()

    def test_every_line_the_catalog_screen_shows_has_english(self):
        self.assertGreater(len(self.lines), 1500)
        self.assertEqual(sorted(self.lines - set(self.english)), [], "add the English to peer-web/src/i18n-catalog-en.js")

    def test_the_english_has_no_korean_and_no_entry_is_left_over(self):
        self.assertEqual([key for key, value in self.english.items() if HANGUL.search(value) or not value.strip()], [])
        self.assertEqual(sorted(set(self.english) - self.lines), [], "no longer in the catalog: remove from i18n-catalog-en.js")

    def test_the_page_loads_the_dictionary_only_on_the_english_catalog_screen(self):
        page = (CONSOLE / "peer-web/src/pages/ActivityPolicies.jsx").read_text(encoding="utf-8")
        self.assertIn('addDictionary(getLang(),()=>import("../i18n-catalog-en.js"))', page)
        for name in ("main.jsx", "i18n.js", "i18n-display.js"):      # not part of what every screen downloads
            self.assertNotIn("i18n-catalog-en", (CONSOLE / "peer-web/src" / name).read_text(encoding="utf-8"), name)


if __name__ == "__main__":
    unittest.main()
