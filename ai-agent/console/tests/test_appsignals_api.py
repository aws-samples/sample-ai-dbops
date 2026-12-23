"""
Application Signals 조회(appsignals_api.py) 오프라인 시험. AWS 호출 없음: boto3 세션·클라이언트는 가짜 객체이고
응답은 tests/fixtures_appsignals 의 합성 데이터다 (자리표시자 계정, 예시 이름).

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q tests/test_appsignals_api.py
"""

import functools
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

CONSOLE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CONSOLE))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures_appsignals"))

import agent_api  # noqa: E402
import appsig_kit as kit  # noqa: E402

api_mod = kit.load_module("appsignals_api_under_test", "appsignals_api.py")

# 워크플로 CHECKS["application"] 의 초기값과 같은 모양 (판정 규칙 비교용. 값이 바뀌어도 규칙 시험은 그대로다)
_APP = {"kind": "cloudwatch", "namespace": "ApplicationSignals", "dims": {"Environment": "{ENV}", "Service": "{SVC}"}}
APP_CHECKS = [
    {"id": "HC-APP-REQUESTS", "title": "요청 수(분당)", "unit": "req/min", **_APP, "metric": "Latency",
     "stat": "SampleCount", "ratio": (3, 600)},
    {"id": "HC-APP-LATENCY-P99", "title": "응답 시간 p99", "unit": "ms", **_APP, "metric": "Latency", "stat": "p99",
     "abnormal": (">=", 1000), "ratio": (3, 300)},
    {"id": "HC-APP-LATENCY-AVG", "title": "응답 시간 평균", "unit": "ms", **_APP, "metric": "Latency", "stat": "Average",
     "ratio": (3, 100)},
    {"id": "HC-APP-FAULT-RATE", "title": "5xx 장애 비율", "unit": "ratio", **_APP, "metric": "Fault", "stat": "Average",
     "abnormal": (">=", 0.05)},
    {"id": "HC-APP-FAULT", "title": "5xx 장애 수(분당)", "unit": "count", **_APP, "metric": "Fault", "stat": "Sum",
     "abnormal": (">=", 5), "ratio": (3, 3)},
    {"id": "HC-APP-ERROR", "title": "4xx 오류 수(분당)", "unit": "count", **_APP, "metric": "Error", "stat": "Sum",
     "ratio": (3, 20)},
]


# 서명만 하고 보내지 않는 boto3 의 더미 자격 증명
FAKE_AWS_KEY_ID = "test-access-key-id"
FAKE_AWS_SIGNING_VALUE = "test-signing-value"


def _run(argv, **kwargs):
    """Run a test-built command given as a list argv (never a shell string)."""
    if not isinstance(argv, (list, tuple)) or kwargs.get("shell"):
        raise TypeError("argv must be a list/tuple and shell=True is refused")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def load_checks():
    return {"application": APP_CHECKS}


# ───────────────────────────── 시작·빈 상태 ─────────────────────────────

def test_constructor_makes_no_aws_call_and_opens_no_file(tmp_path):
    session = kit.FakeSession()        # 어떤 클라이언트를 만들어도 실패한다
    api = api_mod.AppSignalsApi(session, kit.REGION, kit.CLUSTER, kit.ACCOUNT, tmp_path / "does-not-exist.json")
    assert session.created == []
    # 서비스 목록 파일이 없으면 기대 목록이 비어 있을 뿐이다 (처음 쓸 때 읽는다)
    assert api.service_config() == {"namespace": "", "target_prefix": "svc-", "services": [], "missing": True}
    assert api.expected() == []


def test_no_cluster_answers_without_any_aws_call():
    session = kit.FakeSession()
    api = api_mod.AppSignalsApi(session, kit.REGION, "", "", kit.HERE / "app_services.json")
    out = api.overview(60, investigate_ready=True)
    assert out == {"state": "no_cluster", "services": [], "investigate_ready": False, "errors": [], "notes": [],
                   "expected": [{"service": s, "reported": False}
                                for s in ("order-api", "inventory-service", "payment-service")]}
    assert api.slos() == {"state": "no_cluster", "slos": [], "errors": []}
    assert api.resolve("order-api") is None and api.service("order-api", 60) is None
    assert api.traces("order-api", 30, "all") is None and api.trace(kit.TRACE_ID) is None
    assert api.health("order-api", load_checks, agent_api.judge) is None
    assert session.created == []


def test_cluster_falls_back_to_the_one_the_installer_wizard_deployed(tmp_path, monkeypatch):
    """Found live: the wizard had deployed the cluster and the add-on, app registration worked, but this
    screen said "모니터링 클러스터가 선택되지 않았습니다" because only the stack parameter was read."""
    api = api_mod.AppSignalsApi(kit.FakeSession(), kit.REGION, "", "", kit.HERE / "app_services.json")
    assert api.cluster == "" and api.environment_prefix == ""
    monkeypatch.setenv("DBOPS_INSTALLER_DATA", str(tmp_path))
    assert api.cluster == ""                                           # nothing deployed yet
    (tmp_path / "deployed.json").write_text(json.dumps({"project_name": "p", "cluster_name": "wizard-eks"}))
    assert api.cluster == "wizard-eks" and api.environment_prefix == "eks:wizard-eks/"
    (tmp_path / "deployed.json").write_text(json.dumps({"cluster_name": "bad name;"}))
    assert api.cluster == ""
    named = api_mod.AppSignalsApi(kit.FakeSession(), kit.REGION, "stack-eks", "", kit.HERE / "app_services.json")
    (tmp_path / "deployed.json").write_text(json.dumps({"cluster_name": "wizard-eks"}))
    assert named.cluster == "stack-eks"                                 # an explicit name wins


def test_service_list_follows_a_path_provider_without_a_restart(tmp_path):
    """서비스 목록 파일의 자리를 함수로 받을 수 있다: 통합 콘솔의 AI 스택 배포가 목록을 상태 디렉터리에 적으면
    그때부터 그 파일을 읽는다 (콘솔을 다시 시작하지 않는다)."""
    current = {"path": kit.HERE / "app_services.json", "asked": 0}

    def provider():
        current["asked"] += 1
        return current["path"]

    api, _, _ = kit.make_api(api_mod, services_path=provider)
    assert current["asked"] == 0                                       # 생성자는 묻지 않고 파일도 열지 않는다
    assert api.services_path == kit.HERE / "app_services.json" and isinstance(api.services_path, Path)
    assert api.resolve("order-api")["investigable"] is True and api.resolve("payment-service")["investigable"] is True
    deployed = tmp_path / "app_services.json"
    deployed.write_text(json.dumps({"version": 1, "namespace": "shop", "target_prefix": "svc-",
                                    "services": [{"name": "payment-service", "depends_on": [], "stores": []}]}))
    current["path"] = str(deployed)                                    # 문자열 경로도 받는다
    assert api.services_path == deployed
    assert api.service_config() == {"namespace": "shop", "target_prefix": "svc-", "services": ["payment-service"],
                                    "missing": False}
    assert api.resolve("payment-service") == {"service": "payment-service", "environment": kit.ENV,
                                              "target_id": "svc-payment-service", "investigable": True}
    assert api.resolve("order-api")["investigable"] is False           # 보고는 되지만 조사 대상이 아니다
    current["path"] = tmp_path / "missing.json"
    assert api.service_config()["missing"] is True and api.resolve("payment-service")["investigable"] is False
    # 경로를 직접 줄 수도 있다 (그 뒤로는 함수를 부르지 않는다)
    api.services_path = kit.HERE / "app_services.json"
    asked = current["asked"]
    assert api.services_path == kit.HERE / "app_services.json" and api.resolve("order-api")["investigable"] is True
    assert current["asked"] == asked


