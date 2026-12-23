"""
/api/appsignals/* 경로 (Application Signals 화면). 입력 검증, 권한 확인, HTTP 코드만 맡는다. AWS 로직은 없다.

server.py 가 main() 에서 이 파일을 경로로 불러 do_GET / do_POST 의 `BE is None` 검사보다 앞에서 부른다.
→ AI 스택(워크플로·Journal)이 없어도 조회 화면은 동작한다. 조사 시작만 backend 가 필요하다.
같은 폴더의 다른 모듈을 이름으로 import 하지 않는다. 필요한 것은 모두 인자로 받는다:
  api         appsignals_api.AppSignalsApi          backend server.Backend 또는 None
  web         web_auth.WebAuth 또는 None (로컬 모드)
  load_checks agent_api._load_checks               judge   agent_api.judge

경로
  GET  /api/appsignals/overview?minutes=60                 서비스 목록 + 골든 지표
  GET  /api/appsignals/services/<service>?minutes=60       오퍼레이션, 의존성, SLO
  GET  /api/appsignals/services/<service>/health           Health Check 6개의 현재 판정 (신호 대기용)
  GET  /api/appsignals/slos
  GET  /api/appsignals/traces?service=&minutes=30&filter=fault
  GET  /api/appsignals/traces/<trace_id>
  POST /api/appsignals/investigate {service, symptom, incident_time}

오류 응답은 {"error": 고정 문장, "code": 코드} 다. 예외 문장은 내보내지 않는다 (문장에 ARN·호스트 이름이 들어 있을 수 있다).
이 파일 안에서 난 예외는 종류만 서버 로그에 남기고 code=internal 로 답한다.
"""

import re
from datetime import datetime
from urllib.parse import parse_qs, urlparse

PREFIX = "/api/appsignals/"
MINUTES = (15, 30, 60, 180)
TRACE_FILTERS = ("all", "fault", "error", "slow")
MAX_SYMPTOM = 2000
SERVICE_RE = re.compile(r"^[A-Za-z0-9._-]{1,63}$")
TARGET_SERVICE_RE = re.compile(r"^[A-Za-z0-9-]{1,59}$")     # svc-<service> 가 Intake 의 대상 형식(63자)을 넘지 않게
TRACE_RE = re.compile(r"^1-[0-9a-f]{8}-[0-9a-f]{24}$")
REJECT_CODE_RE = re.compile(r"^[A-Za-z0-9_.]{1,60}$")
TARGET_PREFIX = "svc-"
UNLISTED_SERVICE = "관리 대상이 아닙니다"      # server.Backend.start_app 이 목록에 없는 서비스에 내는 ValueError 문장

TEXT = {
    "internal": "요청을 처리하지 못했습니다",
    "not_found": "찾을 수 없습니다",
    "agent_unavailable": "AI 에이전트가 아직 구성되지 않았습니다.",
    "app_services_missing": "애플리케이션 서비스 목록(app_services.json)이 없습니다. 콘솔 패키지를 확인하세요.",
    "workflow_not_ready": ("워크플로가 애플리케이션 대상을 아직 지원하지 않습니다. "
                           "APP_SIGNALS_ENVIRONMENT 를 설정해 워크플로를 다시 빌드·배포하세요."),
}
STATUS = {"bad_request": 400, "forbidden": 403, "not_found": 404, "aws_error": 502, "agent_unavailable": 503,
          "app_services_missing": 503, "internal": 500}


class _Reply(Exception):
    """검증 실패 등 정해진 오류 응답."""

    def __init__(self, code: str, text: str | None = None, status: int | None = None, extra: dict | None = None):
        super().__init__(code)
        self.code, self.text, self.extra = code, text or TEXT.get(code, code), extra or {}
        self.status = status or STATUS.get(code, 409)


def _send_error(handler, reply: _Reply):
    handler._json(reply.status, {"error": reply.text, "code": reply.code, **reply.extra})


def _guarded(handler, method: str, path: str, run):
    """모든 /api/appsignals/* 응답의 공통 틀: 정해진 오류, AWS 오류(연산 이름과 코드만), 그 밖은 internal."""
    try:
        return run()
    except _Reply as reply:
        return _send_error(handler, reply)
    except Exception as error:
        text = getattr(error, "text", None)
        if type(error).__name__ == "AwsError" and isinstance(text, str):
            reply = _Reply("aws_error", text)
        else:
            # 종류만 남긴다. 문장에는 ARN·호스트 이름이 들어 있을 수 있다
            print(f"[{datetime.now():%H:%M:%S}] appsignals {method} {path} failed: {type(error).__name__}", flush=True)
            reply = _Reply("internal")
        try:
            return _send_error(handler, reply)
        except Exception:      # 응답을 보내는 도중 끊긴 연결
            handler.close_connection = True


def _query(handler) -> dict:
    return parse_qs(urlparse(handler.path).query, keep_blank_values=True)


def _one(query: dict, name: str, default: str) -> str:
    values = query.get(name)
    if values is None:
        return default
    if len(values) != 1:
        raise _Reply("bad_request", f"{name} 값은 하나만 보낼 수 있습니다")
    return values[0]


def _minutes(query: dict, default: int) -> int:
    raw = _one(query, "minutes", str(default))
    if not re.fullmatch(r"[0-9]{1,3}", raw) or int(raw) not in MINUTES:
        raise _Reply("bad_request", "minutes 는 15, 30, 60, 180 중 하나입니다")
    return int(raw)


