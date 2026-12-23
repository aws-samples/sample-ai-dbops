"""
애플리케이션 서비스 대상(engine=application, svc-<service>)의 단계 로직 오프라인 시험 (AWS 호출 없음).

  cd ai-agent/workflow && ../gateway/.venv/bin/python -m pytest -q tests

범위
  - 빌드: APP_SIGNALS_ENVIRONMENT 가 있을 때만 대상이 추가된다. 형식·네임스페이스·ID 충돌은 빌드 실패
  - Intake: AWS 조회 없이 대상을 정하고, 조사 구간은 anchor - 10분부터, Health Check 치환 값에 SVC/ENV 가 들어간다
  - Health Check 6개: CloudWatch 대역으로 절대 임계 판정(기준선 없음), 정상, 데이터 없음, 구간 내 최악값, 배수 판정
  - 컨텍스트: 선언된 의존 관계 + 알람 + 과거 조사 (RDS/ElastiCache/CloudTrail 조회 없음)
  - 판정 검증·리포트: 케이스 카탈로그, 상태 Recommendation only, 조치 계획·승인·실행 기록이 생기지 않는다
"""

import copy
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

WF = Path(__file__).resolve().parents[1]
FIXTURES = WF / "tests" / "fixtures_app"
sys.path[:0] = [str(WF / "src"), str(WF), str(FIXTURES)]

import app_testkit as kit  # noqa: E402

kit.set_test_env()

import actions  # noqa: E402
import app_service  # noqa: E402
import build  # noqa: E402
import checks  # noqa: E402
import common  # noqa: E402
import context  # noqa: E402
import finalize  # noqa: E402
import handler  # noqa: E402
import healthcheck  # noqa: E402
import intake  # noqa: E402
import reasoning  # noqa: E402
import window  # noqa: E402

ENV = kit.ENVIRONMENT
INC = kit.INCIDENT
NOW = datetime(2026, 11, 18, 1, 0, 0, tzinfo=timezone.utc)
APP_IDS = ["svc-order-api", "svc-inventory-service", "svc-payment-service"]
# 점검 표: id, 제목, 지표, 통계, 단위, 절대 임계, (배수, 하한)
CHECK_TABLE = [
    ("HC-APP-REQUESTS", "요청 수(분당)", "Latency", "SampleCount", "req/min", None, (3, 600)),
    ("HC-APP-LATENCY-P99", "응답 시간 p99", "Latency", "p99", "ms", (">=", 1000), (3, 300)),
    ("HC-APP-LATENCY-AVG", "응답 시간 평균", "Latency", "Average", "ms", None, (3, 100)),
    ("HC-APP-FAULT-RATE", "5xx 장애 비율", "Fault", "Average", "ratio", (">=", 0.05), None),
    ("HC-APP-FAULT", "5xx 장애 수(분당)", "Fault", "Sum", "count", (">=", 5), (3, 3)),
    ("HC-APP-ERROR", "4xx 오류 수(분당)", "Error", "Sum", "count", None, (3, 20)),
]
SIGNAL_SET = {"HC-APP-LATENCY-P99", "HC-APP-FAULT-RATE", "HC-APP-FAULT"}


# ───────────────────────────── 빌드: 대상 목록 ─────────────────────────────

@pytest.fixture(autouse=True)
def example_services(monkeypatch):
    """배포본의 서비스 목록은 비어 있다. 이 파일의 시험은 예시 서비스 세 개가 든 목록으로 돈다."""
    monkeypatch.setattr(build, "APP_SERVICES", kit.APP_SERVICES)


def test_shipped_app_services_file_is_empty_and_the_build_refuses_it(monkeypatch):
    shipped = WF / "app_services.json"
    assert json.loads(shipped.read_text(encoding="utf-8")) == {
        "version": 1, "namespace": "", "target_prefix": "svc-", "services": []}
    monkeypatch.setattr(build, "APP_SERVICES", shipped)
    monkeypatch.delenv("APP_SIGNALS_ENVIRONMENT", raising=False)
    assert build.app_targets() == {}
    # 환경을 지정하고 빈 목록으로 빌드하면 분기가 조용히 빠지므로 멈춘다
    monkeypatch.setenv("APP_SIGNALS_ENVIRONMENT", ENV)
    with pytest.raises(SystemExit) as stop:
        build.app_targets()
    assert "서비스가 없습니다" in str(stop.value) and "app_services.json" in str(stop.value)