def test_no_services_state_keeps_expected_list():
    api, _, fakes = kit.make_api(api_mod, application_signals__list_services={"ServiceSummaries": []})
    out = api.overview(60, investigate_ready=True)
    assert out["state"] == "no_services" and out["cluster"] == kit.CLUSTER and out["services"] == []
    assert out["expected"] == [{"service": s, "reported": False}
                               for s in ("order-api", "inventory-service", "payment-service")]
    assert out["errors"] == [] and out["notes"] == [] and out["investigate_ready"] is True
    # 서비스가 없으면 지표·SLO 를 조회하지 않는다
    assert fakes["cloudwatch"].calls == [] and fakes["application_signals"].names() == ["list_services"]


# ───────────────────────────── route 1: overview ─────────────────────────────

def test_overview_lists_only_instrumented_services_of_this_cluster():
    api, session, fakes = kit.make_api(api_mod)
    out = api.overview(60, investigate_ready=False)
    assert out["state"] == "ok" and out["environment_prefix"] == "eks:example-eks/"
    rows = {r["service"]: r for r in out["services"]}
    # coredns(지표 없음), 다른 클러스터의 order-api, Lambda 리소스, ApplicationSignals 지표가 없는 metrics-only 는 빠진다
    assert list(rows) == ["order-api", "payment-service", "legacy-batch"]
    assert rows["order-api"]["environment"] == kit.ENV
    assert rows["order-api"]["target_id"] == "svc-order-api" and rows["order-api"]["investigable"] is True
    # 목록 파일에 없는 네임스페이스의 서비스는 보이지만 조사 대상은 아니다
    assert rows["legacy-batch"]["target_id"] is None and rows["legacy-batch"]["investigable"] is False
    assert out["expected"] == [{"service": "order-api", "reported": True},
                               {"service": "inventory-service", "reported": False},
                               {"service": "payment-service", "reported": True}]
    assert out["investigate_ready"] is False
    assert out["window"] == {"start": "2026-11-18T01:00:05Z", "end": "2026-11-18T02:00:05Z", "minutes": 60, "period_s": 60}
    assert out["notes"][0] == "트레이스는 샘플링되어 저장됩니다. 트레이스 수는 요청 수가 아닙니다."
    # ListServices 는 최근 3시간, 지표는 한 번의 GetMetricData 로
    name, kwargs = fakes["application_signals"].calls[0]
    assert name == "list_services" and (kwargs["EndTime"] - kwargs["StartTime"]).total_seconds() == 3 * 3600
    assert fakes["cloudwatch"].names() == ["get_metric_data"]
    queries = fakes["cloudwatch"].calls[0][1]["MetricDataQueries"]
    assert len(queries) == 3 * 4 and {q["MetricStat"]["Period"] for q in queries} == {60}
    # 타임아웃·재시도 설정
    for _, kwargs in session.created:
        config = kwargs["config"]
        assert (config.connect_timeout, config.read_timeout, config.retries) == (3, 10, {"max_attempts": 2})


def test_overview_golden_signals_are_recomputed_from_datapoints():
    api, _, _ = kit.make_api(api_mod)
    row = next(r for r in api.overview(60, True)["services"] if r["service"] == "order-api")
    # 요청 수 = SampleCount 합, p99 = 구간별 p99 의 최댓값, 5xx 비율 = Fault 합 / 요청 수 × 100
    assert row["golden"] == {"requests": 900, "latency_p99_ms": 5012.4, "fault": 45, "error": 3, "fault_rate_pct": 5.0}
    assert row["collected"] == {"latency": True, "fault": True, "error": True}
    minute = int(kit.NOW - 180) * 1000
    assert row["series"]["latency_p99_ms"][0] == [minute, 201.2]
    assert row["series"]["requests"] == [[minute, 300.0], [minute + 60000, 298.0], [minute + 120000, 302.0]]
    assert row["series"]["fault"][1] == [minute + 60000, 45.0]
    assert row["slo"] == {"total": 2, "breaching": 1}


def test_not_collected_is_null_never_zero():
    api, _, _ = kit.make_api(api_mod)
    rows = {r["service"]: r for r in api.overview(60, True)["services"]}
    # payment-service 는 Fault·Error 데이터포인트가 없다 → 0 이 아니라 null
    assert rows["payment-service"]["golden"] == {"requests": 50, "latency_p99_ms": 40.0, "fault": None, "error": None,
                                                 "fault_rate_pct": None}
    assert rows["payment-service"]["collected"] == {"latency": True, "fault": False, "error": False}
    assert rows["payment-service"]["series"]["fault"] == []
    # legacy-batch 는 아무 지표도 없다
    assert rows["legacy-batch"]["golden"] == {"requests": None, "latency_p99_ms": None, "fault": None, "error": None,
                                              "fault_rate_pct": None}
    assert rows["legacy-batch"]["collected"] == {"latency": False, "fault": False, "error": False}
    # 5xx 가 0 으로 수집된 것과 수집되지 않은 것은 다르다
    zero = lambda dims, metric, stat: {("Latency", "SampleCount"): [(1, 10.0)], ("Fault", "Sum"): [(1, 0.0)]}.get((metric, stat))  # noqa: E731
    api, _, _ = kit.make_api(api_mod, cloudwatch__get_metric_data=kit.metric_data(zero))
    golden = api.overview(60, True)["services"][0]["golden"]
    assert golden["fault"] == 0 and golden["fault_rate_pct"] == 0.0 and golden["error"] is None


def test_failed_section_is_reported_and_other_sections_survive():
    api, _, _ = kit.make_api(api_mod, cloudwatch__get_metric_data=kit.client_error("GetMetricData", "ThrottlingException"))
    out = api.overview(60, True)
    assert out["state"] == "ok" and out["errors"] == [{"scope": "metrics", "error": "GetMetricData: ThrottlingException"}]
    row = out["services"][0]
    assert row["golden"] is None and row["collected"] is None and row["series"] is None   # 0 으로 채우지 않는다
    assert row["slo"] == {"total": 2, "breaching": 1} and out["slo_summary"] == {"total": 3, "breaching": 1}
    assert kit.leaks(out) == []

    api, _, _ = kit.make_api(api_mod, application_signals__list_service_level_objectives=kit.client_error(
        "ListServiceLevelObjectives"))
    out = api.overview(60, True)
    assert out["errors"] == [{"scope": "slo", "error": "ListServiceLevelObjectives: AccessDeniedException"}]
    assert out["slo_summary"] is None and out["services"][0]["slo"] is None
    assert out["services"][0]["golden"]["requests"] == 900


