"""구현 조치 스캐너(console_policy.implemented_actions) 회귀 — 인자 오분류 제거.

스캐너는 ai-agent/tools/*.py 의 게이트 호출에서 "실제로 전달되는 엔진·액션"만 읽어야 한다.
괄호 안의 모든 문자열을 액션으로 보면 params 딕셔너리의 키(schema/table/sql/...)가
조치로 등록되고, 그 가짜 조치가 카탈로그를 채워 실제 조치를 가린다.

이 테스트는 조치를 늘리거나 권한을 완화하지 않는다. 오분류가 사라지는지, 그리고 실제
호출 형태(위치 인자·키워드·삼항식·속성 호출)가 그대로 잡히는지만 본다.
"""

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONSOLE = HERE.parent
REPO = CONSOLE.parent
sys.path.insert(0, str(CONSOLE))

from dbops_console import ai_bridge  # noqa: E402

# 실제 호출부에서 params 딕셔너리 키로 쓰이는 이름들 — 조치가 아니다.
PARAM_TOKENS = {"SCHEMA", "TABLE", "COLUMNS", "SQL", "INDEX_NAME",
                "CONCURRENTLY", "UNIQUE", "THREAD_ID", "APPROVAL_ID"}

POLICY_YAML = """
mysql:
  auto:
    - ANALYZE_TABLE
  approval:
    - KILL_SESSION
    - OPTIMIZE_TABLE
postgresql:
  auto:
    - ANALYZE
    - CREATE_INDEX_CONCURRENTLY
  approval:
    - CREATE_INDEX
    - EXPLAIN_ANALYZE
"""

# 실제 도구 코드에서 쓰이는 호출 형태를 한 파일에 모았다(임포트되지 않는 스캔 대상).
TOOLS_SRC = '''"""시험용 도구 — 게이트 호출 스캔 대상(실행/임포트되지 않는다).

docstring 안의 require_action_allowed("mysql", "DROP_TABLE") 는 호출이 아니다.
"""
import security.action_guard as guard
from security.action_guard import require_action_allowed, require_approval

SAMPLE_TEXT = 'require_action_allowed("postgresql", "TRUNCATE")'


def pg_create_index(schema, table, columns, index_name, concurrently):
    """삼항식으로 액션을 고르고 params 에 소문자 키를 넘기는 실제 형태."""
    return require_action_allowed(
        "postgresql",
        ("CREATE_INDEX_CONCURRENTLY" if concurrently else "CREATE_INDEX"),
        {"schema": schema, "table": table, "columns": list(columns),
         "index_name": index_name, "concurrently": concurrently},
        approval_id=None)


def mysql_analyze(schema_name, table_name, approval_id=None):
    return require_action_allowed("mysql", "ANALYZE_TABLE",
                                  {"schema": schema_name, "table": table_name},
                                  approval_id=approval_id)


def mysql_kill_by_keyword(thread_id, approval_id=None):
    """엔진·액션을 키워드로 넘기는 형태."""
    return require_action_allowed(engine="mysql", action="KILL_SESSION",
                                  params={"thread_id": thread_id},
                                  approval_id=approval_id)


def pg_explain_analyze(sql, token):
    """필수 승인 게이트. 액션은 키워드 + 삼항식."""
    return require_approval("postgresql",
                            action=("EXPLAIN_ANALYZE" if sql else "EXPLAIN"),
                            params={"sql": sql}, approval_id=token)


def pg_analyze_via_attribute(schema):
    """모듈 속성으로 부르는 형태."""
    return guard.require_action_allowed("postgresql", "ANALYZE", {"schema": schema})


def dynamic_action(engine, action_name):
    """정적으로 알 수 없는 값 — 지원으로 세지 않는다."""
    return require_action_allowed(engine, action_name, {"table": "orders"})


def formatted_action(suffix):
    return require_action_allowed("mysql", f"ANALYZE_{suffix}", {"table": "t"})


def unknown_engine(table):
    return require_action_allowed("cassandra", "ANALYZE_TABLE", {"table": table})


def lowercase_literal(table):
    """소문자 리터럴은 액션명이 아니다(인자 이름을 대문자로 승격하지 않는다)."""
    return require_action_allowed("mysql", "optimize_table", {"table": table})
'''

BROKEN_SRC = '''"""해석되지 않는 파일 — 임포트조차 되지 않으므로 실행 경로가 아니다."""
def broken(
    require_action_allowed("mysql", "DROP_TABLE")
'''


