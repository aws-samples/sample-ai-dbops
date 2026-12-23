"""등록된 읽기 전용 진단 도구를 '어댑터 소비자' 경로에서 쓰게 하는 얇은 라우터.

왜 필요한가
-----------
레지스트리/MCP 등록은 도구를 **이름**으로 노출한다. 반면 evidence/baseline 쪽 소비자는
``get_diagnostic_tools(engine, db_identifier).<check>()`` 형태의 고정된 체크 이름으로
증거를 요구한다. 이 모듈이 그 두 이름 공간을 잇는다. 라우트가 없으면 조용히 비는 대신
``UNSUPPORTED`` / ``NO_DIRECT_ADAPTER`` 로 말한다.

이 모듈이 하지 않는 것
----------------------
* 쓰기·실행(KILL/DDL/설정 변경)·승인 요청: 라우트 대상은 allowlist 에 적은 읽기 전용 도구뿐이다.
* opt-in 자동 활성화: 도구에 인자를 **하나도** 넘기지 않는다. opt-in 경로는 호출자가
  원 도구를 직접 쓰거나 환경 가드를 켜야 하고, 여기서는 도구가 돌려준
  ``OPT_IN_REQUIRED`` 를 그대로 전달한다.
* 결측/오류를 0·빈 성공으로 바꾸기: 상태가 OK 가 아니면 상태와 ``reason_code`` 를 보존한다.
* 타깃 바인딩 없이 드라이버/네트워크 접근: 바인딩이 없으면 도구를 **import 조차 하지 않고**
  ``BLOCKED`` / ``NO_BOUND_TARGET`` 을 돌려준다.

반환 계약
---------
``{"status", "reason_code", "rows", "rows_total", "truncated", "source", "check",
  "engine", "db_identifier", "observed_at", "count", "count_semantics",
  "snapshot_only", "read_only", "read_only_verified", "opt_in_arguments_passed",
  "adapter_revision", "payload_status", "detail"}``

``source`` 는 실제로 import·호출한 모듈/함수에서 조립한다(선언값을 그대로 베끼지 않는다).
라우트 선언과 실제 해석 결과가 다르면 ``ERROR`` / ``SOURCE_MISMATCH`` 다.
"""
from __future__ import annotations

import importlib

ADAPTER_REVISION = "adapters-2026-11-05"

#: 체크 이름 -> (모듈 단문, 함수명, payload 안의 행 키, 스냅샷 전용 여부)
_ROUTES = {
    "mysql": {
        "get_metadata_lock_waits": ("mysql_diagnostic_tools",
                                    "get_mysql_metadata_lock_detail", "pairs", False),
    },
    "valkey": {
        "get_memory_info": ("redis_readonly_evidence",
                            "get_redis_runtime_evidence", "rows", True),
        "get_replication_status": ("redis_readonly_evidence",
                                   "get_redis_runtime_evidence", "rows", True),
        "get_client_list": ("redis_readonly_evidence",
                            "get_redis_client_evidence", "rows", False),
    },
}

#: 읽기 전용 allowlist. 여기에 없는 모듈/함수는 라우트 표가 바뀌어도 호출하지 않는다.
_READ_ONLY_ALLOWLIST = {
    "mysql_diagnostic_tools": frozenset({"get_mysql_metadata_lock_detail"}),
    "redis_readonly_evidence": frozenset({"get_redis_runtime_evidence",
                                          "get_redis_client_evidence"}),
}

#: 엔진 별칭 -> 라우트 표 키
_ENGINE_ALIASES = {
    "mysql": "mysql", "aurora-mysql": "mysql", "aurora_mysql": "mysql",
    "rds-mysql": "mysql", "mariadb": "mysql",
    "valkey": "valkey", "redis": "valkey", "elasticache": "valkey",
    "elasticache-redis": "valkey", "elasticache-valkey": "valkey",
}

#: 어댑터가 한 번에 돌려주는 행 수 상한. 넘으면 지우지 않고 truncated 로 공시한다.
_MAX_ROWS = 200

#: 원 도구가 돌려주는 상태 어휘. 모르는 값은 감추지 않고 UNKNOWN_STATUS 로 올린다.
_PASSTHROUGH_STATUS = frozenset({
    "OK", "PARTIAL", "TRUNCATED", "NO_DATA", "NOT_OBSERVED", "NOT_INSTRUMENTED",
    "NOT_SUPPORTED", "UNSUPPORTED", "ERROR", "PERMISSION_DENIED", "BLOCKED",
    "OPT_IN_REQUIRED", "INVALID_ARGUMENT", "UNAVAILABLE",
})

_OK_STATUS = frozenset({"OK", "PARTIAL", "TRUNCATED"})


