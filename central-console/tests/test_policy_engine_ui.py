"""AI 조치 정책의 "DB 엔진별 구분" 회귀 — UI 선택/보존/잠김/payload + 백엔드 엔진 격리.

UI 부분은 재구현이 아니라 출하되는 web/app.js 를 ui_behavior_test.py 의 DOM 스텁 위에서
실제 부팅 경로(GET /api/session -> GET /api/state -> renderAll)로 평가한다.
fetch 는 이 테스트가 주는 응답만 돌려주는 스텁이라 네트워크도, 서버 프로세스도 만들지 않는다.

백엔드 부분은 임시 fixture 레포(실제 ai-agent/security 코드 + 시험용 정책/도구 파일)에서만
돌고, 작업 중인 레포 파일은 읽기만 한다. 오버레이 파일도 fixture 안에서만 만들어진다.
"""

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import fixture_paths

HERE = Path(__file__).resolve().parent
CONSOLE = HERE.parent
REPO = CONSOLE.parent
APP_JS = CONSOLE / "web" / "app.js"
sys.path.insert(0, str(CONSOLE))

from dbops_console import ai_bridge            # noqa: E402
from dbops_console.errors import ConsoleError  # noqa: E402
from dbops_console.service import Service      # noqa: E402
from dbops_console.store import Store          # noqa: E402

ADMIN = {"name": "administrator", "role": "admin"}

# ui_behavior_test.py 의 DOM 스텁과 JS 실행기 설정을 그대로 재사용한다(스텁을 두 벌 두지 않는다).
_FETCH_MARKER = ('function fetch() { return Promise.reject('
                 'new Error("network disabled in unit test")); }')

_PROGRAMMABLE_FETCH = """
var __calls = [];
function fetch(path, init) {
  __calls.push({ path: path, method: (init && init.method) || "GET",
                 body: (init && init.body) ? JSON.parse(init.body) : null });
  var reply = __routes(path, init);
  return Promise.resolve({
    ok: reply.status >= 200 && reply.status < 300,
    status: reply.status,
    headers: { get: function () { return "application/json"; } },
    json: function () { return Promise.resolve(reply.body); }
  });
}
"""


import functools


def _run_fixed(argv, **kwargs):
    """Run a test child process without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def _stub_module():
    path = HERE / "ui_behavior_test.py"
    spec = importlib.util.spec_from_file_location("_dbops_ui_dom_stub", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_STUB = _stub_module()
# Windows 배치 shim(node.cmd 등)은 PTY 안에서 멈춘다 — 실행 파일만 쓴다.
NODE = getattr(_STUB, "NODE", None)
if NODE and NODE.lower().endswith((".cmd", ".bat", ".ps1")):
    NODE = shutil.which("bun.exe") or shutil.which("node.exe")
TEST_TEMP = getattr(_STUB, "TEST_TEMP", Path.home() / ".aki/tmp/dbops-ui-tests")


def _harness():
    harness = _STUB.HARNESS
    if _FETCH_MARKER not in harness:
        raise AssertionError(
            "ui_behavior_test.py 의 fetch 스텁 문구가 바뀌었다. "
            "이 테스트의 _FETCH_MARKER 를 맞춰야 응답을 주입할 수 있다.")
    return harness.replace(_FETCH_MARKER, _PROGRAMMABLE_FETCH)


ROUTES = """
var __stateIndex = 0;
function __routes(path, init) {
  if (path === "/api/session") {
    return {status: 200, body: {user: __USER, csrf_token: "csrf-test", live_enabled: false}};
  }
  if (path === "/api/state") {
    var doc = __STATES[Math.min(__stateIndex, __STATES.length - 1)];
    __stateIndex += 1;
    return {status: 200, body: doc};
  }
  if (path === "/api/changes") {
    return {status: 200, body: {change: {id: "chg-1", status: "draft", requires_approval: true}}};
  }
  return {status: 200, body: {}};
}

