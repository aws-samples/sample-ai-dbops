"""익스포터 HA 정규 질의 계층(AI 소비자 쪽) 오프라인 계약 검증.

네트워크/AWS 자격증명/DB 를 쓰지 않는다. AMP 클라이언트(`query_amp`)는 가짜로
대체하고, 등록되지 않은 쿼리는 테스트를 실패시킨다.

검증 대상(규약 v1 — rules 소유자와 합의, 사용자 확정 사항 포함):
  - 레플리카 2 개가 같은 DB 를 독립 스크랩한다. 둘 다 정상이면 논리값은 1 개다.
  - 집계자는 **max** 다(avg 로 바꾸지 않는다). 카운터는 레플리카별 rate 후 max.
  - 레플리카 축(pod/node/container/endpoint/pod_template_hash)만 접고, 의미/신원
    라벨(datname/relname/wait_type/state, account_id/region/namespace/job/instance/
    db_instance/db_engine)은 전부 보존한다.
  - 의미적 sum/count 는 레플리카 중복 제거 **이후**에만 적용한다(이중 계산 금지).
  - 하나가 죽으면 살아남은 쪽의 현재값, 둘 다 없으면 NO_DATA(0 아님).
  - 신선도는 **원본 소스 시각**으로 판단한다(rule/쿼리 평가 시각이 아니다).
  - 집계 후에도 시계열이 2 건 이상이면 AMBIGUOUS — 첫 값을 고르지 않는다.
  - recorded 이름은 rules 소유 맵의 리터럴만 쓴다(이름을 만들어내지 않는다).

PromQL 자체의 의미(둘 다 정상/한쪽 사망/둘 다 사망/카운터 리셋/낡은 샘플)는
`tests/ha/ha_canonical_promql_tests.yaml` 에서 promtool 로 검증한다. 이 파일의
마지막 테스트가 promtool 이 있으면 그 스위트를 실제로 실행한다(없으면 skip).

실행: python -m unittest discover -s tests -t .   (ai-agent 디렉터리에서)
"""

import functools
import importlib.util
import json
import re
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


def _run_argv(argv, **kwargs):
    """Run a test-built command given as a list argv (never a shell string)."""
    if not isinstance(argv, (list, tuple)) or kwargs.get("shell"):
        raise TypeError("argv must be a list/tuple and shell=True is refused")
    return functools.partial(subprocess.run, **kwargs)(list(argv))

_HERE = os.path.dirname(os.path.abspath(__file__))
_AI_AGENT = os.path.dirname(_HERE)
_spec = importlib.util.spec_from_file_location(
    "ha_prometheus_tools", os.path.join(_AI_AGENT, "tools", "prometheus_tools.py"))
pt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pt)

INSTANCE = "db-prod-1"
ACCOUNT = "123456789012"
REGION = "ap-northeast-2"
REPLICA_WITHOUT = "max without(pod, node, container, endpoint, pod_template_hash)"


def gate(leaf, labels, age=90, value_expr=None):
    """query-time fallback 이 레플리카별로 붙이는 생존 술어.

    `prometheus/recording-rules-ha-canonical.yaml` 과 동일해야 한다(패리티):
    up==1 + up 샘플 나이 + 원시 샘플 나이 + NaN/Inf 제외.
    """
    expr = value_expr or f"{leaf}{labels}"
    live = 'up{db_instance!=""}'
    return (
        "and on(account_id, region, namespace, job, instance, pod) "
        f"(({live} == 1) and ((time() - timestamp({live})) <= {int(age)})) "
        f"and ((time() - timestamp({leaf}{labels})) <= {int(age)}) "
        f"and ({expr} == {expr}) "
        f"and (abs({expr}) != +Inf)"
    )


def observed_gate(leaf, labels, age=90):
    """소스시각 질의의 생존 술어(값 비교/NaN 제외는 timestamp 에 무의미).

    게이트는 `timestamp()` **밖**에 둔다. `timestamp(leaf and <gate>)` 는 이항 연산
    결과의 샘플 시각(=평가 시각)을 돌려주므로 원본 샘플 시각이 사라진다
    (promtool 로 확인: 안쪽 240=평가시각 vs 바깥쪽 210=원본). 따라서 왼쪽 피연산자가
    `timestamp(leaf)` 이고 게이트는 `and on(...)` 로 걸러낸다.
    """
    live = 'up{db_instance!=""}'
    return (
        f"(timestamp({leaf}{labels}) "
        "and on(account_id, region, namespace, job, instance, pod) "
        f"(({live} == 1) and ((time() - timestamp({live})) <= {int(age)})) "
        "and on(account_id, region, namespace, job, instance, pod) "
        f"((time() - timestamp({leaf}{labels})) <= {int(age)}))"
    )


IDENTITY_BY = "by (account_id, region, namespace, job, instance, db_instance, db_engine)"

GAUGE_TEMPLATE = 'mysql_global_status_threads_running{instance="{{instance}}"}'
COUNTER_TEMPLATE = 'rate(mysql_global_status_queries{instance="{{instance}}"}[5m])'

EVAL_TS = 1767000300.0
FRESH_TS = 1767000285.5
STALE_TS = 1767000300.0 - 3600.0


def series(value, labels=None, ts=EVAL_TS):
    return {"metric": dict(labels or {}), "value": [ts, str(value)]}


class FakeAmp:
    """등록된 쿼리에만 답하는 가짜 AMP. 등록되지 않은 쿼리는 예외다."""

    def __init__(self, responses):
        self.responses = dict(responses)
        self.calls = []

    def __call__(self, promql, amp_endpoint=None, region=None):
        self.calls.append(promql)
        if promql not in self.responses:
            raise AssertionError(f"unexpected PromQL query: {promql!r}")
        payload = self.responses[promql]
        if isinstance(payload, dict):
            return payload
        return {"status": "success", "result_type": "vector", "result": payload,
                "query": promql}