def make_repo(tmpdir, tools=None, policy=POLICY_YAML):
    """임시 fixture 레포. 실제 security 코드 + 시험용 정책/도구 파일만 담는다."""
    repo = Path(tmpdir) / "repo"
    (repo / "ai-agent" / "policy").mkdir(parents=True)
    (repo / "ai-agent" / "tools").mkdir(parents=True)
    shutil.copytree(REPO / "ai-agent" / "security", repo / "ai-agent" / "security")
    (repo / "ai-agent" / "policy" / "action_policy.yaml").write_text(policy, encoding="utf-8")
    for name, text in (tools or {"fixture_tools.py": TOOLS_SRC}).items():
        (repo / "ai-agent" / "tools" / name).write_text(text, encoding="utf-8")
    return repo


class ScannerArgumentTests(unittest.TestCase):
    """게이트 호출의 엔진·액션 인자만 조치로 등록되는지."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.repo = make_repo(cls.tmp.name)
        cls.cp = ai_bridge.console_policy_module(cls.repo)
        cls.found = cls.cp.implemented_actions(cls.repo)

    def test_param_dict_keys_are_not_registered_as_actions(self):
        bogus = sorted(action for (_, action) in self.found if action in PARAM_TOKENS)
        self.assertEqual(bogus, [])

    def test_only_the_real_engine_action_pairs_are_found(self):
        self.assertEqual(sorted(self.found), [
            ("mysql", "ANALYZE_TABLE"),
            ("mysql", "KILL_SESSION"),
            ("postgresql", "ANALYZE"),
            ("postgresql", "CREATE_INDEX"),
            ("postgresql", "CREATE_INDEX_CONCURRENTLY"),
            ("postgresql", "EXPLAIN"),
            ("postgresql", "EXPLAIN_ANALYZE"),
        ])

    def test_ternary_action_counts_both_branches(self):
        # 두 분기 모두 실제로 전달되는 값이므로 둘 다 구현으로 본다.
        self.assertIn(("postgresql", "CREATE_INDEX"), self.found)
        self.assertIn(("postgresql", "CREATE_INDEX_CONCURRENTLY"), self.found)
        self.assertIn(("postgresql", "EXPLAIN"), self.found)
        self.assertIn(("postgresql", "EXPLAIN_ANALYZE"), self.found)

    def test_keyword_engine_and_action_are_read(self):
        self.assertIn(("mysql", "KILL_SESSION"), self.found)

    def test_attribute_style_call_is_read(self):
        self.assertIn(("postgresql", "ANALYZE"), self.found)
        self.assertIn("fixture_tools.py", self.found[("postgresql", "ANALYZE")]["tools"])

    def test_require_approval_marks_mandatory_approval(self):
        self.assertTrue(self.found[("postgresql", "EXPLAIN_ANALYZE")]["mandatory_approval"])
        self.assertTrue(self.found[("postgresql", "EXPLAIN")]["mandatory_approval"])
        self.assertFalse(self.found[("mysql", "ANALYZE_TABLE")]["mandatory_approval"])

    def test_dynamic_and_formatted_arguments_are_not_support_claims(self):
        actions = {action for (_, action) in self.found}
        self.assertNotIn("ANALYZE_", actions)
        for action in actions:
            self.assertTrue(self.cp._ACTION_RE.match(action), action)

    def test_unknown_engine_literal_is_skipped(self):
        self.assertEqual([key for key in self.found if key[0] not in self.cp.KNOWN_ENGINES], [])

    def test_lowercase_literal_is_not_promoted_to_an_action(self):
        self.assertNotIn(("mysql", "OPTIMIZE_TABLE"), self.found)

    def test_gate_call_inside_a_docstring_or_string_is_not_a_call(self):
        self.assertNotIn(("mysql", "DROP_TABLE"), self.found)
        self.assertNotIn(("postgresql", "TRUNCATE"), self.found)


class ScannerFileLevelTests(unittest.TestCase):
    """파일 단위 동작 — 해석 실패는 건너뛰고 나머지는 계속 스캔한다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_unparseable_file_is_skipped_without_losing_the_others(self):
        repo = make_repo(self.tmp.name, tools={"broken_tools.py": BROKEN_SRC,
                                               "fixture_tools.py": TOOLS_SRC})
        cp = ai_bridge.console_policy_module(repo)
        found = cp.implemented_actions(repo)
        self.assertIn(("mysql", "ANALYZE_TABLE"), found)
        self.assertNotIn(("mysql", "DROP_TABLE"), found)
        for entry in found.values():
            self.assertNotIn("broken_tools.py", entry["tools"])

    def test_missing_tools_directory_reports_nothing_implemented(self):
        repo = make_repo(self.tmp.name)
        cp = ai_bridge.console_policy_module(repo)
        shutil.rmtree(repo / "ai-agent" / "tools")
        self.assertEqual(cp.implemented_actions(repo), {})

    def test_same_action_in_two_files_lists_both_tools(self):
        extra = TOOLS_SRC.replace("def mysql_analyze", "def mysql_analyze_copy")
        repo = make_repo(self.tmp.name, tools={"a_tools.py": TOOLS_SRC, "b_tools.py": extra})
        cp = ai_bridge.console_policy_module(repo)
        found = cp.implemented_actions(repo)
        self.assertEqual(found[("mysql", "ANALYZE_TABLE")]["tools"], ["a_tools.py", "b_tools.py"])


