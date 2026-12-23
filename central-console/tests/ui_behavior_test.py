"""중앙 콘솔 app.js 동작 테스트.

실제 브라우저가 아니라 Node(bun) 안의 최소 DOM 스텁에서 app.js를 평가하고,
window.__dbopsConsole 로 노출된 순수 함수와 renderDiff 의 DOM 출력만 검증한다.
네트워크 fetch 는 항상 reject 되므로 부팅 경로는 오류로 끝나며, 그것이 의도된 동작이다.
"""

import json
import os
import shutil
import subprocess
import tempfile
import unittest

import fixture_paths
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(os.path.dirname(HERE), "web")
APP_JS = os.path.join(WEB, "app.js")

NODE = shutil.which("node") or shutil.which("bun")
if os.name == "nt" and NODE and NODE.lower().endswith((".cmd", ".bat")):
    NODE = shutil.which("bun") or NODE
TEST_TEMP = Path.home() / ".aki/tmp/dbops-ui-tests"
TEST_TEMP.mkdir(parents=True, exist_ok=True)

HARNESS = "\nclass FakeClassList {\n  constructor(node) { this.node = node; }\n  add(...names) { for (const n of names) { if (n && !this.node._classes.includes(n)) this.node._classes.push(n); } }\n  remove(...names) { this.node._classes = this.node._classes.filter(c => !names.includes(c)); }\n  contains(n) { return this.node._classes.includes(n); }\n  toggle(n, on) { if (on) this.add(n); else this.remove(n); }\n}\n\nclass FakeNode {\n  constructor(tag) {\n    this.tagName = String(tag || \"div\").toUpperCase();\n    this.childNodes = [];\n    this.parentNode = null;\n    this.attributes = {};\n    this._classes = [];\n    this._text = \"\";\n    this.style = {};\n    this._value = \"\";\n    this.checked = false;\n    this.disabled = false;\n    this.multiple = false;\n    this.selected = false;\n    this.classList = new FakeClassList(this);\n    this._listeners = {};\n  }\n  get className() { return this._classes.join(\" \"); }\n  set className(v) { this._classes = String(v).split(/\\s+/).filter(Boolean); }\n  get firstChild() { return this.childNodes.length ? this.childNodes[0] : null; }\n  get children() { return this.childNodes.filter(n => n instanceof FakeNode); }\n  get options() { return this.childNodes.filter(n => n.tagName === \"OPTION\"); }\n  get selectedOptions() { return this.options.filter(o => o.selected === true); }\n  get value() {\n    if (this.tagName !== \"SELECT\") { return this._value === undefined ? \"\" : this._value; }\n    const picked = this.selectedOptions;\n    if (picked.length) { return picked[0].value; }\n    return this.options.length && !this.multiple ? this.options[0].value : \"\";\n  }\n  set value(v) {\n    if (this.tagName === \"SELECT\") {\n      const want = String(v);\n      this.options.forEach(o => { o.selected = o.value === want; });\n      return;\n    }\n    this._value = String(v);\n  }\n  appendChild(child) { child.parentNode = this; this.childNodes.push(child); return child; }\n  removeChild(child) {\n    const i = this.childNodes.indexOf(child);\n    if (i >= 0) this.childNodes.splice(i, 1);\n    child.parentNode = null;\n    return child;\n  }\n  get id() { return this.attributes.id === undefined ? \"\" : this.attributes.id; }\n  set id(v) { this.attributes.id = String(v); registry[String(v)] = this; }\n  setAttribute(k, v) {\n    this.attributes[String(k)] = String(v);\n    if (String(k) === \"id\") { registry[String(v)] = this; }\n  }\n  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null; }\n  removeAttribute(k) { delete this.attributes[String(k)]; }\n  hasAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k); }\n  addEventListener(t, fn) { (this._listeners[t] = this._listeners[t] || []).push(fn); }\n  removeEventListener() {}\n  reset() {}\n  focus() {}\n  querySelector() { return null; }\n  querySelectorAll() { return []; }\n  get textContent() {\n    if (this.childNodes.length) { return this.childNodes.map(n => n.textContent).join(\"\"); }\n    return this._text;\n  }\n  set textContent(v) { this.childNodes = []; this._text = String(v); }\n  get innerText() { return this.textContent; }\n}\n\nvar registry = Object.create(null);\nconst document = {\n  readyState: \"complete\",\n  documentElement: new FakeNode(\"html\"),\n  createElement(tag) { return new FakeNode(tag); },\n  createTextNode(t) { const n = new FakeNode(\"#text\"); n._text = String(t); return n; },\n  createDocumentFragment() { return new FakeNode(\"#fragment\"); },\n  getElementById(id) {\n    if (!registry[id]) { const n = new FakeNode(\"div\"); n.setAttribute(\"id\", id); registry[id] = n; }\n    return registry[id];\n  },\n  querySelector() { return null; },\n  querySelectorAll() { return []; },\n  addEventListener() {},\n  removeEventListener() {}\n};\ndocument.body = document.getElementById(\"__body__\");\ndocument.body.tagName = \"BODY\";\n\nconst window = {\n  location: { hash: \"\", pathname: \"/\", href: \"http://localhost/\" },\n  addEventListener() {},\n  removeEventListener() {},\n  setTimeout() { return 0; },\n  clearTimeout() {},\n  setInterval() { return 0; },\n  clearInterval() {}\n};\nconst location = window.location;\nfunction setTimeout() { return 0; }\nfunction clearTimeout() {}\nfunction setInterval() { return 0; }\nfunction clearInterval() {}\nfunction fetch() { return Promise.reject(new Error(\"network disabled in unit test\")); }\nconst navigator = { userAgent: \"node-test\" };\nconst Node = FakeNode;\n\n__SRC__\n\nJSON.stringify(RESULT_FN());\n"

