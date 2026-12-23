"""SQL Server / Redis label_metrics 허용목록이 실제 수집 정의와 맞는지(오프라인).

이 파일은 네트워크·AWS·DB·드라이버를 쓰지 않는다. 읽는 것은 이 edition 안의
선언 파일뿐이고, 도구 실행은 가짜 AMP(query_amp 교체)로만 한다.

검증 의도
  1. 허용목록 키 집합이 선언된 그대로다(조용한 증식/누락 금지).
  2. 각 SQL Server 엔트리의 메트릭 이름·종류·라벨이 sql_exporter 사이드카가
     **실제로 싣는** collector(custom-metrics/sqlserver/{realtime,standard,deep}.yaml)
     정의와 일치한다. deploy 가 싣지 않는 optional-*.yaml 전용 이름은 등장하지 않는다.
  3. Redis 엔트리는 저장소 안에 이름·차원 증거가 있는 것만 있다
     (ha-canonical 녹음 규칙 + 대시보드의 cmd 라벨 사용).
  4. **상한 차이**: 엔트리별 max_top_n 이 서로 다르고, 도구가 엔트리 값 기준으로
     경계를 지키며, 모듈 하드 캡이 그 위를 덮는다.
  5. **신선도 차이**: max_age_seconds 는 표본 시각을 지배하는 Prometheus 스크레이프
     주기에서만 유도되고(수집 주기를 흡수해 느슨해지지 않는다), collector 실행 주기는
     monitoring-config.yaml 의 tier 값과 일치하는 별 필드로 드러난다.
"""

from __future__ import annotations

import json
import os
import sys
import types
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_AGENT_ROOT = os.path.abspath(os.path.join(_HERE, ".."))
_STAGE_ROOT = os.path.abspath(os.path.join(_AGENT_ROOT, ".."))

for _name, _attrs in (
    ("strands", {"tool": lambda f=None, **kw: (f if f else (lambda g: g))}),
    ("boto3", {"client": lambda *a, **k: None, "Session": lambda *a, **k: None}),
    ("numpy", {"array": lambda *a, **k: None, "ndarray": object,
               "float64": float, "argsort": lambda *a, **k: None}),
    ("requests", {"request": lambda *a, **k: None, "Response": object}),
):
    try:
        __import__(_name)
    except ImportError:
        _mod = types.ModuleType(_name)
        for _k, _v in _attrs.items():
            setattr(_mod, _k, _v)
        sys.modules[_name] = _mod

if _AGENT_ROOT not in sys.path:
    sys.path.insert(0, _AGENT_ROOT)

import yaml  # noqa: E402

from tools import prometheus_tools as pt  # noqa: E402

# 스크레이프 주기: job 'mssql-sqlexporter'/'redis' 에 per-job scrape_interval 선언이
# 없어 prometheus 차트 전역 기본 60s 가 적용된다(deploy 가 --set 으로 덮지 않는다).
SCRAPE_INTERVAL_SECONDS = 60
# 신선도 여유 계수 — 스크레이프 1회 누락까지는 stale 로 보지 않는다.
FRESHNESS_FACTOR = 1.5

EXPECTED_SQLSERVER_LABEL_METRICS = {
    "active_sessions_by_wait_type": ("sqlserver_rt_active_sessions_by_wait_session_count",
                                     "realtime", ["wait_type"], "gauge"),
    "sessions_by_status": ("sqlserver_rt_session_summary_session_count",
                           "realtime", ["status"], "gauge"),
    "connections_by_database": ("sqlserver_rt_connections_connection_count",
                                "realtime", ["database_name"], "gauge"),
    "wait_time_ms_by_wait_type": ("sqlserver_std_wait_stats_wait_time_ms",
                                  "standard", ["wait_type"], "counter"),
    "top_sql_by_avg_worker_time": ("sqlserver_std_top_sql_by_cpu_avg_worker_time_ms",
                                   "standard", ["query_hash", "database_name"], "gauge"),
    "io_stall_read_ms_by_file": ("sqlserver_std_file_io_io_stall_read_ms",
                                 "standard",
                                 ["database_name", "file_type", "physical_name"], "counter"),
    "memory_clerks_by_type": ("sqlserver_std_memory_clerks_size_bytes",
                              "standard", ["clerk_type"], "gauge"),
    "log_space_used_pct_by_database": ("sqlserver_std_log_space_usage_used_log_pct",
                                       "standard", ["database_name"], "gauge"),
}

