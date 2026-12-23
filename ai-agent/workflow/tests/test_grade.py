"""
서버 등급 (등급 결정, tier 수집 여부, 등급별 임계값 덮어쓰기) 오프라인 시험.

  cd ai-agent/workflow && ../gateway/.venv/bin/python -m pytest -q tests
"""

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

FAKE_AWS_CREDENTIAL = "test"  # 더미 자격 증명 값 (실제 키가 아니다)
os.environ.update({"AWS_ACCESS_KEY_ID": FAKE_AWS_CREDENTIAL, "AWS_SECRET_ACCESS_KEY": FAKE_AWS_CREDENTIAL, "AWS_REGION": "us-east-1",
                   "ACCOUNT_ID": "123456789012"})
os.environ.pop("AWS_PROFILE", None)
os.environ.pop("AWS_DEFAULT_PROFILE", None)

WF = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(WF / "src"), str(WF)]

import build  # noqa: E402
import healthcheck  # noqa: E402
from checks import CHECKS, apply_grade, required_tier  # noqa: E402

RULES = build.grade_rules()


# ── 등급 결정 (monitoring-config.yaml 우선순위) ──
def test_grade_tag_first():
    assert build.resolve_grade("prod-a", {"monitoring:grade": "basic"}, RULES)[0] == "bronze"


def test_grade_environment_fallback():
    assert build.resolve_grade("x", {"Environment": "staging"}, RULES)[0] == "silver"


def test_grade_name_pattern():
    assert build.resolve_grade("prod-orders", {}, RULES)[0] == "gold"
    assert build.resolve_grade("dev-x", {}, RULES)[0] == "bronze"


def test_grade_workshop_default_not_none(monkeypatch):
    # Workshop 대상: 태그·패턴 모두 해당 없음 → catch-all('*' → none) 대신 WORKSHOP_GRADE(기본 gold)
    monkeypatch.delenv("WORKSHOP_GRADE", raising=False)
    tags = {"Environment": "integrated-db-monitoring"}
    assert build.resolve_grade("integrated-db-monitoring-postgresql-cluster", tags, RULES) == ("gold", "WORKSHOP_GRADE=gold")
    monkeypatch.setenv("WORKSHOP_GRADE", "silver")
    assert build.resolve_grade("integrated-db-monitoring-postgresql-cluster", tags, RULES)[0] == "silver"


# ── tier ──
def test_required_tier():
    pg = {c["id"]: c for c in CHECKS["postgresql"]}
    assert required_tier(pg["HC-PG-AUTOVAC"]) == "standard"
    assert required_tier(pg["HC-PG-ACTIVE"]) is None          # realtime 은 판단하지 않음
    assert required_tier(pg["HC-PG-CPU"]) is None             # CloudWatch


def test_bronze_skips_standard_tier_without_query(monkeypatch):
    calls = []
    monkeypatch.setattr(healthcheck, "call_tool", lambda *a, **k: calls.append(a) or {})
    monkeypatch.setattr(healthcheck, "s3_put_json", lambda *a, **k: "s3://x/y")
    out = healthcheck.run_check({"incident_id": "INC-T", "check_id": "HC-PG-AUTOVAC",
                                 "ctx": {"engine": "postgresql", "grade": "bronze", "L": 'db_instance="x"'}})
    assert out["status"] == "UNKNOWN" and out["note"].startswith("not_collected") and calls == []


# ── 등급별 임계값 ──
def test_apply_grade_override_and_default():
    cpu = next(c for c in CHECKS["postgresql"] if c["id"] == "HC-PG-CPU")
    ov = {"gold": {"HC-PG-CPU": {"abnormal": [">=", 70]}}}
    g = apply_grade(cpu, "gold", ov)
    assert g["abnormal"] == (">=", 70) and g["ratio"] == cpu["ratio"] and g["threshold_source"] == "grade:gold"
    assert apply_grade(cpu, "silver", ov) is cpu and cpu["abnormal"] == (">=", 80)   # 원본 불변
    assert healthcheck._judge(g, 75, None)[0] == "ABNORMAL" and healthcheck._judge(cpu, 75, None)[0] == "OK"


def test_shipped_grade_thresholds_valid():
    data = build.check_grade_thresholds(CHECKS)
    assert set(data["grades"]) <= set(build.GRADES)


