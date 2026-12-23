"""diagnostic_catalog.py — 중앙 콘솔 읽기 전용 '진단·조치 전체 목록' 어댑터.

- 데이터는 generated JSON(`data/diagnostic_action_catalog.json`) 하나만 읽는다.
- 실행 mode 정책을 정의하거나 변경하지 않는다. 쓰기 경로가 없다.
- 문서상 지원단계는 `support` / `historical_support` 로만 노출하며,
  실제 정책 실행 가능 판정은 security.console_policy.catalog() 의 live 결과가 담당한다.

통합은 별도 함수 import 로 가능하다(기존 파일 수정 불필요):

    from dbops_console import diagnostic_catalog
    state["diagnostic_catalog"] = diagnostic_catalog.state_section(repo)
    # GET /api/activities/<action_id>
    detail = diagnostic_catalog.detail(repo, action_id)
"""
from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

SCHEMA = "dbops.ui.diagnostic_action_catalog/v1"
DATA_ENV = "AIOPS_DIAGNOSTIC_CATALOG_FILE"
DATA_RELPATHS = (
    "central-console/data/diagnostic_action_catalog.json",
    "data/diagnostic_action_catalog.json",
)
DETAIL_ENDPOINT_FMT = "/api/activities/{action_id}"

# console_policy._ENGINE_ALIASES 와 같은 방향의 정규화(엔진 키 비교용).
ENGINE_KEYS = {
    "postgresql": "postgresql",
    "mysql": "mysql",
    "sqlserver": "sqlserver",
    "oracle": "oracle",
    "valkey_redis": "redis",
    "redis": "redis",
    "dynamodb": "dynamodb",
}

SUMMARY_FIELDS = (
    "action_id", "engine", "engine_key", "case_id", "case_title", "title",
    "action", "entry_kind", "support", "source_slides", "detail_endpoint",
)

REQUIRED_ITEM_FIELDS = (
    "action_id", "engine", "case_id", "action", "entry_kind", "support",
    "source_slides", "historical_support", "execution_linkage", "render_kind",
)
REQUIRED_DOC_FIELDS = ("schema", "counts", "items", "notes", "generated_from", "ppt_coverage")

# source_info()/state_section() 이 읽는 중첩 경로. 적재 시점에 타입까지 검증해
# UI 요청 시점의 KeyError/TypeError 를 구조적으로 없앤다.
REQUIRED_NESTED: tuple[tuple[tuple[str, ...], type], ...] = (
    (("notes",), dict),
    (("generated_from",), dict),
    (("generated_from", "final_json"), str),
    (("ppt_coverage",), dict),
    (("ppt_coverage", "pptx"), dict),
    (("ppt_coverage", "zero_omission"), bool),
    (("ppt_coverage", "missing_in_catalog"), list),
    (("ppt_coverage", "missing_in_pptx"), list),
    (("sources",), list),
)

_CACHE: dict[tuple[str, int, int], dict] = {}

# 응답에 내보내는 문구에는 경로·환경 정보를 담지 않는다.
ERROR_MESSAGES = {
    "catalog_unavailable": "진단·조치 카탈로그 데이터를 읽을 수 없습니다.",
    "catalog_internal_error": "진단·조치 카탈로그 데이터 구조가 올바르지 않습니다.",
}

_LAST_ERROR: dict[str, Any] = {}


def _retain_error(code: str, internal: str) -> None:
    _LAST_ERROR.clear()
    _LAST_ERROR.update(error_code=code, internal_message=internal)


def last_error() -> dict:
    """가장 최근 실패의 내부 메시지. 서버 로깅 전용이며 응답에 넣지 않는다."""
    return dict(_LAST_ERROR)


class CatalogUnavailable(RuntimeError):
    """데이터 파일이 없거나 계약을 만족하지 못할 때.

    깨진 JSON·필드 누락·타입 오류·중복 action_id 를 모두 이 예외로 모아서,
    /api/state 전체가 500 이 되지 않고 diagnostic_catalog 섹션만
    status=unavailable 로 닫히게 한다(fail-closed).
    """


