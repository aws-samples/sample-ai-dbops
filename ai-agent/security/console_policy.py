"""
console_policy.py — 중앙 콘솔 AI 조치 정책 오버레이 (제한 전용) / SSOT 보조 모듈

중앙 콘솔(central-console)에서 운영자가 액션별로 report_only / approval / auto 를
지정할 수 있게 하되, **기존 정책을 완화하는 방향으로는 절대 동작하지 않는다**.

설계 규칙 (중앙 콘솔 통합 작업 지시 기준 — 이 모듈이 지키는 불변식):
  1) 오버레이는 base 정책을 '제한'만 한다. auto 지정이 승인 필수 조치를 auto 로 올리지 못한다.
  2) [HUMAN_EXECUTION_ONLY] (security/human_only_guard.py) 와 정책 blocked 는 오버레이 대상이
     아니다(allowed_modes 가 빈 목록). 어떤 등급·모드·승인으로도 열리지 않는다.
  3) OPERATION_MODE=report_only 기본 동작, require_approval 의 필수 승인 소비는 그대로 유지된다.
  4) 구현되지 않은 액션(실제 도구 없음)은 선택 불가(allowed_modes=[]). YAML 에만 있는 액션을
     '지원'으로 표시하지 않는다 — implemented 는 ai-agent/tools/*.py 의 실제 게이트 호출을 스캔해 판정한다.
  5) 오버레이 파일은 런타임 env(AIOPS_CONSOLE_POLICY_FILE)로 '명시 주입'해야 적용된다.
     미설정이면 기존 동작이 100% 유지되고, 설정했는데 파일이 없거나 해석/검증에 실패하면
     fail-closed(ValueError → 호출부에서 차단)로 처리한다.

이 모듈은 순수 함수만 제공한다. import 시 부작용·네트워크·파일 쓰기가 없다.
"""
from __future__ import annotations

import ast
import os
import re
from pathlib import Path
from typing import Any

import yaml

# [HUMAN_EXECUTION_ONLY] 판정 SSOT. 패키지 임포트가 안 되는 파일 단위 로드 경로도 지원한다.
try:
    from security.human_only_guard import check_violation as _human_only_violation
    from security.human_only_guard import human_only_action_reason as _human_only_reason
except ImportError:  # pragma: no cover - 테스트 하네스/파일 단위 로드 폴백
    import importlib.util as _ilu

    _hog_path = Path(__file__).resolve().parent / "human_only_guard.py"
    _spec = _ilu.spec_from_file_location("_console_human_only_guard", _hog_path)
    _hog = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_hog)
    _human_only_violation = _hog.check_violation
    _human_only_reason = _hog.human_only_action_reason

#: 운영자가 콘솔에서 고를 수 있는 모드.
MODES = ("report_only", "approval", "auto")

#: 오버레이 파일 경로를 주입하는 런타임 환경변수(배포 시 명시 주입 필요).
CONSOLE_POLICY_ENV = "AIOPS_CONSOLE_POLICY_FILE"

#: 콘솔이 저장할 오버레이 파일의 레포 기준 상대 경로(저장은 서버가 한다. 이 모듈은 쓰지 않는다).
DEFAULT_OVERLAY_RELPATH = "ai-agent/config/console_action_overrides.yaml"


def default_overlay_path(repo: Any) -> "Path":
    """레포 기준 기본 오버레이 파일 경로. 파일을 만들지 않는다."""
    return Path(repo) / "ai-agent" / "config" / "console_action_overrides.yaml"


#: GuardError 코드 (action_guard 가 그대로 사용).
CODE_INVALID = "CONSOLE_POLICY_INVALID"
CODE_REPORT_ONLY = "CONSOLE_POLICY_REPORT_ONLY"
CODE_BLOCKED = "CONSOLE_POLICY_BLOCKED"

#: 모드/판정의 허용 강도. 작을수록 제한적. 오버레이는 min() 으로만 적용된다.
_PERMISSIVENESS = {"blocked": 0, "report_only": 1, "approval": 2, "auto": 3}

#: action_guard 판정 어휘 ↔ 모드.
_DECISION_TO_MODE = {"AUTO": "auto", "APPROVAL_REQUIRED": "approval", "BLOCKED": "blocked"}
_MODE_TO_DECISION = {"auto": "AUTO", "approval": "APPROVAL_REQUIRED",
                     "report_only": "REPORT_ONLY", "blocked": "BLOCKED"}

#: 엔진 정규화(policy_engine / action_guard 와 동일한 별칭 집합).
_ENGINE_ALIASES = {
    "aurora-postgresql": "postgresql", "aurora_postgresql": "postgresql", "postgres": "postgresql",
    "rds-postgresql": "postgresql", "aurora-mysql": "mysql", "aurora_mysql": "mysql",
    "rds-mysql": "mysql", "mariadb": "mysql", "valkey": "redis", "elasticache": "redis",
    "elasticache-redis": "redis", "elasticache-valkey": "redis", "rds-oracle": "oracle",
    "oracle-se2": "oracle", "oracle-ee": "oracle",
}

#: 오버레이에 쓸 수 있는 엔진 키(정규화 후). 그 외는 검증 실패(fail-closed).
KNOWN_ENGINES = ("postgresql", "mysql", "sqlserver", "oracle", "redis", "dynamodb")

#: 엔진 차원이 없는 WORKSHOP risk_levels 스키마에서 '엔진 미지정' 항목에 쓰는 표시값.
ENGINE_ANY = "any"

_ACTION_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")

