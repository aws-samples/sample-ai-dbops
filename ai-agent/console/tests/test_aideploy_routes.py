"""
aideploy/routes.py 오프라인 시험: /api/ai-deploy/* 의 경로 표, 권한, 요청 본문, 정해진 오류 응답. AWS 호출 없음.
요청은 server.Handler 에서 이 패키지가 쓰는 것만 가진 대역(FakeHandler)으로 보낸다. 실제 소켓 시험은 test_aideploy_server.py 에 있다.

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q tests/test_aideploy_routes.py
"""

import json
import sys
from pathlib import Path

import pytest

CONSOLE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CONSOLE))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures_aideploy"))

import app_kit as kit  # noqa: E402
from aideploy import contract, routes  # noqa: E402

JOB = "20261118T031502Z-4d5e6f"
FAKE_ID_JWT = "x"               # 서명된 JWT 가 아닌 자리표시자
GET_PATHS = ("status", "inventory", "inventory/network?vpc_id=vpc-0a1b2c3d4e5f60718", "draft", "plan", "removal-plan",
             "jobs", f"jobs/{JOB}", f"jobs/{JOB}/log")
POSTS = (("draft", {"draft": kit.DRAFT}), ("deploy", {"confirm": kit.ENV, "digest": "0" * 64}),
         ("remove", {"confirm": "delete " + kit.ENV, "digest": "0" * 64}), ("reconnect", {}),
         ("recover", {"confirm": kit.ENV}), (f"jobs/{JOB}/cancel", {}))
INSTALL_GETS = tuple(path for path in GET_PATHS if path != "status")


@pytest.fixture
def make(tmp_path, monkeypatch):
    made = []

    def build(**options):
        made.append(1)
        return kit.Kit(tmp_path / f"console{len(made)}", monkeypatch, **options)
    return build


# ───────────────────────────── 경로 표 ─────────────────────────────

def test_routes__table_names_every_route_of_section_4_and_its_method():
    assert [(name, install) for name, install, _ in routes.GET_ROUTES] == [
        ("status", False), ("inventory", True), ("network", True), ("draft", True), ("plan", True),
        ("removal_plan", True), ("jobs", True), ("job", True), ("job_log", True)]
    assert [(name, install) for name, install, _ in routes.POST_ROUTES] == [
        ("draft", True), ("deploy", True), ("remove", True), ("reconnect", True), ("recover", True), ("cancel", True)]
    prefix = "/api/ai-deploy/"
    assert routes.match("GET", prefix + "status") == ("status", False, ())
    assert routes.match("GET", prefix + f"jobs/{JOB}") == ("job", True, (JOB,))
    assert routes.match("GET", prefix + f"jobs/{JOB}/log") == ("job_log", True, (JOB,))
    assert routes.match("POST", prefix + f"jobs/{JOB}/cancel") == ("cancel", True, (JOB,))
    assert routes.match("GET", prefix + "inventory/network") == ("network", True, ())
    # 메서드가 다르면 없는 경로다
    for path in ("deploy", "remove", "reconnect", "recover", f"jobs/{JOB}/cancel"):
        assert routes.match("GET", prefix + path) is None
    for path in ("status", "inventory", "plan", "removal-plan", "jobs", f"jobs/{JOB}", f"jobs/{JOB}/log"):
        assert routes.match("POST", prefix + path) is None
    # 작업 id 는 contract.JOB_ID_RE 모양만. 경로를 만들기 전에 걸러진다
    for bad in ("jobs/", "jobs/../x", "jobs/20261118T031502Z-4d5e6", "jobs/20261118T031502Z-4D5E6F", "jobs/20261118t031502z-4d5e6f",
                f"jobs/{JOB}/", f"jobs/{JOB}/log/", f"jobs/{JOB}/../{JOB}", "jobs/%2e%2e", "status/", "Status", "", "draft/x",
                f"jobs/{JOB}\n", "plan\x00"):
        assert routes.match("GET", prefix + bad) is None and routes.match("POST", prefix + bad + "/cancel") is None, bad
    assert routes.match("GET", "/api/ai-deployer/status") is None and routes.match("GET", "/api/ai-deploy") is None