EXPECTED_REDIS_LABEL_METRICS = {
    "commands_calls_per_sec_by_cmd": "redis_commands_total",
    "commands_duration_per_sec_by_cmd": "redis_commands_duration_seconds_total",
}

# deploy 의 렌더 목록(realtime/standard/deep)에 없어 기본 배포에서 수집되지 않는 이름.
NOT_LOADED_SQLSERVER_METRIC_NAMES = (
    "sqlserver_gapc_lock_mode_distribution_lock_count",
    "sqlserver_gapc_plan_regression_candidates_count",
    "sqlserver_opt_ag_replica_lag_max_log_send_queue_kb",
)

# 라벨 값이 사용자 키 이름이 될 수 있어 소비 경로에 올리지 않는 Redis 지표.
EXCLUDED_REDIS_METRIC_NAMES = ("redis_key_size", "redis_key_memory_usage_bytes",
                               "redis_script_values")

# recording-rules-ha-canonical.yaml 에 녹음 규칙이 **없어** 질의시점(query_time)으로
# 접히는 것들. 레플리카 중복은 생기지 않지만 coverage 가 recorded 가 아니다.
QUERY_TIME_ONLY_SQLSERVER = {
    "sqlserver_rt_active_sessions_by_wait_session_count",
    "sqlserver_rt_session_summary_session_count",
    "sqlserver_std_top_sql_by_cpu_avg_worker_time_ms",
    "sqlserver_std_log_space_usage_used_log_pct",
}

# DEPLOY 가 렌더하는 collector 파일(= 실제 적재 대상)
LOADED_SQLSERVER_TIERS = ("realtime", "standard", "deep")


def _load_yaml(path):
    with open(path, encoding="utf-8") as handle:
        return yaml.safe_load(handle) or {}


def _sqlserver_collection_defs():
    """실제 적재되는 collector 파일만 읽어 {metric_name: (tier, type, key_labels)}."""
    defs = {}
    base = os.path.join(_STAGE_ROOT, "custom-metrics", "sqlserver")
    for tier in LOADED_SQLSERVER_TIERS:
        path = os.path.join(base, tier + ".yaml")
        if not os.path.exists(path):
            continue
        for metric in _load_yaml(path).get("metrics") or []:
            defs[metric.get("metric_name")] = (tier, metric.get("type"),
                                               list(metric.get("key_labels") or []))
    return defs


def _tier_interval_seconds(tier):
    """monitoring-config.yaml 의 tier 주기(초) — render-tier-intervals.py 와 같은 규칙."""
    cfg = _load_yaml(os.path.join(_STAGE_ROOT, "custom-metrics", "monitoring-config.yaml"))
    body = ((cfg.get("tiers") or {}).get(tier) or {})
    unit = {"seconds": 1, "minutes": 60, "hours": 3600}[body.get("unit", "seconds")]
    return int(body["interval"]) * unit


def _query_file_text(engine):
    with open(os.path.join(_AGENT_ROOT, "promql", "%s_queries.yaml" % engine),
              encoding="utf-8") as handle:
        return handle.read()


def _query_file_code(engine):
    """주석을 제외한 선언부만 — 제외 이유를 적은 주석이 '사용' 으로 오판되지 않게."""
    lines = []
    for line in _query_file_text(engine).splitlines():
        if line.lstrip().startswith("#"):
            continue
        lines.append(line.split("  #", 1)[0])
    return "\n".join(lines)