def test_metric_status_forbidden_is_a_failure_not_an_empty_series():
    forbidden = {"MetricDataResults": [{"Id": "q0", "StatusCode": "Forbidden", "Timestamps": [], "Values": []}]}
    api, _, _ = kit.make_api(api_mod, cloudwatch__get_metric_data=forbidden)
    out = api.overview(60, True)
    assert out["errors"] == [{"scope": "metrics", "error": "GetMetricData: Forbidden"}]
    assert out["services"][0]["golden"] is None


def test_primary_call_failure_exposes_only_operation_and_code():
    api, _, _ = kit.make_api(api_mod, application_signals__list_services=kit.client_error("ListServices"))
    with pytest.raises(api_mod.AwsError) as caught:
        api.overview(60, True)
    assert caught.value.text == "ListServices: AccessDeniedException" and str(caught.value) == caught.value.text
    assert kit.leaks(caught.value.text) == []
    # botocore 가 아닌 예외(연결 실패 등)는 종류만
    api, _, _ = kit.make_api(api_mod, application_signals__list_services=TimeoutError(kit.PRIVATE_IP + " timed out"))
    with pytest.raises(api_mod.AwsError) as caught:
        api.overview(60, True)
    assert caught.value.text == "ListServices: TimeoutError"


def test_results_are_cached_but_failures_are_not():
    api, _, fakes = kit.make_api(api_mod)
    first = api.overview(60, True)
    assert api.overview(60, False) == {**first, "investigate_ready": False}
    assert fakes["cloudwatch"].names() == ["get_metric_data"] and fakes["application_signals"].names().count("list_services") == 2
    api._clock = lambda: kit.NOW + 21          # 20초 뒤에는 다시 조회한다
    api.overview(60, True)
    assert len(fakes["cloudwatch"].calls) == 2
    # 실패한 부분이 있는 결과는 저장하지 않는다: "다시 시도"가 곧바로 조회한다
    api, _, fakes = kit.make_api(api_mod, cloudwatch__get_metric_data=kit.client_error("GetMetricData", "ThrottlingException"))
    api.overview(60, True)
    api.overview(60, True)
    assert len(fakes["cloudwatch"].calls) == 2


def test_long_window_uses_coarser_period_and_service_limit():
    many = {"ServiceSummaries": [
        {"KeyAttributes": {"Type": "Service", "Name": f"svc-{i:02d}", "Environment": kit.ENV},
         "MetricReferences": [{"Namespace": "ApplicationSignals", "MetricType": "LATENCY", "MetricName": "Latency"}]}
        for i in range(30)]}
    api, _, fakes = kit.make_api(api_mod, application_signals__list_services=many)
    out = api.overview(180, True)
    assert len(out["services"]) == 20 and out["window"]["period_s"] == 180
    assert {q["MetricStat"]["Period"] for q in fakes["cloudwatch"].calls[0][1]["MetricDataQueries"]} == {180}


# ───────────────────────────── route 2: service ─────────────────────────────

def test_service_detail_operations_dependencies_map_and_slos():
    api, _, fakes = kit.make_api(api_mod)
    out = api.service("order-api", 60)
    assert out["service"] == {"service": "order-api", "environment": kit.ENV, "target_id": "svc-order-api",
                              "investigable": True}
    assert out["errors"] == []
    # /health 류 프로브는 맨 뒤. 제어 요청의 오퍼레이션(fixture 의 POST /chaos/{name})은 목록에 없다
    # (test_appsignals_control.py 가 제외 규칙을 본다)
    assert [o["operation"] for o in out["operations"]] == ["GET /products/{sku}", "POST /orders", "GET /health"]
    orders = next(o for o in out["operations"] if o["operation"] == "POST /orders")
    assert orders["requests"] == 210 and orders["latency_p99_ms"] == 4978.4 and orders["fault"] == 7 and orders["error"] == 1
    assert set(orders["series"]) == {"latency_p99_ms", "fault"}
    probe = next(o for o in out["operations"] if o["operation"] == "GET /health")
    assert probe["fault"] is None and probe["error"] is None       # 지표 참조가 없는 값은 null
    deps = {(d["remote_type"], d["remote_name"]): d for d in out["dependencies"]}
    assert set(deps) == {("service", "payment-service"), ("database", "example-mysql.rds"), ("cache", "example-valkey.cache"),
                         ("aws", "AWS::SQS"), ("other", "<ip>:9000"), ("service", "inventory-service")}
    payment = deps[("service", "payment-service")]
    assert payment == {"operation": "POST /orders", "remote_type": "service", "remote_name": "payment-service",
                       "remote_operation": "POST /payments", "calls": 210, "latency_p99_ms": 4978.4, "fault": 7}
    assert deps[("database", "example-mysql.rds")]["remote_operation"] == "UPDATE"
    # 지표 참조가 없는 의존성은 값이 null 이다 (0 아님)
    assert deps[("service", "inventory-service")]["calls"] is None and deps[("service", "inventory-service")]["fault"] is None
    # 다른 클러스터의 호출자는 범위 밖
    assert [(d["remote_type"], d["remote_name"]) for d in out["dependents"]] == [("service", "traffic-generator")]
    nodes = {n["id"]: n["kind"] for n in out["map"]["nodes"]}
    assert nodes["order-api"] == "service" and nodes["example-mysql.rds"] == "database" and nodes["traffic-generator"] == "service"
    assert {"from": "order-api", "to": "payment-service", "calls": 210, "fault": 7} in out["map"]["edges"]
    assert {"from": "traffic-generator", "to": "order-api", "calls": 210, "fault": None} in out["map"]["edges"]
    assert [s["name"] for s in out["slos"]] == ["example-order-api-availability", "example-order-api-latency"]
    assert set(out["slos"][0]) == {"name", "operation", "kind", "goal_pct", "attainment_pct", "status", "budget_remaining_pct"}
    # 목록 API 는 정시로 넓힌 범위, 키 속성은 이 서비스로 고정
    name, kwargs = next(c for c in fakes["application_signals"].calls if c[0] == "list_service_dependencies")
    assert kwargs["KeyAttributes"] == {"Type": "Service", "Name": "order-api", "Environment": kit.ENV}
    assert (kwargs["StartTime"].minute, kwargs["EndTime"].minute) == (0, 0) and kwargs["EndTime"] > kwargs["StartTime"]
    assert kit.leaks(out) == []


def test_service_detail_isolates_failed_sections():
    api, _, _ = kit.make_api(api_mod, application_signals__list_service_dependencies=kit.client_error(
        "ListServiceDependencies", "ThrottlingException"))
    out = api.service("order-api", 60)
    assert out["errors"] == [{"scope": "dependencies", "error": "ListServiceDependencies: ThrottlingException"}]
    assert out["dependencies"] is None and len(out["operations"]) == 3 and len(out["dependents"]) == 1
    assert kit.leaks(out) == []


