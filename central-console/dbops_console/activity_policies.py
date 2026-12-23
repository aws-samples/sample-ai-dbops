"""Per-action_id policy configuration for every diagnostic catalog activity (local file only).

Each catalog action_id owns one record in central-console/config/activity-policies.json. Modes above
report_only are offered only for the reviewed LINKS below, and never above the current common policy
(ai_bridge.policy_catalog). Nothing here dispatches, executes or deploys; the runtime (ai-agent/security/console_policy.py
apply_activity_restriction, restriction-only, fail-closed) reads the file only when AIOPS_ACTIVITY_POLICY_FILE
names it; the console cannot verify the executor injection, so runtime_status stays env_injection_required.
"""
import hashlib
import json
import os
import re
from pathlib import Path

from . import ai_bridge
from . import diagnostic_catalog as DC
from .errors import ConsoleError
from .store import safe_path, universal

RULES_VERSION = "activity-policies/1"
SCHEMA = "dbops.console.activity_policies/v1"
CONFIG_REL = "central-console/config/activity-policies.json"
MODES = ("report_only", "approval", "auto")
RANK = {mode: index for index, mode in enumerate(MODES)}
PAYLOAD_KEYS = {"action_id", "engine", "mode", "source_hash"}
CLEANUP_KEYS = {"remove_orphans", "action_ids", "source_hash"}
RECORD_KEYS = {"action_id", "engine", "mode"}
RECORD_OPTIONAL = {"policy_action"}
REVERT = "default"
ACTION_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")
HASH = re.compile(r"[0-9a-f]{64}")
ENGINE_KEYS = ("mysql", "postgresql", "sqlserver", "oracle", "redis", "dynamodb")
MAX_CONFIG_BYTES = 1024 * 1024
MAX_CATALOG_BYTES = 64 * 1024 * 1024
OVERLAY_ENV = "AIOPS_CONSOLE_POLICY_FILE"
DEPENDENCIES = (
    "ai-agent/policy/action_policy.yaml",
    "ai-agent/policy/policy_engine.py",
    "ai-agent/config/console_action_overrides.yaml",
    "ai-agent/security/allowed_actions.yaml",
    "ai-agent/security/console_policy.py",
    "ai-agent/security/human_only_guard.py",
    "ai-agent/security/action_guard.py",
    "central-console/dbops_console/activity_policies.py",
    "central-console/dbops_console/diagnostic_catalog.py",
    "central-console/dbops_console/ai_bridge.py",
    CONFIG_REL,
)
TOOLS_DIR = "ai-agent/tools"

_NOT_CONNECTED = "실행 경로 연결: 승인된 정책 파일을 실행기에 연결한 경우에만 제한 방향으로 읽습니다(미연결이면 읽지 않음). 실제 자동·승인 실행이 활성화된 것은 아닙니다."
_DISPATCH = "같은 (엔진, 조치)를 공유하는 여러 항목은 가장 제한적인 모드가 적용됩니다. 실행기의 실제 연결과 운영 결과는 검증되지 않았습니다."
_KILL_SCOPE = ("기존 KILL 도구는 실행 직전 performance_schema.data_lock_waits 로 현재 다른 세션을 차단 중인지 재검사합니다. "
               "현재 차단 중인 트랜잭션만 대상이며 단순 장기 트랜잭션·read view 보유만으로는 종료하지 않습니다(skipped).")