class CatalogIsExactlyTheVerifiedKeys(unittest.TestCase):
    def test_sqlserver_catalog_keys(self):
        self.assertEqual(set(pt._label_metric_catalog("sqlserver")),
                         set(EXPECTED_SQLSERVER_LABEL_METRICS))

    def test_redis_catalog_keys(self):
        self.assertEqual(set(pt._label_metric_catalog("redis")),
                         set(EXPECTED_REDIS_LABEL_METRICS))

    def test_other_engine_catalogs_are_untouched(self):
        """이번 변경은 두 파일만 건드린다 — 다른 엔진 허용목록이 비면 안 된다."""
        for engine in ("mysql", "postgresql"):
            with self.subTest(engine=engine):
                self.assertTrue(pt._label_metric_catalog(engine), engine)


class EntriesAreGroundedInLoadedCollectors(unittest.TestCase):
    """있는 척 금지 — 엔트리의 이름·종류·라벨이 적재되는 collector 정의와 같다."""

    def setUp(self):
        self.defs = _sqlserver_collection_defs()
        self.catalog = pt._label_metric_catalog("sqlserver")

    def test_metric_name_exists_in_a_loaded_collector(self):
        for key, (metric_name, tier, _labels, _type) in EXPECTED_SQLSERVER_LABEL_METRICS.items():
            with self.subTest(key=key):
                self.assertIn(metric_name, self.defs,
                              "%s: 적재되는 collector 에 없는 지표" % metric_name)
                self.assertEqual(self.defs[metric_name][0], tier)
                self.assertIn(metric_name, self.catalog[key]["query"])

    def test_preserve_labels_match_collector_key_labels(self):
        for key, (metric_name, _tier, labels, _type) in EXPECTED_SQLSERVER_LABEL_METRICS.items():
            with self.subTest(key=key):
                self.assertEqual(sorted(self.defs[metric_name][2]), sorted(labels))
                self.assertEqual(sorted(self.catalog[key]["preserve_labels"]), sorted(labels))

    def test_counter_collectors_are_consumed_as_rate_and_gauges_are_not(self):
        """counter 를 값으로 그냥 읽으면 기동 후 누적치가 '현재값' 으로 오독된다."""
        for key, (metric_name, _tier, _labels, ctype) in EXPECTED_SQLSERVER_LABEL_METRICS.items():
            entry = self.catalog[key]
            with self.subTest(key=key, collector_type=ctype):
                self.assertEqual(self.defs[metric_name][1], ctype)
                if ctype == "counter":
                    self.assertEqual(entry["metric_type"], "counter_rate")
                    self.assertTrue(entry["query"].startswith("rate("), entry["query"])
                else:
                    self.assertEqual(entry["metric_type"], "gauge")
                    self.assertNotIn("rate(", entry["query"])

    def test_metrics_deploy_does_not_load_are_absent_from_the_query_file(self):
        """제외 이유는 주석에 남기되, 선언부에서는 질의로 쓰이지 않아야 한다."""
        code = _query_file_code("sqlserver")
        for name in NOT_LOADED_SQLSERVER_METRIC_NAMES:
            with self.subTest(metric=name):
                self.assertNotIn(name, code)

    def test_every_entry_cites_its_collector_source(self):
        for key, (metric_name, tier, _l, _t) in EXPECTED_SQLSERVER_LABEL_METRICS.items():
            with self.subTest(key=key):
                self.assertEqual(self.catalog[key]["source_definition"],
                                 "custom-metrics/sqlserver/%s.yaml#%s" % (tier, metric_name))

    def test_canonical_coverage_claim_matches_the_recording_rules(self):
        """주석이 'recorded 가 아니라 query_time' 이라고 적은 목록이 실제와 같은지."""
        path = os.path.join(_STAGE_ROOT, "prometheus", "recording-rules-ha-canonical.yaml")
        if not os.path.exists(path):
            self.skipTest("recording rules 파일 없음")
        with open(path, encoding="utf-8") as handle:
            rules = handle.read()
        for key, (metric_name, _t, _l, _ty) in EXPECTED_SQLSERVER_LABEL_METRICS.items():
            recorded = ("record: dbha:%s:max" % metric_name) in rules
            with self.subTest(key=key):
                self.assertEqual(not recorded, metric_name in QUERY_TIME_ONLY_SQLSERVER,
                                 "%s: 녹음 규칙 유무와 주석의 coverage 주장이 다르다" % metric_name)