/* 등록된 리스너를 직접 부른다 — DOM 스텁에는 이벤트 디스패치가 없다. */
function fire(node, type) {
  var listeners = (node && node._listeners && node._listeners[type]) || [];
  listeners.forEach(function (fn) { fn({preventDefault: function () {}, target: node}); });
  return listeners.length;
}
/* 비동기 경로(상태 재조회 등)를 기다린다 — 스텁 fetch 는 마이크로태스크로만 해소된다. */
function flush() {
  var chain = Promise.resolve();
  for (var i = 0; i < 80; i += 1) { chain = chain.then(function () {}); }
  return chain;
}
function byId(id) { return document.getElementById(id); }
function picker() { return byId("policy-engine"); }
function selectEngine(engine) { picker().value = engine; fire(picker(), "change"); }
function groupNodes() {
  return byId("policies-list").childNodes.filter(function (n) {
    return n.className === "policy-engine-group";
  });
}
function dumpGroups() {
  return groupNodes().map(function (node) {
    return {
      label: node.getAttribute("aria-label"),
      heading: (node.childNodes.filter(function (c) { return c.tagName === "H2"; })[0] || {}).textContent,
      hidden: node.hasAttribute("hidden"),
      rows: node.childNodes.filter(function (c) { return c.tagName === "ARTICLE"; }).map(function (row) {
        return {
          locked: row.className.indexOf("policy--locked") >= 0,
          forms: row.childNodes.filter(function (c) { return c.tagName === "FORM"; }).length,
          notes: row.childNodes.filter(function (c) { return (c.className || "").indexOf("notice") >= 0; })
            .map(function (c) { return c.textContent; }),
          text: row.textContent
        };
      })
    };
  });
}
function visibleEngines() {
  return groupNodes().filter(function (n) { return !n.hasAttribute("hidden"); })
    .map(function (n) { return n.getAttribute("aria-label"); });
}
function emptyNotice() {
  var node = byId("policy-engine-empty");
  return {hidden: node.hasAttribute("hidden"), text: node.textContent};
}
function rowForm(engine, action) {
  var select = byId("policy-mode-" + engine + "--" + action);
  if (select.tagName !== "SELECT") { return null; }
  var form = select.parentNode.parentNode.parentNode;
  return {select: select, reason: byId("policy-reason-" + engine + "--" + action),
          form: form, msg: byId("policy-msg-" + engine + "--" + action)};
}
function submitRow(engine, action, mode, reason) {
  var row = rowForm(engine, action);
  if (!row) { return {submitted: false, found: false, msg: "", msgClass: ""}; }
  if (mode !== null) { row.select.value = mode; }
  if (reason !== null) { row.reason.value = reason; }
  fire(row.form, "submit");
  return {submitted: true, found: true, msg: row.msg.textContent, msgClass: row.msg.className};
}
function drafts() {
  return __calls.filter(function (c) { return c.path === "/api/changes" && c.method === "POST"; });
}
"""


def policy(engine, action, mode, allowed, label=None, implemented=True, locked=None):
    return {"engine": engine, "action": action, "label": label or action, "mode": mode,
            "allowed_modes": list(allowed), "implemented": implemented, "locked_reason": locked}


# 같은 조치명(통계 갱신)이 두 엔진에 동시에 있고, 잠긴 조치와 engine="any" 버킷도 함께 있는 형태.
MIXED = [
    policy("mysql", "ANALYZE_TABLE", "approval", ["approval", "report_only"], "통계 갱신"),
    policy("mysql", "KILL_SESSION", "approval", ["approval", "report_only"], "세션 종료",
           locked="mandatory_approval"),
    policy("postgresql", "ANALYZE", "auto", ["auto", "approval", "report_only"], "통계 갱신"),
    policy("postgresql", "VACUUM_FULL", "blocked", [], "VACUUM FULL",
           implemented=False, locked="policy_blocked"),
    policy("any", "EXPLAIN", "auto", ["auto", "approval", "report_only"], "실행계획 조회"),
]
PG_ONLY = [p for p in MIXED if p["engine"] != "mysql"]


def state_doc(policies, revision=7):
    return {
        "revision": revision,
        "project": {},
        "sections": {"intervals": {}, "scripts": [], "targets": [], "settings": [],
                     "policies": policies, "connections": {}},
        "capabilities": {"targets": {}, "policies": {"modes": ["auto", "approval", "report_only"]}},
        "usage": {"status": "unavailable"},
        "executions": {"approvals_endpoint": "/api/execution-approvals"},
    }


_CACHE = {}


def run_ui(case, states=None, role="editor"):
    """부팅부터 상태 렌더까지 실제 app.js 를 돌리고 RESULT_FN() 의 JSON 을 돌려준다."""
    if NODE is None:
        raise unittest.SkipTest("bun/node 실행 파일을 찾을 수 없습니다 (배치 shim 은 쓰지 않습니다)")
    docs = [state_doc(MIXED)] if states is None else [state_doc(p) for p in states]
    prelude = ("var __USER = %s;\nvar __STATES = %s;\n"
               % (json.dumps({"name": "author", "role": role}),
                  json.dumps(docs, ensure_ascii=False)))
    key = (prelude, case)
    if key in _CACHE:
        return _CACHE[key]
    harness = _harness().replace("__SRC__", APP_JS.read_text(encoding="utf-8"))
    # 부팅은 비동기다. 결과를 읽기 전에 마이크로태스크를 충분히 비운다.
    harness = harness.replace(
        "JSON.stringify(RESULT_FN());",
        "(async function () { for (var i = 0; i < 80; i += 1) { await Promise.resolve(); }"
        " var out = RESULT_FN();"
        " if (out && typeof out.then === \"function\") { out = await out; }"
        " return JSON.stringify(out); })();")
    script = prelude + ROUTES + "\n" + case + "\n" + harness
    wrapper = ("const vm = require(\"vm\");\n"
               "const ctx = vm.createContext({ console, URL, Promise, JSON, require, process });\n"
               "const out = vm.runInContext(" + json.dumps(script) + ", ctx);\n"
               "Promise.resolve(out).then(s => process.stdout.write(s),"
               " e => { console.error(e && e.stack ? e.stack : String(e)); process.exit(3); });\n")
    # run_ui 는 (prelude, case) 쌍마다 한 번만 실행되고 _CACHE 에 저장된다(아래).
    # scope 는 그 내용 자체의 해시이므로 어떤 테스트가 먼저/나중에 run_ui 를 부르든
    # 항상 같은 (scope, index) 조합으로 귀결된다(호출 순서 무관, 콘텐츠 결정적).
    scope = "run_ui-" + hashlib.sha256((prelude + case).encode("utf-8")).hexdigest()[:16]
    tmp_path = fixture_paths.cjs_file(TEST_TEMP, scope=scope)
    try:
        with open(tmp_path, "w", encoding="utf-8") as handle:
            handle.write(wrapper)
        proc = _run_fixed([NODE, tmp_path], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=180)
        if proc.returncode != 0:
            raise AssertionError("JS 실행 실패:\n" + proc.stdout + "\n" + proc.stderr)
        result = json.loads(proc.stdout)
    finally:
        os.unlink(tmp_path)
    _CACHE[key] = result
    return result


BOOTED = """
function RESULT_FN() {
  return {
    view: document.body.getAttribute("data-view"),
    boot: byId("boot-text").textContent + " | " + byId("boot-sub").textContent,
    options: picker().options.map(function (o) { return {value: o.value, text: o.textContent}; }),
    selected: picker().value,
    scope: byId("policy-scope").textContent,
    groups: dumpGroups(),
    visible: visibleEngines(),
    empty: emptyNotice()
  };
}
"""


class EnginePickerTests(unittest.TestCase):
    """엔진 선택 UI 가 서버가 보고한 정책만으로 만들어지는지."""

    @classmethod
    def setUpClass(cls):
        cls.out = run_ui(BOOTED)

    def test_booting_reaches_the_console_not_an_error_pane(self):
        self.assertEqual(self.out["view"], "console", self.out["boot"])

    def test_picker_offers_all_engines_view_plus_each_engine_with_counts(self):
        values = [o["value"] for o in self.out["options"]]
        self.assertEqual(values[0], "__all__")
        for engine in ("mysql", "postgresql", "redis", "sqlserver", "oracle", "dynamodb"):
            self.assertIn(engine, values)
        self.assertIn("any", values)
        text = dict((o["value"], o["text"]) for o in self.out["options"])
        self.assertIn("(2)", text["mysql"])
        self.assertIn("(2)", text["postgresql"])
        self.assertIn("(0)", text["sqlserver"])
        self.assertIn("(1)", text["any"])

    def test_default_selection_is_a_real_engine_not_the_any_bucket(self):
        self.assertEqual(self.out["selected"], "mysql")

    def test_each_engine_gets_its_own_labelled_group(self):
        self.assertEqual([g["label"] for g in self.out["groups"]],
                         ["MySQL 조치 정책", "PostgreSQL 조치 정책", "공통·엔진 미지정 조치 정책"])
        self.assertEqual([g["heading"] for g in self.out["groups"]],
                         ["MySQL", "PostgreSQL", "공통·엔진 미지정"])

    def test_only_the_selected_engine_group_is_visible(self):
        self.assertEqual(self.out["visible"], ["MySQL 조치 정책"])

    def test_scope_line_counts_only_the_selected_engine(self):
        self.assertIn("MySQL", self.out["scope"])
        self.assertIn("정책 2개", self.out["scope"])
        self.assertNotIn("전체 엔진", self.out["scope"])

    def test_no_empty_notice_when_the_selected_engine_has_policies(self):
        self.assertTrue(self.out["empty"]["hidden"])


SELECTED = """
function RESULT_FN() {
  var out = {};
  ["postgresql", "__all__", "sqlserver", "any", "mysql"].forEach(function (engine) {
    selectEngine(engine);
    out[engine] = {selected: picker().value, scope: byId("policy-scope").textContent,
                   visible: visibleEngines(), empty: emptyNotice()};
  });
  return out;
}
"""


class EngineSelectionTests(unittest.TestCase):
    """선택을 바꿀 때 보이는 범위와 설명이 선택과 일치하는지."""

    @classmethod
    def setUpClass(cls):
        cls.out = run_ui(SELECTED)

    def test_selecting_postgresql_shows_only_postgresql(self):
        row = self.out["postgresql"]
        self.assertEqual(row["visible"], ["PostgreSQL 조치 정책"])
        self.assertIn("PostgreSQL", row["scope"])

    def test_selecting_mysql_shows_only_mysql(self):
        self.assertEqual(self.out["mysql"]["visible"], ["MySQL 조치 정책"])

    def test_all_engines_view_shows_every_group(self):
        row = self.out["__all__"]
        self.assertEqual(row["visible"], ["MySQL 조치 정책", "PostgreSQL 조치 정책",
                                          "공통·엔진 미지정 조치 정책"])
        self.assertIn("전체 엔진", row["scope"])
        self.assertIn("정책 5개", row["scope"])
        self.assertTrue(row["empty"]["hidden"])

    def test_engine_without_policies_says_so_instead_of_showing_nothing(self):
        row = self.out["sqlserver"]
        self.assertEqual(row["visible"], [])
        self.assertFalse(row["empty"]["hidden"])
        self.assertIn("SQL Server", row["empty"]["text"])
        self.assertIn("가정하지 않습니다", row["empty"]["text"])
        self.assertIn("정책 0개", row["scope"])

    def test_any_bucket_is_not_presented_as_engine_support(self):
        row = self.out["any"]
        self.assertEqual(row["visible"], ["공통·엔진 미지정 조치 정책"])
        self.assertIn("엔진 미지정", row["scope"])

    def test_empty_notice_is_hidden_again_after_picking_a_real_engine(self):
        self.assertTrue(self.out["mysql"]["empty"]["hidden"])


KEEP = """
async function RESULT_FN() {
  var out = {};
  selectEngine("postgresql");
  out.before = {selected: picker().value, visible: visibleEngines()};
  fire(byId("btn-reload"), "click");
  await flush();
  out.reloads = __calls.filter(function (c) { return c.path === "/api/state"; }).length;
  out.after = {selected: picker().value, visible: visibleEngines(),
               scope: byId("policy-scope").textContent};
  return out;
}
"""

DISAPPEAR = """
async function RESULT_FN() {
  var out = {};
  selectEngine("mysql");
  out.before = picker().value;
  fire(byId("btn-reload"), "click");
  await flush();
  out.after = {selected: picker().value, visible: visibleEngines(),
               scope: byId("policy-scope").textContent, empty: emptyNotice(),
               options: picker().options.map(function (o) { return o.value; })};
  return out;
}
"""


class SelectionIsKeptTests(unittest.TestCase):
    """상태를 다시 읽어 목록을 재렌더링해도 운영자가 고른 엔진이 유지되는지."""

    def test_selection_survives_a_state_reload(self):
        out = run_ui(KEEP)
        self.assertEqual(out["before"]["selected"], "postgresql")
        # 재렌더링이 실제로 일어났는지 먼저 확인한 뒤 선택 보존을 본다.
        self.assertGreaterEqual(out["reloads"], 2)
        self.assertEqual(out["after"]["selected"], "postgresql")
        self.assertEqual(out["after"]["visible"], ["PostgreSQL 조치 정책"])
        self.assertIn("PostgreSQL", out["after"]["scope"])

    def test_selection_is_not_silently_moved_when_the_engine_loses_its_policies(self):
        out = run_ui(DISAPPEAR, states=[MIXED, PG_ONLY])
        self.assertEqual(out["before"], "mysql")
        # 다른 엔진의 정책으로 조용히 넘기지 않는다 — 선택은 유지하고 비었다고 말한다.
        self.assertEqual(out["after"]["selected"], "mysql")
        self.assertEqual(out["after"]["visible"], [])
        self.assertFalse(out["after"]["empty"]["hidden"])
        self.assertIn("MySQL", out["after"]["empty"]["text"])
        self.assertIn("정책 0개", out["after"]["scope"])
        self.assertIn("mysql", out["after"]["options"])

    def test_first_render_defaults_to_an_engine_that_has_policies(self):
        out = run_ui(BOOTED, states=[PG_ONLY])
        self.assertEqual(out["selected"], "postgresql")
        self.assertEqual(out["visible"], ["PostgreSQL 조치 정책"])


LOCKED = """
function RESULT_FN() {
  selectEngine("__all__");
  var out = {groups: dumpGroups()};
  out.mysql_kill_form = rowForm("mysql", "KILL_SESSION") !== null;
  out.mysql_kill_modes = out.mysql_kill_form ? rowForm("mysql", "KILL_SESSION").select.options.map(o => o.value) : [];
  out.pg_vacuum_form = rowForm("postgresql", "VACUUM_FULL") !== null;
  out.pg_analyze_form = rowForm("postgresql", "ANALYZE") !== null;
  selectEngine("mysql");
  out.mysql_scope = byId("policy-scope").textContent;
  selectEngine("postgresql");
  out.pg_scope = byId("policy-scope").textContent;
  return out;
}
"""


class LockedActionTests(unittest.TestCase):
    """잠긴 조치는 엔진별 화면에서도 모드 폼을 주지 않고 사유를 보여주는지."""

    @classmethod
    def setUpClass(cls):
        cls.out = run_ui(LOCKED)
        cls.rows = {}
        for group in cls.out["groups"]:
            cls.rows[group["label"]] = group["rows"]

    def row(self, label, action):
        found = [r for r in self.rows[label] if ("조치 " + action) in r["text"]]
        self.assertEqual(len(found), 1, action)
        return found[0]

    def test_mandatory_approval_allows_restriction_but_never_auto(self):
        row = self.row("MySQL 조치 정책", "KILL_SESSION")
        self.assertFalse(row["locked"])
        self.assertEqual(row["forms"], 1)
        self.assertTrue(any("승인 필수" in n and "자동 실행으로 변경할 수 없습니다" in n for n in row["notes"]), row["notes"])
        self.assertTrue(self.out["mysql_kill_form"])
        self.assertEqual(self.out["mysql_kill_modes"], ["approval", "report_only"])

    def test_unimplemented_row_is_locked_and_not_shown_as_supported(self):
        row = self.row("PostgreSQL 조치 정책", "VACUUM_FULL")
        self.assertTrue(row["locked"])
        self.assertEqual(row["forms"], 0)
        self.assertIn("미구현", row["text"])
        self.assertFalse(self.out["pg_vacuum_form"])

    def test_editable_row_still_gets_a_form(self):
        row = self.row("PostgreSQL 조치 정책", "ANALYZE")
        self.assertFalse(row["locked"])
        self.assertEqual(row["forms"], 1)
        self.assertTrue(self.out["pg_analyze_form"])

    def test_locked_rows_are_excluded_from_the_editable_count_per_engine(self):
        # MySQL 승인 필수는 approval/report_only 설정 가능, PostgreSQL 미구현 조치는 잠금 유지.
        self.assertIn("정책 2개", self.out["mysql_scope"])
        self.assertIn("변경 가능한 조치 2개", self.out["mysql_scope"])
        self.assertIn("정책 2개", self.out["pg_scope"])
        self.assertIn("변경 가능한 조치 1개", self.out["pg_scope"])


PAYLOAD = """
function RESULT_FN() {
  var out = {};
  selectEngine("__all__");
  out.pg = submitRow("postgresql", "ANALYZE", "report_only", "PG 통계 갱신만 제한");
  out.mysql = submitRow("mysql", "ANALYZE_TABLE", "report_only", "MySQL 통계 갱신만 제한");
  out.drafts = drafts().map(function (c) { return c.body; });
  return out;
}
"""

REFUSED = """
function RESULT_FN() {
  var out = {};
  selectEngine("postgresql");
  out.same_mode = submitRow("postgresql", "ANALYZE", "auto", "현재 모드와 동일");
  out.no_reason = submitRow("postgresql", "ANALYZE", "report_only", "   ");
  out.drafts = drafts().length;
  return out;
}
"""


class DraftPayloadTests(unittest.TestCase):
    """제출 payload 가 그 행의 엔진·조치를 그대로 담는지(엔진 혼선 방지)."""

    @classmethod
    def setUpClass(cls):
        cls.out = run_ui(PAYLOAD)

    def test_each_row_sends_its_own_engine_and_action(self):
        bodies = self.out["drafts"]
        self.assertEqual(len(bodies), 2)
        self.assertEqual(bodies[0]["payload"],
                         {"engine": "postgresql", "action": "ANALYZE", "mode": "report_only"})
        self.assertEqual(bodies[1]["payload"],
                         {"engine": "mysql", "action": "ANALYZE_TABLE", "mode": "report_only"})

    def test_draft_envelope_carries_section_revision_and_reason(self):
        body = self.out["drafts"][0]
        self.assertEqual(body["section"], "policies")
        self.assertEqual(body["base_revision"], 7)
        self.assertEqual(body["reason"], "PG 통계 갱신만 제한")
        self.assertEqual(sorted(body), ["base_revision", "payload", "reason", "section"])

    def test_payload_has_no_extra_keys_the_server_would_reject(self):
        for body in self.out["drafts"]:
            self.assertEqual(sorted(body["payload"]), ["action", "engine", "mode"])

    def test_same_action_label_on_two_engines_does_not_collide_in_the_dom(self):
        self.assertTrue(self.out["pg"]["found"])
        self.assertTrue(self.out["mysql"]["found"])
        self.assertEqual([b["payload"]["engine"] for b in self.out["drafts"]],
                         ["postgresql", "mysql"])


class DraftRefusalTests(unittest.TestCase):
    """서버에 보내기 전에 막아야 하는 입력."""

    @classmethod
    def setUpClass(cls):
        cls.out = run_ui(REFUSED)

    def test_same_mode_is_refused_locally(self):
        self.assertIn("같습니다", self.out["same_mode"]["msg"])

    def test_blank_reason_is_refused_locally(self):
        self.assertIn("사유", self.out["no_reason"]["msg"])

    def test_no_request_is_sent_for_refused_input(self):
        self.assertEqual(self.out["drafts"], 0)


VIEWER = """
function RESULT_FN() {
  selectEngine("__all__");
  return {groups: dumpGroups(), visible: visibleEngines(),
          scope: byId("policy-scope").textContent,
          form: rowForm("postgresql", "ANALYZE") !== null};
}
"""


class ViewerRoleTests(unittest.TestCase):
    """조회자는 엔진별 구분은 그대로 보되 모드 변경 폼은 받지 않는다."""

    @classmethod
    def setUpClass(cls):
        cls.out = run_ui(VIEWER, role="viewer")

    def test_groups_are_still_split_by_engine(self):
        self.assertEqual(self.out["visible"], ["MySQL 조치 정책", "PostgreSQL 조치 정책",
                                               "공통·엔진 미지정 조치 정책"])

    def test_no_mode_form_is_offered(self):
        self.assertFalse(self.out["form"])
        for group in self.out["groups"]:
            for row in group["rows"]:
                self.assertEqual(row["forms"], 0)

    def test_editable_count_is_zero_for_a_viewer(self):
        self.assertIn("변경 가능한 조치 0개", self.out["scope"])


# ─────────────────────────────────────────────────────────────────────────────
# 백엔드: 엔진 격리 (실제 ai-agent/security/console_policy.py)
# ─────────────────────────────────────────────────────────────────────────────
ENGINE_LISTS_POLICY = """
mysql:
  auto:
    - ANALYZE_TABLE
  approval:
    - KILL_SESSION
  blocked:
    - DROP_TABLE