def test_names_that_become_equal_after_scrubbing_are_one_map_node():
    """writer·reader 엔드포인트, 서로 다른 pod IP 는 식별자를 지우면 같은 이름이 된다. 지도에 같은 id 의 노드가 둘 생기면 안 된다."""
    data = kit.fixture()
    rows = data["list_service_dependencies"]["ServiceDependencies"]
    reader = json.loads(json.dumps(rows[1]).replace(".cluster-", ".cluster-ro-"))
    other_pod = json.loads(json.dumps(rows[4]).replace(kit.PRIVATE_IP, ".".join(["10", "20", "30", "48"])))
    assert reader != rows[1] and other_pod != rows[4]
    rows.extend([reader, other_pod])
    api, _, _ = kit.make_api(api_mod, application_signals__list_service_dependencies=data["list_service_dependencies"])
    out = api.service("order-api", 60)
    ids = [n["id"] for n in out["map"]["nodes"]]
    assert len(ids) == len(set(ids)) and ids.count("example-mysql.rds") == 1 and ids.count("<ip>:9000") == 1
    pairs = [(e["from"], e["to"]) for e in out["map"]["edges"]]
    assert len(pairs) == len(set(pairs))
    # 합쳐진 간선은 두 엔드포인트의 호출 수·5xx 를 더한 값이다. 의존성 표의 행은 그대로 둘이다
    assert {"from": "order-api", "to": "example-mysql.rds", "calls": 420, "fault": 14} in out["map"]["edges"]
    assert sum(1 for d in out["dependencies"] if d["remote_name"] == "example-mysql.rds") == 2
    assert kit.leaks(out) == []


def test_unknown_or_out_of_scope_service_is_none():
    api, _, _ = kit.make_api(api_mod)
    assert api.service("nope", 60) is None
    assert api.service("coredns", 60) is None          # 이 클러스터에 있지만 계측되지 않음
    assert api.service("bad name!", 60) is None
    # 목록 파일에 있는 서비스는 아직 보고하지 않아도 열 수 있다 (빈 화면)
    assert api.resolve("inventory-service") == {"service": "inventory-service", "environment": kit.ENV,
                                                "target_id": "svc-inventory-service", "investigable": True}
    assert api.resolve("legacy-batch")["environment"] == "eks:example-eks/batch"


# ───────────────────────────── route 4: SLO ─────────────────────────────

def test_slos_shape_and_scope():
    api, _, fakes = kit.make_api(api_mod)
    out = api.slos()
    assert out["state"] == "ok" and out["errors"] == []
    assert [s["name"] for s in out["slos"]] == ["example-order-api-availability", "example-order-api-latency",
                                                "example-payment-service-latency"]       # 다른 클러스터의 SLO 는 없다
    latency = out["slos"][1]
    assert latency == {"name": "example-order-api-latency", "service": "order-api", "operation": "POST /orders",
                       "kind": "latency", "threshold": 1000, "unit": "ms", "goal_pct": 99.0, "interval": "rolling 1d",
                       "attainment_pct": 99.6, "status": "OK", "budget_remaining_pct": 61.0}
    availability = out["slos"][0]
    assert (availability["kind"], availability["unit"], availability["status"]) == ("availability", "%", "BREACHED")
    assert availability["budget_remaining_pct"] == -175.0
    # 예산 보고서가 없는 SLO: 상태·달성률을 지어내지 않는다
    missing = out["slos"][2]
    assert missing["status"] is None and missing["attainment_pct"] is None and missing["budget_remaining_pct"] is None
    ids = fakes["application_signals"].calls[-1][1]["SloIds"]
    assert len(ids) == 3 and not any("other-cluster" in i for i in ids)
    assert kit.leaks(out) == []                     # ARN 은 이름만 남는다


def test_slos_none_and_budget_failure():
    api, _, _ = kit.make_api(api_mod, application_signals__list_service_level_objectives={"SloSummaries": []})
    assert api.slos() == {"state": "none", "slos": [], "errors": []}
    api, _, _ = kit.make_api(api_mod, application_signals__batch_get_service_level_objective_budget_report=kit.client_error(
        "BatchGetServiceLevelObjectiveBudgetReport"))
    out = api.slos()
    assert out["errors"] == [{"scope": "slo_budget", "error": "BatchGetServiceLevelObjectiveBudgetReport: AccessDeniedException"}]
    assert len(out["slos"]) == 3 and all(s["status"] is None for s in out["slos"])


def test_slo_budget_failure_is_not_cached():
    """예산 보고서 조회가 실패한 SLO 결과는 저장하지 않는다: "다시 시도"가 20초를 기다리지 않고 곧바로 조회한다."""
    budget = "batch_get_service_level_objective_budget_report"
    api, _, fakes = kit.make_api(api_mod, **{"application_signals__" + budget: kit.client_error(
        "BatchGetServiceLevelObjectiveBudgetReport", "ThrottlingException")})
    assert api.slos()["errors"] and api.slos()["errors"]
    assert fakes["application_signals"].names().count(budget) == 2
    # 성공한 결과는 저장한다
    api, _, fakes = kit.make_api(api_mod)
    api.slos()
    api.slos()
    assert fakes["application_signals"].names().count(budget) == 1


# ───────────────────────────── route 5: traces ─────────────────────────────

@pytest.mark.parametrize("kind, expression", [
    ("all", 'service("order-api") AND annotation[aws.local.environment] = "eks:example-eks/shop"'),
    ("fault", 'service("order-api") { fault } AND annotation[aws.local.environment] = "eks:example-eks/shop"'),
    ("error", 'service("order-api") { error } AND annotation[aws.local.environment] = "eks:example-eks/shop"'),
    ("slow", 'service("order-api") { responsetime >= 1 } AND annotation[aws.local.environment] = "eks:example-eks/shop"'),
])
def test_trace_filter_is_built_server_side(kind, expression):
    api, _, fakes = kit.make_api(api_mod)
    api.traces("order-api", 30, kind)
    calls = [kwargs for _, kwargs in fakes["xray"].calls]
    # 서버가 만든 식 뒤에 제어 요청 제외 조건이 붙는다 (test_appsignals_control.py)
    sent = " AND ".join([expression, *api_mod.control_filter_clauses(("/chaos",))])
    assert api_mod.AppSignalsApi.filter_expression("order-api", kit.ENV, kind) == expression
    assert {c["FilterExpression"] for c in calls} == {sent} and all(c["Sampling"] is False for c in calls)
    # 15분 조각 두 개, 최근 조각부터. 합치면 요청한 30분
    assert [(c["EndTime"] - c["StartTime"]).total_seconds() for c in calls] == [900, 900]
    assert calls[0]["StartTime"] == calls[1]["EndTime"] and calls[0]["EndTime"].timestamp() == kit.NOW
    assert calls[1]["StartTime"].timestamp() == kit.NOW - 30 * 60


def test_filter_expression_refuses_unvalidated_values():
    for service, environment, kind in (('a") OR service("b', kit.ENV, "all"), ("order-api", 'x" OR 1=1', "all"),
                                       ("order-api", kit.ENV, "http.url CONTAINS x")):
        with pytest.raises(ValueError):
            api_mod.AppSignalsApi.filter_expression(service, environment, kind)