CASES = {
"safeurl": "\nfunction RESULT_FN() {\n  const f = window.__dbopsConsole.safeUrl;\n  return {\n    http: f(\"http://example.com/a\"),\n    https: f(\"https://example.com:8443/b?c=1\"),\n    js: f(\"javascript:alert(1)\"),\n    data: f(\"data:text/html,<b>x</b>\"),\n    rel: f(\"/api/state\"),\n    proto_rel: f(\"//example.com\"),\n    num: f(12),\n    nul: f(null),\n    empty: f(\"\"),\n    spaced: f(\"  https://example.com/x  \")\n  };\n}\n",
"safeapipath": "\nfunction RESULT_FN() {\n  const f = window.__dbopsConsole.safeApiPath;\n  return {\n    ok: f(\"/api/execution-approvals\"),\n    ok_nested: f(\"/api/changes/abc-1/deploy\"),\n    dotdot: f(\"/api/../etc/passwd\"),\n    dslash: f(\"/api//state\"),\n    backslash: f(\"/api/\\\\state\"),\n    other_prefix: f(\"/admin/state\"),\n    absolute: f(\"https://evil.example.com/api/x\"),\n    num: f(7),\n    nul: f(null),\n    empty: f(\"\"),\n    enc_colon: f(\"/api/execution-approvals/req%3A7/approve\"),\n    enc_hash: f(\"/api/execution-approvals/a%23b/deny\"),\n    enc_at: f(\"/api/execution-approvals/svc%40host/approve\"),\n    unreserved_id: f(\"/api/execution-approvals/a_b.c-d~e/approve\"),\n    enc_slash: f(\"/api/execution-approvals/a%2Fb/approve\"),\n    enc_backslash: f(\"/api/execution-approvals/a%5Cb/approve\"),\n    enc_dotdot: f(\"/api/execution-approvals/%2E%2E/approve\"),\n    enc_dotdot_slash: f(\"/api/execution-approvals/..%2Fx/approve\"),\n    plain_dotdot: f(\"/api/execution-approvals/../x\"),\n    bad_escape: f(\"/api/execution-approvals/a%zz/approve\"),\n    short_escape: f(\"/api/execution-approvals/a%4/approve\"),\n    enc_nul: f(\"/api/execution-approvals/a%00b/approve\"),\n    enc_space_plus: f(\"/api/execution-approvals/a+b/approve\")\n  };\n}\n",
"dash": "\nfunction RESULT_FN() {\n  const f = window.__dbopsConsole.dash;\n  return { zero: f(0), fals: f(false), tru: f(true), nul: f(null), und: f(undefined),\n           empty: f(\"\"), str: f(\"x\"), num: f(12.5) };\n}\n",
"dashboards": "\nfunction RESULT_FN() {\n  const f = window.__dbopsConsole.parseDashboards;\n  return {\n    pair: f(\"MySQL 개요|https://g.example.com/d/1\"),\n    urlonly: f(\"https://g.example.com/d/2\"),\n    multi: f(\"a|https://g/x\\nb|https://g/y\"),\n    blank: f(\"\\n   \\n\"),\n    pipe_in_url: f(\"t|https://g/x?a=1|b=2\")\n  };\n}\n",
"labels": "\nfunction RESULT_FN() {\n  const L = window.__dbopsConsole.labels;\n  return {\n    keys: Object.keys(L).sort(),\n    exec_awaiting: L.exec.awaiting_approval,\n    exec_approved_waiting: L.exec.approved_waiting_execution,\n    change_saved_local: L.change.saved_local,\n    live_keys: Object.keys(L.live).sort(),\n    live_not_applied: L.live.not_applied,\n    live_partial: L.live.partial,\n    live_published_pending: L.live.published_pending,\n    mode_keys: Object.keys(L.mode).sort()\n  };\n}\n",
"exposed": "\nfunction RESULT_FN() {\n  return { keys: Object.keys(window.__dbopsConsole).sort() };\n}\n",
"diagnosis": r"""
function dumpRecord(node) {
  const lists = node.childNodes.filter(n => n.tagName === "UL");
  return {
    tags: node.childNodes.map(n => n.tagName),
    text: node.textContent,
    answer: (node.childNodes.filter(n => n.className === "diagnosis-answer")[0] || {}).textContent,
    heads: node.childNodes.filter(n => n.tagName === "H4").map(n => n.textContent),
    lists: lists.length,
    items: lists.length ? lists[0].childNodes.map(li => ({ tag: li.tagName, cls: li.className, text: li.textContent })) : []
  };
}
function record(result) {
  const c = document.createElement("div");
  window.__dbopsConsole.renderDiagnosisRecord(c, {
    target_id: "prod-mysql-1", at: "2026-11-05T01:02:03Z", question: "\uc9c0\uae08 \uc815\uc0c1\uc778\uac00\uc694?", result: result
  });
  return dumpRecord(c);
}
function RESULT_FN() {
  const out = {};

  out.missing = record({ status: "missing", answer: null,
    notes: ["dbha:mysql_up:observed_at \uc2dc\ub9ac\uc988 \uc5c6\uc74c", "AI \uc694\uc57d\uc744 \ud638\ucd9c\ud558\uc9c0 \uc54a\uc558\uc2b5\ub2c8\ub2e4"] });

  out.stale_blank_answer = record({ status: "stale", answer: "   ", notes: ["\uad00\uce21 \uc2dc\uac01\uc774 \uc9c0\ub098\uc9d0"] });

  out.reason_wins = record({ status: "down", answer: "", reason: "exporter \uc911\ub2e8", notes: ["n1"] });

  out.ok = record({ status: "ok", answer: "\uc77d\uae30 \uc804\uc6a9 \uc9c4\ub2e8 \uacb0\uacfc", notes: [] });

  out.unknown_status = record({ status: "weird", answer: null });

  var payload = "<img src=x onerror=alert(1)>";
  var script = "<script>alert(1)</" + "script>";
  out.xss = record({ status: "missing", answer: null, notes: [payload, script] });

  out.single_string = record({ status: "missing", answer: null, notes: "\ub2e8\uc77c \ubb38\uc790\uc5f4 \ucc38\uace0" });

  out.object_notes = record({ status: "missing", answer: null, notes: { metric: "mysql_up", status: "missing" } });

  out.junk = record({ status: "missing", answer: null, notes: [null, undefined, "", "   ", 7, false, { k: "v" }] });

  var many = [];
  for (var i = 0; i < 25; i++) { many.push("note-" + i); }
  out.capped = record({ status: "missing", answer: null, notes: many });

  var long = "";
  for (var j = 0; j < 600; j++) { long += "x"; }
  out.long_note = record({ status: "missing", answer: null, notes: [long] });

  return out;
}
""",
"diff": "\nfunction dump(node) {\n  return node.childNodes.map(function (b) {\n    return {\n      cls: b.className,\n      path: b.childNodes.length ? b.childNodes[0].textContent : null,\n      lines: b.childNodes.length > 1\n        ? b.childNodes[1].childNodes.map(function (l) { return { cls: l.className, text: l.textContent }; })\n        : []\n    };\n  });\n}\nfunction RESULT_FN() {\n  const rd = window.__dbopsConsole.renderDiff;\n  const out = {};\n  var c;\n\n  c = document.createElement(\"div\");\n  rd(c, [{ path: \"a.yaml\", text: \"--- a\\n+++ b\\n-old\\n+new\\n ctx\" }]);\n  out.array_shape = dump(c);\n\n  c = document.createElement(\"div\");\n  rd(c, \"-x\\n+y\");\n  out.string_shape = dump(c);\n\n  c = document.createElement(\"div\");\n  rd(c, []);\n  out.empty_array = { text: c.textContent, kids: c.childNodes.length, cls: c.firstChild ? c.firstChild.className : null };\n\n  c = document.createElement(\"div\");\n  rd(c, null);\n  out.null_diff = { text: c.textContent };\n\n  c = document.createElement(\"div\");\n  rd(c, { path: \"x\", text: \"y\" });\n  out.object_diff = { text: c.textContent };\n\n  c = document.createElement(\"div\");\n  rd(c, [null, 7, \"plain line\", { path: 5, text: 9 }, { path: \"p\", text: \"t\" }]);\n  out.junk = dump(c);\n\n  c = document.createElement(\"div\");\n  var payload = \"<script>alert(1)</\" + \"script>\" + String.fromCharCode(10) + \"+<b>bold</b>\";\n  rd(c, [{ path: \"<img src=x onerror=alert(1)>\", text: payload }]);\n  out.xss = { text: c.textContent, blocks: dump(c) };\n\n  c = document.createElement(\"div\");\n  rd(c, [{ path: \"\", text: \"\" }, { path: \"\", text: \"\" }]);\n  out.all_blank = { kids: c.childNodes.length, cls: c.firstChild ? c.firstChild.className : null };\n\n  return out;\n}\n",
"settings": "\nfunction RESULT_FN() {\n  const C = window.__dbopsConsole;\n  const k = C.settingKind;\n  return {\n    kinds: {\n      bool: k({ type: \"bool\" }),\n      boolean: k({ type: \"boolean\" }),\n      int: k({ type: \"int\" }),\n      integer: k({ type: \"integer\" }),\n      enum_: k({ type: \"enum\", options: [\"a\", \"b\"] }),\n      tier_set: k({ type: \"tier_set\", options: [\"t1\", \"t2\"] }),\n      engine_set: k({ type: \"engine_set\", options: [\"e1\"] }),\n      csv: k({ type: \"csv\", options: [\"e1\", \"e2\"] }),\n      locked: k({ type: \"locked\" }),\n      unknown_with_options: k({ type: \"weird\", options: [\"x\", \"y\"] }),\n      unknown_bare: k({ type: \"weird\" }),\n      missing: k({})\n    },\n    sets: {\n      from_array: C.settingSet([\"a\", \"b\"]),\n      from_csv: C.settingSet(\"a, b ,c\"),\n      dedup: C.settingSet([\"a\", \"a\", \" a \"]),\n      drops_blank: C.settingSet(\",, a ,\"),\n      from_null: C.settingSet(null),\n      from_number: C.settingSet(7),\n      drops_nonstring: C.settingSet([\"a\", 3, null, \"b\"])\n    },\n    display: {\n      list: C.settingDisplay([\"x\", \"y\"]),\n      empty_list: C.settingDisplay([]),\n      object: C.settingDisplay({ a: 1 }),\n      nul: C.settingDisplay(null),\n      bool: C.settingDisplay(false),\n      num: C.settingDisplay(0)\n    },\n    same: {\n      bool_same_true: C.sameSetting(\"boolean\", true, true),\n      bool_same_false: C.sameSetting(\"boolean\", false, null),\n      bool_diff: C.sameSetting(\"boolean\", true, false),\n      set_reorder: C.sameSetting(\"set\", [\"b\", \"a\"], [\"a\", \"b\"]),\n      set_csv_vs_array: C.sameSetting(\"set\", [\"a\", \"b\"], \"a,b\"),\n      set_added: C.sameSetting(\"set\", [\"a\", \"b\"], [\"a\"]),\n      set_removed: C.sameSetting(\"set\", [], [\"a\"]),\n      int_same: C.sameSetting(\"integer\", 5, 5),\n      int_diff: C.sameSetting(\"integer\", 5, 6),\n      enum_same: C.sameSetting(\"enum\", \"off\", \"off\"),\n      enum_diff: C.sameSetting(\"enum\", \"off\", \"full\"),\n      blank_vs_null: C.sameSetting(\"string\", null, null)\n    }\n  };\n}\n",
"settings_dom": "\nfunction CATALOG() {\n  return [\n    { key: \"ai_trigger.enabled\", label: \"AI 트리거 활성\", description: \"루프 활성\", type: \"bool\",\n      value: false, editable: true, apply_mode: \"restart\", source: \"ai-trigger-rules.yaml:enabled\",\n      min: null, max: null, options: null },\n    { key: \"ai_trigger.poll_seconds\", label: \"폴링 주기(초)\", description: \"간격\", type: \"int\",\n      value: 10, min: 1, max: 60, editable: true, apply_mode: \"restart\", options: null,\n      source: \"ai-trigger-rules.yaml:poll_seconds\" },\n    { key: \"grades.gold.tiers\", label: \"등급 gold 수집 티어\", description: \"tier 집합\",\n      type: \"tier_set\", value: [\"t1\", \"t3\"], options: [\"t1\", \"t2\", \"t3\"], editable: true,\n      apply_mode: \"worker\", min: null, max: null, source: \"config.yaml:grades.gold.tiers\" },\n    { key: \"env.CLOUDWATCH_ENGINES\", label: \"CloudWatch 수집 엔진\", description: \"엔진 목록\",\n      type: \"csv\", value: \"aurora-mysql,rds-sqlserver\",\n      options: [\"aurora-mysql\", \"aurora-postgresql\", \"rds-sqlserver\"], editable: true,\n      apply_mode: \"redeploy\", min: null, max: null, source: \"console-settings.json\" },\n    { key: \"env.CLOUDWATCH_MODE\", label: \"CloudWatch 수집 모드\", description: \"모드\", type: \"enum\",\n      value: \"native\", options: [\"native\", \"full\"], editable: true, apply_mode: \"redeploy\",\n      min: null, max: null, source: \"console-settings.json\" },\n    { key: \"eks\", label: \"EKS 클러스터\", description: \"토폴로지\", type: \"locked\",\n      value: { cluster: \"x\", version: \"1.31\" }, options: null, editable: false,\n      apply_mode: \"none\", min: null, max: null,\n      noneditable_reason: \"Terraform 선행 작업과 묶여 있어 콘솔 저장만으로는 반영되지 않는다.\",\n      source: \"config.yaml:eks\" }\n  ];\n}\n\nfunction describe(control) {\n  return {\n    tag: control.tagName,\n    type: control.type,\n    multiple: control.multiple === true,\n    disabled: control.disabled === true,\n    dataType: control.getAttribute(\"data-type\"),\n    dataKey: control.getAttribute(\"data-key\"),\n    value: control.value,\n    checked: control.checked === true,\n    options: control.childNodes.map(function (o) { return { value: o.value, selected: o.selected === true }; })\n  };\n}\n\nfunction RESULT_FN() {\n  const C = window.__dbopsConsole;\n  const rows = CATALOG();\n  const out = { controls: [], changed_when_untouched: null, changed_after_edit: null };\n  const controls = rows.map(function (row, i) { return C.settingControl(row, i); });\n  out.controls = controls.map(describe);\n\n  out.changed_when_untouched = {};\n  rows.forEach(function (row, i) {\n    const c = controls[i];\n    if (c.disabled) { return; }\n    const next = C.readControl(c);\n    if (!C.sameSetting(c.getAttribute(\"data-type\"), next, row.value)) {\n      out.changed_when_untouched[row.key] = next;\n    }\n  });\n\n  const tierSelect = controls[2];\n  tierSelect.childNodes.forEach(function (o) { o.selected = (o.value === \"t1\" || o.value === \"t2\"); });\n  const boolBox = controls[0];\n  boolBox.checked = true;\n  const csvSelect = controls[3];\n  csvSelect.childNodes.forEach(function (o) { o.selected = true; });\n\n  out.changed_after_edit = {};\n  rows.forEach(function (row, i) {\n    const c = controls[i];\n    if (c.disabled) { return; }\n    const next = C.readControl(c);\n    if (!C.sameSetting(c.getAttribute(\"data-type\"), next, row.value)) {\n      out.changed_after_edit[row.key] = next;\n    }\n  });\n\n  out.locked_read = C.readControl(controls[5]);\n  return out;\n}\n",
"policy_msg": "\nfunction RESULT_FN() {\n  const C = window.__dbopsConsole;\n  const out = {};\n\n  const policy = { engine: \"aurora-mysql\", action: \"create_index\" };\n  const other = { engine: \"aurora-postgresql\", action: \"terminate_session\" };\n  out.ids = {\n    stable_a: C.policyFieldId(\"policy-msg\", policy, {}),\n    stable_a_again: C.policyFieldId(\"policy-msg\", policy, {}),\n    stable_b: C.policyFieldId(\"policy-msg\", other, {}),\n    submit_prefix: C.policyFieldId(\"policy-submit\", policy, {}),\n    sanitized: C.policyFieldId(\"policy-msg\", { engine: \"a b/c\", action: \"x.y:z\" }, {}),\n    missing: C.policyFieldId(\"policy-msg\", {}, {})\n  };\n  const seen = {};\n  out.ids.dup_first = C.policyFieldId(\"policy-msg\", policy, seen);\n  out.ids.dup_second = C.policyFieldId(\"policy-msg\", policy, seen);\n\n  /* reload() 는 정책 행을 지우고 새로 만든다. 복제가 아니라 교체다.\n     1차 렌더의 노드를 붙잡고 있으면 문서에서 떼어진 노드에 쓰게 된다. */\n  const msgId = out.ids.stable_a;\n  const box = document.createElement(\"div\");\n\n  const firstRender = document.createElement(\"p\");\n  firstRender.id = msgId;\n  box.appendChild(firstRender);\n\n  while (box.firstChild) { box.removeChild(box.firstChild); }\n  const secondRender = document.createElement(\"p\");\n  secondRender.id = msgId;\n  box.appendChild(secondRender);\n\n  C.setFormMsg(msgId, \"ok\", \"변경안 ch-1 생성 (draft). 변경·이력에서 진행하세요.\");\n  out.after_reload = {\n    detached_text: firstRender.textContent,\n    detached_class: firstRender.className,\n    live_text: secondRender.textContent,\n    live_class: secondRender.className,\n    live_hidden: secondRender.hasAttribute(\"hidden\"),\n    live_is_in_box: box.childNodes.indexOf(secondRender) >= 0,\n    detached_is_in_box: box.childNodes.indexOf(firstRender) >= 0\n  };\n\n  C.setFormMsg(msgId, \"error\", \"권한이 없습니다.\");\n  out.error_path = { text: secondRender.textContent, cls: secondRender.className };\n\n  C.setFormMsg(msgId, \"ok\", \"\");\n  out.cleared = { text: secondRender.textContent, hidden: secondRender.hasAttribute(\"hidden\") };\n\n  C.setFormMsg(\"policy-msg-does-not-exist\", \"ok\", \"무시되어야 한다\");\n  out.missing_id_is_a_noop = true;\n  return out;\n}\n"
}