@pytest.mark.parametrize("bad", [
    {"grades": {"platinum": {}}},
    {"grades": {"gold": {"HC-NOPE": {"abnormal": [">=", 1]}}}},
    {"grades": {"gold": {"HC-PG-CPU": {"expr": "1"}}}},
    {"grades": {"gold": {"HC-PG-CPU": {"abnormal": ["==", 1]}}}},
    {"grades": {"gold": {"HC-PG-CPU": {"ratio": [0, 1]}}}},
])
def test_bad_grade_thresholds_fail_build(tmp_path, monkeypatch, bad):
    f = tmp_path / "g.json"
    f.write_text(json.dumps(bad))
    monkeypatch.setattr(build, "GRADE_THRESHOLDS", f)
    with pytest.raises(SystemExit):
        build.check_grade_thresholds(CHECKS)


def _fake_prom(values):
    """PromQL 식 앞부분으로 응답을 고르는 가짜 query_prometheus"""
    def call(tool, args):
        q = args["promql"]
        key = next((k for k in ("max_over_time(timestamp", "min_over_time", "max_over_time", "avg_over_time") if q.startswith(k)), "now")
        if key == "avg_over_time" and "offset 1w" in q:
            key = "1w"
        v = values.get(key)
        return {"result": [] if v is None else [{"value": [0, str(v)]}]}
    return call


def test_peak_in_last_15m_makes_promql_check_abnormal(monkeypatch):
    # 지금은 active 4 지만 최근 15분에 25 까지 올랐다 (임계 >= 20) → ABNORMAL
    monkeypatch.setattr(healthcheck, "call_tool", _fake_prom({"now": 4.0, "avg_over_time": 2.0, "max_over_time": 25.0}))
    act = next(c for c in healthcheck.CHECKS["postgresql"] if c["id"] == "HC-PG-ACTIVE")
    out = healthcheck._run_promql(act, {"L": 'db_instance="x"'})
    assert out["status"] == "ABNORMAL" and out["value"] == 4.0 and out["peak_15m"] == 25.0
    assert "최근 15m 최악 25" in out["note"] and "현재 4" in out["note"]


def test_peak_below_threshold_stays_ok(monkeypatch):
    monkeypatch.setattr(healthcheck, "call_tool", _fake_prom({"now": 4.0, "avg_over_time": 2.0, "max_over_time": 6.0}))
    act = next(c for c in healthcheck.CHECKS["postgresql"] if c["id"] == "HC-PG-ACTIVE")
    out = healthcheck._run_promql(act, {"L": 'db_instance="x"'})
    assert out["status"] == "OK" and out["peak_15m"] == 6.0


# ── kind=cloudwatch (AMP 경유 약 10분 지연을 피하려 CloudWatch 원본을 직접 읽는 점검) ──

class _FakeCW:
    """get_metric_data 응답 흉내. series(start, end, period) → [(ts, v)]"""
    def __init__(self, series):
        self.series, self.calls = series, []

    def get_metric_data(self, MetricDataQueries, StartTime, EndTime, ScanBy=None):
        self.calls.append(MetricDataQueries[0]["MetricStat"])
        pts = self.series(StartTime, EndTime, MetricDataQueries[0]["MetricStat"]["Period"])
        return {"MetricDataResults": [{"Timestamps": [t for t, _ in pts], "Values": [v for _, v in pts]}]}


def _minutes(now, values):
    """values[-1] 이 1분 전 샘플이 되도록 1분 간격 시계열."""
    n = len(values)
    return [(now - timedelta(minutes=n - i), v) for i, v in enumerate(values)]


def _cw(monkeypatch, recent, week=None):
    now = datetime.now(timezone.utc)
    pts = _minutes(now, recent)
    fake = _FakeCW(lambda s, e, p: (pts if p == 60 else ([(e, week)] if week is not None else [])))
    monkeypatch.setattr(healthcheck, "_cw_client", lambda: fake)
    return fake


