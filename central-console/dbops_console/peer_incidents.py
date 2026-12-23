"""Optional bridge from the central console to the Workshop incident console backend.

Reuses ai-agent/console/server.py (Backend) and agent_api.py unchanged. Nothing is imported and no AWS
call is made until enable_live is set and the first request arrives. When the source tree is absent
(Production ships no ai-agent/console) or Backend() fails, every call answers 503 instead of a substitute.
"""
import importlib.util
import json
import math
import re
import sys
import threading
import time
from pathlib import Path
from .auth import require
from .errors import ConsoleError

SOURCES = ("ai-agent/console/server.py", "ai-agent/console/agent_api.py", "ai-agent/console/tool_view.py",
           "ai-agent/console/web_auth.py", "ai-agent/console/module_gateway.py", "ai-agent/workflow/src/cognito_jwt.py",
           "ai-agent/workflow/src/checks.py", "ai-agent/harness-project/prompts/ask.md")
# server.py 가 이름으로 import 하는 같은 폴더 모듈. sys.path 를 바꾸지 않고 파일 경로로 먼저 올린다.
SIBLINGS = ("agent_api", "tool_view", "web_auth", "module_gateway")
RETRY_SECONDS = 30
SSE_CONTENT_TYPE = "text/event-stream; charset=utf-8"
_EXC_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,80}")

_ID = r"([^/]{1,100})"
GET_ROUTES = (
    ("config", re.compile(r"/api/config")),
    ("fleet", re.compile(r"/api/fleet")),
    ("incidents", re.compile(r"/api/incidents")),
    ("health", re.compile(r"/api/targets/([A-Za-z0-9-]{1,63})/health")),
    ("metrics", re.compile(r"/api/incidents/" + _ID + r"/metrics")),
    ("session", re.compile(r"/api/incidents/" + _ID + r"/steps/(S[1-9])/session")),
    ("stream", re.compile(r"/api/incidents/" + _ID + r"/stream")),
    ("incident", re.compile(r"/api/incidents/" + _ID)),
)
# name -> (pattern, central permission, needs both live flags, success status)
POST_ROUTES = (
    ("triage", re.compile(r"/api/triage"), "read", False, 200),
    ("start", re.compile(r"/api/incidents"), "refresh", True, 202),
    ("steer", re.compile(r"/api/incidents/" + _ID + r"/steer"), "refresh", True, 200),
    ("ask", re.compile(r"/api/incidents/" + _ID + r"/ask"), "refresh", True, 200),
    ("approval", re.compile(r"/api/incidents/" + _ID + r"/approval"), "approve", True, 200),
)
POST_FIELDS = {"triage": ({"text"}, set()), "start": ({"target_id"}, {"symptom", "language"}), "steer": ({"text"}, set()),
               "ask": ({"question"}, {"language"}), "approval": ({"decisions"}, {"comment"})}
#: the language an investigation or an answer is written in (the screen language of the person who asks)
LANGUAGES = ("ko", "en")


class SseBody:
    """A complete text/event-stream body; the central server sends it as one Content-Length response."""
    content_type = SSE_CONTENT_TYPE

    def __init__(self, events):
        self.events = list(events)
        self.data = b"".join(
            f"event: {name}\ndata: {json.dumps(_finite(data), ensure_ascii=False, default=str)}\n\n".encode("utf-8")
            for name, data in self.events)


