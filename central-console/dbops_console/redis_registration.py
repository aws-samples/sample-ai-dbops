"""dbops_console.redis_registration — Valkey/Redis INFO_FIELD 등록(로컬 파일 변경안만).

SQL 등록(script_registration.py)과 완전히 분리된 Redis 전용 helper 다. SQL 쪽 계약은 건드리지 않는다:
  - script_registration.ENGINES(SQL 4종)·PAYLOAD_KEYS·_hash/RULES_VERSION·plan() 반환 의미 불변
  - scripts/lib/dbops_assignments.py 의 ENGINES/UNSUPPORTED_ENGINES["redis"] 불변(SQL 배치와 Redis 분리 유지)
  - 원본 Lua(custom-metrics/redis/redis-custom-metrics.lua)는 편집하지 않는다(렌더러가 래핑한다).

저장 대상은 등록 원본 파일 한 개(REGISTRY_REL — 이름은 .yaml, 내용은 정규 JSON 한 문서)뿐이다. 게시되는 Lua(ConfigMap
redis-custom-lua 의 redis-custom-metrics.lua)는 공유 렌더러(scripts/lib/dbops_redis_scripts.py)의
render(base, registry_bytes) 결과다. 이 모듈은 렌더러를 *구현하지 않고* 계약된 bytes API 만 직접 호출한다.

  parse_registry(data: bytes) -> list[dict]     ← 레지스트리 bytes 를 UTF-8 로 해석하는 유일한 지점
  dump_registry(items) -> bytes                 ← 정규 직렬화(ASCII). 콘솔은 자체 JSON 인코더를 쓰지 않는다
  render(base: bytes, registry: bytes) -> bytes ← 활성 0건이면 원본과 바이트 동일
  SCHEMA / REGISTRY_REL / BASE_REL / MAX_ITEMS / MAX_REGISTRY_BYTES / RegistryError(code, path)

fail-closed: 등록 파일·렌더러(lib)·CLI·원본 Lua 중 하나라도 없거나 손상이면 등록·게시 계획을 만들지 않는다
(apply_config.source_bindings 는 없는 파일을 조용히 건너뛰므로 이 모듈이 존재를 명시적으로 확인한다). "파일 없음 = 0건" 은 없다.

해시는 SQL 과 별개다(RULES_VERSION="redis-script-registration/1"):
  source_hash(pre)        — 이 변경안을 쓰기 직전 Redis 게시 입력 전체의 해시(payload.source_hash 와 대조)
  after_source_hash       — 변경안이 저장된 뒤에 있어야 하는 해시(승인 대상)
  post_save_source_hash   — 저장 뒤 게시 시점에 실제로 다시 계산한 해시(verify_post_save 가 after 와 대조)
  rendered_sha256         — 게시될 Lua bytes 의 sha256(렌더 결과) — apply_config 의 content-redis-lua exact 대조 기준값

검증만 한다: Redis 접속·명령 실행·네트워크·하위 프로세스·파일 쓰기 없음. 통과는 '형식/정책 검증 통과' 이지
실제 INFO 필드 존재·exporter 반영·수집 동작을 보장하지 않는다.
"""
from __future__ import annotations

import copy
import hashlib
import re

from . import apply_config
from .collection import ConfigError, file_change, load_repo_module, safe_repo_path, sha256_text
from .errors import ConsoleError

RULES_VERSION = "redis-script-registration/1"
ENGINE = "redis"
COMMAND = "INFO_FIELD"
ACTIONS = ("create", "enable", "disable", "delete")
LIB_REL = "scripts/lib/dbops_redis_scripts.py"
CLI_REL = "scripts/render-redis-lua.py"
#: 렌더러·CM 계약 경로. 렌더러 lib 의 REGISTRY_REL/BASE_REL 과 다르면 fail-closed(_lib).
REGISTRY_REL = "custom-metrics/redis/console-scripts.yaml"
BASE_LUA_REL = "custom-metrics/redis/redis-custom-metrics.lua"
#: 하나라도 없거나 apply_config 바인딩에서 빠지면 계획을 만들지 않는다.
REQUIRED_SOURCES = (REGISTRY_REL, BASE_LUA_REL, LIB_REL, CLI_REL)
MAX_LUA_BYTES = 900000          # 콘솔·CM 동일 게시 한도(계약)
ID_MAX = 64                      # 요청 크기 상한일 뿐이다. id 규칙의 최종 판정은 렌더러(ID_RE)
FIELD_MAX = 64
DESCRIPTION_MAX = 200
_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_ITEM_KEYS = {"id", "command", "args", "enabled", "description"}
_ACTION_KEYS = {
    "create": {"engine", "action", "item", "source_hash"},
    "enable": {"engine", "action", "id", "source_hash"},
    "disable": {"engine", "action", "id", "source_hash"},
    "delete": {"engine", "action", "id", "source_hash"},
}
_REQUIRED_LIB = ("SCHEMA", "REGISTRY_REL", "BASE_REL", "MAX_ITEMS", "MAX_REGISTRY_BYTES", "RegistryError",
                 "INFO_FIELDS", "parse_registry", "dump_registry", "render")