def test_traces_shape_order_and_counts():
    api, _, _ = kit.make_api(api_mod)
    out = api.traces("order-api", 30, "all")
    assert out["service"] == "order-api" and out["filter"] == "all" and out["sampled"] is True
    assert out["window"] == {"start": "2026-11-18T01:30:05Z", "end": "2026-11-18T02:00:05Z", "minutes": 30}
    # 두 조각이 같은 트레이스를 돌려줘도 한 번만 센다
    assert out["counts"] == {"scanned": 5, "fault": 2, "error": 1} and out["scan_complete"] is True
    assert out["scanned_from"] == out["window"]["start"]
    # fault → error → 긴 순서. 형식이 다른 id 는 목록에 넣지 않는다
    assert [t["trace_id"][-4:] for t in out["traces"]] == ["4567", "2222", "aaaa", "bbbb"]
    first = out["traces"][0]
    assert first["start_time"] == "2026-11-18T01:53:25Z" and first["duration_ms"] == 5012
    assert first["http"] == {"method": "POST", "status": 502, "path": "/orders"}    # 호스트·쿼리는 뺀다
    assert first["fault"] is True and first["error"] is False
    assert first["root_cause"] == {"kind": "fault", "service": "payment-service",
                                   "path": "order-api > payment-service > mssql",
                                   "exception": "RequestError: Timeout: Request failed to complete in 5000ms "
                                                "(example-sqlserver.rds from <ip>)"}
    assert out["traces"][1]["root_cause"] == {"kind": "error", "service": "order-api", "path": "order-api",
                                              "exception": "NotFound: sku missing"}
    assert out["traces"][2]["root_cause"] == {"kind": "slow", "service": "inventory-service",
                                              "path": "order-api > inventory-service", "exception": None}
    assert out["traces"][3]["root_cause"] is None
    assert kit.leaks(out) == []


def test_traces_scan_is_bounded_and_newest_slices_come_first():
    def page(**kwargs):
        index = int(kwargs.get("NextToken", "0"))
        rows = [{"Id": f"1-691bd0a4-{index:04d}{i:020d}", "Duration": 1.0 + i, "HasFault": False, "HasError": False}
                for i in range(30)]
        return {"TraceSummaries": rows, "NextToken": str(index + 1)}       # 끝나지 않는 조각
    api, _, fakes = kit.make_api(api_mod, xray__get_trace_summaries=page)
    out = api.traces("order-api", 180, "slow")
    calls = [kwargs for _, kwargs in fakes["xray"].calls]
    assert len(calls) == api_mod.TRACE_CALLS == 30 and out["scan_complete"] is False
    # 상한에 닿기 전까지 훑은 것은 가장 최근 조각이다 → 빠지는 쪽은 오래된 쪽
    assert {c["EndTime"].timestamp() for c in calls} == {kit.NOW}
    assert out["scanned_from"] == "2026-11-18T01:45:05Z" and out["window"]["start"] == "2026-11-17T23:00:05Z"
    assert out["counts"]["scanned"] == 900 and len(out["traces"]) == 50
    assert out["traces"][0]["duration_ms"] == 30000


def test_empty_pages_with_next_token_do_not_end_the_scan_early():
    """X-Ray 는 결과가 없어도 빈 페이지와 NextToken 을 돌려준다 (실측: 트레이스 0건, 180분 → 4쪽)."""
    seen = []

    def page(**kwargs):
        seen.append(kwargs.get("NextToken"))
        if kwargs.get("NextToken") is None:
            return {"TraceSummaries": [], "NextToken": "more"}
        return {"TraceSummaries": []}
    api, _, fakes = kit.make_api(api_mod, xray__get_trace_summaries=page)
    out = api.traces("order-api", 180, "all")
    assert out["scan_complete"] is True and out["counts"]["scanned"] == 0 and out["traces"] == []
    # 15분 조각 12개 × 2쪽
    assert len(fakes["xray"].calls) == 24 and seen == [None, "more"] * 12
    assert out["scanned_from"] == out["window"]["start"]


def test_trace_scan_stops_at_the_summary_limit():
    def page(**kwargs):
        index = int(kwargs.get("NextToken", "0"))
        start = int(kwargs["StartTime"].timestamp())
        rows = [{"Id": f"1-{start % 0xffffffff:08x}-{index:04d}{i:020d}", "Duration": 0.1} for i in range(400)]
        return {"TraceSummaries": rows, "NextToken": str(index + 1)}
    api, _, fakes = kit.make_api(api_mod, xray__get_trace_summaries=page)
    out = api.traces("order-api", 60, "all")
    assert len(fakes["xray"].calls) == 3 and out["counts"]["scanned"] == 1200 and out["scan_complete"] is False


# ───────────────────────────── route 6: trace ─────────────────────────────

def test_trace_detail_builds_span_tree():
    api, _, fakes = kit.make_api(api_mod)
    out = api.trace(kit.TRACE_ID)
    assert fakes["xray"].calls == [("batch_get_traces", {"TraceIds": [kit.TRACE_ID]})]
    assert out["trace_id"] == kit.TRACE_ID and out["duration_ms"] == 5012 and out["truncated"] is False
    spans = {s["id"]: s for s in out["spans"]}
    assert [s["id"] for s in out["spans"]] == [f"s{i}" for i in range(1, 9)]
    assert spans["s1"] == {"id": "s1", "parent": None, "depth": 0, "service": "order-api", "name": "POST /orders",
                           "kind": "server", "start_offset_ms": 0, "duration_ms": 5012, "fault": True, "error": False,
                           "http_status": 502, "sql": None, "exception": None}
    by_name = {s["name"]: s for s in out["spans"]}
    client = by_name["payment-service:8080"]
    assert (client["kind"], client["parent"], client["depth"], client["http_status"], client["fault"]) == \
        ("client", "s1", 1, 500, True)
    # 하위 서비스의 구간은 그것을 부른 client 구간 아래에 온다
    server = by_name["POST /payments"]
    assert (server["service"], server["kind"], server["parent"], server["depth"]) == \
        ("payment-service", "server", client["id"], 2)
    db = by_name["example-sqlserver.rds"]
    assert (db["kind"], db["service"], db["parent"], db["depth"]) == ("db", "payment-service", server["id"], 3)
    assert db["start_offset_ms"] == 36 and db["duration_ms"] == 4969
    assert db["sql"] == "UPDATE accounts SET balance = balance + @amount WHERE id = @id"
    assert db["exception"].startswith("RequestError: Timeout: Request failed to complete in 5000ms")
    assert by_name["example-mysql.rds"]["kind"] == "db" and by_name["SQS"]["kind"] == "aws"
    assert by_name["render-response"]["kind"] == "local" and by_name["inventory-service:8080"]["kind"] == "client"
    # 접속 문자열·DB 사용자·클라이언트 IP·계정은 어디에도 없다
    text = json.dumps(out, ensure_ascii=False)
    assert "shop_app" not in text and "payments_app" not in text and "mysql://" not in text
    assert kit.leaks(out) == []


