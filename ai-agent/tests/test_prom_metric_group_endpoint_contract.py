"""metric_group 선택 · AMP endpoint 해석 · 라벨 카탈로그 소비 배선 오프라인 시험.

이 저장소의 prometheus_tools.py 와 promql/{mysql,postgresql}_queries.yaml,
config/prometheus_config.yaml 만 읽는다. 네트워크·AWS·DB 접근은 없다 — AMP 응답은
query_amp 를 가짜 함수로 바꿔 만든다. 따라서 이 시험이 보장하는 것은 코드의 분기·
상한·거부 논리와 선언↔수집정의 대조이며, 실제 AMP/익스포터 동작은 아니다.

Covered:
  1. metric_group 은 실제로 질의 집합을 고른다 — core 기본(extended 지표 미질의),
     extended 는 선언된 집합만, all 은 합집합. 응답에 metric_group 이 실린다.
  2. 잘못된 그룹은 INVALID_METRIC_GROUP, 비어 있는 그룹은 EMPTY_METRIC_GROUP
     (available_metric_groups 동봉) 으로 거부하고 **AMP 를 호출하지 않는다**.
  3. group 키가 없는 기존 파일은 core 로 본다(기본 조회 집합 불변).
  4. endpoint 우선순위: 명시 인자 > prometheus_config.yaml > AMP_QUERY_ENDPOINT.
  5. 빈 endpoint(워크숍 기본)·미설정·https 아님·/api/v1 포함(remote_write)은 거부하고
     HTTP 요청을 만들지 않는다. 거부 사유를 문자열로 남긴다.
  6. region 우선순위: 인자 > config > AWS_REGION/AWS_DEFAULT_REGION > 기본 리전.
  7. 이 edition 의 prometheus_config.yaml 계약: 키 집합과 endpoint 형태.
  8. label_metrics 허용목록은 선언된 키만 가지며, 각 엔트리의 메트릭 이름·라벨이
     이 edition 의 custom-metrics 수집 정의에 **실제로 존재**한다(있는 척 금지).
     수집 정의가 없는 지표 이름은 파일에 등장하지 않는다.
  9. get_engine_label_metrics 실행: 라벨 차원 보존, 엔트리 기본 top_n, 상한 밖 top_n
     거부, 허용목록 밖 키 거부, endpoint 없으면 ERROR(요청 없음).
"""

import importlib
import os
import re
import sys
import types
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_AGENT_ROOT = os.path.abspath(os.path.join(_HERE, ".."))
_STAGE_ROOT = os.path.abspath(os.path.join(_AGENT_ROOT, ".."))

# 설치되지 않은 서드파티는 스텁으로 둔다 — 이 시험은 그 라이브러리 동작을 보지 않는다.
for _name, _attrs in (
    ("strands", {"tool": lambda f=None, **kw: (f if f else (lambda g: g))}),
    ("numpy", {"array": lambda *a, **k: None, "ndarray": object,
               "float64": float, "argsort": lambda *a, **k: None}),
    ("requests", {"request": lambda *a, **k: None, "Response": object}),
    ("boto3", {"Session": lambda *a, **k: None, "client": lambda *a, **k: None}),
):
    try:
        importlib.import_module(_name)
    except ImportError:
        _mod = types.ModuleType(_name)
        for _k, _v in _attrs.items():
            setattr(_mod, _k, _v)
        sys.modules[_name] = _mod

if _AGENT_ROOT not in sys.path:
    sys.path.insert(0, _AGENT_ROOT)

import yaml  # noqa: E402

from tools import prometheus_tools as pt  # noqa: E402

LEAK_LABEL_VALUE = "leak"  # 응답에서 걸러져야 하는 가짜 라벨 값

_AMP_ENV_KEYS = ("AMP_QUERY_ENDPOINT", "AMP_ENDPOINT", "AWS_REGION", "AWS_DEFAULT_REGION")