import functools


def _run_fixed(argv, **kwargs):
    """Run a test child process without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def run_case(name, scope=None):
    if NODE is None:
        raise unittest.SkipTest("node/bun 실행 파일을 찾을 수 없습니다")
    with open(APP_JS, "r", encoding="utf-8") as handle:
        src = handle.read()
    script = HARNESS.replace("__SRC__", src).replace("RESULT_FN", "RESULT_FN")
    script = CASES[name] + "\n" + script
    wrapper = (
        "const vm = require(\"vm\");\n"
        "const ctx = vm.createContext({ console, URL, Promise, JSON, require, process });\n"
        "const out = vm.runInContext(" + json.dumps(script) + ", ctx);\n"
        "process.stdout.write(out);\n"
    )
    tmp_path = fixture_paths.cjs_file(TEST_TEMP, scope=scope or name)
    try:
        with open(tmp_path, "w", encoding="utf-8") as handle:
            handle.write(wrapper)
        proc = _run_fixed([NODE, tmp_path], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=120)
        if proc.returncode != 0:
            raise AssertionError("node 실행 실패:\n" + proc.stdout + "\n" + proc.stderr)
        return json.loads(proc.stdout)
    finally:
        os.unlink(tmp_path)


def run_snippet(js, scope):
    """app.js 에서 떼어낸 조각을 그대로 실행한다. 재구현이 아니라 출하되는 코드다."""
    if NODE is None:
        raise unittest.SkipTest("node/bun 실행 파일을 찾을 수 없습니다")
    wrapper = (
        "const vm = require(\"vm\");\n"
        "const ctx = vm.createContext({ console, JSON, Number, String, Object, Array });\n"
        "const out = vm.runInContext(" + json.dumps(js) + ", ctx);\n"
        "process.stdout.write(out);\n"
    )
    tmp_path = fixture_paths.cjs_file(TEST_TEMP, scope=scope)
    try:
        with open(tmp_path, "w", encoding="utf-8") as handle:
            handle.write(wrapper)
        proc = _run_fixed([NODE, tmp_path], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=120)
        if proc.returncode != 0:
            raise AssertionError("node 실행 실패:\n" + proc.stdout + "\n" + proc.stderr)
        return json.loads(proc.stdout)
    finally:
        os.unlink(tmp_path)


def build_fn(form_id):
    """출하된 app.js 에서 해당 폼의 build 함수 원문을 떼어낸다."""
    with open(APP_JS, "r", encoding="utf-8") as handle:
        src = handle.read()
    start = src.index('formId: "%s"' % form_id)
    block = src[start:src.index("after:", start)]
    body = block[block.index("build: function"):].split("build: function", 1)[1]
    return body.rstrip().rstrip(",")


class _Case(unittest.TestCase):
    name = None
    _cache = {}

    @classmethod
    def result(cls):
        if cls.name not in _Case._cache:
            _Case._cache[cls.name] = run_case(cls.name)
        return _Case._cache[cls.name]


class ExposedSurfaceTests(_Case):
    name = "exposed"

    def test_only_pure_helpers_are_exposed(self):
        self.assertEqual(
            self.result()["keys"],
            ["dash", "labels", "parseDashboards", "policyFieldId", "readControl",
              "renderDiagnosisRecord", "renderDiff",
             "safeApiPath", "safeUrl", "sameSetting", "setFormMsg", "settingControl",
             "settingDisplay", "settingKind", "settingSet"],
        )


class DiagnosisRecordTests(_Case):
    name = "diagnosis"

    def test_missing_evidence_says_ai_was_not_called(self):
        r = self.result()["missing"]
        self.assertIn("근거 상태가 missing 이므로 AI 요약을 호출하지 않았습니다", r["answer"])
        self.assertIn("데이터 없음은 정상이라는 뜻이 아니므로", r["answer"])

    def test_notes_are_rendered_as_list_items(self):
        r = self.result()["missing"]
        self.assertEqual(r["heads"], ["참고 사항"])
        self.assertEqual(r["lists"], 1)
        self.assertEqual([i["tag"] for i in r["items"]], ["LI", "LI"])
        self.assertEqual([i["cls"] for i in r["items"]],
                         ["diagnosis-notes__item", "diagnosis-notes__item"])
        self.assertEqual(r["items"][0]["text"], "dbha:mysql_up:observed_at 시리즈 없음")
        self.assertEqual(r["items"][1]["text"], "AI 요약을 호출하지 않았습니다")

    def test_blank_answer_is_treated_as_no_answer(self):
        r = self.result()["stale_blank_answer"]
        self.assertIn("근거 상태가 stale 이므로", r["answer"])
        self.assertEqual(r["lists"], 1)

    def test_server_reason_wins_over_the_generated_text(self):
        self.assertEqual(self.result()["reason_wins"]["answer"], "exporter 중단")

    def test_real_answer_is_shown_and_empty_notes_add_nothing(self):
        r = self.result()["ok"]
        self.assertEqual(r["answer"], "읽기 전용 진단 결과")
        self.assertEqual(r["lists"], 0)
        self.assertEqual(r["heads"], [])

    def test_unknown_status_still_warns_instead_of_looking_normal(self):
        r = self.result()["unknown_status"]
        self.assertTrue(r["answer"].startswith("분석 응답이 없습니다."))
        self.assertIn("데이터 없음은 정상이라는 뜻이 아니므로", r["answer"])

    def test_notes_markup_is_text_only(self):
        r = self.result()["xss"]
        texts = [i["text"] for i in r["items"]]
        self.assertEqual(texts, ["<img src=x onerror=alert(1)>", "<script>alert(1)</script>"])
        self.assertEqual(r["tags"].count("UL"), 1)

    def test_string_and_object_notes_are_normalised(self):
        single = self.result()["single_string"]
        self.assertEqual([i["text"] for i in single["items"]], ["단일 문자열 참고"])
        obj = self.result()["object_notes"]
        self.assertEqual([i["text"] for i in obj["items"]],
                         ['{"metric":"mysql_up","status":"missing"}'])

    def test_blank_and_non_string_notes_are_dropped_or_stringified(self):
        r = self.result()["junk"]
        self.assertEqual([i["text"] for i in r["items"]], ["7", "false", '{"k":"v"}'])

    def test_note_count_is_capped_and_the_remainder_is_disclosed(self):
        r = self.result()["capped"]
        self.assertEqual(len(r["items"]), 21)
        self.assertEqual(r["items"][19]["text"], "note-19")
        self.assertEqual(r["items"][20]["text"],
                         "참고 사항 5건은 아래 실제 수집 근거에서 확인하세요.")

    def test_long_note_is_truncated(self):
        text = self.result()["long_note"]["items"][0]["text"]
        self.assertEqual(len(text), 501)
        self.assertTrue(text.endswith("…"))


class SafeUrlTests(_Case):
    name = "safeurl"

    def test_http_and_https_absolute_urls_pass_through(self):
        r = self.result()
        self.assertEqual(r["http"], "http://example.com/a")
        self.assertEqual(r["https"], "https://example.com:8443/b?c=1")

    def test_dangerous_schemes_are_rejected(self):
        r = self.result()
        self.assertIsNone(r["js"])
        self.assertIsNone(r["data"])

    def test_relative_and_protocol_relative_are_rejected(self):
        r = self.result()
        self.assertIsNone(r["rel"])
        self.assertIsNone(r["proto_rel"])

    def test_non_strings_and_empty_are_rejected(self):
        r = self.result()
        self.assertIsNone(r["num"])
        self.assertIsNone(r["nul"])
        self.assertIsNone(r["empty"])

    def test_surrounding_whitespace_is_trimmed(self):
        self.assertEqual(self.result()["spaced"], "https://example.com/x")


class SafeApiPathTests(_Case):
    name = "safeapipath"

    def test_server_supplied_api_paths_are_kept_verbatim(self):
        r = self.result()
        self.assertEqual(r["ok"], "/api/execution-approvals")
        self.assertEqual(r["ok_nested"], "/api/changes/abc-1/deploy")

    def test_traversal_and_double_slash_are_rejected(self):
        r = self.result()
        self.assertEqual(r["dotdot"], "")
        self.assertEqual(r["dslash"], "")
        self.assertEqual(r["backslash"], "")

    def test_non_api_prefix_and_absolute_urls_are_rejected(self):
        r = self.result()
        self.assertEqual(r["other_prefix"], "")
        self.assertEqual(r["absolute"], "")

    def test_non_strings_and_empty_are_rejected(self):
        r = self.result()
        self.assertEqual(r["num"], "")
        self.assertEqual(r["nul"], "")
        self.assertEqual(r["empty"], "")

    def test_percent_encoded_identifier_characters_are_accepted(self):
        """서버는 request_id 를 quote(id, safe="") 로 인코딩한다. : # @ 가 포함된 ID도 승인 가능해야 한다."""
        r = self.result()
        self.assertEqual(r["enc_colon"], "/api/execution-approvals/req%3A7/approve")
        self.assertEqual(r["enc_hash"], "/api/execution-approvals/a%23b/deny")
        self.assertEqual(r["enc_at"], "/api/execution-approvals/svc%40host/approve")

    def test_unreserved_identifier_characters_pass_through(self):
        self.assertEqual(
            self.result()["unreserved_id"], "/api/execution-approvals/a_b.c-d~e/approve"
        )

    def test_encoded_path_separators_are_rejected(self):
        r = self.result()
        self.assertEqual(r["enc_slash"], "")
        self.assertEqual(r["enc_backslash"], "")

    def test_encoded_and_plain_traversal_are_rejected(self):
        r = self.result()
        self.assertEqual(r["enc_dotdot"], "")
        self.assertEqual(r["enc_dotdot_slash"], "")
        self.assertEqual(r["plain_dotdot"], "")

    def test_malformed_percent_escapes_are_rejected(self):
        r = self.result()
        self.assertEqual(r["bad_escape"], "")
        self.assertEqual(r["short_escape"], "")

    def test_encoded_control_characters_are_rejected(self):
        self.assertEqual(self.result()["enc_nul"], "")

    def test_plus_is_not_treated_as_an_identifier_character(self):
        """서버 quote() 는 공백을 %20 으로 보낸다. '+' 는 정의되지 않은 입력이라 거부한다."""
        self.assertEqual(self.result()["enc_space_plus"], "")