def test_trace_of_another_cluster_or_uninstrumented_workload_is_not_returned():
    data = kit.fixture()
    for change in ({"aws.local.environment": "eks:other-eks/shop"}, {}, {"aws.local.environment": "eks:example-eks-2/shop"}):
        documents = json.loads(json.dumps(data["trace_documents"]))
        for document in documents:
            document["annotations"] = dict(change)
        api, _, _ = kit.make_api(api_mod, xray__batch_get_traces=kit.trace_response(data, documents=documents))
        assert api.trace(kit.TRACE_ID) is None
    # 없는 id
    api, _, _ = kit.make_api(api_mod, xray__batch_get_traces={"Traces": [], "UnprocessedTraceIds": [kit.TRACE_ID]})
    assert api.trace(kit.TRACE_ID) is None
    # 형식이 다른 id 는 AWS 를 부르지 않는다
    api, _, fakes = kit.make_api(api_mod)
    assert api.trace("1-zz") is None and fakes["xray"].calls == []


def test_trace_spans_are_capped_and_long_text_is_cut():
    root = {"id": "r" + "0" * 15, "name": "order-api", "start_time": 1.0, "end_time": 2.0,
            "annotations": {"aws.local.environment": kit.ENV},
            "subsegments": [{"id": f"c{i:015d}", "name": f"step-{i}", "start_time": 1.0 + i / 1000, "end_time": 1.5,
                             "sql": {"sanitized_query": "SELECT " + "x" * 500},
                             "cause": {"exceptions": [{"type": "E", "message": "m" * 500}]}} for i in range(450)]}
    api, _, _ = kit.make_api(api_mod, xray__batch_get_traces=kit.trace_response(kit.fixture(), documents=[root]))
    out = api.trace(kit.TRACE_ID)
    assert len(out["spans"]) == 400 and out["truncated"] is True
    assert len(out["spans"][1]["sql"]) == 301 and len(out["spans"][1]["exception"]) == 301   # 300자 + …


def test_trace_continued_on_another_page_is_marked_truncated():
    """BatchGetTraces 가 NextToken 을 주면 구간이 더 있다. 다음 쪽을 받지 않으므로 전부인 것처럼 보여 주지 않는다."""
    data = kit.fixture()
    api, _, fakes = kit.make_api(api_mod, xray__batch_get_traces={**kit.trace_response(data), "NextToken": "more"})
    out = api.trace(kit.TRACE_ID)
    assert out["truncated"] is True and len(out["spans"]) == 8
    assert fakes["xray"].names() == ["batch_get_traces"]
    api, _, _ = kit.make_api(api_mod, xray__batch_get_traces={**kit.trace_response(data), "NextToken": ""})
    assert api.trace(kit.TRACE_ID)["truncated"] is False


# ───────────────────────────── scrub ─────────────────────────────

def test_leak_scanner_itself():
    # 13자리 epoch(ms) 값과 트레이스 id 는 통과, 계정 ID 는 맨 값이든 문장 안이든 걸린다
    assert kit.leaks({"points": [[1763427600000, 201.2]], "trace_id": "1-691bd0a4-012345678901234567890123"}) == []
    assert kit.leaks({"trace_id": "1-691bd0a4-111122224444555566667777"}) == []
    assert "account_pattern" in kit.leaks({"x": kit.OTHER_ACCOUNT})
    assert "account_literal" in kit.leaks({"x": kit.ACCOUNT})
    assert "account_literal" in kit.leaks(f"id{kit.ACCOUNT}x")
    assert kit.leaks("arn:partition") == ["arn"] and kit.leaks("sqs.us-east-1.amazonaws.com") == ["aws_host"]
    assert kit.leaks(kit.PRIVATE_IP + ":8080") == ["private_ip"] and kit.leaks("8.8.8.8 and 110.20.30.47") == []


def test_scrub_rules():
    scrub = lambda text, account=kit.ACCOUNT: api_mod.scrub_text(text, account)  # noqa: E731
    arn = f"{kit.ARN_PREFIX}:iam::{kit.ACCOUNT}:role/example-console-web"
    assert scrub(f"denied for {arn}.") == "denied for example-console-web."
    assert scrub(f"{kit.ARN_PREFIX}:sts::{kit.ACCOUNT}:assumed-role/example/i-0abc") == "i-0abc"
    assert scrub(f"account {kit.ACCOUNT}") == "account <account>"
    assert scrub(f"owner {kit.OTHER_ACCOUNT} here", "") == "owner <account> here"   # 설정에 없는 다른 계정도
    assert scrub("example-mysql" + kit.RDS_SUFFIX + ":3306") == "example-mysql.rds:3306"
    assert scrub("clustercfg.example-valkey" + kit.CACHE_SUFFIX) == "example-valkey.cache"
    assert scrub("example-valkey-001" + kit.CACHE_SUFFIX) == "example-valkey-001.cache"
    assert scrub("sqs." + kit.REGION + ".amazonaws" + ".com") == "sqs.aws"
    assert scrub(f"pod {kit.PRIVATE_IP}:8080") == "pod <ip>:8080"
    assert scrub(" ".join(kit.MORE_PRIVATE + kit.NOT_PRIVATE)) == " ".join(["<ip>", "<ip>"] + kit.NOT_PRIVATE)
    # 건드리지 않는 것: 트레이스 id, 13자리 epoch, 더 긴 토큰 안의 12자리, 소수
    for keep in (kit.TRACE_ID, "1-691bd0a4-111122223333444455556666", "at 1763427600000", "id-123456789012-x",
                 "abc123456789012", "0.123456789012345", "POST /orders"):
        assert scrub(keep, "") == keep, keep
    # 중첩 구조: 문자열 값만, 숫자·키는 그대로
    value = {"a": [{"host": "db" + kit.RDS_SUFFIX, "n": 111122223333, "t": 1763427600000}], kit.ACCOUNT: None}
    assert api_mod.scrub(value, kit.ACCOUNT) == {"a": [{"host": "db.rds", "n": 111122223333, "t": 1763427600000}],
                                                kit.ACCOUNT: None}


def test_empty_account_id_leaves_strings_unchanged():
    # 빈 문자열을 str.replace 에 넘기면 글자 사이마다 <account> 가 끼어든다
    assert api_mod.scrub_text("order-api", "") == "order-api"
    assert api_mod.scrub({"service": "order-api", "note": "수집 없음"}, "") == {"service": "order-api", "note": "수집 없음"}
    api, session, _ = kit.make_api(api_mod, account="")
    session.clients["sts"] = kit.FakeClient("sts", get_caller_identity=kit.client_error("GetCallerIdentity"))
    out = api.overview(60, True)
    assert out["services"][0]["service"] == "order-api" and "<account>" not in json.dumps(out)


def test_local_mode_reads_account_id_once_from_sts():
    api, session, _ = kit.make_api(api_mod, account="")
    sts = kit.FakeClient("sts", get_caller_identity={"Account": kit.ACCOUNT})
    session.clients["sts"] = sts
    out = api.slos()
    api.overview(60, True)
    assert sts.names() == ["get_caller_identity"] and api.account_id == kit.ACCOUNT
    assert kit.leaks(out) == []