# 수집 정의가 없어 소비 배선을 만들지 않기로 한 지표(STOP_prom 배제 결정).
UNCOLLECTED_METRIC_NAMES = (
    "mysql_std_statement_histogram_samples_histogram_samples",
    "mysql_std_statement_histogram_samples_histogram_buckets",
    "mysql_std_replication_applier_lag_apply_lag_seconds",
    "mysql_std_replication_applier_lag_last_applied_age_seconds",
    "mysql_std_replication_applier_lag_worker_running",
    "mysql_std_replication_applier_channel_delay_pending",
    "mysql_std_replication_applier_channel_remaining_delay_seconds",
    "mysql_std_replication_applier_channel_applier_running",
    "mysql_std_binlog_group_commit_stages_instruments_enabled",
    "mysql_std_binlog_group_commit_stages_stage_wait_seconds",
    "pg_std_connection_distribution",
)

EXPECTED_MYSQL_LABEL_METRICS = {
    "binlog_commit_sync_wait_seconds", "mdl_contention_by_type", "lock_wait_objects",
    "errors_by_code", "ps_consumer_enabled_flags", "active_sessions_by_state",
    "purge_lag_by_metric",
}
EXPECTED_PG_LABEL_METRICS = {
    "active_sessions_by_wait_event", "top_sql_by_avg_time", "top_sql_by_total_time",
    "temp_blocks_written_by_query", "lock_counts_by_mode", "lock_max_wait_seconds_by_mode",
    "replication_replay_lag_seconds", "table_dead_tuples", "table_bloat_pct",
    "table_xid_wraparound_usage_pct", "unused_index_size_bytes", "seq_scan_rows_read",
}


def _load_yaml(path):
    with open(path, encoding="utf-8") as handle:
        return yaml.safe_load(handle) or {}


def _mysql_collection_defs():
    """custom-metrics/mysql/sql-exporter/*.yaml → {metric_name: (type, key_labels)}"""
    defs = {}
    base = os.path.join(_STAGE_ROOT, "custom-metrics", "mysql", "sql-exporter")
    for tier in ("standard", "realtime", "deep", "nonaws"):
        path = os.path.join(base, tier + ".yaml")
        if not os.path.exists(path):
            continue
        for metric in _load_yaml(path).get("metrics") or []:
            defs[metric.get("metric_name")] = (metric.get("type"),
                                               list(metric.get("key_labels") or []))
    return defs


def _pg_collection_defs():
    """custom-metrics/postgresql/*.yaml → {<query_key>_<column>: (usage, label_columns)}"""
    defs = {}
    base = os.path.join(_STAGE_ROOT, "custom-metrics", "postgresql")
    for tier in ("standard", "realtime", "deep"):
        path = os.path.join(base, tier + ".yaml")
        if not os.path.exists(path):
            continue
        for key, body in _load_yaml(path).items():
            if not isinstance(body, dict):
                continue
            labels, values = [], {}
            for column in body.get("metrics") or []:
                if not isinstance(column, dict):
                    continue
                for name, meta in column.items():
                    usage = (meta or {}).get("usage")
                    if usage == "LABEL":
                        labels.append(name)
                    else:
                        values[name] = usage
            for name, usage in values.items():
                defs["%s_%s" % (key, name)] = (usage, labels)
    return defs


