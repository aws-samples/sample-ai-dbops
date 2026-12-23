"""manifest 항목이 실제 소스에 존재하는지 AST 로만 확인한다(실행/import 없음).

레지스트리는 실행 시점 reflection 으로 tool 을 발견하지 않는다. 이 모듈은
체크인된 manifest 와 소스의 **정합성 검사 전용**이며, 검사 자체도 소스를
import 하지 않고 ast 로만 읽는다(드라이버 미설치 환경에서도 동작).

읽기 전용 보장에 대한 한계 (중요)
  함수명 패턴(READ_VERB_PATTERN/FORBIDDEN_NAME_TOKENS)과 문자열 리터럴의 쓰기 SQL
  패턴 검사는 **휴리스틱**이다. 다음은 구조적으로 잡지 못한다.
    - 다른 helper/모듈 안에서 조립되는 SQL, 모듈 전역 상수 SQL
    - 문자열 연결/포맷/동적 생성(cursor.execute(build_sql()))
    - SDK/API 호출로 발생하는 변경(boto3 쓰기 API 등)
  따라서 "등록 가능 여부"의 유일한 기준은 **사람이 검토해 체크인한 manifest 허용목록**이며,
  이 검사는 그 허용목록이 소스와 어긋나지 않는지 확인하는 보조 수단이다.
  보고서의 heuristic_only 필드가 이 사실을 명시한다.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any, Iterable

#: 읽기 전용 Tool 본문에 나타나면 안 되는 쓰기/세션종료/실측 실행계획 패턴.
WRITE_SQL_PATTERN = re.compile(
    r"(?i)(?<![\w.])("
    r"insert\s+into|"
    r"update\s+[\w`\"\.]+\s+set|"
    r"delete\s+from|"
    r"drop\s+(table|index|database|schema|view)|"
    r"truncate\s+table|"
    r"alter\s+(table|index|system|session|database)|"
    r"create\s+(table|unique\s+index|index|database|schema|view)|"
    r"grant\s+|revoke\s+|"
    r"flushall|flushdb|"
    r"explain\s+analyze|"
    r"pg_terminate_backend|pg_cancel_backend|"
    r"rds_kill|"
    r"kill\s+(query|connection)\b"
    r")"
)

TOOL_DECORATORS = ("tool", "strands.tool")


def _decorator_names(node: ast.AST) -> list[str]:
    names = []
    for dec in getattr(node, "decorator_list", []):
        target = dec.func if isinstance(dec, ast.Call) else dec
        try:
            names.append(ast.unparse(target))
        except Exception:  # pragma: no cover
            names.append("<unparseable>")
    return names


def _module_constants(tree: ast.AST) -> dict:
    """모듈 최상위 리터럴 상수(`_MAX_GSI_PER_CALL = 10`)를 모은다.

    기본값을 상수로 쓴 파라미터(`max_indexes: int = _MAX_GSI_PER_CALL`)는
    literal_eval 이 실패해 manifest 에 default: null 로 박혔고, 레지스트리 계약이
    실제 기본값과 갈라졌다(사용자 보고 드리프트). 상수를 해석해 소스를 단일 출처로 둔다.
    """
    constants: dict = {}
    for node in getattr(tree, "body", []):
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
        else:
            continue
        try:
            value = ast.literal_eval(node.value)
        except Exception:
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                constants[target.id] = value
    return constants


def _literal_default(node: ast.AST, constants: dict | None = None) -> tuple[bool, Any]:
    try:
        return True, ast.literal_eval(node)
    except Exception:
        pass
    if constants and isinstance(node, ast.Name) and node.id in constants:
        return True, constants[node.id]
    return False, None


def _literal_enum(annotation: ast.AST | None) -> tuple | None:
    if annotation is None:
        return None
    text = ast.unparse(annotation)
    if not text.startswith("Literal["):
        return None
    try:
        values = ast.literal_eval(text[len("Literal") :])
    except Exception:  # pragma: no cover
        return None
    if isinstance(values, (tuple, list)):
        return tuple(values)
    return (values,)


def _string_literals(node: ast.AST) -> list:
    """함수 본문의 문자열 리터럴만 모은다(docstring 과 주석은 제외).

    주석/docstring 은 "EXPLAIN ANALYZE 는 승인 대상" 같은 설명으로 쓰이므로
    쓰기 패턴 검사 대상이 아니다. 실제로 실행되는 것은 문자열 리터럴이다.
    """
    body = list(getattr(node, "body", []))
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
            and isinstance(body[0].value.value, str):
        body = body[1:]
    literals = []
    for stmt in body:
        for child in ast.walk(stmt):
            if isinstance(child, ast.Constant) and isinstance(child.value, str):
                literals.append(child.value)
    return literals


def module_functions(path: Path) -> dict:
    """모듈 파일의 top-level 함수 정보를 ast 로 수집한다."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    constants = _module_constants(tree)
    found: dict[str, dict] = {}
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        args = node.args
        positional = list(args.posonlyargs) + list(args.args)
        defaults = [None] * (len(positional) - len(args.defaults)) + list(args.defaults)
        pairs = [("positional", arg, default) for arg, default in zip(positional, defaults)]
        pairs += [("keyword_only", arg, default)
                  for arg, default in zip(args.kwonlyargs, list(args.kw_defaults))]
        params = []
        for kind, arg, default in pairs:
            has_literal, value = ((False, None) if default is None
                                  else _literal_default(default, constants))
            params.append(
                {
                    "name": arg.arg,
                    "kind": kind,
                    "annotation": ast.unparse(arg.annotation) if arg.annotation else None,
                    "enum": _literal_enum(arg.annotation),
                    "has_default": default is not None,
                    "default_literal": has_literal,
                    "default": value,
                }
            )
        decorators = _decorator_names(node)
        found[node.name] = {
            "params": params,
            "decorators": decorators,
            "tool_decorated": any(d in TOOL_DECORATORS or d.endswith(".tool") or d == "tool"
                                  for d in decorators),
            "has_varargs": args.vararg is not None or args.kwarg is not None,
            "doc": (ast.get_docstring(node) or "").strip().splitlines()[:1],
            "sql_text": "\n".join(_string_literals(node)),
        }
    return found


