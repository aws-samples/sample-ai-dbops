// A dropdown placed in a table cell is cut off by the table's scroll area unless it opens in the viewport.
// (Found live: the "배치 주기" list on the 수집 스크립트 screen showed only a thin line under the button, so the
// options could not be seen or picked with the mouse.) Every dropdown-type control inside a table's column
// definitions must set expandToViewport. This walks the sources of all three web modules in the unified bundle.
import assert from "node:assert/strict";
import fs from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const require = createRequire(import.meta.url);
const parser = require("@babel/parser");
const traverse = require("@babel/traverse").default;

const here = path.dirname(fileURLToPath(import.meta.url));
const repo = path.resolve(here, "../../../..");
const ROOTS = ["ai-agent/console/web/src", "installer/console/web/src", "central-console/peer-web/src"];
// Cloudscape components that render a floating list or panel anchored to their trigger.
const DROPDOWNS = new Set(["Select", "Multiselect", "Autosuggest", "ButtonDropdown", "DatePicker", "DateRangePicker", "PropertyFilter"]);

function sources(dir) {
  return fs.readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) return entry.name === "node_modules" ? [] : sources(full);
    return /\.jsx$/.test(entry.name) ? [full] : [];
  });
}

// Dropdown elements found under a JSX attribute named columnDefinitions: [{file, line, name, expands}]
export function dropdownsInTables(file, code) {
  const ast = parser.parse(code, { sourceType: "module", plugins: ["jsx"] });
  const found = [];
  traverse(ast, {
    JSXAttribute(attribute) {
      if (attribute.node.name.name !== "columnDefinitions") return;
      attribute.traverse({
        JSXOpeningElement(element) {
          const name = element.node.name.name;
          if (!DROPDOWNS.has(name)) return;
          const expands = element.node.attributes.some((a) => a.type === "JSXAttribute" && a.name.name === "expandToViewport"
            && !(a.value && a.value.type === "JSXExpressionContainer" && a.value.expression.type === "BooleanLiteral" && a.value.expression.value === false));
          found.push({ file: path.relative(repo, file), line: element.node.loc.start.line, name, expands });
        },
      });
    },
  });
  return found;
}

test("a dropdown inside a table opens in the viewport, not inside the table's clipped area", () => {
  const all = ROOTS.flatMap((root) => sources(path.join(repo, root)).flatMap((file) => dropdownsInTables(file, fs.readFileSync(file, "utf8"))));
  // the two known ones: 수집 스크립트의 배치 주기, 앱 등록의 언어 선택
  assert.ok(all.some((d) => d.file.endsWith("central-console/peer-web/src/pages/Settings.jsx")), "the 배치 주기 select was not found");
  assert.ok(all.some((d) => d.file.endsWith("installer/console/web/src/pages/Apps.jsx")), "the 앱 등록 language select was not found");
  assert.deepEqual(all.filter((d) => !d.expands).map((d) => `${d.file}:${d.line} <${d.name}>`), []);
});

test("the scan sees a dropdown without expandToViewport and accepts one that has it", () => {
  const code = (attrs) => `const t = <Table columnDefinitions={[{ id: "a", cell: (r) => <Select ${attrs} options={o} /> }]} />;`;
  assert.deepEqual(dropdownsInTables(path.join(repo, "x.jsx"), code("")).map((d) => d.expands), [false]);
  assert.deepEqual(dropdownsInTables(path.join(repo, "x.jsx"), code("expandToViewport")).map((d) => d.expands), [true]);
  assert.deepEqual(dropdownsInTables(path.join(repo, "x.jsx"), code("expandToViewport={false}")).map((d) => d.expands), [false]);
  // a dropdown outside a table is not this test's business
  assert.deepEqual(dropdownsInTables(path.join(repo, "x.jsx"), "const f = <FormField><Select options={o} /></FormField>;"), []);
});
