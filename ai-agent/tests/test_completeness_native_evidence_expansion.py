# -*- coding: utf-8 -*-
"""native 증거 도구 확장(2026-10-25, 2회차 교정) 검사 — 실제 DB/네트워킬 연결 없음.

반증(falsification) 원칙:
  * 페이지 분류는 SQL 산식을 파이사에 다시 서 비교하면 같은 오류를 복제할 밍이다.
    그래서 이 파일은 (a) 공식 문서에서 나온 고정 페이지 번호 fixture 를 기준으로
    삼고, (b) 피털시에 상수를 다시 적지 않고 배포된 SQL 의 page_kind CASE 식을
    그대로 추우해 해석해 반증한다. 잔여 오답(예: (page-1) % 8088)은 fixture 에서
    반드시 실패해야 한다.
  * 조치 판단은 SQL 문자열 마찬가 아니라 실제 helper(assess_page_latch /
    assess_persistence)에 입력 행을 넣었을 때의 동작으로 검사한다.
  * registry/consumer 도달은 Registry.call → safe_payload 까지 실제로 통과시킨다.

공식 방역(2026-10-25 조회):
  * learn.microsoft.com/en-us/troubleshoot/sql/database-engine/performance/
    recommendations-reduce-allocation-contention — "page number 가 8088 로
    나눠지면 PFS 페이지", 예 2:3:905856.
  * learn.microsoft.com/en-us/sql/relational-databases/pages-and-extents-
    architecture-guide — page 1 / 8088 / 16176 은 PFS, GAM·SGAM 은 page 2 / 3
    에서 시작하고 "약 64,000 extent(약 4 GiB)" 마다 반복(정확한 번호식 미제시).
  * learn.microsoft.com/en-us/sql/relational-databases/system-dynamic-management-
    views/sys-dm-os-waiting-tasks-transact-sql — Latch resource owner 는
    <db-id>:<file-id>:<page-in-file>.
"""
import ast
import json
import operator
import os
import re
import sys
import types
import unittest

for _mod_name in ("boto3", "strands", "yaml", "redis"):
    if _mod_name not in sys.modules:
        sys.modules[_mod_name] = types.ModuleType(_mod_name)
if not hasattr(sys.modules["strands"], "tool"):
    sys.modules["strands"].tool = lambda f=None, **kw: (f if f else (lambda g: g))
if not hasattr(sys.modules["yaml"], "safe_load"):
    sys.modules["yaml"].safe_load = lambda *a, **kw: {}
if not hasattr(sys.modules["boto3"], "client"):
    sys.modules["boto3"].client = lambda *a, **kw: None
if not hasattr(sys.modules["redis"], "Redis"):
    sys.modules["redis"].Redis = type("Redis", (), {})

for _pkg_name, _attrs in (
    ("security", []),
    ("security.action_guard", ["GuardError", "current_target", "resolve_credential",
                               "verify_connected_host"]),
):
    _m = sys.modules.get(_pkg_name) or types.ModuleType(_pkg_name)
    for _a in _attrs:
        if not hasattr(_m, _a):
            setattr(_m, _a, (lambda *a, **kw: None) if _a[0].islower()
                    else type(_a, (Exception,), {}))
    sys.modules[_pkg_name] = _m
    if "." in _pkg_name:
        _parent, _child = _pkg_name.rsplit(".", 1)
        setattr(sys.modules[_parent], _child, _m)

AGENT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(AGENT_ROOT, "tools"))
sys.path.insert(0, AGENT_ROOT)

import sqlserver_readonly_evidence as sre  # noqa: E402
import redis_readonly_evidence as rre  # noqa: E402

# 공식 문서에서 그대로 가지고 온 fixture. 여기에는 산식이 없다(번호와 기대 유형만).
OFFICIAL_PAGE_FIXTURES = (
    (1, "pfs", "architecture guide: page ID 1 은 PFS"),
    (8088, "pfs", "architecture guide: page ID 8088 은 PFS"),
    (16176, "pfs", "architecture guide: page ID 16176 은 PFS"),
    (905856, "pfs", "troubleshoot 문서 예시 2:3:905856 은 PFS"),
    (2, "gam_first", "architecture guide: 첫 GAM 은 page 2"),
    (3, "sgam_first", "architecture guide: 첫 SGAM 은 page 3"),
    (0, "other", "page 0 은 file header — PFS 로 셀지 않는다"),
    (4, "other", "공식으로 확정된 PFS/GAM/SGAM 위지가 아니다"),
    (100, "other", "일반 페이지"),
    (8089, "other", "PFS 다음 페이지 — (page-1)%8088 식이면 PFS 로 오판된다"),
    (511232, "other", "GAM 반복 지점은 공식 번호식이 없어 확정하지 않는다"),
    (511233, "other", "SGAM 반복 지점도 동일하게 보류한다"),
)


def _extract_page_kind_case(sql: str) -> str:
    """배포된 SQL 에서 page_kind CASE 식만 잘라낸다(상수를 테스트가 다시 적지 않게)."""
    start = sql.index("CASE WHEN raw.page_id IS NULL")
    end = sql.index("AS page_kind", start)
    return sql[start:end]