def _unwrap(function):
    """@tool 데코레이터 래퍼를 벗겨 실제 호출 대상을 찾는다(원 객체는 바꾸지 않는다)."""
    seen = set()
    current = function
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if callable(current) and getattr(current, "__module__", "").startswith("tools"):
            if not any(hasattr(current, name) for name in ("__wrapped__", "func", "_func")):
                return current
        nxt = None
        for name in ("__wrapped__", "func", "_func", "original", "fn", "_fn", "callable"):
            candidate = getattr(current, name, None)
            if callable(candidate):
                nxt = candidate
                break
        if nxt is None:
            return current
        current = nxt
    return current


def _blank(check, engine, db_identifier, route=None):
    module_name, function_name, rows_key, snapshot_only = route or (None, None, None, False)
    return {
        "status": None, "reason_code": None, "rows": [], "rows_total": 0,
        "truncated": False,
        "source": ("tools.%s.%s" % (module_name, function_name)) if route else None,
        "declared_source": ("tools.%s.%s" % (module_name, function_name)) if route else None,
        "check": check, "engine": engine, "db_identifier": db_identifier,
        "observed_at": None, "count": None, "count_semantics": "COUNT_NOT_REPORTED",
        "snapshot_only": bool(snapshot_only), "rows_key": rows_key,
        "read_only": True, "read_only_verified": False,
        "opt_in_arguments_passed": [], "adapter_revision": ADAPTER_REVISION,
        "payload_status": None, "detail": {},
    }


def _fail(check, engine, db_identifier, status, reason_code, route=None, detail=None):
    out = _blank(check, engine, db_identifier, route)
    out["status"] = status
    out["reason_code"] = reason_code
    if detail:
        out["detail"] = detail
    return out


def _bound_target():
    """security.action_guard 의 현재 바인딩을 호출 시점에 읽는다.

    (import 실패/미바인딩을 구분한다 — 둘 다 BLOCKED 이지만 reason_code 가 다르다.)
    """
    try:
        guard = importlib.import_module("security.action_guard")
    except Exception as exc:  # 바인딩 소스를 못 읽으면 '바인딩 없음' 으로 단정하지 않는다
        return None, "TARGET_BINDING_UNAVAILABLE", {"error": type(exc).__name__}
    getter = getattr(guard, "current_target", None)
    if not callable(getter):
        return None, "TARGET_BINDING_UNAVAILABLE", {"error": "NO_CURRENT_TARGET_API"}
    try:
        target = getter()
    except Exception as exc:
        return None, "TARGET_BINDING_UNAVAILABLE", {"error": type(exc).__name__}
    if not isinstance(target, dict) or not target.get("db_identifier"):
        return None, "NO_BOUND_TARGET", {}
    return target, None, {}


def _verify_read_only(module_name, function_name):
    """체크인된 registry manifest 로 읽기 전용 여부를 교차 확인한다(가능할 때만)."""
    try:
        registry = importlib.import_module("diagnostics").load_registry()
        for spec in registry.list_tools():
            if spec.function == function_name and spec.module.endswith(module_name):
                return bool(spec.read_only), None
        return False, "NOT_REGISTERED"
    except Exception as exc:
        return None, type(exc).__name__


def _count_from(payload, rows, semantics):
    if semantics == "NOT_A_COUNT_METRIC":
        return None, semantics
    for key in ("count", "returned", "row_count"):
        value = payload.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            return value, semantics if semantics else "ROWS_RETURNED"
    if semantics:
        return None, semantics
    return None, "COUNT_NOT_REPORTED"


def _project(check, engine, db_identifier, route, module, function, payload):
    module_name, function_name, rows_key, snapshot_only = route
    out = _blank(check, engine, db_identifier, route)
    resolved_module = getattr(module, "__name__", None)
    resolved_function = getattr(_unwrap(function), "__name__", None) or function_name
    out["source"] = "%s.%s" % (resolved_module, resolved_function)
    if (resolved_module != "tools.%s" % module_name
            or resolved_function != function_name):
        out["status"] = "ERROR"
        out["reason_code"] = "SOURCE_MISMATCH"
        out["detail"] = {"declared": out["declared_source"], "resolved": out["source"]}
        return out
    if not isinstance(payload, dict):
        out["status"] = "ERROR"
        out["reason_code"] = "PAYLOAD_NOT_A_MAPPING"
        out["detail"] = {"payload_type": type(payload).__name__}
        return out

    payload_status = payload.get("status")
    out["payload_status"] = payload_status
    out["observed_at"] = payload.get("observed_at")
    semantics = payload.get("count_semantics")
    reason = payload.get("reason_code")

    if payload_status not in _PASSTHROUGH_STATUS:
        out["status"] = "ERROR"
        out["reason_code"] = "UNKNOWN_STATUS"
        out["detail"] = {"payload_status": payload_status}
        return out

    if payload_status not in _OK_STATUS:
        # 결측/거부/opt-in 은 빈 성공으로 바꾸지 않는다. 상태와 사유를 그대로 올린다.
        out["status"] = payload_status
        out["reason_code"] = reason or payload_status
        out["count_semantics"] = semantics or "COUNT_NOT_REPORTED"
        return out

    if rows_key not in payload:
        out["status"] = "ERROR"
        out["reason_code"] = "ROWS_KEY_MISSING"
        out["detail"] = {"expected_rows_key": rows_key,
                         "payload_keys": sorted(k for k in payload if isinstance(k, str))[:40]}
        return out
    rows = payload.get(rows_key)
    if not isinstance(rows, list):
        out["status"] = "ERROR"
        out["reason_code"] = "ROWS_NOT_A_LIST"
        out["detail"] = {"rows_type": type(rows).__name__}
        return out

    out["rows_total"] = len(rows)
    if len(rows) > _MAX_ROWS:
        out["rows"] = rows[:_MAX_ROWS]
        out["truncated"] = True
        out["status"] = "TRUNCATED"
        out["reason_code"] = "ROW_CAP_APPLIED"
        out["detail"] = {"row_cap": _MAX_ROWS, "rows_total": len(rows)}
    else:
        out["rows"] = rows
        out["truncated"] = bool(payload.get("truncated"))
        out["status"] = payload_status
        out["reason_code"] = reason
    out["count"], out["count_semantics"] = _count_from(payload, out["rows"], semantics)
    return out