class DashTests(_Case):
    name = "dash"

    def test_zero_and_false_are_real_values_not_dashes(self):
        r = self.result()
        self.assertEqual(r["zero"], "0")
        self.assertEqual(r["fals"], "false")

    def test_missing_values_become_a_dash(self):
        r = self.result()
        self.assertEqual(r["nul"], "-")
        self.assertEqual(r["und"], "-")
        self.assertEqual(r["empty"], "-")

    def test_present_values_are_stringified(self):
        r = self.result()
        self.assertEqual(r["tru"], "true")
        self.assertEqual(r["str"], "x")
        self.assertEqual(r["num"], "12.5")


class ParseDashboardsTests(_Case):
    name = "dashboards"

    def test_title_pipe_url_is_split(self):
        self.assertEqual(
            self.result()["pair"],
            [{"title": "MySQL 개요", "url": "https://g.example.com/d/1"}],
        )

    def test_url_only_line_keeps_empty_title(self):
        self.assertEqual(
            self.result()["urlonly"],
            [{"title": "", "url": "https://g.example.com/d/2"}],
        )

    def test_multiple_lines_are_parsed_in_order(self):
        self.assertEqual(
            self.result()["multi"],
            [{"title": "a", "url": "https://g/x"}, {"title": "b", "url": "https://g/y"}],
        )

    def test_blank_lines_are_dropped(self):
        self.assertEqual(self.result()["blank"], [])

    def test_pipes_inside_the_url_are_preserved(self):
        self.assertEqual(
            self.result()["pipe_in_url"],
            [{"title": "t", "url": "https://g/x?a=1|b=2"}],
        )