@pytest.mark.parametrize("value", [None, "", "   "])
def test_app_targets_empty_without_environment(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("APP_SIGNALS_ENVIRONMENT", raising=False)
    else:
        monkeypatch.setenv("APP_SIGNALS_ENVIRONMENT", value)
    assert build.app_targets() == {}


def test_app_targets_with_environment(monkeypatch):
    monkeypatch.setenv("APP_SIGNALS_ENVIRONMENT", ENV)
    monkeypatch.setattr(build.boto3, "Session", lambda **k: pytest.fail("app_targets 는 AWS 를 조회하지 않는다"))
    targets = build.app_targets()
    assert list(targets) == APP_IDS
    assert targets["svc-order-api"] == {
        "kind": "app_service", "engine": "application", "service": "order-api", "environment": ENV,
        "namespace": "shop", "depends_on": ["inventory-service", "payment-service"],
        "stores": ["Aurora MySQL (database shop)", "Valkey (keys product:*)"],
        "amp_label": "", "grade": "gold", "grade_basis": "app_services.json"}
    assert targets["svc-payment-service"]["depends_on"] == []
    assert targets["svc-inventory-service"]["stores"] == ["Aurora PostgreSQL (database inventory)"]
    for tid, spec in targets.items():
        assert tid == "svc-" + spec["service"] and build.TARGET_ID_RE.fullmatch(tid)
        assert set(spec) == set(targets["svc-order-api"])


@pytest.mark.parametrize("bad", ["shop", "eks:example-eks", "eks:example-eks/Shop", "ecs:example-eks/shop",
                                 "eks:example-eks/shop/extra", "eks:example eks/shop", "eks:/shop", "eks:example-eks/",
                                 "eks:" + "c" * 101 + "/shop", "eks:example-eks/shop x", "eks:example-eks/other"])
def test_app_targets_rejects_bad_environment(monkeypatch, bad):
    monkeypatch.setenv("APP_SIGNALS_ENVIRONMENT", bad)
    with pytest.raises(SystemExit) as stop:
        build.app_targets()
    assert "APP_SIGNALS_ENVIRONMENT" in str(stop.value)


def test_app_targets_trims_surrounding_whitespace(monkeypatch):
    monkeypatch.setenv("APP_SIGNALS_ENVIRONMENT", f" {ENV}\n")
    assert {spec["environment"] for spec in build.app_targets().values()} == {ENV}


@pytest.mark.parametrize("names,reason", [(["order_api"], "대상 ID"), (["a" * 60], "대상 ID"), ([""], "대상 ID"),
                                          (["order-api", "order-api"], "겹칩니다")])
def test_app_targets_rejects_bad_service_names(monkeypatch, tmp_path, names, reason):
    services = tmp_path / "app_services.json"
    services.write_text(json.dumps({"version": 1, "namespace": "shop", "target_prefix": "svc-",
                                    "services": [{"name": n, "depends_on": [], "stores": []} for n in names]}),
                        encoding="utf-8")
    monkeypatch.setattr(build, "APP_SERVICES", services)
    monkeypatch.setenv("APP_SIGNALS_ENVIRONMENT", ENV)
    with pytest.raises(SystemExit) as stop:
        build.app_targets()
    assert reason in str(stop.value)


def test_build_with_environment_adds_three_targets_and_the_branch(tmp_path, monkeypatch):
    out = kit.run_build(build, monkeypatch, tmp_path, environment=ENV)
    targets = json.loads((out / "package" / "config" / "targets.json").read_text(encoding="utf-8"))["targets"]
    assert list(targets) == list(kit.DB_TARGETS) + APP_IDS
    assert {k: targets[k] for k in kit.DB_TARGETS} == kit.DB_TARGETS            # DB 항목은 그대로
    assert {k: targets[k]["engine"] for k in APP_IDS} == dict.fromkeys(APP_IDS, "application")
    asl = json.loads((out / "statemachine.asl.json").read_text(encoding="utf-8"))
    assert asl["States"]["RouteIntake"]["Choices"][0]["Next"] == "AppHealthCheck"
    assert asl["States"]["AppHypothesize"]["Arguments"]["SystemPrompt"][0]["Text"] == kit.app_prompts()["hypothesize"]
    assert (out / "package" / "app_service.py").read_bytes() == (WF / "src" / "app_service.py").read_bytes()
    assert not (out / "package" / "app_services.json").exists()


def test_build_stops_when_a_db_target_has_an_application_id(tmp_path, monkeypatch):
    clash = {**kit.DB_TARGETS, "svc-order-api": {"kind": "aurora_cluster", "engine": "mysql", "amp_label": "x",
                                                 "grade": "gold", "grade_basis": "WORKSHOP_GRADE=gold"}}
    with pytest.raises(SystemExit) as stop:
        kit.run_build(build, monkeypatch, tmp_path, environment=ENV, db_targets=clash)
    assert "svc-order-api" in str(stop.value)
    assert not (tmp_path / "build" / "statemachine.asl.json").exists()
    assert not (tmp_path / "build" / "dbops-steps.zip").exists()


def test_build_with_environment_needs_the_application_prompts(tmp_path, monkeypatch):
    with pytest.raises(SystemExit) as stop:
        kit.run_build(build, monkeypatch, tmp_path, environment=ENV, with_app_prompts=False)
    assert "application/hypothesize.md" in str(stop.value) and "application/judge.md" in str(stop.value)
    # zip 을 쓰기 전에 멈춘다: svc-* 대상이 든 zip 과 분기 없는 정의가 build/ 에 함께 남지 않는다
    assert not (tmp_path / "build" / "dbops-steps.zip").exists()
    assert not (tmp_path / "build" / "statemachine.asl.json").exists()
    assert not (tmp_path / "build" / "package" / "config" / "targets.json").exists()


def test_build_with_one_application_prompt_missing_names_it(tmp_path, monkeypatch):
    prompts = kit.make_prompts_dir(tmp_path / "prompts", with_app=True)
    (prompts / "application" / "verify.md").unlink()
    with pytest.raises(SystemExit) as stop:      # with_app_prompts=False: 도우미가 지운 파일을 다시 만들지 않게 한다
        kit.run_build(build, monkeypatch, tmp_path, environment=ENV, with_app_prompts=False)
    assert "['application/verify.md']" in str(stop.value)
    assert not (tmp_path / "build" / "dbops-steps.zip").exists()


def test_build_without_environment_does_not_need_the_application_prompts(tmp_path, monkeypatch):
    out = kit.run_build(build, monkeypatch, tmp_path, environment=None, with_app_prompts=False)
    assert (out / "dbops-steps.zip").exists() and (out / "statemachine.asl.json").exists()


def test_grade_threshold_validation_accepts_application_checks():
    assert "grades" in build.check_grade_thresholds(checks.CHECKS)


# ───────────────────────────── Intake ─────────────────────────────

@pytest.fixture()
def app_intake(monkeypatch):
    """application 대상이 들어 있는 대상 목록으로 Intake 를 돌린다. AWS 클라이언트는 부르면 실패한다."""
    monkeypatch.setenv("APP_SIGNALS_ENVIRONMENT", ENV)
    targets = {**copy.deepcopy(kit.DB_TARGETS), **build.app_targets()}
    journal = {}
    monkeypatch.setattr(intake, "load_targets", lambda: targets)
    for client in ("_rds", "_ec", "_sts", "_sfn"):
        monkeypatch.setattr(intake, client, kit.NoAws(client))
    monkeypatch.setattr(intake, "_acquire_or_merge", lambda *a, **k: None)
    monkeypatch.setattr(intake, "journal_put", lambda incident_id, sk, data: journal.setdefault(sk.split("#")[0], data))
    monkeypatch.setattr(intake, "step_log", lambda *a, **k: None)
    monkeypatch.setattr(intake, "ACCOUNT_ID", kit.ACCOUNT)
    monkeypatch.setattr(intake, "REGION", kit.REGION)
    monkeypatch.setattr(intake, "build_window", lambda event: window.build_window(event, now=NOW))

    def run(**event):
        base = {"target_id": "svc-order-api", "symptom": "주문 API(order-api)에서 오류와 응답 지연이 늘었습니다",
                "source": "console", "requested_by": "operator", "execution_arn": "execution-example"}
        return intake.handler({**base, **event}), journal
    return run


def test_intake_resolves_service_target_without_aws(app_intake):
    out, journal = app_intake(incident_time="2026-11-18T00:52:00Z")
    assert out["outcome"] == "STARTED" and out["incident_id"].startswith("INC-")
    assert out["target"] == kit.app_target("order-api")
    assert json.loads(out["target"]["tool_args"]["service_targets"]) == [
        {"Type": "service", "Data": {"Service": {"Type": "Service", "Name": "order-api", "Environment": ENV}}}]
    assert out["target"]["tool_args"]["service_targets"] == (
        '[{"Type":"service","Data":{"Service":{"Type":"Service","Name":"order-api","Environment":"' + ENV + '"}}}]')
    assert journal["META"]["target"] == out["target"] and journal["META"]["window"] == out["window"]
    assert "lab" not in journal["META"]
    assert journal["META"]["status"] == "INVESTIGATING"
    assert journal["SIGNAL"]["source"] == "console"


@pytest.mark.parametrize("service", ["inventory-service", "payment-service"])
def test_intake_other_services(app_intake, service):
    out, _ = app_intake(target_id=f"svc-{service}")
    assert out["target"] == kit.app_target(service)


def test_intake_window_starts_ten_minutes_before_anchor(app_intake):
    out, _ = app_intake(incident_time="2026-11-18T00:52:00Z")
    assert out["window"] == {"anchor": "2026-11-18T00:52:00Z", "anchor_source": "user",
                             "start": "2026-11-18T00:42:00Z", "end": "2026-11-18T01:00:00Z",
                             "baseline_start": "2026-11-17T23:42:00Z", "baseline_end": "2026-11-18T00:42:00Z",
                             "minutes": 18, "note": "application window: anchor-10m"}


def test_intake_window_without_incident_time_uses_reception_time(app_intake):
    out, _ = app_intake()
    w = out["window"]
    assert (w["anchor"], w["anchor_source"], w["start"], w["end"], w["minutes"]) == (
        "2026-11-18T01:00:00Z", "received", "2026-11-18T00:50:00Z", "2026-11-18T01:00:00Z", 10)
    assert (w["baseline_start"], w["baseline_end"]) == ("2026-11-17T23:50:00Z", "2026-11-18T00:50:00Z")


def test_intake_window_keeps_existing_notes(app_intake):
    out, _ = app_intake(incident_time="어제쯤")
    assert out["window"]["note"].endswith("; application window: anchor-10m")
    assert out["window"]["note"].startswith("incident_time")
    assert out["window"]["anchor_source"] == "received"


def test_intake_checks_and_placeholders(app_intake):
    out, _ = app_intake()
    assert [c["check_id"] for c in out["checks"]] == [row[0] for row in CHECK_TABLE]
    ctx = out["checks"][0]["ctx"]
    assert all(c["ctx"] == ctx and c["incident_id"] == out["incident_id"] for c in out["checks"])
    assert ctx["SVC"] == "order-api" and ctx["ENV"] == ENV
    assert ctx["engine"] == "application" and ctx["grade"] == "gold" and ctx["window"] == out["window"]
    # DB 점검용 치환 값은 빈 값으로 남는다 (application 점검은 쓰지 않는다)
    assert (ctx["C"], ctx["W"], ctx["DBI"], ctx["CACHE"]) == ("svc-order-api", "", "", "none")


@pytest.mark.parametrize("mode", ["per_instance", "cluster_endpoint"])
def test_intake_exporter_mode_does_not_matter(app_intake, monkeypatch, mode):
    monkeypatch.setenv("AMP_LABEL_MODE", mode)
    monkeypatch.setenv("REDIS_JOB", "redis-exporter")
    out, _ = app_intake()
    assert out["target"] == kit.app_target("order-api") and out["target"]["amp_instance_label"] == ""


@pytest.mark.parametrize("target_id", ["svc-unknown", "order-api", "svc-order-api ; drop", "svc_order_api", ""])
def test_intake_rejects_unknown_service(app_intake, target_id):
    out, journal = app_intake(target_id=target_id)
    assert out["outcome"] == "REJECTED" and out["error_code"] == "UNKNOWN_TARGET"
    assert not journal


def test_intake_rejects_service_target_when_build_had_no_environment(app_intake, monkeypatch):
    monkeypatch.setattr(intake, "load_targets", lambda: copy.deepcopy(kit.DB_TARGETS))
    out, _ = app_intake()
    assert out["outcome"] == "REJECTED" and out["error_code"] == "UNKNOWN_TARGET"


def test_intake_checks_server_id_for_service_targets(app_intake):
    ok, _ = app_intake(server_id=f"{kit.ACCOUNT}/{kit.REGION}/svc-order-api")
    assert ok["outcome"] == "STARTED"
    bad, _ = app_intake(server_id=f"{kit.ACCOUNT}/{kit.REGION}/svc-payment-service")
    assert bad["outcome"] == "REJECTED" and bad["error_code"] == "TARGET_MISMATCH"


def test_intake_merges_into_running_incident(app_intake, monkeypatch):
    monkeypatch.setattr(intake, "_acquire_or_merge", lambda *a, **k: "INC-20261118T005000Z-aaaaaaaa")
    out, journal = app_intake()
    assert out == {"outcome": "MERGED", "incident_id": "INC-20261118T005000Z-aaaaaaaa"} and not journal


def test_app_window_units():
    base = window.build_window({"incident_time": "2026-11-18T00:30:00Z"}, now=NOW)
    w = app_service.app_window(base)
    assert base["start"] == "2026-11-18T00:00:00Z" and base["minutes"] == 60            # 원래 창은 그대로 (복사본 반환)
    assert (w["start"], w["minutes"], w["baseline_start"], w["baseline_end"]) == (
        "2026-11-18T00:20:00Z", 40, "2026-11-17T23:20:00Z", "2026-11-18T00:20:00Z")
    assert (w["anchor"], w["anchor_source"], w["end"]) == (base["anchor"], base["anchor_source"], base["end"])
    assert app_service.APP_PRE_MINUTES == 10 and window.PRE_MINUTES == 30
    broken = {"anchor": "?", "end": "2026-11-18T01:00:00Z", "note": ""}
    assert app_service.app_window(broken) == broken


# ───────────────────────────── Health Check ─────────────────────────────

def test_application_checks_are_the_agreed_table():
    got = [(c["id"], c["title"], c["metric"], c["stat"], c["unit"], c.get("abnormal"), c.get("ratio"))
           for c in checks.CHECKS["application"]]
    assert got == CHECK_TABLE
    assert checks.CHECKS["application"] is checks.APPLICATION
    for c in checks.APPLICATION:
        assert c["kind"] == "cloudwatch" and c["namespace"] == "ApplicationSignals"
        assert c["dims"] == {"Environment": "{ENV}", "Service": "{SVC}"}
        assert checks.required_tier(c) is None and not c.get("info")
    assert {c["id"] for c in checks.APPLICATION if c.get("abnormal")} == SIGNAL_SET      # 기준선 없이 판정하는 3개
    db_ids = {c["id"] for e in ("postgresql", "mysql", "sqlserver", "valkey") for c in checks.CHECKS[e]}
    assert not db_ids & {c["id"] for c in checks.APPLICATION}


class FakeCloudWatch:
    """GetMetricData 대역. series = {(지표, 통계): [(시각, 값)]}. 1분 주기 조회만 값을 돌려준다."""

    def __init__(self, series: dict):
        self.series, self.calls = series, []

    def get_metric_data(self, MetricDataQueries, StartTime, EndTime, ScanBy):
        stat = MetricDataQueries[0]["MetricStat"]
        self.calls.append(stat)
        points = self.series.get((stat["Metric"]["MetricName"], stat["Stat"]), []) if stat["Period"] == 60 else []
        points = [(ts, v) for ts, v in points if StartTime <= ts <= EndTime]
        return {"MetricDataResults": [{"Timestamps": [ts for ts, _ in points], "Values": [v for _, v in points]}]}


def _this_minute() -> datetime:
    return datetime.now(timezone.utc).replace(second=0, microsecond=0)


def _minutes_ago(first: int, last: int, value: float, now: datetime | None = None) -> list:
    """지금 기준 first 분 전 ~ last 분 전까지 1분 간격 점."""
    now = now or _this_minute()
    return [(now - timedelta(minutes=m), value) for m in range(first, last - 1, -1)]


def _series(**by_check) -> dict:
    keys = {row[0]: (row[2], row[3]) for row in CHECK_TABLE}
    return {keys[cid.replace("_", "-")]: points for cid, points in by_check.items()}


@pytest.fixture()
def run_checks(monkeypatch):
    """6개 점검을 CloudWatch 대역으로 돌린다. 조사 구간 = 지금 - 10분 ~ 지금, 기준선 = 그 직전 60분."""
    monkeypatch.setattr(healthcheck, "s3_put_json", lambda key, data: f"s3://journal/{key}")
    monkeypatch.setattr(healthcheck, "load_grade_thresholds", lambda: {})

    def run(series: dict, phase: str = "hc"):
        fake = FakeCloudWatch(series)
        monkeypatch.setattr(healthcheck, "_cw_client", lambda: fake)
        w = app_service.app_window(window.build_window({}))
        ctx = {"engine": "application", "grade": "gold", "C": "svc-order-api", "W": "", "DBI": "",
               "C_PREFIX": "svc-order-api", "L": "", "CACHE": "none", "window": w,
               **app_service.check_ctx(kit.app_target("order-api"))}
        results = {c["id"]: healthcheck.run_check({"incident_id": INC, "check_id": c["id"], "ctx": ctx, "phase": phase})
                   for c in checks.APPLICATION}
        return results, fake
    return run


NORMAL = dict(HC_APP_REQUESTS=300.0, HC_APP_LATENCY_P99=80.0, HC_APP_LATENCY_AVG=30.0, HC_APP_FAULT_RATE=0.0,
              HC_APP_FAULT=0.0, HC_APP_ERROR=1.0)


def _normal_hour(**override) -> dict:
    """기준선 60분 + 조사 구간 10분이 모두 평소 값. override = {점검: 조사 구간 안의 [(분 전, 값)]}."""
    out, now = {}, _this_minute()
    for cid, value in NORMAL.items():
        points = dict(_minutes_ago(75, 1, value, now))
        for minutes, v in override.get(cid, []):
            points[now - timedelta(minutes=minutes)] = v
        out[cid] = sorted(points.items())
    return _series(**out)


def test_checks_abnormal_by_absolute_rule_with_empty_baseline(run_checks):
    # 방금 배포된 서비스: 조사 구간 안에만 데이터가 있고 기준선(직전 60분)은 비어 있다
    now = _this_minute()
    series = _series(HC_APP_REQUESTS=_minutes_ago(8, 1, 100.0, now), HC_APP_LATENCY_P99=_minutes_ago(8, 1, 5000.0, now),
                     HC_APP_LATENCY_AVG=_minutes_ago(8, 1, 2500.0, now), HC_APP_FAULT_RATE=_minutes_ago(8, 1, 0.4, now),
                     HC_APP_FAULT=_minutes_ago(8, 1, 40.0, now), HC_APP_ERROR=_minutes_ago(8, 1, 0.0, now))
    results, fake = run_checks(series)
    assert {cid for cid, r in results.items() if r["status"] == "ABNORMAL"} == SIGNAL_SET
    assert "임계 >= 1000" in results["HC-APP-LATENCY-P99"]["note"]
    assert "임계 >= 0.05" in results["HC-APP-FAULT-RATE"]["note"]
    assert "임계 >= 5" in results["HC-APP-FAULT"]["note"]
    assert all(r["baseline_1h"] is None for r in results.values())
    # 배수 판정만 있는 점검은 기준선이 없으면 판정하지 않는다
    assert {results[c]["status"] for c in ("HC-APP-REQUESTS", "HC-APP-LATENCY-AVG", "HC-APP-ERROR")} == {"OK"}
    assert results["HC-APP-LATENCY-P99"]["value"] == 5000.0 and results["HC-APP-FAULT-RATE"]["unit"] == "ratio"
    # 조회 모양: ApplicationSignals 네임스페이스, Environment/Service 차원, 1분 주기, 점검별 통계
    minute = [c for c in fake.calls if c["Period"] == 60]
    assert [(c["Metric"]["MetricName"], c["Stat"]) for c in minute] == [(row[2], row[3]) for row in CHECK_TABLE]
    for call in fake.calls:
        assert call["Metric"]["Namespace"] == "ApplicationSignals"
        assert call["Metric"]["Dimensions"] == [{"Name": "Environment", "Value": ENV},
                                                {"Name": "Service", "Value": "order-api"}]
    assert results["HC-APP-FAULT"]["query"] == {"namespace": "ApplicationSignals", "metric": "Fault", "stat": "Sum",
                                                "dims": {"Environment": ENV, "Service": "order-api"}}
    assert results["HC-APP-FAULT"]["raw_ref"] == f"s3://journal/journal/{INC}/hc/HC-APP-FAULT.json"


def test_checks_ok_on_a_normal_hour(run_checks):
    results, _ = run_checks(_normal_hour())
    assert {r["status"] for r in results.values()} == {"OK"}
    assert results["HC-APP-REQUESTS"]["baseline_1h"] == 300.0 and results["HC-APP-LATENCY-P99"]["baseline_1h"] == 80.0
    assert [results[row[0]]["title"] for row in CHECK_TABLE] == [row[1] for row in CHECK_TABLE]


def test_checks_unknown_without_datapoints(run_checks):
    results, _ = run_checks({})
    assert {r["status"] for r in results.values()} == {"UNKNOWN"}
    assert all(r["note"].startswith("no_data") for r in results.values())
    assert all("value" not in r for r in results.values())


def test_checks_catch_a_fault_that_already_ended_inside_the_window(run_checks):
    # 6~4분 전에만 장애, 지금은 정상 → 조사 구간 최악값으로 ABNORMAL
    bad = _normal_hour(HC_APP_LATENCY_P99=[(6, 5200.0), (5, 5100.0), (4, 5000.0)],
                       HC_APP_FAULT_RATE=[(6, 0.5), (5, 0.5), (4, 0.4)], HC_APP_FAULT=[(6, 50.0), (5, 50.0), (4, 40.0)])
    results, _ = run_checks(bad)
    assert {cid for cid, r in results.items() if r["status"] == "ABNORMAL"} == SIGNAL_SET
    p99 = results["HC-APP-LATENCY-P99"]
    assert p99["value"] == 80.0 and p99["peak"] == 5200.0 and "최악 5200" in p99["note"]
    first_bad = next(ts for ts, v in bad[("Latency", "p99")] if v == 5200.0)
    assert p99["onset"] == first_bad.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_checks_ignore_a_fault_before_the_ten_minute_window(run_checks):
    # 25~20분 전 장애는 application 조사 구간(10분) 밖 → 절대 임계 점검은 OK (기본 30분 창이었다면 잡혔을 값)
    old = _normal_hour(HC_APP_LATENCY_P99=[(m, 5000.0) for m in range(25, 19, -1)],
                       HC_APP_FAULT_RATE=[(m, 0.5) for m in range(25, 19, -1)])
    results, _ = run_checks(old)
    assert results["HC-APP-LATENCY-P99"]["status"] == "OK" and results["HC-APP-FAULT-RATE"]["status"] == "OK"


def test_checks_ratio_rule_needs_a_baseline_and_a_floor(run_checks):
    surge, _ = run_checks(_normal_hour(HC_APP_REQUESTS=[(m, 1000.0) for m in range(5, 0, -1)]))
    assert surge["HC-APP-REQUESTS"]["status"] == "ABNORMAL" and "배" in surge["HC-APP-REQUESTS"]["note"]
    below_floor, _ = run_checks(_normal_hour(HC_APP_ERROR=[(m, 10.0) for m in range(5, 0, -1)]))   # 10배지만 하한 20 미만
    assert below_floor["HC-APP-ERROR"]["status"] == "OK"


def test_checks_missing_placeholder_is_unknown_not_ok(monkeypatch):
    # SVC/ENV 가 없는 ctx(예: 이전 형식 입력)는 점검 실패 → UNKNOWN. 0 이나 OK 로 바뀌지 않는다
    monkeypatch.setattr(healthcheck, "s3_put_json", lambda key, data: "s3://journal/x")
    monkeypatch.setattr(healthcheck, "load_grade_thresholds", lambda: {})
    monkeypatch.setattr(healthcheck, "_cw_client", lambda: kit.NoAws("cloudwatch"))
    out = healthcheck.run_check({"incident_id": INC, "check_id": "HC-APP-FAULT",
                                 "ctx": {"engine": "application", "grade": "gold", "window": {}}})
    assert out["status"] == "UNKNOWN" and out["note"].startswith("check_failed")


@pytest.fixture()
def app_catalog(monkeypatch, tmp_path):
    """자리표시자 케이스 카탈로그를 패키지 config/ 위치에 둔다 (실제 파일은 프롬프트 패키지가 만든다)."""
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "cases_application.json").write_text(json.dumps(kit.APP_CASES, ensure_ascii=False),
                                                                encoding="utf-8")
    monkeypatch.setattr(common, "_CONFIG_DIR", tmp_path / "config")
    return kit.APP_CASES["cases"]