postgresql:
  auto:
    - ANALYZE
    - VACUUM_ANALYZE
  approval:
    - CREATE_INDEX
  blocked:
    - DROP_TABLE
"""

RISK_LEVELS_POLICY = """
risk_levels:
  LOW:
    - ANALYZE
    - ANALYZE_TABLE
    - EXPLAIN
  HIGH:
    - DROP_TABLE
execution_policy:
  auto_execute:
    - LOW
  requires_approval:
    - MEDIUM
  blocked:
    - HIGH
"""

# implemented 판정은 ai-agent/tools/*.py 의 게이트 호출 스캔이다. import 되지 않는 스캔용 파일.
TOOLS_SRC = '''"""시험용 도구 — 게이트 호출 스캔 대상(실행/임포트되지 않는다)."""
def mysql_analyze():
    require_action_allowed("mysql", "ANALYZE_TABLE")
def mysql_kill():
    require_approval("mysql", "KILL_SESSION")
def pg_analyze():
    require_action_allowed("postgresql", "ANALYZE")
def pg_vacuum_analyze():
    require_action_allowed("postgresql", "VACUUM_ANALYZE")
def pg_explain():
    require_action_allowed("postgresql", "EXPLAIN")
'''


def make_repo(tmpdir, policy_yaml):
    """임시 fixture 레포. 실제 security 코드 + 시험용 정책/도구 파일만 담는다."""
    repo = Path(tmpdir) / "repo"
    (repo / "ai-agent" / "policy").mkdir(parents=True)
    (repo / "ai-agent" / "tools").mkdir(parents=True)
    (repo / "ai-agent" / "config").mkdir(parents=True)
    shutil.copytree(REPO / "ai-agent" / "security", repo / "ai-agent" / "security")
    (repo / "ai-agent" / "policy" / "action_policy.yaml").write_text(policy_yaml, encoding="utf-8")
    (repo / "ai-agent" / "tools" / "fixture_tools.py").write_text(TOOLS_SRC, encoding="utf-8")
    return repo


def modes_of(repo, overlay=None):
    return {(r["engine"], r["action"]): r["mode"]
            for r in ai_bridge.policy_sections(repo, overlay_path=overlay)}


class EngineIsolationPlanTests(unittest.TestCase):
    """엔진별 계획이 다른 엔진의 모드를 건드리지 않는지."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = make_repo(self.tmp.name, ENGINE_LISTS_POLICY)
        self.cp = ai_bridge.console_policy_module(self.repo)

    def overlay(self, modes):
        path = Path(self.tmp.name) / "overlay.yaml"
        path.write_text(self.cp.overlay_text(self.cp.overlay_document(modes)), encoding="utf-8")
        return path

    def test_catalog_reports_engine_and_action_for_every_row(self):
        rows = ai_bridge.policy_sections(self.repo)
        self.assertTrue(rows)
        for row in rows:
            self.assertIn(row["engine"], self.cp.KNOWN_ENGINES + (self.cp.ENGINE_ANY,))
            self.assertTrue(row["action"])

    def test_plan_writes_only_the_requested_engine_key(self):
        plan = ai_bridge.plan_policy_change(
            self.repo, {"engine": "mysql", "action": "ANALYZE_TABLE", "mode": "report_only"})
        self.assertEqual(plan["overlay_document"]["engines"],
                         {"mysql": {"ANALYZE_TABLE": "report_only"}})
        self.assertEqual([d["engine"] for d in plan["diff"]], ["mysql"])

    def test_plan_keeps_the_other_engine_entry_that_already_exists(self):
        existing = self.overlay({("postgresql", "ANALYZE"): "approval"})
        plan = ai_bridge.plan_policy_change(
            self.repo, {"engine": "mysql", "action": "ANALYZE_TABLE", "mode": "report_only"},
            overlay_path=existing)
        self.assertEqual(plan["overlay_document"]["engines"],
                         {"mysql": {"ANALYZE_TABLE": "report_only"},
                          "postgresql": {"ANALYZE": "approval"}})

    def test_restricting_one_engine_leaves_the_other_engine_mode_unchanged(self):
        before = modes_of(self.repo)
        after = modes_of(self.repo, self.overlay({("mysql", "ANALYZE_TABLE"): "report_only"}))
        self.assertEqual(before[("mysql", "ANALYZE_TABLE")], "auto")
        self.assertEqual(after[("mysql", "ANALYZE_TABLE")], "report_only")
        # 관리 오버레이는 목록 밖 조치를 report_only 기본으로 바꾼다 — 기존 'auto' 였던 행만 변경, 더 허용되는 행은 없다.
        changed = sorted(key for key in after if after[key] != before.get(key))
        self.assertIn(("mysql", "ANALYZE_TABLE"), changed)
        for key in changed:
            self.assertEqual(after[key], "report_only", key)
            self.assertNotEqual(before[key], "report_only", key)

    def test_same_action_name_on_another_engine_is_not_in_the_catalog(self):
        # mysql 에는 ANALYZE(PG 전용)가 없다 — 없는 조치를 지원한다고 받아주지 않는다.
        with self.assertRaises(ValueError):
            ai_bridge.validate_policy_change(
                self.repo, {"engine": "mysql", "action": "ANALYZE", "mode": "report_only"})

    def test_blanket_any_engine_overlay_is_not_loadable(self):
        # 모든 엔진을 한 번에 제한하는 오버레이는 검증에서 막힌다(엔진 구분이 깨지지 않게).
        with self.assertRaises(self.cp.OverlayError):
            self.cp.validate_overlay_document(
                {"version": 1, "engines": {"any": {"ANALYZE": "report_only"}}})

    def test_unknown_engine_is_refused_by_the_overlay_validator(self):
        with self.assertRaises(self.cp.OverlayError):
            self.cp.validate_overlay_document(
                {"version": 1, "engines": {"cassandra": {"ANALYZE": "report_only"}}})