class RedisEntriesHaveInRepoEvidence(unittest.TestCase):
    def setUp(self):
        self.catalog = pt._label_metric_catalog("redis")

    def test_entries_use_the_cmd_dimension_only(self):
        for key, metric_name in EXPECTED_REDIS_LABEL_METRICS.items():
            with self.subTest(key=key):
                entry = self.catalog[key]
                self.assertEqual(entry["preserve_labels"], ["cmd"])
                self.assertIn(metric_name, entry["query"])
                self.assertTrue(entry["query"].startswith("rate("), entry["query"])
                self.assertEqual(entry["metric_type"], "counter_rate")

    def test_metric_names_have_canonical_recording_rules(self):
        path = os.path.join(_STAGE_ROOT, "prometheus", "recording-rules-ha-canonical.yaml")
        if not os.path.exists(path):
            self.skipTest("recording rules 파일 없음")
        with open(path, encoding="utf-8") as handle:
            rules = handle.read()
        for metric_name in EXPECTED_REDIS_LABEL_METRICS.values():
            with self.subTest(metric=metric_name):
                self.assertIn("record: dbha:%s:rate5m" % metric_name, rules)

    def test_cmd_label_use_is_demonstrated_by_a_dashboard(self):
        path = os.path.join(_STAGE_ROOT, "dashboards", "grafana-elasticache.json")
        if not os.path.exists(path):
            self.skipTest("대시보드 없음")
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn("dbha:redis_commands_total:rate5m{cmd=", text)

    def test_key_name_bearing_metrics_stay_out(self):
        code = _query_file_code("redis")
        for name in EXCLUDED_REDIS_METRIC_NAMES:
            with self.subTest(metric=name):
                self.assertNotIn(name, code)


class TopNCapsDifferPerEntryAndAreEnforced(unittest.TestCase):
    """상한 차이 — 엔트리별 max_top_n 이 실제로 다르고 경계가 지켜진다."""

    def _entries(self):
        for engine in ("sqlserver", "redis"):
            for key, entry in pt._label_metric_catalog(engine).items():
                yield engine, key, entry

    def test_entry_caps_are_not_all_the_same(self):
        caps = {key: entry["max_top_n"] for _e, key, entry in self._entries()}
        self.assertGreater(len(set(caps.values())), 1,
                           "엔트리별 상한 차이가 없으면 이 검증은 의미가 없다: %r" % caps)
        self.assertEqual(caps["active_sessions_by_wait_type"], 15)
        self.assertEqual(caps["sessions_by_status"], 10)

    def test_entry_cap_boundary_is_exact(self):
        for _engine, key, entry in self._entries():
            cap = entry["max_top_n"]
            with self.subTest(key=key, cap=cap):
                self.assertEqual(pt._bounded_top_n(entry, cap), (cap, None))
                value, err = pt._bounded_top_n(entry, cap + 1)
                self.assertIsNone(value)
                self.assertEqual(err["status"], "INVALID_TOP_N")
                self.assertEqual(err["max_top_n"], cap)

    def test_default_top_n_is_inside_the_entry_cap(self):
        for _engine, key, entry in self._entries():
            with self.subTest(key=key):
                value, err = pt._bounded_top_n(entry, None)
                self.assertIsNone(err)
                self.assertEqual(value, entry["default_top_n"])
                self.assertLessEqual(value, entry["max_top_n"])

    def test_module_hard_cap_bounds_every_entry(self):
        for _engine, key, entry in self._entries():
            with self.subTest(key=key):
                self.assertLessEqual(entry["max_top_n"], pt.LABEL_METRIC_HARD_CAP)