def test_summarize_builds_the_investigation_message(monkeypatch, app_catalog):
    saved = {}
    monkeypatch.setattr(healthcheck, "s3_put_json", lambda key, data: f"s3://journal/{key}")
    monkeypatch.setattr(healthcheck, "journal_put", lambda incident_id, sk, data: saved.update({sk: data}))
    monkeypatch.setattr(healthcheck, "step_log", lambda *a, **k: None)
    target = kit.app_target("order-api")
    w = app_service.app_window(window.build_window({}, now=NOW))
    results = [{"id": "HC-APP-FAULT", "title": "5xx 장애 수(분당)", "unit": "count", "status": "ABNORMAL", "value": 40.0},
               {"id": "HC-APP-ERROR", "title": "4xx 오류 수(분당)", "unit": "count", "status": "OK", "value": 0.0}]
    out = healthcheck.summarize({"incident_id": INC, "target": target, "symptom": "오류 증가", "window": w,
                                 "results": results})
    message = json.loads(out["investigator_message"])
    assert out["counts"] == {"ABNORMAL": 1, "UNKNOWN": 0, "OK": 1} and saved["HC"]["counts"] == out["counts"]
    assert message["target"] == target and message["incident_window"] == w
    assert [c["case_id"] for c in message["case_catalog"]] == [f"AP-TS-{i:03d}" for i in range(1, 9)]
    assert [r["id"] for r in message["health_check"]["results"]] == ["HC-APP-FAULT", "HC-APP-ERROR"]


