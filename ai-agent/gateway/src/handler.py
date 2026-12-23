"""
AgentCore Gateway Lambda 타깃 핸들러 (읽기 전용 진단 도구).

요청 흐름:
  Harness → Gateway(IAM SigV4) → 이 Lambda
    event   : 도구 입력 인자 (JSON object)
    context : client_context.custom["bedrockAgentCoreToolName"] = "<target>___<tool>"

보안 처리 (LLM 판단과 무관하게 서버에서 강제):
  1. tool_registry.TOOLS 에 있는 도구만 실행
  2. 함수 시그니처에 없는 인자, 숨김 인자(region, amp_endpoint 등, 도구별 로컬 추가 인자) 거부
  3. 대상 리소스 인자는 Workshop 허용 목록(config/allowed_resources.json)으로 제한
  4. DB 직접 조회 도구는 db_identifier 를 필수로 받아 호출마다 대상 결속(action_guard.bind_target)
     → credential 은 db_config.yaml targets 매핑에서만 결정 (fallback 없음)
  5. Lambda 실행 환경이 재사용돼도 이전 호출의 결속이 남지 않도록 호출 전후 초기화
"""

import importlib
import inspect
import json
import logging
import os
from typing import Any

from security import action_guard, target_registry
from tool_registry import ALLOWED_LOG_GROUP_PREFIXES, SCOPE_ARGS, TOOLS, hidden_args

logger = logging.getLogger()
logger.setLevel(logging.INFO)

_ALLOWED_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config", "allowed_resources.json")
with open(_ALLOWED_PATH, encoding="utf-8") as _f:
    _ALLOWED = json.load(_f)
ALLOWED_IDS: set[str] = set(_ALLOWED.get("resource_ids", []))
DB_TARGETS: dict[str, str] = _ALLOWED.get("db_targets", {})  # 직접 조회 가능 식별자 → 엔진


def _allowed() -> tuple[set[str], dict[str, str]]:
    """지금 허용하는 대상. 꾸러미의 목록에, 실행 중에 읽는 대상 목록(AIOPS_TARGETS_S3)을 더한다.

    목록 설정이 없으면 꾸러미의 것만 쓴다 (예전 동작). 같은 식별자가 양쪽에 있으면 꾸러미의 엔진이 우선한다.
    """
    if not target_registry.configured():
        return ALLOWED_IDS, DB_TARGETS
    direct, ids = target_registry.allowed_resources()
    return ALLOWED_IDS | ids, {**direct, **DB_TARGETS}


def _tool_name(context: Any) -> str:
    """Gateway 가 붙인 '<target>___' 접두사를 제거한 도구 이름."""
    custom = getattr(getattr(context, "client_context", None), "custom", None) or {}
    name = custom.get("bedrockAgentCoreToolName", "")
    return name.split("___", 1)[1] if "___" in name else name


def _json_safe(value: Any) -> Any:
    """datetime / Decimal 등을 문자열로 변환해 JSON 직렬화 가능하게 만듭니다."""
    return json.loads(json.dumps(value, default=str, ensure_ascii=False))


# 도구 결과 크기 상한. 결과 전체가 매 턴 모델 입력에 다시 들어가므로 입력 토큰을 좌우한다
#   (S1 관찰: MySQL 조사 1회 입력 79만 토큰). 넘으면 가장 큰 목록부터 줄이고 줄인 사실을 결과에 표시한다.
MAX_RESULT_CHARS = int(os.environ.get("MAX_RESULT_CHARS", "12000"))
MAX_STR_CHARS = 1500


def _size(v: Any) -> int:
    return len(json.dumps(v, ensure_ascii=False))


def _clip_strings(v: Any) -> Any:
    if isinstance(v, str):
        return v if len(v) <= MAX_STR_CHARS else v[:MAX_STR_CHARS] + f"…(+{len(v) - MAX_STR_CHARS}자 생략)"
    if isinstance(v, list):
        return [_clip_strings(x) for x in v]
    if isinstance(v, dict):
        return {k: _clip_strings(x) for k, x in v.items()}
    return v


def _largest_list(v: Any, path=()) -> tuple[tuple, int]:
    """가장 큰(직렬화 크기 기준) 목록의 경로."""
    best, best_size = (), 0
    if isinstance(v, list) and len(v) > 1:
        best, best_size = path, _size(v)
    children = v.items() if isinstance(v, dict) else enumerate(v) if isinstance(v, list) else []
    for k, x in children:
        p, sz = _largest_list(x, path + (k,))
        if sz > best_size:
            best, best_size = p, sz
    return best, best_size