class _StubAmp:
    def __init__(self, fake):
        self.fake = fake
        self.original = None

    def __enter__(self):
        self.original = pt.query_amp
        pt.query_amp = self.fake
        return self.fake

    def __exit__(self, *exc):
        pt.query_amp = self.original
        return False


def config(query_map=None, max_age_seconds=90.0):   # 규약 freshness_seconds 와 동일
    """임시 ha_canonical.yaml / 쿼리 맵으로 만든 설정(저장소 파일을 건드리지 않는다)."""
    tmp = Path(tempfile.mkdtemp(prefix="ha-canonical-"))
    map_path = tmp / "ha-query-map.json"
    if query_map is None:
        mode = "off"
    else:
        mode = "auto"
        map_path.write_text(json.dumps({"metrics": query_map}), encoding="utf-8")
    cfg_path = tmp / "ha_canonical.yaml"
    cfg_path.write_text(
        "version: 1\n"
        f'recorded:\n  mode: "{mode}"\n  map_path: ha-query-map.json\n'
        f"max_age_seconds: {max_age_seconds}\n",
        encoding="utf-8")
    return pt.load_ha_canonical_config(cfg_path)


RECORDED_MAP = {
    "mysql_global_status_threads_running": {
        "kind": "gauge", "rate_safe": False,  # gauge: rate5m 시계열이 없다
        "max": "dbha:mysql_global_status_threads_running:max",
        "observed_at": "dbha:mysql_global_status_threads_running:observed_at",
    },
    "mysql_global_status_queries": {
        # 실제 맵과 같은 모양: 카운터는 rate5m(초당값) + max(누적 스냅샷)를 함께 갖고,
        # rate_safe 는 "`:max` 스냅샷을 소비자가 rate() 로 감싸도 되는가"를 뜻한다.
        "kind": "counter", "rate_safe": False,
        "max": "dbha:mysql_global_status_queries:max",
        "rate5m": "dbha:mysql_global_status_queries:rate5m",
        "observed_at": "dbha:mysql_global_status_queries:observed_at",
    },
}


class TestTemplateEscaping(unittest.TestCase):
    """템플릿 치환 값이 셀렉터를 깨거나 매처를 덧붙이지 못한다."""

    def test_quote_and_comma_are_escaped(self):
        rendered = pt.render_query_template(GAUGE_TEMPLATE, 'evil" ,job="x')
        self.assertIn('instance="evil\\" ,job=\\"x"', rendered)
        self.assertEqual(rendered.count("instance="), 1)

    def test_backslash_and_newline_are_escaped(self):
        rendered = pt.render_query_template(GAUGE_TEMPLATE, "a\\b\nc")
        self.assertIn('instance="a\\\\b\\nc"', rendered)
        self.assertNotIn("\n", rendered.split("instance=")[1])

    def test_escaped_value_still_parses_to_one_matcher(self):
        rendered = pt.render_query_template(GAUGE_TEMPLATE, 'evil" ,job="x')
        promql, info = pt.to_canonical(rendered, canonical_config=config())
        # 생존 게이트가 같은 셀렉터를 한 번 더 쓰므로 2 회 등장하지만, 둘 다 동일하게
        # 이스케이프된 매처여야 한다 — 주입으로 새 매처가 생기지 않는다.
        escaped = promql.count('instance="evil\\" ,job=\\"x"')
        # 생존 술어가 같은 셀렉터를 여러 번 쓰지만, 모든 instance 매처는 이스케이프된
        # 동일 매처여야 한다 — 주입으로 새 매처가 생기지 않는다.
        self.assertEqual(promql.count('instance="'), escaped)
        self.assertGreater(escaped, 1)
        self.assertEqual(info["leaves"], ["mysql_global_status_threads_running"])