# ───────────────────────────── 컨텍스트 ─────────────────────────────

@pytest.fixture()
def context_io(monkeypatch):
    saved = {"s3": {}, "journal": {}, "steps": []}
    monkeypatch.setattr(common, "s3_put_json", lambda key, data: saved["s3"].update({key: data}) or f"s3://journal/{key}")
    monkeypatch.setattr(common, "journal_put", lambda incident_id, sk, data: saved["journal"].update({sk: data}))
    monkeypatch.setattr(common, "step_log", lambda incident_id, name, started, **extra: saved["steps"].append((name, extra)))
    monkeypatch.setattr(context, "s3_put_json", common.s3_put_json)
    monkeypatch.setattr(context, "journal_put", common.journal_put)
    monkeypatch.setattr(context, "step_log", common.step_log)
    for client in ("_rds", "_ec", "_ct", "_cw"):
        monkeypatch.setattr(context, client, kit.NoAws(client))
    return saved


def test_collect_context_for_service_target(monkeypatch, context_io):
    calls = {}

    def alarms(members, gaps):
        calls["alarms"] = (list(members), gaps)
        return [{"name": "order-api-5xx", "state": "ALARM"}]

    def past(target_id, incident_id, gaps):
        calls["past"] = (target_id, incident_id, gaps)
        return [{"incident_id": "INC-20261117T000000Z-0000abcd", "status": "Healthy"}]

    monkeypatch.setattr(context, "_alarms", alarms)
    monkeypatch.setattr(context, "_past_incidents", past)
    out = context.collect({"incident_id": INC, "target": kit.app_target("order-api")})
    assert out == {"context": {
        "topology": {"kind": "app_service", "service": "order-api", "environment": ENV,
                     "declared_dependencies": ["inventory-service", "payment-service"],
                     "declared_stores": ["Aurora MySQL (database shop)", "Valkey (keys product:*)"],
                     "note": "declared in app_services.json, not measured; confirm with a tool before citing"},
        "runtime_clients": [], "recent_changes": [],
        "alarms": [{"name": "order-api-5xx", "state": "ALARM"}],
        "past_incidents": [{"incident_id": "INC-20261117T000000Z-0000abcd", "status": "Healthy"}],
        "gaps": [{"area": "application change events",
                  "reason": "not collected by the workflow; use appsignals___list_change_events"}],
        "window": {"changes_hours": 0, "past_days": 30}}}
    ctx = out["context"]
    assert calls["alarms"][0] == ["order-api"] and calls["alarms"][1] is ctx["gaps"]
    assert calls["past"][:2] == ("svc-order-api", INC) and calls["past"][2] is ctx["gaps"]
    # 저장 위치와 모양은 DB 대상과 같다
    assert context_io["s3"] == {f"journal/{INC}/context.json": ctx}
    assert context_io["journal"] == {"CONTEXT": {**ctx, "raw_ref": f"s3://journal/journal/{INC}/context.json"}}
    assert context_io["steps"] == [("context", {"changes": 0, "alarms": 1, "past": 1})]
    assert app_service.PAST_DAYS == context.PAST_DAYS
    # 가설 단계 입력으로 줄여도 선언 정보와 공백 사유가 남는다
    brief = reasoning._context_brief(ctx)
    assert brief["topology"]["declared_dependencies"] == ["inventory-service", "payment-service"] and brief["gaps"]