class _EnvSandbox(unittest.TestCase):
    """AMP 관련 환경변수는 시험마다 초기화한다 — 바깥 환경이 판정을 바꾸지 못하게."""

    def setUp(self):
        self._saved_env = {k: os.environ.pop(k, None) for k in _AMP_ENV_KEYS}
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class MetricGroupSelection(_EnvSandbox):
    """metric_group 이 kwargs 흡수가 아니라 실제 질의 집합 선택인지."""

    INSTANCE = "db-1"

    def setUp(self):
        super().setUp()
        self.calls = []
        self._real_query_amp = pt.query_amp

        def fake_query_amp(promql, amp_endpoint=None, region=None):
            self.calls.append(promql)
            return {"status": "success", "result_type": "vector", "result": [],
                    "query": promql}

        pt.query_amp = fake_query_amp
        self.addCleanup(lambda: setattr(pt, "query_amp", self._real_query_amp))

    def _queried_metric_names(self):
        return " ".join(self.calls)

    def test_core_is_the_default_and_excludes_extended_metrics(self):
        queries = pt._load_engine_queries("mysql")["metrics"]
        core = {k for k, v in queries.items()
                if (v.get("group") or pt.DEFAULT_METRIC_GROUP) == "core"}
        extended = {k for k, v in queries.items() if v.get("group") == "extended"}
        self.assertTrue(extended, "mysql_queries.yaml 에 extended 선언이 있어야 한다")

        result = pt.get_engine_metrics("mysql", self.INSTANCE, canonical=False)

        self.assertEqual(result["metric_group"], "core")
        self.assertEqual(set(result["metrics"]), core)
        self.assertEqual(len(self.calls), len(core))
        for name in extended:
            self.assertNotIn(name, result["metrics"])
        self.assertNotIn("mysql_rt_active_sessions_total_active_sessions",
                         self._queried_metric_names())

    def test_extended_queries_only_the_declared_extended_set(self):
        queries = pt._load_engine_queries("mysql")["metrics"]
        extended = {k for k, v in queries.items() if v.get("group") == "extended"}

        result = pt.get_engine_metrics("mysql", self.INSTANCE, canonical=False,
                                       metric_group="extended")

        self.assertEqual(result["metric_group"], "extended")
        self.assertEqual(set(result["metrics"]), extended)
        self.assertEqual(len(self.calls), len(extended))
        self.assertIn("mysql_rt_active_sessions_total_active_sessions",
                      self._queried_metric_names())

    def test_all_is_the_union_of_core_and_extended(self):
        queries = pt._load_engine_queries("mysql")["metrics"]

        result = pt.get_engine_metrics("mysql", self.INSTANCE, canonical=False,
                                       metric_group="all")

        self.assertEqual(result["metric_group"], "all")
        self.assertEqual(set(result["metrics"]), set(queries))
        self.assertEqual(len(self.calls), len(queries))

    def test_unknown_group_is_rejected_before_any_query(self):
        result = pt.get_engine_metrics("mysql", self.INSTANCE, canonical=False,
                                       metric_group="deep")

        self.assertEqual(result["status"], "INVALID_METRIC_GROUP")
        self.assertEqual(result["metric_group"], "deep")
        self.assertEqual(self.calls, [])

    def test_empty_group_reports_available_groups_without_querying(self):
        pg_queries = pt._load_engine_queries("postgresql")["metrics"]
        self.assertFalse([k for k, v in pg_queries.items() if v.get("group") == "extended"],
                         "이 시험은 postgresql 에 extended 선언이 없는 상태를 전제한다")

        result = pt.get_engine_metrics("postgresql", self.INSTANCE, canonical=False,
                                       metric_group="extended")

        self.assertEqual(result["status"], "EMPTY_METRIC_GROUP")
        self.assertEqual(result["available_metric_groups"], ["core"])
        self.assertEqual(self.calls, [])

    def test_files_without_group_keys_stay_in_core(self):
        legacy = {"a": {"query": "x"}, "b": {"query": "y"}}
        self.assertEqual(set(pt._select_metric_group(legacy, "core")), {"a", "b"})
        self.assertEqual(pt._select_metric_group(legacy, "extended"), {})
        self.assertEqual(set(pt._select_metric_group(legacy, "all")), {"a", "b"})