#: 사람이 읽는 라벨. 없으면 액션명을 그대로 쓴다(없는 라벨을 꾸며내지 않는다).
_LABELS = {
    "ANALYZE": "통계 갱신(ANALYZE)",
    "ANALYZE_TABLE": "통계 갱신(ANALYZE TABLE)",
    "VACUUM": "VACUUM",
    "VACUUM_ANALYZE": "VACUUM ANALYZE",
    "VACUUM_FULL": "VACUUM FULL(전체 잠금)",
    "CREATE_INDEX": "인덱스 생성(잠금)",
    "CREATE_INDEX_CONCURRENTLY": "인덱스 생성(무중단)",
    "CREATE_INDEX_ONLINE": "인덱스 생성(ONLINE)",
    "REINDEX": "인덱스 재구성(잠금)",
    "REINDEX_CONCURRENTLY": "인덱스 재구성(무중단)",
    "REBUILD_INDEX": "인덱스 리빌드",
    "ALTER_ADD_INDEX_INPLACE": "인덱스 추가(INPLACE)",
    "ALTER_ADD_INDEX_COPY": "인덱스 추가(COPY)",
    "OPTIMIZE_TABLE": "테이블 최적화(OPTIMIZE TABLE)",
    "UPDATE_STATISTICS": "통계 갱신(UPDATE STATISTICS)",
    "KILL_SESSION": "세션 종료",
    "EXPLAIN": "실행계획 조회",
    "EXPLAIN_ANALYZE": "실행계획 실측(EXPLAIN ANALYZE)",
    "EXPLAIN_PLAN": "실행계획 조회(Oracle)",
}

#: 구현 여부 스캔 대상 — 실제 조치/진단 게이트 함수.
_GATE_FUNCTIONS = ("require_action_allowed", "require_approval")


class OverlayError(ValueError):
    """오버레이 문서/경로가 유효하지 않음. 호출부는 fail-closed 로 차단한다."""


# ─────────────────────────────────────────────────────────────────────────────
# 정규화
# ─────────────────────────────────────────────────────────────────────────────
def normalize_engine(engine: Any) -> str:
    e = str(engine or "").strip().lower()
    return _ENGINE_ALIASES.get(e, e)


def normalize_action(action: Any) -> str:
    return str(action or "").strip().upper()


def normalize_mode(mode: Any) -> str:
    m = str(mode or "").strip().lower()
    if m not in MODES:
        raise ValueError(f"알 수 없는 모드입니다: {mode!r} (허용: {', '.join(MODES)})")
    return m


def label_for(action: str) -> str:
    return _LABELS.get(normalize_action(action), normalize_action(action))


# ─────────────────────────────────────────────────────────────────────────────
# 구현 여부 (YAML 아니라 실제 도구 코드에서 유도)
# ─────────────────────────────────────────────────────────────────────────────
def _gate_calls(tree: ast.AST):
    """게이트 함수 호출 노드만 뽑는다. (함수명, Call) 쌍."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        if name in _GATE_FUNCTIONS:
            yield name, node


def _literal_strings(node: ast.AST) -> list[str]:
    """인자 노드에서 '실제 호출값이 될 수 있는' 문자열 리터럴.

    삼항식(IfExp)은 분기 양쪽 모두 실제로 전달되는 값이므로 둘 다 센다.
    변수·속성·함수 호출은 정적으로 알 수 없으므로 세지 않는다(없는 지원을 만들지 않는다).
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.IfExp):
        return _literal_strings(node.body) + _literal_strings(node.orelse)
    return []


def _gate_arguments(node: ast.Call) -> tuple[list[str], list[str]]:
    """게이트 호출의 (엔진 후보, 액션 후보).

    게이트 계약은 (engine, action, params=..., approval_id=...) 이다. 엔진·액션은
    앞의 두 위치 인자 또는 engine=/action= 키워드에서만 읽는다. params 딕셔너리의
    키("schema", "table", "sql" 등)는 조치 이름이 아니므로 보지 않는다.
    """
    engines = _literal_strings(node.args[0]) if node.args else []
    actions = _literal_strings(node.args[1]) if len(node.args) > 1 else []
    for keyword in node.keywords:
        if keyword.arg == "engine":
            engines += _literal_strings(keyword.value)
        elif keyword.arg == "action":
            actions += _literal_strings(keyword.value)
    return engines, actions


def implemented_actions(repo: Path | str) -> dict[tuple[str, str], dict]:
    """ai-agent/tools/*.py 의 게이트 호출부를 스캔해 실제 구현된 (엔진, 액션)을 모은다.

    YAML 분류가 아니라 '실행 경로가 실제 존재하는지'를 본다 — 콘솔이 없는 기능을
    지원한다고 표시하지 않도록 하는 단일 근거.

    스캔은 정규식이 아니라 AST 다. 괄호 안의 모든 문자열을 액션 후보로 보면 params
    딕셔너리의 키(schema/table/columns/sql/index_name/concurrently 등)가 조치로
    잘못 등록되고, 그 가짜 조치가 카탈로그를 채워 실제 조치를 가린다.

    해석되지 않는 파일(SyntaxError)은 건너뛴다 — 임포트조차 되지 않는 파일은 실행
    경로가 아니므로 지원으로 표시하지 않는다(fail-closed).

    Returns: {(engine, action): {"tools": [파일명...], "mandatory_approval": bool}}
    """
    tools_dir = Path(repo) / "ai-agent" / "tools"
    found: dict[tuple[str, str], dict] = {}
    if not tools_dir.is_dir():
        return found
    for path in sorted(tools_dir.glob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError, ValueError):
            continue
        for fn, call in _gate_calls(tree):
            engines, actions = _gate_arguments(call)
            for engine_literal in engines:
                engine = normalize_engine(engine_literal)
                if engine not in KNOWN_ENGINES:
                    continue
                for action_literal in actions:
                    # 액션 리터럴은 대문자 액션명 그대로여야 한다. 소문자 인자 이름을
                    # 대문자로 바꿔 액션으로 받아들이지 않는다.
                    if not _ACTION_RE.match(action_literal.strip()):
                        continue
                    action = normalize_action(action_literal)
                    entry = found.setdefault((engine, action),
                                             {"tools": [], "mandatory_approval": False})
                    if path.name not in entry["tools"]:
                        entry["tools"].append(path.name)
                    if fn == "require_approval":
                        entry["mandatory_approval"] = True
    return found


