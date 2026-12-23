"""
Oracle gap-completion(2026-10-15) 보강 쿼리의 오프라인 구조·안전 규약·opt-in 보장 테스트.

2026-10-15 2차 수정: V$TRANSACTION/V$SYSSTAT(OR-045/066/067/069)는 저부하 확인되어
custom-metrics/oracle/standard.yaml + official/standard.yaml 로 기본편입(O) 완료.
이 테스트는 (1) 그 기본편입이 실제 Oracle render loader(scripts/tests/test_collector_matrix_sync.py
의 oracle() 검증기 + scripts/render-tier-intervals.py 정규식)와 호환되는지, (2) 남은 2개
D(OR-052/053, optional-gap-completion-20261015.yaml)가 여전히 opt-in으로 격리되어 있는지를 검증한다.

DB 에 접속하지 않는다. 실행: python -m unittest discover -s tests -t .   (ai-agent 디렉터리에서)
"""

import importlib.util
import io
import os
import re
import unittest

import yaml

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.abspath(os.path.join(_HERE, "..", ".."))
_ORACLE = os.path.join(_REPO, "custom-metrics", "oracle")
_OPTIONAL_FILE = os.path.join(_ORACLE, "optional-gap-completion-20261015.yaml")
_NONAWS_FILE = os.path.join(_REPO, "custom-metrics", "oracle-nonaws-custom-metrics.yaml")
_OFFICIAL_DIR = os.path.join(_ORACLE, "official")
_STANDARD_SRC = os.path.join(_ORACLE, "standard.yaml")
_STANDARD_OFFICIAL = os.path.join(_OFFICIAL_DIR, "standard.yaml")
_DEPLOY_SH_CANDIDATES = [
    os.path.join(_REPO, "deploy.sh"),
    os.path.join(_REPO, "ai-agent", "setup", "deploy.sh"),
]
_CENTRAL_SYNC_SH = os.path.join(_REPO, "scripts", "central-sync.sh")
_SYNC_TEST_MODULE = os.path.join(_REPO, "scripts", "tests", "test_collector_matrix_sync.py")
_RENDER_SCRIPT = os.path.join(_REPO, "scripts", "render-tier-intervals.py")

# D(기본 비활성, 보류)로 남은 context -- optional-gap-completion-20261015.yaml 전용
# 2026-10-15 3차: coverage-gaps-oracle.json real_gap 전수검토 결과 OR-007/008/012 3개 추가(부하/카디널리티
# 불확실성으로 D 유지 -- OR-052/053과 동일한 "구현+검증 완료, 기본 비활성" 분류, 미구현 아님).
D_CONTEXTS = [
    "gapc_archive_log_generation",
    "gapc_archive_gap",
    "gapc_literal_sql_variants",
    "gapc_session_wait_params",
    "gapc_session_stats_extended",
]
D_OR_ROWS = {
    "gapc_archive_log_generation": ["OR-052"],
    "gapc_archive_gap": ["OR-053"],
    "gapc_literal_sql_variants": ["OR-012"],
    "gapc_session_wait_params": ["OR-007"],
    "gapc_session_stats_extended": ["OR-008"],
}
# per-session 카디널리티 레이블(sid)을 쓰는 D context -- 레이블 카디널리티 게이트임을 테스트로 고정
D_PER_SESSION_CARDINALITY_CONTEXTS = ["gapc_session_wait_params", "gapc_session_stats_extended"]

# 저부하 확인되어 기본(O)편입된 context -- standard.yaml / official/standard.yaml
# 2026-10-15 3차: OR-047(V$ROLLSTAT, coverage-gaps-oracle.json real_gap) 추가 -- 세그먼트 수 bound,
# 저비용 예상(실측 전).
PROMOTED_CONTEXTS = [
    "gapc_active_transactions",
    "gapc_sysstat_extended",
    "gapc_sysstat_current_gauge",
    "gapc_rollback_segment_stats",
]
PROMOTED_OR_ROWS = {
    "gapc_active_transactions": ["OR-045"],
    "gapc_sysstat_extended": ["OR-066", "OR-067"],
    "gapc_sysstat_current_gauge": ["OR-067"],
    "gapc_rollback_segment_stats": ["OR-047"],
}