def basename(value: Any) -> str:
    """OS 가 달라도 같은 파일명을 준다.

    Windows 에서 만든 JSON 을 Linux 이미지에서 읽을 때 Path(...).name 은
    "C:\\x\\y.json" 전체를 그대로 돌려주므로 로컬 절대경로가 UI 로 새어 나간다.
    두 flavour 를 모두 적용해 마지막 구성요소만 남긴다.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    name = PurePosixPath(PureWindowsPath(text).name).name
    return name or text


def engine_key(engine: Any) -> str:
    text = str(engine or "").strip().lower().replace("-", "_").replace(" ", "_")
    return ENGINE_KEYS.get(text, text)


def data_path(repo: Path | str | None = None, data_file: Path | str | None = None,
              env: dict | None = None) -> Path:
    env = os.environ if env is None else env
    if data_file:
        return Path(data_file)
    override = env.get(DATA_ENV)
    if override:
        return Path(override)
    # 명시 repo 면 그 root 아래만 본다. package fallback 을 섞으면 요청과 다른
    # repo(혹은 패키지 동봉본) 의 카탈로그를 조용히 읽어버린다.
    if repo is not None:
        roots = [Path(repo)]
    else:
        roots = [Path(__file__).resolve().parent.parent]
    for root in roots:
        for rel in DATA_RELPATHS:
            cand = root / rel
            if cand.is_file():
                return cand
    return roots[0] / DATA_RELPATHS[0]


def _check_type(node: Any, want: type, label: str) -> None:
    if want is bool:
        if not isinstance(node, bool):
            raise CatalogUnavailable(
                f"catalog field {label} has type {type(node).__name__}, expected bool")
        return
    if isinstance(node, bool) or not isinstance(node, want):
        raise CatalogUnavailable(
            f"catalog field {label} has type {type(node).__name__}, expected {want.__name__}")


def _validate(doc: Any, path: Path) -> dict:
    """계약 위반을 전부 CatalogUnavailable 로 모아 fail-closed 로 만든다."""
    if not isinstance(doc, dict):
        raise CatalogUnavailable(f"catalog root is {type(doc).__name__}, expected object: {path}")
    if doc.get("schema") != SCHEMA:
        raise CatalogUnavailable(f"unexpected catalog schema: {doc.get('schema')!r}")
    for field in REQUIRED_DOC_FIELDS:
        if field not in doc:
            raise CatalogUnavailable(f"catalog missing top-level field: {field}")
    if not isinstance(doc["items"], list):
        raise CatalogUnavailable("catalog items is not a list")
    if not isinstance(doc["counts"], dict):
        raise CatalogUnavailable("catalog counts is not an object")
    for keys, want in REQUIRED_NESTED:
        node: Any = doc
        for key in keys:
            if not isinstance(node, dict) or key not in node:
                raise CatalogUnavailable("catalog missing nested field: " + ".".join(keys))
            node = node[key]
        _check_type(node, want, ".".join(keys))
    for pos, src in enumerate(doc["sources"]):
        if not isinstance(src, dict):
            raise CatalogUnavailable(f"catalog sources[{pos}] is not an object")

    index: dict[str, dict] = {}
    for pos, item in enumerate(doc["items"]):
        if not isinstance(item, dict):
            raise CatalogUnavailable(f"catalog item #{pos} is not an object")
        missing = [f for f in REQUIRED_ITEM_FIELDS if f not in item]
        if missing:
            raise CatalogUnavailable(
                f"catalog item #{pos} missing fields: {','.join(missing)}")
        action_id = item["action_id"]
        if not isinstance(action_id, str) or not action_id:
            raise CatalogUnavailable(f"catalog item #{pos} has invalid action_id")
        if action_id in index:
            raise CatalogUnavailable(f"duplicate action_id in catalog: {action_id}")
        support = item["support"]
        if not isinstance(support, dict) or "display_class" not in support:
            raise CatalogUnavailable(f"catalog item {action_id} has invalid support block")
        if not isinstance(item["source_slides"], list):
            raise CatalogUnavailable(f"catalog item {action_id} has invalid source_slides")
        item.setdefault("engine_key", engine_key(item.get("engine")))
        item.setdefault("detail_endpoint", DETAIL_ENDPOINT_FMT.format(action_id=action_id))
        index[action_id] = item

    declared = doc["counts"].get("total_entries")
    if isinstance(declared, int) and not isinstance(declared, bool):
        if declared != len(doc["items"]):
            raise CatalogUnavailable(
                f"counts.total_entries={declared} but items={len(doc['items'])}")
    doc["_index"] = index
    doc["_path"] = str(path)
    return doc


def load_catalog(repo: Path | str | None = None, *,
                 data_file: Path | str | None = None,
                 env: dict | None = None) -> dict:
    path = data_path(repo, data_file, env)
    try:
        if not path.is_file():
            raise CatalogUnavailable(f"catalog data not found: {path}")
        st = path.stat()
        resolved = str(path.resolve())
    except OSError as exc:
        raise CatalogUnavailable(f"catalog data not readable: {path} ({exc})") from exc
    key = (resolved, st.st_mtime_ns, st.st_size)
    cached = _CACHE.get(key)
    if cached is None:
        try:
            raw = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise CatalogUnavailable(f"catalog data unreadable: {path} ({exc})") from exc
        try:
            doc = json.loads(raw)
        except ValueError as exc:
            raise CatalogUnavailable(f"catalog data is not valid JSON: {path} ({exc})") from exc
        cached = _validate(doc, path)
        # 같은 경로의 이전 revision 키를 제거해 캐시 무한 누적을 막는다.
        for stale in [k for k in _CACHE if k[0] == resolved]:
            _CACHE.pop(stale, None)
        _CACHE[key] = cached
    return cached


def _summary_item(item: dict) -> dict:
    return {k: item.get(k) for k in SUMMARY_FIELDS}


def summary(repo: Path | str | None = None, *, engine: Any = None,
            display_class: str | None = None, entry_kind: str | None = None,
            data_file: Path | str | None = None, env: dict | None = None) -> list[dict]:
    """#activities pane 목록. 필터는 선택이며 기본은 전체 286건을 그대로 돌려준다."""
    doc = load_catalog(repo, data_file=data_file, env=env)
    want_engine = engine_key(engine) if engine else None
    out = []
    for item in doc["items"]:
        if want_engine and item["engine_key"] != want_engine:
            continue
        if display_class and item["support"]["display_class"] != display_class:
            continue
        if entry_kind and item["entry_kind"] != entry_kind:
            continue
        out.append(_summary_item(item))
    return out