def test_routes__every_route_answers_its_method_and_404_for_the_other(make):
    k = make()
    k.deployed()
    for path in GET_PATHS:
        status, body, _ = k.get(path)
        assert status in (200, 404) and (status == 200 or body == {"error": "찾을 수 없습니다.", "code": "not_found"}), path
        status, body, _ = k.post(path.split("?")[0], {})
        if path != "draft":
            assert (status, body["code"]) == (404, "not_found"), path
    for path, _ in POSTS:
        if path != "draft":
            assert k.get(path)[1] == {"error": "찾을 수 없습니다.", "code": "not_found"}
    for path in ("nope", "status/extra", "jobs/not-a-job-id", f"jobs/{JOB}/argv"):
        assert k.get(path)[0] == 404 and k.post(path, {})[0] == 404
    assert k.store.calls == [] and k.link.reloads == []


def test_routes__handlers_return_none_and_send_exactly_one_json_reply(make):
    k = make()
    handler = kit.FakeHandler("GET", "/api/ai-deploy/status")
    assert k.app.handle_get(handler, "/api/ai-deploy/status") is None and len(handler.sent) == 1
    handler = kit.FakeHandler("POST", "/api/ai-deploy/reconnect", {})
    assert k.app.handle_post(handler, "/api/ai-deploy/reconnect") is None and len(handler.sent) == 1


# ───────────────────────────── 권한 ─────────────────────────────

def test_routes__auth_matrix_in_web_mode(make):
    k = make(mode="web", jobs=True)
    k.deployed()
    # 설치 권한 그룹 사용자: 모든 경로가 권한 검사를 지난다
    for path in GET_PATHS:
        assert k.get(path, user="installer")[0] in (200, 404), path
    # 로그인은 했지만 설치 권한이 없다: status 만 된다
    k.discovery.calls.clear()
    k.store.calls.clear()
    status, body, _ = k.get("status", user="viewer")
    assert status == 200 and body["can_deploy"] is False
    for path in INSTALL_GETS:
        assert k.get(path, user="viewer")[:2] == (403, {"error": kit.FORBIDDEN, "code": "forbidden"}), path
    for path, body in POSTS:
        assert k.post(path, body, user="viewer")[1]["code"] == "forbidden", path
    assert k.store.calls == [] and k.link.reloads == [] and k.jobs.records == []
    assert k.discovery.calls == []                             # 권한이 없으면 AWS 도 부르지 않는다


def test_routes__web_mode_without_session_claims_is_403_on_every_route(make):
    """닫힌 쪽으로 실패한다: 웹 모드에서 세션이 없으면 roles(None) 을 부르지 않고 거부한다 (roles(None) 은 항상 설치 권한을 준다)."""
    k = make(mode="web", jobs=True)
    k.deployed()
    assert k.modules.roles(None) == (True, "admin")            # 그래서 웹 모드에서 부르면 안 된다
    k.modules.asked.clear()
    for sess in (None, {}, {"claims": None}, {"claims": "x"}, "session", {"id_token": FAKE_ID_JWT}):
        for path in GET_PATHS:
            handler = kit.FakeHandler("GET", "/api/ai-deploy/" + path, sess=sess)
            k.app.handle_get(handler, handler.path.split("?")[0])
            assert handler.sent == [(403, {"error": kit.FORBIDDEN, "code": "forbidden"})], (path, sess)
        for path, body in POSTS:
            handler = kit.FakeHandler("POST", "/api/ai-deploy/" + path, body, sess=sess, origin=k.web.origin)
            k.app.handle_post(handler, handler.path)
            assert handler.sent[0][0] == 403 and handler.sent[0][1]["code"] == "forbidden", (path, sess)
    assert k.modules.asked == [] and k.store.calls == [] and k.cfn.calls == [] and k.link.reloads == []
    # 웹 모드로 시작한 콘솔에서 WebAuth 객체가 없어져도 토큰 모드로 떨어지지 않는다
    k.app.web = None
    assert k.app.web_mode is True
    handler = kit.FakeHandler("POST", "/api/ai-deploy/reconnect", {}, origin="https://console.example.com")
    k.app.handle_post(handler, handler.path)
    assert handler.sent[0][1]["code"] == "forbidden" and k.modules.asked == []