class EngineAnyBucketTests(unittest.TestCase):
    """엔진 차원이 없는 risk_levels 스키마에서도 저장 키는 엔진별로 분리되는지."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = make_repo(self.tmp.name, RISK_LEVELS_POLICY)

    def test_catalog_has_an_any_bucket_and_implemented_engine_rows(self):
        rows = modes_of(self.repo)
        self.assertIn(("any", "ANALYZE"), rows)
        self.assertIn(("postgresql", "ANALYZE"), rows)
        self.assertIn(("mysql", "ANALYZE_TABLE"), rows)

    def test_change_on_one_engine_is_stored_under_that_engine_not_any(self):
        plan = ai_bridge.plan_policy_change(
            self.repo, {"engine": "postgresql", "action": "ANALYZE", "mode": "report_only"})
        self.assertEqual(plan["overlay_document"]["engines"],
                         {"postgresql": {"ANALYZE": "report_only"}})
        overlay = Path(self.tmp.name) / "overlay.yaml"
        overlay.write_text(plan["overlay_text"], encoding="utf-8")
        after = modes_of(self.repo, overlay)
        self.assertEqual(after[("postgresql", "ANALYZE")], "report_only")
        # 콘솔 관리 오버레이(managed:true)는 목록에 없는 조치의 기본을 report_only 로 둔다(명시 경계).
        self.assertEqual(after[("mysql", "ANALYZE_TABLE")], "report_only")
        # any 는 실행 가능한 행이 아닌 스키마 버킷이라 managed 기본이 적용되지 않는다.
        self.assertEqual(after[("any", "ANALYZE")], "auto")


class EngineIsolationSaveTests(unittest.TestCase):
    """초안 → 승인 → 로컬 저장을 두 엔진에 연달아 해도 서로 덮어쓰지 않는지."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = make_repo(self.tmp.name, ENGINE_LISTS_POLICY)
        self.store = Store(Path(self.tmp.name) / "state/state.db", self.repo)
        self.app = Service(self.repo, self.store)
        self.overlay = self.repo / "ai-agent" / "config" / "console_action_overrides.yaml"

    def draft(self, engine, action, mode, reason="엔진별 정책 시험 저장"):
        return self.app.draft(ADMIN, {"section": "policies",
                                      "payload": {"engine": engine, "action": action, "mode": mode},
                                      "base_revision": self.store.revision(), "reason": reason})

    def save(self, engine, action, mode):
        change = self.draft(engine, action, mode)
        self.app.approve(ADMIN, change["id"], {"reason": "검토 완료"})
        return self.app.apply(ADMIN, change["id"], {"reason": "로컬 저장"})

    def document(self):
        import yaml
        return yaml.safe_load(self.overlay.read_text(encoding="utf-8"))

    def test_draft_alone_writes_nothing(self):
        self.draft("mysql", "ANALYZE_TABLE", "report_only")
        self.assertFalse(self.overlay.exists())

    def test_saving_two_engines_keeps_both_entries(self):
        first = self.save("mysql", "ANALYZE_TABLE", "report_only")
        self.assertEqual(first["status"], "saved_local")
        self.assertEqual(self.document()["engines"], {"mysql": {"ANALYZE_TABLE": "report_only"}})
        self.save("postgresql", "ANALYZE", "approval")
        self.assertEqual(self.document()["engines"],
                         {"mysql": {"ANALYZE_TABLE": "report_only"},
                          "postgresql": {"ANALYZE": "approval"}})

    def test_saved_change_is_not_claimed_as_applied_to_the_runtime(self):
        result = self.save("mysql", "ANALYZE_TABLE", "report_only")
        self.assertEqual(result["live_status"], "not_applied")
        rows = modes_of(self.repo)
        self.assertEqual(rows[("mysql", "ANALYZE_TABLE")], "report_only")
        # managed 기본: 목록에 없는 조치는 report_only (더 제한적으로만 바뀐다)
        self.assertEqual(rows[("postgresql", "ANALYZE")], "report_only")
        self.assertTrue(self.document().get("managed"))

    def test_engine_alias_payload_is_refused_instead_of_guessed(self):
        # 서버는 정규화된 별칭을 카탈로그 행과 매칭하지 않는다 — 추측 대신 거부(fail-closed).
        with self.assertRaises(ConsoleError) as ctx:
            self.draft("aurora-mysql", "ANALYZE_TABLE", "report_only", "별칭 엔진 거부 확인")
        self.assertEqual(ctx.exception.code, "invalid_policy")

    def test_unknown_engine_payload_is_refused(self):
        with self.assertRaises(ConsoleError):
            self.draft("cassandra", "ANALYZE_TABLE", "report_only", "미지원 엔진 거부 확인")


if __name__ == "__main__":
    unittest.main()