# Reviewed explicit linkage (reports/ai-dbops-item-policy-20261112/LINKAGE_REVIEW.json + lead review).
# Only these IDs may exceed report_only. Excluded on purpose: PG-TS-002-A02 (FREEZE is not
# VACUUM_ANALYZE), PG-TS-001-A01/PG-TS-004-A01 (no PostgreSQL KILL_SESSION gate).
LINKS = {
    "MY-TS-002-A02": ("MySQL", "mysql", "KILL_SESSION", "mysql_action_tools.py#kill_blocking_query", "approval",
                      [_KILL_SCOPE, "종료 실행은 운영자 승인 후 수행합니다.", "trx_id→thread_id 변환은 도구 밖에서 확인해야 합니다."]),
    "MY-TS-003-A01": ("MySQL", "mysql", "KILL_SESSION", "mysql_action_tools.py#kill_blocking_query", "approval",
                      [_KILL_SCOPE, "루트 가해 세션 확정 전 종료하지 않습니다.", "커밋 유도는 도구 밖이며 KILL만 매핑됩니다(부분 매핑)."]),
    "MY-TS-006-A01": ("MySQL", "mysql", "KILL_SESSION", "mysql_action_tools.py#kill_blocking_query", "approval",
                      [_KILL_SCOPE, "idle in transaction과 실행 중 장기 트랜잭션을 구분해야 합니다."]),
    "MY-TS-007-A01": ("MySQL", "mysql", "KILL_SESSION", "mysql_action_tools.py#kill_blocking_query", "approval",
                      [_KILL_SCOPE, "read view 보유 후보를 단정하지 않습니다."]),
    "MY-TS-002-A03": ("MySQL", "mysql", "ALTER_ADD_INDEX_INPLACE", "mysql_action_tools.py#create_index_online", "approval",
                      ["원문: 즉시 생성 금지, DDL 수행 여부·시점은 사람이 결정합니다."]),
    "MY-TS-011-A01": ("MySQL", "mysql", "ALTER_ADD_INDEX_INPLACE", "mysql_action_tools.py#create_index_online", "approval",
                      ["인덱스 추가/쿼리 재작성 택일 항목 중 인덱스 DDL만 매핑됩니다(쿼리 재작성은 도구 밖)."]),
    "MY-TS-011-A02": ("MySQL", "mysql", "ANALYZE_TABLE", "mysql_action_tools.py#analyze_table", "approval",
                      ["계획 변동 위험이 있어 적용 시점은 사람이 정합니다.", "쿼리 힌트 검토는 도구 밖입니다(부분 매핑)."]),
    "PG-TS-010-A01": ("PostgreSQL", "postgresql", "ANALYZE", "db_action_tools.py#run_analyze", "auto",
                      ["parent_analyze_age는 대리값이며 확장통계 노후로 단정하지 않습니다.", "CREATE STATISTICS 경로는 없습니다(부분 매핑)."]),
    "PG-TS-029-A01": ("PostgreSQL", "postgresql", "ANALYZE", "db_action_tools.py#run_analyze", "auto",
                      ["대상 테이블 지정과 DML 변화량 확인이 선행돼야 합니다."]),
    "PG-TS-003-A02": ("PostgreSQL", "postgresql", "VACUUM_ANALYZE", "db_action_tools.py#run_vacuum", "approval",
                      ["대형 테이블은 저부하 시간대에 수행해야 하므로 승인 상한입니다."]),
    "PG-TS-030-A01": ("PostgreSQL", "postgresql", "VACUUM_ANALYZE", "db_action_tools.py#run_vacuum", "approval",
                      ["원문의 일반 VACUUM과 실행 문장 VACUUM ANALYZE가 다릅니다(부분 매핑)."]),
    "PG-TS-028-A01": ("PostgreSQL", "postgresql", "CREATE_INDEX_CONCURRENTLY", "db_action_tools.py#create_index", "approval",
                      ["원문: 제안을 자동 승격해 실행하지 않습니다."]),
    "PG-TS-032-A01": ("PostgreSQL", "postgresql", "REINDEX_CONCURRENTLY", "db_action_tools.py#reindex_concurrently", "approval",
                      ["적용성 평가 항목이며 버전·여유 공간 확인이 선행돼야 합니다."]),
}