COLLECTION = {
    "tier": None,
    "cadence": "every_scrape",
    "extra_redis_commands": 0,
    "source": "INFO 1회 응답에서 파생(기존 Lua 의 info 문자열) — 추가 Redis 명령 없음",
    "tier_note": ("Redis tier 파일(realtime/standard/deep)은 해석·경보 주기 권고이며 Lua 는 exporter 의 매 scrape 마다 "
                  "1회 실행됩니다. 등록 항목은 tier 로 배치되지 않고 모든 tier 에서 같은 scrape 에 수집됩니다."),
}
NOTES = [
    "등록은 INFO 응답의 숫자 필드를 redis_script_values{key=<id>} 로 추가 노출하는 항목뿐입니다. 자유 Lua·키 조회·"
    "추가 Redis 명령은 등록할 수 없습니다.",
    "저장은 등록 원본 파일만 바꿉니다. 클러스터에는 저장 뒤 '운영 반영'(엔진 단위 게시)으로 올라가며, 결과는 "
    "'게시됨 · 수집 확인 안 됨'이지 '검증됨'이 아닙니다.",
    "중앙 설정에 게시한 내용은 정확히 대조하지만 수집기가 새 Lua 를 읽어 지표를 실제로 "
    "내보내는지는 이 변경안이 증명하지 않습니다(부분 증거/미검증).",
]
WARNING = ("이 검증은 INFO 필드가 대상 서버에 실제로 존재하는지, exporter 가 새 Lua 를 적재하는지 보장하지 않습니다. "
           "없는 필드는 해당 지표가 나오지 않을 뿐 다른 지표를 막지 않아야 하며(렌더러 계약) 별도 확인이 필요합니다.")


# ─────────────────────────────────────────────────────────────────────────────
# 렌더러·입력 파일 적재(읽기만) — 모두 fail-closed
# ─────────────────────────────────────────────────────────────────────────────
def _source_changed():
    raise ConsoleError("source_changed", "읽은 뒤 Redis 게시 소스(등록 원본·렌더러·원본 Lua 등)가 바뀌었습니다. "
                                         "다시 읽고 작성하세요.", 409)


def _require_sources(repo):
    for relative in REQUIRED_SOURCES:
        if not safe_repo_path(repo, relative).is_file():
            raise ConfigError("Redis 등록 입력 %s 가 없습니다 — 0건으로 간주하지 않고 중단합니다(기본 빈 등록 파일·렌더러·CLI 는 "
                              "root/installer 에 함께 있어야 합니다)" % relative)


def _lib(repo):
    """공유 렌더러를 파일 경로로 적재한다. 내용 해시를 별칭에 넣어 내용이 바뀌면 다시 적재한다."""
    path = safe_repo_path(repo, LIB_REL)
    if not path.is_file():
        raise ConfigError("Redis 등록 렌더러(%s)가 없습니다" % LIB_REL)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()[:12]
    module = load_repo_module(repo, LIB_REL, "redis_scripts_" + digest)
    missing = [name for name in _REQUIRED_LIB if not hasattr(module, name)]
    if missing:
        raise ConfigError("Redis 등록 렌더러 계약 위반: %s 없음" % ", ".join(missing))
    if module.REGISTRY_REL != REGISTRY_REL or module.BASE_REL != BASE_LUA_REL:
        raise ConfigError("Redis 등록 렌더러의 경로 상수가 계약과 다릅니다(%s / %s)"
                          % (str(module.REGISTRY_REL)[:80], str(module.BASE_REL)[:80]))
    return module