def test_collect_context_reports_lookup_failures_as_gaps(monkeypatch, context_io):
    def alarms(members, gaps):
        gaps.append({"area": "cloudwatch alarms", "reason": "AccessDenied: test"})
        return []

    monkeypatch.setattr(context, "_alarms", alarms)
    monkeypatch.setattr(context, "_past_incidents", lambda *a: [])
    ctx = context.collect({"incident_id": INC, "target": kit.app_target("payment-service")})["context"]
    assert [g["area"] for g in ctx["gaps"]] == ["application change events", "cloudwatch alarms"]
    assert ctx["topology"]["declared_dependencies"] == [] and ctx["topology"]["service"] == "payment-service"
    assert app_service.CHANGE_GAP == {"area": "application change events",
                                      "reason": "not collected by the workflow; use appsignals___list_change_events"}


def test_collect_context_db_target_does_not_use_the_application_path(monkeypatch, context_io):
    monkeypatch.setattr(app_service, "collect_context", lambda *a: pytest.fail("DB 대상이 application 경로로 감"))
    monkeypatch.setattr(context, "_aurora_topology", lambda t, gaps: {"kind": "aurora_cluster", "instances": {"w": {}}})
    monkeypatch.setattr(context, "_runtime_clients", lambda t, gaps: [{"user": "app"}])
    monkeypatch.setattr(context, "_recent_changes", lambda t, topo, gaps: [{"at": "2026-11-18T00:00:00Z"}])
    monkeypatch.setattr(context, "_alarms", lambda members, gaps: [{"members": members}])
    monkeypatch.setattr(context, "_past_incidents", lambda *a: [])
    target = {"target_id": "example-postgresql-cluster", "engine": "postgresql", "cluster_id": "example-postgresql-cluster"}
    ctx = context.collect({"incident_id": INC, "target": target})["context"]
    assert ctx["topology"]["kind"] == "aurora_cluster" and ctx["runtime_clients"] == [{"user": "app"}]
    assert ctx["alarms"] == [{"members": ["example-postgresql-cluster", "w"]}]
    assert ctx["window"] == {"changes_hours": 24, "past_days": 30} and ctx["gaps"] == []