def _module_path(agent_root: Path, module: str) -> Path:
    parts = module.split(".")
    return agent_root.joinpath(*parts).with_suffix(".py")


def write_pattern_hits(source_segment: str) -> list:
    return sorted({m.group(1).lower().strip() for m in WRITE_SQL_PATTERN.finditer(source_segment)})


def verify_registry(registry: Any, repo_root: Path | None = None) -> dict:
    """manifest 전 항목을 소스와 대조한다. 반환 dict 는 그대로 로그에 기록 가능."""
    agent_root = Path(registry.agent_root)
    root = Path(repo_root) if repo_root else agent_root.parent
    errors: list[str] = []
    warnings: list[str] = []
    per_tool: dict[str, dict] = {}
    cache: dict[Path, dict] = {}

    for spec in registry.list_tools():
        module_path = _module_path(agent_root, spec.module)
        declared_path = root / spec.source
        entry: dict[str, Any] = {"module_path": str(module_path), "source_exists": module_path.is_file()}
        if not module_path.is_file():
            errors.append(f"{spec.name}: module source missing ({module_path})")
            per_tool[spec.name] = entry
            continue
        module_rel = spec.module.replace(".", "/") + ".py"
        if not spec.source.replace("\\", "/").endswith(module_rel):
            errors.append(f"{spec.name}: manifest source {spec.source} does not match module {spec.module}")
        elif declared_path.is_file():
            try:
                if module_path.resolve() != declared_path.resolve():
                    errors.append(f"{spec.name}: manifest source {spec.source} != module path {module_path}")
            except OSError:  # pragma: no cover
                warnings.append(f"{spec.name}: source path could not be resolved")
        else:
            # 추출된 소스 번들에서는 저장소 상대경로(ai-agent/...)가 존재하지 않는다.
            warnings.append(f"{spec.name}: repository-relative source {spec.source} is absent under {root} "
                            "(bundle layout); module path was verified instead")
        if module_path not in cache:
            cache[module_path] = module_functions(module_path)
        functions = cache[module_path]
        info = functions.get(spec.function)
        if info is None:
            errors.append(f"{spec.name}: {spec.function} is not defined in {spec.module}")
            per_tool[spec.name] = entry
            continue
        entry["tool_decorated"] = info["tool_decorated"]
        if info["tool_decorated"] != spec.tool_decorated:
            errors.append(
                f"{spec.name}: tool_decorated={spec.tool_decorated} but source decorators={info['decorators']}"
            )
        source_params = {p["name"]: p for p in info["params"]}
        manifest_params = {p.name: p for p in spec.parameters}
        for name in sorted(set(manifest_params) - set(source_params)):
            errors.append(f"{spec.name}: manifest parameter {name!r} is absent from the source signature")
        for name, sparam in source_params.items():
            if not sparam["has_default"] and name not in manifest_params:
                errors.append(f"{spec.name}: source requires {name!r} but manifest does not declare it")
            if not sparam["has_default"] and name in manifest_params and not manifest_params[name].required:
                errors.append(f"{spec.name}: source parameter {name!r} has no default but manifest marks it optional")
        for name, mparam in manifest_params.items():
            sparam = source_params.get(name)
            if sparam is None:
                continue
            if mparam.default is not None and sparam["default_literal"] and sparam["default"] != mparam.default:
                errors.append(
                    f"{spec.name}: default mismatch for {name!r} (manifest={mparam.default!r}, source={sparam['default']!r})"
                )
            if mparam.enum and sparam["enum"] is not None:
                extra = sorted(set(mparam.enum) - set(sparam["enum"]))
                if extra:
                    errors.append(f"{spec.name}: enum values {extra} are not accepted by the source Literal")
        hits = write_pattern_hits(info["sql_text"])
        entry["write_pattern_hits"] = hits
        if hits:
            errors.append(f"{spec.name}: read-only tool body contains write/termination patterns {hits}")
        per_tool[spec.name] = entry

    for relative in registry.required_config:
        path = agent_root / relative
        if not path.is_file():
            errors.append(f"required_config missing: {relative}")

    return {
        "ok": not errors,
        "repo_root": str(root),
        "agent_root": str(agent_root),
        "checked_tools": len(per_tool),
        "errors": errors,
        "warnings": warnings,
        "tools": per_tool,
        "heuristic_only": (
            "함수명/문자열 SQL 패턴 검사는 휴리스틱이며 helper 내부 SQL, 전역 상수 SQL, "
            "동적 생성 SQL, SDK 쓰기 호출을 잡지 못한다. 등록 기준은 수동 검토된 manifest 허용목록이다."
        ),
    }


def source_tool_candidates(agent_root: Path, modules: Iterable[str]) -> dict:
    """소스에 존재하는 @tool 읽기 함수 목록(등록 후보). 등록 자체는 수행하지 않는다."""
    out: dict[str, dict] = {}
    for module in sorted(set(modules)):
        path = _module_path(Path(agent_root), module)
        if not path.is_file():
            continue
        for name, info in module_functions(path).items():
            if name.startswith("_"):
                continue
            out[f"{module}.{name}"] = {
                "module": module,
                "function": name,
                "tool_decorated": info["tool_decorated"],
                "params": [
                    {k: p[k] for k in ("name", "kind", "annotation", "enum", "has_default", "default")}
                    for p in info["params"]
                ],
                "doc": (info["doc"] or [""])[0],
                "write_pattern_hits": write_pattern_hits(info["sql_text"]),
            }
    return out