def _call(label, function, *args):
    """렌더러 예외를 콘솔 오류로 환산한다(안정 code/path 만, 길이 제한)."""
    try:
        return function(*args)
    except ConfigError:
        raise
    except Exception as exc:
        code, path = getattr(exc, "code", None), getattr(exc, "path", "")
        detail = ("%s %s" % (code, path)).strip() if code else type(exc).__name__
        raise ConfigError("%s 실패: %s" % (label, str(detail)[:160]))


def _read_inputs(repo):
    """(lib, base_lua_bytes, registry_bytes). 등록 bytes 는 해석하지 않고 그대로 돌려준다."""
    _require_sources(repo)
    lib = _lib(repo)
    base = safe_repo_path(repo, BASE_LUA_REL).read_bytes()
    if not base or len(base) > MAX_LUA_BYTES:
        raise ConfigError("원본 Lua 가 비었거나 콘솔 한도(%d bytes)보다 큽니다" % MAX_LUA_BYTES)
    with safe_repo_path(repo, REGISTRY_REL).open("rb") as handle:
        registry = handle.read(int(lib.MAX_REGISTRY_BYTES) + 1)      # 과대 파일은 parse_registry 가 거절한다
    return lib, base, registry


def _parse(lib, registry):
    """레지스트리 bytes → 검증된 items. 레지스트리 UTF-8 해석은 렌더러 parse_registry 한 곳뿐이다."""
    items = _call("등록 파일 검증", lib.parse_registry, registry)
    if not isinstance(items, list):
        raise ConfigError("렌더러 parse_registry 가 목록을 돌려주지 않았습니다")
    return items


def _render(lib, base, registry, items):
    """렌더 + 콘솔이 확인할 수 있는 불변식(활성 0건=원본 바이트 동일, 크기)."""
    out = _call("Lua 렌더", lib.render, base, registry)
    if not isinstance(out, bytes) or not out:
        raise ConfigError("렌더러 render 가 비어 있지 않은 bytes 를 돌려주지 않았습니다")
    if not any(i.get("enabled") for i in items) and out != base:
        raise ConfigError("활성 항목이 0건인데 렌더 결과가 원본 Lua 와 바이트 단위로 다릅니다")
    if len(out) > MAX_LUA_BYTES:
        raise ConfigError("렌더 결과가 게시 한도(%d bytes)보다 큽니다" % MAX_LUA_BYTES)
    return out


def _need_apply_config():
    if not callable(getattr(apply_config, "rendered_redis_lua", None)):
        raise ConfigError("apply_config 가 렌더 결과 게시 단계(rendered_redis_lua)를 제공하지 않아 Redis 등록 게시를 만들 수 없습니다")


# ─────────────────────────────────────────────────────────────────────────────
# 해시(SQL 과 별개)
# ─────────────────────────────────────────────────────────────────────────────
def _hash(bindings):
    body = "\n".join("%s %s" % (path, bindings[path]) for path in sorted(bindings))
    return sha256_text(RULES_VERSION + "\n" + body)


def _bound(repo, proposed=None):
    """Redis 게시 입력 바인딩. REQUIRED_SOURCES 가 하나라도 빠지면(없는 파일은 조용히 건너뛰므로) 중단한다."""
    try:
        bindings = apply_config.source_bindings(repo, ENGINE, proposed)
    except ConfigError:
        raise
    except (ValueError, OSError) as exc:       # UnicodeDecodeError(비 UTF-8) 포함 — 읽지 못한 입력은 조용히 넘기지 않는다
        raise ConfigError("Redis 게시 입력을 읽지 못했습니다(UTF-8 이 아니거나 읽기 실패): %s" % type(exc).__name__)
    missing = [path for path in REQUIRED_SOURCES if path not in bindings]
    if missing:
        raise ConfigError("Redis 게시 입력 바인딩에 %s 가 없습니다(apply_config.ENGINE_SOURCES[\"redis\"] 갱신·파일 존재 필요)"
                          % ", ".join(missing))
    return bindings


def current_hash(repo):
    return _hash(_bound(repo))


