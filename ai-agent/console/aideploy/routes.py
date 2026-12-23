"""AI 스택 배포(aideploy): /api/ai-deploy/* 의 경로 표, 권한, 요청 본문, 정해진 오류 응답. AWS 로직은 없다 (app.py).

server.py 의 do_GET / do_POST 가 `BE is None` 검사보다 앞에서 App.handle_get / handle_post 를 부르고,
그 둘은 여기의 dispatch() 하나만 부른다. Host·Origin·세션(또는 토큰)은 server.Handler._guard 가 이미 검사했다.

경로
  GET  status                      로그인한 누구나. 아무것도 쓰지 않는다
  GET  inventory                   DB·마스터 시크릿 후보·AMP·접두사 (?postgresql=&mysql=&sqlserver= 로 고른 DB 를 바꿔 볼 수 있다)
                                   ?engines=postgresql,mysql 은 쓰는 엔진 (없으면 저장된 초안의 것). 쓰지 않는 엔진은 접두사·서브넷 제안에서 빠진다
  GET  inventory/network?vpc_id=   서브넷
  GET  draft | plan | removal-plan
  GET  jobs | jobs/<id> | jobs/<id>/log?offset=
  POST draft {draft} | deploy {confirm, digest} | remove {confirm, digest} | reconnect {} | recover {confirm}
  POST jobs/<id>/cancel {}
status 를 뺀 모든 경로는 설치 권한이 필요하다.

지키는 것
  - dispatch() 는 예외를 내지 않는다. server.py 의 바깥 except 는 예외 문장(str(e)[:300])을 응답에 넣는데,
    botocore 오류 문장에는 호출자 ARN 이 들어 있다. 여기서는 정해진 문장과 코드만 내보낸다:
    정해진 응답(Reply) → 그 코드, AWS 오류 → aws_error (연산 이름과 오류 코드만. 화면이 보여 주도록 문장에도 넣는다),
    그 밖 → internal + 종류만 적은 로그 한 줄.
  - POST 는 권한·경로를 보기 전에 본문부터 읽는다 (HTTP/1.1 keep-alive 연결에 읽지 않은 본문이 남지 않게).
    본문을 읽지 못하면 bad_request 로 답하고 연결을 닫는다.
  - 설치 권한은 닫힌 쪽으로 실패한다. 웹 모드에서는 세션의 claims 가 있어야 하고 roles(None) 을 부르지 않는다
    (roles(None) 은 로컬 토큰 모드용이며 항상 설치 권한을 준다).
  - 쿠키로 인증한 POST 는 Origin 헤더가 있어야 한다 (설치 모듈과 같은 규칙).
  - 모든 응답은 계정 ID 를 지운 뒤 나간다 (App.scrub).
"""
from __future__ import annotations

import re
from datetime import datetime
from urllib.parse import parse_qs, urlparse

from . import contract

PREFIX = "/api/ai-deploy/"

TEXT = {
    "bad_request": "요청 형식이 올바르지 않습니다.",
    "confirm_mismatch": "확인 문구가 일치하지 않습니다.",
    "forbidden": "AI 스택을 배포·제거할 권한이 없습니다 (설치 권한 그룹 사용자만 할 수 있습니다).",      # 그룹 이름을 알면 forbidden_text
    "origin_required": "같은 출처에서 보낸 요청만 받습니다 (Origin 헤더가 없습니다).",
    "not_found": "찾을 수 없습니다.",
    "job_running": "AI 스택 작업이 실행 중입니다. 끝난 뒤 다시 시도하세요.",
    "policy_bundle_invalid": "승인된 활동 정책을 검증할 수 없어 실행기 갱신을 거부합니다.",
    "state_conflict": "지금 상태에서는 이 작업을 할 수 없습니다. 상태를 새로 고친 뒤 다시 확인하세요.",
    "plan_changed": "미리보기를 만든 뒤 상태가 바뀌었습니다. 미리보기를 다시 확인한 뒤 실행하세요.",
    "preflight_failed": "사전 확인을 통과하지 못했습니다. 미리보기의 확인 항목을 해결한 뒤 다시 실행하세요.",
    "agent_skipped": "이 콘솔은 AI 연결 없이 시작했습니다 (--skip-agent). 콘솔을 다시 시작한 뒤 사용하세요.",
    "aws_error": "AWS 호출에 실패했습니다.",
    "job_start_failed": "작업을 시작하지 못했습니다. 콘솔 호스트의 상태를 확인하세요.",
    "internal": "요청을 처리하지 못했습니다.",
}
STATUS = {"bad_request": 400, "confirm_mismatch": 400, "forbidden": 403, "origin_required": 403, "not_found": 404,
          "job_running": 409, "policy_bundle_invalid": 409, "state_conflict": 409, "plan_changed": 409, "preflight_failed": 409,
          "agent_skipped": 409, "aws_error": 502, "job_start_failed": 500, "internal": 500}
