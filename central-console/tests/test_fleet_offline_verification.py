"""fleet 진단 독립 오프라인 검증(offline-verification 경로) — 네트워크/실 AWS/실 DB 없음.

이 파일은 정본 runtime(diagnosis.py / service.py / store.py)을 수정하지 않고,
test_fleet_diagnosis.py 가 비워 둔 구간만 추가로 덮는다.

  1) CloudWatch 경로 fail-closed(빈 응답/부분응답/예외/NextToken/중복 Id/범위 밖 값/미래·과거 시각/예산)
  2) AMP 경로(고정 질의 문자열, 모호 계열, observed_at 부재, 음수, 미래, metric_only, 예산, 제한 시간)
  3) 모델 호출 경계(no_evidence·제한 시간 초과 시 미호출, 근거 JSON 절단, toolUse 무시, 실행형 문구 경고)
  4) service/store 왕복(스코프·condition_id·감사·이력·입력 검증·권한·저장 한도)

하네스는 test_fleet_diagnosis.py 를 그대로 재사용한다(픽스처 중복 금지).
결함을 재현하는 테스트는 '올바른 기대값'을 쓰고 xfail(strict=True) 로 둔다.
수정이 들어오면 XPASS 로 바뀌어 실패하므로, 그때 마커를 지우면 된다.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))


def _load_harness():
    path = _HERE / "test_fleet_diagnosis.py"
    assert path.is_file(), "정본 fleet 테스트 하네스가 필요합니다"
    spec = importlib.util.spec_from_file_location("_fleet_offline_harness", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


H = _load_harness()

ACCOUNT, REGION, NOW = H.ACCOUNT, H.REGION, H.NOW
CPU_QUESTION, SLOW_QUESTION = H.CPU_QUESTION, H.SLOW_QUESTION
CW_STAMP, AMP_STAMP = H.CW_STAMP, H.AMP_STAMP
EMPTY, vector = H.EMPTY, H.vector
fleet_config, service = H.fleet_config, H.service
FakeCloudWatch, FakeBedrock = H.FakeCloudWatch, H.FakeBedrock

from dbops_console.diagnosis import DiagnosisService, ModelError  # noqa: E402
from dbops_console.errors import ConsoleError  # noqa: E402
from dbops_console.service import Service  # noqa: E402
from dbops_console.store import Store  # noqa: E402

SLOW_VALUE_Q = "max by (account_id, region, db_instance, db_engine) (dbha:mysql_global_status_slow_queries:rate5m)"
SLOW_OBSERVED_Q = "min by (account_id, region, db_instance, db_engine) (dbha:mysql_global_status_slow_queries:observed_at)"
SLOW_UP_Q = "max by (account_id, region, db_instance, db_engine) (dbha:mysql_up:max)"

ADMIN = {"name": "administrator", "role": "admin"}
EDITOR = {"name": "author", "role": "editor"}
VIEWER = {"name": "reader", "role": "viewer"}


# ── 헬퍼 ────────────────────────────────────────────────────────────────
def labels(instance, *, engine="mysql", account=ACCOUNT, region=REGION):
    return {"account_id": account, "region": region,
            "db_instance": instance, "db_engine": engine}


class AmpTransport:
    """needle -> (status, payload) 규칙. 질의 문자열을 그대로 기록한다."""

    def __init__(self, rules, default=EMPTY, default_status=200):
        self.rules = list(rules)
        self.default = default
        self.default_status = default_status
        self.queries: list[str] = []

    def request(self, method, url, headers, timeout):
        from urllib.parse import parse_qs, urlsplit

        query = parse_qs(urlsplit(url).query)["query"][0]
        self.queries.append(query)
        for needle, status, payload in self.rules:
            if needle in query:
                return status, json.dumps(payload)
        return self.default_status, json.dumps(self.default)


def amp_slow(values=(), observed=(), *, live=None, value_status=200,
             observed_status=200, live_status=200):
    """values/observed/live: (labels, value) 목록. 고정 질의에 각각 붙인다.

    live 를 주지 않으면 값 계열과 같은 신원으로 up=1 을 돌려준다(익스포터 생존 게이트).
    """
    if live is None:
        live = [(lab, 1.0) for lab, _ in values]
    return AmpTransport([
        ("_up:max", live_status,
         vector(*[(lab, NOW, val) for lab, val in live]) if live else EMPTY),
        (":observed_at", observed_status,
         vector(*[(lab, NOW, val) for lab, val in observed]) if observed else EMPTY),
        (":rate5m", value_status,
         vector(*[(lab, NOW, val) for lab, val in values]) if values else EMPTY),
    ])


def slow_backend(transport, *, config=None, bedrock=None, clock=None):
    return service(config or fleet_config(), transport=transport,
                   bedrock=bedrock if bedrock is not None else FakeBedrock(),
                   clock=clock)


def rows_by_id(result):
    out = {}
    for bucket in ("candidates", "not_candidates", "undetermined", "excluded"):
        for row in result[bucket]:
            out[row["target_id"]] = {**row, "_bucket": bucket}
    return out


class SteppingClock:
    """호출마다 step 초 전진한다(제한 시간 초과 경로 재현용)."""

    def __init__(self, start=NOW, step=10_000.0):
        self.value = float(start) - float(step)
        self.step = float(step)
        self.calls = 0

    def __call__(self):
        self.calls += 1
        self.value += self.step
        return self.value


# ── 1) CloudWatch 경로 fail-closed ──────────────────────────────────────
def cw_backend(values=None, *, config=None, bedrock=None, **kwargs):
    cw = FakeCloudWatch({} if values is None else values, **kwargs)
    bed = bedrock if bedrock is not None else FakeBedrock()
    return service(config or fleet_config(), cloudwatch=cw, bedrock=bed), cw, bed


def test_cw_no_datapoints_is_missing_not_healthy():
    backend, cw, bed = cw_backend({})
    result = backend.diagnose_fleet(CPU_QUESTION)
    rows = rows_by_id(result)
    for target in ("mysql-a", "mysql-b", "mysql-c", "pg-a"):
        assert rows[target]["status"] == "missing"
        assert rows[target]["value"] is None
        assert rows[target]["_bucket"] == "undetermined"
        assert "정상이라는 뜻이 아닙니다" in rows[target]["recommendation"]
    assert result["status"] == "no_evidence"
    assert result["summary"]["model_called"] is False
    assert bed.calls == [], "근거가 없으면 모델을 호출하지 않아야 한다"
    assert len(cw.calls) == 1


def test_cw_partial_status_code_refuses_value():
    backend, _, bed = cw_backend(H.CPU_VALUES, status="PartialData")
    result = backend.diagnose_fleet(CPU_QUESTION)
    rows = rows_by_id(result)
    assert {rows[t]["status"] for t in ("mysql-a", "mysql-b", "mysql-c", "pg-a")} == {"query_failed"}
    assert result["counts"]["candidates"] == 0
    assert bed.calls == []


def test_cw_missing_status_code_is_not_treated_as_complete():
    def drop_status(results):
        return [{k: v for k, v in entry.items() if k != "StatusCode"} for entry in results]

    backend, _, bed = cw_backend(H.CPU_VALUES, mutate=drop_status)
    result = backend.diagnose_fleet(CPU_QUESTION)
    rows = rows_by_id(result)
    assert {rows[t]["status"] for t in ("mysql-a", "mysql-b", "mysql-c", "pg-a")} == {"query_failed"}
    assert bed.calls == []


def test_cw_bool_value_is_not_a_number():
    def to_bool(results):
        return [dict(entry, Values=[True] if entry["Values"] else []) for entry in results]

    backend, _, _ = cw_backend(H.CPU_VALUES, mutate=to_bool)
    rows = rows_by_id(backend.diagnose_fleet(CPU_QUESTION))
    assert all(row["value"] is None for row in rows.values())
    assert "query_failed" in {row["status"] for row in rows.values()}


def test_cw_api_error_marks_all_query_failed_and_skips_model():
    backend, _, bed = cw_backend(H.CPU_VALUES, error=RuntimeError("boom"))
    result = backend.diagnose_fleet(CPU_QUESTION)
    rows = rows_by_id(result)
    assert {rows[t]["status"] for t in ("mysql-a", "pg-a")} == {"query_failed"}
    assert any("GetMetricData" in note for note in result["notes"])
    assert result["status"] == "no_evidence" and bed.calls == []
    assert all("boom" not in json.dumps(note, ensure_ascii=False) for note in result["notes"]), \
        "원시 예외 메시지를 되울리지 않아야 한다"


NEXT_PAGE_MARKER = "tok"   # fake CloudWatch pagination marker


def test_cw_next_token_is_surfaced_not_silently_merged():
    backend, _, _ = cw_backend(H.CPU_VALUES, next_token=NEXT_PAGE_MARKER)
    result = backend.diagnose_fleet(CPU_QUESTION)
    assert any("NextToken" in note for note in result["notes"])


def test_cw_duplicate_id_is_ambiguous_not_arbitrary_pick():
    backend, _, _ = cw_backend(H.CPU_VALUES, mutate=lambda results: results + results[:1])
    result = backend.diagnose_fleet(CPU_QUESTION)
    rows = rows_by_id(result)
    assert rows["mysql-a"]["status"] == "ambiguous_series"
    assert rows["mysql-a"]["value"] is None
    assert any("중복" in note for note in result["notes"])
    assert rows["mysql-b"]["status"] == "ok", "다른 대상은 영향을 받지 않아야 한다"


def test_cw_unexpected_id_is_ignored_with_note():
    def mutate(results):
        return results + [{"Id": "zzz", "StatusCode": "Complete",
                           "Values": [99.0], "Timestamps": [CW_STAMP]}]

    backend, _, _ = cw_backend(H.CPU_VALUES, mutate=mutate)
    result = backend.diagnose_fleet(CPU_QUESTION)
    assert any("요청하지 않은 Id" in note for note in result["notes"])
    assert [row["target_id"] for row in result["candidates"]] == ["mysql-b", "pg-a", "mysql-a"]


def test_cw_value_outside_unit_range_is_rejected():
    values = dict(H.CPU_VALUES, **{"rds-mysql-a": 150.0})
    backend, _, _ = cw_backend(values)
    rows = rows_by_id(backend.diagnose_fleet(CPU_QUESTION))
    assert rows["mysql-a"]["status"] == "query_failed"
    assert any("허용 범위" in note for note in rows["mysql-a"]["notes"])
    assert rows["mysql-b"]["status"] == "ok"


def test_cw_future_timestamp_is_rejected():
    backend, _, _ = cw_backend(H.CPU_VALUES, timestamps={"rds-mysql-b": NOW + 3600.0})
    rows = rows_by_id(backend.diagnose_fleet(CPU_QUESTION))
    assert rows["mysql-b"]["status"] == "query_failed"
    assert any("미래" in note for note in rows["mysql-b"]["notes"])


def test_cw_period_aware_max_age_accepts_normal_five_minute_lag():
    backend, _, _ = cw_backend(H.CPU_VALUES)
    result = backend.diagnose_fleet(CPU_QUESTION)
    rows = rows_by_id(result)
    assert rows["mysql-b"]["status"] == "ok"
    assert result["source"]["max_age_seconds"] == pytest.approx(120.0 + 2 * 300.0)


def test_cw_stale_timestamp_never_becomes_candidate():
    backend, _, bed = cw_backend(H.CPU_VALUES, timestamps={"rds-mysql-b": NOW - 5000.0})
    result = backend.diagnose_fleet(CPU_QUESTION)
    rows = rows_by_id(result)
    assert rows["mysql-b"]["status"] == "stale"
    assert rows["mysql-b"]["_bucket"] == "undetermined"
    assert [row["target_id"] for row in result["candidates"]] == ["pg-a", "mysql-a"]
    assert bed.calls, "근거가 하나라도 있으면 요약은 호출된다"


def test_cw_query_budget_blocks_the_call_entirely():
    backend, cw, bed = cw_backend(H.CPU_VALUES, config=fleet_config(fleet_max_queries=2))
    result = backend.diagnose_fleet(CPU_QUESTION)
    rows = rows_by_id(result)
    assert {rows[t]["status"] for t in ("mysql-a", "mysql-b", "mysql-c", "pg-a")} == {"skipped_limit"}
    assert cw.calls == [], "예산 초과면 AWS 를 호출하지 않아야 한다"
    assert result["limits"]["queries_used"] == 0
    assert bed.calls == []


def test_cw_scope_excludes_unmapped_identifier_and_unsupported_engine():
    backend, _, _ = cw_backend(H.CPU_VALUES)
    result = backend.diagnose_fleet(CPU_QUESTION)
    excluded = {row["target_id"]: row["status"] for row in result["excluded"]}
    assert excluded["mysql-d"] == "identifier_unmapped"
    assert excluded["ora-a"] == "identifier_unmapped"
    assert excluded["redis-a"] == "metric_unsupported"
    assert result["counts"]["evaluated"] == 4
    assert result["status"] == "partial"


# ── 2) AMP 경로 ─────────────────────────────────────────────────────────
def slow_fixture(values, observed=None, **kwargs):
    if observed is None:
        observed = [(lab, AMP_STAMP) for lab, _ in values]
    transport = amp_slow(values, observed, **kwargs)
    return slow_backend(transport), transport


def test_amp_uses_only_the_fixed_canonical_queries():
    backend, transport = slow_fixture([(labels("mysql-a"), 3.5)])
    result = backend.diagnose_fleet(SLOW_QUESTION)
    assert transport.queries == [SLOW_UP_Q, SLOW_VALUE_Q, SLOW_OBSERVED_Q]
    assert result["source"]["queries"] == [SLOW_UP_Q, SLOW_VALUE_Q, SLOW_OBSERVED_Q]
    assert result["source"]["arbitrary_promql"] is False
    assert result["criteria"]["arbitrary_promql"] is False
    assert result["limits"]["queries_used"] == 3
    assert result["source"]["group_by"] == "account_id, region, db_instance, db_engine"


def test_amp_classifies_candidates_and_keeps_deterministic_order():
    backend, _ = slow_fixture([(labels("mysql-a"), 3.5), (labels("mysql-b"), 0.2),
                               (labels("mysql-c"), 1.0)])
    result = backend.diagnose_fleet(SLOW_QUESTION)
    assert [row["target_id"] for row in result["candidates"]] == ["mysql-a", "mysql-c"]
    assert [row["target_id"] for row in result["not_candidates"]] == ["mysql-b"]
    rows = rows_by_id(result)
    assert rows["mysql-d"]["status"] == "missing"
    assert rows["mysql-a"]["query"] == SLOW_VALUE_Q
    assert rows["mysql-a"]["age_seconds"] == pytest.approx(20.0)
    assert result["status"] == "partial"
    assert "조치 필요성 미확정" in rows["mysql-a"]["recommendation"]


def test_amp_missing_observed_at_is_stale_not_ok():
    backend, _ = slow_fixture([(labels("mysql-a"), 3.5)], observed=[])
    rows = rows_by_id(backend.diagnose_fleet(SLOW_QUESTION))
    assert rows["mysql-a"]["status"] == "stale"
    assert rows["mysql-a"]["value"] == pytest.approx(3.5)
    assert any("fail-closed" in note for note in rows["mysql-a"]["notes"])


def test_amp_stale_observed_at_is_not_candidate():
    backend, _ = slow_fixture([(labels("mysql-a"), 3.5)],
                              observed=[(labels("mysql-a"), NOW - 9999.0)])
    result = backend.diagnose_fleet(SLOW_QUESTION)
    rows = rows_by_id(result)
    assert rows["mysql-a"]["status"] == "stale"
    assert result["candidates"] == [] and result["status"] == "no_evidence"


def test_amp_duplicate_db_instance_series_is_ambiguous():
    values = [(labels("mysql-a"), 3.5), (labels("mysql-a"), 99.0)]
    backend, _ = slow_fixture(values)
    rows = rows_by_id(backend.diagnose_fleet(SLOW_QUESTION))
    assert rows["mysql-a"]["status"] == "ambiguous_series"
    assert rows["mysql-a"]["value"] is None


def test_amp_foreign_account_series_must_not_be_attributed_to_registered_target():
    values = [(labels("mysql-a", account="999988887777"), 99.0)]
    observed = [(labels("mysql-a", account="999988887777"), AMP_STAMP)]
    backend, _ = slow_fixture(values, observed=observed)
    result = backend.diagnose_fleet(SLOW_QUESTION)
    rows = rows_by_id(result)
    assert rows["mysql-a"]["status"] != "ok", "다른 계정의 계열을 값으로 쓰면 안 된다"
    assert rows["mysql-a"]["value"] is None
    assert result["candidates"] == []
    assert any("999988887777" in text
               for text in result["source"]["metric_only_instances"])


def test_amp_foreign_region_series_must_not_be_attributed_to_registered_target():
    values = [(labels("mysql-a", region="us-east-1"), 77.0)]
    observed = [(labels("mysql-a", region="us-east-1"), AMP_STAMP)]
    backend, _ = slow_fixture(values, observed=observed)
    rows = rows_by_id(backend.diagnose_fleet(SLOW_QUESTION))
    assert rows["mysql-a"]["status"] != "ok"
    assert rows["mysql-a"]["value"] is None


def test_amp_foreign_engine_label_series_must_not_be_attributed():
    values = [(labels("mysql-a", engine="postgresql"), 88.0)]
    observed = [(labels("mysql-a", engine="postgresql"), AMP_STAMP)]
    backend, _ = slow_fixture(values, observed=observed)
    rows = rows_by_id(backend.diagnose_fleet(SLOW_QUESTION))
    assert rows["mysql-a"]["status"] != "ok"
    assert rows["mysql-a"]["value"] is None


def test_amp_must_consult_exporter_liveness_before_calling_a_value_ok():
    backend, transport = slow_fixture([(labels("mysql-a"), 0.1)])
    result = backend.diagnose_fleet(SLOW_QUESTION)
    assert rows_by_id(result)["mysql-a"]["status"] == "ok"
    assert any("_up" in query or "exporter_live_replicas" in query
               for query in transport.queries), "익스포터 생존을 확인하지 않았다"
    assert transport.queries[0] == SLOW_UP_Q, "생존 확인이 값 질의보다 먼저여야 한다"


def test_amp_target_with_no_series_at_all_is_missing_not_stale():
    """값도 생존 샘플도 없으면 '수집 공백(missing)' 이다. down 과 섞지 않는다."""
    backend, _ = slow_fixture([(labels("mysql-a"), 3.5)])
    rows = rows_by_id(backend.diagnose_fleet(SLOW_QUESTION))
    assert rows["mysql-d"]["status"] == "missing"
    assert rows["mysql-d"]["value"] is None


def test_amp_dead_exporter_without_value_is_still_down():
    backend, _ = slow_fixture([], live=[(labels("mysql-a"), 0.0)])
    rows = rows_by_id(backend.diagnose_fleet(SLOW_QUESTION))
    assert rows["mysql-a"]["status"] == "down"
    assert rows["mysql-b"]["status"] == "missing"


def test_amp_non_finite_up_sample_is_fail_closed_not_down():
    backend, _ = slow_fixture([(labels("mysql-a"), 3.5)],
                              live=[(labels("mysql-a"), "NaN")])
    rows = rows_by_id(backend.diagnose_fleet(SLOW_QUESTION))
    assert rows["mysql-a"]["status"] == "stale"
    assert any("fail-closed" in note for note in rows["mysql-a"]["notes"])


def test_amp_dead_exporter_inside_freshness_window_is_down_not_ok():
    backend, _ = slow_fixture([(labels("mysql-a"), 0.1)],
                              live=[(labels("mysql-a"), 0.0)])
    result = backend.diagnose_fleet(SLOW_QUESTION)
    rows = rows_by_id(result)
    assert rows["mysql-a"]["status"] == "down"
    assert rows["mysql-a"]["value"] is None
    assert any("up=0" in note for note in rows["mysql-a"]["notes"])
    assert result["candidates"] == [] and result["not_candidates"] == []


def test_amp_missing_up_series_is_stale_fail_closed():
    backend, _ = slow_fixture([(labels("mysql-a"), 0.1)], live=[])
    rows = rows_by_id(backend.diagnose_fleet(SLOW_QUESTION))
    assert rows["mysql-a"]["status"] == "stale"
    assert any("fail-closed" in note for note in rows["mysql-a"]["notes"])


def test_amp_up_query_failure_fails_the_engine_closed():
    backend, _ = slow_fixture([(labels("mysql-a"), 0.1)], live_status=500)
    rows = rows_by_id(backend.diagnose_fleet(SLOW_QUESTION))
    assert rows["mysql-a"]["status"] == "query_failed"
    assert rows["mysql-a"]["value"] is None


def test_amp_query_failure_marks_whole_engine_query_failed():
    backend, _ = slow_fixture([(labels("mysql-a"), 3.5)], value_status=500)
    result = backend.diagnose_fleet(SLOW_QUESTION)
    rows = rows_by_id(result)
    assert {rows[t]["status"] for t in ("mysql-a", "mysql-b", "mysql-c", "mysql-d")} == {"query_failed"}
    assert result["status"] == "no_evidence"


def test_amp_observed_query_failure_also_fails_closed():
    backend, _ = slow_fixture([(labels("mysql-a"), 3.5)], observed_status=503)
    rows = rows_by_id(backend.diagnose_fleet(SLOW_QUESTION))
    assert rows["mysql-a"]["status"] == "query_failed"
    assert rows["mysql-a"]["value"] is None


def test_amp_negative_value_is_rejected():
    backend, _ = slow_fixture([(labels("mysql-a"), -1.0)])
    rows = rows_by_id(backend.diagnose_fleet(SLOW_QUESTION))
    assert rows["mysql-a"]["status"] == "query_failed"
    assert any("음수" in note for note in rows["mysql-a"]["notes"])


def test_amp_future_observed_at_is_rejected():
    backend, _ = slow_fixture([(labels("mysql-a"), 3.5)],
                              observed=[(labels("mysql-a"), NOW + 600.0)])
    rows = rows_by_id(backend.diagnose_fleet(SLOW_QUESTION))
    assert rows["mysql-a"]["status"] == "query_failed"
    assert any("미래" in note for note in rows["mysql-a"]["notes"])


def test_amp_non_finite_sample_is_missing():
    backend, _ = slow_fixture([(labels("mysql-a"), "NaN")])
    rows = rows_by_id(backend.diagnose_fleet(SLOW_QUESTION))
    assert rows["mysql-a"]["status"] == "missing"
    assert rows["mysql-a"]["value"] is None


def test_amp_series_without_db_instance_label_is_ignored():
    values = [({"account_id": ACCOUNT, "region": REGION, "db_engine": "mysql"}, 99.0),
              (labels("mysql-a"), 3.5)]
    backend, _ = slow_fixture(values)
    result = backend.diagnose_fleet(SLOW_QUESTION)
    assert [row["target_id"] for row in result["candidates"]] == ["mysql-a"]
    assert result["source"].get("metric_only_instances") in (None, [])


def test_amp_reports_collected_but_unregistered_instances():
    values = [(labels("mysql-a"), 3.5), (labels("mysql-zzz"), 9.0)]
    backend, _ = slow_fixture(values)
    result = backend.diagnose_fleet(SLOW_QUESTION)
    assert result["source"]["metric_only_instances"] == [
        f"{ACCOUNT}/{REGION}/mysql-zzz/mysql"]
    assert any("일치하지 않는 계열" in note for note in result["notes"])


def test_amp_deadline_stops_queries_without_calling_aws():
    clock = SteppingClock()
    transport = amp_slow([(labels("mysql-a"), 3.5)], [(labels("mysql-a"), AMP_STAMP)])
    backend = slow_backend(transport, clock=clock)
    result = backend.diagnose_fleet(SLOW_QUESTION)
    rows = rows_by_id(result)
    assert {rows[t]["status"] for t in ("mysql-a", "mysql-d")} == {"deadline"}
    assert transport.queries == []
    assert result["limits"]["queries_used"] == 0
    assert result["status"] == "no_evidence"


def test_amp_query_budget_skips_the_expensive_engine_only():
    transport = AmpTransport([
        ("dbha:pg_up:max", 200,
         vector((labels("pg-a", engine="postgresql"), NOW, 1.0))),
        ("pg_process_cpu_seconds_total:observed_at", 200,
         vector((labels("pg-a", engine="postgresql"), NOW, AMP_STAMP))),
        ("pg_process_cpu_seconds_total:rate5m", 200,
         vector((labels("pg-a", engine="postgresql"), NOW, 0.42))),
    ])
    backend = slow_backend(transport, config=fleet_config(fleet_max_queries=3))
    result = backend.diagnose_fleet(CPU_QUESTION,
                                    condition={"id": "process_cpu_pct", "threshold": 30.0})
    rows = rows_by_id(result)
    assert rows["pg-a"]["status"] == "ok"
    assert rows["pg-a"]["value"] == pytest.approx(42.0)
    assert rows["pg-a"]["unit"] == "percent_of_one_core"
    assert rows["redis-a"]["status"] == "skipped_limit"
    assert result["limits"]["queries_used"] == 3
    assert len(transport.queries) == 3


def test_amp_multi_series_engine_requires_every_part():
    transport = AmpTransport([
        ("dbha:redis_up:max", 200,
         vector((labels("redis-a", engine="redis"), NOW, 1.0))),
        ("redis_cpu_sys_seconds_total:observed_at", 200,
         vector((labels("redis-a", engine="redis"), NOW, AMP_STAMP))),
        ("redis_cpu_sys_seconds_total:rate5m", 200,
         vector((labels("redis-a", engine="redis"), NOW, 0.5))),
    ])
    backend = slow_backend(transport, config=fleet_config(targets=[
        {"id": "redis-a", "engine": "redis",
         "labels": {"namespace": "dbops", "job": "redis-exporter",
                    "db_instance": "redis-a", "db_engine": "redis"}}]))
    result = backend.diagnose_fleet(CPU_QUESTION,
                                    condition={"id": "process_cpu_pct", "threshold": 30.0})
    rows = rows_by_id(result)
    assert rows["redis-a"]["status"] == "missing", "user 계열이 없으면 합산하지 않아야 한다"
    assert rows["redis-a"]["value"] is None


# ── 3) 모델 호출 경계 ───────────────────────────────────────────────────
class CountingClock:
    """처음 hold 회는 NOW, 그 뒤에는 제한 시간을 넘긴 시각을 돌려준다."""

    def __init__(self, hold):
        self.hold = int(hold)
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return NOW if self.calls <= self.hold else NOW + 1_000_000.0


def test_no_evidence_answer_states_blank_is_not_healthy():
    backend, _, bed = cw_backend({})
    result = backend.diagnose_fleet(CPU_QUESTION)
    assert result["status"] == "no_evidence"
    assert result["summary"]["model_called"] is False
    assert result["summary"]["usage"] is None
    assert "데이터 없음은 정상이라는 뜻이 아닙니다" in result["answer"]
    assert result["answer"] == result["summary"]["reason"]
    assert bed.calls == []


def test_deadline_after_collection_skips_the_model_but_reports_rows():
    # 시계 호출 순서: (1) _rate_check, (2) now, (3) 모델 호출 전 제한 시간 확인.
    # CloudWatch 수집 경로에는 제한 시간 확인이 없어 중간 호출이 없다(F3 관찰).
    bed = FakeBedrock()
    backend = service(fleet_config(), cloudwatch=FakeCloudWatch(H.CPU_VALUES),
                      bedrock=bed, clock=CountingClock(2))
    result = backend.diagnose_fleet(CPU_QUESTION)
    assert result["counts"]["candidates"] == 3
    assert bed.calls == [], "제한 시간을 넘기면 모델을 호출하지 않아야 한다"
    assert result["summary"]["model_called"] is False
    assert "제한 시간" in result["answer"]


def test_model_receives_only_delimited_evidence_and_question():
    bed = FakeBedrock()
    backend = service(fleet_config(), cloudwatch=FakeCloudWatch(H.CPU_VALUES), bedrock=bed)
    backend.diagnose_fleet(CPU_QUESTION)
    prompt = bed.calls[0]["messages"][0]["content"][0]["text"]
    assert prompt.count("<<<EVIDENCE_JSON>>>") == 1
    assert prompt.count("<<<OPERATOR_QUESTION>>>") == 1
    assert CPU_QUESTION in prompt
    assert bed.calls[0]["inferenceConfig"]["temperature"] == 0.0
    assert "tools" not in bed.calls[0]
    assert "보고 전용" in bed.calls[0]["system"][0]["text"] or \
        "report" in bed.calls[0]["system"][0]["text"].lower()


def evidence_json(bed):
    prompt = bed.calls[0]["messages"][0]["content"][0]["text"]
    body = prompt.split("<<<EVIDENCE_JSON>>>\n", 1)[1].split("\n<<<END_EVIDENCE_JSON>>>", 1)[0]
    return body


def test_evidence_truncation_is_flagged_in_usage_and_notes():
    bed = FakeBedrock()
    backend = service(fleet_config(fleet_max_evidence_chars=1000),
                      cloudwatch=FakeCloudWatch(H.CPU_VALUES), bedrock=bed)
    result = backend.diagnose_fleet(CPU_QUESTION)
    assert result["summary"]["usage"]["evidence_truncated"] is True
    assert any("근거 JSON" in note for note in result["notes"])
    assert len(evidence_json(bed)) <= 1000 + 64


def test_truncated_evidence_must_remain_valid_json():
    bed = FakeBedrock()
    backend = service(fleet_config(fleet_max_evidence_chars=1000),
                      cloudwatch=FakeCloudWatch(H.CPU_VALUES), bedrock=bed)
    backend.diagnose_fleet(CPU_QUESTION)
    document = json.loads(evidence_json(bed))
    assert isinstance(document, dict) and document.get("criteria")


def test_truncated_evidence_keeps_whole_numbers_for_the_kept_rows():
    bed = FakeBedrock()
    backend = service(fleet_config(fleet_max_evidence_chars=1200),
                      cloudwatch=FakeCloudWatch(H.CPU_VALUES), bedrock=bed)
    backend.diagnose_fleet(CPU_QUESTION)
    document = json.loads(evidence_json(bed))
    for row in document.get("candidates", []):
        if row.get("value") is not None:
            assert row["value"] == pytest.approx(H.CPU_VALUES[f"rds-{row['target_id']}"])


def test_model_tool_use_attempt_is_ignored_with_note():
    class ToolBedrock(FakeBedrock):
        def converse(self, **kwargs):
            self.calls.append(kwargs)
            return {"output": {"message": {"content": [
                {"toolUse": {"name": "run_sql"}}, {"text": "요약(보고 전용)."}]}},
                "usage": {}, "stopReason": "tool_use"}

    backend = service(fleet_config(), cloudwatch=FakeCloudWatch(H.CPU_VALUES),
                      bedrock=ToolBedrock())
    result = backend.diagnose_fleet(CPU_QUESTION)
    assert result["answer"] == "요약(보고 전용)."
    assert any("도구 호출" in note for note in result["notes"])


def test_execution_shaped_answer_is_flagged():
    backend = service(fleet_config(), cloudwatch=FakeCloudWatch(H.CPU_VALUES),
                      bedrock=FakeBedrock("조치안:\nkubectl delete pod mysql-0"))
    result = backend.diagnose_fleet(CPU_QUESTION)
    assert any("보고 전용" in note for note in result["notes"])


def test_empty_model_answer_is_an_error_not_a_fabricated_summary():
    backend = service(fleet_config(), cloudwatch=FakeCloudWatch(H.CPU_VALUES),
                      bedrock=FakeBedrock("   "))
    with pytest.raises(ModelError):
        backend.diagnose_fleet(CPU_QUESTION)


# ── 4) service / store 왕복 ─────────────────────────────────────────────
class FleetServiceRoundtrip(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        self.store = Store(root / "state/state.db", self.repo)
        self.cw = FakeCloudWatch(H.CPU_VALUES)
        self.backend = service(fleet_config(), cloudwatch=self.cw, bedrock=FakeBedrock())
        self.app = Service(self.repo, self.store, live_enabled=True,
                           diagnosis_backend=self.backend)

    def ask(self, doc, user=ADMIN):
        return self.app.diagnose(user, doc)

    def test_fleet_result_is_persisted_with_scope_and_condition(self):
        doc = self.ask({"scope": "fleet", "engine": "all", "question": CPU_QUESTION})
        self.assertEqual(doc["scope"], "fleet")
        self.assertEqual(doc["condition_id"], "rds_cpu_pct")
        self.assertIsNone(doc["target_id"])
        self.assertTrue(doc["report_only"])
        self.assertEqual(doc["result"]["scope"], "fleet")
        self.assertEqual(doc["result"]["counts"]["candidates"], 3)
        history = self.store.diagnoses()
        self.assertEqual(history[0]["id"], doc["id"])
        self.assertEqual(history[0]["result"]["criteria"]["condition_id"], "rds_cpu_pct")
        events = [row for row in self.store.audits() if row["event"] == "diagnosis_recorded"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["detail"]["scope"], "fleet")
        self.assertEqual(events[0]["detail"]["condition_id"], "rds_cpu_pct")
        self.assertTrue(events[0]["detail"]["report_only"])

    def test_state_exposes_the_stored_fleet_history(self):
        self.ask({"scope": "fleet", "engine": "all", "question": CPU_QUESTION})
        state = self.app.diagnosis_state(ADMIN)
        self.assertTrue(state["report_only"])
        self.assertEqual(state["history"][0]["scope"], "fleet")

    def test_clarification_is_persisted_without_a_condition_id(self):
        doc = self.ask({"scope": "fleet", "engine": "all",
                        "question": "디스크 사용량이 30% 넘는 서버 알려줘"})
        self.assertEqual(doc["scope"], "fleet")
        self.assertIsNone(doc["condition_id"])
        self.assertEqual(doc["result"]["status"], "clarification_needed")
        self.assertEqual(self.cw.calls, [])

    def test_explicit_condition_is_forwarded(self):
        doc = self.ask({"scope": "fleet", "engine": "mysql", "question": CPU_QUESTION,
                        "condition": {"id": "rds_cpu_pct", "threshold": 50.0}})
        self.assertEqual(doc["result"]["criteria"]["threshold"], 50.0)
        self.assertEqual(doc["result"]["criteria"]["engine_filter"], "mysql")
        self.assertEqual([row["target_id"] for row in doc["result"]["candidates"]], ["mysql-b"])

    def test_malformed_fleet_requests_are_refused(self):
        bad = [
            {"scope": "fleet", "question": CPU_QUESTION},
            {"scope": "fleet", "engine": "all"},
            {"scope": "fleet", "engine": "all", "question": CPU_QUESTION, "extra": 1},
            {"scope": "target", "engine": "all", "question": CPU_QUESTION},
            {"scope": "fleet", "engine": 1, "question": CPU_QUESTION},
            {"scope": "fleet", "engine": "all", "question": " "},
            {"scope": "fleet", "engine": "all", "question": "a" * 2001},
            {"scope": "fleet", "engine": "all", "question": CPU_QUESTION, "condition": []},
        ]
        for doc in bad:
            with self.subTest(doc=sorted(doc)), self.assertRaises(ConsoleError) as ctx:
                self.ask(doc)
            self.assertEqual(ctx.exception.code, "invalid_diagnosis")
        self.assertEqual(self.cw.calls, [])
        self.assertEqual(self.store.diagnoses(), [])

    def test_viewer_cannot_run_a_fleet_diagnosis(self):
        with self.assertRaises(ConsoleError):
            self.ask({"scope": "fleet", "engine": "all", "question": CPU_QUESTION}, VIEWER)
        self.assertEqual(self.cw.calls, [])

    def test_unconfigured_live_refuses_before_touching_the_backend(self):
        app = Service(self.repo, self.store, live_enabled=False,
                      diagnosis_backend=self.backend)
        with self.assertRaises(ConsoleError) as ctx:
            app.diagnose(ADMIN, {"scope": "fleet", "engine": "all", "question": CPU_QUESTION})
        self.assertEqual(ctx.exception.code, "diagnosis_unconfigured")
        self.assertEqual(self.cw.calls, [])

    def test_backend_failures_map_to_console_errors(self):
        from dbops_console.diagnosis import BusyError, RateLimitError

        cases = [(BusyError("busy"), "diagnosis_busy"),
                 (RateLimitError("rate"), "diagnosis_rate_limit"),
                 (RuntimeError("boom"), "diagnosis_failed")]
        for exc, code in cases:
            class Boom:
                def diagnose_fleet(self, *a, **k):
                    raise exc

                def targets(self):
                    return []

            app = Service(self.repo, self.store, live_enabled=True, diagnosis_backend=Boom())
            with self.subTest(code=code), self.assertRaises(ConsoleError) as ctx:
                app.diagnose(ADMIN, {"scope": "fleet", "engine": "all",
                                     "question": CPU_QUESTION})
            self.assertEqual(ctx.exception.code, code)
        self.assertEqual(self.store.diagnoses(), [])

    def test_oversized_result_is_refused_by_the_store_limit(self):
        class Huge:
            def diagnose_fleet(self, *a, **k):
                return {"status": "ok", "scope": "fleet",
                        "criteria": {"condition_id": "rds_cpu_pct"},
                        "blob": "x" * (600 * 1024)}

            def targets(self):
                return []

        app = Service(self.repo, self.store, live_enabled=True, diagnosis_backend=Huge())
        with self.assertRaises(ConsoleError) as ctx:
            app.diagnose(ADMIN, {"scope": "fleet", "engine": "all", "question": CPU_QUESTION})
        self.assertEqual(ctx.exception.code, "diagnosis_too_large")
        self.assertEqual(self.store.diagnoses(), [])

    def test_non_finite_samples_never_reach_the_store(self):
        """store 는 allow_nan=False 로 직렬화한다. 수집 단계에서 걸러져야 한다."""
        transport = amp_slow([(labels("mysql-a"), "NaN"), (labels("mysql-b"), "+Inf"),
                              (labels("mysql-c"), 3.5)],
                             [(labels("mysql-a"), AMP_STAMP), (labels("mysql-b"), AMP_STAMP),
                              (labels("mysql-c"), AMP_STAMP)])
        app = Service(self.repo, self.store, live_enabled=True,
                      diagnosis_backend=slow_backend(transport))
        doc = app.diagnose(ADMIN, {"scope": "fleet", "engine": "all",
                                   "question": SLOW_QUESTION})
        json.dumps(doc["result"], allow_nan=False)
        rows = rows_by_id(doc["result"])
        for target_id in ("mysql-a", "mysql-b"):
            self.assertEqual(rows[target_id]["status"], "missing")
            self.assertIsNone(rows[target_id]["value"])
        self.assertEqual(rows["mysql-c"]["status"], "ok")
        self.assertEqual(len(self.store.diagnoses()), 1)
        for row in self.store.diagnoses():
            json.dumps(row["result"], allow_nan=False)

    def test_non_finite_cloudwatch_datapoint_is_also_filtered(self):
        app = Service(self.repo, self.store, live_enabled=True,
                      diagnosis_backend=service(
                          fleet_config(),
                          cloudwatch=FakeCloudWatch({"rds-mysql-a": float("nan"),
                                                     "rds-mysql-b": 91.5}),
                          bedrock=FakeBedrock()))
        doc = app.diagnose(ADMIN, {"scope": "fleet", "engine": "all",
                                   "question": CPU_QUESTION})
        json.dumps(doc["result"], allow_nan=False)
        rows = rows_by_id(doc["result"])
        self.assertIsNone(rows["mysql-a"]["value"])
        self.assertNotEqual(rows["mysql-a"]["status"], "ok")

    def test_history_keeps_target_and_fleet_records_apart(self):
        self.ask({"scope": "fleet", "engine": "all", "question": CPU_QUESTION})
        scopes = [row["scope"] for row in self.store.diagnoses()]
        self.assertEqual(scopes, ["fleet"])
        self.assertTrue(all(row["report_only"] for row in self.store.diagnoses()))


# ── 5) 질문 파서 경계(부호·단위·집계 구간·엔진 충돌·condition 타입) ─────
import dbops_console.diagnosis as diag  # noqa: E402


def clarify(question, *, engine="all", condition=None, config=None):
    """질문을 해석만 시킨다. AWS/모델 호출이 0 회인지 함께 본다."""
    cw = FakeCloudWatch(H.CPU_VALUES)
    bed = FakeBedrock()
    transport = amp_slow([(labels("mysql-a"), 3.5)], [(labels("mysql-a"), AMP_STAMP)])
    backend = service(config or fleet_config(), cloudwatch=cw, bedrock=bed,
                      transport=transport)
    result = backend.diagnose_fleet(question, engine=engine, condition=condition)
    return result, cw, bed, transport


@pytest.mark.parametrize("question, reason", [
    ("cpu 사용률이 -30% 넘는 서버 알려줘", "threshold_sign_unsupported"),
    ("cpu 사용률이 + 30% 넘는 서버 알려줘", "threshold_sign_unsupported"),
    ("슬로우 쿼리가 분당 60개 이상인 mysql 알려줘", "unit_unsupported"),
    ("슬로우 쿼리가 시간당 60개 이상인 mysql 알려줘", "unit_unsupported"),
    ("슬로우 쿼리가 하루에 60개 이상인 mysql 알려줘", "unit_unsupported"),
    ("최근 1시간 평균 cpu 사용률이 30% 넘는 서버 알려줘", "window_unsupported"),
    ("최근 30분 평균 cpu 사용률이 30% 넘는 서버 알려줘", "window_unsupported"),
    ("지난 10분 평균 cpu 사용률이 30% 넘는 서버 알려줘", "window_unsupported"),
    ("last 1 hour average cpu greater than 30% 서버 알려줘", "window_unsupported"),
])
def test_unsupported_sign_unit_or_window_asks_back_without_touching_aws(question, reason):
    result, cw, bed, transport = clarify(question)
    assert result["status"] == "clarification_needed"
    assert result["clarification"]["reason_code"] == reason
    assert result["criteria"] is None
    assert result["summary"]["model_called"] is False
    assert cw.calls == [] and bed.calls == [] and transport.queries == []
    assert result["clarification"]["supported"]
    assert result["limits"]["queries_used"] == 0


@pytest.mark.parametrize("question, condition_id, operator, threshold", [
    (CPU_QUESTION, "rds_cpu_pct", ">", 30.0),
    (SLOW_QUESTION, "mysql_slow_queries_rate", ">=", 1.0),
    ("슬로우 쿼리가 1초에 1개 이상인 mysql 알려줘", "mysql_slow_queries_rate", ">=", 1.0),
    ("슬로우 쿼리가 초당 2개 넘는 mysql 알려줘", "mysql_slow_queries_rate", ">", 2.0),
    ("최근 5분 평균 cpu 사용률이 30% 넘는 서버 알려줘", "rds_cpu_pct", ">", 30.0),
])
def test_supported_examples_still_parse_after_the_fix(question, condition_id, operator, threshold):
    result, _, _, _ = clarify(question)
    assert result["status"] != "clarification_needed", result.get("clarification")
    criteria = result["criteria"]
    assert criteria["condition_id"] == condition_id
    assert (criteria["operator"], criteria["threshold"]) == (operator, threshold)


def test_engine_request_conflicting_with_the_question_asks_back():
    result, cw, bed, _ = clarify("postgresql 중 cpu 사용률이 30% 넘는 서버 알려줘", engine="mysql")
    assert result["clarification"]["reason_code"] == "engine_conflict"
    assert cw.calls == [] and bed.calls == []


def test_engine_request_matching_the_question_is_accepted():
    result, _, _, _ = clarify(SLOW_QUESTION, engine="mysql")
    assert result["criteria"]["engine_filter"] == "mysql"
    assert result["criteria"]["engine_filter_source"] == "request"


def test_engine_request_without_engine_words_in_the_question_is_accepted():
    result, _, _, _ = clarify(CPU_QUESTION, engine="mysql")
    assert result["criteria"]["engine_filter"] == "mysql"
    assert result["criteria"]["engine_filter_source"] == "request"


@pytest.mark.parametrize("condition", [{"id": []}, {"id": {}}, {"id": 3},
                                       {"id": None}, {"id": ["rds_cpu_pct"]}])
def test_non_string_condition_id_is_a_clarification_not_a_crash(condition):
    result, cw, bed, _ = clarify(CPU_QUESTION, condition=condition)
    assert result["status"] == "clarification_needed"
    assert result["clarification"]["reason_code"] == "condition_invalid"
    assert cw.calls == [] and bed.calls == []


def test_non_string_condition_id_maps_to_a_console_error_not_a_502():
    import tempfile as _tempfile

    tmp = _tempfile.TemporaryDirectory()
    try:
        root = Path(tmp.name)
        repo = root / "repo"
        repo.mkdir()
        store = Store(root / "state/state.db", repo)
        backend = service(fleet_config(), cloudwatch=FakeCloudWatch(H.CPU_VALUES),
                          bedrock=FakeBedrock())
        app = Service(repo, store, live_enabled=True, diagnosis_backend=backend)
        doc = app.diagnose(ADMIN, {"scope": "fleet", "engine": "all",
                                   "question": CPU_QUESTION, "condition": {"id": []}})
        assert doc["result"]["status"] == "clarification_needed"
        assert doc["condition_id"] is None
    finally:
        tmp.cleanup()


def test_every_condition_declares_a_fixed_aggregation_window():
    assert set(diag._FLEET_WINDOW_SECONDS) == set(diag.FLEET_CONDITIONS)
    for condition_id, seconds in diag._FLEET_WINDOW_SECONDS.items():
        # 현재 지원 조건은 모두 300s(5분) 고정 집계다. 다른 창을 쓰는 조건이 추가되면
        # 이 테스트가 먼저 깨져 집계 구간 검증을 같이 갱신하게 만든다.
        assert seconds == 300.0
        window = diag.FLEET_CONDITIONS[condition_id]["window"]
        assert "300s" in window or "5분" in window or "rate5m" in window


def test_rate_unit_check_only_accepts_the_condition_native_unit():
    for condition in diag.FLEET_CONDITIONS.values():
        text = "분당 10개 이상"
        with pytest.raises(diag.FleetClarification) as ctx:
            diag._fleet_reject_rate_unit(text, condition)
        assert ctx.value.reason_code == "unit_unsupported"