# ─────────────────────────────────────────────────────────────────────────────
# 입력 검증(엄격 스키마 — 모양·형·크기만). 항목 내용 규칙(id 형식·필드 허용목록·문자 정책)은 렌더러가 최종 판정한다.
# ─────────────────────────────────────────────────────────────────────────────
def _text(value, label, maximum):
    if type(value) is not str or not 1 <= len(value) <= maximum:
        raise ConfigError("%s 은(는) 1~%d자 문자열이어야 합니다" % (label, maximum))
    return value


def _validate_payload(payload):
    if not isinstance(payload, dict):
        raise ConfigError("등록 요청은 객체여야 합니다")
    action = payload.get("action")
    if not isinstance(action, str) or action not in ACTIONS:
        raise ConfigError("action 은 %s 중 하나여야 합니다" % "/".join(ACTIONS))
    if set(payload) != _ACTION_KEYS[action]:
        extra = sorted(str(k)[:30] for k in set(payload) - _ACTION_KEYS[action])
        missing = sorted(_ACTION_KEYS[action] - set(payload))
        raise ConfigError("%s 요청 항목이 올바르지 않습니다 (불필요: %s / 누락: %s)"
                          % (action, ", ".join(extra) or "-", ", ".join(missing) or "-"))
    if payload["engine"] != ENGINE:
        raise ConfigError("이 경로는 redis 전용입니다")
    if not isinstance(payload["source_hash"], str) or not _HASH_RE.match(payload["source_hash"]):
        raise ConfigError("source_hash 형식이 올바르지 않습니다")
    if action != "create":
        return {"action": action, "id": _text(payload["id"], "id", ID_MAX)}
    item = payload["item"]
    if not isinstance(item, dict) or set(item) != _ITEM_KEYS:
        raise ConfigError("item 은 %s 만 가져야 합니다" % ", ".join(sorted(_ITEM_KEYS)))
    _text(item["id"], "item.id", ID_MAX)
    if item["command"] != COMMAND:
        raise ConfigError("command 는 %s 만 허용됩니다(자유 Lua·키 명령 등록 금지)" % COMMAND)
    args = item["args"]
    if not isinstance(args, dict) or set(args) != {"field"}:
        raise ConfigError("args 는 field 하나만 가져야 합니다")
    _text(args["field"], "args.field", FIELD_MAX)
    if type(item["enabled"]) is not bool:
        raise ConfigError("enabled 는 true/false 여야 합니다")
    _text(item["description"], "description", DESCRIPTION_MAX)
    return {"action": action, "id": item["id"], "item": {
        "id": item["id"], "command": COMMAND, "args": {"field": args["field"]},
        "enabled": item["enabled"], "description": item["description"]}}


def _apply_action(items, spec):
    """항목 목록에 변경 한 건만 적용한 새 목록. 입력 목록은 바꾸지 않는다."""
    items = copy.deepcopy(items)
    index = {item["id"]: n for n, item in enumerate(items)}
    action, ident = spec["action"], spec["id"]
    if action == "create":
        if ident in index:
            raise ConfigError("이미 등록된 id 입니다: %s" % ident[:80])
        items.append(spec["item"])
    else:
        if ident not in index:
            raise ConfigError("등록되지 않은 id 입니다: %s" % ident[:80])
        position = index[ident]
        if action == "delete":
            del items[position]
        else:
            wanted = action == "enable"
            if bool(items[position].get("enabled")) == wanted:
                raise ConfigError("이미 %s 상태입니다: %s" % ("사용" if wanted else "사용 안 함", ident[:80]))
            items[position]["enabled"] = wanted
    return items


def _row(item):
    return {"id": item["id"], "command": item["command"], "args": dict(item["args"]),
            "enabled": bool(item["enabled"]), "description": item["description"],
            "collected": "every_scrape" if item["enabled"] else "excluded",
            "extra_redis_commands": 0, "emitted_key": item["id"]}


def _enabled_ids(items):
    return [item["id"] for item in items if item.get("enabled")]


def _sha(data):
    return hashlib.sha256(data).hexdigest()