class FreshnessIsDerivedFromTheScrapeIntervalOnly(unittest.TestCase):
    """신선도 차이 — 수집 주기를 흡수해 max_age 를 느슨하게 만들지 않는다."""

    def _entries(self):
        for engine in ("sqlserver", "redis"):
            for key, entry in pt._label_metric_catalog(engine).items():
                yield engine, key, entry

    def test_declared_scrape_interval_matches_the_prometheus_default(self):
        for _engine, key, entry in self._entries():
            with self.subTest(key=key):
                self.assertEqual(entry["scrape_interval_seconds"], SCRAPE_INTERVAL_SECONDS)

    def test_max_age_is_exactly_the_scrape_interval_times_the_factor(self):
        expected = SCRAPE_INTERVAL_SECONDS * FRESHNESS_FACTOR
        for _engine, key, entry in self._entries():
            with self.subTest(key=key):
                self.assertEqual(float(entry["max_age_seconds"]), expected)

    def test_max_age_never_exceeds_the_canonical_liveness_gate(self):
        """게이트보다 느슨한 허용치는 '질의에서 이미 걸러진 것' 을 신선하다고 말한다."""
        for _engine, key, entry in self._entries():
            with self.subTest(key=key):
                self.assertLessEqual(float(entry["max_age_seconds"]),
                                     pt.HA_DEFAULT_MAX_AGE_SECONDS)

    def test_collector_lag_is_disclosed_and_matches_monitoring_config(self):
        """수집 주기는 max_age 에 숨기지 않고 tier 설정값 그대로 드러낸다."""
        for key, (_name, tier, _l, _t) in EXPECTED_SQLSERVER_LABEL_METRICS.items():
            entry = pt._label_metric_catalog("sqlserver")[key]
            with self.subTest(key=key, tier=tier):
                self.assertEqual(entry["collector_interval_seconds"],
                                 _tier_interval_seconds(tier))

    def test_sqlserver_tiers_really_differ_in_collector_lag(self):
        lags = {key: pt._label_metric_catalog("sqlserver")[key]["collector_interval_seconds"]
                for key in EXPECTED_SQLSERVER_LABEL_METRICS}
        self.assertEqual(set(lags.values()), {_tier_interval_seconds("realtime"),
                                              _tier_interval_seconds("standard")})

    def test_redis_entries_declare_no_collector_interval(self):
        """redis_exporter 는 스크레이프 시점에 INFO 를 읽는다 — 없는 주기를 적지 않는다."""
        for key in EXPECTED_REDIS_LABEL_METRICS:
            with self.subTest(key=key):
                self.assertNotIn("collector_interval_seconds",
                                 pt._label_metric_catalog("redis")[key])