def test_cloudwatch_cpu_spike_detected_immediately(monkeypatch):
    # 1시간 10% → 마지막 4분 90%. AMP 는 이 시점에 아직 10% 를 보여 놓쳤다 (PG01)
    fake = _cw(monkeypatch, [10.0] * 120 + [90.0] * 4, week=12.0)
    cpu = next(c for c in healthcheck.CHECKS["postgresql"] if c["id"] == "HC-PG-CPU")
    out = healthcheck._run_cloudwatch(cpu, {"W": "pg-writer"})
    assert out["status"] == "ABNORMAL" and out["value"] == 90.0 and out["source"] == "cloudwatch"
    assert "임계 >= 80" in out["note"] and out["baseline_1w"] == 12.0
    assert out["onset"]  # 연속 초과 구간 시작 시각
    assert fake.calls[0]["Metric"]["Dimensions"] == [{"Name": "DBInstanceIdentifier", "Value": "pg-writer"}]


def test_cloudwatch_peak_in_window_when_current_recovered(monkeypatch):
    _cw(monkeypatch, [10.0] * 120 + [95.0, 95.0, 20.0, 12.0])
    cpu = next(c for c in healthcheck.CHECKS["mysql"] if c["id"] == "HC-MY-CPU")
    out = healthcheck._run_cloudwatch(cpu, {"W": "my-writer"})
    assert out["status"] == "ABNORMAL" and out["value"] == 12.0 and out["peak_15m"] == 95.0
    assert "onset" in out


def test_cloudwatch_no_data_and_stale_are_unknown(monkeypatch):
    _cw(monkeypatch, [])
    cpu = next(c for c in healthcheck.CHECKS["postgresql"] if c["id"] == "HC-PG-CPU")
    assert healthcheck._run_cloudwatch(cpu, {"W": "w"})["status"] == "UNKNOWN"
    now = datetime.now(timezone.utc)
    old = [(now - timedelta(minutes=30), 99.0)]
    monkeypatch.setattr(healthcheck, "_cw_client", lambda: _FakeCW(lambda s, e, p: old))
    out = healthcheck._run_cloudwatch(cpu, {"W": "w"})
    assert out["status"] == "UNKNOWN" and out["note"].startswith("stale")


def test_cloudwatch_error_is_unknown_not_ok(monkeypatch):
    class Boom:
        def get_metric_data(self, **kw):
            raise RuntimeError("AccessDenied")
    monkeypatch.setattr(healthcheck, "_cw_client", lambda: Boom())
    repl = next(c for c in healthcheck.CHECKS["postgresql"] if c["id"] == "HC-PG-REPL")
    out = healthcheck._run_cloudwatch(repl, {"C": "pg-cluster"})
    assert out["status"] == "UNKNOWN" and "AccessDenied" in out["note"]


def test_cloudwatch_grade_override_applies(monkeypatch):
    _cw(monkeypatch, [10.0] * 60 + [75.0] * 3)
    cpu = next(c for c in healthcheck.CHECKS["postgresql"] if c["id"] == "HC-PG-CPU")
    cpu = apply_grade(cpu, "gold", {"gold": {"HC-PG-CPU": {"abnormal": [">=", 70]}}})
    assert healthcheck._run_cloudwatch(cpu, {"W": "w"})["status"] == "ABNORMAL"


def test_lower_bound_check_uses_min_over_time(monkeypatch):
    seen = []
    fake = _fake_prom({"now": 99.0, "avg_over_time": 99.0, "min_over_time": 80.0})
    monkeypatch.setattr(healthcheck, "call_tool", lambda t, a: seen.append(a["promql"]) or fake(t, a))
    cache = next(c for c in healthcheck.CHECKS["postgresql"] if c["id"] == "HC-PG-CACHE")
    healthcheck._run_promql(cache, {"L": 'db_instance="x"'})
    assert any(q.startswith("min_over_time") for q in seen)


# ── HC-MY-TMPDISK 배수 판정 (v5 MY06·MY12 회귀: 0.11/s, 기준 0.06 의 1.9배인데 OK) ──
def _tmpdisk():
    return next(c for c in CHECKS["mysql"] if c["id"] == "HC-MY-TMPDISK")


def test_tmpdisk_rise_vs_baseline_is_abnormal():
    status, reason = healthcheck._judge(_tmpdisk(), 0.1125, 0.0599)
    assert status == "ABNORMAL" and "1.9배" in reason


@pytest.mark.parametrize("value,b1h", [
    (0.08, 0.03),    # 배수는 크지만 하한 0.1/s 미만 (잡음)
    (0.15, 0.10),    # 하한 이상이지만 1.5배뿐
])
def test_tmpdisk_noise_stays_ok(value, b1h):
    assert healthcheck._judge(_tmpdisk(), value, b1h)[0] == "OK"