# ─────────────────────────────────────────────────────────────────────────────
# base 정책 (두 레포의 서로 다른 YAML 스키마를 모두 읽는다)
# ─────────────────────────────────────────────────────────────────────────────
def policy_file(repo: Path | str) -> Path:
    return Path(repo) / "ai-agent" / "policy" / "action_policy.yaml"


def load_base_policy(repo: Path | str) -> dict:
    """action_policy.yaml 을 읽어 {schema, modes:{(engine,action):mode}, notes:[]} 로 환원한다."""
    path = policy_file(repo)
    if not path.is_file():
        raise ValueError(f"정책 파일을 찾을 수 없습니다: {path.name}")
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ValueError(f"정책 파일을 해석할 수 없습니다: {type(exc).__name__}") from exc
    if not isinstance(doc, dict):
        raise ValueError("정책 파일 최상위가 매핑이 아닙니다.")

    notes: list[str] = []
    modes: dict[tuple[str, str], str] = {}

    if isinstance(doc.get("risk_levels"), dict):
        schema = "risk_levels"
        level_of: dict[str, str] = {}
        for level, actions in (doc.get("risk_levels") or {}).items():
            for action in actions or []:
                level_of[normalize_action(action)] = str(level).upper()
        exec_policy = doc.get("execution_policy") or {}
        auto_levels = {str(x).upper() for x in (exec_policy.get("auto_execute") or [])}
        approval_levels = {str(x).upper() for x in (exec_policy.get("requires_approval") or [])}
        blocked_levels = {str(x).upper() for x in (exec_policy.get("blocked") or [])}
        never_auto = {str(lvl).upper()
                      for lvl, rule in (doc.get("time_restrictions") or {}).items()
                      if isinstance(rule, dict) and rule.get("never_auto")}
        for action, level in level_of.items():
            if level in blocked_levels:
                mode = "blocked"
            elif level in never_auto or level in approval_levels:
                mode = "approval"
            elif level in auto_levels:
                mode = "auto"
            else:
                mode = "blocked"   # 분류 공백은 fail-closed
            modes[(ENGINE_ANY, action)] = mode
        notes.append("이 레포의 action_policy.yaml 은 엔진 차원이 없는 risk_levels 스키마입니다. "
                     "엔진별 항목은 실제 구현된 도구에서, 나머지는 engine='any' 로 표시합니다.")
    else:
        schema = "engine_lists"
        for engine_key, engine_policy in doc.items():
            if not isinstance(engine_policy, dict):
                continue
            if not {"auto", "approval", "blocked"} & set(engine_policy):
                continue
            engine = normalize_engine(engine_key)
            for mode_key, mode in (("blocked", "blocked"), ("approval", "approval"),
                                   ("auto", "auto")):
                for action in engine_policy.get(mode_key) or []:
                    modes.setdefault((engine, normalize_action(action)), mode)
        notes.append("base 분류는 action_policy.yaml 의 auto/approval/blocked 입니다. "
                     "등급(grade)·업무시간·테이블 크기 조건은 런타임에서 '더 엄격한 방향으로만' 추가 적용됩니다.")

    if not modes:
        raise ValueError("정책 파일에서 액션 분류를 읽지 못했습니다.")
    return {"schema": schema, "modes": modes, "notes": notes, "path": str(path)}


def base_mode(repo: Path | str, engine: Any, action: Any,
              base: dict | None = None, params: Any = None) -> str:
    """(엔진, 액션)의 base 모드: human_only | blocked | approval | auto.

    human-only 판정이 가장 먼저다(YAML 공백과 무관하게 fail-closed).
    """
    engine_n, action_n = normalize_engine(engine), normalize_action(action)
    if _human_only_reason(action_n) or _human_only_violation(engine_n, action_n, params):
        return "human_only"
    base = base or load_base_policy(repo)
    modes = base["modes"]
    for key in ((engine_n, action_n), (ENGINE_ANY, action_n)):
        if key in modes:
            return modes[key]
    return "blocked"   # 미등록 액션은 fail-closed (policy_engine 과 동일)


def allowed_modes_for(base_mode_value: str, implemented: bool,
                      mandatory_approval: bool) -> tuple[list[str], str | None]:
    """UI 가 고를 수 있는 모드 목록과 잠금 사유. 완화 방향은 절대 포함하지 않는다."""
    if base_mode_value == "human_only":
        return [], "human_execution_only"
    if base_mode_value == "blocked":
        return [], "policy_blocked"
    if not implemented:
        return [], "not_implemented"
    if mandatory_approval or base_mode_value == "approval":
        # 승인 필수는 auto 로 올릴 수 없다(제한 방향만 허용).
        return ["approval", "report_only"], ("mandatory_approval" if mandatory_approval else None)
    return ["auto", "approval", "report_only"], None