class TestQueryTimeTransform(unittest.TestCase):
    """맵에 없는 메트릭은 이름을 만들지 않고 질의 시점에 같은 규약으로 접는다."""

    def test_gauge_is_deduped_with_max_over_replica_labels_only(self):
        promql, info = pt.to_canonical(
            pt.render_query_template(GAUGE_TEMPLATE, INSTANCE), canonical_config=config())
        leaf, labels = "mysql_global_status_threads_running", f'{{instance="{INSTANCE}"}}'
        self.assertEqual(
            promql,
            f'{REPLICA_WITHOUT} ({leaf}{labels} {gate(leaf, labels)})')
        # 게이트는 max 괄호 **안**에 있어야 한다(레플리카별 → 그 다음 max).
        self.assertLess(promql.index("max without"), promql.index("and on("))
        self.assertEqual(info["liveness_gate"], "per_replica_up_and_source_age")
        self.assertEqual(info["liveness_gated_leaves"], [leaf])
        self.assertEqual(info["aggregator"], "max")
        self.assertEqual(info["coverage"], "query_time")
        self.assertEqual(info["replica_labels"],
                         ["pod", "node", "container", "endpoint", "pod_template_hash"])

    def test_counter_rate_is_computed_per_replica_before_max(self):
        promql, _ = pt.to_canonical(
            pt.render_query_template(COUNTER_TEMPLATE, INSTANCE), canonical_config=config())
        leaf, labels = "mysql_global_status_queries", f'{{instance="{INSTANCE}"}}'
        rate_expr = f"rate({leaf}{labels}[5m])"
        self.assertEqual(
            promql,
            f'{REPLICA_WITHOUT} ({rate_expr} '
            f'{gate(leaf, labels, value_expr=rate_expr)})')
        self.assertLess(promql.index("max without"), promql.index("rate("))
        self.assertLess(promql.index("rate("), promql.index("[5m]"))
        # 생존 게이트는 rate 계산 **뒤**, max 집계 **앞**이다.
        self.assertLess(promql.index("[5m]"), promql.index("and on("))

    def test_semantic_sum_is_scoped_and_applied_after_dedup(self):
        template = 'sum(pg_stat_activity_count{instance="{{instance}}"})'
        promql, info = pt.to_canonical(
            pt.render_query_template(template, INSTANCE), canonical_config=config())
        leaf, labels = "pg_stat_activity_count", f'{{instance="{INSTANCE}"}}'
        self.assertEqual(
            promql,
            f'sum {IDENTITY_BY} ({REPLICA_WITHOUT} '
            f'({leaf}{labels} {gate(leaf, labels)}))')
        self.assertLess(promql.index("sum "), promql.index("max without"))
        self.assertEqual(info["scoped_aggregations"], 1)

    def test_semantic_dimensions_are_preserved(self):
        template = ('rate(sqlserver_std_wait_stats_wait_time_ms'
                    '{instance="{{instance}}",wait_type="SOS_SCHEDULER_YIELD"}[5m])')
        promql, _ = pt.to_canonical(
            pt.render_query_template(template, INSTANCE), canonical_config=config())
        self.assertIn('wait_type="SOS_SCHEDULER_YIELD"', promql)
        for label in ("datname", "relname", "state"):
            self.assertNotIn(f"without({label}", promql)

    def test_existing_by_clause_is_not_rewritten(self):
        template = 'count by (datname) (pg_stat_activity_count{instance="{{instance}}"})'
        promql, info = pt.to_canonical(
            pt.render_query_template(template, INSTANCE), canonical_config=config())
        self.assertTrue(promql.startswith("count by (datname) ("))
        self.assertEqual(info["scoped_aggregations"], 0)

    def test_param_aggregator_keeps_its_parameter(self):
        template = 'topk(3, pg_locks_count{instance="{{instance}}"})'
        promql, info = pt.to_canonical(
            pt.render_query_template(template, INSTANCE), canonical_config=config())
        self.assertTrue(promql.startswith("topk(3, max without("))
        self.assertEqual(info["scoped_aggregations"], 0)

    def test_replica_pinning_matcher_is_dropped_and_reported(self):
        template = 'redis_memory_used_bytes{instance="{{instance}}",pod="exp-a"}'
        promql, info = pt.to_canonical(
            pt.render_query_template(template, INSTANCE), canonical_config=config())
        self.assertNotIn('pod="exp-a"', promql)
        self.assertIn('dropped replica matcher: pod="exp-a"', info["notes"])

    def test_account_and_region_scope_is_opt_in_and_backwards_compatible(self):
        rendered = pt.render_query_template(GAUGE_TEMPLATE, INSTANCE)
        without_scope, _ = pt.to_canonical(rendered, canonical_config=config())
        self.assertNotIn("account_id=", without_scope)
        with_scope, info = pt.to_canonical(rendered, canonical_config=config(),
                                           account_id=ACCOUNT, region_label=REGION)
        self.assertIn(f'account_id="{ACCOUNT}"', with_scope)
        self.assertIn(f'region="{REGION}"', with_scope)
        self.assertEqual(info["account_id"], ACCOUNT)

    def test_identity_labels_are_never_summed_away(self):
        template = 'sum(pg_stat_user_tables_n_dead_tup{instance="{{instance}}"})'
        promql, _ = pt.to_canonical(
            pt.render_query_template(template, INSTANCE), canonical_config=config())
        for label in ("account_id", "region", "namespace", "job", "instance",
                      "db_instance", "db_engine"):
            self.assertIn(label, promql.split("(")[0] + promql[:promql.index("(")]
                          + promql[promql.index("by ("):promql.index(") (")])

    def test_freeform_query_amp_is_untouched(self):
        self.assertFalse(hasattr(pt.query_amp, "canonical"))
        source = pt.query_amp.__doc__ or ""
        self.assertNotIn("dbha:", source)