_COMPARE_OPS = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt, ast.LtE: operator.le,
                ast.Gt: operator.gt, ast.GtE: operator.ge, ast.Is: operator.is_, ast.IsNot: operator.is_not}
_BINARY_OPS = {ast.Mod: operator.mod, ast.Add: operator.add, ast.Sub: operator.sub}


def _eval_condition(expr: str, names: dict):
    """CASE 조건(파이썬 식으로 옮긴 것)을 비교/논리/산술 노드만 허용해 직접 계산한다."""
    def ev(node):
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.BoolOp):
            result = None
            for value in node.values:
                result = ev(value)
                if isinstance(node.op, ast.Or) and result:
                    return result
                if isinstance(node.op, ast.And) and not result:
                    return result
            return result
        if isinstance(node, ast.Compare):
            left = ev(node.left)
            for op, comparator in zip(node.ops, node.comparators):
                right = ev(comparator)
                if not _COMPARE_OPS[type(op)](left, right):
                    return False
                left = right
            return True
        if isinstance(node, ast.BinOp):
            return _BINARY_OPS[type(node.op)](ev(node.left), ev(node.right))
        if isinstance(node, ast.Name):
            return names[node.id]
        if isinstance(node, ast.Constant):
            return node.value
        raise ValueError(f"unsupported CASE condition node: {ast.dump(node)}")
    return ev(ast.parse(expr, mode="eval"))


def _eval_page_kind(sql: str, page_id):
    """CASE 식을 읽어 그대로 해석한다. 부수 상수는 SQL 에서만 생긴다."""
    body = _extract_page_kind_case(sql)
    branches = re.findall(r"WHEN (.+?) THEN (NULL|'[a-z_]+')", body, re.S)
    otherwise = re.search(r"ELSE (NULL|'[a-z_]+')", body, re.S)
    assert branches, body
    assert otherwise, body

    def to_python(expr: str) -> str:
        expr = expr.replace("raw.page_id IS NULL", "page_id is None")
        expr = expr.replace("raw.page_id", "page_id")
        expr = re.sub(r"\bOR\b", "or", expr)
        expr = re.sub(r"\bAND\b", "and", expr)
        expr = re.sub(r"(?<![<>!=])=(?!=)", "==", expr)
        return " ".join(expr.split())

    def to_value(literal: str):
        return None if literal == "NULL" else literal.strip("'")

    for condition, value in branches:
        if _eval_condition(to_python(condition), {"page_id": page_id}):
            return to_value(value)
    return to_value(otherwise.group(1))


def _latch_row(**overrides):
    """current_waits 한 행 fixture — 기본은 모든 버킷 0."""
    row = {"wait_type": "PAGELATCH_UP", "waiting_tasks": 0,
           "tempdb_page_latch_tasks": 0, "otherdb_page_latch_tasks": 0,
           "tempdb_pfs_page_tasks": 0, "tempdb_gam_first_page_tasks": 0,
           "tempdb_sgam_first_page_tasks": 0, "tempdb_other_page_tasks": 0,
           "otherdb_pfs_page_tasks": 0, "malformed_page_resource_tasks": 0,
           "tempdb_distinct_page_file_count": 0}
    row.update(overrides)
    return row


class TestPageKindMatchesOfficialLayout(unittest.TestCase):
    """배포된 SQL 의 page_kind 식을 공식 fixture 로 반증한다."""
    SQL = sre.SQL_CURRENT_WAITS

    def test_official_page_numbers_classify_as_documented(self):
        for page_id, expected, why in OFFICIAL_PAGE_FIXTURES:
            with self.subTest(page_id=page_id, why=why):
                self.assertEqual(_eval_page_kind(self.SQL, page_id), expected)

    def test_unparsed_page_id_yields_no_kind(self):
        self.assertIsNone(_eval_page_kind(self.SQL, None))

    def test_pfs_rule_is_divisibility_not_offset(self):
        """(page-1) % 8088 산식이 돌아오면 이 테스트가 실패한다."""
        case = _extract_page_kind_case(self.SQL)
        self.assertNotIn("page_id - 1", case)
        self.assertNotIn("(raw.page_id - 1)", case)
        self.assertIn("8088 = 0", case)

    def test_gam_sgam_repeat_interval_is_not_guessed(self):
        """공식 근거 없는 511232/511233 추정식은 SQL 어느 곳에도 없어야 한다."""
        self.assertNotIn("511232", self.SQL)
        self.assertNotIn("511233", self.SQL)
        self.assertNotIn("511230", self.SQL)

    def test_every_page_in_a_wide_range_gets_exactly_one_kind(self):
        kinds = {"pfs": 0, "gam_first": 0, "sgam_first": 0, "other": 0}
        for page_id in range(0, 40000):
            kind = _eval_page_kind(self.SQL, page_id)
            self.assertIn(kind, kinds)
            kinds[kind] += 1
        self.assertEqual(kinds["pfs"], 5)        # 1, 8088, 16176, 24264, 32352
        self.assertEqual(kinds["gam_first"], 1)
        self.assertEqual(kinds["sgam_first"], 1)
        self.assertEqual(sum(kinds.values()), 40000)