class AmpEndpointResolution(_EnvSandbox):
    """AMP 질의 대상은 '명시 인자 > config > 질의용 환경변수' 로만 정해진다."""

    GOOD = "https://aps-workspaces.ap-northeast-2.amazonaws.com/workspaces/ws-1111"
    OTHER = "https://aps-workspaces.ap-northeast-2.amazonaws.com/workspaces/ws-2222"
    REMOTE_WRITE = GOOD + "/api/v1/remote_write"

    def test_argument_wins_over_config_and_env(self):
        os.environ["AMP_QUERY_ENDPOINT"] = self.OTHER
        endpoint, region, err = pt._resolve_amp_target(
            self.GOOD, None, config={"amp": {"endpoint": self.OTHER, "region": "us-east-1"}})
        self.assertIsNone(err)
        self.assertEqual(endpoint, self.GOOD)
        self.assertEqual(region, "us-east-1")

    def test_config_wins_over_env(self):
        os.environ["AMP_QUERY_ENDPOINT"] = self.OTHER
        endpoint, _region, err = pt._resolve_amp_target(
            None, None, config={"amp": {"endpoint": self.GOOD}})
        self.assertIsNone(err)
        self.assertEqual(endpoint, self.GOOD)

    def test_empty_config_endpoint_falls_back_to_query_env(self):
        os.environ["AMP_QUERY_ENDPOINT"] = self.GOOD + "/"
        endpoint, _region, err = pt._resolve_amp_target(
            None, None, config={"amp": {"endpoint": "", "workspace_id": ""}})
        self.assertIsNone(err)
        self.assertEqual(endpoint, self.GOOD, "후행 슬래시는 제거한다")

    def test_remote_write_endpoint_is_refused_with_a_reason(self):
        os.environ["AMP_QUERY_ENDPOINT"] = self.REMOTE_WRITE
        endpoint, _region, err = pt._resolve_amp_target(None, None, config={"amp": {}})
        self.assertEqual(endpoint, "")
        self.assertIn("/api/v1", err["error"])
        self.assertIn("remote_write", err["error"])

    def test_non_https_endpoint_is_refused_with_a_reason(self):
        os.environ["AMP_QUERY_ENDPOINT"] = "http://aps-workspaces.internal/workspaces/ws-1"
        endpoint, _region, err = pt._resolve_amp_target(None, None, config={"amp": {}})
        self.assertEqual(endpoint, "")
        self.assertIn("https://", err["error"])

    def test_nothing_configured_names_both_ways_to_configure(self):
        _endpoint, _region, err = pt._resolve_amp_target(None, None, config={})
        self.assertTrue(err["error"].startswith("AMP endpoint not configured."))
        self.assertIn("prometheus_config.yaml", err["error"])
        self.assertIn("AMP_QUERY_ENDPOINT", err["error"])

    def test_region_priority(self):
        cfg = {"amp": {"endpoint": self.GOOD, "region": "ap-southeast-1"}}
        self.assertEqual(pt._resolve_amp_target("x", "eu-west-1", config=cfg)[1], "eu-west-1")
        self.assertEqual(pt._resolve_amp_target(None, None, config=cfg)[1], "ap-southeast-1")
        os.environ["AWS_REGION"] = "us-west-2"
        self.assertEqual(
            pt._resolve_amp_target(None, None, config={"amp": {"endpoint": self.GOOD}})[1],
            "us-west-2")
        os.environ.pop("AWS_REGION")
        os.environ["AWS_DEFAULT_REGION"] = "us-east-2"
        self.assertEqual(
            pt._resolve_amp_target(None, None, config={"amp": {"endpoint": self.GOOD}})[1],
            "us-east-2")
        os.environ.pop("AWS_DEFAULT_REGION")
        self.assertEqual(
            pt._resolve_amp_target(None, None, config={"amp": {"endpoint": self.GOOD}})[1],
            pt.DEFAULT_AMP_REGION)

    def test_unresolved_endpoint_makes_no_http_request(self):
        sent = []

        def explode(*args, **kwargs):
            sent.append((args, kwargs))
            raise AssertionError("endpoint 가 없으면 요청을 만들지 않아야 한다")

        real_request, real_load = pt._sigv4_request, pt._load_config
        pt._sigv4_request = explode
        pt._load_config = lambda: {"amp": {"endpoint": ""}}
        try:
            instant = pt.query_amp("up")
            ranged = pt.query_amp_range("up", "0", "1")
        finally:
            pt._sigv4_request = real_request
            pt._load_config = real_load

        self.assertIn("AMP endpoint not configured.", instant["error"])
        self.assertIn("AMP endpoint not configured.", ranged["error"])
        self.assertEqual(sent, [])


class EditionConfigContract(unittest.TestCase):
    """이 edition 의 prometheus_config.yaml 자체 계약(edition 차이는 보존한다)."""

    def test_config_exists_with_the_shared_key_set(self):
        self.assertTrue(pt.CONFIG_PATH.exists(), str(pt.CONFIG_PATH))
        config = _load_yaml(pt.CONFIG_PATH)
        for section in ("amp", "compression", "scrape", "labels", "exporters",
                        "recording_rules"):
            self.assertIn(section, config)
        for key in ("workspace_id", "endpoint", "region", "service_name"):
            self.assertIn(key, config["amp"])

    def test_configured_endpoint_is_either_empty_or_a_query_base_url(self):
        endpoint = (_load_yaml(pt.CONFIG_PATH)["amp"]["endpoint"] or "").strip()
        if endpoint:
            self.assertTrue(endpoint.startswith("https://"), endpoint)
            self.assertNotIn("/api/v1", endpoint)
        else:
            # 빈 값은 의도된 상태다 — 도구가 자리표시자 주소로 요청하지 않고 거부한다.
            _resolved, _region, err = pt._resolve_amp_target(
                None, None, config=_load_yaml(pt.CONFIG_PATH))
            self.assertTrue(err["error"].startswith("AMP endpoint not configured."))