NOTES = [
    "모든 항목의 기본은 상세 보고(report_only)이며 사용자가 직접 조치합니다.",
    "항목별 정책은 로컬 구성만 저장합니다. 승인된 파일을 실행기에 연결한 경우에만 제한 방향으로 읽으며, 연결하지 않으면 적용되지 않습니다. 콘솔에서는 실행기 연결·실행 여부를 확인할 수 없습니다. 저장만으로 자동·승인 실행이 활성화된 것이 아닙니다.",
    "저장은 선택한 항목의 설정 한 건만 바꿉니다. 공통 조치 정책은 바꾸지 않습니다.",
    "기본인 상세 보고보다 적극적인 방식은 검토된 명시 실행 참조 13개 항목에만, 현재 공통 정책의 허용 범위와 현재 방식을 넘지 않는 범위에서 제공합니다.",
    "구성 파일이 없으면 모든 항목을 기본값으로 읽습니다. 파일이 손상되거나 허용 범위를 벗어나면 기본값으로 대체하지 않고 조회와 저장을 거부합니다.",
    "이 화면에서 운영 실행기로 직접 반영하지 않습니다.",
    "설정한 DB 엔진과 조사 항목의 연결을 확인하세요.",
    "원본 설정 파일이 바뀌면 새로 읽어 확인합니다. 콘솔 코드 변경 후에는 콘솔 재시작이 필요합니다.",
]


def _invalid_config(detail):
    return ConsoleError("activity_policies_invalid",
                        "항목별 정책 구성 파일을 사용할 수 없어 기본값으로 대체하지 않았습니다: " + detail, 503)


def _source_changed():
    return ConsoleError("source_changed", "카탈로그·정책·실행 도구·구성 파일이 바뀌었습니다. 새로고침 후 다시 작성하세요.", 409)


def _read_bytes(path, limit, label):
    if not path.exists():
        return None
    if not path.is_file():
        raise ConsoleError("activity_policy_source_invalid", "판정 의존 파일이 일반 파일이 아닙니다: " + label, 503)
    raw = path.read_bytes()
    if len(raw) > limit:
        raise ConsoleError("activity_policy_source_invalid", "판정 의존 파일이 허용 크기를 초과했습니다: " + label, 503)
    return raw


def _digest(raw):
    return None if raw is None else hashlib.sha256(raw).hexdigest()


def _catalog_location(repo):
    path = DC.data_path(repo)
    root = Path(repo).resolve()
    try:
        relative = path.resolve().relative_to(root).as_posix()
    except ValueError:
        return path, "external-catalog:" + DC.basename(path)
    return safe_path(root, relative), relative


def _snapshot(repo):
    """Read every dependency once. The catalog and config bytes returned are the ones hashed."""
    root = Path(repo).resolve()
    bindings = {}
    catalog_path, catalog_label = _catalog_location(root)
    catalog_raw = _read_bytes(catalog_path, MAX_CATALOG_BYTES, catalog_label)
    bindings[catalog_label] = _digest(catalog_raw)
    config_raw = None
    for relative in DEPENDENCIES:
        raw = _read_bytes(safe_path(root, relative), MAX_CATALOG_BYTES, relative)
        bindings[relative] = _digest(raw)
        if relative == CONFIG_REL:
            config_raw = raw
    tools = safe_path(root, TOOLS_DIR)
    if tools.is_dir():
        for path in sorted(tools.glob("*.py")):
            relative = TOOLS_DIR + "/" + path.name
            bindings[relative] = _digest(_read_bytes(safe_path(root, relative), MAX_CATALOG_BYTES, relative))
    else:
        bindings[TOOLS_DIR + "/"] = None
    overlay = str(os.environ.get(OVERLAY_ENV) or "").strip()
    if overlay:
        raw = _read_bytes(Path(overlay), MAX_CONFIG_BYTES, "env:" + OVERLAY_ENV)
        bindings["env:" + OVERLAY_ENV] = hashlib.sha256(overlay.encode("utf-8") + b"\0" + (raw or b"")).hexdigest()
    digest = hashlib.sha256(json.dumps({"rules": RULES_VERSION, "bindings": bindings},
                                       sort_keys=True).encode("utf-8")).hexdigest()
    return {"hash": digest, "bindings": bindings, "catalog_raw": catalog_raw,
            "catalog_label": catalog_label, "config_raw": config_raw}


def current_hash(repo):
    return _snapshot(repo)["hash"]


def _strict_json(text):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result

    def constant(_):
        raise ValueError("non-finite number")
    return json.loads(text, object_pairs_hook=unique, parse_constant=constant)