def _service(value) -> str:
    if not isinstance(value, str) or not SERVICE_RE.match(value):
        raise _Reply("bad_request", "서비스 이름 형식 오류")
    return value


def _found(value):
    if value is None:
        raise _Reply("not_found")
    return value


def _who(handler, backend, web) -> str:
    """기록에 남길 사람 (server.Handler._who 와 같은 값). 로컬 모드에서 AI 스택이 없으면 자격 증명 ARN 을 모른다."""
    sess = getattr(handler, "sess", None)
    if web is not None and sess:
        return web.who(sess["claims"])
    if backend is not None:
        return backend.me["Arn"]
    return "local-console"


# ───────────────────────────── GET ─────────────────────────────

def handle_get(handler, path, *, api, backend, web, load_checks, judge):
    return _guarded(handler, "GET", path, lambda: _get(handler, path, api, backend, web, load_checks, judge))


def _get(handler, path, api, backend, web, load_checks, judge):
    query = _query(handler)
    if path == PREFIX + "overview":
        return handler._json(200, api.overview(_minutes(query, 60), investigate_ready=backend is not None))
    if path == PREFIX + "slos":
        return handler._json(200, api.slos())
    if path == PREFIX + "traces":
        service = _service(_one(query, "service", ""))
        kind = _one(query, "filter", "all")
        if kind not in TRACE_FILTERS:
            raise _Reply("bad_request", "filter 는 all, fault, error, slow 중 하나입니다")
        return handler._json(200, _found(api.traces(service, _minutes(query, 30), kind)))
    match = re.fullmatch(re.escape(PREFIX) + r"traces/([^/]+)", path)
    if match:
        if not TRACE_RE.match(match.group(1)):
            raise _Reply("bad_request", "트레이스 id 형식 오류")
        return handler._json(200, _found(api.trace(match.group(1))))
    match = re.fullmatch(re.escape(PREFIX) + r"services/([^/]+)/health", path)
    if match:
        return handler._json(200, _found(api.health(_service(match.group(1)), load_checks, judge)))
    match = re.fullmatch(re.escape(PREFIX) + r"services/([^/]+)", path)
    if match:
        return handler._json(200, _found(api.service(_service(match.group(1)), _minutes(query, 60))))
    raise _Reply("not_found")


# ───────────────────────────── POST ─────────────────────────────

def handle_post(handler, path, *, api, backend, web, load_checks, judge):
    return _guarded(handler, "POST", path, lambda: _post(handler, path, api, backend, web))


def _post(handler, path, api, backend, web):
    try:
        body = handler._body()          # 16 KiB 상한, application/json, 객체만 (server.Handler._body)
    except ValueError:                  # json.JSONDecodeError 포함
        handler.close_connection = True  # 읽지 않은 본문이 다음 요청으로 넘어가지 않게
        raise _Reply("bad_request", "요청 본문 형식 오류") from None
    if path == PREFIX + "investigate":
        return _investigate(handler, body, api, backend, web)
    raise _Reply("not_found")


def _investigate(handler, body, api, backend, web):
    if backend is None:
        raise _Reply("agent_unavailable")
    service = _service(body.get("service"))
    symptom = str(body.get("symptom") or "").strip()[:MAX_SYMPTOM]
    when = str(body.get("incident_time") or "").strip()[:40]
    config = api.service_config()
    if config["missing"]:
        raise _Reply("app_services_missing")
    if service not in config["services"] or not TARGET_SERVICE_RE.match(service):
        raise _Reply("not_found", "조사할 수 있는 서비스가 아닙니다")
    who = _who(handler, backend, web)
    try:
        language = body.get("language")
        result = backend.start_app(service, symptom, who, incident_time=when,
                                   **({"language": language} if language in ("ko", "en") else {}))
    except ValueError as error:
        reason = error.args[0] if error.args else ""
        if reason == "app_services_missing":
            raise _Reply("app_services_missing") from None
        if reason == UNLISTED_SERVICE:
            raise _Reply("not_found", "조사할 수 있는 서비스가 아닙니다") from None
        raise      # 실행을 시작한 뒤의 ValueError 를 "없는 서비스"로 답하지 않는다 → internal
    except Exception as error:
        operation, response = getattr(error, "operation_name", None), getattr(error, "response", None)
        if isinstance(operation, str) and isinstance(response, dict):     # botocore ClientError: 연산 이름과 코드만
            code = str((response.get("Error") or {}).get("Code") or "")
            raise _Reply("aws_error", f"{operation}: {code if REJECT_CODE_RE.match(code) else 'Error'}") from None
        raise
    print(f"[{datetime.now():%H:%M:%S}] appsignals investigate {service} by {who}", flush=True)
    outcome = str(result.get("outcome") or "PENDING")
    out = {"outcome": outcome, "target_id": result.get("target_id") or TARGET_PREFIX + service}
    if result.get("incident_id"):
        out["incident_id"] = result["incident_id"]
    if outcome == "REJECTED":
        code = str(result.get("error") or "")
        if code == "UNKNOWN_TARGET":      # 워크플로를 APP_SIGNALS_ENVIRONMENT 없이 빌드·배포한 상태
            raise _Reply("workflow_not_ready", status=409)
        out["error"] = code if REJECT_CODE_RE.match(code) else "REJECTED"
        out["message"] = api.scrub(str(result.get("message") or "")[:500])
    # 실행 ARN 은 돌려주지 않는다 (계정 ID 가 들어 있다)
    return handler._json(202, out)