DEFAULT_INSTALLER_GROUP = "dbops-installers"       # module_gateway.Modules.roles 의 기본값과 같다
GROUP_RE = re.compile(r"[A-Za-z0-9_.-]{1,128}", re.ASCII)

_ID = contract.JOB_ID_RE.pattern
# (이름, 설치 권한 필요, 경로 패턴). 이름은 App 의 get_<이름> / post_<이름> 메서드다
GET_ROUTES = tuple((name, install, re.compile(pattern, re.ASCII)) for name, install, pattern in (
    ("status", False, r"status"),
    ("inventory", True, r"inventory"),
    ("network", True, r"inventory/network"),
    ("draft", True, r"draft"),
    ("plan", True, r"plan"),
    ("removal_plan", True, r"removal-plan"),
    ("jobs", True, r"jobs"),
    ("job", True, rf"jobs/({_ID})"),
    ("job_log", True, rf"jobs/({_ID})/log"),
))
POST_ROUTES = tuple((name, install, re.compile(pattern, re.ASCII)) for name, install, pattern in (
    ("draft", True, r"draft"),
    ("deploy", True, r"deploy"),
    ("remove", True, r"remove"),
    ("reconnect", True, r"reconnect"),
    ("recover", True, r"recover"),
    ("cancel", True, rf"jobs/({_ID})/cancel"),
))

LENGTH_RE = re.compile(r"[0-9]{1,7}", re.ASCII)
DETAIL_RE = re.compile(r"[A-Za-z0-9_.:-]{1,120}: [A-Za-z0-9_.]{1,80}", re.ASCII)
AWS_NAME_RE = re.compile(r"[A-Za-z0-9_.]{1,80}", re.ASCII)
DIGITS12_RE = re.compile(r"[0-9]{12}")
# ARN 안의 계정 ID 자리. 계정 ID 를 아직 모를 때도 지운다
ARN_ACCOUNT_RE = re.compile(r"(?<=:)[0-9]{12}(?=:)")


class Reply(Exception):
    """정해진 오류 응답: {"error": 고정 문장, "code": 코드, …}."""

    def __init__(self, code: str, text: str | None = None, extra: dict | None = None):
        super().__init__(code)
        self.code, self.text, self.extra = code, text or TEXT[code], extra or {}
        self.status = STATUS[code]

    def body(self) -> dict:
        return {"error": self.text, "code": self.code, **self.extra}


class Request:
    """처리기에 넘기는 요청 한 건. handler 는 server.Handler (path, headers, sess 만 읽는다)."""

    def __init__(self, handler, body, can_install: bool):
        self.handler, self.body, self.can_install = handler, body, can_install
        self.query = parse_qs(urlparse(handler.path).query, keep_blank_values=True)

    def one(self, name: str, default=None):
        """쿼리 값 하나. 같은 이름이 두 번 오면 거부한다."""
        values = self.query.get(name)
        if values is None:
            return default
        if len(values) != 1:
            raise Reply("bad_request", f"{name} 값은 하나만 보낼 수 있습니다.")
        return values[0]


def only_keys(body: dict, allowed) -> None:
    if not isinstance(body, dict) or set(body) - set(allowed):
        raise Reply("bad_request")


def match(method: str, path: str):
    """→ (이름, 설치 권한 필요, 경로에서 뽑은 값들) 또는 None."""
    if not path.startswith(PREFIX):
        return None
    rest = path[len(PREFIX):]
    for name, install, pattern in (POST_ROUTES if method == "POST" else GET_ROUTES):
        found = pattern.fullmatch(rest)
        if found:
            return name, install, found.groups()
    return None


def session_claims(handler):
    """웹 모드 로그인 세션의 claims. 없으면 None."""
    sess = getattr(handler, "sess", None)
    claims = sess.get("claims") if isinstance(sess, dict) else None
    return claims if isinstance(claims, dict) else None


def can_install(handler, *, web_mode: bool, modules) -> bool:
    """설치 권한 (웹: 설치 권한 그룹, 로컬: 토큰을 가진 사람). 판단할 수 없으면 거부한다."""
    if modules is None:
        return False
    if web_mode:
        claims = session_claims(handler)
        if claims is None:
            return False          # roles(None) 은 부르지 않는다: 로컬 모드용이라 항상 참이다
        return modules.roles(claims)[0] is True
    return modules.roles(None)[0] is True


def forbidden_text(modules) -> str:
    """403 의 문장. 화면의 안내와 같이 설치 권한 그룹의 이름을 적는다 (모듈 설정이 다른 이름을 쓰면 그 이름)."""
    groups = getattr(modules, "groups", None)
    name = groups.get("installer") if isinstance(groups, dict) else None
    if not isinstance(name, str) or not GROUP_RE.fullmatch(name):
        name = DEFAULT_INSTALLER_GROUP
    return f"AI 스택을 배포·제거할 권한이 없습니다 ({name} 그룹 사용자만 할 수 있습니다)."


