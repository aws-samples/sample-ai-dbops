import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import { transformSync } from "esbuild";
import { clearFieldErrors } from "../src/field-errors.js";

const source = readFileSync(new URL("../src/pages/Wizard.jsx", import.meta.url), "utf8");
const { code } = transformSync(source, { loader: "jsx", format: "cjs" });

function wizard(draft, errors = [], api = () => { throw new Error("No API calls in render tests"); }) {
  const states = [draft, errors];
  let cursor = 0;
  const react = {
    createElement: (type, props, ...children) => ({ type, props: { ...props, children } }),
    useEffect() {},
    useMemo: (fn) => fn(),
    useState(initial) {
      const index = cursor++;
      if (!(index in states)) states[index] = typeof initial === "function" ? initial() : initial;
      return [states[index], (next) => { states[index] = typeof next === "function" ? next(states[index]) : next; }];
    },
  };
  const module = { exports: {} };
  vm.runInNewContext(code, {
    module, exports: module.exports, URLSearchParams,
    sessionStorage: { getItem: () => null, removeItem() {} },
    require(name) {
      if (name === "react") return { __esModule: true, default: react, ...react };
      if (name === "../field-errors.js") return { clearFieldErrors };
      if (name === "../api.js") return { api };
      return { __esModule: true, default: name.split("/").at(-1) };
    },
  });
  return {
    states,
    wizard() {
      cursor = 0;
      return find(module.exports.default({ notify() {} }), (node) => node.type === "wizard")[0];
    },
    render() {
      cursor = 0;
      const tree = module.exports.default({ notify() {} });
      return find(tree, (node) => node.type === "wizard")[0].props.steps[2].content;
    },
  };
}

function find(node, predicate) {
  if (Array.isArray(node)) return node.flatMap((child) => find(child, predicate));
  if (!node?.props) return [];
  return [...(predicate(node) ? [node] : []), ...find(node.props.children, predicate)];
}

const draftWith = (databases) => ({
  databases, eks: { mode: "existing", subnet_ids: [] }, network: {}, monitoring: {}, alerting: {},
});
const targetFields = (tree) => find(tree, (node) => node.props.label === "대상 DB(선택)");
const inputOf = (field) => find(field, (node) => node.type === "input")[0];

test("the target database input is shown only for SQL Server", () => {
  const databases = ["aurora-mysql", "aurora-postgresql", "sqlserver", "oracle", "redis"].map((engine) => ({ engine, endpoint: engine }));
  const fields = targetFields(wizard(draftWith(databases)).render());
  assert.equal(fields.length, 1);
  assert.equal(inputOf(fields[0]).props.value, "");
  assert.match(fields[0].props.description, /로그인 기본 DB/);
});

test("editing and clearing the target database changes only that DB and clears its stale error", () => {
  const draft = draftWith([{ engine: "sqlserver", endpoint: "sql" }, { engine: "oracle", endpoint: "oracle" }]);
  const errors = ["databases[0].database", "databases[0].secret_arn", "databases[1].database"].map((field) => ({ field, message: "invalid" }));
  const screen = wizard(draft, errors);
  let field = targetFields(screen.render())[0];
  assert.equal(field.props.errorText, "invalid");
  inputOf(field).props.onChange({ detail: { value: "Orders_2026-live" } });
  assert.equal(screen.states[0].databases[0].database, "Orders_2026-live");
  assert.equal(draft.databases[0].database, undefined);
  assert.equal(screen.states[0].databases[1], draft.databases[1]);
  assert.deepEqual(screen.states[1].map((error) => error.field), ["databases[0].secret_arn", "databases[1].database"]);
  field = targetFields(screen.render())[0];
  assert.equal(inputOf(field).props.value, "Orders_2026-live");
  assert.equal(field.props.errorText, "");
  inputOf(field).props.onChange({ detail: { value: "" } });
  assert.equal(screen.states[0].databases[0].database, "");
});

test("a saved target database is retained when the DB selection is refreshed", () => {
  const draft = draftWith([{ engine: "sqlserver", endpoint: "sql", database: "Orders" }]);
  const screen = wizard(draft);
  assert.equal(inputOf(targetFields(screen.render())[0]).props.value, "Orders");
  const table = find(screen.render(), (node) => node.type === "table")[0];
  table.props.onSelectionChange({ detail: { selectedItems: [{ engine: "sqlserver", endpoint: "sql" }] } });
  assert.equal(screen.states[0].databases[0].database, "Orders");
});


test("wizard edits and save retain the non-UI CloudWatch scope draft value", async () => {
  const draft = draftWith([{ engine: "sqlserver", endpoint: "sql" }]);
  draft.monitoring = { cloudwatch_scope: "account", cloudwatch_mode: "exclusive" };
  const requests = [];
  const screen = wizard(draft, [], async (path, options) => {
    requests.push({ path, body: JSON.parse(JSON.stringify(options.body)) });
    return { errors: [] };
  });
  const table = find(screen.render(), (node) => node.type === "table")[0];
  table.props.onSelectionChange({ detail: { selectedItems: [{ engine: "sqlserver", endpoint: "sql" }] } });
  const grade = find(screen.wizard().props.steps[3].content,
    (node) => node.props.label === "기본 커스텀 메트릭 등급")[0];
  find(grade, (node) => node.type === "select")[0].props.onChange({ detail: { selectedOption: { value: "silver" } } });
  await screen.wizard().props.onNavigate({ detail: { requestedStepIndex: 1 } });
  assert.equal(requests.length, 1);
  assert.equal(requests[0].path, "/api/draft");
  assert.equal(requests[0].body.draft.monitoring.cloudwatch_scope, "account");
  assert.equal(requests[0].body.draft.monitoring.default_grade, "silver");
  assert.equal(requests[0].body.draft.monitoring.cloudwatch_mode, "exclusive");
});


test("wizard picks only the matching monitor secret for each database", () => {
  const draft = draftWith([]);
  const screen = wizard(draft);
  const inventory = [
    { id: "pg-a", engine: "aurora-postgresql", endpoint: "pg.local" },
    { id: "sql-b", engine: "sqlserver", endpoint: "sql.local" },
    { id: "redis-c", engine: "redis", endpoint: "redis.local" },
  ];
  screen.states[5] = { databases: inventory };
  screen.states[6] = null;
  const pending = find(screen.render(), (node) => node.type === "table")[0];
  assert.equal(pending.props.loading, true);
  assert.equal(pending.props.items.length, 0);
  screen.states[6] = [
    { name: "db-monitoring/pg-a/monitor", arn: "arn:pg" },
    { name: "db-monitoring/sql-b/monitor", arn: "arn:sql" },
    { name: "db-monitoring/other/monitor", arn: "arn:other" },
    { name: "/db-monitoring/redis-c/credentials", arn: "arn:discovery" },
    { name: "/db-monitoring/pg-a/credentials", arn: "arn:wrong-pg" },
  ];
  const table = find(screen.render(), (node) => node.type === "table")[0];
  assert.equal(table.props.loading, false);
  table.props.onSelectionChange({ detail: { selectedItems: inventory } });
  assert.deepEqual(Array.from(screen.states[0].databases, (db) => db.secret_arn), ["arn:pg", "arn:sql", ""]);
});