def _catalog(snapshot):
    unavailable = ConsoleError("catalog_unavailable", "활동 목록 파일을 읽지 못했습니다. 배치와 형식을 확인하세요.", 503)
    if snapshot["catalog_raw"] is None:
        raise unavailable
    try:
        doc = DC._validate(_strict_json(snapshot["catalog_raw"].decode("utf-8")), Path(snapshot["catalog_label"]))
    except (DC.CatalogUnavailable, ValueError, UnicodeDecodeError, RecursionError):
        raise unavailable from None
    by_engine, by_key = {}, {}
    for item in doc["items"]:
        if (not isinstance(item.get("engine"), str) or not ACTION_ID.fullmatch(item["action_id"]) or
                item.get("engine_key") != DC.engine_key(item["engine"]) or item["engine_key"] not in ENGINE_KEYS):
            raise unavailable
        by_engine[item["engine"]] = by_engine.get(item["engine"], 0) + 1
        by_key[item["engine_key"]] = by_key.get(item["engine_key"], 0) + 1
    total = doc["counts"].get("total_entries")
    if type(total) is not int or total != len(doc["items"]) or doc["counts"].get("by_engine") != by_engine:
        raise unavailable
    return doc, by_engine, by_key


def _common_policy(repo):
    try:
        catalog = ai_bridge.policy_catalog(repo)
        rows = {(row["engine"], row["action"]): row for row in catalog["items"]}
        overlay_status = catalog["overlay"]["status"]
    except Exception:
        raise ConsoleError("common_policy_unavailable",
                           "공통 조치 정책을 읽지 못해 항목별 허용 모드를 판정할 수 없습니다.", 503) from None
    return rows, overlay_status


def _has_path(paths, reference):
    return any(isinstance(p, str) and (p == reference or p.startswith(reference + " ")) for p in paths)


def _execution_path(item):
    linkage = item.get("execution_linkage")
    evidence = linkage.get("support_evidence") if isinstance(linkage, dict) else None
    paths = evidence.get("execution_path") if isinstance(evidence, dict) else None
    return paths if isinstance(paths, list) else []


def _policy(item, common, overlay_status):
    link = LINKS.get(item["action_id"])
    report = ["report_only"]
    if link is None:
        reason = ("고객·사람이 직접 수행해야 하는 항목입니다. 상세 보고(수동 조치)만 허용합니다."
                  if item["support"].get("display_class") == "customer_manual" else
                  "검토된 명시 실행 연결이 없어 상세 보고(수동 조치)만 허용합니다. 자동·승인 실행은 제공하지 않습니다.")
        return report, reason, None, []
    engine, engine_key, action, tool, item_max, limits = link
    reference = "action_policy.yaml#%s>%s" % (engine_key, action)
    notes = [_NOT_CONNECTED, _DISPATCH] + list(limits)
    paths = _execution_path(item)
    if (item["engine"] != engine or item["engine_key"] != engine_key or
            not _has_path(paths, "ai-agent/policy/" + reference) or not _has_path(paths, "ai-agent/tools/" + tool)):
        return report, "카탈로그의 실행 경로 근거가 검토된 매핑과 일치하지 않아 상세 보고만 허용합니다.", None, notes
    row = common.get((engine_key, action))
    linked = {"engine": engine_key, "action": action, "policy_ref": reference,
              "tool": "ai-agent/tools/" + tool, "item_max_mode": item_max,
              "common_mode": row.get("mode") if row else None,
              "common_allowed_modes": list(row.get("allowed_modes") or []) if row else []}
    if overlay_status == "invalid":
        return report, "공통 정책 오버레이가 유효하지 않아(런타임 fail-closed) 상세 보고만 허용합니다.", linked, notes
    if row is None or not row.get("allowed_modes") or row.get("mode") not in RANK:
        return report, "현재 공통 정책이 이 조치를 허용하지 않아 상세 보고만 허용합니다.", linked, notes
    cap = min(RANK[item_max], RANK[row["mode"]])
    allowed = [m for m in MODES if RANK[m] <= cap and (m == "report_only" or m in row["allowed_modes"])]
    if allowed[-1] == "auto":
        reason = "자동까지 선택할 수 있습니다. 런타임 게이트는 이 파일을 제한 방향으로만 읽으므로 자동 실행을 새로 켜지 않으며, 실제 실행 여부는 공통 정책·실행 모드·도구 연결이 정합니다."
    elif allowed[-1] == "approval":
        reason = ("자동 실행은 허용하지 않습니다(항목 상한 승인). " if item_max == "approval" else
                  "현재 공통 정책 모드가 승인이라 자동 실행은 허용하지 않습니다. ") + "승인 모드는 런타임 게이트가 승인 필수로 제한하는 값이며, 실제 실행은 도구 연결과 운영자 승인이 있어야 하고 운영 성공은 검증되지 않았습니다."
    else:
        reason = "현재 공통 정책 모드가 상세 보고라 더 높은 모드를 허용하지 않습니다."
    return allowed, reason, linked, notes