# ─────────────────────────────────────────────────────────────────────────────
# 오버레이 문서
# ─────────────────────────────────────────────────────────────────────────────
def validate_overlay_document(doc: Any) -> dict[tuple[str, str], str]:
    """오버레이 문서를 검증하고 {(engine, action): mode} 로 환원한다. 실패 시 OverlayError."""
    if not isinstance(doc, dict):
        raise OverlayError("오버레이 문서 최상위가 매핑이 아닙니다.")
    version = doc.get("version", 1)
    if version not in (1, "1"):
        raise OverlayError(f"지원하지 않는 오버레이 version 입니다: {version!r}")
    engines = doc.get("engines")
    if engines is None:
        raise OverlayError("오버레이 문서에 engines 키가 없습니다.")
    if not isinstance(engines, dict):
        raise OverlayError("오버레이 engines 가 매핑이 아닙니다.")
    out: dict[tuple[str, str], str] = {}
    for engine_key, actions in engines.items():
        engine = normalize_engine(engine_key)
        if engine not in KNOWN_ENGINES:
            raise OverlayError(f"오버레이에 알 수 없는 엔진이 있습니다: {str(engine_key)[:40]!r}")
        if not isinstance(actions, dict):
            raise OverlayError(f"오버레이 engines.{engine} 가 매핑이 아닙니다.")
        for action_key, mode in actions.items():
            action = normalize_action(action_key)
            if not _ACTION_RE.match(action):
                raise OverlayError(f"오버레이에 올바르지 않은 액션명이 있습니다: {str(action_key)[:40]!r}")
            mode_s = str(mode or "").strip().lower()
            if mode_s not in MODES:
                raise OverlayError(
                    f"오버레이 {engine}.{action} 의 모드가 올바르지 않습니다: {str(mode)[:40]!r}")
            out[(engine, action)] = mode_s
    return out


def overlay_managed_default(doc: Any) -> str | None:
    """관리 활성 경계. 문서에 managed: true 가 있으면 '목록에 없는 액션'의 기본은 report_only 다.

    managed 키가 없는 기존 파일은 레거시(미지정 액션은 기존 정책 그대로)로 해석한다.
    report_only 보다 허용적인 기본값(default_mode)은 지원하지 않는다 → OverlayError.
    """
    if not isinstance(doc, dict) or doc.get("managed") is not True:
        return None
    default = str(doc.get("default_mode") or "report_only").strip().lower()
    if default != "report_only":
        raise OverlayError(f"지원하지 않는 default_mode 입니다(report_only 만 허용): {default[:40]!r}")
    return "report_only"


