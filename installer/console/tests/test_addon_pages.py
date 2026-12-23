"""The web console lists add-ons twice (pages and menu) from web/src/install-state.js: it must match the server catalog."""
import re
from pathlib import Path
import unittest

from test_console import server  # noqa: F401  (puts lib/ on the path the same way the other tests do)
import addons

SOURCE = Path(__file__).resolve().parents[1] / "web" / "src" / "install-state.js"


class AddonPagesTests(unittest.TestCase):
    def test_pages_match_catalog_ids_names_and_order(self):
        text = SOURCE.read_text(encoding="utf-8")
        block = text[text.index("export const ADDON_PAGES = ["):]
        block = block[:block.index("];")]
        # the names are the Korean source text, wrapped for the English screen: name: t("…")
        pages = re.findall(r'\{ id: "([^"]+)", name: t\("([^"]+)"\) \}', block)
        self.assertEqual(pages, [(a["id"], a["name"]) for a in addons.CATALOG])


if __name__ == "__main__":
    unittest.main()