def test_routes__install_right_itself_fails_closed():
    """can_install 하나만 떼어 봐도: 웹 모드에서 claims 가 없으면 roles() 를 부르지 않고 거부한다."""
    modules = kit.SpyModules()
    for sess in (None, {}, {"claims": None}, {"claims": []}, "x"):
        handler = kit.FakeHandler("GET", "/api/ai-deploy/draft", sess=sess)
        assert routes.can_install(handler, web_mode=True, modules=modules) is False
    assert modules.asked == []
    assert routes.can_install(kit.FakeHandler("GET", "/x", sess={"claims": kit.INSTALLER}), web_mode=True, modules=modules) is True
    assert routes.can_install(kit.FakeHandler("GET", "/x", sess={"claims": kit.VIEWER}), web_mode=True, modules=modules) is False
    assert routes.can_install(kit.FakeHandler("GET", "/x", sess={"claims": {"cognito:groups": "dbops-installers"}}),
                              web_mode=True, modules=modules) is False          # 그룹이 목록이 아니면 권한이 없다
    assert modules.asked == [kit.INSTALLER, kit.VIEWER, {"cognito:groups": "dbops-installers"}]
    assert routes.can_install(kit.FakeHandler("GET", "/x"), web_mode=False, modules=modules) is True      # 로컬 토큰 모드
    assert routes.can_install(kit.FakeHandler("GET", "/x"), web_mode=False, modules=None) is False
    assert routes.session_claims(kit.FakeHandler("GET", "/x", sess={"claims": kit.VIEWER})) == kit.VIEWER


def test_routes__cookie_authenticated_posts_need_an_origin_header(make):
    k = make(mode="web", jobs=True)
    k.deployed()
    for path, body in POSTS:
        status, reply, handler = k.post(path, body, origin=None)
        assert (status, reply) == (403, {"error": routes.TEXT["origin_required"], "code": "origin_required"}), path
        assert handler.rfile.read() == b"" and handler.close_connection is False          # 본문은 이미 읽었다
    status, reply, _ = k.post("nope", {}, origin=None)
    assert reply["code"] == "origin_required"
    assert k.store.calls == [] and k.jobs.records == [] and k.link.reloads == []
    assert k.post("reconnect", {})[0] == 200                   # Origin 이 있으면 된다 (값은 server.Handler._guard 가 이미 검사했다)
    assert k.get("status", origin=None)[0] == 200              # GET 은 Origin 이 없어도 된다: 아무것도 바꾸지 않는다


def test_routes__token_mode_uses_roles_none_and_needs_no_origin(make):
    k = make(jobs=True)
    k.deployed()
    for path in GET_PATHS:
        assert k.get(path)[0] in (200, 404)
    assert k.post("reconnect", {})[0] == 200
    assert k.modules.asked and set(map(type, k.modules.asked)) == {type(None)}
    # 설치 권한을 주지 않는 모듈 설정, 또는 모듈 설정이 없는 콘솔: 거부한다
    k.modules.roles = lambda claims=None: (False, "viewer")
    assert k.get("status")[1]["can_deploy"] is False and k.get("draft")[1]["code"] == "forbidden"
    k.modules.roles = lambda claims=None: ("yes", "admin")     # 참처럼 보이는 값도 True 가 아니면 거부한다
    assert k.get("draft")[1]["code"] == "forbidden"
    k.app.modules = None
    assert k.get("status")[1]["can_deploy"] is False and k.post("reconnect", {})[1]["code"] == "forbidden"