class ToolHonoursPerEntryCapsAndFreshness(unittest.TestCase):
    """가짜 AMP 로 도구를 실제 실행해, 엔트리 차이가 결과에 나타나는지 본다."""

    INSTANCE = "db-prod-1"
    NOW = 1_780_000_000.0

    def setUp(self):
        self._real_query_amp = pt.query_amp
        self.addCleanup(setattr, pt, "query_amp", self._real_query_amp)
        self.queries = []

    def _install_amp(self, series, observed):
        def fake(promql, amp_endpoint=None, region=None):
            self.queries.append(promql)
            if promql.startswith("count("):
                return {"status": "success",
                        "result": [{"metric": {}, "value": [self.NOW, str(len(series))]}]}
            if promql.startswith("min("):
                return {"status": "success",
                        "result": [{"metric": {}, "value": [self.NOW, str(observed)]}]}
            return {"status": "success", "result": list(series)}
        pt.query_amp = fake

    def _series(self, engine, key, count):
        labels = pt._label_metric_catalog(engine)[key]["preserve_labels"]
        out = []
        for i in range(count):
            metric = {"instance": self.INSTANCE}
            for name in labels:
                metric[name] = "%s-%03d" % (name, i)
            out.append({"metric": metric, "value": [self.NOW, str(i)]})
        return out

    def test_entry_cap_is_rejected_before_any_amp_call(self):
        for engine in ("sqlserver", "redis"):
            for key, entry in pt._label_metric_catalog(engine).items():
                with self.subTest(engine=engine, key=key):
                    self.queries = []
                    self._install_amp([], self.NOW - 5)
                    out = pt.get_engine_label_metrics(engine, self.INSTANCE, key,
                                                      top_n=entry["max_top_n"] + 1)
                    self.assertEqual(out["status"], "INVALID_TOP_N", out)
                    self.assertEqual(self.queries, [])

    def test_entry_cap_is_accepted_and_reported(self):
        for engine in ("sqlserver", "redis"):
            for key, entry in pt._label_metric_catalog(engine).items():
                cap = entry["max_top_n"]
                with self.subTest(engine=engine, key=key, cap=cap):
                    self.queries = []
                    self._install_amp(self._series(engine, key, cap), self.NOW - 5)
                    out = pt.get_engine_label_metrics(engine, self.INSTANCE, key, top_n=cap)
                    self.assertIn(out["status"], ("OK", "PARTIAL"), out)
                    self.assertEqual(out["top_n"], cap)
                    self.assertLessEqual(len(out["series"]), cap)
                    self.assertTrue(out["query"].startswith("topk(%d," % cap), out["query"])

    def test_declared_max_age_is_the_one_the_tool_applies(self):
        for engine in ("sqlserver", "redis"):
            for key, entry in pt._label_metric_catalog(engine).items():
                with self.subTest(engine=engine, key=key):
                    self._install_amp(self._series(engine, key, 1), self.NOW - 5)
                    out = pt.get_engine_label_metrics(engine, self.INSTANCE, key)
                    self.assertEqual(out["status"], "OK", out)
                    self.assertEqual(out["max_age_seconds"], float(entry["max_age_seconds"]))

    def test_a_sample_just_past_the_declared_age_is_stale(self):
        for engine in ("sqlserver", "redis"):
            for key, entry in pt._label_metric_catalog(engine).items():
                age = float(entry["max_age_seconds"]) + 1
                with self.subTest(engine=engine, key=key):
                    self._install_amp(self._series(engine, key, 1), self.NOW - age)
                    out = pt.get_engine_label_metrics(engine, self.INSTANCE, key)
                    self.assertEqual(out["status"], "NO_DATA", out)
                    self.assertEqual(out["reason"], "stale_source_timestamp")
                    self.assertEqual(out["series"], [])

    def test_labels_and_collector_lag_reach_the_caller(self):
        key = "wait_time_ms_by_wait_type"
        self._install_amp([{"metric": {"instance": self.INSTANCE, "wait_type": "PAGEIOLATCH_SH",
                                       "pod": "exp-0"},
                            "value": [self.NOW, "7"]}], self.NOW - 5)
        out = pt.get_engine_label_metrics("sqlserver", self.INSTANCE, key)
        self.assertEqual(out["status"], "OK", out)
        self.assertEqual(out["series"][0]["labels"]["wait_type"], "PAGEIOLATCH_SH")
        self.assertNotIn("pod", out["series"][0]["labels"])
        self.assertEqual(out["unit"], "milliseconds/sec")
        self.assertIs(out["free_promql_allowed"], False)
        self.assertNotIn("secret", json.dumps(out, default=str))


if __name__ == "__main__":
    unittest.main(verbosity=2)