def test_every_response_is_free_of_identifiers():
    """§5.2 의 응답 6종 전체를 검사한다. 입력에는 계정 ID·ARN·RDS/ElastiCache 호스트·사설 IP 가 들어 있다."""
    raw = json.dumps(kit.fixture())
    assert set(kit.leaks(raw)) == {"account_literal", "account_pattern", "arn", "aws_host", "private_ip"}
    api, _, _ = kit.make_api(api_mod)
    responses = {
        "overview": api.overview(60, True), "service": api.service("order-api", 60),
        "health": api.health("order-api", load_checks, agent_api.judge), "slos": api.slos(),
        "traces": api.traces("order-api", 30, "all"), "trace": api.trace(kit.TRACE_ID)}
    for name, response in responses.items():
        assert response is not None and kit.leaks(response) == [], name
        json.dumps(response)                         # 직렬화할 수 있다 (datetime 등이 섞이지 않음)
    # 숫자(epoch ms)와 트레이스 id 는 그대로다
    assert responses["trace"]["trace_id"] == kit.TRACE_ID
    assert isinstance(responses["overview"]["services"][0]["series"]["requests"][0][0], int)


# ───────────────────────────── route 3: health ─────────────────────────────

def _series_api(series: dict, **kwargs):
    """점검 id → [(지금으로부터 몇 분 전, 값)]."""
    by_metric = {(c["metric"], c["stat"]): series.get(c["id"]) for c in APP_CHECKS}
    return kit.make_api(api_mod, cloudwatch__get_metric_data=kit.metric_data(
        lambda dims, metric, stat: by_metric.get((metric, stat))), **kwargs)


def test_health_rows_signal_and_scope():
    api, _, fakes = _series_api({"HC-APP-FAULT-RATE": [(45, 0.0), (2, 0.28), (1, 0.31)],
                                 "HC-APP-FAULT": [(30, 0.0), (1, 31.0)],
                                 "HC-APP-LATENCY-P99": [(40, 200.0), (1, 5010.0)],
                                 "HC-APP-REQUESTS": [(40, 100.0), (1, 100.0)]})
    out = api.health("order-api", load_checks, agent_api.judge)
    assert (out["service"], out["target_id"]) == ("order-api", "svc-order-api")
    assert out["observed_at"] == "2026-11-18T02:00:05Z" and out["since"] == "2026-11-18T01:45:05Z"
    rows = {r["id"]: r for r in out["checks"]}
    assert list(rows) == [c["id"] for c in APP_CHECKS]
    rate = rows["HC-APP-FAULT-RATE"]
    assert set(rate) == {"id", "title", "unit", "kind", "rule", "threshold", "status", "value", "baseline_1h", "peak",
                         "note", "points"}
    assert (rate["status"], rate["value"], rate["baseline_1h"], rate["peak"], rate["threshold"]) == \
        ("ABNORMAL", 0.31, 0.0, 0.31, 0.05)
    # rule 은 DB 대상의 실시간 상태와 같은 표기, note 는 판정 함수(agent_api.judge)의 문장 그대로
    assert rate["rule"] == "≥ 0.05" and rate["note"] == "임계 >= 0.05" and rate["kind"] == "cloudwatch"
    assert rate["points"] == [[int(kit.NOW - 120) * 1000, 0.28], [int(kit.NOW - 60) * 1000, 0.31]]
    # 수집되지 않은 점검은 UNKNOWN 이고 값은 null (0 이 아니다)
    assert (rows["HC-APP-ERROR"]["status"], rows["HC-APP-ERROR"]["value"]) == ("UNKNOWN", None)
    assert rows["HC-APP-ERROR"]["note"].startswith("no_data")
    assert out["counts"] == {"ABNORMAL": 3, "OK": 1, "UNKNOWN": 2} and out["signal"] is True
    # 한 번의 GetMetricData, 차원은 이 서비스·이 environment
    assert fakes["cloudwatch"].names() == ["get_metric_data"]
    for query in fakes["cloudwatch"].calls[0][1]["MetricDataQueries"]:
        assert {d["Name"]: d["Value"] for d in query["MetricStat"]["Metric"]["Dimensions"]} == \
            {"Environment": kit.ENV, "Service": "order-api"}


def test_health_signal_only_from_the_three_detectors():
    # 요청 수 급증(ratio)만 ABNORMAL 이면 signal 은 false
    api, _, _ = _series_api({"HC-APP-REQUESTS": [(30, 100.0), (1, 900.0)], "HC-APP-LATENCY-P99": [(30, 200.0), (1, 210.0)]})
    out = api.health("order-api", load_checks, agent_api.judge)
    rows = {r["id"]: r["status"] for r in out["checks"]}
    assert rows["HC-APP-REQUESTS"] == "ABNORMAL" and rows["HC-APP-LATENCY-P99"] == "OK" and out["signal"] is False


def test_health_peak_window_is_the_last_15_minutes():
    # 20분 전에 p99 가 높았고 지금은 정상: 최근 15분 밖이므로 OK
    api, _, _ = _series_api({"HC-APP-LATENCY-P99": [(50, 200.0), (20, 5000.0), (1, 210.0)]})
    out = api.health("order-api", load_checks, agent_api.judge)
    row = out["checks"][1]
    assert out["since"] == "2026-11-18T01:45:05Z" and (row["status"], row["peak"]) == ("OK", 210.0)
    # 10분 전에 높았으면 지금 값이 정상이어도 ABNORMAL 이고, 사유에 최악값과 현재값이 함께 적힌다
    api, _, _ = _series_api({"HC-APP-LATENCY-P99": [(50, 200.0), (10, 5000.0), (1, 210.0)]})
    out = api.health("order-api", load_checks, agent_api.judge)
    row = out["checks"][1]
    assert (row["status"], row["peak"], row["value"]) == ("ABNORMAL", 5000.0, 210.0)
    assert row["note"].startswith("최근 15m 최악 5000") and "현재 210" in row["note"] and out["signal"] is True


def test_health_query_failure_is_unknown_not_ok():
    api, _, _ = kit.make_api(api_mod, cloudwatch__get_metric_data=kit.client_error("GetMetricData"))
    out = api.health("order-api", load_checks, agent_api.judge)
    assert out["counts"] == {"ABNORMAL": 0, "OK": 0, "UNKNOWN": 6} and out["signal"] is False
    assert {r["note"] for r in out["checks"]} == {"query_error: GetMetricData: AccessDeniedException"}
    assert kit.leaks(out) == []


def test_health_without_application_checks_is_empty():
    # 워크플로가 애플리케이션 점검을 아직 갖지 않은 배포
    api, _, fakes = kit.make_api(api_mod)
    out = api.health("order-api", lambda: {"postgresql": []}, agent_api.judge)
    assert out["checks"] == [] and out["signal"] is False and fakes["cloudwatch"].calls == []