class TestCurrentWaitsSqlShape(unittest.TestCase):
    SQL = sre.SQL_CURRENT_WAITS

    def test_buckets_are_scoped_per_database(self):
        for column in ("tempdb_page_latch_tasks", "otherdb_page_latch_tasks",
                       "tempdb_pfs_page_tasks", "tempdb_gam_first_page_tasks",
                       "tempdb_sgam_first_page_tasks", "tempdb_other_page_tasks",
                       "otherdb_pfs_page_tasks", "malformed_page_resource_tasks",
                       "tempdb_distinct_page_file_count"):
            with self.subTest(column=column):
                self.assertIn("AS " + column, self.SQL)

    def test_all_db_merged_buckets_are_gone(self):
        """전여 DB 합산 버킷은 user DB 경합을 tempdb 조치로 오인시킨다."""
        for removed in ("AS pfs_page_tasks", "AS gam_page_tasks", "AS sgam_page_tasks",
                        "AS data_page_tasks", "AS unparsed_page_tasks",
                        "AS tempdb_page_tasks", "AS distinct_page_file_count"):
            with self.subTest(removed=removed):
                self.assertNotIn(removed, self.SQL)

    def test_tempdb_scope_is_database_id_two(self):
        self.assertIn("WHEN raw.db_id = 2 THEN 'tempdb'", self.SQL)
        self.assertIn("ELSE 'otherdb' END", self.SQL)

    def test_resource_description_format_is_strictly_validated(self):
        self.assertIn("CHARINDEX('.', wt.resource_description) = 0", self.SQL)
        self.assertIn("- LEN(REPLACE(wt.resource_description, ':', '')) = 2", self.SQL)
        for guard in ("raw.db_id < 1", "raw.file_id < 1", "raw.page_id < 0",
                      "raw.db_id IS NULL", "raw.file_id IS NULL", "raw.page_id IS NULL"):
            with self.subTest(guard=guard):
                self.assertIn(guard, self.SQL)
        self.assertIn("THEN 'malformed'", self.SQL)

    def test_parsing_is_failure_tolerant(self):
        self.assertEqual(self.SQL.count("TRY_CONVERT"), 3)
        self.assertEqual(re.findall(r"(?<!TRY_)CONVERT\(\s*INT", self.SQL), [])

    def test_only_pagelatch_rows_are_parsed(self):
        self.assertIn("CASE WHEN wt.wait_type LIKE 'PAGELATCH%'", self.SQL)
        self.assertIn("WHEN wt.wait_type NOT LIKE 'PAGELATCH%' THEN 'nonlatch'", self.SQL)

    def test_no_additional_dmv_read(self):
        self.assertEqual(len(re.findall(r"FROM sys\.dm_", self.SQL)), 1)
        self.assertIn("FROM sys.dm_os_waiting_tasks AS wt", self.SQL)

    def test_raw_resource_description_and_session_id_are_not_returned(self):
        self.assertNotIn("AS resource_description", self.SQL)
        self.assertNotIn("wt.resource_description AS", self.SQL)
        self.assertNotIn("AS session_id", self.SQL)
        self.assertNotIn("wt.session_id,", self.SQL)

    def test_source_documents_the_resource_description_vs_wait_resource_distinction(self):
        source = open(sre.__file__, encoding="utf-8").read()
        self.assertIn("Latch resource owner", source)
        self.assertIn("<db-id>:<file-id>:<page-in-file>", source)
        self.assertIn("wait_resource", source)
        self.assertIn("other_page_tasks", source)