class LabelTests(_Case):
    name = "labels"

    def test_label_groups_are_the_contract_groups(self):
        self.assertEqual(self.result()["keys"], ["change", "data", "exec", "live", "mode"])

    def test_approved_waiting_execution_is_not_called_pending_approval(self):
        r = self.result()
        self.assertEqual(r["exec_awaiting"], "승인 대기")
        self.assertEqual(r["exec_approved_waiting"], "승인 완료·실행 대기")

    def test_saved_local_is_never_described_as_live(self):
        text = self.result()["change_saved_local"]
        self.assertEqual(text, "로컬 파일 저장됨")
        self.assertNotIn("운영", text)

    def test_live_status_set_matches_the_contract(self):
        r = self.result()
        self.assertEqual(
            r["live_keys"],
            ["failed", "not_applied", "partial", "published_pending",
             "requires_redeploy", "verified"],
        )
        self.assertEqual(r["live_partial"], "일부만 확인됨")
        self.assertEqual(r["live_published_pending"], "발행됨·반영 대기")
        self.assertNotIn("확인됨", r["live_published_pending"])
        self.assertEqual(r["live_not_applied"], "운영 미반영")

    def test_policy_modes_are_the_three_contract_modes(self):
        self.assertEqual(self.result()["mode_keys"], ["approval", "auto", "report_only"])