def _finite(value):
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {k: _finite(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite(v) for v in value]
    return value


def _jsonable(value):
    """Matches the original json.dumps(default=str), and keeps the central allow_nan=False encoder working."""
    return _finite(json.loads(json.dumps(value, ensure_ascii=False, default=str, allow_nan=True)))


def _masked(events):
    """agent_api error events carry raw exception text; keep only the leading exception type."""
    out = []
    for name, data in events:
        if name == "error":
            head = str((data or {}).get("error", "")).split(":", 1)[0].strip()
            kind = head if _EXC_NAME.fullmatch(head) else None
            data = {"error": f"후속 질문 실패({kind})." if kind else "후속 질문 실패."}
        out.append((name, data))
    return out


def _unavailable(message):
    return ConsoleError("peer_unavailable", message, 503)


def _not_found():
    return ConsoleError("not_found", "페이지를 찾을 수 없습니다.", 404)


class PeerIncidents:
    def __init__(self, repo, *, enable_live=False, enable_live_writes=False, backend_factory=None, clock=time.monotonic):
        self.repo = Path(repo)
        self.enable_live = bool(enable_live)
        self.enable_live_writes = bool(enable_live_writes) and self.enable_live
        self._factory = backend_factory
        self._clock = clock
        self._lock = threading.Lock()
        self._module = None
        self._backend = None
        self._failed_at = None
        self._failure = None

    def status(self):
        if not self.enable_live:
            state = "disabled"
        elif self._missing_sources():
            state = "source_missing"
        elif self._backend is not None:
            state = "connected"
        elif self._failed_at is not None:
            state = "failed"
        else:
            state = "not_connected"
        out = {"state": state, "writes_enabled": self.enable_live_writes, "source": SOURCES[0],
               "stream": "unsupported_polling_fallback", "ask": "buffered_sse"}
        if state == "failed":
            out["reason"] = self._failure
        return out

    def status_for(self, path, method="GET"):
        if method == "POST":
            for _, pattern, _, _, code in POST_ROUTES:
                if pattern.fullmatch(path):
                    return code
        return 200

    def _missing_sources(self):
        return [p for p in SOURCES if not (self.repo / p).is_file()]

    def _load_module(self):
        console = self.repo / "ai-agent" / "console"
        for name in SIBLINGS:
            path = (console / (name + ".py")).resolve()
            loaded = sys.modules.get(name)
            if loaded is not None and Path(getattr(loaded, "__file__", "") or "").resolve() != path:
                raise RuntimeError(f"다른 {name} 모듈이 이미 로드되어 있습니다")
            if loaded is None:
                spec = importlib.util.spec_from_file_location(name, path)
                loaded = importlib.util.module_from_spec(spec)
                sys.modules[name] = loaded
                try:
                    spec.loader.exec_module(loaded)
                except BaseException:
                    sys.modules.pop(name, None)
                    raise
        spec = importlib.util.spec_from_file_location("dbops_peer_incident_server", console / "server.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def _connect(self):
        if not self.enable_live:
            raise _unavailable("인시던트 연결은 --enable-live 로 시작한 경우에만 사용할 수 있습니다.")
        missing = self._missing_sources()
        if missing:
            raise _unavailable("이 저장소에는 인시던트 콘솔 백엔드가 없습니다: " + ", ".join(missing))
        with self._lock:
            if self._backend is not None:
                return self._module, self._backend
            if self._failed_at is not None and self._clock() - self._failed_at < RETRY_SECONDS:
                raise _unavailable(f"인시던트 백엔드 연결 실패({self._failure}). 잠시 후 다시 시도하세요.")
            try:
                module = self._load_module()
                backend = self._factory(module) if self._factory else module.Backend()
            except (Exception, SystemExit) as exc:
                self._failed_at = self._clock()
                self._failure = type(exc).__name__
                raise _unavailable(f"인시던트 백엔드 연결 실패({self._failure}). 서버의 AWS 자격 증명과 에이전트 스택 Export 를 확인하세요.") from None
            self._module, self._backend, self._failed_at, self._failure = module, backend, None, None
            return module, backend

    @staticmethod
    def _call(fn, *args):
        try:
            return fn(*args)
        except ConsoleError:
            raise
        except ValueError as exc:
            raise ConsoleError("invalid_request", f"요청 값이 올바르지 않습니다({type(exc).__name__}).") from None
        except Exception as exc:
            raise ConsoleError("peer_backend_error", f"인시던트 백엔드 호출 실패({type(exc).__name__}).", 502) from None

    @staticmethod
    def _incident_id(module, value):
        if not module.INC_RE.match(value):
            raise _not_found()
        return value

    def dispatch_get(self, path, query, user):
        require(user, "read")
        for name, pattern in GET_ROUTES:
            match = pattern.fullmatch(path)
            if match:
                break
        else:
            raise _not_found()
        if name == "stream":
            raise ConsoleError("peer_stream_unsupported", "실시간 스트림은 중앙 콘솔에서 지원하지 않습니다. 상세 조회를 주기적으로 다시 읽으세요.", 501)
        module, be = self._connect()
        if name == "config":
            return _jsonable({"region": module.REGION, "account": be.me["Account"], "caller": be.me["Arn"],
                              "state_machine": be.state_machine.split(":")[-1], "lab_enabled": False})
        if name == "fleet":
            return _jsonable(self._call(be.fleet))
        if name == "incidents":
            return _jsonable(self._call(be.incidents))
        if name == "health":
            target = match[1]
            if target not in {t["target_id"] for t in be.targets}:
                raise ConsoleError("not_found", "관리 대상이 아닙니다.", 404)
            engine, ctx = self._call(be.health_ctx, target)
            return _jsonable(module._plain(self._call(be.agent.live_health, target, engine, ctx)))
        incident_id = self._incident_id(module, match[1])
        if name == "session":
            return _jsonable(self._call(be.step_session, incident_id, match[2]))
        if name == "metrics":
            checks = (query or {}).get("check") or []
            if len(checks) != 1 or not module.CHECK_RE.match(checks[0]):
                raise ConsoleError("invalid_query", "check 형식 오류")
            data = self._call(be.incident, incident_id)
            if not data:
                raise _not_found()
            return _jsonable(self._call(be.agent.metric_series, data, checks[0]))
        data = self._call(be.incident, incident_id)
        if not data:
            raise _not_found()
        return _jsonable(data)

    def dispatch_post(self, path, doc, user):
        for name, pattern, permission, writes, _ in POST_ROUTES:
            match = pattern.fullmatch(path)
            if match:
                break
        else:
            raise _not_found()
        require(user, permission)
        if not isinstance(doc, dict):
            raise ConsoleError("invalid_json", "JSON 객체가 필요합니다.")
        required, optional = POST_FIELDS[name]
        if not required <= set(doc) <= required | optional:
            raise ConsoleError("invalid_request", "허용 필드: " + ", ".join(sorted(required | optional)))
        if writes and not self.enable_live_writes:
            raise ConsoleError("live_writes_required", "운영 쓰기는 --enable-live 와 --enable-live-writes 로 시작한 경우에만 허용합니다.", 403)
        module, be = self._connect()
        if name == "triage":
            text = self._text(doc["text"], "text", 0, None)[:module.MAX_SYMPTOM]
            return _jsonable(module.agent_api.triage(text, be.targets))
        if name == "start":
            target = self._text(doc["target_id"], "target_id", 1, 200)
            symptom = self._text(doc.get("symptom", ""), "symptom", 0, None).strip()[:module.MAX_SYMPTOM]
            if target not in {t["target_id"] for t in be.targets}:
                raise ConsoleError("invalid_request", "관리 대상이 아닙니다")
            language = {"language": doc["language"]} if doc.get("language") in LANGUAGES else {}
            return _jsonable(self._call(lambda: be.start(target, symptom, be.me["Arn"], **language)))
        incident_id = self._incident_id(module, match[1])
        if name == "steer":
            text = self._text(doc["text"], "text", 1, 1000)
            return _jsonable(self._call(be.agent.add_steer, incident_id, text, be.me["Arn"]))
        if name == "ask":
            question = self._text(doc["question"], "question", 1, module.agent_api.MAX_QUESTION)
            data = self._call(be.incident, incident_id)
            if not data:
                raise _not_found()
            language = {"language": doc["language"]} if doc.get("language") in LANGUAGES else {}
            return SseBody(_masked(self._call(lambda: list(be.agent.ask(data, question, be.me["Arn"], **language)))))
        raw = doc["decisions"]
        if not isinstance(raw, dict) or len(raw) > 9:
            raise ConsoleError("invalid_request", "decisions 형식 오류")
        if any(not module.STEP_RE.match(str(k)) or v not in ("approve", "reject") for k, v in raw.items()):
            raise ConsoleError("invalid_request", "decisions 형식 오류")
        comment = self._text(doc.get("comment", ""), "comment", 0, None)[:1000]
        return _jsonable(self._call(be.approve, incident_id, dict(raw), comment))

    @staticmethod
    def _text(value, field, low, high):
        if not isinstance(value, str):
            raise ConsoleError("invalid_request", f"{field} 는 문자열이어야 합니다.")
        size = len(value.strip()) if low else len(value)
        if size < low or (high is not None and size > high):
            raise ConsoleError("invalid_request", f"{field} 는 {low}~{high}자" if high else f"{field} 가 필요합니다.")
        return value.strip() if low else value