class CatalogEffectTests(unittest.TestCase):
    """카탈로그·콘솔 섹션에 가짜 조치가 남지 않는지(권한은 그대로)."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.repo = make_repo(cls.tmp.name)
        cls.rows = ai_bridge.policy_sections(cls.repo)

    def test_no_param_token_row_is_offered_to_the_console(self):
        self.assertEqual([r for r in self.rows if r["action"] in PARAM_TOKENS], [])

    def test_implemented_rows_match_the_scanner(self):
        found = ai_bridge.console_policy_module(self.repo).implemented_actions(self.repo)
        implemented = {(r["engine"], r["action"]) for r in self.rows if r["implemented"]}
        self.assertEqual(implemented, set(found))

    def test_unimplemented_yaml_rows_stay_locked_not_deleted(self):
        # YAML 에만 있는 조치(OPTIMIZE_TABLE: 호출부가 소문자 리터럴이라 구현으로 못 셈)는
        # 목록에는 남고 변경만 막힌다 — 없는 지원으로 표시하지도, 행을 지우지도 않는다.
        row = next(r for r in self.rows
                   if (r["engine"], r["action"]) == ("mysql", "OPTIMIZE_TABLE"))
        self.assertFalse(row["implemented"])
        self.assertEqual(row["allowed_modes"], [])
        self.assertEqual(row["locked_reason"], "not_implemented")
        implemented = next(r for r in self.rows
                           if (r["engine"], r["action"]) == ("mysql", "ANALYZE_TABLE"))
        self.assertTrue(implemented["implemented"])

    def test_mandatory_approval_row_can_only_be_restricted(self):
        row = next(r for r in self.rows
                   if (r["engine"], r["action"]) == ("postgresql", "EXPLAIN_ANALYZE"))
        self.assertEqual(sorted(row["allowed_modes"]), ["approval", "report_only"])
        self.assertNotIn("auto", row["allowed_modes"])


class ShippedRepoTests(unittest.TestCase):
    """이 레포의 실제 tools 스캔 결과에 오분류가 없는지(읽기 전용)."""

    @classmethod
    def setUpClass(cls):
        cls.cp = ai_bridge.console_policy_module(REPO)
        cls.found = cls.cp.implemented_actions(REPO)

    def test_no_param_token_is_reported_as_implemented(self):
        self.assertEqual(sorted(a for (_, a) in self.found if a in PARAM_TOKENS), [])

    def test_every_action_name_looks_like_an_action(self):
        for engine, action in self.found:
            self.assertIn(engine, self.cp.KNOWN_ENGINES)
            self.assertTrue(self.cp._ACTION_RE.match(action), action)

    def test_every_reported_action_literal_exists_in_its_tool_file(self):
        tools_dir = REPO / "ai-agent" / "tools"
        for (_, action), entry in self.found.items():
            for name in entry["tools"]:
                text = (tools_dir / name).read_text(encoding="utf-8")
                self.assertIn('"%s"' % action, text, "%s / %s" % (name, action))

    def test_known_action_tools_are_still_reported(self):
        # 오분류 제거가 실제 조치를 함께 지우지 않았는지 — 도구가 있는 조치는 남아야 한다.
        for key in (("mysql", "ANALYZE_TABLE"), ("mysql", "KILL_SESSION"),
                    ("postgresql", "ANALYZE"), ("postgresql", "VACUUM_ANALYZE"),
                    ("postgresql", "CREATE_INDEX"), ("postgresql", "CREATE_INDEX_CONCURRENTLY")):
            self.assertIn(key, self.found)


if __name__ == "__main__":
    unittest.main()