class TestPageLatchAssessmentBehavior(unittest.TestCase):
    """임개값 없는 fail-closed 판정 동작 검사(SQL 복사가 아니라 실제 입력 → 결과)."""

    def test_no_pagelatch_row_is_not_an_insufficient_evidence_case(self):
        out = sre.assess_page_latch([{"wait_type": "CXPACKET", "waiting_tasks": 9}])
        self.assertEqual(out["verdict"], sre.PAGE_LATCH_VERDICT_NONE)
        self.assertEqual(out["candidates"], [])

    def test_empty_rows_report_no_wait(self):
        self.assertEqual(sre.assess_page_latch([])["verdict"],
                         sre.PAGE_LATCH_VERDICT_NONE)
        self.assertEqual(sre.assess_page_latch(None)["verdict"],
                         sre.PAGE_LATCH_VERDICT_NONE)

    def test_user_db_contention_never_produces_a_tempdb_candidate(self):
        """리드 지적 항목: 모든 DB 합산이면 user DB 경합이 tempdb 조치로 번역된다."""
        out = sre.assess_page_latch([_latch_row(otherdb_page_latch_tasks=40,
                                                otherdb_pfs_page_tasks=37)])
        self.assertEqual(out["verdict"], sre.PAGE_LATCH_VERDICT_NON_TEMPDB)
        self.assertEqual(out["candidates"], ["user_db_page_contention"])
        self.assertNotIn("tempdb_allocation_page_contention", out["candidates"])

    def test_tempdb_allocation_pages_only(self):
        out = sre.assess_page_latch([_latch_row(tempdb_page_latch_tasks=12,
                                                tempdb_pfs_page_tasks=12)])
        self.assertEqual(out["verdict"], sre.PAGE_LATCH_VERDICT_TEMPDB_ALLOC)
        self.assertEqual(out["candidates"], ["tempdb_allocation_page_contention"])

    def test_tempdb_unconfirmed_pages_are_not_called_data_pages(self):
        out = sre.assess_page_latch([_latch_row(tempdb_page_latch_tasks=5,
                                                tempdb_other_page_tasks=5)])
        self.assertEqual(out["verdict"], sre.PAGE_LATCH_VERDICT_TEMPDB_UNCONFIRMED)
        self.assertEqual(out["candidates"], ["tempdb_page_contention_type_unconfirmed"])
        self.assertTrue(any("단정하지 않" in r for r in out["reasons"]))

    def test_mixed_tempdb_evidence_keeps_both_candidates(self):
        out = sre.assess_page_latch([_latch_row(tempdb_page_latch_tasks=9,
                                                tempdb_pfs_page_tasks=8,
                                                tempdb_other_page_tasks=1)])
        self.assertEqual(out["verdict"], sre.PAGE_LATCH_VERDICT_TEMPDB_MIXED)
        self.assertEqual(sorted(out["candidates"]),
                         ["tempdb_allocation_page_contention",
                          "tempdb_page_contention_type_unconfirmed"])

    def test_dominance_ratio_is_not_used(self):
        """8:1 과 1:8 은 동일하게 '둘 다 후보' 여야 한다(바율 임개 제거 반증)."""
        many_alloc = sre.assess_page_latch([_latch_row(tempdb_page_latch_tasks=9,
                                                       tempdb_pfs_page_tasks=8,
                                                       tempdb_other_page_tasks=1)])
        many_other = sre.assess_page_latch([_latch_row(tempdb_page_latch_tasks=9,
                                                       tempdb_pfs_page_tasks=1,
                                                       tempdb_other_page_tasks=8)])
        self.assertEqual(many_alloc["verdict"], many_other["verdict"])
        self.assertEqual(sorted(many_alloc["candidates"]), sorted(many_other["candidates"]))

    def test_malformed_resource_description_forces_hold(self):
        out = sre.assess_page_latch([_latch_row(tempdb_page_latch_tasks=30,
                                                tempdb_pfs_page_tasks=30,
                                                malformed_page_resource_tasks=1)])
        self.assertEqual(out["verdict"], sre.PAGE_LATCH_VERDICT_INSUFFICIENT)
        self.assertEqual(out["candidates"], [])

    def test_missing_bucket_column_is_not_read_as_zero(self):
        row = _latch_row(tempdb_page_latch_tasks=3, tempdb_pfs_page_tasks=3)
        del row["tempdb_other_page_tasks"]
        out = sre.assess_page_latch([row])
        self.assertEqual(out["verdict"], sre.PAGE_LATCH_VERDICT_INSUFFICIENT)
        self.assertIn("tempdb_other_page_tasks", out["unreliable_fields"])

    def test_negative_and_non_integer_buckets_are_held(self):
        for bad in (-1, "7", 1.5, True, None):
            with self.subTest(bad=bad):
                out = sre.assess_page_latch(
                    [_latch_row(tempdb_page_latch_tasks=bad)])
                self.assertEqual(out["verdict"], sre.PAGE_LATCH_VERDICT_INSUFFICIENT)

    def test_pagelatch_rows_without_classifiable_resource_are_held(self):
        out = sre.assess_page_latch([_latch_row(waiting_tasks=11)])
        self.assertEqual(out["verdict"], sre.PAGE_LATCH_VERDICT_INSUFFICIENT)
        self.assertEqual(out["candidates"], [])

    def test_multiple_pagelatch_wait_types_are_summed(self):
        out = sre.assess_page_latch([
            _latch_row(wait_type="PAGELATCH_UP", tempdb_page_latch_tasks=2,
                       tempdb_pfs_page_tasks=2),
            _latch_row(wait_type="PAGELATCH_EX", tempdb_page_latch_tasks=3,
                       tempdb_other_page_tasks=3),
            {"wait_type": "SOS_SCHEDULER_YIELD", "waiting_tasks": 1}])
        self.assertEqual(out["counts"]["tempdb_page_latch_tasks"], 5)
        self.assertEqual(out["verdict"], sre.PAGE_LATCH_VERDICT_TEMPDB_MIXED)

    def test_verdict_is_always_a_candidate_never_a_confirmed_cause(self):
        out = sre.assess_page_latch([_latch_row(tempdb_page_latch_tasks=4,
                                                tempdb_pfs_page_tasks=4)])
        self.assertEqual(out["evidence_scope"], "single_snapshot")
        self.assertTrue(any("원인 확정이 아니라 후보" in r for r in out["reasons"]))
        self.assertTrue(out["verdict"].startswith("candidate_")
                        or out["verdict"] in (sre.PAGE_LATCH_VERDICT_INSUFFICIENT,
                                              sre.PAGE_LATCH_VERDICT_NONE))

    def test_helper_has_no_unsupported_numeric_thresholds(self):
        source = open(sre.__file__, encoding="utf-8").read()
        start = source.index("def assess_page_latch")
        end = source.index("def _wait_collector")
        body = source[start:end]
        for banned in ("0.5", "0.2", "> 0.", ">= 0."):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, body)