def _call_route(check, engine, db_identifier, route):
    module_name, function_name, _rows_key, _snapshot_only = route
    allowed = _READ_ONLY_ALLOWLIST.get(module_name)
    if not allowed or function_name not in allowed:
        return _fail(check, engine, db_identifier, "UNSUPPORTED",
                     "MODULE_NOT_ALLOWLISTED", route,
                     {"module": module_name, "function": function_name})

    target, binding_reason, binding_detail = _bound_target()
    if target is None:
        # 바인딩 전에는 드라이버/네트워크로 가는 어떤 경로도 열지 않는다.
        return _fail(check, engine, db_identifier, "BLOCKED",
                     binding_reason, route, binding_detail)

    # 등록 기준 읽기 전용 확인은 도구 모듈을 import 하기 **전에** 끝낸다. allowlist 는
    # 어댑터의 선언이고 이쪽은 체크인된 manifest 대조다 — 대조가 성립하지 않으면(미등록,
    # 레지스트리 적재 실패, 예외) 통과시키지 않는다(fail-closed).
    read_only, verify_error = _verify_read_only(module_name, function_name)
    if read_only is not True:
        return _fail(check, engine, db_identifier, "BLOCKED",
                     "NOT_READ_ONLY" if read_only is False else "READ_ONLY_UNVERIFIED",
                     route, {"registry": verify_error})

    try:
        module = importlib.import_module("tools.%s" % module_name)
    except Exception as exc:
        return _fail(check, engine, db_identifier, "ERROR", "MODULE_IMPORT_FAILED",
                     route, {"error": type(exc).__name__})
    function = getattr(module, function_name, None)
    if not callable(function):
        return _fail(check, engine, db_identifier, "ERROR", "FUNCTION_NOT_FOUND", route)

    try:
        # 인자를 넘기지 않는다 — opt-in 을 어댑터가 켜지 않기 위한 의도적 제약이다.
        payload = _unwrap(function)()
    except Exception as exc:
        return _fail(check, engine, db_identifier, "ERROR", "TOOL_RAISED", route,
                     {"error": type(exc).__name__})

    out = _project(check, engine, db_identifier, route, module, function, payload)
    out["read_only_verified"] = True
    out["db_identifier"] = target.get("db_identifier") or db_identifier
    return out


class _AdapterApi:
    """``get_diagnostic_tools`` 가 돌려주는 체크 이름 공간."""

    def __init__(self, engine, db_identifier):
        self.engine = engine
        self.db_identifier = db_identifier
        self.routes = _ROUTES.get(_ENGINE_ALIASES.get(str(engine or "").lower(), ""), {})

    def __repr__(self):  # pragma: no cover - 진단 편의
        return "<diagnostic adapter engine=%r target=%r checks=%d>" % (
            self.engine, self.db_identifier, len(self.routes))

    def available_checks(self):
        return sorted(self.routes)

    def __getattr__(self, check):
        if check.startswith("_"):
            raise AttributeError(check)
        route = self.routes.get(check)
        if route is None:
            def unsupported(*_args, **_kwargs):
                return _fail(check, self.engine, self.db_identifier,
                             "UNSUPPORTED", "NO_DIRECT_ADAPTER", None,
                             {"available_checks": self.available_checks()})
            unsupported.__name__ = check
            return unsupported

        def run(*_args, **_kwargs):
            if _args or _kwargs:
                return _fail(check, self.engine, self.db_identifier, "INVALID_ARGUMENT",
                             "ADAPTER_TAKES_NO_ARGUMENTS", route)
            return _call_route(check, self.engine, self.db_identifier, route)
        run.__name__ = check
        return run


def get_diagnostic_tools(engine, db_identifier):
    """엔진/대상에 대한 어댑터 체크 이름 공간을 돌려준다(도구 호출은 지연된다)."""
    return _AdapterApi(engine, db_identifier)