# ───────────────────────────── 판정 검증 · 리포트 ─────────────────────────────

EVIDENCE = [{"tool": "find_traces", "observation": "fault 트레이스 5건 중 5건이 payment-service POST /payments 에서 끝남",
             "trace_ids": ["1-00000000-000000000000000000000001"], "service": "payment-service", "operation": "POST /payments"},
            {"tool": "query_service_metrics", "observation": "payment-service Fault Sum 이 00:53 부터 분당 40 으로 상승"}]
COUNTER = [{"tool": "get_xray_trace", "check": "order-api 자체 MySQL 호출이 느린가", "if_wrong": "MySQL 구간이 길거나 fault",
            "observed": "MySQL 구간 12ms, fault 없음", "outcome": "holds"}]


def _doc(case_id="AP-TS-001", verdict="root_cause_found") -> dict:
    return {"incident_id": INC, "verdict": verdict, "symptom_summary": "주문 API 5xx 증가",
            "user_answer": "payment-service 의 SQL Server 호출이 타임아웃되어 주문이 실패했습니다.",
            "root_cause": {"hypothesis_id": "H1" if verdict == "root_cause_found" else None, "confidence": "high",
                           "basis": "trace+metric"},
            "hypotheses": [{"id": "H1", "status": "supported", "role": "root_cause", "case_id": case_id,
                            "statement": "payment-service 의 DB 호출 타임아웃",
                            "evidence_for": [{"tool": e["tool"], "observation": e["observation"]} for e in EVIDENCE],
                            "evidence_against_checked": [], "children": []}],
            "recommendations": [{"action_id": None, "title": "payment-service 의 SQL Server 잠금 확인", "risk": "LOW",
                                 "detail": "해당 DB 대상으로 DB 조사 시작"}],
            "investigation_gaps": [], "contributing": [], "additional_checks": ["해당 DB 대상으로 DB 조사 시작"]}