class TestWaitCollectorWiring(unittest.TestCase):
    """helper 가 수집 결과에 실제로 연결되어 있는지 — 함수만 있고 미사용이면 소용이 없다."""

    def _run_collector(self, section):
        result = {"details": {}, "source_status": {}, "notes": []}
        calls = []

        def fake_primary(ctx, res, sql, limit, desc):
            calls.append("primary")

        def fake_section(ctx, sql, limit, desc):
            calls.append("section")
            return dict(section)

        original_primary, original_section = sre._primary, sre._section
        sre._primary, sre._section = fake_primary, fake_section
        try:
            sre._wait_collector(None, result, 10, {"product_major_version": 15})
        finally:
            sre._primary, sre._section = original_primary, original_section
        return result

    def test_assessment_is_attached_when_section_is_ok(self):
        section = {"status": sre.STATUS_OK, "rows": [
            _latch_row(tempdb_page_latch_tasks=6, tempdb_pfs_page_tasks=6)],
            "truncated": False, "limit": 10}
        result = self._run_collector(section)
        assessment = result["details"]["page_latch_assessment"]
        self.assertEqual(assessment["verdict"], sre.PAGE_LATCH_VERDICT_TEMPDB_ALLOC)

    def test_assessment_holds_when_section_failed(self):
        section = {"status": "ERROR", "rows": [], "truncated": False, "limit": 10}
        result = self._run_collector(section)
        assessment = result["details"]["page_latch_assessment"]
        self.assertEqual(assessment["verdict"], sre.PAGE_LATCH_VERDICT_INSUFFICIENT)
        self.assertEqual(assessment["candidates"], [])

    def test_notes_tell_the_operator_not_to_use_otherdb_buckets_for_tempdb_action(self):
        section = {"status": sre.STATUS_OK, "rows": [], "truncated": False, "limit": 10}
        result = self._run_collector(section)
        joined = " ".join(result["notes"])
        self.assertIn("otherdb_* 는 사용하지 말 것", joined)
        self.assertIn("malformed_page_resource_tasks", joined)


class TestRegistryConsumerReachability(unittest.TestCase):
    """manifest → Registry.call → safe_payload 까지 실제로 통과시킨다(DB 없이)."""

    @classmethod
    def setUpClass(cls):
        from diagnostics import registry as registry_mod
        import diagnostic_observation as observation
        cls.registry_mod = registry_mod
        cls.observation = observation
        cls.registry = registry_mod.load_registry(
            os.path.join(AGENT_ROOT, "diagnostics", "registry_manifest.json"))

    def _call(self, name, module_attr, payload, arguments=None):
        """manifest 가 선언한 인자만 넘긴다 — 선언 외 인자는 registry 가 거부한다."""
        stub = types.ModuleType("stub_module")
        setattr(stub, module_attr, lambda **kwargs: payload)
        return self.registry.call(name, arguments or {}, importer=lambda _m: stub)

    def test_sqlserver_wait_evidence_is_registered(self):
        entry = self.registry.describe("sqlserver.get_sqlserver_wait_evidence")
        self.assertEqual(entry["function"], "get_sqlserver_wait_evidence")
        self.assertTrue(entry["read_only"])

    def test_page_latch_assessment_reaches_safe_payload(self):
        assessment = sre.assess_page_latch(
            [_latch_row(tempdb_page_latch_tasks=4, tempdb_pfs_page_tasks=4)])
        payload = {"status": "OK", "rows": [],
                   "details": {"page_latch_assessment": assessment}}
        returned = self._call("sqlserver.get_sqlserver_wait_evidence",
                              "get_sqlserver_wait_evidence", payload,
                              {"limit": 5})
        safe, info = self.observation.safe_payload(returned)
        got = safe["details"]["page_latch_assessment"]
        self.assertEqual(got["verdict"], sre.PAGE_LATCH_VERDICT_TEMPDB_ALLOC)
        self.assertEqual(got["candidates"], ["tempdb_allocation_page_contention"])
        self.assertEqual(got["counts"]["tempdb_pfs_page_tasks"], 4)
        self.assertFalse(info["truncated"])

    def test_persistence_assessment_reaches_safe_payload(self):
        assessment = rre.assess_persistence({
            "loading": 0, "async_loading": 0, "rdb_bgsave_in_progress": 1,
            "aof_rewrite_in_progress": 0, "rdb_last_bgsave_status": "err",
            "current_cow_size": 1048576})
        payload = {"status": "OK", "rows": [], "persistence_assessment": assessment}
        returned = self._call("valkey_redis.get_redis_runtime_evidence",
                              "get_redis_runtime_evidence", payload)
        safe, _info = self.observation.safe_payload(returned)
        got = safe["persistence_assessment"]
        self.assertEqual(got["verdict"], rre.PERSISTENCE_VERDICT_FORK)
        self.assertEqual(got["cow_growth"], "growth_undetermined")
        self.assertFalse(got["excludes_application_causes"])

    def test_registered_tool_sources_exist_in_this_repo(self):
        for name in ("sqlserver.get_sqlserver_wait_evidence",
                     "sqlserver.get_sqlserver_session_evidence",
                     "sqlserver.get_sqlserver_tempdb_evidence",
                     "valkey_redis.get_redis_runtime_evidence"):
            with self.subTest(name=name):
                entry = self.registry.describe(name)
                self.assertTrue(entry)
                source = entry.get("source")
                if source:
                    self.assertTrue(os.path.isfile(
                        os.path.join(AGENT_ROOT, "..", source)), source)