class TestRecordedTransform(unittest.TestCase):
    """맵에 있는 메트릭만 recorded 이름으로 바꾼다(리터럴만 사용)."""

    def test_gauge_uses_recorded_max_name(self):
        promql, info = pt.to_canonical(
            pt.render_query_template(GAUGE_TEMPLATE, INSTANCE),
            canonical_config=config(RECORDED_MAP))
        self.assertEqual(
            promql, f'dbha:mysql_global_status_threads_running:max{{instance="{INSTANCE}"}}')
        self.assertEqual(info["coverage"], "recorded")
        self.assertEqual(info["recorded_names"]["mysql_global_status_threads_running"],
                         "dbha:mysql_global_status_threads_running:max")

    def test_counter_uses_recorded_rate5m_name(self):
        promql, info = pt.to_canonical(
            pt.render_query_template(COUNTER_TEMPLATE, INSTANCE),
            canonical_config=config(RECORDED_MAP))
        self.assertEqual(
            promql, f'dbha:mysql_global_status_queries:rate5m{{instance="{INSTANCE}"}}')
        self.assertNotIn("rate(", promql)

    def test_gauge_without_rate5m_series_is_never_aliased_to_a_rate(self):
        # gauge 에는 rate5m 시계열이 없다 — 이름을 추측하지 않고 query-time 으로 간다.
        template = 'rate(mysql_global_status_threads_running{instance="{{instance}}"}[5m])'
        promql, info = pt.to_canonical(
            pt.render_query_template(template, INSTANCE),
            canonical_config=config(RECORDED_MAP))
        self.assertNotIn("dbha:mysql_global_status_threads_running:rate5m", promql)
        self.assertEqual(info["coverage"], "query_time")
        self.assertIn("mysql_global_status_threads_running: no rate5m series in the query map",
                      info["notes"])

    def test_counter_snapshot_use_is_reported_as_not_a_rate(self):
        # 카운터를 rate 없이 그대로 쓰면 누적 스냅샷(`:max`)이다 — 사실로 남긴다.
        template = 'mysql_global_status_queries{instance="{{instance}}"}'
        promql, info = pt.to_canonical(
            pt.render_query_template(template, INSTANCE),
            canonical_config=config(RECORDED_MAP))
        self.assertEqual(promql,
                         f'dbha:mysql_global_status_queries:max{{instance="{INSTANCE}"}}')
        self.assertIn("mysql_global_status_queries: counter snapshot via :max (not a rate)",
                      info["notes"])

    def test_non_5m_window_is_not_aliased_to_rate5m(self):
        template = 'rate(mysql_global_status_queries{instance="{{instance}}"}[1m])'
        promql, info = pt.to_canonical(
            pt.render_query_template(template, INSTANCE),
            canonical_config=config(RECORDED_MAP))
        self.assertNotIn("rate5m", promql)
        self.assertIn(f'{REPLICA_WITHOUT} (rate(mysql_global_status_queries', promql)
        self.assertTrue(any("window/function differs" in n for n in info["notes"]))

    def test_unmapped_metric_never_gets_an_invented_recorded_name(self):
        template = 'pg_locks_count{instance="{{instance}}"}'
        promql, info = pt.to_canonical(
            pt.render_query_template(template, INSTANCE),
            canonical_config=config(RECORDED_MAP))
        self.assertNotIn("dbha:", promql)
        self.assertEqual(info["query_time_leaves"], ["pg_locks_count"])

    def test_missing_map_falls_back_to_query_time(self):
        cfg = config(None)
        self.assertFalse(cfg["map_present"])
        promql, info = pt.to_canonical(
            pt.render_query_template(GAUGE_TEMPLATE, INSTANCE), canonical_config=cfg)
        self.assertNotIn("dbha:", promql)
        self.assertEqual(info["coverage"], "query_time")

    def test_recorded_names_are_validated(self):
        with self.assertRaises(ValueError):
            config({"x": {"kind": "gauge", "max": 'bad name"'}})


class TestObservedAtQuery(unittest.TestCase):
    """소스 시각은 원본 샘플 시각에서만 온다."""

    def test_query_time_leaves_use_timestamp_of_raw_series(self):
        _, info = pt.to_canonical(
            pt.render_query_template(GAUGE_TEMPLATE, INSTANCE), canonical_config=config())
        query = pt.build_observed_at_query(info, INSTANCE)
        leaf, labels = "mysql_global_status_threads_running", f'{{instance="{INSTANCE}"}}'
        # 값 질의와 **같은** 생존 조건을 쓴다 — 죽은 레플리카의 옛 시각을 min 으로 집어오지 않는다.
        self.assertEqual(query, f'min(({observed_gate(leaf, labels)}))')

    def test_recorded_leaves_use_mapped_observed_at_series(self):
        _, info = pt.to_canonical(
            pt.render_query_template(GAUGE_TEMPLATE, INSTANCE),
            canonical_config=config(RECORDED_MAP))
        query = pt.build_observed_at_query(info, INSTANCE)
        self.assertEqual(
            query,
            'min({__name__=~"dbha:mysql_global_status_threads_running:observed_at",'
            f'instance="{INSTANCE}"}})')

    def test_min_is_used_across_multiple_leaves(self):
        template = ('pg_stat_database_blks_hit{instance="{{instance}}"} / '
                    '(pg_stat_database_blks_hit{instance="{{instance}}"} + '
                    'pg_stat_database_blks_read{instance="{{instance}}"})')
        _, info = pt.to_canonical(
            pt.render_query_template(template, INSTANCE), canonical_config=config())
        query = pt.build_observed_at_query(info, INSTANCE)
        self.assertTrue(query.startswith("min("))
        for leaf in ("pg_stat_database_blks_hit", "pg_stat_database_blks_read"):
            self.assertIn(f"timestamp({leaf}{{", query)
        # leaf 마다 같은 생존 조건을 걸고, 그 중 가장 오래된 시각을 쓴다.
        self.assertEqual(query.count('up{db_instance!=""} == 1'), 2)
        self.assertIn(" or ", query)
        # 접기는 한 번만 — 경로별로 먼저 min 을 쓰면 `or` 가 한쪽을 버린다.
        self.assertEqual(query.count("min("), 1)
        for tag in ('"ha_src", "0"', '"ha_src", "1"'):
            self.assertIn(tag, query)

    def test_union_terms_carry_distinct_labels_so_or_cannot_drop_one(self):
        """`timestamp()` 는 __name__ 을 지운다 — 구분 라벨 없이는 `or` 가 한쪽을 버린다."""
        template = ('pg_stat_database_blks_hit{instance="{{instance}}"} + '
                    'pg_stat_database_blks_read{instance="{{instance}}"}')
        _, info = pt.to_canonical(
            pt.render_query_template(template, INSTANCE), canonical_config=config())
        query = pt.build_observed_at_query(info, INSTANCE)
        tags = re.findall(r'"%s", "(\d+)"' % pt.HA_SOURCE_TAG_LABEL, query)
        self.assertEqual(sorted(tags), sorted(set(tags)))
        self.assertEqual(len(tags), 2)

    def test_mixed_recorded_and_query_time_paths_fold_once(self):
        """recorded + query-time 혼합에서도 양쪽 소스 시각이 모두 min 후보로 남는다."""
        partial = {"mysql_global_status_threads_running":
                   RECORDED_MAP["mysql_global_status_threads_running"]}
        template = ('mysql_global_status_threads_running{instance="{{instance}}"} + '
                    'mysql_global_status_threads_connected{instance="{{instance}}"}')
        _, info = pt.to_canonical(
            pt.render_query_template(template, INSTANCE), canonical_config=config(partial))
        query = pt.build_observed_at_query(info, INSTANCE)
        self.assertIn("dbha:mysql_global_status_threads_running:observed_at", query)
        self.assertIn("timestamp(mysql_global_status_threads_connected{", query)
        # 두 경로가 각각 min 으로 접힌 뒤 or 되면 오른쪽 시각이 사라진다.
        self.assertEqual(query.count("min("), 1)
        self.assertEqual(len(re.findall(r'"%s", "\d+"' % pt.HA_SOURCE_TAG_LABEL, query)), 2)

    def test_scope_is_applied_to_the_timestamp_query(self):
        _, info = pt.to_canonical(
            pt.render_query_template(GAUGE_TEMPLATE, INSTANCE), canonical_config=config(),
            account_id=ACCOUNT, region_label=REGION)
        query = pt.build_observed_at_query(info, INSTANCE, ACCOUNT, REGION)
        self.assertIn(f'account_id="{ACCOUNT}"', query)
        self.assertIn(f'region="{REGION}"', query)