def test_health_uses_workflow_checks_when_present():
    """워크플로 checks.py 에 application 목록이 있으면 그 정의를 그대로 판정할 수 있어야 한다 (id·차원 계약)."""
    checks = agent_api._load_checks().get("application")
    if not checks:
        pytest.skip("workflow/src/checks.py 에 application 점검이 아직 없다")
    api, _, fakes = kit.make_api(api_mod)
    out = api.health("order-api", agent_api._load_checks, agent_api.judge)
    assert [r["id"] for r in out["checks"]] == [c["id"] for c in checks]
    assert set(api_mod.SIGNAL_CHECKS) <= {c["id"] for c in checks}
    assert all("check_error" not in r["note"] for r in out["checks"])
    assert len(fakes["cloudwatch"].calls[0][1]["MetricDataQueries"]) == len(checks)


_RUN_CLOUDWATCH = r"""
import json, sys
from datetime import datetime, timezone
sys.path.insert(0, sys.argv[1])
import healthcheck

case = json.loads(sys.stdin.read())
NOW = datetime.fromtimestamp(case["now"], timezone.utc)

class Fixed(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW

healthcheck.datetime = Fixed
out = {}
for check in case["checks"]:
    for key in ("abnormal", "ratio"):
        if check.get(key):
            check[key] = tuple(check[key])
    points = [(datetime.fromtimestamp(ts, timezone.utc), v) for ts, v in case["series"].get(check["id"], [])]
    healthcheck._cw_series = lambda c, ctx, start, end, period, points=points: points if period == 60 else []
    row = healthcheck._run_cloudwatch(check, {"SVC": "order-api", "ENV": "eks:example-eks/shop"})
    out[check["id"]] = {k: row.get(k) for k in ("status", "value", "baseline_1h", "peak", "note")}
print(json.dumps(out))
"""


def test_health_evaluation_equals_workflow_run_cloudwatch(tmp_path):
    """같은 시계열에 대해 워크플로의 healthcheck._run_cloudwatch (창 없음 = 최근 15분) 와 같은 판정을 낸다.
    워크플로 모듈은 이름이 겹치지 않게 별도 프로세스에서 불러온다."""
    series = {
        "HC-APP-REQUESTS": [(60, 100.0), (30, 110.0), (10, 100.0), (1, 700.0)],        # ratio 로 ABNORMAL
        "HC-APP-LATENCY-P99": [(60, 200.0), (12, 4000.0), (1, 220.0)],                 # 최근 15분 최악값으로 ABNORMAL
        "HC-APP-LATENCY-AVG": [(60, 40.0), (30, 42.0), (1, 45.0)],                     # OK
        "HC-APP-FAULT-RATE": [(60, 0.0), (1, 0.31)],                                   # 절대 임계
        "HC-APP-FAULT": [(60, 0.0), (20, 9.0), (11, 0.0)],                             # 10분 넘게 값 없음 → stale
        # HC-APP-ERROR: 데이터 없음
    }
    absolute = {cid: [(kit.NOW - 60 * ago, value) for ago, value in rows] for cid, rows in series.items()}
    script = tmp_path / "run_cloudwatch.py"
    script.write_text(_RUN_CLOUDWATCH)
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env.update(AWS_DEFAULT_REGION="us-east-1", AWS_EC2_METADATA_DISABLED="true",
               AWS_ACCESS_KEY_ID=FAKE_AWS_KEY_ID, AWS_SECRET_ACCESS_KEY=FAKE_AWS_SIGNING_VALUE)
    done = _run([sys.executable, str(script), str(CONSOLE.parent / "workflow" / "src")],
                input=json.dumps({"now": kit.NOW, "checks": APP_CHECKS, "series": absolute}),
                capture_output=True, text=True, env=env, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
    expected = json.loads(done.stdout)
    api, _, _ = _series_api(series)
    out = api.health("order-api", load_checks, agent_api.judge)
    got = {r["id"]: {k: r[k] for k in ("status", "value", "baseline_1h", "peak", "note")} for r in out["checks"]}
    for cid, row in expected.items():
        if row["status"] == "UNKNOWN":       # 워크플로는 UNKNOWN 일 때 기준선·최악값 키를 두지 않는다
            assert (got[cid]["status"], got[cid]["value"], got[cid]["note"]) == (row["status"], row["value"], row["note"]), cid
        else:
            assert got[cid] == row, cid
    assert {cid: row["status"] for cid, row in expected.items()} == {
        "HC-APP-REQUESTS": "ABNORMAL", "HC-APP-LATENCY-P99": "ABNORMAL", "HC-APP-LATENCY-AVG": "OK",
        "HC-APP-FAULT-RATE": "ABNORMAL", "HC-APP-FAULT": "UNKNOWN", "HC-APP-ERROR": "UNKNOWN"}


def test_rule_text():
    assert api_mod.rule_text(APP_CHECKS[3]) == "≥ 0.05"
    assert api_mod.rule_text(APP_CHECKS[1]) == "≥ 1,000 또는 직전 1시간 평균의 3배 이상 (현재값 ≥ 300)"
    assert api_mod.rule_text({"id": "X"}) == "-"


def test_timestamps_are_utc():
    assert api_mod._iso(datetime.fromtimestamp(kit.NOW, timezone.utc)) == "2026-11-18T02:00:05Z"


# ───────────────────────────── AWS 요청 형식 ─────────────────────────────

def test_every_aws_request_is_valid_for_the_real_service_models():
    """가짜 클라이언트가 받은 요청을 botocore 의 실제 서비스 모델로 검증한다 (인자 이름·형식 오타를 잡는다).
    쓰는 연산은 콘솔 역할에 허용한 읽기 연산과 정확히 같아야 한다."""
    import botocore.session
    from botocore import xform_name
    from botocore.exceptions import UnknownServiceError
    from botocore.validate import validate_parameters

    api, _, fakes = kit.make_api(api_mod)
    api.overview(180, True)
    api.service("order-api", 15)
    api.health("order-api", load_checks, agent_api.judge)
    api.slos()
    for kind in api_mod.TRACE_FILTERS:
        api.traces("order-api", 60, kind)
    api.trace(kit.TRACE_ID)
    session = botocore.session.get_session()
    used = set()
    for key, service in (("application_signals", "application-signals"), ("cloudwatch", "cloudwatch"), ("xray", "xray")):
        try:
            model = session.get_service_model(service)
        except UnknownServiceError:
            pytest.skip(f"이 botocore 에는 {service} 모델이 없다")
        operations = {xform_name(name): name for name in model.operation_names}
        assert fakes[key].calls, service
        for method, kwargs in fakes[key].calls:
            validate_parameters(kwargs, model.operation_model(operations[method]).input_shape)
            used.add(f"{service}:{operations[method]}")
    assert used == {
        "application-signals:ListServices", "application-signals:ListServiceOperations",
        "application-signals:ListServiceDependencies", "application-signals:ListServiceDependents",
        "application-signals:ListServiceLevelObjectives", "application-signals:BatchGetServiceLevelObjectiveBudgetReport",
        "cloudwatch:GetMetricData", "xray:GetTraceSummaries", "xray:BatchGetTraces"}