# ───────────────────────────── 요청 본문 ─────────────────────────────

def test_routes__post_reads_the_body_before_authorisation_and_routing(make):
    k = make(mode="web")
    body = {"confirm": kit.ENV, "digest": "0" * 64, "padding": "x" * 4000}
    for path, user in (("deploy", "viewer"), ("no-such-route", "installer"), ("status", "installer")):
        status, reply, handler = k.post(path, body, user=user)
        assert status in (403, 404) and handler.rfile.read() == b"", path          # 거부한 요청의 본문도 연결에 남지 않는다
        assert handler.close_connection is False                                   # 그래서 연결을 계속 쓸 수 있다
    status, reply, handler = k.call("POST", "deploy", body, user=None, origin=k.web.origin)
    assert status == 403 and handler.rfile.read() == b""


@pytest.mark.parametrize("name, options", [
    ("wrong content type", {"raw": b'{"confirm": "x"}', "content_type": "text/plain"}),
    ("no content type", {"raw": b'{"confirm": "x"}', "content_type": None}),
    ("too large", {"raw": b'{"pad": "' + b"x" * 17000 + b'"}'}),
    ("not json", {"raw": b"{confirm"}),
    ("not utf-8", {"raw": b'{"a": "\xff\xfe"}'}),
    ("not an object", {"raw": b'["confirm"]'}),
    ("chunked", {"raw": b"", "headers": (("Transfer-Encoding", "chunked"),)}),
    ("negative length", {"raw": b"{}", "headers": (("Content-Length", "-1"),)}),
    ("length not a number", {"raw": b"{}", "headers": (("Content-Length", "2, 2"),)}),
])
def test_routes__an_unreadable_body_is_bad_request_and_closes_the_connection(make, name, options):
    k = make(mode="web", jobs=True)
    k.deployed()
    for path in ("deploy", "draft", "no-such-route"):
        status, reply, handler = k.post(path, **options)
        assert (status, reply) == (400, {"error": "요청 본문 형식이 올바르지 않습니다.", "code": "bad_request"}), (name, path)
        assert handler.close_connection is True
    assert k.store.calls == [] and k.jobs.records == []
    handler = kit.FakeHandler("POST", "/api/ai-deploy/deploy", {"confirm": kit.ENV}, origin=k.web.origin,
                              sess={"claims": kit.INSTALLER})
    handler.headers["Content-Length"] = "5"                    # Content-Length 가 두 번
    k.app.handle_post(handler, handler.path)
    assert handler.sent[0][0] == 400 and handler.close_connection is True


def test_routes__a_failing_body_read_is_internal_and_closes_the_connection(make):
    k = make()
    handler = kit.FakeHandler("POST", "/api/ai-deploy/reconnect", {})

    def broken():
        raise ConnectionResetError(f"peer reset while reading for {kit.CALLER}")
    handler._body = broken
    k.app.handle_post(handler, handler.path)
    assert handler.sent == [(500, {"error": "요청을 처리하지 못했습니다.", "code": "internal"})]
    assert handler.close_connection is True and k.logs[0].endswith("failed: ConnectionResetError")


def test_routes__a_get_with_a_body_is_answered_and_the_connection_is_not_reused(make):
    k = make()
    status, _, handler = k.get("status", raw=b'{"x": 1}')
    assert status == 200 and handler.close_connection is True
    status, _, handler = k.get("status", headers=(("Transfer-Encoding", "chunked"),))
    assert status == 200 and handler.close_connection is True
    assert k.get("status")[2].close_connection is False


def test_routes__query_values_may_be_given_once(make):
    k = make()
    handler = kit.FakeHandler("GET", "/api/ai-deploy/x?a=1&b=&a=2")
    request = routes.Request(handler, None, True)
    assert request.one("b") == "" and request.one("c") is None and request.one("c", "d") == "d"
    with pytest.raises(routes.Reply) as caught:
        request.one("a")
    assert caught.value.status == 400
    for body, allowed, ok in (({}, (), True), ({"a": 1}, ("a", "b"), True), ({"a": 1, "c": 2}, ("a", "b"), False),
                              ([], (), False), (None, (), False)):
        if ok:
            routes.only_keys(body, allowed)
        else:
            with pytest.raises(routes.Reply):
                routes.only_keys(body, allowed)