def _cap(result: Any) -> Any:
    if _size(result) <= MAX_RESULT_CHARS:
        return result
    result = _clip_strings(result)
    notes = []
    for _ in range(30):
        if _size(result) <= MAX_RESULT_CHARS:
            break
        path, _sz = _largest_list(result)
        if not path and not isinstance(result, list):
            break
        parent = result
        for k in path[:-1]:
            parent = parent[k]
        lst = parent[path[-1]] if path else result
        keep = max(1, len(lst) // 2)
        notes.append(f"{'.'.join(map(str, path)) or '(root)'}: {len(lst)}개 중 앞 {keep}개만")
        if path:
            parent[path[-1]] = lst[:keep]
        else:
            result = lst[:keep]
    # 목록이 아니라 키가 많은 dict 라 위에서 줄지 않은 경우: 가장 큰 dict 의 뒤쪽 키를 반씩 버린다
    for _ in range(30):
        if _size(result) <= MAX_RESULT_CHARS:
            break
        path, _sz = _largest_dict(result)
        node = result
        for k in path:
            node = node[k]
        keys = [k for k in node if k != "_truncated"]
        if len(keys) <= 1:
            break
        keep = max(1, len(keys) // 2)
        notes.append(f"{'.'.join(map(str, path)) or '(root)'}: 키 {len(keys)}개 중 앞 {keep}개만")
        for k in keys[keep:]:
            del node[k]
    # 그래도 넘으면 직렬화 문자열 앞부분만 (응답 크기 상한을 반드시 지킨다)
    if _size(result) > MAX_RESULT_CHARS:
        text = json.dumps(result, ensure_ascii=False)
        result = {"preview": text[: MAX_RESULT_CHARS - 400]}
        notes.append("구조를 줄여도 상한을 넘어 직렬화 앞부분만")
    if isinstance(result, dict):
        result["_truncated"] = {"limit_chars": MAX_RESULT_CHARS, "notes": notes[-5:],
                                "hint": "필요하면 limit 등 인자를 줄이거나 대상을 좁혀 다시 조회"}
    return result


def _largest_dict(v: Any, path=()) -> tuple[tuple, int]:
    """키가 2개 이상인 dict 중 가장 큰 것의 경로."""
    best, best_size = (), (_size(v) if isinstance(v, dict) and len(v) > 1 else 0)
    children = v.items() if isinstance(v, dict) else enumerate(v) if isinstance(v, list) else []
    for k, x in children:
        p, sz = _largest_dict(x, path + (k,))
        if sz > best_size:
            best, best_size = p, sz
    return best, best_size


def _reset_binding() -> None:
    # action_guard 는 Runtime 세션 단위 전역 결속을 전제로 한다.
    # Lambda 는 여러 사건이 같은 실행 환경을 재사용할 수 있으므로 호출 단위로 비운다.
    with action_guard._lock:  # noqa: SLF001 (공유 모듈을 고치지 않기 위한 의도적 접근)
        action_guard._bound = None  # noqa: SLF001


def _validate(name: str, spec, func, args: dict, allowed_ids: set[str] | None = None) -> str | None:
    """인자 검증. 문제가 있으면 오류 메시지 반환."""
    allowed_ids = ALLOWED_IDS if allowed_ids is None else allowed_ids
    params = inspect.signature(func).parameters
    allowed = set(params) - set(hidden_args(name))
    unknown = sorted(set(args) - allowed)
    if unknown:
        return f"지원하지 않는 인자: {unknown}. 허용: {sorted(allowed)}"
    for key in SCOPE_ARGS:
        value = args.get(key)
        if value and value not in allowed_ids:
            return f"'{value}' 는 관리 대상이 아닙니다 ({key}). 허용: {sorted(allowed_ids)}"
    log_group = args.get("log_group")
    if log_group and not str(log_group).startswith(ALLOWED_LOG_GROUP_PREFIXES):
        return f"log_group 은 {ALLOWED_LOG_GROUP_PREFIXES} 로 시작해야 합니다"
    return None


def lambda_handler(event: dict, context: Any) -> dict:
    name = _tool_name(context)
    args = dict(event) if isinstance(event, dict) else {}
    logger.info(json.dumps({"tool": name, "arg_keys": sorted(args)}))

    spec = TOOLS.get(name)
    if not spec:
        return {"error": f"알 수 없는 도구: '{name}'"}

    allowed_ids, db_targets = _allowed()
    target, database = None, None
    if spec.engine:
        # PostgreSQL 직접 조회 도구의 선택 인자: 접속할 데이터베이스 (없으면 postgres). 형식은 결속할 때 확인한다
        database = (args.pop("database", None) or None) if spec.engine == "postgresql" else None
        target = args.pop("db_identifier", "")
        engine = db_targets.get(target)
        if not target or engine is None:
            allowed = sorted(k for k, v in db_targets.items() if v == spec.engine)
            return {"error": f"db_identifier 가 필요합니다. 이 도구({spec.engine})의 허용 값: {allowed}"}
        if engine != spec.engine:
            return {"error": f"'{target}' 는 {engine} 대상입니다. {spec.engine} 도구로 조회할 수 없습니다."}

    func = getattr(importlib.import_module(spec.module), spec.func)
    error = _validate(name, spec, func, args, allowed_ids)
    if error:
        return {"error": error}

    _reset_binding()
    try:
        if target:
            action_guard.bind_target(target, spec.engine, database=database)
        result = _json_safe(func(**args))
        if database and isinstance(result, dict):
            result.setdefault("database", database)      # 어느 데이터베이스에서 본 결과인지 남긴다
        return _cap(result)
    except action_guard.GuardError as ge:
        return ge.to_result(name)
    except Exception as e:  # 도구 오류는 에이전트가 판단할 수 있도록 결과로 반환
        logger.exception("tool failed: %s", name)
        return {"error": f"{type(e).__name__}: {e}", "tool": name}
    finally:
        _reset_binding()