class RenderDiffTests(_Case):
    name = "diff"

    def test_array_of_path_text_objects_renders_one_block_per_entry(self):
        blocks = self.result()["array_shape"]
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["cls"], "diffblock")
        self.assertEqual(blocks[0]["path"], "a.yaml")

    def test_diff_lines_are_classified_meta_add_del(self):
        lines = self.result()["array_shape"][0]["lines"]
        self.assertEqual([l["text"] for l in lines], ["--- a", "+++ b", "-old", "+new", " ctx"])
        self.assertIn("diff__ln--meta", lines[0]["cls"])
        self.assertIn("diff__ln--meta", lines[1]["cls"])
        self.assertIn("diff__ln--del", lines[2]["cls"])
        self.assertIn("diff__ln--add", lines[3]["cls"])
        self.assertEqual(lines[4]["cls"], "diff__ln")

    def test_plain_string_diff_is_accepted_with_placeholder_path(self):
        blocks = self.result()["string_shape"]
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["path"], "(경로 미지정)")
        self.assertEqual([l["text"] for l in blocks[0]["lines"]], ["-x", "+y"])

    def test_empty_diff_says_the_server_reported_none(self):
        r = self.result()["empty_array"]
        self.assertEqual(r["kids"], 1)
        self.assertEqual(r["cls"], "diff-none")
        self.assertEqual(r["text"], "서버가 보고한 차이가 없습니다.")

    def test_unsupported_diff_shapes_do_not_invent_content(self):
        self.assertEqual(self.result()["null_diff"]["text"], "서버가 보고한 차이가 없습니다.")
        self.assertEqual(self.result()["object_diff"]["text"], "서버가 보고한 차이가 없습니다.")

    def test_junk_members_are_skipped_and_valid_ones_kept(self):
        blocks = self.result()["junk"]
        self.assertEqual(len(blocks), 2)
        self.assertEqual(blocks[0]["path"], "(경로 미지정)")
        self.assertEqual([l["text"] for l in blocks[0]["lines"]], ["plain line"])
        self.assertEqual(blocks[1]["path"], "p")

    def test_entries_without_path_or_text_are_dropped(self):
        r = self.result()["all_blank"]
        self.assertEqual(r["kids"], 1)
        self.assertEqual(r["cls"], "diff-none")

    def test_markup_in_diff_is_rendered_as_literal_text(self):
        r = self.result()["xss"]
        self.assertIn("<script>alert(1)</script>", r["text"])
        self.assertIn("<img src=x onerror=alert(1)>", r["text"])
        block = r["blocks"][0]
        self.assertEqual(block["path"], "<img src=x onerror=alert(1)>")
        self.assertEqual(
            [l["text"] for l in block["lines"]],
            ["<script>alert(1)</script>", "+<b>bold</b>"],
        )
        self.assertIn("diff__ln--add", block["lines"][1]["cls"])