def detail(repo: Path | str | None = None, action_id: str = "", *,
           data_file: Path | str | None = None, env: dict | None = None) -> dict | None:
    """GET /api/activities/<action_id> 본문. 없으면 None(서버가 404 로 변환)."""
    doc = load_catalog(repo, data_file=data_file, env=env)
    item = doc["_index"].get(str(action_id))
    return None if item is None else {"activity": item}


def counts(repo: Path | str | None = None, *, engine: Any = None,
           data_file: Path | str | None = None, env: dict | None = None) -> dict:
    doc = load_catalog(repo, data_file=data_file, env=env)
    base = dict(doc["counts"])
    if engine:
        key = engine_key(engine)
        rows = [i for i in doc["items"] if i["engine_key"] == key]
        per: dict[str, int] = {}
        for row in rows:
            cls = row["support"]["display_class"]
            per[cls] = per.get(cls, 0) + 1
        base["selected_engine"] = {
            "engine_key": key, "activity_count": len(rows), "by_display_class": per,
        }
    return base


def source_info(repo: Path | str | None = None, *,
                data_file: Path | str | None = None, env: dict | None = None) -> dict:
    """UI 로 보내는 출처 메타. 배포 이동성을 위해 로컬 절대경로는 내보내지 않는다."""
    doc = load_catalog(repo, data_file=data_file, env=env)
    ppt = doc["ppt_coverage"]["pptx"]
    return {
        "catalog_file": basename(doc["_path"]),
        "revision": doc.get("revision"),
        "final_json": basename(doc["generated_from"]["final_json"]),
        "pptx": {
            "file_name": basename(ppt.get("pptx_file_name") or ppt.get("pptx_path")),
            "sha256": ppt.get("pptx_sha256"),
            "sha256_matches_user_attachment": ppt.get("pptx_sha256_matches_user_attachment"),
            "slide_count": ppt.get("slide_count"),
            "notes_count": ppt.get("notes_count"),
        },
        "zero_omission": doc["ppt_coverage"]["zero_omission"],
        "missing_in_catalog": doc["ppt_coverage"]["missing_in_catalog"],
        "missing_in_pptx": doc["ppt_coverage"]["missing_in_pptx"],
        "sources": [
            {k: s.get(k) for k in ("relpath", "role", "sha256", "size")}
            for s in doc["sources"]
        ],
    }