class TestIdleDerivation(unittest.TestCase):
    SQL = sre.SQL_SESSIONS

    def test_idle_columns_exist(self):
        self.assertIn("AS idle_seconds", self.SQL)
        self.assertIn("AS is_idle_with_open_tran", self.SQL)

    def test_idle_uses_sentinel_minus_one_not_zero(self):
        self.assertIn("END, -1)", self.SQL)
        self.assertNotIn("END, 0)", self.SQL)

    def test_idle_uses_server_local_clock_consistently(self):
        self.assertIn("DATEDIFF(SECOND, s.last_request_end_time, GETDATE())", self.SQL)
        self.assertNotIn("SYSUTCDATETIME()", self.SQL)

    def test_idle_only_applies_to_sessions_without_active_request(self):
        self.assertIn("WHEN r.session_id IS NULL AND s.last_request_end_time IS NOT NULL",
                      self.SQL)
        self.assertIn("WHEN r.session_id IS NULL AND s.open_transaction_count > 0",
                      self.SQL)

    def test_no_additional_dmv_read_for_idle(self):
        self.assertEqual(len(re.findall(r"FROM sys\.dm_", self.SQL)), 1)
        self.assertEqual(len(re.findall(r"JOIN sys\.dm_", self.SQL)), 2)

    def test_docstring_states_the_sentinel_and_the_decision_it_enables(self):
        doc = sre.get_sqlserver_session_evidence.__doc__ or ""
        if not doc:
            doc = open(sre.__file__, encoding="utf-8").read()
        self.assertIn("idle_seconds", doc)
        self.assertIn("-1", doc)


class TestRedisPersistenceSection(unittest.TestCase):
    def test_persistence_is_allowlisted(self):
        self.assertIn(("INFO", "PERSISTENCE"), rre._ALLOWED_COMMANDS)
        self.assertIn("persistence", rre._INFO_SECTIONS)

    def test_keyspace_stays_blocked_because_e0_already_covers_it(self):
        self.assertNotIn(("INFO", "KEYSPACE"), rre._ALLOWED_COMMANDS)
        self.assertNotIn("keyspace", rre._INFO_SECTIONS)

    def test_no_write_or_load_bearing_command_was_added(self):
        forbidden = ("SAVE", "BGSAVE", "BGREWRITEAOF", "CONFIG", "FLUSHALL", "FLUSHDB",
                     "DEBUG", "MONITOR", "KEYS", "SCAN", "SLOWLOG", "LATENCY", "ACL",
                     "SHUTDOWN", "FAILOVER", "REPLICAOF", "SLAVEOF", "MEMORY",
                     "COMMANDLOG", "XINFO", "CLUSTER")
        for key in rre._ALLOWED_COMMANDS:
            with self.subTest(command=key):
                self.assertNotIn(key[0], forbidden)
                self.assertIn(key[0], ("INFO", "ROLE", "CLIENT"))
                if key[0] == "CLIENT":
                    self.assertEqual(key, ("CLIENT", "LIST"))

    def test_e0_absent_progress_fields_are_collected(self):
        spec = rre._INFO_FIELDS["persistence"]
        for name in ("current_fork_perc", "current_cow_size", "current_cow_peak",
                     "current_cow_size_age", "current_save_keys_processed",
                     "current_save_keys_total", "async_loading", "total_forks"):
            with self.subTest(field=name):
                self.assertIn(name, spec)

    def test_interpretation_context_fields_are_collected(self):
        spec = rre._INFO_FIELDS["persistence"]
        for name in ("loading", "rdb_bgsave_in_progress", "rdb_last_bgsave_status",
                     "aof_rewrite_in_progress", "aof_last_write_status",
                     "aof_last_bgrewrite_status"):
            with self.subTest(field=name):
                self.assertIn(name, spec)

    def test_persistence_required_fields_are_declared(self):
        groups = rre._REQUIRED_FIELDS.get("persistence")
        self.assertTrue(groups)
        flat = [name for group in groups for name in group]
        for name in flat:
            with self.subTest(field=name):
                self.assertIn(name, rre._INFO_FIELDS["persistence"])

    def test_field_aliases_and_kinds_are_well_formed(self):
        spec = rre._INFO_FIELDS["persistence"]
        aliases = [alias for alias, _kind in spec.values()]
        self.assertEqual(len(aliases), len(set(aliases)))
        for name, (alias, kind) in spec.items():
            with self.subTest(field=name):
                self.assertRegex(alias, r"^[A-Za-z0-9_]{1,64}$")
                self.assertTrue(rre._INFO_KEY_RE.match(name))
                self.assertIn(kind, ("count", "int", "float", "token"))

    def test_empty_section_metrics_cover_persistence(self):
        empty = rre._empty_section_metrics("persistence")
        self.assertTrue(empty)
        self.assertTrue(all(value is None for value in empty.values()))

    def test_rationale_documents_e0_precedence(self):
        source = open(rre.__file__, encoding="utf-8").read()
        self.assertIn("E0 우선", source)
        self.assertIn("redis_db_keys", source)