# ───────────────────────────── 오류 응답 ─────────────────────────────

def test_routes__error_codes_and_http_statuses_are_the_fixed_table_of_section_4():
    # 명세 4절의 표 + policy_bundle_invalid(중앙 정책 바인딩 거부), job_start_failed(시작 실패)
    assert routes.STATUS == {"bad_request": 400, "confirm_mismatch": 400, "forbidden": 403, "origin_required": 403,
                             "not_found": 404, "job_running": 409, "policy_bundle_invalid": 409, "state_conflict": 409, "plan_changed": 409,
                             "preflight_failed": 409, "agent_skipped": 409, "aws_error": 502, "job_start_failed": 500,
                             "internal": 500}
    assert set(routes.TEXT) == set(routes.STATUS)
    for code in routes.STATUS:
        reply = routes.Reply(code)
        assert reply.status == routes.STATUS[code] and reply.body() == {"error": routes.TEXT[code], "code": code}
        assert any("가" <= ch <= "힣" for ch in routes.TEXT[code])       # 한국어 고정 문장
    assert routes.Reply("bad_request", "다른 문장", {"errors": []}).body() == {"error": "다른 문장", "code": "bad_request", "errors": []}
    with pytest.raises(KeyError):
        routes.Reply("made_up")


def test_routes__the_403_sentence_names_the_installer_group_like_the_page_does():
    """화면의 안내는 그룹 이름(dbops-installers)을 적는다. 요청이 거부될 때의 문장도 같은 이름을 적는다:
    모듈 설정이 다른 그룹 이름을 쓰면 그 이름을."""
    assert routes.forbidden_text(kit.SpyModules()) == kit.FORBIDDEN and "dbops-installers" in kit.FORBIDDEN
    assert routes.forbidden_text(kit.SpyModules({"groups": {"installer": "ops-installers"}})) == \
        "AI 스택을 배포·제거할 권한이 없습니다 (ops-installers 그룹 사용자만 할 수 있습니다)."
    for odd in (None, object(), kit.SpyModules({"groups": {"installer": "x y; <b>"}}), kit.SpyModules({"groups": {"installer": 7}})):
        assert routes.forbidden_text(odd) == kit.FORBIDDEN          # 모양이 이상한 설정값은 문장에 넣지 않는다


def test_routes__aws_errors_keep_only_the_operation_name_and_the_error_code():
    reply = routes.aws_reply(kit.aws_failure("DescribeStacks", "AccessDenied"))
    # 연산 이름과 오류 코드는 문장에도 들어간다: 화면은 문장만 보여 준다 (api.js 는 error 와 code 만 넘긴다)
    assert reply.status == 502 and reply.body() == {"error": "AWS 호출에 실패했습니다 (DescribeStacks: AccessDenied).",
                                                    "code": "aws_error", "detail": "DescribeStacks: AccessDenied"}
    throttled = routes.aws_reply(kit.AwsError("cloudformation:ListExports", "Throttling"))
    assert throttled.extra == {"detail": "cloudformation:ListExports: Throttling"}
    assert throttled.text == "AWS 호출에 실패했습니다 (cloudformation:ListExports: Throttling)."
    for odd in (kit.aws_failure("DescribeStacks", f"Denied for {kit.ACCOUNT}"), kit.AwsError("sts:GetCallerIdentity", f"User {kit.CALLER}")):
        assert not kit.leaks(routes.aws_reply(odd).body())          # 문장에 넣는 것도 걸러진 값뿐이다
    # 모양이 이상한 값은 버린다 (연산 이름이나 코드 자리에 문장·계정 ID 가 들어온 경우)
    assert routes.aws_reply(kit.aws_failure("DescribeStacks", f"Denied for {kit.ACCOUNT}")).extra == {"detail": "DescribeStacks: Error"}
    assert routes.aws_reply(kit.aws_failure("Describe Stacks " + kit.ACCOUNT, "AccessDenied")).extra == {"detail": "Operation: AccessDenied"}
    assert routes.aws_reply(kit.aws_failure("DescribeStacks", "E" + kit.ACCOUNT)).extra == {"detail": "DescribeStacks: Error"}
    assert routes.aws_reply(kit.AwsError("sts:GetCallerIdentity", f"User {kit.CALLER}")).extra == {"detail": "Error"}
    assert routes.aws_reply(kit.AwsError("op" + kit.ACCOUNT, "Code")).extra == {"detail": "Error"}
    # AWS 오류가 아닌 것
    for error in (RuntimeError("x"), ValueError(kit.CALLER), type("AwsError", (Exception,), {})("no text attribute")):
        assert routes.aws_reply(error) is None