class SettingTypeTests(_Case):
    name = "settings"

    def test_server_type_names_map_to_controls(self):
        """settings.py 가 쓰는 이름은 bool/int/enum/csv/tier_set/locked 다."""
        k = self.result()["kinds"]
        self.assertEqual(k["bool"], "boolean")
        self.assertEqual(k["boolean"], "boolean")
        self.assertEqual(k["int"], "integer")
        self.assertEqual(k["integer"], "integer")
        self.assertEqual(k["enum_"], "enum")
        self.assertEqual(k["locked"], "locked")

    def test_collection_types_become_a_multi_select_set(self):
        k = self.result()["kinds"]
        self.assertEqual(k["tier_set"], "set")
        self.assertEqual(k["engine_set"], "set")
        self.assertEqual(k["csv"], "set")

    def test_unknown_types_fall_back_without_guessing_a_set(self):
        k = self.result()["kinds"]
        self.assertEqual(k["unknown_with_options"], "enum")
        self.assertEqual(k["unknown_bare"], "string")
        self.assertEqual(k["missing"], "string")

    def test_set_values_parse_from_array_and_comma_string(self):
        s = self.result()["sets"]
        self.assertEqual(s["from_array"], ["a", "b"])
        self.assertEqual(s["from_csv"], ["a", "b", "c"])
        self.assertEqual(s["dedup"], ["a"])
        self.assertEqual(s["drops_blank"], ["a"])

    def test_set_values_tolerate_missing_and_wrong_shapes(self):
        s = self.result()["sets"]
        self.assertEqual(s["from_null"], [])
        self.assertEqual(s["from_number"], [])
        self.assertEqual(s["drops_nonstring"], ["a", "b"])

    def test_locked_composite_values_are_not_stringified_as_objects(self):
        d = self.result()["display"]
        self.assertEqual(d["list"], "x, y")
        self.assertEqual(d["empty_list"], "(빈 목록)")
        self.assertEqual(d["object"], "(복합 값 - 콘솔에서 편집하지 않습니다)")
        self.assertNotIn("object Object", d["object"])
        self.assertEqual(d["nul"], "")
        self.assertEqual(d["bool"], "false")
        self.assertEqual(d["num"], "0")

    def test_reselecting_the_same_set_is_not_a_change(self):
        s = self.result()["same"]
        self.assertTrue(s["set_reorder"])
        self.assertTrue(s["set_csv_vs_array"])
        self.assertFalse(s["set_added"])
        self.assertFalse(s["set_removed"])

    def test_scalar_equality_treats_missing_as_unset_not_as_a_change(self):
        s = self.result()["same"]
        self.assertTrue(s["bool_same_true"])
        self.assertTrue(s["bool_same_false"])
        self.assertFalse(s["bool_diff"])
        self.assertTrue(s["int_same"])
        self.assertFalse(s["int_diff"])
        self.assertTrue(s["enum_same"])
        self.assertFalse(s["enum_diff"])
        self.assertTrue(s["blank_vs_null"])


class SettingControlDomTests(_Case):
    """실제 settings.catalog 행 모양으로 컨트롤을 만들고 변경 감지를 검증한다."""

    name = "settings_dom"

    def test_bool_renders_a_checkbox_not_a_text_box(self):
        c = self.result()["controls"][0]
        self.assertEqual(c["tag"], "INPUT")
        self.assertEqual(c["type"], "checkbox")
        self.assertEqual(c["dataType"], "boolean")
        self.assertFalse(c["checked"])

    def test_int_renders_a_bounded_number_input(self):
        c = self.result()["controls"][1]
        self.assertEqual(c["type"], "number")
        self.assertEqual(c["dataType"], "integer")
        self.assertEqual(c["value"], "10")

    def test_tier_set_renders_a_multi_select_with_current_members_selected(self):
        c = self.result()["controls"][2]
        self.assertEqual(c["tag"], "SELECT")
        self.assertTrue(c["multiple"])
        self.assertEqual(c["dataType"], "set")
        self.assertEqual(
            c["options"],
            [{"value": "t1", "selected": True},
             {"value": "t2", "selected": False},
             {"value": "t3", "selected": True}],
        )

    def test_csv_renders_a_multi_select_parsed_from_the_comma_string(self):
        c = self.result()["controls"][3]
        self.assertTrue(c["multiple"])
        self.assertEqual(
            c["options"],
            [{"value": "aurora-mysql", "selected": True},
             {"value": "aurora-postgresql", "selected": False},
             {"value": "rds-sqlserver", "selected": True}],
        )

    def test_enum_renders_a_single_select(self):
        c = self.result()["controls"][4]
        self.assertEqual(c["tag"], "SELECT")
        self.assertFalse(c["multiple"])
        self.assertEqual(c["dataType"], "enum")

    def test_locked_row_is_disabled_and_shows_a_readable_value(self):
        c = self.result()["controls"][5]
        self.assertTrue(c["disabled"])
        self.assertEqual(c["dataType"], "locked")
        self.assertEqual(c["value"], "(복합 값 - 콘솔에서 편집하지 않습니다)")
        self.assertIsNone(self.result()["locked_read"])

    def test_untouched_catalog_reports_no_changed_settings(self):
        """렌더 직후 아무것도 건드리지 않았으면 submit 대상이 0개여야 한다."""
        self.assertEqual(self.result()["changed_when_untouched"], {})

    def test_edits_are_collected_as_the_shapes_the_server_validates(self):
        changed = self.result()["changed_after_edit"]
        self.assertEqual(
            changed,
            {
                "ai_trigger.enabled": True,
                "grades.gold.tiers": ["t1", "t2"],
                "env.CLOUDWATCH_ENGINES": [
                    "aurora-mysql", "aurora-postgresql", "rds-sqlserver",
                ],
            },
        )