@pytest.fixture()
def journal(monkeypatch, app_catalog):
    """판정 검증·리포트가 읽고 쓰는 Journal / S3 대역. 조치 단계 함수는 부르면 실패한다."""
    table = kit.FakeJournal()
    objects = {}
    table.put(INC, "META", {"incident_id": INC, "status": "INVESTIGATING", "target": kit.app_target("order-api"),
                            "signal": {"source": "console", "symptom": "주문 API 오류 증가"},
                            "started_at": "2026-11-18T01:00:00Z"})
    table.put(INC, "HC", {"counts": {"ABNORMAL": 1, "UNKNOWN": 0, "OK": 0},
                          "results": [{"id": "HC-APP-FAULT", "title": "5xx 장애 수(분당)", "status": "ABNORMAL",
                                       "value": 40.0, "unit": "count", "baseline_1h": 0.0, "note": "임계 >= 5"}]})
    table.put(INC, "HYPV", {"verifications": [{"id": "H1", "status": "supported", "classification": "root_cause_candidate",
                                               "evidence_for": copy.deepcopy(EVIDENCE),
                                               "evidence_against_checked": copy.deepcopy(COUNTER)}],
                            "workflow_checks": [], "rejected": []})

    def put_json(key, data):
        objects[f"s3://journal/{key}"] = json.loads(json.dumps(data, ensure_ascii=False, default=str))
        return f"s3://journal/{key}"

    def put_text(key, text, content_type=""):
        objects[f"s3://journal/{key}"] = text
        return f"s3://journal/{key}"

    for module in (finalize, reasoning):
        monkeypatch.setattr(module, "table", lambda: table)
    monkeypatch.setattr(finalize, "s3_put_json", put_json)
    monkeypatch.setattr(finalize, "s3_get_json", lambda ref: copy.deepcopy(objects[ref]))
    monkeypatch.setattr(finalize, "s3_put_text", put_text)
    monkeypatch.setattr(finalize, "journal_put", table.put)
    monkeypatch.setattr(finalize, "journal_update", lambda incident_id, sk, **fields: table.updates.append((incident_id, sk, fields)))
    monkeypatch.setattr(finalize, "notify", lambda subject, message: objects.update({"notify": (subject, message)}))
    monkeypatch.setattr(finalize, "step_log", lambda *a, **k: None)
    for step in ("gate", "register_approval", "expire_approval", "action_check", "postcheck_input", "verify"):
        monkeypatch.setitem(handler.STEPS, step, lambda event, step=step: pytest.fail(f"조치 단계 {step} 가 호출됨"))
    table.objects = objects
    return table