def test_routes__an_aws_call_that_got_no_response_is_aws_error_by_type_name(make):
    """연결 실패·시간 초과·자격 증명 없음 (botocore 의 BotoCoreError): 이것도 AWS 실패다 (SPEC 4.1: 502 aws_error).
    문장에는 엔드포인트 주소가 들어 있다. 종류 이름만 내보낸다."""
    from botocore.exceptions import EndpointConnectionError, NoCredentialsError, ReadTimeoutError
    k = make()
    for error in (EndpointConnectionError(endpoint_url=f"https://cloudformation.example.internal/{kit.ACCOUNT}"),
                  NoCredentialsError(), ReadTimeoutError(endpoint_url=f"https://cloudformation.example.internal/{kit.ACCOUNT}")):
        k.cfn.error = error
        status, reply, _ = k.get("status")
        assert (status, reply) == (502, {"error": f"AWS 호출에 실패했습니다 ({type(error).__name__}).", "code": "aws_error",
                                         "detail": type(error).__name__})
        assert not kit.leaks(reply) and "example.internal" not in json.dumps(reply)
    assert k.logs == []
    odd = type("Bad Name " + kit.ACCOUNT, (EndpointConnectionError,), {})(endpoint_url="x")
    assert routes.aws_reply(odd).extra == {"detail": "Error"}
    assert routes.aws_reply(type("BotoCoreErrorLike", (Exception,), {})("x")) is None


@pytest.mark.parametrize("failing", ["cfn", "discovery", "both"])
def test_routes__a_raising_aws_client_never_leaks_its_message_on_any_route(make, failing):
    """botocore 오류 문장에는 호출자 ARN 과 계정 ID 가 있다. 어떤 경로에서도 응답과 서버 로그에 나오지 않는다."""
    k = make(jobs=True)
    k.deployed()
    k.jobs.records.append({"id": JOB, "kind": "ai-deploy", "title": "t", "status": "failed", "meta": {"by": kit.CALLER}})
    if failing in ("cfn", "both"):
        k.cfn.error = kit.aws_failure()
    if failing in ("discovery", "both"):
        k.discovery.error = kit.aws_failure("ListSecrets", "AccessDeniedException")
    seen = set()
    for method, path, body in [("GET", path, None) for path in GET_PATHS] + [("POST", path, body) for path, body in POSTS] + \
            [("POST", "deploy", {"confirm": kit.ENV, "digest": "0" * 64}), ("POST", "remove", {"confirm": "delete " + kit.ENV, "digest": "0" * 64})]:
        status, reply, handler = k.call(method, path, body)
        text = json.dumps(reply, ensure_ascii=False)
        assert not kit.leaks(reply) and "authorized" not in text and "User:" not in text, path
        assert status in (200, 400, 404, 409, 500, 502), path
        if status >= 500:
            assert reply["code"] in ("aws_error", "internal") and set(reply) <= {"error", "code", "detail"}
            seen.add(reply["code"])
    assert "aws_error" in seen
    assert not kit.leaks("\n".join(k.logs)) and "authorized" not in "\n".join(k.logs)
    assert k.jobs.current is None and not (k.state_dir / "requests").exists()