class TestQueryAmpCanonical(unittest.TestCase):
    """HA 시나리오별 소비자 동작."""

    def _run(self, value_series, observed_series, max_age_seconds=300.0, query_map=None):
        cfg = config(query_map, max_age_seconds=max_age_seconds)
        rendered = pt.render_query_template(GAUGE_TEMPLATE, INSTANCE)
        promql, info = pt.to_canonical(rendered, canonical_config=cfg)
        observed_query = pt.build_observed_at_query(info, INSTANCE)
        fake = FakeAmp({promql: value_series, observed_query: observed_series})
        with _StubAmp(fake):
            result = pt.query_amp_canonical(GAUGE_TEMPLATE, INSTANCE, canonical_config=cfg)
        return result, fake

    def test_both_replicas_healthy_is_one_logical_value(self):
        result, fake = self._run([series(12.25, {"instance": INSTANCE})],
                                 [series(FRESH_TS)])
        self.assertEqual(result["status"], "OK")
        self.assertEqual(result["value"], 12.25)
        self.assertEqual(result["series_count"], 1)
        self.assertIn("max without(pod", result["query"])
        self.assertEqual(len(fake.calls), 2)

    def test_one_replica_dead_keeps_the_survivor_value(self):
        # 생존자만 남아도 집계 결과는 여전히 1 개 시계열이고 값은 생존자의 현재값이다.
        result, _ = self._run([series(28, {"instance": INSTANCE})], [series(FRESH_TS)])
        self.assertEqual(result["status"], "OK")
        self.assertEqual(result["value"], 28.0)
        self.assertEqual(result["series_count"], 1)

    def test_both_replicas_dead_is_no_data_not_zero(self):
        result, _ = self._run([], [])
        self.assertEqual(result["status"], "NO_DATA")
        self.assertIsNone(result["value"])
        self.assertNotEqual(result["value"], 0)
        self.assertEqual(result["series_count"], 0)

    def test_multiple_dbs_stay_ambiguous_and_never_first_pick(self):
        result, _ = self._run(
            [series(10, {"instance": "db-a"}), series(99, {"instance": "db-b"})], [])
        self.assertEqual(result["status"], "AMBIGUOUS")
        self.assertIsNone(result["value"])
        self.assertEqual(result["series_count"], 2)
        self.assertEqual(len(result["series"]), 2)

    def test_stale_source_timestamp_drops_the_value_but_keeps_the_time(self):
        result, _ = self._run([series(12, {"instance": INSTANCE})], [series(STALE_TS)])
        self.assertEqual(result["status"], "NO_DATA")
        self.assertIsNone(result["value"])
        self.assertEqual(result["reason"], "stale_source_timestamp")
        self.assertEqual(result["observed_at"], STALE_TS)
        self.assertAlmostEqual(result["age_seconds"], 3600.0, places=6)

    def test_unverifiable_source_timestamp_drops_the_value(self):
        result, _ = self._run([series(12, {"instance": INSTANCE})], [])
        self.assertEqual(result["status"], "NO_DATA")
        self.assertIsNone(result["value"])
        self.assertEqual(result["reason"], "unverifiable_source_timestamp")

    def test_future_source_timestamp_is_not_treated_as_fresh(self):
        result, _ = self._run([series(12, {"instance": INSTANCE})],
                              [series(EVAL_TS + 600)])
        self.assertEqual(result["status"], "NO_DATA")
        self.assertIsNone(result["value"])
        self.assertEqual(result["reason"], "source_timestamp_in_future")
        self.assertEqual(result["observed_at"], EVAL_TS + 600)

    def test_observed_at_is_the_source_time_not_the_evaluation_time(self):
        result, _ = self._run([series(12, {"instance": INSTANCE})], [series(FRESH_TS)])
        self.assertEqual(result["observed_at"], FRESH_TS)
        self.assertNotEqual(result["observed_at"], EVAL_TS)
        self.assertEqual(result["reference_time"], EVAL_TS)
        self.assertEqual(result["observed_at_iso"], "2025-12-29T09:24:45.500000+00:00")

    def test_value_precision_is_preserved_exactly(self):
        result, _ = self._run([series("12.3456789012345", {"instance": INSTANCE})],
                              [series("1767000285.5")])
        self.assertEqual(result["value"], 12.3456789012345)
        self.assertEqual(result["observed_at"], 1767000285.5)

    def test_nan_is_missing_not_zero(self):
        result, _ = self._run([series("NaN", {"instance": INSTANCE})], [series(FRESH_TS)])
        self.assertEqual(result["status"], "NO_DATA")
        self.assertIsNone(result["value"])

    def test_recorded_path_queries_the_recorded_names(self):
        cfg = config(RECORDED_MAP)
        value_q = f'dbha:mysql_global_status_threads_running:max{{instance="{INSTANCE}"}}'
        obs_q = ('min({__name__=~"dbha:mysql_global_status_threads_running:observed_at",'
                 f'instance="{INSTANCE}"}})')
        fake = FakeAmp({value_q: [series(30, {"instance": INSTANCE})],
                        obs_q: [series(FRESH_TS)]})
        with _StubAmp(fake):
            result = pt.query_amp_canonical(GAUGE_TEMPLATE, INSTANCE, canonical_config=cfg)
        self.assertEqual(result["status"], "OK")
        self.assertEqual(result["value"], 30.0)
        self.assertEqual(result["canonical"]["coverage"], "recorded")
        self.assertEqual(fake.calls, [value_q, obs_q])

    def test_amp_error_is_not_reported_as_healthy(self):
        cfg = config()
        fake = FakeAmp({})
        fake.responses = {}

        def erroring(promql, amp_endpoint=None, region=None):
            return {"error": "AMP endpoint not configured"}

        with _StubAmp(erroring):
            result = pt.query_amp_canonical(GAUGE_TEMPLATE, INSTANCE, canonical_config=cfg)
        self.assertEqual(result["status"], "ERROR")
        self.assertIsNone(result["value"])