def test_parse_accepts_application_case_and_builds_no_action_catalog(journal):
    out = handler.lambda_handler({"step": "parse", "incident_id": INC, "engine": "application", "attempt": 1,
                                  "harness_output": kit.harness_output(_doc())}, None)
    assert out["valid"] is True and out["verdict"] == "root_cause_found"
    result = journal.objects[out["result_ref"]]
    hyp = result["hypotheses"][0]
    # 판정 근거는 검증 단계 사본으로 바뀐다 → trace_ids / service / operation 이 남는다
    assert hyp["evidence_for"] == EVIDENCE and hyp["evidence_against_checked"] == COUNTER
    assert all(r["requires_approval"] is True for r in result["recommendations"])
    assert journal.items[(INC, "INV")]["verdict"] == "root_cause_found"
    # 상태 머신은 이 값을 쓰지 않는다 (AppCheckParse → Report). 만들어지더라도 실행 가능한 조치는 없다
    assert actions.catalog_for("application") == []
    assert json.loads(out["planner_message"])["action_catalog"] == []


@pytest.mark.parametrize("case_id,ok", [("AP-TS-008", True), (None, True), ("PG-TS-006", False), ("AP-TS-009", False)])
def test_parse_checks_case_ids_against_the_application_catalog(journal, case_id, ok):
    out = finalize.parse({"incident_id": INC, "engine": "application", "attempt": 1,
                          "harness_output": kit.harness_output(_doc(case_id=case_id))})
    assert out["valid"] is ok
    if not ok:
        assert any("카탈로그에 없습니다" in e for e in out["errors"]) and "repair_message" in out


def test_report_is_recommendation_only_without_plan_or_mitigation(journal):
    parsed = handler.lambda_handler({"step": "parse", "incident_id": INC, "engine": "application", "attempt": 1,
                                     "harness_output": kit.harness_output(_doc())}, None)
    out = handler.lambda_handler({"step": "report", "incident_id": INC, "parsed": parsed,
                                  "harness_outputs": [{"Usage": {"InputTokens": 1000, "OutputTokens": 200}}]}, None)
    assert out["status"] == "Recommendation only"
    report = journal.items[(INC, "REPORT")]
    assert report["status"] == "Recommendation only" and report["note"] == ""
    assert report["findings"] == [{"issue_key": "svc-order-api:AP-TS-001", "severity": "high", "case_id": "AP-TS-001",
                                   "summary": "payment-service 의 DB 호출 타임아웃",
                                   "recommendation": "payment-service 의 SQL Server 잠금 확인", "incident_id": INC}]
    # 조치 계획·승인·실행 기록이 없다
    assert journal.sort_keys(INC) == {"META", "HC", "HYPV", "INV", "REPORT"}
    assert not journal.sort_keys(INC) & {"PLAN", "APPROVAL", "VERIFY"}
    md = journal.objects[f"s3://journal/journal/{INC}/report.md"]
    lines = md.splitlines()
    assert lines[0] == f"대상: 서비스 order-api ({ENV}) | 엔진 application | {kit.ACCOUNT}/{kit.REGION}/svc-order-api"
    assert lines[2] == f"# 애플리케이션 인시던트 리포트 {INC}"
    assert "- 상태: **Recommendation only** (완화 계획 제시 (조치 미실행))" in lines
    assert "## 조치 계획" not in md and "## 승인" not in md and "## 실행과 검증" not in md
    assert "DB 인시던트 리포트" not in md
    assert "| ABNORMAL | HC-APP-FAULT 5xx 장애 수(분당) | 40 count | 0 | - | 임계 >= 5 |" in lines
    assert "- 해당 DB 대상으로 DB 조사 시작" in lines
    # 종료 처리: 대상 잠금 해제, META 갱신, 알림 제목
    assert journal.deletes == [("TARGET#svc-order-api", "OPEN")]
    assert journal.updates[-1][2]["status"] == "Recommendation only"
    assert journal.objects["notify"][0] == "[DBOps] Recommendation only · svc-order-api"


def test_report_without_valid_result_escalates(journal):
    out = finalize.report({"incident_id": INC, "parsed": {"valid": False, "errors": ["가설 없음"]}, "harness_outputs": []})
    assert out["status"] == "Escalate"
    md = journal.objects[f"s3://journal/journal/{INC}/report.md"]
    assert md.splitlines()[2] == f"# 애플리케이션 인시던트 리포트 {INC}" and "## 가설 트리" not in md


def test_fail_report_for_service_target(journal):
    out = handler.lambda_handler({"step": "fail", "incident_id": INC, "error": {"Error": "States.Timeout", "Cause": "x"},
                                  "harness_outputs": []}, None)
    assert out["status"] == "Escalate" and journal.deletes == [("TARGET#svc-order-api", "OPEN")]


def test_target_line_for_service_target():
    t = kit.app_target("payment-service")
    assert finalize._target_line(t) == (f"대상: 서비스 payment-service ({ENV}) | 엔진 application | "
                                        f"{kit.ACCOUNT}/{kit.REGION}/svc-payment-service")