def load_overlay_with_meta(path: Path | str) -> tuple[dict[tuple[str, str], str], str | None]:
    """(modes, managed_default). 없거나 해석/검증 실패면 OverlayError(fail-closed)."""
    p = Path(path)
    if not p.is_file():
        raise OverlayError(f"오버레이 파일이 없습니다: {p.name}")
    try:
        doc = yaml.safe_load(p.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise OverlayError(f"오버레이 파일을 읽을 수 없습니다: {type(exc).__name__}") from exc
    return validate_overlay_document(doc), overlay_managed_default(doc)


def load_overlay(path: Path | str) -> dict[tuple[str, str], str]:
    """오버레이 파일을 읽어 검증한다. 없거나 해석/검증 실패면 OverlayError(fail-closed)."""
    p = Path(path)
    if not p.is_file():
        raise OverlayError(f"오버레이 파일이 없습니다: {p.name}")
    try:
        doc = yaml.safe_load(p.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise OverlayError(f"오버레이 파일을 읽을 수 없습니다: {type(exc).__name__}") from exc
    return validate_overlay_document(doc)


def overlay_state(path: Path | str | None = None,
                  env: dict | None = None, repo: Path | str | None = None) -> dict:
    """오버레이 상태를 설명한다 —
    {"status","source","path","modes","error","applied_to_runtime"}.

    status: absent(미설정/기존 동작 유지) | loaded | invalid(fail-closed)
    source: explicit(인자) | env(런타임 주입) | repo_default(레포에 저장만 됨) | none
    applied_to_runtime: 런타임 env(CONSOLE_POLICY_ENV)로 주입됐을 때만 True.
      레포에 파일만 저장돼 있으면 '설정만 됨(config_only)'이며 런타임 동작은 그대로다.
    """
    env = os.environ if env is None else env
    env_value = str(env.get(CONSOLE_POLICY_ENV) or "").strip()
    if path:
        configured, source = str(path), "explicit"
    elif env_value:
        configured, source = env_value, "env"
    elif repo is not None and default_overlay_path(repo).is_file():
        configured, source = str(default_overlay_path(repo)), "repo_default"
    else:
        configured, source = "", "none"
    applied = source == "env"
    if not configured:
        return {"status": "absent", "source": source, "path": None, "modes": {},
                "error": None, "applied_to_runtime": False, "managed_default": None}
    try:
        _modes, _managed = load_overlay_with_meta(configured)
        return {"status": "loaded", "source": source, "path": configured,
                "modes": _modes, "error": None, "managed_default": _managed,
                "applied_to_runtime": applied}
    except OverlayError as exc:
        return {"status": "invalid", "source": source, "path": configured, "modes": {},
                "error": str(exc), "applied_to_runtime": applied, "managed_default": None}


def overlay_document(modes: dict[tuple[str, str], str]) -> dict:
    """{(engine, action): mode} → 직렬화 가능한 오버레이 문서(정렬 고정)."""
    engines: dict[str, dict[str, str]] = {}
    for (engine, action), mode in sorted(modes.items()):
        engines.setdefault(engine, {})[action] = mode
    # managed: true — 이 파일이 배포되면 목록에 없는 액션의 기본은 report_only(수동·상세 리포트).
    #   파일이 없으면(미설정) 기존 정책이 그대로 유지된다. 허용적 기본값은 지원하지 않는다.
    return {"version": 1, "generated_by": "central-console", "managed": True,
            "default_mode": "report_only", "engines": engines}


# ─────────────────────────────────────────────────────────────────────────────
# 런타임 제한 (action_guard 가 호출)
# ─────────────────────────────────────────────────────────────────────────────
def apply_runtime_restriction(engine: Any, action: Any, decision: str,
                              env: dict | None = None,
                              overlay: dict | None = None) -> dict:
    """base 판정에 콘솔 오버레이를 '제한 방향으로만' 적용한다.

    Args:
        decision: action_guard 판정 — "AUTO" | "APPROVAL_REQUIRED" | "BLOCKED".
        overlay: 미지정 시 env(AIOPS_CONSOLE_POLICY_FILE)에서 로드. 미설정이면 변화 없음.

    Returns:
        {"decision": "AUTO"|"APPROVAL_REQUIRED"|"REPORT_ONLY"|"BLOCKED",
         "base_decision", "overlay_mode", "overlay_status", "overlay_path", "restricted"}

    Raises:
        OverlayError: env 가 설정됐는데 파일이 없거나 유효하지 않을 때(fail-closed).
    """
    base_decision = str(decision or "").strip().upper()
    base_mode_value = _DECISION_TO_MODE.get(base_decision)
    if base_mode_value is None:
        raise ValueError(f"알 수 없는 판정값입니다: {decision!r}")

    if overlay is None:
        state = overlay_state(env=env)
        if state["status"] == "invalid":
            raise OverlayError(state["error"] or "오버레이가 유효하지 않습니다.")
        modes = state["modes"]
        status, path = state["status"], state["path"]
        managed = state.get("managed_default")
    else:
        modes, status, path, managed = overlay, "loaded", None, None

    engine_n, action_n = normalize_engine(engine), normalize_action(action)
    overlay_mode = modes.get((engine_n, action_n))
    if overlay_mode is None:
        overlay_mode = modes.get((ENGINE_ANY, action_n))
    if overlay_mode is None and managed == "report_only":
        overlay_mode = "report_only"   # 관리 활성: 목록에 없는 액션은 수동(report_only) 기본
    effective = base_mode_value
    if overlay_mode is not None:
        # 제한 전용: 더 허용적인 오버레이는 무시된다(auto 는 승인 필수를 올리지 못한다).
        if _PERMISSIVENESS[overlay_mode] < _PERMISSIVENESS[base_mode_value]:
            effective = overlay_mode
    return {"decision": _MODE_TO_DECISION[effective], "base_decision": base_decision,
            "overlay_mode": overlay_mode, "overlay_status": status, "overlay_path": path,
            "managed_default": managed, "restricted": effective != base_mode_value}


# ─────────────────────────────────────────────────────────────────────────────
# 항목(action_id)별 활동 정책 — 제한 전용 런타임 소비
# ─────────────────────────────────────────────────────────────────────────────
#: 콘솔이 저장하는 central-console/config/activity-policies.json 을 런타임에 명시 주입하는 env.
ACTIVITY_POLICY_ENV = "AIOPS_ACTIVITY_POLICY_FILE"
ACTIVITY_SCHEMA = "dbops.console.activity_policies/v1"
CODE_ACTIVITY_INVALID = "ACTIVITY_POLICY_INVALID"
_ACTIVITY_MAX_BYTES = 1024 * 1024
#: 엔진 단위 자동 실행 제한을 나타내는 내부 키(액션 이름이 될 수 없는 값).
ENGINE_AUTO_LIMIT = "*AUTO*"

#: 검토된 명시 연결표(central-console activity_policies.LINKS 와 같은 값; 시험이 일치를 고정한다).
#: 런타임은 action_id·engine·policy_action 을 이 검토된 연결표와 비교한다.
ACTIVITY_LINKS = {
    "MY-TS-002-A02": ("mysql", "KILL_SESSION"),
    "MY-TS-003-A01": ("mysql", "KILL_SESSION"),
    "MY-TS-006-A01": ("mysql", "KILL_SESSION"),
    "MY-TS-007-A01": ("mysql", "KILL_SESSION"),
    "MY-TS-002-A03": ("mysql", "ALTER_ADD_INDEX_INPLACE"),
    "MY-TS-011-A01": ("mysql", "ALTER_ADD_INDEX_INPLACE"),
    "MY-TS-011-A02": ("mysql", "ANALYZE_TABLE"),
    "PG-TS-010-A01": ("postgresql", "ANALYZE"),
    "PG-TS-029-A01": ("postgresql", "ANALYZE"),
    "PG-TS-003-A02": ("postgresql", "VACUUM_ANALYZE"),
    "PG-TS-030-A01": ("postgresql", "VACUUM_ANALYZE"),
    "PG-TS-028-A01": ("postgresql", "CREATE_INDEX_CONCURRENTLY"),
    "PG-TS-032-A01": ("postgresql", "REINDEX_CONCURRENTLY"),
}


def classify_activity_record(record, *, known_unlinked=False):
    """Return the shared runtime/console identity verdict for one saved activity record."""
    engine = record.get("engine")
    if not isinstance(engine, str) or engine not in KNOWN_ENGINES:
        return "invalid_engine", "엔진 식별 불가"
    link = ACTIVITY_LINKS.get(record.get("action_id"))
    if link is None:
        if known_unlinked and "policy_action" not in record and record.get("mode") == "report_only":
            return "unlinked", ""
        return "orphan", "카탈로그에 없는 action_id"
    if engine != link[0]:
        return "orphan", "엔진 불일치"
    if "policy_action" not in record:
        return "legacy", "이전 저장 레코드 · 재승인 필요"
    action = record["policy_action"]
    if not isinstance(action, str) or not _ACTION_RE.fullmatch(action):
        return "orphan", "연결 조치 형식 오류"
    if action != link[1]:
        return "orphan", "연결 조치 불일치"
    return "matched", ""


def _activity_unique(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


def load_activity_modes(path: Path | str) -> dict[tuple[str, str], str]:
    """activity-policies.json → {(engine, policy_action): 가장 제한적인 mode}.

    같은 (engine, action) 에 여러 action_id 레코드가 있으면 가장 제한적인 모드를 쓴다(완화 방향 합성 금지).
    연결표에 있는 이전 레코드는 재승인 전까지 report_only; 알 수 없는 레코드는 해당 엔진의 자동 실행만 제한한다.
    형식 오류는 OverlayError(fail-closed).
    """
    import json
    p = Path(path)
    try:
        if not p.is_file():
            raise OverlayError("활동 정책 파일을 찾을 수 없습니다.")
        raw = p.read_bytes()
        if len(raw) > _ACTIVITY_MAX_BYTES:
            raise OverlayError("활동 정책 파일이 너무 큽니다.")
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_activity_unique,
                         parse_constant=lambda _c: (_ for _ in ()).throw(ValueError("non-finite")))
    except OverlayError:
        raise
    except (OSError, ValueError, UnicodeDecodeError, RecursionError) as exc:
        raise OverlayError(f"활동 정책 파일을 해석할 수 없습니다: {type(exc).__name__}") from None
    if (not isinstance(doc, dict) or doc.get("schema") != ACTIVITY_SCHEMA
            or not isinstance(doc.get("items"), list)):
        raise OverlayError("활동 정책 schema/items 형식 오류")
    modes: dict[tuple[str, str], str] = {}
    seen = set()
    for rec in doc["items"]:
        if not isinstance(rec, dict) or not {"action_id", "engine", "mode"} <= set(rec) \
                or not set(rec) <= {"action_id", "engine", "mode", "policy_action"}:
            raise OverlayError("활동 정책 레코드 형식 오류")
        aid, eng, mode = rec["action_id"], rec["engine"], rec["mode"]
        if not isinstance(aid, str) or not isinstance(mode, str) or aid in seen:
            raise OverlayError("활동 정책 레코드 값 오류")
        seen.add(aid)
        if mode not in MODES:
            raise OverlayError("활동 정책 모드 오류")
        verdict, _ = classify_activity_record(rec)
        if verdict == "invalid_engine":
            raise OverlayError("활동 정책 엔진 오류")
        if verdict in ("orphan", "unlinked"):
            if mode != "report_only":
                modes[(eng, ENGINE_AUTO_LIMIT)] = "report_only"
            continue
        action = ACTIVITY_LINKS[aid][1]
        if verdict == "legacy":
            mode = "report_only"
        key = (eng, normalize_action(action))
        if key not in modes or _PERMISSIVENESS[mode] < _PERMISSIVENESS[modes[key]]:
            modes[key] = mode
    return modes


def apply_activity_restriction(engine: Any, action: Any, decision: str, env: dict | None = None) -> dict:
    """항목별 활동 정책을 base 판정에 '제한 방향으로만' 적용한다. env 미설정이면 변화 없음.

    Raises: OverlayError — env 가 설정됐는데 파일이 없거나 유효하지 않을 때(fail-closed).
    """
    env = os.environ if env is None else env
    configured = str(env.get(ACTIVITY_POLICY_ENV) or "").strip()
    base = str(decision or "").strip().upper()
    if not configured:
        return {"applied": False, "decision": base, "activity_mode": None, "restricted": False}
    mode_now = _DECISION_TO_MODE.get(base)
    if mode_now is None:
        raise ValueError(f"알 수 없는 판정값입니다: {decision!r}")
    modes = load_activity_modes(configured)
    wanted = modes.get((normalize_engine(engine), normalize_action(action)))
    if mode_now == "auto" and modes.get((normalize_engine(engine), ENGINE_AUTO_LIMIT)) == "report_only":
        wanted = "report_only"
    effective = mode_now
    if wanted is not None and _PERMISSIVENESS[wanted] < _PERMISSIVENESS[mode_now]:
        effective = wanted
    return {"applied": True, "decision": _MODE_TO_DECISION[effective], "activity_mode": wanted,
            "restricted": effective != mode_now}


# ─────────────────────────────────────────────────────────────────────────────
# 콘솔용 순수 데이터 계약
# ─────────────────────────────────────────────────────────────────────────────
def catalog(repo: Path | str, overlay_path: Path | str | None = None,
            env: dict | None = None) -> dict:
    """콘솔 'AI 조치' 섹션의 원본 카탈로그(순수 데이터)."""
    repo_path = Path(repo)
    base = load_base_policy(repo_path)
    impl = implemented_actions(repo_path)
    state = overlay_state(overlay_path, env=env, repo=repo_path)
    overlay_modes = state["modes"]

    keys = set(base["modes"]) | set(impl)
    items: list[dict] = []
    for engine, action in sorted(keys):
        entry = impl.get((engine, action), {})
        implemented = (engine, action) in impl
        mandatory = bool(entry.get("mandatory_approval"))
        bm = base_mode(repo_path, engine, action, base=base)
        modes_allowed, locked = allowed_modes_for(bm, implemented, mandatory)
        overlay_mode = overlay_modes.get((engine, action)) or overlay_modes.get((ENGINE_ANY, action))
        managed = state.get("managed_default") == "report_only"
        if managed and overlay_mode is None and modes_allowed:
            overlay_mode_eff = "report_only"     # 관리 활성: 미지정 = 수동 기본
        else:
            overlay_mode_eff = overlay_mode
        effective = bm
        if bm in ("auto", "approval") and overlay_mode_eff and modes_allowed:
            if _PERMISSIVENESS[overlay_mode_eff] < _PERMISSIVENESS[bm]:
                effective = overlay_mode_eff
        items.append({
            "engine": engine,
            "action": action,
            "label": label_for(action),
            "base_mode": bm,
            "mode": effective,
            "allowed_modes": modes_allowed,
            "implemented": implemented,
            "mandatory_approval": mandatory,
            "overlay_mode": overlay_mode,
            "managed": bool(managed and modes_allowed),
            "default_mode": ("report_only" if managed and modes_allowed else bm),
            "locked_reason": locked,
            "source": {"policy_file": Path(base["path"]).name,
                       "tools": list(entry.get("tools", []))},
        })

    notes = list(base["notes"])
    notes.append("오버레이는 제한 전용입니다. auto 선택은 승인 필수 조치를 자동 실행으로 바꾸지 않습니다.")
    notes.append(f"적용에는 런타임 환경변수 {CONSOLE_POLICY_ENV} 로 파일 경로를 명시 주입한 재배포가 필요합니다.")
    notes.append("관리 활성 경계: 콘솔이 저장한 오버레이(managed: true)가 런타임에 주입되면 목록에 없는 구현 액션은 "
                 "report_only(수동·상세 리포트)가 기본입니다. 오버레이가 없으면 기존 정책이 그대로입니다.")
    if state["status"] == "absent":
        notes.append("현재 오버레이 미설정 — 기존(baseline) 정책이 그대로 적용됩니다.")
    elif state["status"] == "invalid":
        notes.append("오버레이가 유효하지 않습니다 — 런타임은 조치를 fail-closed 로 거부합니다.")
    return {
        "repo": str(repo_path),
        "policy_file": base["path"],
        "schema": base["schema"],
        "overlay": {"status": state["status"], "source": state["source"],
                    "path": state["path"], "error": state["error"],
                    "applied_to_runtime": state["applied_to_runtime"],
                    "managed_default": state.get("managed_default")},
        "items": items,
        "notes": notes,
    }


#: 정책 변경 요청에서 받아들이는 키. 그 외 키는 거부한다(오타·임의 필드로 의도가 바뀌지 않게).
PAYLOAD_KEYS = ("engine", "action", "mode", "reason")


def _find_item(cat: dict, engine: str, action: str) -> dict | None:
    for item in cat["items"]:
        if item["engine"] == engine and item["action"] == action:
            return item
    for item in cat["items"]:
        if item["engine"] == ENGINE_ANY and item["action"] == action:
            return item
    return None


def validate_change(repo: Path | str, payload: Any,
                    overlay_path: Path | str | None = None,
                    env: dict | None = None) -> dict:
    """정책 변경 요청을 검증한다. 입력이 유효하지 않으면 ValueError(안전한 메시지)."""
    if not isinstance(payload, dict):
        raise ValueError("payload 가 매핑이 아닙니다.")
    unknown = sorted(str(k) for k in payload if str(k) not in PAYLOAD_KEYS)
    if unknown:
        raise ValueError(f"알 수 없는 요청 항목입니다: {', '.join(unknown[:5])} "
                         f"(허용: {', '.join(sorted(PAYLOAD_KEYS))})")
    engine = normalize_engine(payload.get("engine"))
    action = normalize_action(payload.get("action"))
    if not engine or not action:
        raise ValueError("engine 과 action 은 필수입니다.")
    if not _ACTION_RE.match(action):
        raise ValueError("action 형식이 올바르지 않습니다(대문자/숫자/밑줄).")
    mode = normalize_mode(payload.get("mode"))

    cat = catalog(repo, overlay_path=overlay_path, env=env)
    item = _find_item(cat, engine, action)
    if item is None:
        raise ValueError(f"정책 카탈로그에 없는 액션입니다: {engine}/{action}")
    allowed = item["allowed_modes"]
    if not allowed:
        reason = {
            "human_execution_only": "서비스 DB 자체 변경(파라미터/재시작/페일오버)은 사람만 실행합니다.",
            "policy_blocked": "정책상 차단된 조치입니다.",
            "not_implemented": "실제 구현된 조치 도구가 없어 모드를 설정할 수 없습니다.",
        }.get(item["locked_reason"], "이 액션은 콘솔에서 변경할 수 없습니다.")
        raise ValueError(f"{engine}/{action}: {reason}")
    if mode not in allowed:
        raise ValueError(
            f"{engine}/{action} 에 허용되지 않는 모드입니다: {mode} "
            f"(허용: {', '.join(allowed)}; 승인 필수 조치는 auto 로 완화할 수 없습니다)")

    previous = item["mode"]
    restricts = _PERMISSIVENESS[mode] < _PERMISSIVENESS[item["base_mode"]]
    managed_now = bool(cat["overlay"].get("managed_default"))
    warnings: list[str] = []
    if mode == "auto" and item["base_mode"] == "auto":
        warnings.append("auto 는 base 정책과 동일합니다 — 오버레이로 권한이 늘어나지 않습니다.")
    if not managed_now:
        warnings.append("이 저장은 관리 활성(managed) 오버레이를 만듭니다 — 배포 후 목록에 없는 구현 액션은 "
                        "report_only(수동) 기본이 됩니다.")
    if cat["overlay"]["status"] == "invalid":
        warnings.append("현재 런타임 오버레이 파일이 유효하지 않습니다 — 조치가 거부되는 상태입니다.")
    return {
        "engine": engine, "action": action, "mode": mode,
        "base_mode": item["base_mode"], "previous_mode": previous,
        "effective_mode": mode,            # 허용 모드는 base 이하이므로 선택값이 곧 실효값
        "activates_managed_default": not managed_now,
        "allowed_modes": allowed, "implemented": item["implemented"],
        "mandatory_approval": item["mandatory_approval"],
        "restricts": restricts, "no_op": mode == previous and managed_now, "warnings": warnings,
    }


def overlay_text(document: dict) -> str:
    """오버레이 문서를 결정적(키 정렬) YAML 텍스트로 만든다 — 같은 입력이면 같은 바이트."""
    return yaml.safe_dump(document, allow_unicode=True, sort_keys=True,
                          default_flow_style=False)


def plan_change(repo: Path | str, payload: Any,
                overlay_path: Path | str | None = None,
                env: dict | None = None) -> dict:
    """검증된 변경을 '적용 계획'(순수 데이터)으로 만든다. 파일을 쓰지 않는다."""
    validated = validate_change(repo, payload, overlay_path=overlay_path, env=env)
    state = overlay_state(overlay_path, env=env, repo=repo)
    if state["status"] == "invalid":
        raise ValueError(f"기존 오버레이 파일이 유효하지 않아 계획을 만들 수 없습니다: {state['error']}")
    modes = dict(state["modes"])
    key = (validated["engine"], validated["action"])
    before = modes.get(key)
    modes[key] = validated["mode"]   # managed 문서에서는 선택값을 명시 저장한다(auto 도 명시해야 자동 유지)
    after = modes.get(key)
    document = overlay_document(modes)
    after_text = overlay_text(document)
    target_path = Path(state["path"]) if state.get("path") else default_overlay_path(repo)
    # 파일이 없을 때는 "" 가 아니라 None 이다. 콘솔 저장소는 before_text=None 을
    # '새로 만드는 파일'로, "" 를 '빈 파일이 이미 있음'으로 구분한다(409 source_changed 방지).
    if target_path.is_file():
        try:
            before_text = target_path.read_text(encoding="utf-8")
        except OSError:
            before_text = None
    else:
        before_text = None
    try:
        relpath = target_path.relative_to(Path(repo)).as_posix()
    except ValueError:
        relpath = target_path.as_posix()
    return {
        "validated": validated,
        "overlay_document": document,
        "overlay_text": after_text,
        "file_plans": [{
            # path 는 레포 기준 상대 POSIX 경로다(서버 safe_path 가 레포 밖 경로를 거부한다).
            "path": relpath,
            "relpath": relpath,
            "abs_path": str(target_path),
            "format": "yaml",
            "before_text": before_text,
            "after_text": after_text,
            "exists": before_text is not None,
            "no_op": before_text == after_text,
            "encoding": "utf-8",
            "newline": "\n",
        }],
        "overlay_format": "yaml",
        "diff": [{"engine": validated["engine"], "action": validated["action"],
                  "from": before, "to": after,
                  "effective_from": validated["previous_mode"],
                  "effective_to": validated["effective_mode"]}],
        "requires_approval": True,
        "status": "config_only",
        "applied_to_runtime": state["applied_to_runtime"],
        "runtime": {
            "env_var": CONSOLE_POLICY_ENV,
            "value": state["path"],
            "deployment_required": True,
            "note": ("서버가 이 문서를 로컬 파일로 저장한 뒤, 런타임(AgentCore/Lambda)에 "
                     f"{CONSOLE_POLICY_ENV} 로 파일 경로를 명시 주입해 재배포해야 적용됩니다. "
                     "미설정이면 기존 동작이 그대로 유지되고, 설정됐는데 파일이 없거나 "
                     "유효하지 않으면 런타임이 조치를 거부합니다(fail-closed)."),
        },
    }


__all__ = [
    "MODES", "CONSOLE_POLICY_ENV", "ACTIVITY_POLICY_ENV", "classify_activity_record", "load_activity_modes", "apply_activity_restriction", "CODE_INVALID", "CODE_REPORT_ONLY", "CODE_BLOCKED",
    "KNOWN_ENGINES", "ENGINE_ANY", "OverlayError",
    "normalize_engine", "normalize_action", "normalize_mode", "label_for",
    "implemented_actions", "policy_file", "load_base_policy", "base_mode", "allowed_modes_for",
    "validate_overlay_document", "load_overlay", "load_overlay_with_meta", "overlay_managed_default", "overlay_state", "overlay_document",
    "apply_runtime_restriction", "catalog", "validate_change", "plan_change",
    "overlay_text", "PAYLOAD_KEYS", "DEFAULT_OVERLAY_RELPATH", "default_overlay_path",
]