# ─────────────────────────────────────────────────────────────────────────────
# 조회
# ─────────────────────────────────────────────────────────────────────────────
def read(repo) -> dict:
    """화면용 카탈로그. 입력을 못 읽거나 손상이면 supported=False 와 이유(등록 막음, 0건으로 가장하지 않음)."""
    row = {"engine": ENGINE, "supported": True, "reason": "", "source_hash": None, "source_bindings": {},
           "registry_path": REGISTRY_REL, "items": [], "fields": None, "field_kinds": None,
           "actions": list(ACTIONS), "collection": dict(COLLECTION),
           "limits": {"max_items": None, "description_max": DESCRIPTION_MAX, "id_max": ID_MAX, "id_pattern": None,
                      "command": COMMAND}, "notes": list(NOTES), "warnings": [WARNING]}
    try:
        lib, base, registry = _read_inputs(repo)
        items = _parse(lib, registry)                 # 렌더러의 안정 오류 code 가 먼저 보이도록 파싱·렌더를 바인딩보다 먼저 한다
        _render(lib, base, registry, items)
        bindings = _bound(repo)
        _need_apply_config()
        pattern = getattr(lib, "ID_RE", None)
        row.update(source_hash=_hash(bindings), source_bindings=bindings, items=[_row(i) for i in items],
                   fields=sorted(str(f) for f in lib.INFO_FIELDS), field_kinds=dict(lib.INFO_FIELDS))
        row["limits"].update(max_items=int(lib.MAX_ITEMS),
                             description_max=int(getattr(lib, "MAX_DESCRIPTION", DESCRIPTION_MAX)),
                             id_pattern=getattr(pattern, "pattern", None))
        if _bound(repo) != bindings:
            _source_changed()
    except ConfigError as exc:
        row.update(supported=False, source_hash=None,
                   reason="Redis 등록을 막았습니다 — 등록 파일/렌더러/원본 Lua 를 검증할 수 없습니다: %s" % str(exc)[:240])
    return row


# ─────────────────────────────────────────────────────────────────────────────
# 변경안
# ─────────────────────────────────────────────────────────────────────────────
def _inverse(spec, before_items):
    """service.rollback 용 되돌림 payload(source_hash 는 rollback 시점에 다시 채운다)."""
    base = {"engine": ENGINE, "source_hash": "0" * 64}
    if spec["action"] == "create":
        return dict(base, action="delete", id=spec["id"])
    if spec["action"] == "enable":
        return dict(base, action="disable", id=spec["id"])
    if spec["action"] == "disable":
        return dict(base, action="enable", id=spec["id"])
    old = next(i for i in before_items if i["id"] == spec["id"])
    return dict(base, action="create", item={"id": old["id"], "command": old["command"],
                                              "args": {"field": old["args"]["field"]},
                                              "enabled": bool(old["enabled"]), "description": old["description"]})