class TargetRemovalPayloadTests(unittest.TestCase):
    """service.py 는 삭제 payload 가 정확히 {operation, id} 가 아니면
    invalid_target_operation 으로 거부한다(set 비교). 키를 하나라도 더/덜 보내면 실패한다."""

    def _build(self, ids):
        body = build_fn("target-remove-form")
        js = ("const ids = " + json.dumps(ids) + ";\n"
              "function $(id) { return { value: ids[id] === undefined ? \"\" : ids[id] }; }\n"
              "const build = function" + body + ";\n"
              "let out;\n"
              "try { out = { ok: true, built: build() }; }\n"
              "catch (e) { out = { ok: false, message: e && e.message ? e.message : String(e) }; }\n"
              "JSON.stringify(out);\n")
        return run_snippet(js, scope=self.id())

    def test_removal_sends_exactly_operation_and_id(self):
        r = self._build({"t-remove-id": "db-prod-1", "t-remove-reason": "폐기 승인됨"})
        self.assertTrue(r["ok"], r.get("message"))
        self.assertEqual(r["built"]["payload"], {"operation": "remove", "id": "db-prod-1"})
        self.assertEqual(list(r["built"]["payload"].keys()), ["operation", "id"])

    def test_removal_does_not_send_target_or_defer_or_target_id(self):
        r = self._build({"t-remove-id": "db-prod-1", "t-remove-reason": "폐기 승인됨"})
        for rejected in ("target", "defer", "target_id"):
            self.assertNotIn(rejected, r["built"]["payload"])

    def test_removal_reason_travels_outside_the_payload(self):
        """사유는 payload 가 아니라 draft 봉투에 실린다. payload 에 섞이면 서버가 거부한다."""
        r = self._build({"t-remove-id": "db-prod-1", "t-remove-reason": "폐기 승인됨"})
        self.assertEqual(r["built"]["reason"], "폐기 승인됨")
        self.assertEqual(sorted(r["built"].keys()), ["payload", "reason"])

    def test_removal_without_a_selected_target_is_refused_before_the_request(self):
        r = self._build({"t-remove-id": "", "t-remove-reason": "사유"})
        self.assertFalse(r["ok"])
        self.assertEqual(r["message"], "해제할 대상을 선택하세요.")


class TargetRegisterPayloadTests(unittest.TestCase):
    """등록 payload 는 정확히 {operation, target} 이어야 한다."""

    def test_register_sends_exactly_operation_and_target(self):
        body = build_fn("target-register-form")
        ids = {"t-id": "db-prod-1", "t-host": "db.internal", "t-port": "3306",
               "t-database": "appdb", "t-secret": "dbops-db-prod-1", "t-engine": "aurora-mysql",
               "t-grade": "gold", "t-reason": "신규 등록 승인됨"}
        js = ("const ids = " + json.dumps(ids) + ";\n"
              "function $(id) { return { value: ids[id] === undefined ? \"\" : ids[id] }; }\n"
              "const build = function" + body + ";\n"
              "JSON.stringify(build());\n")
        built = run_snippet(js, scope=self.id())
        self.assertEqual(sorted(built.keys()), ["payload", "reason"])
        self.assertEqual(sorted(built["payload"].keys()), ["operation", "target"])
        self.assertEqual(built["payload"]["operation"], "register")
        self.assertEqual(built["payload"]["target"]["port"], 3306)


class PolicyMessageAfterReloadTests(_Case):
    """정책 초안 제출 후 submitDraft 안의 reload() 가 정책 행을 **교체**한다(복제가 아니다).
    1차 렌더의 msg 노드를 붙잡고 쓰면 문서에서 떼어진 노드에 써서 화면이 변하지 않는다.
    브라우저에서 SQLite 에는 초안이 생겼는데 msg--ok 가 안 떠서 타임아웃 난 바로 그 버그다."""

    name = "policy_msg"

    def test_policy_row_ids_come_from_the_server_identity_not_the_index(self):
        ids = self.result()["ids"]
        self.assertEqual(ids["stable_a"], "policy-msg-aurora-mysql--create_index")
        self.assertEqual(ids["stable_a"], ids["stable_a_again"])
        self.assertNotEqual(ids["stable_a"], ids["stable_b"])
        self.assertEqual(ids["submit_prefix"], "policy-submit-aurora-mysql--create_index")

    def test_ids_are_sanitized_to_dom_safe_characters(self):
        ids = self.result()["ids"]
        self.assertEqual(ids["sanitized"], "policy-msg-a_b_c--x_y_z")
        self.assertEqual(ids["missing"], "policy-msg---")

    def test_duplicate_identities_still_get_distinct_ids(self):
        ids = self.result()["ids"]
        self.assertEqual(ids["dup_first"], "policy-msg-aurora-mysql--create_index")
        self.assertEqual(ids["dup_second"], "policy-msg-aurora-mysql--create_index--2")

    def test_success_lands_on_the_rerendered_node_not_the_detached_one(self):
        r = self.result()["after_reload"]
        self.assertTrue(r["live_is_in_box"])
        self.assertFalse(r["detached_is_in_box"])
        self.assertIn("변경안 ch-1 생성", r["live_text"])
        self.assertEqual(r["live_class"], "msg msg--ok")
        self.assertFalse(r["live_hidden"])
        self.assertEqual(r["detached_text"], "")
        self.assertEqual(r["detached_class"], "")

    def test_error_path_also_targets_the_current_node(self):
        r = self.result()["error_path"]
        self.assertEqual(r["text"], "권한이 없습니다.")
        self.assertEqual(r["cls"], "msg msg--error")

    def test_empty_text_hides_the_message(self):
        r = self.result()["cleared"]
        self.assertEqual(r["text"], "")
        self.assertTrue(r["hidden"])

    def test_a_missing_id_is_a_noop_not_a_crash(self):
        self.assertTrue(self.result()["missing_id_is_a_noop"])


if __name__ == "__main__":
    unittest.main()