def state_section(repo: Path | str | None = None, *, engine: Any = None,
                  data_file: Path | str | None = None, env: dict | None = None) -> dict:
    """Service.state 최상위 diagnostic_catalog 섹션.

    어떤 데이터 결함에도 예외를 올리지 않는다. /api/state 전체를 500 으로 만들지 않고
    이 섹션만 status=unavailable 로 닫는다(fail-closed).
    """
    try:
        doc = load_catalog(repo, data_file=data_file, env=env)
        return {
            "status": "ok",
            "items": summary(repo, engine=engine, data_file=data_file, env=env),
            "counts": counts(repo, engine=engine, data_file=data_file, env=env),
            "notes": dict(doc["notes"], detail_endpoint=DETAIL_ENDPOINT_FMT,
                          display_classes=sorted({i["support"]["display_class"]
                                                  for i in doc["items"]})),
            "source": source_info(repo, data_file=data_file, env=env),
        }
    except CatalogUnavailable as exc:
        code, internal = "catalog_unavailable", str(exc)
    except (KeyError, TypeError, ValueError, AttributeError, IndexError) as exc:
        code, internal = "catalog_internal_error", f"{type(exc).__name__}: {exc}"
    # 내부 예외 메시지는 서버 로깅용으로만 보관한다(경로·환경 정보 포함).
    _retain_error(code, internal)
    return {
        "status": "unavailable",
        "items": [],
        "counts": {},
        "notes": {"error": ERROR_MESSAGES[code],
                  "error_code": code,
                  "hint": f"{DATA_ENV} 또는 {DATA_RELPATHS[0]} 배치 필요"},
        "source": {},
    }


def policy_crosswalk(repo: Path | str, *, console_policy_module: Any = None,
                     overlay_path: Path | str | None = None,
                     env: dict | None = None) -> dict:
    """#policies pane 안내용. live 정책 항목 수와 문서 활동 수를 '분리해서' 보여준다.

    문서상 지원단계로 실행 가능을 주장하지 않는다. live 숫자는 console_policy 가 낸 값만 쓴다.
    """
    doc = load_catalog(repo, env=env)
    cp = console_policy_module
    if cp is None:
        import importlib.util

        path = Path(repo) / "ai-agent" / "security" / "console_policy.py"
        spec = importlib.util.spec_from_file_location("live_console_policy", path)
        cp = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cp)
    cat = cp.catalog(repo, overlay_path=overlay_path, env=env)
    per_engine: dict[str, dict] = {}
    for item in cat["items"]:
        row = per_engine.setdefault(item["engine"], {"policy_items": 0, "editable": 0})
        row["policy_items"] += 1
        if not item["locked_reason"]:
            row["editable"] += 1
    for key, row in per_engine.items():
        row["document_activities"] = sum(1 for i in doc["items"] if i["engine_key"] == key)
    return {
        "live_policy": {
            "policy_file": cat["policy_file"],
            "item_count": len(cat["items"]),
            "by_engine": per_engine,
            "axis": "실행 모드 정책(현재 코드가 실제로 실행할 수 있는 조치)",
        },
        "document_activities": {
            "total": doc["counts"]["total_entries"],
            "axis": "문서 기준 진단·조치 활동 전체(읽기 전용 목록)",
            "revision": doc.get("revision"),
        },
        "separation_note": (
            "두 숫자는 서로 다른 축이다. 정책 항목 수가 활동 수보다 적은 것은 활동 목록이 "
            "줄어든 것이 아니며, 활동이 모두 실행 가능하다는 뜻도 아니다."
        ),
    }


__all__ = [
    "SCHEMA", "DATA_ENV", "DETAIL_ENDPOINT_FMT", "SUMMARY_FIELDS",
    "REQUIRED_ITEM_FIELDS", "REQUIRED_DOC_FIELDS", "REQUIRED_NESTED",
    "CatalogUnavailable", "engine_key", "data_path", "load_catalog",
    "summary", "detail", "counts", "source_info", "state_section", "policy_crosswalk",
    "basename", "ERROR_MESSAGES", "last_error",
]
