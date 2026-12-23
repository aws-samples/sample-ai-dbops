"""Dropdowns rendered inside table cells must escape the cell.

Cloudscape Table body cells clip their content (overflow: hidden). A Select, Multiselect,
ButtonDropdown, Autosuggest or date picker placed in a cell without ``expandToViewport`` opens
with only the few pixels left inside the cell, so its options cannot be seen or picked (the
central "수집 스크립트 배치" page showed this for the 초/분/시간 batch choice). With
``expandToViewport`` the dropdown renders in a portal above the table.

The web sources have no browser test here, so this scans the JSX: every dropdown found inside a
``cell:`` renderer of a column definition must pass ``expandToViewport``.
"""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[2]
WEB_ROOTS = ("central-console/peer-web/src", "ai-agent/console/web/src", "installer/console/web/src")
DROPDOWN = re.compile(r"<(Select|Multiselect|ButtonDropdown|Autosuggest|DatePicker|DateRangePicker)\b")
OPEN, CLOSE = "([{", ")]}"


def _tag_attributes(text, start):
    """Text of the opening tag that starts at ``start`` (braces balanced, ends at '>' outside braces)."""
    depth, i = 0, start + 1
    while i < len(text):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        elif ch == ">" and depth == 0 and text[i - 1] != "=":
            return text[start:i + 1]
        i += 1
    return text[start:]


def _inside_cell(text, tag_start):
    """True when the tag sits inside the expression of the nearest preceding ``cell:`` property."""
    cell = text.rfind("cell:", 0, tag_start)
    if cell < 0:
        return False
    depth = 0
    for ch in text[cell + len("cell:"):tag_start]:
        if ch in OPEN:
            depth += 1
        elif ch in CLOSE:
            depth -= 1
            if depth < 0:
                return False
        elif ch == "," and depth == 0:
            return False
    return True


def cell_dropdowns(text):
    for match in DROPDOWN.finditer(text):
        if _inside_cell(text, match.start()):
            yield match.group(1), text.count("\n", 0, match.start()) + 1, _tag_attributes(text, match.start())


class TableCellDropdowns(unittest.TestCase):
    def sources(self):
        for web in WEB_ROOTS:
            base = ROOT / web
            if base.is_dir():
                yield from sorted(p for p in base.rglob("*.jsx") if "node_modules" not in p.parts)

    def test_every_dropdown_in_a_table_cell_expands_to_viewport(self):
        missing, found = [], 0
        for path in self.sources():
            for name, line, tag in cell_dropdowns(path.read_text(encoding="utf-8")):
                found += 1
                if not re.search(r"\bexpandToViewport\b(?!\s*=\s*\{\s*false\s*\})", tag):
                    missing.append("%s:%d <%s>" % (path.relative_to(ROOT).as_posix(), line, name))
        self.assertGreater(found, 0, "scanner found no dropdown inside a table cell; the scan is broken")
        self.assertEqual(missing, [], "dropdowns inside table cells must set expandToViewport")

    def test_batch_tier_select_is_scanned_and_expands(self):
        text = (ROOT / "central-console/peer-web/src/pages/Settings.jsx").read_text(encoding="utf-8")
        tiers = [tag for name, _, tag in cell_dropdowns(text) if name == "Select" and "배치 주기" in tag]
        self.assertEqual(len(tiers), 1, "the 배치 주기 Select of the script batch table must be found in a cell")
        self.assertIn("expandToViewport", tiers[0])

    def test_scanner_tells_cells_from_form_fields(self):
        sample = ('columnDefinitions={[{id:"a",header:"A",cell:r=><Select options={o}/>},'
                  '{id:"b",header:"B",cell:r=>r.x}]} filter={<Select options={o}/>}'
                  '\n<FormField label="x"><Select options={o}/></FormField>'
                  '\n{ id: "c", cell: (w) => {\n const v = 1;\n return <Select options={o} expandToViewport />;\n} },')
        hits = [(name, line, "expandToViewport" in tag) for name, line, tag in cell_dropdowns(sample)]
        self.assertEqual(hits, [("Select", 1, False), ("Select", 5, True)])


if __name__ == "__main__":
    unittest.main()