def _orphan(record, reason, verdict):
    """Unrecognised record shown read-only. Runtime effect mirrors console_policy.load_activity_modes."""
    engine = record["engine"]
    if verdict == "invalid_engine":
        effect = "policy_file_unreadable_all_actions_blocked"
    elif verdict == "legacy" or (verdict == "matched" and record["mode"] == "report_only"):
        effect = "linked_action_report_only"
    elif verdict == "matched" and record["mode"] == "approval":
        effect = "linked_action_approval_cap"
    elif record["mode"] == "report_only" or verdict == "matched":
        effect = "none_beyond_report_only"
    else:
        effect = "all_auto_report_only_for_engine"
    action_id = record["action_id"]
    display_id = action_id[:100] + ("…" if len(action_id) > 100 else "")
    return {"action_id": action_id, "display_id": display_id, "engine": str(engine)[:40], "mode": record["mode"][:20],
            "status": "legacy_unbound", "reason": reason, "runtime_effect": effect}


def _config(repo, snapshot, index, decisions, orphans=None):
    """Known records are returned; unrecognised ones go to `orphans` (read-only display, never saved/published)."""
    orphans = [] if orphans is None else orphans
    raw = snapshot["config_raw"]
    if raw is None:
        return {}
    if len(raw) > MAX_CONFIG_BYTES:
        raise _invalid_config("파일 크기 초과")
    try:
        doc = _strict_json(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise _invalid_config("JSON 형식 오류") from None
    if not isinstance(doc, dict) or set(doc) != {"schema", "items"} or doc["schema"] != SCHEMA or not isinstance(doc["items"], list):
        raise _invalid_config("schema/items 형식 오류")
    records = {}
    seen = set()
    try:
        classifier = ai_bridge.console_policy_module(repo).classify_activity_record
    except (OSError, ValueError, ImportError, AttributeError):
        raise _invalid_config("실행기 정책 분류 코드를 읽지 못했습니다") from None
    for record in doc["items"]:
        if (not isinstance(record, dict) or not RECORD_KEYS <= set(record) or not set(record) <= RECORD_KEYS | RECORD_OPTIONAL
                or not isinstance(record["action_id"], str) or not isinstance(record["mode"], str)):
            raise _invalid_config("레코드 형식 오류")
        action_id = record["action_id"]
        if action_id in seen:
            raise _invalid_config("중복 action_id " + action_id[:100])
        seen.add(action_id)
        if record["mode"] not in MODES:
            raise _invalid_config("허용되지 않은 모드 " + action_id[:100])
        item = index.get(action_id)
        linked = decisions[action_id][2] if item is not None else None
        verdict, reason = classifier(record, known_unlinked=item is not None and linked is None)
        if (item is not None and linked is None and verdict not in ("matched", "legacy")
                and record["engine"] == item["engine_key"] and "policy_action" not in record and record["mode"] != "report_only"):
            raise _invalid_config("허용되지 않은 모드 " + action_id)
        if verdict in ("matched", "legacy") and linked is None:
            reason = "카탈로그 실행 연결 근거 불일치"
        if (verdict in ("orphan", "invalid_engine") or item is None
                or record["engine"] != item["engine_key"] or (verdict in ("matched", "legacy") and linked is None)):
            orphans.append(_orphan(record, reason, verdict))
            continue
        if record["mode"] not in decisions[action_id][0]:
            raise _invalid_config("저장 레코드 " + action_id + "의 모드 " + record["mode"]
                                  + "가 현재 공통 정책 상한 " + decisions[action_id][0][-1]
                                  + "을 넘습니다. 공통 정책 상한을 조정하거나 해당 승인 레코드를 정리하세요.")
        records[action_id] = dict(record)
    return records


def _evaluate(repo):
    snapshot = _snapshot(repo)
    doc, by_engine, by_key = _catalog(snapshot)
    common, overlay_status = _common_policy(repo)
    decisions = {item["action_id"]: _policy(item, common, overlay_status) for item in doc["items"]}
    orphans = []
    records = _config(repo, snapshot, doc["_index"], decisions, orphans)
    return snapshot, doc, by_engine, by_key, decisions, records, orphans


def _confirm(repo, snapshot):
    if _snapshot(repo)["hash"] != snapshot["hash"]:
        raise _source_changed()


def latest_approved_hash(db):
    """Return the latest locally applied, approved activity-policy file hash from the console journal."""
    for (raw,) in db.execute("SELECT document FROM changes ORDER BY rowid DESC"):
        change = json.loads(raw)
        if change.get("section") != "activity_policies" or change.get("status") != "saved_local":
            continue
        if not change.get("approved_by") or not change.get("approved_at"):
            raise ValueError("activity policy approval is incomplete")
        rows = [row for row in change.get("files", []) if row.get("path") == CONFIG_REL]
        if len(rows) != 1 or not HASH.fullmatch(str(rows[0].get("after_raw_sha256") or "")):
            raise ValueError("activity policy approval hash is missing")
        return rows[0]["after_raw_sha256"]
    return None


ACTIVITY_ENV = "AIOPS_ACTIVITY_POLICY_FILE"


def _runtime_status(repo, linked, record=None):
    """Honest status: the console cannot see the remote agent's env, only its own process env.

    legacy_unbound: configured record without policy_action (older save); the runtime binds it through the reviewed
    ACTIVITY_LINKS table and fails closed (runtime forces report_only) until it is re-saved through the approval
    flow. It is never migrated automatically and never shown as normally connected.
    not_applicable: no reviewed execution link, only report_only exists (nothing to enforce).
    env_injection_required: the console cannot verify a separate executor environment. Even this process's
    AIOPS_ACTIVITY_POLICY_FILE cannot prove that the executor has received the policy file.
    """
    if linked is None:
        return "not_applicable"
    if record is not None and "policy_action" not in record:
        # Older records are limited to report_only by the reviewed runtime link; re-save only after approval.
        return "legacy_unbound"
    return "env_injection_required"


def read(repo):
    snapshot, doc, by_engine, by_key, decisions, records, orphans = _evaluate(repo)
    items, by_mode = [], {mode: 0 for mode in MODES}
    for item in doc["items"]:
        allowed, reason, linked, notes = decisions[item["action_id"]]
        record = records.get(item["action_id"])
        mode = record["mode"] if record else "report_only"
        by_mode[mode] += 1
        items.append({**{k: item.get(k) for k in DC.SUMMARY_FIELDS},
                      "policy": {"mode": mode, "configured": record is not None, "allowed_modes": allowed,
                                 "locked_reason": reason, "linked_action": linked,
                                 "runtime_status": _runtime_status(repo, linked, record), "notes": notes}})
    _confirm(repo, snapshot)
    return {"status": "ok", "items": items, "source_hash": snapshot["hash"], "notes": list(NOTES),
            "unrecognized_records": orphans,
            "counts": {"total": len(items), "by_engine": by_engine, "by_engine_key": by_key, "configured": len(records),
                       "by_mode": by_mode,
                       "linked": sum(1 for d in decisions.values() if d[2] is not None),
                       "selectable_above_report_only": sum(1 for d in decisions.values() if len(d[0]) > 1)}}


def _payload(payload):
    if not isinstance(payload, dict) or set(payload) != PAYLOAD_KEYS:
        raise ConsoleError("invalid_activity_policy", "action_id·engine·mode·source_hash만 입력하세요.")
    if not all(isinstance(payload[k], str) for k in PAYLOAD_KEYS):
        raise ConsoleError("invalid_activity_policy", "action_id·engine·mode·source_hash는 문자열이어야 합니다.")
    if not ACTION_ID.fullmatch(payload["action_id"]):
        raise ConsoleError("invalid_activity_policy", "action_id 형식이 올바르지 않습니다.")
    if payload["mode"] not in MODES and payload["mode"] != REVERT:
        raise ConsoleError("invalid_activity_mode", "mode는 report_only·approval·auto 중 하나이거나 원복(default)이어야 합니다.")
    if not HASH.fullmatch(payload["source_hash"]):
        raise ConsoleError("invalid_activity_policy", "source_hash 형식이 올바르지 않습니다.")
    return payload


def _render(records):
    rows = [records[k] for k in sorted(records)]
    return json.dumps({"schema": SCHEMA, "items": rows}, ensure_ascii=False, indent=2) + "\n"


def _removal_warnings(removed):
    effects = {
        "policy_file_unreadable_all_actions_blocked": "정책 파일 무효로 인한 모든 조치 판단 차단이 해제될 수 있습니다",
        "all_auto_report_only_for_engine": "해당 엔진의 자동 실행을 보고 전용으로 묶던 제한이 해제될 수 있습니다",
        "linked_action_report_only": "검토된 연결 조치의 보고 전용 제한이 해제될 수 있습니다",
        "linked_action_approval_cap": "검토된 연결 조치의 승인 필수 상한이 해제될 수 있습니다",
        "none_beyond_report_only": "이 레코드 자체의 추가 런타임 제한은 없습니다",
    }
    warnings = [
        "정책 삭제는 제한 해제 방향의 변경입니다. 실행기에 정책 파일이 실제 주입된 경우에만 아래 영향이 있습니다. "
        "주입·운영 실행 여부는 미확인입니다. 남은 동일 엔진·조치의 다른 항목 제한과 공통 정책이 적용되며, "
        "공통 정책에 따라 자동 실행(AUTO)으로 복귀할 수 있습니다. 사람 직접 실행 제한과 공통 승인 요건은 유지됩니다.",
        "정책 파일을 번들로 쓰는 실행기는 로컬 저장만으로 바뀌지 않습니다. 승인된 변경 파일로 별도 재빌드·재배포해야 하며, "
        "재배포 전까지 이전 스냅샷의 제한이 유지됩니다. 자동 재배포하지 않습니다.",
    ]
    for effect, message in effects.items():
        count = sum(record["runtime_effect"] == effect for record in removed)
        if count:
            warnings.append(str(count) + "건: " + message + ".")
    return warnings


def _plan_orphan_cleanup(repo, payload):
    if set(payload) != CLEANUP_KEYS or payload.get("remove_orphans") is not True:
        raise ConsoleError("invalid_activity_policy", "전체 orphan 정리에는 remove_orphans=true, action_ids 전체, source_hash가 필요합니다.")
    action_ids = payload.get("action_ids")
    if (not isinstance(action_ids, list) or not action_ids or
            any(not isinstance(action_id, str) for action_id in action_ids) or
            len(set(action_ids)) != len(action_ids)):
        raise ConsoleError("invalid_activity_policy", "정리 대상 action_ids 형식 또는 중복을 확인하세요.")
    if not isinstance(payload.get("source_hash"), str) or not HASH.fullmatch(payload["source_hash"]):
        raise ConsoleError("invalid_activity_policy", "source_hash 형식이 올바르지 않습니다.")
    snapshot, doc, _, _, decisions, records, orphans = _evaluate(repo)
    if payload["source_hash"] != snapshot["hash"]:
        raise _source_changed()
    current_ids = {record["action_id"] for record in orphans}
    if len(current_ids) != len(orphans):
        raise _invalid_config("정리 대상 ID 중복")
    if not current_ids or set(action_ids) != current_ids:
        raise ConsoleError("orphan_scope_changed", "현재 orphan 전체와 정리 대상이 일치하지 않습니다. 새로고침하세요.", 409)
    result = _render(records)
    verified = {**snapshot, "config_raw": result.encode("utf-8")}
    remaining = []
    if _config(repo, verified, doc["_index"], decisions, remaining) != records or remaining:
        raise _invalid_config("정리 결과에서 orphan을 제거했는지 확인하지 못했습니다")
    before = universal(snapshot["config_raw"].decode("utf-8"))
    _confirm(repo, snapshot)
    return ([{"path": CONFIG_REL, "before_text": before, "after_text": result}], None,
            {"live_supported": False, "requires_redeploy": False, "source": CONFIG_REL,
             "source_hash": snapshot["hash"], "bindings": snapshot["bindings"],
             "remove_orphans": True, "action_ids": sorted(current_ids),
             "warnings": _removal_warnings(orphans),
             "notes": ["인식되지 않은 저장 레코드 전체 삭제 초안입니다. 일반 승인 후 로컬 저장만 하며 자동 원격 게시하지 않습니다."]})


def plan(repo, payload):
    if isinstance(payload, dict) and "remove_orphans" in payload:
        return _plan_orphan_cleanup(repo, payload)
    payload = _payload(payload)
    snapshot, doc, _, _, decisions, records, orphans = _evaluate(repo)
    if orphans:
        raise _invalid_config("인식되지 않은 레코드가 있어 저장·게시를 거부합니다(재승인 필요): " + orphans[0]["action_id"])
    if payload["source_hash"] != snapshot["hash"]:
        raise _source_changed()
    action_id = payload["action_id"]
    item = doc["_index"].get(action_id)
    if item is None:
        raise ConsoleError("activity_not_found", "해당 활동을 찾을 수 없습니다.", 404)
    if payload["engine"] != item["engine_key"]:
        raise ConsoleError("activity_engine_mismatch", "활동의 엔진과 일치하지 않습니다.")
    allowed, reason, linked, _ = decisions[action_id]
    revert = payload["mode"] == REVERT
    if revert:
        if action_id not in records:
            raise ConsoleError("activity_not_configured", "저장된 정책 레코드가 없어 원복할 대상이 없습니다.", 422)
    elif payload["mode"] not in allowed:
        raise ConsoleError("activity_mode_not_allowed", "이 항목에서 허용되지 않은 모드입니다: " + reason, 422)
    previous = dict(records[action_id]) if action_id in records else None
    before = None if snapshot["config_raw"] is None else universal(snapshot["config_raw"].decode("utf-8"))
    updated = dict(records)
    if revert:
        del updated[action_id]   # 원복: 잔존 configured 레코드를 남기지 않는다(런타임은 기본 정책으로 복귀).
    else:
        record = {"action_id": action_id, "engine": item["engine_key"], "mode": payload["mode"]}
        if linked is not None:
            record["policy_action"] = linked["action"]
        updated[action_id] = record
    warnings = []
    if revert:
        verdict, _ = ai_bridge.console_policy_module(repo).classify_activity_record(previous)
        warnings = ["원복: " + action_id + "의 개별 저장 레코드를 삭제합니다."] + _removal_warnings([
            _orphan(previous, "", verdict)])
    files = [{"path": CONFIG_REL, "before_text": before, "after_text": _render(updated)}]
    _confirm(repo, snapshot)
    return files, previous, {
        "live_supported": False, "requires_redeploy": False, "runtime_status": _runtime_status(repo, linked),
        "source": CONFIG_REL, "source_hash": snapshot["hash"], "bindings": snapshot["bindings"],
        "action_id": action_id, "engine": item["engine_key"], "mode": payload["mode"],
        "allowed_modes": allowed, "linked_action": linked, "warnings": warnings,
        "notes": [_NOT_CONNECTED, "로컬 구성 파일의 이 action_id 레코드만 저장합니다. 운영 환경과 공통 정책 파일은 변경하지 않습니다."]}