def read_body(handler) -> dict:
    """POST 본문 (server.Handler._body: 16 KiB 상한, application/json, 객체만). 읽지 못하면 연결을 닫게 하고 bad_request."""
    try:
        lengths = handler.headers.get_all("Content-Length") or []
        if len(lengths) > 1 or handler.headers.get("Transfer-Encoding") \
                or (lengths and not LENGTH_RE.fullmatch(lengths[0].strip())):
            raise ValueError("request framing")
        body = handler._body()
        if not isinstance(body, dict):
            raise ValueError("object required")
        return body
    except ValueError:                    # json.JSONDecodeError, UnicodeDecodeError 포함
        handler.close_connection = True   # 읽지 않은 본문이 다음 요청으로 넘어가지 않게
        raise Reply("bad_request", "요청 본문 형식이 올바르지 않습니다.") from None
    except Exception:
        handler.close_connection = True
        raise


def _aws_name(value: str) -> bool:
    return bool(AWS_NAME_RE.fullmatch(value)) and not DIGITS12_RE.search(value)


def _aws_failure(detail: str) -> Reply:
    """aws_error 응답. 연산 이름과 오류 코드는 문장에도 넣는다: 화면은 문장만 보여 준다 (무엇이 거부됐는지 알 수 있게)."""
    return Reply("aws_error", f"AWS 호출에 실패했습니다 ({detail}).", {"detail": detail})


def aws_reply(error):
    """AWS 호출 실패 → aws_error (연산 이름과 오류 코드만). AWS 오류가 아니면 None."""
    text = getattr(error, "text", None)
    if type(error).__name__ == "AwsError" and isinstance(text, str):          # aideploy.discovery.AwsError
        safe = DETAIL_RE.fullmatch(text) and not DIGITS12_RE.search(text)
        return _aws_failure(text if safe else "Error")
    operation, response = getattr(error, "operation_name", None), getattr(error, "response", None)
    if isinstance(operation, str) and isinstance(response, dict):             # botocore ClientError
        code = str((response.get("Error") or {}).get("Code") or "")
        operation = operation if _aws_name(operation) else "Operation"
        return _aws_failure(f"{operation}: {code if _aws_name(code) else 'Error'}")
    if any(base.__name__ == "BotoCoreError" for base in type(error).__mro__):
        # 응답을 받지 못한 AWS 호출 (연결 실패, 시간 초과, 자격 증명 없음): 이것도 AWS 실패다. 종류 이름만 내보낸다
        name = type(error).__name__
        return _aws_failure(name if _aws_name(name) else "Error")
    return None


def scrub_arn_accounts(value):
    """문자열 안 ARN 의 계정 ID 자리를 *** 로. dict·list 는 안쪽까지."""
    if isinstance(value, str):
        return ARN_ACCOUNT_RE.sub("***", value)
    if isinstance(value, dict):
        return {key: scrub_arn_accounts(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub_arn_accounts(item) for item in value]
    return value


def _run(app, handler, method: str, path: str):
    body = None
    if method == "POST":
        body = read_body(handler)
    elif handler.headers.get("Transfer-Encoding") or (handler.headers.get("Content-Length") or "0").strip() != "0":
        handler.close_connection = True          # 본문이 딸린 GET: 본문을 읽지 않으므로 이 연결은 다시 쓰지 않는다
    if method == "POST" and app.web_mode and not handler.headers.get("Origin"):
        raise Reply("origin_required")
    route = match(method, path)
    if route is None:
        raise Reply("not_found")
    name, install, args = route
    if app.web_mode and session_claims(handler) is None:
        raise Reply("forbidden", forbidden_text(app.modules))      # 웹 모드인데 로그인 세션이 없다: 상태 조회도 주지 않는다
    allowed = can_install(handler, web_mode=app.web_mode, modules=app.modules)
    if install and not allowed:
        raise Reply("forbidden", forbidden_text(app.modules))
    action = getattr(app, ("post_" if method == "POST" else "get_") + name)
    return action(Request(handler, body, allowed), *args)


def _answer(app, handler, method: str, path: str):
    try:
        return _run(app, handler, method, path)
    except Reply as reply:
        return reply.status, reply.body()
    except (Exception, SystemExit) as error:
        reply = aws_reply(error)
        if reply is None:
            # 종류만 남긴다. 문장에는 ARN·호스트 이름이 들어 있을 수 있다
            app.log(f"[{datetime.now():%H:%M:%S}] ai-deploy {method} {path[:120]} failed: {type(error).__name__}")
            reply = Reply("internal")
        return reply.status, reply.body()


def dispatch(app, handler, method: str, path: str) -> None:
    """모든 /api/ai-deploy/* 요청의 공통 틀. 예외를 내지 않는다."""
    try:
        try:
            status, body = _answer(app, handler, method, path)
            body = app.scrub(body)
        except (Exception, SystemExit):
            status, body = STATUS["internal"], Reply("internal").body()
        handler._json(status, body)
    except (Exception, SystemExit):      # 응답을 보내는 도중 끊긴 연결
        try:
            handler.close_connection = True
        except Exception:                # noqa: BLE001
            pass