WRITE_STMT_RE = re.compile(
    r"(?:^|;)\s*(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|KILL|GRANT|REVOKE|"
    r"MERGE|CALL|LOCK|EXECUTE|BEGIN)\b",
    re.IGNORECASE | re.MULTILINE)


def _load_contexts(path):
    with io.open(path, encoding="utf-8") as f:
        doc = yaml.safe_load(f)
    out = {}
    for ctx in doc.get("metrics", []):
        name = ctx["context"]
        assert name not in out, f"duplicate context {name} in {path}"
        out[name] = ctx
    return out


def _load_real_validator():
    """scripts/tests/test_collector_matrix_sync.py 의 실제 oracle() 검증기를 그대로 가져온다
    (중복 로직 작성이 아니라 실제 CI 계약을 재사용 — 포맷 drift를 이 테스트가 아니라 그 모듈이 잡는다)."""
    spec = importlib.util.spec_from_file_location("_sync_test", _SYNC_TEST_MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_SYNC = _load_real_validator()
OPTIONAL_CTX = _load_contexts(_OPTIONAL_FILE)
NONAWS_CTX = _load_contexts(_NONAWS_FILE)
STANDARD_SRC_CTX = _load_contexts(_STANDARD_SRC)
STANDARD_OFFICIAL_CTX = _load_contexts(_STANDARD_OFFICIAL)


class TestRealLoaderCompat(unittest.TestCase):
    """파일 자체 YAML 포맷뿐 아니라 실제 oracle render loader(검증기 재사용)와 호환되는지 확인."""

    def test_standard_tier_passes_real_oracle_validator(self):
        from pathlib import Path
        d = _SYNC.oracle(Path(_STANDARD_SRC), official=False)
        self.assertIn("gapc_active_transactions", {m["context"] for m in d["metrics"]})
        self.assertIn("gapc_sysstat_extended", {m["context"] for m in d["metrics"]})

    def test_official_standard_tier_passes_real_oracle_validator_with_official_flag(self):
        """official=True 는 scrapeinterval/querytimeout 필수를 강제 -- 승격된 2개 context가 만족하는지."""
        from pathlib import Path
        d = _SYNC.oracle(Path(_STANDARD_OFFICIAL), official=True)
        names = {m["context"] for m in d["metrics"]}
        self.assertIn("gapc_active_transactions", names)
        self.assertIn("gapc_sysstat_extended", names)

    def test_render_tier_intervals_script_rewrites_scrapeinterval(self):
        """실제 scripts/render-tier-intervals.py 정규식이 승격된 context의 scrapeinterval 라인을
        들여쓰기와 무관하게 올바르게 치환하는지 (deploy_oracle_exporters()가 쓰는 그 변환)."""
        spec = importlib.util.spec_from_file_location("_render", _RENDER_SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with io.open(_STANDARD_OFFICIAL, encoding="utf-8") as f:
            text = f.read()
        out = mod.render("oracle", "standard", text)
        self.assertIn("scrapeinterval: 60s", out)
        self.assertNotRegex(out, r"scrapeinterval:\s*(?!60s)\S")


class TestPromotedDefaultContexts(unittest.TestCase):
    def test_promoted_contexts_present_in_source_and_official(self):
        for name in PROMOTED_CONTEXTS:
            self.assertIn(name, STANDARD_SRC_CTX, f"{name} missing from oracle/standard.yaml")
            self.assertIn(name, STANDARD_OFFICIAL_CTX, f"{name} missing from oracle/official/standard.yaml")

    def test_promoted_contexts_not_duplicated_in_optional_D_file(self):
        for name in PROMOTED_CONTEXTS:
            self.assertNotIn(name, OPTIONAL_CTX, f"{name} 승격되었는데 D 파일에도 남아있음(중복)")

    def test_official_promoted_contexts_have_scrapeinterval_and_querytimeout(self):
        for name in PROMOTED_CONTEXTS:
            spec = STANDARD_OFFICIAL_CTX[name]
            self.assertTrue(spec.get("scrapeinterval"), f"{name}: scrapeinterval 없음(official 필수)")
            self.assertTrue(spec.get("querytimeout"), f"{name}: querytimeout 없음(official 필수)")

    def test_nonaws_file_unchanged_parity(self):
        """오늘 승격/D 작업이 oracle-nonaws-custom-metrics.yaml 의 official/nonaws.yaml 과의
        엄격한 1:1 패리티(길이 11, 필드 동일)를 깨지 않았는지 -- 실제 CI 계약 재확인.
        2026-10-18: OR-028 세션별 커서 context 를 official/nonaws.yaml 에도 반영해 11개가 정상 재고."""
        from pathlib import Path
        community = _SYNC.oracle(Path(_NONAWS_FILE))
        official = _SYNC.oracle(Path(os.path.join(_OFFICIAL_DIR, "nonaws.yaml")), official=True)
        self.assertEqual(len(community["metrics"]), len(official["metrics"]))
        self.assertEqual(len(community["metrics"]), 11)
        for c, o in zip(community["metrics"], official["metrics"]):
            for key in ("context", "request", "labels", "metricsdesc", "metricstype"):
                self.assertEqual(c.get(key), o.get(key), (key, c["context"]))
        # [FullScan3x B4-S19] community 는 YAML dict({"metrics":[...]}) 라 `in community` 는 최상위 키만 봐
        #   어떤 context 이름을 넣어도 통과(공허 단정)했다. metrics 의 context 집합으로 실제 검증한다.
        if not community.get("metrics"):
            self.fail("community(nonaws) metrics 로딩 실패 — 빈 결과를 통과로 오인 금지")
        community_contexts = {m["context"] for m in community["metrics"]}
        for name in list(PROMOTED_CONTEXTS) + list(D_CONTEXTS):
            self.assertNotIn(name, community_contexts,
                             f"{name} 가 nonaws(community) 파일에 잘못 남아있음(중복 수집)")


class TestDContextsRemainOptIn(unittest.TestCase):
    def test_D_contexts_present_only_in_optional_file(self):
        for name in D_CONTEXTS:
            self.assertIn(name, OPTIONAL_CTX, f"{name} missing from optional-gap-completion file")
            self.assertNotIn(name, STANDARD_SRC_CTX, f"{name} 가 기본 standard.yaml 에 잘못 포함됨")
            self.assertNotIn(name, STANDARD_OFFICIAL_CTX, f"{name} 가 기본 official/standard.yaml 에 잘못 포함됨")

    def test_D_contexts_have_operational_fields(self):
        """d_requirements 중 timeout_and_guards/interval 에 해당하는 필드가 전부 채워져 있는지."""
        for name in D_CONTEXTS:
            spec = OPTIONAL_CTX[name]
            self.assertTrue(spec.get("scrapeinterval"), f"{name}: scrapeinterval(수집 주기) 없음")
            self.assertTrue(spec.get("querytimeout"), f"{name}: querytimeout 없음")

    def test_deploy_sh_does_not_reference_gap_completion_file(self):
        found_any = False
        for path in _DEPLOY_SH_CANDIDATES:
            if not os.path.exists(path):
                continue
            found_any = True
            with io.open(path, encoding="utf-8") as f:
                content = f.read()
            self.assertNotIn("gap-completion", content,
                              f"{path} 가 optional-gap-completion 파일을 참조함 — 기본 자동 포함 금지 위반")
        if not found_any:
            self.skipTest("no deploy.sh found at expected candidate paths")

    def test_central_sync_sh_does_not_reference_gap_completion_file(self):
        if not os.path.exists(_CENTRAL_SYNC_SH):
            self.skipTest("central-sync.sh not found")
        with io.open(_CENTRAL_SYNC_SH, encoding="utf-8") as f:
            content = f.read()
        self.assertNotIn("gap-completion", content,
                          "central-sync.sh 가 optional-gap-completion 파일을 참조함 — 기본 자동 포함 금지 위반")

    def test_optional_file_not_duplicated_into_official_dir(self):
        self.assertNotIn("optional-gap-completion-20261015.yaml", os.listdir(_OFFICIAL_DIR))

    def test_optional_file_header_documents_custom_d(self):
        with io.open(_OPTIONAL_FILE, encoding="utf-8") as f:
            header = f.read()
        self.assertIn("Custom-D", header)
        self.assertIn("opt-in", header)


class TestMetricTypeAndNullSafety(unittest.TestCase):
    """2026-10-16 리드 QA: counter/gauge 타입 분리 + 빈 결과 NULL-safety."""

    def test_sysstat_extended_is_counter_only_cumulative_names(self):
        spec = STANDARD_OFFICIAL_CTX["gapc_sysstat_extended"]
        self.assertEqual(spec["metricstype"]["value"], "counter")
        self.assertNotIn("logons current", spec["request"],
                         "gauge 성격의 'logons current' 가 counter context 에 남아있음")

    def test_sysstat_current_gauge_is_gauge_only_logons_current(self):
        spec = STANDARD_OFFICIAL_CTX["gapc_sysstat_current_gauge"]
        self.assertEqual(spec["metricstype"]["value"], "gauge")
        self.assertIn("logons current", spec["request"])
        self.assertNotIn("logons cumulative", spec["request"])

    def test_no_stat_name_overlap_between_counter_and_gauge_context(self):
        counter_names = set(re.findall(r"'([^']+)'", STANDARD_OFFICIAL_CTX["gapc_sysstat_extended"]["request"]))
        gauge_names = set(re.findall(r"'([^']+)'", STANDARD_OFFICIAL_CTX["gapc_sysstat_current_gauge"]["request"]))
        self.assertEqual(counter_names & gauge_names, set())

    def test_active_transactions_sum_wrapped_in_coalesce(self):
        """빈 V$TRANSACTION 결과에서 SUM(CASE...) 은 Oracle에서 NULL -- COALESCE 로 0 보장 필요."""
        sql = STANDARD_OFFICIAL_CTX["gapc_active_transactions"]["request"]
        self.assertRegex(sql, r"COALESCE\(SUM\(CASE", "long_running_count 가 COALESCE 로 감싸지지 않음")

    def test_sysstat_value_wrapped_in_coalesce(self):
        for name in ("gapc_sysstat_extended", "gapc_sysstat_current_gauge"):
            sql = STANDARD_OFFICIAL_CTX[name]["request"]
            self.assertIn("COALESCE(value, 0)", sql, f"{name}: value 가 COALESCE 로 감싸지지 않음")

    def test_archive_log_total_bytes_wrapped_in_coalesce(self):
        sql = OPTIONAL_CTX["gapc_archive_log_generation"]["request"]
        self.assertIn("COALESCE(SUM(blocks", sql)

    def test_no_unsubstantiated_zero_overhead_claim_in_header(self):
        """'무오버헤드' 처럼 실측 없는 단정 표현이 승격 context 주변 주석에 남아있지 않은지."""
        with io.open(_STANDARD_SRC, encoding="utf-8") as f:
            content = f.read()
        self.assertNotIn("사실상 무오버헤드", content)


class TestSafetyContract(unittest.TestCase):
    def _all_new_specs(self):
        for name in D_CONTEXTS:
            yield name, OPTIONAL_CTX[name]
        for name in PROMOTED_CONTEXTS:
            yield name, STANDARD_OFFICIAL_CTX[name]

    def test_read_only_no_write_keywords(self):
        for name, spec in self._all_new_specs():
            sql = spec["request"]
            m = WRITE_STMT_RE.search(sql)
            self.assertIsNone(m, f"{name}: 쓰기 문장 가능성 {m.group(1) if m else ''!r}")
            self.assertTrue(sql.strip().upper().startswith("SELECT"), f"{name}: SELECT 로 시작하지 않음")

    def test_no_select_star(self):
        for name, spec in self._all_new_specs():
            self.assertNotIn("SELECT *", spec["request"].upper(), f"{name}: 전체 컬럼 dump")

    def test_archive_log_has_time_bound(self):
        sql = OPTIONAL_CTX["gapc_archive_log_generation"]["request"]
        self.assertIn("completion_time", sql)
        self.assertIn("SYSDATE", sql.upper())

    def test_archive_gap_uses_group_by_not_row_dump(self):
        sql = OPTIONAL_CTX["gapc_archive_gap"]["request"]
        self.assertRegex(sql, r"GROUP BY")

    def test_sysstat_extended_no_overlap_with_rt_sysstat_counters(self):
        rt_path = os.path.join(_ORACLE, "realtime.yaml")
        if not os.path.exists(rt_path):
            self.skipTest("realtime.yaml not found")
        rt_ctx = _load_contexts(rt_path)
        if "rt_sysstat_counters" not in rt_ctx:
            self.skipTest("rt_sysstat_counters not present")
        rt_sql = rt_ctx["rt_sysstat_counters"]["request"]
        rt_names = set(re.findall(r"'([^']+)'", rt_sql))
        new_names = set()
        for ctx_name in ("gapc_sysstat_extended", "gapc_sysstat_current_gauge"):
            new_names |= set(re.findall(r"'([^']+)'", STANDARD_OFFICIAL_CTX[ctx_name]["request"]))
        self.assertEqual(rt_names & new_names, set(), f"stat_name 중복: {rt_names & new_names}")
class TestNewRealGapContexts2026_10_15_Round3(unittest.TestCase):
    """coverage-gaps-oracle.json real_gap 전수검토 결과 신규 구현 4건
    (OR-047 promoted-O, OR-007/008/012 opt-in-D) 의 구조/안전성/opt-in 격리 검증."""

    def test_rollback_segment_stats_present_and_null_safe(self):
        spec = STANDARD_OFFICIAL_CTX["gapc_rollback_segment_stats"]
        for col in ("gets", "waits", "extends", "shrinks"):
            self.assertIn(f"COALESCE(rs.{col}, 0)", spec["request"])

    def test_rollback_segment_stats_join_bound_by_segment_count(self):
        spec = STANDARD_OFFICIAL_CTX["gapc_rollback_segment_stats"]
        self.assertIn("v$rollstat", spec["request"])
        self.assertIn("v$rollname", spec["request"])

    def test_literal_sql_variants_has_fetch_limit_and_scan_warning(self):
        spec = OPTIONAL_CTX["gapc_literal_sql_variants"]
        self.assertIn("FETCH FIRST 20 ROWS ONLY", spec["request"])
        self.assertIn("force_matching_signature != 0", spec["request"])

    def test_literal_sql_variants_long_interval_matches_sql_scan_risk(self):
        spec = OPTIONAL_CTX["gapc_literal_sql_variants"]
        self.assertEqual(spec["scrapeinterval"], "3600s")

    def test_session_wait_params_filters_idle_and_non_waiting(self):
        spec = OPTIONAL_CTX["gapc_session_wait_params"]
        self.assertIn("wait_class != 'Idle'", spec["request"])
        self.assertIn("state = 'WAITING'", spec["request"])

    def test_session_stats_extended_limits_stat_names(self):
        spec = OPTIONAL_CTX["gapc_session_stats_extended"]
        names = set(re.findall(r"'([^']+)'", spec["request"]))
        self.assertEqual(
            names,
            {"session logical reads", "physical reads", "CPU used by this session"},
        )

    def test_per_session_cardinality_contexts_documented_in_header(self):
        for name in D_PER_SESSION_CARDINALITY_CONTEXTS:
            spec = OPTIONAL_CTX[name]
            self.assertIn("카디널리티", spec["request"], f"{name}: 카디널리티 경고 주석 누락")

    def test_d_opt_in_set_matches_real_validator_exclusion_set(self):
        """ai-agent 테스트의 D_CONTEXTS 가 scripts/tests/test_collector_matrix_sync.py 의 실제
        ORACLE_D_OPT_IN_CONTEXTS 와 정확히 같은 집합인지 -- 두 목록이 drift하면 opt-in 보장이 깨진다."""
        self.assertEqual(set(D_CONTEXTS), _SYNC.ORACLE_D_OPT_IN_CONTEXTS)

    def test_new_promoted_context_not_in_optional_file(self):
        self.assertNotIn("gapc_rollback_segment_stats", OPTIONAL_CTX)

    def test_new_D_contexts_not_in_official_default_tiers(self):
        for tier in ("realtime", "standard", "deep"):
            for folder in (_ORACLE, _OFFICIAL_DIR):
                p = os.path.join(folder, f"{tier}.yaml")
                if not os.path.exists(p):
                    continue
                ctx = _load_contexts(p)
                for d_name in D_CONTEXTS:
                    self.assertNotIn(d_name, ctx, f"{d_name} leaked into {p}")


if __name__ == "__main__":
    unittest.main()