def _persistence_fields(**overrides):
    fields = {"loading": 0, "async_loading": 0, "rdb_bgsave_in_progress": 0,
              "aof_rewrite_in_progress": 0, "aof_rewrite_scheduled": 0}
    fields.update(overrides)
    return fields


class TestPersistenceAssessmentBehavior(unittest.TestCase):
    """리드 지적 교정: 단일 스냅샷 과장·단순 status 비교·인과 확정 제거."""

    def test_missing_progress_flags_are_not_read_as_idle(self):
        out = rre.assess_persistence({"current_cow_size": 1024})
        self.assertEqual(out["verdict"], rre.PERSISTENCE_VERDICT_INSUFFICIENT)
        self.assertEqual(out["candidates"], [])

    def test_empty_or_non_dict_input_holds(self):
        for bad in ({}, None, [], "persistence"):
            with self.subTest(bad=bad):
                self.assertEqual(rre.assess_persistence(bad)["verdict"],
                                 rre.PERSISTENCE_VERDICT_INSUFFICIENT)

    def test_non_binary_flag_value_holds(self):
        for bad in (-1, 1.5, "1", True):
            with self.subTest(bad=bad):
                out = rre.assess_persistence(
                    _persistence_fields(rdb_bgsave_in_progress=bad))
                self.assertEqual(out["verdict"], rre.PERSISTENCE_VERDICT_INSUFFICIENT)

    def test_idle_snapshot_is_reported_as_idle(self):
        out = rre.assess_persistence(_persistence_fields(
            rdb_last_bgsave_status="ok", aof_last_bgrewrite_status="ok"))
        self.assertEqual(out["verdict"], rre.PERSISTENCE_VERDICT_IDLE)
        self.assertEqual(out["candidates"], [])

    def test_bgsave_in_progress_is_a_candidate_not_a_cause(self):
        out = rre.assess_persistence(_persistence_fields(rdb_bgsave_in_progress=1))
        self.assertEqual(out["verdict"], rre.PERSISTENCE_VERDICT_FORK)
        self.assertEqual(out["candidates"], ["persistence_fork_in_progress"])
        self.assertTrue(any("상관이지 인과 확정이 아니다" in r for r in out["reasons"]))

    def test_application_causes_are_never_excluded(self):
        out = rre.assess_persistence(_persistence_fields(rdb_bgsave_in_progress=1))
        self.assertFalse(out["excludes_application_causes"])
        self.assertTrue(any("앱/쿼리 측 원인을 배제하지 않는다" in r
                            for r in out["reasons"]))

    def test_single_snapshot_cannot_claim_cow_growth(self):
        out = rre.assess_persistence(_persistence_fields(
            rdb_bgsave_in_progress=1, current_cow_size=16777216,
            current_cow_peak=16777216))
        self.assertEqual(out["cow_growth"], "growth_undetermined")
        self.assertEqual(out["evidence_scope"], "single_snapshot")
        self.assertTrue(any("2회 이상 샘플이 필요하다" in r for r in out["reasons"]))

    def test_missing_last_status_is_unknown_not_failure(self):
        out = rre.assess_persistence(_persistence_fields())
        states = {entry["field"]: entry["state"] for entry in out["last_status"]}
        self.assertEqual(states["rdb_last_bgsave_status"], "unknown")
        self.assertNotIn("prior_persistence_cycle_not_ok", out["candidates"])

    def test_ok_last_status_is_not_a_failure_candidate(self):
        out = rre.assess_persistence(_persistence_fields(rdb_last_bgsave_status="ok"))
        states = {entry["field"]: entry["state"] for entry in out["last_status"]}
        self.assertEqual(states["rdb_last_bgsave_status"], "ok")
        self.assertNotIn("prior_persistence_cycle_not_ok", out["candidates"])

    def test_not_ok_status_while_saving_is_labelled_as_a_previous_cycle(self):
        out = rre.assess_persistence(_persistence_fields(
            rdb_bgsave_in_progress=1, rdb_last_bgsave_status="err"))
        entry = [e for e in out["last_status"]
                 if e["field"] == "rdb_last_bgsave_status"][0]
        self.assertEqual(entry["state"], "prior_cycle_not_ok")
        self.assertIn("이전 주기 결과", entry["note"])
        self.assertIn("prior_persistence_cycle_not_ok", out["candidates"])
        self.assertEqual(out["verdict"], rre.PERSISTENCE_VERDICT_FORK)

    def test_not_ok_status_while_idle_is_still_only_a_prior_cycle(self):
        out = rre.assess_persistence(_persistence_fields(rdb_last_bgsave_status="err"))
        entry = [e for e in out["last_status"]
                 if e["field"] == "rdb_last_bgsave_status"][0]
        self.assertEqual(entry["state"], "prior_cycle_not_ok")
        self.assertEqual(out["verdict"], rre.PERSISTENCE_VERDICT_IDLE)
        self.assertIn("prior_persistence_cycle_not_ok", out["candidates"])

    def test_non_token_status_value_is_unknown(self):
        for bad in (0, "", None, 1.0):
            with self.subTest(bad=bad):
                out = rre.assess_persistence(
                    _persistence_fields(rdb_last_bgsave_status=bad))
                entry = [e for e in out["last_status"]
                         if e["field"] == "rdb_last_bgsave_status"][0]
                self.assertEqual(entry["state"], "unknown")

    def test_loading_takes_precedence_over_fork(self):
        out = rre.assess_persistence(_persistence_fields(loading=1,
                                                         rdb_bgsave_in_progress=1))
        self.assertEqual(out["verdict"], rre.PERSISTENCE_VERDICT_LOADING)
        self.assertEqual(out["candidates"], ["dataset_loading_in_progress"])

    def test_async_loading_is_also_loading(self):
        out = rre.assess_persistence(_persistence_fields(async_loading=1))
        self.assertEqual(out["verdict"], rre.PERSISTENCE_VERDICT_LOADING)

    def test_aof_rewrite_counts_as_fork_activity(self):
        out = rre.assess_persistence(_persistence_fields(aof_rewrite_in_progress=1))
        self.assertEqual(out["verdict"], rre.PERSISTENCE_VERDICT_FORK)

    def test_flag_helper_accepts_only_finite_zero_or_one(self):
        """리드 지적 교정: 2/NaN/Inf 를 True 로 승격하거나 예외로 터뜨리지 않는다."""
        for good, expected in ((0, False), (1, True), (0.0, False), (1.0, True)):
            with self.subTest(good=good):
                self.assertIs(rre._flag_state({"loading": good}, "loading"),
                              expected)
        bad_values = (2, 3, -1, 0.5, 1.5, float("nan"), float("inf"),
                      float("-inf"), "1", "0", True, False, None, [1])
        for bad in bad_values:
            with self.subTest(bad=bad):
                self.assertIsNone(rre._flag_state({"loading": bad}, "loading"))
        self.assertIsNone(rre._flag_state({}, "loading"))

    def test_out_of_range_progress_flag_is_withheld_not_promoted(self):
        out = rre.assess_persistence(_persistence_fields(rdb_bgsave_in_progress=2))
        self.assertEqual(out["verdict"], rre.PERSISTENCE_VERDICT_INSUFFICIENT)
        self.assertIsNone(out["flags"]["rdb_bgsave_in_progress"])
        self.assertEqual(out["candidates"], [])
        self.assertTrue(any("0/1" in reason for reason in out["reasons"]))

    def test_non_finite_progress_flag_is_withheld_without_raising(self):
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(bad=bad):
                out = rre.assess_persistence(_persistence_fields(loading=bad))
                self.assertIsNone(out["flags"]["loading"])
                self.assertEqual(out["verdict"],
                                 rre.PERSISTENCE_VERDICT_INSUFFICIENT)

    def test_flag_helper_docstring_matches_the_implemented_rule(self):
        doc = rre._flag_state.__doc__ or ""
        self.assertIn("0/1", doc)
        self.assertIn("None", doc)
        source = open(rre.__file__, encoding="utf-8").read()
        self.assertNotIn("return ivalue > 0", source)

    def test_simple_not_equal_ok_comparison_is_absent_from_source(self):
        source = open(rre.__file__, encoding="utf-8").read()
        for banned in ('!= "ok"', "!= 'ok'", 'last_bgsave_status != ', "0.5", "0.2"):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, source)

    def test_runtime_evidence_exposes_the_assessment_key(self):
        source = open(rre.__file__, encoding="utf-8").read()
        self.assertIn('"persistence_assessment": persistence_assessment', source)
        self.assertIn("assess_persistence(metrics.get(\"persistence\"))", source)


if __name__ == "__main__":
    unittest.main(verbosity=2)