class LabelMetricCatalogWiring(unittest.TestCase):
    """label_metrics 허용목록이 실제 수집 정의와 1:1 로 맞는지(있는 척 금지)."""

    def test_mysql_catalog_is_exactly_the_verified_keys(self):
        self.assertEqual(set(pt._label_metric_catalog("mysql")), EXPECTED_MYSQL_LABEL_METRICS)

    def test_postgresql_catalog_is_exactly_the_verified_keys(self):
        self.assertEqual(set(pt._label_metric_catalog("postgresql")), EXPECTED_PG_LABEL_METRICS)

    def test_aurora_aliases_resolve_to_the_same_catalog(self):
        self.assertEqual(pt._label_metric_catalog("aurora-mysql"),
                         pt._label_metric_catalog("mysql"))
        self.assertEqual(pt._label_metric_catalog("aurora-postgresql"),
                         pt._label_metric_catalog("postgresql"))

    def test_uncollected_metric_names_are_absent_from_both_query_files(self):
        for engine in ("mysql", "postgresql"):
            path = os.path.join(_AGENT_ROOT, "promql", "%s_queries.yaml" % engine)
            with open(path, encoding="utf-8") as handle:
                text = handle.read()
            for name in UNCOLLECTED_METRIC_NAMES:
                with self.subTest(engine=engine, metric=name):
                    self.assertNotIn(name + "{", text)

    def test_every_mysql_label_entry_matches_a_collection_definition(self):
        defs = _mysql_collection_defs()
        for key, entry in pt._label_metric_catalog("mysql").items():
            with self.subTest(metric=key):
                names = re.findall(r"([a-zA-Z_][a-zA-Z0-9_]*)\s*\{", entry["query"])
                self.assertEqual(len(names), 1, entry["query"])
                self.assertIn(names[0], defs, "수집 정의 없는 지표를 선언했다")
                _type, key_labels = defs[names[0]]
                for label in entry["preserve_labels"]:
                    self.assertIn(label, key_labels)
                self.assertTrue(entry["source_definition"].endswith(names[0]))

    def test_every_postgresql_label_entry_matches_a_collection_definition(self):
        defs = _pg_collection_defs()
        for key, entry in pt._label_metric_catalog("postgresql").items():
            with self.subTest(metric=key):
                names = re.findall(r"([a-zA-Z_][a-zA-Z0-9_]*)\s*\{", entry["query"])
                self.assertEqual(len(names), 1, entry["query"])
                self.assertIn(names[0], defs, "수집 정의 없는 지표를 선언했다")
                _usage, label_columns = defs[names[0]]
                for label in entry["preserve_labels"]:
                    self.assertIn(label, label_columns)
                self.assertTrue(entry["source_definition"].endswith(names[0]))

    def test_freshness_allowance_is_three_intervals_or_the_ha_floor(self):
        """주기×3 이지만 HA 규약 기본창(90s)보다 좁히지 않는다 — 10s realtime 은 90 이다."""
        for engine in ("mysql", "postgresql"):
            for key, entry in pt._label_metric_catalog(engine).items():
                with self.subTest(engine=engine, metric=key):
                    interval = entry["scrape_interval_seconds"]
                    self.assertEqual(entry["max_age_seconds"],
                                     max(interval * 3, pt.HA_DEFAULT_MAX_AGE_SECONDS))


