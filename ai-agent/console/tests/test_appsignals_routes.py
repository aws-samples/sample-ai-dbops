"""
/api/appsignals/* 경로(appsignals_routes.py + server.py 연결) 오프라인 시험. 실제 HTTP 서버(127.0.0.1 임의 포트)에 요청한다.
AWS·Cognito 호출 없음: boto3 세션, 토큰 엔드포인트는 가짜 객체.

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q tests/test_appsignals_routes.py
"""

import http.client
import json
import sys
import threading
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock

import pytest

CONSOLE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CONSOLE))
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures_appsignals"))

import agent_api  # noqa: E402
import server  # noqa: E402
import appsig_kit as kit  # noqa: E402
import test_web_mode as wm  # noqa: E402  (로그인 흐름·가짜 Cognito 재사용)

routes = kit.load_module("appsignals_routes_under_test", "appsignals_routes.py")
api_mod = kit.load_module("appsignals_api_for_routes", "appsignals_api.py")

INC = "INC-20261118T015700Z-1a2b3c4d"
SYMPTOM = "주문 API(order-api)에서 오류와 응답 지연이 늘었습니다"
APP_CHECKS = [{"id": "HC-APP-FAULT-RATE", "title": "5xx 장애 비율", "unit": "ratio", "kind": "cloudwatch",
               "namespace": "ApplicationSignals", "metric": "Fault", "stat": "Average",
               "dims": {"Environment": "{ENV}", "Service": "{SVC}"}, "abnormal": (">=", 0.05)}]


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(int(epoch), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_backend(outcome=None):
    """실제 Backend.start_app 을 쓴다 (StartExecution 입력을 그대로 확인하려고). AWS 클라이언트만 가짜."""
    be = server.Backend.__new__(server.Backend)
    be.state_machine = "example-incident-state-machine"
    be.me = {"Account": kit.ACCOUNT, "Arn": "local-operator"}
    be.app_services_path = kit.HERE / "app_services.json"
    be.sfn = Mock()
    be.sfn.start_execution.return_value = {"executionArn": "example-execution"}
    be._wait_incident = Mock(return_value=outcome or {"incident_id": INC, "outcome": "STARTED"})
    return be


def start(monkeypatch, *, api=None, be=None, web=None, load_checks=None):
    """server 전역을 시험용으로 바꾸고 서버를 띄운다. main() 이 하는 일을 대신한다."""
    monkeypatch.setattr(server, "WEB", web)
    monkeypatch.setattr(server, "BE", be)
    monkeypatch.setattr(server, "MODULES", None)
    monkeypatch.setattr(server, "APPROUTES", routes)
    monkeypatch.setattr(server, "APPSIG", api)
    monkeypatch.setattr(agent_api, "_load_checks", load_checks or (lambda: {"application": APP_CHECKS}))
    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    srv.daemon_threads = True
    # 기본 poll 간격(0.5초)이면 시험마다 종료에 0.5초가 든다
    threading.Thread(target=lambda: srv.serve_forever(poll_interval=0.02), daemon=True).start()
    return srv


@pytest.fixture
def local(monkeypatch):
    """로컬 모드 서버. env['start'](api=…, be=…) 로 띄우고 env['get'] / env['post'] 로 요청한다."""
    servers, env = [], {}

    def begin(**kwargs):
        if "api" not in kwargs:
            kwargs["api"], env["session"], env["fakes"] = kit.make_api(api_mod)
        srv = start(monkeypatch, **kwargs)
        servers.append(srv)
        env["port"] = srv.server_address[1]
        return env

    def call(method, path, body=None, raw=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", env["port"], timeout=10)
        send = {"Host": f"127.0.0.1:{env['port']}", "X-Console-Token": server.TOKEN, **(headers or {})}
        data = raw
        if body is not None:
            data = json.dumps(body).encode()
        if data is not None:
            send.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=data, headers=send)
        response = conn.getresponse()
        payload = response.read()
        conn.close()
        return response.status, json.loads(payload) if payload else None

    env.update(start=begin, get=lambda path, **kw: call("GET", path, **kw),
               post=lambda path, body=None, **kw: call("POST", path, body=body if body is not None or kw.get("raw") else {}, **kw))
    yield env
    for srv in servers:
        srv.shutdown()
        srv.server_close()


# ───────────────────────────── AI 스택 없이 동작 ─────────────────────────────

def test_read_routes_answer_while_agent_backend_is_absent(local):
    env = local["start"](be=None)
    status, body = env["get"]("/api/appsignals/overview")
    assert status == 200 and body["state"] == "ok" and body["investigate_ready"] is False
    assert [s["service"] for s in body["services"]] == ["order-api", "payment-service", "legacy-batch"]
    assert env["get"]("/api/appsignals/services/order-api")[0] == 200
    status, body = env["get"]("/api/appsignals/services/order-api/health")
    assert status == 200 and [c["id"] for c in body["checks"]] == ["HC-APP-FAULT-RATE"]
    assert env["get"]("/api/appsignals/slos")[1]["state"] == "ok"
    assert env["get"]("/api/appsignals/traces?service=order-api")[1]["filter"] == "all"
    assert env["get"](f"/api/appsignals/traces/{kit.TRACE_ID}")[1]["trace_id"] == kit.TRACE_ID
    # 장애 시나리오 경로는 없다
    assert env["get"]("/api/appsignals/scenarios") == (404, {"error": "찾을 수 없습니다", "code": "not_found"})
    for path in ("/api/appsignals/scenarios/start", "/api/appsignals/scenarios/stop"):
        assert env["post"](path, {"id": "AP01", "minutes": 5})[0] == 404
    # 기존 경로는 그대로 503 (에이전트 없음)
    status, body = env["get"]("/api/fleet")
    assert status == 503 and body["code"] == "agent_unavailable"
    # 설정 응답에 화면이 쓰는 값이 있다
    status, body = env["get"]("/api/config")
    assert body["appsignals"] == {"configured": True} and "app_scenarios_enabled" not in body


def test_overview_reports_agent_readiness_and_no_cluster(local):
    env = local["start"](be=make_backend())
    assert env["get"]("/api/appsignals/overview?minutes=15")[1]["investigate_ready"] is True
    api = api_mod.AppSignalsApi(kit.FakeSession(), kit.REGION, "", "", kit.HERE / "app_services.json")
    env = local["start"](api=api, be=make_backend())
    status, body = env["get"]("/api/appsignals/overview")
    assert status == 200 and body["state"] == "no_cluster" and body["investigate_ready"] is False
    assert env["get"]("/api/appsignals/slos")[1]["state"] == "no_cluster"
    assert env["get"]("/api/config")[1]["appsignals"] == {"configured": False}
    # 클러스터가 없으면 서비스·트레이스는 404 (AWS 를 부르지 않는다: FakeSession 이 어떤 클라이언트도 만들지 못한다)
    assert env["get"]("/api/appsignals/services/order-api")[0] == 404
    assert env["get"](f"/api/appsignals/traces/{kit.TRACE_ID}")[0] == 404


# ───────────────────────────── 입력 검증 ─────────────────────────────

@pytest.mark.parametrize("path", [
    "/api/appsignals/overview?minutes=7", "/api/appsignals/overview?minutes=abc", "/api/appsignals/overview?minutes=",
    "/api/appsignals/overview?minutes=60&minutes=15", "/api/appsignals/overview?minutes=-60",
    "/api/appsignals/services/order-api?minutes=1440",
    "/api/appsignals/services/bad%20name", "/api/appsignals/services/" + "a" * 64,
    "/api/appsignals/services/order%2Dapi/health",
    "/api/appsignals/traces", "/api/appsignals/traces?service=", "/api/appsignals/traces?service=order-api&filter=sql",
    "/api/appsignals/traces?service=order-api&filter=fault&filter=error",
    "/api/appsignals/traces?service=order-api&minutes=5",
    "/api/appsignals/traces?service=order-api%22)%20OR%20service(%22x",
    "/api/appsignals/traces/1-zzzzzzzz-0123456789abcdef01234567", "/api/appsignals/traces/1-691bd0a4-0123",
    "/api/appsignals/traces/" + kit.TRACE_ID.upper(),
])
def test_invalid_input_is_400_and_never_reaches_aws(local, path):
    env = local["start"]()
    status, body = env["get"](path)
    assert status == 400 and body["code"] == "bad_request" and set(body) == {"error", "code"}
    for client in env["fakes"].values():
        assert client.calls == []


def test_unknown_things_are_404(local):
    env = local["start"]()
    for path in ("/api/appsignals/services/nope", "/api/appsignals/services/nope/health", "/api/appsignals/nothing",
                 "/api/appsignals/traces?service=nope", "/api/appsignals/services/order-api/extra/x"):
        status, body = env["get"](path)
        assert (status, body["code"]) == (404, "not_found"), path
    assert env["post"]("/api/appsignals/nothing")[0] == 404


def test_trace_of_another_cluster_is_404(local):
    data = kit.fixture()
    documents = data["trace_documents"]
    for document in documents:
        document["annotations"] = {"aws.local.environment": "eks:other-eks/shop"}
    api, _, fakes = kit.make_api(api_mod, xray__batch_get_traces=kit.trace_response(data, documents=documents))
    env = local["start"](api=api)
    status, body = env["get"](f"/api/appsignals/traces/{kit.TRACE_ID}")
    # 없는 id 와 같은 응답: 그 id 가 있다는 것도 알려 주지 않는다
    assert (status, body) == (404, {"error": "찾을 수 없습니다", "code": "not_found"})
    assert fakes["xray"].names() == ["batch_get_traces"]


def test_post_body_rules(local):
    be = make_backend()
    env = local["start"](be=be)
    # 16 KiB 를 넘는 본문
    big = json.dumps({"service": "order-api", "pad": "x" * (16 * 1024)}).encode()
    assert env["post"]("/api/appsignals/investigate", raw=big) == (400, {"error": "요청 본문 형식 오류", "code": "bad_request"})
    # JSON 이 아니거나 객체가 아닌 본문, 다른 Content-Type
    assert env["post"]("/api/appsignals/investigate", raw=b"{not json")[0] == 400
    assert env["post"]("/api/appsignals/investigate", raw=b'["order-api"]')[0] == 400
    assert env["post"]("/api/appsignals/investigate", raw=b'{"service":"order-api"}',
                       headers={"Content-Type": "text/plain"})[0] == 400
    be.sfn.start_execution.assert_not_called()


# ───────────────────────────── AWS 오류·내부 오류 ─────────────────────────────

def test_aws_failure_exposes_only_operation_and_code(local):
    api, _, _ = kit.make_api(api_mod, application_signals__list_services=kit.client_error("ListServices"))
    env = local["start"](api=api)
    status, body = env["get"]("/api/appsignals/overview")
    assert (status, body) == (502, {"error": "ListServices: AccessDeniedException", "code": "aws_error"})
    assert kit.leaks(body) == []


class Exploding:
    """어떤 메서드를 불러도 ARN 이 든 문장으로 실패하는 api."""

    cluster = kit.CLUSTER
    secret = f"User {kit.ARN_PREFIX}:sts::{kit.ACCOUNT}:assumed-role/example-console-web/i-0abc is not authorized"

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        def fail(*args, **kwargs):
            raise RuntimeError(self.secret)
        return fail


@pytest.mark.parametrize("method, path", [
    ("GET", "/api/appsignals/overview"), ("GET", "/api/appsignals/services/order-api"),
    ("GET", "/api/appsignals/services/order-api/health"), ("GET", "/api/appsignals/slos"),
    ("GET", "/api/appsignals/traces?service=order-api"), ("GET", f"/api/appsignals/traces/{kit.TRACE_ID}"),
    ("POST", "/api/appsignals/investigate"),
])
def test_exception_inside_a_handler_is_internal_without_its_text(local, capsys, method, path):
    env = local["start"](api=Exploding(), be=make_backend())
    body = {"service": "order-api"}
    status, payload = env["get"](path) if method == "GET" else env["post"](path, body)
    assert (status, payload) == (500, {"error": "요청을 처리하지 못했습니다", "code": "internal"})
    logged = capsys.readouterr().out
    # 서버 로그에는 예외 종류만
    assert "RuntimeError" in logged and "example-console-web" not in logged and kit.leaks(logged) == []
    # 서버는 계속 응답한다
    assert env["get"]("/api/config")[0] == 200


# ───────────────────────────── 실시간 상태 ─────────────────────────────

def test_health_judges_the_last_15_minutes(local):
    by_ago = {"Fault": [(50, 0.0), (20, 0.4), (1, 0.0)]}
    cw = kit.metric_data(lambda dims, metric, stat: by_ago.get(metric))
    api, _, _ = kit.make_api(api_mod, cloudwatch__get_metric_data=cw)
    env = local["start"](api=api)
    body = env["get"]("/api/appsignals/services/order-api/health")[1]
    # 20분 전의 값은 판정에 들어가지 않는다
    assert body["since"] == iso(kit.NOW - 15 * 60) and body["checks"][0]["status"] == "OK" and body["signal"] is False
    by_ago["Fault"] = [(50, 0.0), (10, 0.4), (1, 0.0)]
    api, _, _ = kit.make_api(api_mod, cloudwatch__get_metric_data=cw)
    env = local["start"](api=api)
    body = env["get"]("/api/appsignals/services/order-api/health")[1]
    assert body["checks"][0]["status"] == "ABNORMAL" and body["signal"] is True


# ───────────────────────────── 조사 시작 ─────────────────────────────

def test_investigate_starts_execution_for_the_service_target(local):
    be = make_backend()
    env = local["start"](be=be)
    status, body = env["post"]("/api/appsignals/investigate", {"service": "order-api", "symptom": SYMPTOM, "incident_time": ""})
    assert status == 202
    assert body == {"incident_id": INC, "outcome": "STARTED", "target_id": "svc-order-api"}
    kwargs = be.sfn.start_execution.call_args.kwargs
    assert kwargs["stateMachineArn"] == "example-incident-state-machine"
    assert kwargs["name"].startswith("svc-order-api-")
    assert json.loads(kwargs["input"]) == {"target_id": "svc-order-api", "symptom": SYMPTOM, "source": "console",
                                           "requested_by": "local-operator"}
    be._wait_incident.assert_called_once_with("example-execution")


def test_investigate_sends_only_the_agreed_keys_whatever_the_body_contains(local):
    be = make_backend()
    env = local["start"](be=be)
    hostile = {"service": "order-api", "symptom": SYMPTOM,
               "lab": {"scenario": "AP01", "case": "mssql-blocking"}, "source": "lab", "target_id": "example-postgresql-cluster",
               "requested_by": "someone-else", "scenario_id": "AP01", "meta": {"lab": {"scenario": "AP01"}}}
    status, body = env["post"]("/api/appsignals/investigate", hostile)
    assert status == 202 and set(body) == {"incident_id", "outcome", "target_id"}
    sent = json.loads(be.sfn.start_execution.call_args.kwargs["input"])
    assert set(sent) == {"target_id", "symptom", "source", "requested_by"}
    assert sent["source"] == "console" and sent["target_id"] == "svc-order-api" and sent["requested_by"] == "local-operator"
    assert "lab" not in json.dumps(sent) and "AP01" not in json.dumps(sent) and "mssql" not in json.dumps(sent)
    assert "execution_arn" not in body and "execution" not in json.dumps(body)


def test_investigate_passes_an_explicit_incident_time(local):
    be = make_backend()
    env = local["start"](be=be)
    env["post"]("/api/appsignals/investigate", {"service": "order-api", "incident_time": "2026-11-18T01:00:00Z"})
    assert json.loads(be.sfn.start_execution.call_args.kwargs["input"])["incident_time"] == "2026-11-18T01:00:00Z"
    # 주지 않으면 장애 시각 없이 시작한다
    be = make_backend()
    env = local["start"](be=be)
    env["post"]("/api/appsignals/investigate", {"service": "payment-service", "symptom": "x"})
    assert "incident_time" not in json.loads(be.sfn.start_execution.call_args.kwargs["input"])


def test_investigate_needs_agent_backend_and_service_list(local, tmp_path):
    env = local["start"](be=None)
    status, body = env["post"]("/api/appsignals/investigate", {"service": "order-api"})
    assert (status, body["code"]) == (503, "agent_unavailable")
    # 서비스 목록 파일이 없는 배포
    api, _, _ = kit.make_api(api_mod, services_path=tmp_path / "missing.json")
    be = make_backend()
    env = local["start"](api=api, be=be)
    status, body = env["post"]("/api/appsignals/investigate", {"service": "order-api"})
    assert (status, body["code"]) == (503, "app_services_missing")
    # 콘솔 쪽 목록은 있는데 Backend 가 읽는 파일이 없는 경우도 같은 응답
    be = make_backend()
    be.app_services_path = tmp_path / "missing.json"
    env = local["start"](be=be)
    status, body = env["post"]("/api/appsignals/investigate", {"service": "order-api"})
    assert (status, body["code"]) == (503, "app_services_missing")
    be.sfn.start_execution.assert_not_called()


@pytest.mark.parametrize("body, status, code", [
    ({"service": "legacy-batch"}, 404, "not_found"),          # 보고는 하지만 목록 파일에 없는 서비스
    ({"service": "nope"}, 404, "not_found"),
    ({"service": "bad name"}, 400, "bad_request"),
    ({"service": ["order-api"]}, 400, "bad_request"),
    ({}, 400, "bad_request"),
])
def test_investigate_refuses_unlisted_services(local, body, status, code):
    be = make_backend()
    env = local["start"](be=be)
    got, payload = env["post"]("/api/appsignals/investigate", body)
    assert (got, payload["code"]) == (status, code)
    be.sfn.start_execution.assert_not_called()


def test_investigate_workflow_not_ready(local):
    # 워크플로를 APP_SIGNALS_ENVIRONMENT 없이 빌드·배포한 상태: Intake 가 svc-* 를 모른다
    rejected = {"outcome": "REJECTED", "error": "UNKNOWN_TARGET",
                "message": "관리 대상이 아닙니다: 'svc-order-api'. 허용: ['example-mysql-cluster', 'example-postgresql-cluster']"}
    env = local["start"](be=make_backend(rejected))
    status, body = env["post"]("/api/appsignals/investigate", {"service": "order-api", "symptom": SYMPTOM})
    assert status == 409 and body == {
        "error": "워크플로가 애플리케이션 대상을 아직 지원하지 않습니다. APP_SIGNALS_ENVIRONMENT 를 설정해 워크플로를 다시 빌드·배포하세요.",
        "code": "workflow_not_ready"}


def test_investigate_other_outcomes(local):
    env = local["start"](be=make_backend({"incident_id": INC, "outcome": "MERGED"}))
    assert env["post"]("/api/appsignals/investigate", {"service": "order-api"}) == (
        202, {"outcome": "MERGED", "incident_id": INC, "target_id": "svc-order-api"})
    env = local["start"](be=make_backend({"outcome": "PENDING"}))
    assert env["post"]("/api/appsignals/investigate", {"service": "order-api"}) == (
        202, {"outcome": "PENDING", "target_id": "svc-order-api"})
    # 다른 거부 사유는 그대로 전하되 식별자는 지운다
    rejected = {"outcome": "REJECTED", "error": "BAD_INCIDENT_TIME",
                "message": f"incident_time 형식 오류 ({kit.ARN_PREFIX}:states:{kit.REGION}:{kit.ACCOUNT}:execution:x)"}
    env = local["start"](be=make_backend(rejected))
    status, body = env["post"]("/api/appsignals/investigate", {"service": "order-api", "incident_time": "어제"})
    assert status == 202 and (body["outcome"], body["error"]) == ("REJECTED", "BAD_INCIDENT_TIME")
    assert body["message"].startswith("incident_time 형식 오류") and kit.leaks(body) == []


def test_investigate_aws_failure_is_502_with_operation_and_code(local):
    be = make_backend()
    be.sfn.start_execution.side_effect = kit.client_error("StartExecution")
    env = local["start"](be=be)
    status, body = env["post"]("/api/appsignals/investigate", {"service": "order-api"})
    assert (status, body) == (502, {"error": "StartExecution: AccessDeniedException", "code": "aws_error"})


def test_value_error_after_the_execution_started_is_not_reported_as_unknown_service(local, capsys):
    be = make_backend()
    be._wait_incident = Mock(side_effect=ValueError(
        f"unexpected history output for {kit.ARN_PREFIX}:states:{kit.REGION}:{kit.ACCOUNT}:execution:example"))
    env = local["start"](be=be)
    status, body = env["post"]("/api/appsignals/investigate", {"service": "order-api"})
    # 실행은 이미 시작됐다. "조사할 수 있는 서비스가 아닙니다"(404) 로 답하면 사용자가 다시 눌러 실행이 겹친다
    assert (status, body) == (500, {"error": "요청을 처리하지 못했습니다", "code": "internal"})
    be.sfn.start_execution.assert_called_once()
    assert kit.leaks(capsys.readouterr().out) == []


def test_service_missing_from_the_backend_list_is_404_before_any_execution(local, tmp_path):
    # 콘솔의 목록에는 있지만 Backend 가 읽는 목록에는 없는 서비스 (두 파일이 어긋난 배포)
    other = tmp_path / "app_services.json"
    other.write_text(json.dumps({"version": 1, "namespace": "shop", "target_prefix": "svc-",
                                 "services": [{"name": "payment-service"}]}), encoding="utf-8")
    be = make_backend()
    be.app_services_path = other
    env = local["start"](be=be)
    status, body = env["post"]("/api/appsignals/investigate", {"service": "order-api"})
    assert (status, body) == (404, {"error": "조사할 수 있는 서비스가 아닙니다", "code": "not_found"})
    be.sfn.start_execution.assert_not_called()


def test_symptom_is_trimmed_to_the_console_limit(local):
    be = make_backend()
    env = local["start"](be=be)
    env["post"]("/api/appsignals/investigate", {"service": "order-api", "symptom": "  " + "a" * 3000})
    assert len(json.loads(be.sfn.start_execution.call_args.kwargs["input"])["symptom"]) == 2000


# ───────────────────────────── 웹 모드: 로그인 ─────────────────────────────

@pytest.fixture
def web(monkeypatch, tmp_path):
    (tmp_path / "index.html").write_text("<!doctype html>")
    monkeypatch.setattr(server, "STATIC_DIR", tmp_path)
    cognito = wm.Cognito()
    clock = lambda: wm.CLOCK["now"]  # noqa: E731
    verifier = wm.web_auth.CognitoVerifier(wm.REGION, wm.POOL, wm.CLIENT,
                                           fetch=lambda url: {"keys": [wm.KEY.jwk("k1")]}, clock=clock)
    cfg = {"user_pool_id": wm.POOL, "client_id": wm.CLIENT, "domain": wm.DOMAIN, "public_host": wm.HOST,
           "approver_group": "dbops-approver"}
    auth = wm.web_auth.WebAuth(cfg, wm.REGION, post=cognito.post, clock=clock, verifier=verifier)
    api, _, fakes = kit.make_api(api_mod)
    be = make_backend()
    srv = start(monkeypatch, api=api, be=be, web=auth)
    yield {"port": srv.server_address[1], "auth": auth, "cognito": cognito, "be": be, "fakes": fakes}
    srv.shutdown()
    srv.server_close()


def test_web_requires_login_for_every_route(web):
    for path in ("/api/appsignals/overview", "/api/appsignals/slos", f"/api/appsignals/traces/{kit.TRACE_ID}"):
        r, body = wm.req(web, "GET", path)
        assert r.status == 401 and json.loads(body)["error"] == "login_required"
    r, body = wm.req(web, "POST", "/api/appsignals/investigate", origin=f"https://{wm.HOST}",
                     body={"service": "order-api"})
    assert r.status == 401
    web["be"].sfn.start_execution.assert_not_called()
    assert all(c.calls == [] for c in web["fakes"].values())


def test_web_investigate_records_the_login_user(web, capsys):
    origin = f"https://{wm.HOST}"
    sid = wm.login(web, groups=("dbops-approver",))
    r, body = wm.req(web, "GET", "/api/appsignals/overview", cookie=sid)
    assert r.status == 200 and json.loads(body)["state"] == "ok"
    r, body = wm.req(web, "GET", "/api/config", cookie=sid)
    assert "app_scenarios_enabled" not in json.loads(body)
    # 다른 출처의 POST 는 거부
    r, _ = wm.req(web, "POST", "/api/appsignals/investigate", cookie=sid, origin="https://evil.example.com",
                  body={"service": "order-api"})
    assert r.status == 401
    web["be"].sfn.start_execution.assert_not_called()
    r, body = wm.req(web, "POST", "/api/appsignals/investigate", cookie=sid, origin=origin,
                     body={"service": "order-api", "symptom": SYMPTOM})
    assert r.status == 202 and set(json.loads(body)) == {"incident_id", "outcome", "target_id"}
    sent = json.loads(web["be"].sfn.start_execution.call_args.kwargs["input"])
    assert sent["requested_by"] == "cognito:alice@example.com#a1b2c3d4" and "lab" not in sent and "incident_time" not in sent
    assert "appsignals investigate order-api by cognito:alice@example.com#a1b2c3d4" in capsys.readouterr().out


# ───────────────────────────── Backend.start_app ─────────────────────────────

def test_start_app_reads_the_service_list_lazily_and_validates(tmp_path):
    be = make_backend()
    with pytest.raises(ValueError, match="관리 대상이 아닙니다"):
        be.start_app("legacy-batch", "x", "me")
    be.app_services_path = tmp_path / "missing.json"
    with pytest.raises(ValueError) as caught:
        be.start_app("order-api", "x", "me")
    assert caught.value.args == ("app_services_missing",)
    (tmp_path / "broken.json").write_text("{not json")
    be.app_services_path = tmp_path / "broken.json"
    with pytest.raises(ValueError) as caught:
        be.start_app("order-api", "x", "me")
    assert caught.value.args == ("app_services_missing",)
    be.sfn.start_execution.assert_not_called()
    # 기본 경로는 워크플로와 함께 쓰는 한 파일이다. 배포본의 목록은 비어 있다 → 어떤 서비스도 조사 대상이 아니다
    be = make_backend()
    del be.app_services_path
    assert server.app_services_path() == CONSOLE.parent / "workflow" / "app_services.json"
    assert json.loads(server.app_services_path().read_text(encoding="utf-8"))["services"] == []
    with pytest.raises(ValueError, match="관리 대상이 아닙니다"):
        be.start_app("order-api", "x", "me")
    be.sfn.start_execution.assert_not_called()
    # 목록에 있는 서비스
    be.app_services_path = kit.HERE / "app_services.json"
    out = be.start_app("order-api", "x", "me", incident_time="2026-11-18T01:52:00Z")
    assert out == {"target_id": "svc-order-api", "incident_id": INC, "outcome": "STARTED"}
    assert "execution_arn" not in out
    sent = json.loads(be.sfn.start_execution.call_args.kwargs["input"])
    assert sent == {"target_id": "svc-order-api", "symptom": "x", "source": "console", "requested_by": "me",
                    "incident_time": "2026-11-18T01:52:00Z"}


def test_existing_start_is_unchanged_for_database_targets():
    """DB 조사 시작(Backend.start)이 보내는 입력."""
    be = make_backend()
    be.targets = [{"target_id": "example-postgresql-cluster", "engine": "postgresql", "kind": "cluster"}]
    out = be.start("example-postgresql-cluster", "느림", "me")
    assert out["execution_arn"] == "example-execution"
    assert json.loads(be.sfn.start_execution.call_args.kwargs["input"]) == {
        "target_id": "example-postgresql-cluster", "symptom": "느림", "source": "console", "requested_by": "me"}
    with pytest.raises(ValueError):
        be.start("svc-order-api", "x", "me")       # 서비스 대상은 이 경로로 시작할 수 없다


def test_start_app_prefers_the_service_list_the_console_deployed(tmp_path, monkeypatch):
    """통합 콘솔의 AI 스택 배포가 "서비스 조사" 를 켠 채 끝나면 그 서비스 목록을 상태 디렉터리에 적는다. 그 파일이 있으면
    그것을 읽고, 없으면 릴리스 폴더의 파일(배포본의 기본값은 빈 목록)을 읽는다. 부를 때마다 다시 본다."""
    release = CONSOLE.parent / "workflow" / "app_services.json"
    listed = tmp_path / "ai-deploy" / "app_services.json"
    monkeypatch.setattr(server, "APP_SERVICES_STATE", listed)
    be = make_backend()
    del be.app_services_path
    assert server.app_services_path() == release                    # 상태 디렉터리에 파일이 없다
    with pytest.raises(ValueError, match="관리 대상이 아닙니다"):
        be.start_app("shop-web", "x", "me")
    listed.parent.mkdir()
    listed.write_text(json.dumps({"version": 1, "namespace": "shop", "target_prefix": "svc-",
                                  "services": [{"name": "shop-web", "depends_on": [], "stores": []}]}), encoding="utf-8")
    assert server.app_services_path() == listed
    out = be.start_app("shop-web", "x", "me")
    assert out == {"target_id": "svc-shop-web", "incident_id": INC, "outcome": "STARTED"}
    with pytest.raises(ValueError, match="관리 대상이 아닙니다"):
        be.start_app("shop-api", "x", "me")                         # 그 목록에 없는 서비스
    assert be.sfn.start_execution.call_count == 1
    # 파일이 사라지면 (옵션을 끈 배포, 제거) 바로 릴리스 폴더의 파일로 돌아간다. 같은 이름의 디렉터리는 파일이 아니다
    listed.unlink()
    assert server.app_services_path() == release
    listed.mkdir()
    assert server.app_services_path() == release
    # 통합 콘솔이 아니면 상태 디렉터리가 없다
    monkeypatch.setattr(server, "APP_SERVICES_STATE", None)
    assert server.app_services_path() == release