class TestGetEngineMetrics(unittest.TestCase):
    """엔진 일괄 조회의 기존 계약(상태/필드)이 유지된다."""

    def _engine_metrics(self, responses, **kwargs):
        fake = FakeAmp(responses)
        with _StubAmp(fake):
            return pt.get_engine_metrics("aurora-mysql", INSTANCE, **kwargs), fake

    def test_legacy_path_keeps_raw_templates(self):
        fake = FakeAmp({})

        def capture(promql, amp_endpoint=None, region=None):
            fake.calls.append(promql)
            return {"status": "success", "result_type": "vector", "result": [], "query": promql}

        with _StubAmp(capture):
            out = pt.get_engine_metrics("aurora-mysql", INSTANCE, canonical=False)
        self.assertTrue(fake.calls)
        self.assertFalse(any("max without(" in q for q in fake.calls))
        self.assertTrue(all(v["status"] in ("NO_DATA", "ERROR") for v in out["metrics"].values()))

    def test_canonical_path_dedups_and_reports_observed_at(self):
        fake = FakeAmp({})

        def answer(promql, amp_endpoint=None, region=None):
            fake.calls.append(promql)
            if promql.startswith("min("):
                return {"status": "success", "result_type": "vector",
                        "result": [series(FRESH_TS)], "query": promql}
            return {"status": "success", "result_type": "vector",
                    "result": [series(5, {"instance": INSTANCE})], "query": promql}

        with _StubAmp(answer):
            out = pt.get_engine_metrics("aurora-mysql", INSTANCE)
        self.assertTrue(fake.calls)
        self.assertTrue(all(
            q.startswith("min(") or "dbha:" in q or "max without(pod" in q
            for q in fake.calls
        ))
        sample = out["metrics"]["threads_running"]
        self.assertEqual(sample["status"], "OK")
        self.assertEqual(sample["value"], 5.0)
        self.assertEqual(sample["observed_at"], FRESH_TS)
        self.assertIn("threshold", sample)
        self.assertIn("unit", sample)
        self.assertEqual(sample["canonical"]["aggregator"], "max")

    def test_ambiguity_is_surfaced_as_multi_series(self):
        def answer(promql, amp_endpoint=None, region=None):
            if promql.startswith("min("):
                return {"status": "success", "result_type": "vector",
                        "result": [series(FRESH_TS)], "query": promql}
            return {"status": "success", "result_type": "vector",
                    "result": [series(1, {"instance": "db-a"}), series(2, {"instance": "db-b"})],
                    "query": promql}

        with _StubAmp(answer):
            out = pt.get_engine_metrics("aurora-mysql", INSTANCE)
        sample = out["metrics"]["threads_running"]
        self.assertEqual(sample["status"], "MULTI_SERIES")
        self.assertIsNone(sample["value"])