class LabelMetricConsumptionPath(_EnvSandbox):
    """허용목록 엔트리를 실제로 실행해 라벨 차원과 상한이 유지되는지(AMP 는 가짜)."""

    ENDPOINT = "https://aps-workspaces.ap-northeast-2.amazonaws.com/workspaces/ws-1111"
    NOW = 1_780_000_000.0

    def setUp(self):
        super().setUp()
        self.calls = []
        self._real_query_amp = pt.query_amp
        self.addCleanup(lambda: setattr(pt, "query_amp", self._real_query_amp))
        pt.query_amp = self._fake_query_amp

    def _fake_query_amp(self, promql, amp_endpoint=None, region=None):
        self.calls.append(promql)
        if promql.startswith("count("):
            return self._scalar(2)
        if promql.startswith("min("):
            return self._scalar(self.NOW - 5)
        return {
            "status": "success", "result_type": "vector", "query": promql,
            "result": [
                {"metric": {"lock_type": "TABLE", "lock_status": "PENDING",
                            "instance": "db-1", "pod": "exporter-a",
                            "aws_secret_access_key": LEAK_LABEL_VALUE},
                 "value": [self.NOW, "7"]},
                {"metric": {"lock_type": "SCHEMA", "lock_status": "GRANTED",
                            "instance": "db-1"},
                 "value": [self.NOW, "3"]},
            ],
        }

    def _scalar(self, value):
        return {"status": "success", "result_type": "vector",
                "result": [{"metric": {}, "value": [self.NOW, str(value)]}]}

    def test_labels_are_preserved_and_private_keys_dropped(self):
        result = pt.get_engine_label_metrics(
            "mysql", "db-1", "mdl_contention_by_type", amp_endpoint=self.ENDPOINT)

        self.assertIn(result["status"], ("OK", "PARTIAL"))
        self.assertEqual(result["top_n"], 5, "엔트리 default_top_n 을 쓴다")
        self.assertEqual([s["value"] for s in result["series"]], [7.0, 3.0])
        self.assertEqual(result["series"][0]["labels"]["lock_type"], "TABLE")
        self.assertEqual(result["series"][0]["labels"]["lock_status"], "PENDING")
        self.assertNotIn("aws_secret_access_key", result["series"][0]["labels"])
        self.assertNotIn("pod", result["series"][0]["labels"], "레플리카 축은 보존하지 않는다")
        self.assertFalse(result["free_promql_allowed"])
        self.assertTrue(result["query"].startswith("topk(5,"))
        self.assertIn("mysql_std_mdl_contention_by_type_lock_count", result["query"])

    def test_unknown_metric_is_refused_with_the_allowlist(self):
        result = pt.get_engine_label_metrics(
            "mysql", "db-1", "replication_applier_lag_seconds_by_worker",
            amp_endpoint=self.ENDPOINT)

        self.assertEqual(result["status"], "UNKNOWN_LABEL_METRIC")
        self.assertEqual(set(result["available_metrics"]), EXPECTED_MYSQL_LABEL_METRICS)
        self.assertEqual(self.calls, [])

    def test_top_n_outside_the_entry_bound_is_refused(self):
        entry = pt._label_metric_catalog("mysql")["mdl_contention_by_type"]
        too_big = min(entry["max_top_n"], pt.LABEL_METRIC_HARD_CAP) + 1

        result = pt.get_engine_label_metrics(
            "mysql", "db-1", "mdl_contention_by_type", top_n=too_big,
            amp_endpoint=self.ENDPOINT)

        self.assertEqual(result["status"], "INVALID_TOP_N")
        self.assertEqual(self.calls, [])

    def test_postgresql_entries_run_through_the_same_path(self):
        result = pt.get_engine_label_metrics(
            "postgresql", "db-1", "lock_counts_by_mode", top_n=2,
            amp_endpoint=self.ENDPOINT)

        self.assertIn(result["status"], ("OK", "PARTIAL"))
        self.assertEqual(result["top_n"], 2)
        self.assertTrue(result["query"].startswith("topk(2,"))
        self.assertIn("pg_std_lock_counts_waiting_count", result["query"])

    def test_without_an_endpoint_the_label_path_reports_the_error(self):
        pt.query_amp = self._real_query_amp
        sent = []

        def explode(*args, **kwargs):
            sent.append(1)
            raise AssertionError("endpoint 가 없으면 요청을 만들지 않아야 한다")

        real_request, real_load = pt._sigv4_request, pt._load_config
        pt._sigv4_request = explode
        pt._load_config = lambda: {"amp": {"endpoint": ""}}
        try:
            result = pt.get_engine_label_metrics("mysql", "db-1", "mdl_contention_by_type")
        finally:
            pt._sigv4_request = real_request
            pt._load_config = real_load

        self.assertIn(result["status"], ("ERROR", "NO_DATA"))
        self.assertIn("AMP endpoint not configured.",
                      result.get("error") or result.get("series_total_unverified") or "")
        self.assertEqual(sent, [])


if __name__ == "__main__":
    unittest.main()