def plan(repo, payload):
    """-> (file_changes, previous_payload, plan_meta). 파일을 쓰지 않는다. Redis 명령도 실행하지 않는다."""
    spec = _validate_payload(payload)
    _need_apply_config()
    lib, base, registry_before = _read_inputs(repo)
    bindings = _bound(repo)
    pre_hash = _hash(bindings)
    if payload["source_hash"] != pre_hash:
        _source_changed()

    items_before = _parse(lib, registry_before)
    rendered_before = _render(lib, base, registry_before, items_before)

    items_after = _apply_action(items_before, spec)
    if len(items_after) > int(lib.MAX_ITEMS):
        raise ConfigError("등록 항목은 최대 %d개입니다(비활성 포함)" % int(lib.MAX_ITEMS))
    data = _call("등록 파일 직렬화", lib.dump_registry, items_after)       # 콘솔은 자체 JSON 인코더를 쓰지 않는다
    if type(data) is not bytes or not data:
        raise ConfigError("렌더러 dump_registry 가 bytes 를 돌려주지 않았습니다")
    try:
        after_text = data.decode("utf-8")                                   # store 용 문자열 변환 — 이 decode 한 번뿐
    except UnicodeDecodeError:
        raise ConfigError("렌더러 dump_registry 결과가 UTF-8 이 아닙니다")
    reencoded = after_text.encode("utf-8")
    if reencoded != data:
        raise ConfigError("저장 본문을 다시 인코딩한 결과가 렌더러 출력과 다릅니다")
    if _parse(lib, reencoded) != items_after:                              # 다시 encode → parse_registry 로 검증
        raise ConfigError("저장 본문을 다시 읽은 결과가 변경안과 다릅니다")
    rendered_after = _render(lib, base, reencoded, items_after)

    proposed = {REGISTRY_REL: after_text}
    change = file_change(repo, REGISTRY_REL, after_text)
    if not change:
        raise ConfigError("변경안이 비어 있습니다")
    if _bound(repo) != bindings:
        _source_changed()
    after_bindings = _bound(repo, proposed)
    # 승인 시점에 apply_config 의 게시 단계(content-redis-lua)가 계산할 값과 콘솔 렌더 해시가 같아야 한다.
    if sha256_text(apply_config.rendered_redis_lua(repo, proposed)) != _sha(rendered_after):
        raise ConfigError("apply_config 의 렌더 결과가 콘솔 렌더 결과와 다릅니다")
    after_hash = _hash(after_bindings)
    meta = {"kind": "script_registration", "engine": ENGINE, "action": spec["action"], "script_id": spec["id"],
            "enabled": any(i["id"] == spec["id"] and i["enabled"] for i in items_after),
            "registry_path": REGISTRY_REL, "affected_sources": [REGISTRY_REL],
            "enabled_before": _enabled_ids(items_before), "enabled_after": _enabled_ids(items_after),
            "extra_redis_commands": 0, "collection": dict(COLLECTION),
            "rendered": {"configmap": "redis-custom-lua", "key": "redis-custom-metrics.lua",
                         "before_sha256": _sha(rendered_before), "after_sha256": _sha(rendered_after),
                         "before_bytes": len(rendered_before), "after_bytes": len(rendered_after),
                         "changes_published_lua": rendered_before != rendered_after},
            "notes": list(NOTES), "warnings": [WARNING],
            "rules_version": RULES_VERSION,
            "source_bindings": bindings, "source_hash": pre_hash,
            "after_source_bindings": after_bindings, "after_source_hash": after_hash,
            "publish_version": apply_config.plan_version(after_bindings),
            "requires_publish": ["bash scripts/central-sync.sh publish redis --version <plan>"],
            "sql_executed": False, "redis_commands_executed": 0,
            "requires_redeploy": True, "live_supported": False}
    return [change], _inverse(spec, items_before), meta


# ─────────────────────────────────────────────────────────────────────────────
# 게시 직전 post-save 바인딩(publication.execute 가 클러스터 접근 전에 호출)
# ─────────────────────────────────────────────────────────────────────────────
def verify_post_save(plan_doc, want):
    """승인된 '저장 후' 상태(want)와 지금 apply_config 가 만든 게시 계획(plan_doc)이 같은지 대조한다.

    세 해시를 따로 보고한다 — pre(등록 시점), approved after(승인된 기대값), post_save(지금 실제 계산값).
    plan_doc 의 값만 쓰므로 디스크를 다시 읽지 않는다(검사와 게시 사이 TOCTOU 없음)."""
    bindings = plan_doc.get("source_bindings") or {}
    observed = _hash(bindings) if bindings else None
    rendered = next((step["expect"]["configmap_data"]["sha256"] for step in plan_doc.get("steps") or []
                     if step.get("id") == "content-redis-lua"), None)
    problems = []
    absent = [path for path in REQUIRED_SOURCES if path not in bindings]
    if absent:
        problems.append("source_missing: 게시 입력이 바인딩에 없습니다 (%s)" % ", ".join(absent))
    if observed != want.get("after_source_hash"):
        problems.append("source_hash: 저장 후 소스(등록 원본·렌더러·CLI·원본 Lua·게시 스크립트)가 승인된 기대값과 다릅니다")
    if plan_doc.get("version") != want.get("version"):
        problems.append("version: 게시 버전이 승인된 값과 다릅니다")
    if rendered != want.get("rendered_sha256"):
        problems.append("rendered_sha256: 게시될 Lua 의 내용 해시가 승인된 값과 다릅니다")
    return {"engine": ENGINE, "match": not problems, "problems": problems,
            "approved_pre_source_hash": want.get("pre_source_hash"),
            "approved_after_source_hash": want.get("after_source_hash"),
            "post_save_source_hash": observed,
            "approved_version": want.get("version"), "post_save_version": plan_doc.get("version"),
            "approved_rendered_sha256": want.get("rendered_sha256"), "post_save_rendered_sha256": rendered}