def test_routes__anything_else_is_internal_with_one_log_line_naming_the_type(make):
    k = make()
    for error in (KeyError(kit.CALLER), SystemExit(f"exit for {kit.ACCOUNT}"), RecursionError("deep"),
                  type("CfnTimeout", (Exception,), {})(kit.stack_id("bootstrap"))):
        k.logs.clear()
        k.cfn.error = error
        status, reply, _ = k.get("status")
        assert (status, reply) == (500, {"error": "요청을 처리하지 못했습니다.", "code": "internal"})
        assert len(k.logs) == 1 and k.logs[0].endswith(f"ai-deploy GET /api/ai-deploy/status failed: {type(error).__name__}")
        assert not kit.leaks(k.logs[0])
    k.cfn.error = None
    k.app.get_status = None                                    # 처리기 자체가 망가져도
    assert k.get("status")[1]["code"] == "internal"


def test_routes__handlers_never_raise_even_when_sending_fails(make):
    k = make()
    for error in (BrokenPipeError("client went away"), ConnectionResetError("reset"), ValueError("bad"), SystemExit("x")):
        handler = kit.FakeHandler("GET", "/api/ai-deploy/status")
        handler.fail_send = error
        assert k.app.handle_get(handler, "/api/ai-deploy/status") is None
        assert handler.close_connection is True and handler.sent == []
        handler = kit.FakeHandler("POST", "/api/ai-deploy/reconnect", {})
        handler.fail_send = error
        assert k.app.handle_post(handler, "/api/ai-deploy/reconnect") is None and handler.close_connection is True
    # 계정 ID 를 지우는 단계가 실패하면 지우지 못한 본문을 보내지 않고 internal 로 답한다
    k.deployed()
    k.model.scrub = lambda value, account: (_ for _ in ()).throw(RuntimeError(kit.ACCOUNT))
    status, reply, _ = k.get("jobs")
    assert (status, reply) == (500, {"error": "요청을 처리하지 못했습니다.", "code": "internal"})


# ───────────────────────────── 계정 ID 지우기 ─────────────────────────────

def test_routes__every_response_passes_through_the_account_scrubber(make):
    k = make(mode="web", jobs=True)
    k.deployed()
    k.preflight.checks = [{"id": "P01", "severity": "error", "title": "호출자", "field": None,
                           "detail": f"계정 {kit.ACCOUNT} 의 역할 {kit.CALLER} 로 실행 중입니다."}]
    status, body, _ = k.get("plan")
    assert status == 200 and body["checks"][0]["detail"] == (
        "계정 *** 의 역할 " + kit.CALLER.replace(kit.ACCOUNT, "***") + " 로 실행 중입니다.")
    assert not kit.leaks(body)
    status, body, _ = k.post("deploy", {"confirm": kit.ENV, "digest": body["digest"]})      # 오류 응답에 딸린 값도 지운다
    assert (status, body["code"]) == (409, "preflight_failed") and not kit.leaks(body) and "***" in body["checks"][0]["detail"]
    for path in GET_PATHS:
        assert not kit.leaks(k.get(path)[1]), path
    assert routes.scrub_arn_accounts({"a": [kit.CALLER, 5, None, {"b": kit.ROLE_ARN}], "c": kit.ACCOUNT}) == {
        "a": [kit.CALLER.replace(kit.ACCOUNT, "***"), 5, None, {"b": kit.ROLE_ARN.replace(kit.ACCOUNT, "***")}],
        "c": kit.ACCOUNT}                                      # ARN 밖의 12자리는 계정 ID 를 알 때 App.scrub 이 지운다
    assert contract.JOB_ID_RE.fullmatch(routes.scrub_arn_accounts(JOB))