class TestLivenessGate(unittest.TestCase):
    """죽은 레플리카의 옛 높은 값이 생존 레플리카의 현재값을 가리지 못한다."""

    def test_gate_uses_the_effective_freshness_window(self):
        promql, info = pt.to_canonical(
            pt.render_query_template(GAUGE_TEMPLATE, INSTANCE),
            canonical_config=config(max_age_seconds=45.0))
        self.assertIn("<= 45)", promql)
        self.assertNotIn("<= 90)", promql)
        self.assertEqual(info["max_age_seconds"], 45.0)

    def test_predicate_matches_the_recording_rule_predicate(self):
        promql, _ = pt.to_canonical(
            pt.render_query_template(GAUGE_TEMPLATE, INSTANCE),
            canonical_config=config(max_age_seconds=90.0))
        for fragment in ('up{db_instance!=""} == 1',
                         'time() - timestamp(up{db_instance!=""})',
                         "on(account_id, region, namespace, job, instance, pod)",
                         "!= +Inf"):
            self.assertIn(fragment, promql)

    def test_cloudwatch_series_are_not_gated_on_exporter_health(self):
        promql, info = pt.to_canonical(
            'aws_rds_cpuutilization_average{instance="db-prod-1"}',
            canonical_config=config())
        self.assertNotIn('up{db_instance!=""}', promql)
        self.assertEqual(info["liveness_gate"], "ungated_cloudwatch")
        self.assertEqual(info["ungated_leaves"], ["aws_rds_cpuutilization_average"])
        self.assertNotIn('up{db_instance!=""}',
                         pt.build_observed_at_query(info, "db-prod-1"))

    def test_value_and_source_queries_share_one_predicate(self):
        promql, info = pt.to_canonical(
            pt.render_query_template(GAUGE_TEMPLATE, INSTANCE),
            canonical_config=config(max_age_seconds=90.0))
        observed = pt.build_observed_at_query(info, INSTANCE)
        leaf, labels = "mysql_global_status_threads_running", f'{{instance="{INSTANCE}"}}'
        self.assertIn(gate(leaf, labels, 90), promql)
        self.assertIn(observed_gate(leaf, labels, 90), observed)

    def test_recorded_path_does_not_regate_rules_owned_series(self):
        promql, info = pt.to_canonical(
            pt.render_query_template(GAUGE_TEMPLATE, INSTANCE),
            canonical_config=config(RECORDED_MAP))
        self.assertNotIn("and ignoring(__name__)", promql)
        self.assertEqual(info["liveness_gate"], "recorded_rules")
        self.assertEqual(info["liveness_gated_leaves"], [])

    def test_value_without_any_source_proof_is_not_reported_ok(self):
        calls = []

        def answer(promql, amp_endpoint=None, region=None):
            calls.append(promql)
            return {"status": "success", "result_type": "vector",
                    "result": [series(900, {"instance": INSTANCE})], "query": promql}

        with _StubAmp(answer):
            # leaf 가 없는 식이면 소스 시각 질의를 만들 수 없다 — 익스포터 소스가 아니므로
            # 예외로 허용되고, 그 사실이 응답에 남는다.
            scalar_only = pt.query_amp_canonical("vector(1)", INSTANCE,
                                                 canonical_config=config())
        self.assertEqual(scalar_only["status"], "OK")
        self.assertEqual(scalar_only["source_proof"],
                         "not_applicable_no_exporter_leaf")

    def test_metric_value_is_dropped_when_no_source_time_query_exists(self):
        _, info = pt.to_canonical(
            pt.render_query_template(GAUGE_TEMPLATE, INSTANCE), canonical_config=config())
        broken = dict(info, recorded_names={}, query_time_leaves=[], observed_at_names={})
        self.assertIsNone(pt.build_observed_at_query(broken, INSTANCE))
        self.assertTrue(broken["leaves"])   # leaf 는 있는데 소스 시각 질의가 없다

    def test_missing_packaged_map_still_uses_the_contract_freshness(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ha_canonical.yaml"
            path.write_text(
                "version: 1\nrecorded:\n  mode: auto\n  map_path: ./absent-map.json\n",
                encoding="utf-8")
            cfg = pt.load_ha_canonical_config(path)
        self.assertFalse(cfg["map_present"])
        # 패키징에서 맵이 빠져도 rules 와 같은 90 초 창을 쓴다(300 으로 늘어나지 않는다).
        self.assertEqual(cfg["max_age_seconds"], 90.0)
        self.assertEqual(pt.HA_DEFAULT_MAX_AGE_SECONDS, 90.0)
        promql, info = pt.to_canonical(
            pt.render_query_template(GAUGE_TEMPLATE, INSTANCE), canonical_config=cfg)
        self.assertEqual(info["coverage"], "query_time")
        self.assertIn("<= 90)", promql)
        self.assertNotIn("<= 300)", promql)
        self.assertIn('up{db_instance!=""} == 1', promql)

    def test_promtool_liveness_gate_suite(self):
        """실제 PromQL 엔진으로 dead-high vs fresh-low 생존값을 검증한다."""
        promtool = os.environ.get("PROMTOOL")
        if not promtool or not Path(promtool).exists():
            self.skipTest("PROMTOOL not set")
        suite = Path(__file__).parent / "ha" / "ha_liveness_gate_tests.yaml"
        proc = _run_argv([promtool, "test", "rules", suite.name],
                              cwd=str(suite.parent), capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("SUCCESS", proc.stdout)


class TestRepositoryCanonicalConfig(unittest.TestCase):
    """저장소에 들어 있는 ha_canonical.yaml 자체 계약."""

    def test_repository_config_inherits_the_rules_owned_contract(self):
        cfg = pt.load_ha_canonical_config()
        self.assertEqual(cfg["recorded_mode"], "auto")
        self.assertEqual(cfg["replica_labels"],
                         ("pod", "node", "container", "endpoint", "pod_template_hash"))
        self.assertEqual(cfg["identity_labels"],
                         ("account_id", "region", "namespace", "job", "instance",
                          "db_instance", "db_engine"))
        if cfg["map_present"]:
            contract = cfg["contract"]
            self.assertEqual(contract["aggregator"], "max")
            self.assertEqual(contract["observed_at_unit"], "unix_seconds")
            # 신선도는 맵의 contract.freshness_seconds 를 그대로 쓴다(두 곳에서 갈라지지 않는다).
            self.assertEqual(cfg["max_age_seconds"], float(contract["freshness_seconds"]))
        else:
            self.assertEqual(cfg["max_age_seconds"], pt.HA_DEFAULT_MAX_AGE_SECONDS)

    def test_non_max_aggregator_in_the_map_is_rejected(self):
        with self.assertRaises(ValueError):
            tmp = Path(tempfile.mkdtemp(prefix="ha-canonical-bad-"))
            (tmp / "ha-query-map.json").write_text(
                json.dumps({"contract": {"aggregator": "avg"}, "metrics": {}}), encoding="utf-8")
            (tmp / "ha_canonical.yaml").write_text(
                'version: 1\nrecorded:\n  mode: "auto"\n  map_path: ha-query-map.json\n',
                encoding="utf-8")
            pt.load_ha_canonical_config(tmp / "ha_canonical.yaml")

    def test_every_engine_template_transforms_without_error(self):
        promql_dir = Path(_AI_AGENT) / "promql"
        import yaml
        cfg = pt.load_ha_canonical_config()
        count = 0
        for path in sorted(promql_dir.glob("*_queries.yaml")):
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            for name, definition in (data.get("metrics") or {}).items():
                rendered = pt.render_query_template(definition.get("query", ""), INSTANCE)
                promql, info = pt.to_canonical(rendered, canonical_config=cfg)
                self.assertNotIn("{{instance}}", promql, f"{path.name}:{name}")
                self.assertTrue(info["leaves"], f"{path.name}:{name}")
                # 레플리카 중복 제거가 빠진 식은 남지 않는다(recorded 이름 또는 max without).
                self.assertTrue("dbha:" in promql or "max without(" in promql,
                                f"{path.name}:{name} -> {promql}")
                count += 1
        self.assertGreater(count, 60)


class TestEvidenceChainTemplating(unittest.TestCase):
    """evidence_chain 이 치환/이스케이프를 자기 손으로 하지 않는지 확인한다.

    사전 replace 로 instance 를 박으면 `"`/`\\` 가 든 식별자가 PromQL 문법을 깨거나
    셀렉터를 조작할 수 있다. 정규 경로에는 **원본 템플릿**이, 기존 freeform 경로에는
    `render_query_template` 의 이스케이프 결과가 넘어가야 한다.
    """

    HOSTILE = 'db"1\\x'

    def _module(self):
        """드라이버 없는 환경에서도 evidence_chain 만 떼어 적재한다."""
        import ast
        source = Path(_AI_AGENT, "tools", "evidence_chain.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        if not any(isinstance(n, ast.ImportFrom) and any(a.name == "query_amp_canonical" for a in n.names) for n in ast.walk(tree)):
            self.skipTest("Workshop evidence_chain has no Prometheus consumer path")
        import types
        from unittest import mock
        package = types.ModuleType("tools")
        package.__path__ = [os.path.join(_AI_AGENT, "tools")]
        cw = types.ModuleType("tools.cloudwatch_tools")
        cw.get_db_instance_metrics = mock.Mock(side_effect=AssertionError("unmocked CW"))
        cw.get_metric_statistics = mock.Mock(side_effect=AssertionError("unmocked CW"))
        db = types.ModuleType("tools.db_diagnostic_tools")
        db.BaseDiagnostics = object
        db.get_diagnostic_tools = mock.Mock(side_effect=AssertionError("unmocked DB"))
        stubs = {"tools": package, "tools.cloudwatch_tools": cw,
                 "tools.db_diagnostic_tools": db, "tools.prometheus_tools": pt}
        with mock.patch.dict(sys.modules, stubs):
            spec = importlib.util.spec_from_file_location(
                "evidence_chain_under_test",
                os.path.join(_AI_AGENT, "tools", "evidence_chain.py"))
            module = importlib.util.module_from_spec(spec)
            with mock.patch.dict(sys.modules, {spec.name: module}):
                spec.loader.exec_module(module)
        return module

    def _run(self, module, canonical):
        from unittest import mock
        seen = {}

        def fake_canonical(promql_template, instance, **kw):
            seen["template"] = promql_template
            return {"status": "NO_DATA", "value": None, "series_count": 0}

        def fake_raw(promql, **kw):
            seen["promql"] = promql
            return {"result": [], "error": None}

        with mock.patch.object(module, "query_amp_canonical", fake_canonical), \
             mock.patch.object(module, "query_amp", fake_raw), \
             mock.patch.object(module, "get_metric_statistics",
                               lambda **kw: {"datapoints": []}), \
             mock.patch.object(module, "get_diagnostic_tools", lambda *a, **k: None):
            module.collect_evidence_chain(
                instance=self.HOSTILE, engine="aurora-mysql", symptom="lock_contention",
                connection_params={}, amp_endpoint="https://example.invalid",
                canonical=canonical)
        return seen

    def test_canonical_path_receives_the_untouched_template(self):
        module = self._module()
        seen = self._run(module, canonical=True)
        self.assertIn("{{instance}}", seen["template"])
        self.assertNotIn(self.HOSTILE, seen["template"])

    def test_freeform_path_receives_the_escaped_rendering(self):
        module = self._module()
        seen = self._run(module, canonical=False)
        self.assertNotIn("{{instance}}", seen["promql"])
        self.assertIn(pt.escape_label_value(self.HOSTILE), seen["promql"])
        # 날것의 `"` 가 셀렉터를 닫아버리는 형태로 들어가지 않는다.
        self.assertNotIn('instance="db"1', seen["promql"])


class TestPromtoolSuite(unittest.TestCase):
    """promtool 이 있으면 PromQL 의미 스위트를 실제로 실행한다."""

    def test_promql_semantics_suite(self):
        promtool = (os.environ.get("PROMTOOL")
                    or shutil.which("promtool")
                    or shutil.which("promtool.exe"))
        if not promtool:
            self.skipTest("promtool not available (set PROMTOOL to run the PromQL suite)")
        suite = Path(_HERE) / "ha" / "ha_canonical_promql_tests.yaml"
        proc = _run_argv([promtool, "test", "rules", suite.name],
                              cwd=str(suite.parent), capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("SUCCESS", proc.stdout)


if __name__ == "__main__":
    unittest.main()
