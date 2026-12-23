"""엔진별 읽기 전용 진단 Tool 레지스트리 (지연 import, 허용목록 기반).

설계 원칙
  - 레지스트리는 체크인된 manifest(registry_manifest.json)에 **명시된 이름만** 허용한다.
    임의 모듈/함수 import 또는 호출 경로는 존재하지 않는다.
  - manifest load 시점에는 어떤 엔진 드라이버도 import 하지 않는다(psycopg2/pymysql/boto3/strands).
    실제 모듈 import 는 resolve()/call() 시점에만 일어난다(지연 import, 엔진 격리).
  - 변경(mutation)/액션/EXPLAIN ANALYZE 계열은 구조적으로 등록 불가다(_assert_safe_entry).
  - 인자는 fail-closed 검증이다. 미선언 인자, 타입 불일치, 범위/패턴 위반은 거부한다.
  - 비용이 큰 선택 경로(opt-in)는 호출자가 allow_opt_in=True 를 명시해야 활성된다.
  - bind_target/resolve_credential/readonly/host 검증 등 기존 가드는 각 Tool 내부 구현에
    그대로 남아 있고, 레지스트리는 그것을 우회하거나 대체하지 않는다.

등록 권한의 소재
  어떤 함수가 호출 가능해지는지는 **사람이 검토해 체크인한 manifest 허용목록**만이 결정한다.
  아래 _assert_safe_entry 의 함수명/모듈 검사는 "manifest 에 들어온 항목이 명백한 액션 경로가
  아닌지" 거르는 2차 구조 필터이며, 읽기 전용임을 증명하지 않는다(휴리스틱 한계는
  diagnostics/source_verify.py 상단 참조).

이 모듈은 AgentCore 호스팅 런타임 배포 상태와 무관한 **로컬 호출 경로**다.
AgentCore 호스팅 런타임 등록/배포는 이 코드로 수행되지 않으며 현재 미배포다.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

PACKAGE_DIR = Path(__file__).resolve().parent
AGENT_ROOT = PACKAGE_DIR.parent
DEFAULT_MANIFEST_PATH = PACKAGE_DIR / "registry_manifest.json"

SCHEMA_VERSION = 1

#: 등록 가능한 모듈 접두사. 이 외 경로는 manifest 에 있어도 거부한다.
ALLOWED_MODULE_PREFIX = "tools."

#: 액션/승인/쓰기 경로. 등록 자체를 거부한다.
FORBIDDEN_MODULES = frozenset(
    {
        "tools.db_action_tools",
        "tools.mysql_action_tools",
        "tools.approval",
        "tools.execution_journal",
        "security.action_guard",
    }
)

#: 읽기 동작만 허용하는 함수명 접두사.
READ_VERB_PATTERN = re.compile(r"^(get|list|describe|summarize|diagnose|inspect|check|analyze_log)_[a-z0-9_]+$")

#: 함수명에 포함되면 거부하는 토큰(변경/실행계획 실측/세션 종료/상태 변경).
FORBIDDEN_NAME_TOKENS = (
    "explain",
    "kill",
    "terminate",
    "truncate",
    "flush",
    "drop",
    "delete",
    "insert",
    "update",
    "create",
    "alter",
    "reindex",
    "optimize",
    "restart",
    "reboot",
    "failover",
    "shutdown",
    "bind_",
    "set_",
    "enable_",
    "disable_",
    "approve",
)

COLLECTION_MODES = frozenset({"default", "on_demand", "opt_in"})
PARAM_TYPES = frozenset({"str", "int", "float", "bool", "enum"})


class RegistryError(Exception):
    """레지스트리 계약 위반(fail-closed)."""


class ManifestError(RegistryError):
    """manifest 자체가 유효하지 않음."""


class ToolNotRegistered(RegistryError):
    """요청한 tool 이름이 manifest 에 없음."""


class ArgumentError(RegistryError):
    """인자 검증 실패."""


class OptInRequired(RegistryError):
    """비용이 큰 경로를 명시적 opt-in 없이 호출."""


@dataclass(frozen=True)
class Parameter:
    name: str
    type: str
    required: bool = False
    default: Any = None
    enum: tuple = ()
    minimum: float | None = None
    maximum: float | None = None
    pattern: str | None = None
    max_length: int | None = None
    opt_in: bool = False
    capability_env: str = ""
    description: str = ""

    def to_dict(self) -> dict:
        data = {
            "name": self.name,
            "type": self.type,
            "required": self.required,
            "default": self.default,
            "opt_in": self.opt_in,
        }
        if self.capability_env:
            data["capability_env"] = self.capability_env
        if self.enum:
            data["enum"] = list(self.enum)
        for key, value in (
            ("min", self.minimum),
            ("max", self.maximum),
            ("pattern", self.pattern),
            ("max_length", self.max_length),
        ):
            if value is not None:
                data[key] = value
        if self.description:
            data["description"] = self.description
        return data


@dataclass(frozen=True)
class ToolSpec:
    name: str
    engine: str
    module: str
    function: str
    description: str
    collection_mode: str
    read_only: bool
    tool_decorated: bool
    source: str
    parameters: tuple = field(default_factory=tuple)
    requires_bound_target: bool = False
    credential: str = "none"
    notes: tuple = field(default_factory=tuple)

    @property
    def requires_opt_in(self) -> bool:
        return self.collection_mode == "opt_in"

    @property
    def opt_in_parameters(self) -> tuple:
        return tuple(p.name for p in self.parameters if p.opt_in)

    def parameter(self, name: str) -> Parameter | None:
        for p in self.parameters:
            if p.name == name:
                return p
        return None

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "engine": self.engine,
            "module": self.module,
            "function": self.function,
            "description": self.description,
            "collection_mode": self.collection_mode,
            "read_only": self.read_only,
            "tool_decorated": self.tool_decorated,
            "source": self.source,
            "requires_bound_target": self.requires_bound_target,
            "credential": self.credential,
            "requires_opt_in": self.requires_opt_in,
            "opt_in_parameters": list(self.opt_in_parameters),
            "parameters": [p.to_dict() for p in self.parameters],
            "notes": list(self.notes),
        }


def _require(condition: bool, message: str, exc: type = ManifestError) -> None:
    if not condition:
        raise exc(message)


def _assert_safe_entry(module: str, function: str, read_only: Any) -> None:
    """변경/액션 계열이 등록되는 것을 구조적으로 차단한다(2차 필터, 읽기전용 증명 아님)."""
    _require(isinstance(module, str) and module.startswith(ALLOWED_MODULE_PREFIX),
             f"module must start with {ALLOWED_MODULE_PREFIX!r}: {module!r}")
    _require(".." not in module and not module.endswith("."),
             f"invalid module path: {module!r}")
    _require(module not in FORBIDDEN_MODULES, f"action/approval module is not registrable: {module}")
    _require(isinstance(function, str) and bool(READ_VERB_PATTERN.match(function)),
             f"function name is not a read-only verb form: {function!r}")
    for token in FORBIDDEN_NAME_TOKENS:
        _require(token not in function, f"function name contains forbidden token {token!r}: {function}")
    _require(read_only is True, f"read_only must be literally true: {function}")


def _parse_parameter(raw: Mapping[str, Any], owner: str) -> Parameter:
    _require(isinstance(raw, Mapping), f"{owner}: parameter entry must be an object")
    name = raw.get("name")
    _require(isinstance(name, str) and re.match(r"^[a-z][a-z0-9_]{0,62}$", name or ""),
             f"{owner}: invalid parameter name {name!r}")
    ptype = raw.get("type")
    _require(ptype in PARAM_TYPES, f"{owner}.{name}: unsupported type {ptype!r}")
    enum = tuple(raw.get("enum", ()) or ())
    if ptype == "enum":
        _require(bool(enum), f"{owner}.{name}: enum type requires non-empty enum list")
        _require(all(isinstance(v, (str, int)) and not isinstance(v, bool) for v in enum),
                 f"{owner}.{name}: enum values must be str/int")
    required = bool(raw.get("required", False))
    default = raw.get("default")
    if required:
        _require(default is None, f"{owner}.{name}: required parameter must not carry a default")
    unknown = set(raw) - {"name", "type", "required", "default", "enum", "min", "max",
                          "pattern", "max_length", "opt_in", "capability_env", "description"}
    _require(not unknown, f"{owner}.{name}: unknown parameter keys {sorted(unknown)}")
    param = Parameter(
        name=name,
        type=ptype,
        required=required,
        default=default,
        enum=enum,
        minimum=raw.get("min"),
        maximum=raw.get("max"),
        pattern=raw.get("pattern"),
        max_length=raw.get("max_length"),
        opt_in=bool(raw.get("opt_in", False)),
        capability_env=raw.get("capability_env", ""),
        description=str(raw.get("description", "")),
    )
    _require(isinstance(param.capability_env, str), f"{owner}.{name}: capability_env must be str")
    if param.capability_env:
        _require(re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", param.capability_env) is not None,
                 f"{owner}.{name}: invalid capability_env")
        _require(raw.get("opt_in") is True and ptype == "bool" and not required
                 and default is False,
                 f"{owner}.{name}: capability gate requires optional opt-in bool default false")
    if param.pattern is not None:
        try:
            re.compile(param.pattern)
        except re.error as exc:  # pragma: no cover - manifest 작성 오류 방어
            raise ManifestError(f"{owner}.{name}: invalid pattern ({exc})") from exc
    sentinel_default = param.default in ("", 0, False, None)
    if not sentinel_default and not param.opt_in:
        # 의미 있는 기본값은 자체 검증을 통과해야 한다(기본 호출이 거부되는 manifest 방지).
        # ""/0/False/None 은 소스에서 "지정하지 않음" 센티넬로 쓰이므로 검증 대상이 아니다.
        # 호출자가 센티넬 값을 명시적으로 넘기는 것은 패턴/범위 검증에서 거부된다(fail-closed).
        _validate_value(param, param.default, owner=owner, allow_opt_in=False)
    return param


def _validate_value(param: Parameter, value: Any, *, owner: str, allow_opt_in: bool) -> Any:
    label = f"{owner}.{param.name}"
    if param.opt_in and not allow_opt_in:
        if isinstance(value, bool):
            _require(value is False, f"{label}: requires explicit opt-in", OptInRequired)
        else:
            _require(value in (None, "", 0), f"{label}: requires explicit opt-in", OptInRequired)
    if param.type == "bool":
        _require(isinstance(value, bool), f"{label}: expected bool", ArgumentError)
        if value is True and param.capability_env:
            _require(os.environ.get(param.capability_env) == "true",
                     f"{label}: requires trusted {param.capability_env}=true", OptInRequired)
        return value
    if param.type == "int":
        _require(isinstance(value, int) and not isinstance(value, bool),
                 f"{label}: expected int", ArgumentError)
    elif param.type == "float":
        _require(isinstance(value, (int, float)) and not isinstance(value, bool),
                 f"{label}: expected number", ArgumentError)
        value = float(value)
    elif param.type in ("str", "enum"):
        _require(isinstance(value, str), f"{label}: expected str", ArgumentError)
    if param.type in ("int", "float"):
        if param.minimum is not None:
            _require(value >= param.minimum, f"{label}: below min {param.minimum}", ArgumentError)
        if param.maximum is not None:
            _require(value <= param.maximum, f"{label}: above max {param.maximum}", ArgumentError)
    if param.type in ("str", "enum"):
        limit = param.max_length if param.max_length is not None else 256
        _require(len(value) <= limit, f"{label}: longer than {limit} characters", ArgumentError)
        _require("\x00" not in value, f"{label}: NUL byte is not allowed", ArgumentError)
        if param.pattern is not None:
            _require(re.match(param.pattern, value) is not None,
                     f"{label}: does not match {param.pattern}", ArgumentError)
    if param.type == "enum":
        _require(value in param.enum, f"{label}: not in {list(param.enum)}", ArgumentError)
    return value


def _parse_tool(engine: str, raw: Mapping[str, Any]) -> ToolSpec:
    _require(isinstance(raw, Mapping), f"{engine}: tool entry must be an object")
    unknown = set(raw) - {"name", "module", "function", "description", "collection_mode",
                          "read_only", "tool_decorated", "source", "parameters",
                          "requires_bound_target", "credential", "notes"}
    _require(not unknown, f"{engine}: unknown tool keys {sorted(unknown)}")
    name = raw.get("name")
    function = raw.get("function")
    module = raw.get("module")
    _require(isinstance(name, str) and re.match(r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$", name or ""),
             f"{engine}: tool name must be '<engine>.<function>': {name!r}")
    _require(name == f"{engine}.{function}", f"{engine}: tool name/function mismatch: {name!r}")
    _assert_safe_entry(module, function, raw.get("read_only"))
    mode = raw.get("collection_mode")
    _require(mode in COLLECTION_MODES, f"{name}: invalid collection_mode {mode!r}")
    credential = raw.get("credential", "none")
    _require(credential in ("none", "readonly"), f"{name}: credential must be none/readonly")
    params = tuple(_parse_parameter(p, name) for p in raw.get("parameters", ()) or ())
    seen = set()
    for p in params:
        _require(p.name not in seen, f"{name}: duplicate parameter {p.name}")
        seen.add(p.name)
    source = raw.get("source") or ""
    _require(isinstance(source, str) and source.endswith(".py"),
             f"{name}: source must be a repository-relative .py path")
    return ToolSpec(
        name=name,
        engine=engine,
        module=module,
        function=function,
        description=str(raw.get("description", "")),
        collection_mode=mode,
        read_only=True,
        tool_decorated=bool(raw.get("tool_decorated", False)),
        source=source,
        parameters=params,
        requires_bound_target=bool(raw.get("requires_bound_target", False)),
        credential=credential,
        notes=tuple(raw.get("notes", ()) or ()),
    )


def _unwrap_tool(obj: Any) -> tuple[Callable, str]:
    """strands @tool 래퍼에서 호출 가능한 원본을 찾는다(없으면 래퍼 자체)."""
    for attr in ("__wrapped__", "_tool_func", "original_function", "func", "fn"):
        candidate = getattr(obj, attr, None)
        if callable(candidate):
            return candidate, attr
    if callable(obj):
        return obj, "direct"
    raise RegistryError("resolved object is not callable")


class Registry:
    """manifest 로 고정된 읽기 전용 진단 tool 집합."""

    def __init__(self, data: Mapping[str, Any], *, manifest_path: Path | None = None,
                 agent_root: Path | None = None) -> None:
        _require(isinstance(data, Mapping), "manifest must be a JSON object")
        _require(data.get("schema_version") == SCHEMA_VERSION,
                 f"unsupported schema_version {data.get('schema_version')!r}")
        engines = data.get("engines")
        _require(isinstance(engines, Mapping) and bool(engines), "manifest.engines must be a non-empty object")
        self.manifest_path = Path(manifest_path) if manifest_path else None
        self.agent_root = Path(agent_root) if agent_root else AGENT_ROOT
        self.repo = str(data.get("repo", ""))
        self.required_config = tuple(data.get("required_config", ()) or ())
        self.excluded = tuple(data.get("excluded", ()) or ())
        self.notes = tuple(data.get("notes", ()) or ())
        self._engines: dict[str, dict] = {}
        self._tools: dict[str, ToolSpec] = {}
        for engine, block in engines.items():
            _require(isinstance(engine, str) and re.match(r"^[a-z][a-z0-9_]{0,31}$", engine),
                     f"invalid engine key {engine!r}")
            _require(isinstance(block, Mapping), f"{engine}: engine block must be an object")
            specs = []
            for raw in block.get("tools", ()) or ():
                spec = _parse_tool(engine, raw)
                _require(spec.name not in self._tools, f"duplicate tool name {spec.name}")
                self._tools[spec.name] = spec
                specs.append(spec)
            self._engines[engine] = {
                "description": str(block.get("description", "")),
                "tools": tuple(specs),
            }
        _require(bool(self._tools), "manifest registers no tools")

    # ── 조회 ────────────────────────────────────────────────────────────
    def engines(self) -> tuple:
        return tuple(sorted(self._engines))

    def engine_description(self, engine: str) -> str:
        _require(engine in self._engines, f"unknown engine {engine!r}", ToolNotRegistered)
        return self._engines[engine]["description"]

    def list_tools(self, engine: str | None = None) -> tuple:
        if engine is None:
            return tuple(self._tools[n] for n in sorted(self._tools))
        _require(engine in self._engines, f"unknown engine {engine!r}", ToolNotRegistered)
        return tuple(sorted(self._engines[engine]["tools"], key=lambda s: s.name))

    def tool_names(self, engine: str | None = None) -> tuple:
        return tuple(spec.name for spec in self.list_tools(engine))

    def describe(self, name: str) -> dict:
        return self.spec(name).to_dict()

    def spec(self, name: str) -> ToolSpec:
        _require(isinstance(name, str), "tool name must be a string", ToolNotRegistered)
        spec = self._tools.get(name)
        _require(spec is not None, f"tool {name!r} is not registered", ToolNotRegistered)
        return spec

    def catalog(self) -> dict:
        """harness/MCP 선언 생성을 위한 직렬화 가능한 전체 목록."""
        return {
            "schema_version": SCHEMA_VERSION,
            "repo": self.repo,
            "required_config": list(self.required_config),
            "engines": {
                engine: {
                    "description": block["description"],
                    "tools": [spec.to_dict() for spec in sorted(block["tools"], key=lambda s: s.name)],
                }
                for engine, block in sorted(self._engines.items())
            },
            "excluded": [dict(item) for item in self.excluded],
            "notes": list(self.notes),
        }

    # ── 인자 검증 ────────────────────────────────────────────────────────
    def validate_arguments(self, name: str, arguments: Mapping[str, Any] | None = None, *,
                           allow_opt_in: bool = False) -> dict:
        _require(type(allow_opt_in) is bool, "allow_opt_in must be a trusted boolean", ArgumentError)
        spec = self.spec(name)
        args = dict(arguments or {})
        _require(all(isinstance(k, str) for k in args), f"{name}: argument names must be strings", ArgumentError)
        declared = {p.name for p in spec.parameters}
        unknown = sorted(set(args) - declared)
        _require(not unknown, f"{name}: unknown arguments {unknown}", ArgumentError)
        if spec.requires_opt_in and not allow_opt_in:
            raise OptInRequired(f"{name}: collection_mode=opt_in requires allow_opt_in=True")
        validated: dict[str, Any] = {}
        for param in spec.parameters:
            if param.name in args:
                value = args[param.name]
                _require(value is not None, f"{name}.{param.name}: null is not allowed", ArgumentError)
                validated[param.name] = _validate_value(param, value, owner=name, allow_opt_in=allow_opt_in)
            elif param.required:
                raise ArgumentError(f"{name}: missing required argument {param.name!r}")
        return validated

    # ── 지연 해석/호출 ───────────────────────────────────────────────────
    def resolve(self, name: str, *, importer: Callable[[str], Any] | None = None) -> Callable:
        """manifest 에 있는 이름만 지연 import 하여 호출 가능 객체를 돌려준다."""
        spec = self.spec(name)
        _assert_safe_entry(spec.module, spec.function, spec.read_only)
        if importer is None:
            import importlib

            importer = importlib.import_module
        module = importer(spec.module)
        attr = getattr(module, spec.function, None)
        _require(attr is not None, f"{name}: {spec.module} has no attribute {spec.function}")
        func, _via = _unwrap_tool(attr)
        return func

    def call(self, name: str, arguments: Mapping[str, Any] | None = None, *,
             allow_opt_in: bool = False, importer: Callable[[str], Any] | None = None) -> Any:
        """검증된 인자로만 실제 Tool 함수를 호출한다(반환값은 Tool 원본 그대로)."""
        validated = self.validate_arguments(name, arguments, allow_opt_in=allow_opt_in)
        func = self.resolve(name, importer=importer)
        return func(**validated)

    # ── 소스 정합성 ──────────────────────────────────────────────────────
    def verify_sources(self, repo_root: Path | None = None) -> dict:
        from diagnostics import source_verify

        return source_verify.verify_registry(self, repo_root=repo_root)


def load_manifest(path: Path | str | None = None) -> dict:
    manifest_path = Path(path) if path else DEFAULT_MANIFEST_PATH
    _require(manifest_path.is_file(), f"manifest not found: {manifest_path}")
    with manifest_path.open("r", encoding="utf-8") as handle:
        try:
            return json.load(handle)
        except json.JSONDecodeError as exc:
            raise ManifestError(f"invalid manifest JSON: {exc}") from exc


def load_registry(path: Path | str | None = None, *, data: Mapping[str, Any] | None = None,
                  agent_root: Path | None = None) -> Registry:
    """레지스트리 로드. 드라이버/네트워크 import 없이 manifest 만 읽는다.

    사용 예:
        from diagnostics import load_registry
        reg = load_registry()
        reg.tool_names("mysql")
        reg.call("mysql.get_locking_details")            # 실제 Tool 호출(기존 가드 그대로)
    """
    if data is not None:
        return Registry(data, manifest_path=Path(path) if path else None, agent_root=agent_root)
    manifest_path = Path(path) if path else DEFAULT_MANIFEST_PATH
    return Registry(load_manifest(manifest_path), manifest_path=manifest_path, agent_root=agent_root)
