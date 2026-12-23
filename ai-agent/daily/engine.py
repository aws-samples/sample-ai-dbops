"""Deterministic daily policy: schedule, snapshot validation, per-scope comparison, retention.

No AWS SDK, no DB driver, no model call is used here, and no source payload is ever logged.
Incomplete coverage is treated as "unknown", never as "absent": a scope is compared only when
both sides report ``complete: true``, so a failed or unauthorized capture cannot look like a
deletion. Values leaving this module are already redacted.
"""
import json
import math
import re
from datetime import date, datetime, time, timedelta, timezone

PARAMETER_SCOPE = "parameters"
SCOPE_RE = re.compile(r"[^\x00-\x1f\x7f\s][^\x00-\x1f\x7f]{0,318}[^\x00-\x1f\x7f\s]|[^\x00-\x1f\x7f\s]")  # [FullScan3x B2-D06] "table="(6)+DynamoDB 테이블명(255)=261 수용; collectors emit "database=<name>"
OBJECT_KEY_RE = re.compile(r"[^\x00-\x1f]{1,512}")
MAX_PARAMETERS = 20000
MAX_OBJECTS = 200000
REDACTED = "<redacted>"

# Free-text scrubbing for collector/driver messages before they are journalled or published.
# [FullScan3x B2-D01] (pattern, mode) 로 분리. 'keep_key' 는 구분자(:/=)까지만 남기고 뒤를 전부 가리며,
#   'full' 은 매치 전체를 무조건 REDACTED 로 치환한다. 과거 "접두 보존" 분기는 고엔트로피 base64 가
#   패딩 '=' 를 포함하면 본문 전체를 접두사로 오인해 평문 유출됐다(마지막 방어선 우회).
_SECRET_TEXT_PATTERNS = (
    (re.compile(r"(?i)\b(pass(word|wd)?|secret|token|credential|apikey|api[_-]?key)\b\s*[:=]\s*\S+"), "keep_key"),
    (re.compile(r"(?i)\b(pwd|pw)\s*[:=]\s*\S+"), "keep_key"),
    (re.compile(r"(?i)://[^/\s:@]+:[^/\s@]+@"), "full"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{8,}\b"), "full"),
    (re.compile(r"\b[A-Za-z0-9+/]{40,}={0,2}\b"), "full"),
    # Object definitions can embed credentials (database links, users, external data sources).
    (re.compile(r"(?i)identified\s+(?:by|externally\s+as)\s+\S+"), "full"),
    (re.compile(r"(?i)\bpassword\s+(?:=\s*)?'[^']*'"), "full"),
    (re.compile(r"(?i)\bsecret\s+'[^']*'"), "full"),
)


def _redact_keep_key(m):
    """구분자(첫 ':' 또는 '=')까지만 남기고 그 뒤를 REDACTED 로. 구분자가 없으면 전체 치환."""
    s = m.group(0)
    i = min([p for p in (s.find(":"), s.find("=")) if p >= 0], default=-1)
    return (s[:i + 1] + REDACTED) if i >= 0 else REDACTED
_ERROR_CLASSES = (
    ("timeout", re.compile(r"(?i)timed?\s?out|timeout|deadline")),
    ("auth_failed", re.compile(r"(?i)authentication|access denied|login failed|invalid credential|auth_failed")),
    ("permission_denied", re.compile(r"(?i)permission|not authorized|insufficient privilege|forbidden|accessdenied")),
    ("connection_failed", re.compile(r"(?i)connect|refused|unreachable|host|dns|network|socket")),
    ("not_found", re.compile(r"(?i)not ?found|no such|nosuchkey|missing")),
    ("invalid_snapshot", re.compile(r"(?i)snapshoterror|schema_version|coverage|invalid snapshot")),
    ("throttled", re.compile(r"(?i)throttl|slow down|rate ?limit|too many requests")),
)


class SnapshotError(ValueError):
    """The capture is unusable; it is never downgraded to an empty snapshot."""


class ScheduleError(ValueError):
    """The configured local run time does not exist on this day (DST gap)."""


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def sanitize_text(value, max_chars=240):
    """Classifications are preferred upstream; this is the last barrier, not a license to log."""
    text = value if isinstance(value, str) else str(value)
    # [FullScan3x B2-D01] mode 별 치환: keep_key 는 구분자까지만 보존, full 은 매치 전체 치환.
    for pattern, mode in _SECRET_TEXT_PATTERNS:
        if mode == "keep_key":
            text = pattern.sub(_redact_keep_key, text)
        else:
            text = pattern.sub(REDACTED, text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_chars] + ("..." if len(text) > max_chars else "")


def classify_error(error):
    text = sanitize_text(error)
    name = type(error).__name__ if isinstance(error, BaseException) else ""
    for label, pattern in _ERROR_CLASSES:
        if pattern.search(text) or pattern.search(name):
            return {"class": label, "detail": text}
    return {"class": "unknown", "detail": text}


class Redactor:
    """Reader-side redaction: sensitive names are masked unless explicitly allowlisted."""

    def __init__(self, sensitive=(), allowlist=(), max_chars=256):
        self.sensitive, self.allowlist, self.max_chars = list(sensitive), list(allowlist), max_chars

    def masked(self, name):
        if any(pattern.search(name) for pattern in self.allowlist):
            return False
        return any(pattern.search(name) for pattern in self.sensitive)

    def value(self, name, value):
        """Name masking is not enough: object definitions can embed credentials inside the value."""
        if self.masked(name):
            return REDACTED
        if value is None or isinstance(value, bool) or isinstance(value, (int, float)):
            return value
        rendered = value if isinstance(value, str) else canonical(value)
        return sanitize_text(rendered, self.max_chars)

    def entry(self, entry, name=None):
        # [FullScan3x B2-D21] 리터럴 "entry" 가 아니라 '오브젝트 키 이름'으로 마스킹 판정한다.
        #   과거 masked("entry") 는 기본설정에서 죽은 분기였고, 운영자가 'entr' 류 패턴을 넣으면 모든
        #   오브젝트 diff 가 통째로 가려졌다. 이제 호출부가 넘긴 키 이름이 민감 패턴일 때만 가린다.
        if name and self.masked(name):
            return REDACTED
        return {key: self.value(key, item) for key, item in sorted(entry.items())}


def _jsonable(value, where, depth=0):
    if depth > 8:
        raise SnapshotError(f"{where}: nesting deeper than 8 levels")
    if value is None or isinstance(value, (str, bool)):
        return
    if isinstance(value, int) and not isinstance(value, bool):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise SnapshotError(f"{where}: NaN/Inf is not a value")
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _jsonable(item, f"{where}[{index}]", depth + 1)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise SnapshotError(f"{where}: keys must be strings")
            _jsonable(item, f"{where}.{key}", depth + 1)
        return
    raise SnapshotError(f"{where}: {type(value).__name__} is not a JSON value")


def parse_captured_at(value):
    if not isinstance(value, str):
        raise SnapshotError("captured_at must be an ISO-8601 UTC string")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SnapshotError(f"captured_at is not ISO-8601: {value!r}") from exc
    if parsed.tzinfo is None:
        raise SnapshotError("captured_at must be timezone-aware; the host timezone is never assumed")
    return parsed.astimezone(timezone.utc)


def validate_snapshot(snapshot, engine):
    """Accept only the agreed contract. A missing scope is an error, not an empty result."""
    if not isinstance(snapshot, dict):
        raise SnapshotError("snapshot must be a mapping")
    unknown = sorted(set(snapshot) - {"schema_version", "engine", "captured_at", "parameters",
                                      "objects", "coverage", "errors"})
    if unknown:
        raise SnapshotError(f"snapshot has unknown fields {unknown}")
    if snapshot.get("schema_version") != 1:
        raise SnapshotError(f"unsupported schema_version {snapshot.get('schema_version')!r}")
    if snapshot.get("engine") != engine:
        raise SnapshotError(f"snapshot engine {snapshot.get('engine')!r} does not match target {engine!r}")
    captured_at = parse_captured_at(snapshot.get("captured_at"))
    parameters, objects = snapshot.get("parameters"), snapshot.get("objects")
    coverage, errors = snapshot.get("coverage"), snapshot.get("errors")
    if not isinstance(parameters, dict) or len(parameters) > MAX_PARAMETERS:
        raise SnapshotError(f"parameters must be a mapping of at most {MAX_PARAMETERS} entries")
    if not isinstance(objects, dict) or len(objects) > MAX_OBJECTS:
        raise SnapshotError(f"objects must be a mapping of at most {MAX_OBJECTS} entries")
    if not isinstance(errors, list) or any(not isinstance(item, str) for item in errors):
        raise SnapshotError("errors must be a list of strings")
    for name, value in parameters.items():
        if not isinstance(name, str) or not name.strip():
            raise SnapshotError("parameter names must be non-empty strings")
        _jsonable(value, f"parameters.{name}")
    scopes = set()
    for key, entry in objects.items():
        if not isinstance(key, str) or not OBJECT_KEY_RE.fullmatch(key):
            raise SnapshotError(f"object key {key!r} is not a printable stable identifier")
        if not isinstance(entry, dict):
            raise SnapshotError(f"objects.{key} must be a mapping")
        scope = entry.get("scope")
        if not isinstance(scope, str) or not SCOPE_RE.fullmatch(scope) or scope == PARAMETER_SCOPE:
            raise SnapshotError(f"objects.{key}.scope must be an explicit scope name other than '{PARAMETER_SCOPE}'")
        _jsonable(entry, f"objects.{key}")
        scopes.add(scope)
    if not isinstance(coverage, dict):
        raise SnapshotError("coverage must be a mapping")
    for scope, item in coverage.items():
        if not isinstance(scope, str) or not SCOPE_RE.fullmatch(scope):
            raise SnapshotError(f"coverage key {scope!r} is not a valid scope name")
        if not isinstance(item, dict) or set(item) - {"complete", "error"} or not isinstance(item.get("complete"), bool):
            raise SnapshotError(f"coverage.{scope} must be {{complete: bool, error?: str}}")
        if not item["complete"] and not isinstance(item.get("error", ""), str):
            raise SnapshotError(f"coverage.{scope}.error must be a string")
    missing = sorted(({PARAMETER_SCOPE} | scopes) - set(coverage))
    if missing:
        raise SnapshotError(f"coverage is missing declared scopes {missing}; an unreported scope is never 'empty'")
    return {"schema_version": 1, "engine": engine, "captured_at": captured_at.isoformat(),
            "parameters": parameters, "objects": objects, "coverage": coverage, "errors": errors}


def complete_scopes(snapshot):
    return sorted(scope for scope, item in snapshot["coverage"].items() if item["complete"])


def incomplete_scopes(snapshot):
    return sorted(scope for scope, item in snapshot["coverage"].items() if not item["complete"])


def local_date(epoch, zone):
    return datetime.fromtimestamp(epoch, timezone.utc).astimezone(zone).date()


def due_epoch(day, run_at, zone):
    """Local wall clock resolved with fold=0; a nonexistent time is a configuration fault."""
    hour, minute = (int(part) for part in run_at.split(":"))
    naive = datetime.combine(day, time(hour, minute))
    localized = naive.replace(tzinfo=zone, fold=0)
    instant = localized.astimezone(timezone.utc)
    if instant.astimezone(zone).replace(tzinfo=None) != naive:
        raise ScheduleError(f"local time {run_at} does not exist on {day.isoformat()} in this timezone")
    return instant.timestamp()


def due_target_date(server, now, zone):
    """Only today's local date is ever due; missed earlier days are never backfilled."""
    today = local_date(now, zone)
    return today.isoformat() if now >= due_epoch(today, server["run_at"], zone) else None


def retention_cutoff(now, zone, retention_days):
    return (local_date(now, zone) - timedelta(days=retention_days)).isoformat()


def cleanup_candidates(records, cutoff_date, limit, protected_keys=()):
    """Bounded, oldest first, explicit DeleteObject targets from our own index only."""
    protected = set(protected_keys)
    expired = [record for record in records
               if record["target_date"] < cutoff_date and record["key"] not in protected]
    expired.sort(key=lambda record: (record["target_date"], record["key"]))
    return expired[:limit]


def _bounded(items, limit):
    ordered = sorted(items, key=lambda item: item["name"])
    return ordered[:limit], max(0, len(ordered) - limit)


def _diff_mapping(previous, current, redactor, limit):
    added = [{"name": key, "current": redactor.value(key, current[key])}
             for key in set(current) - set(previous)]
    removed = [{"name": key, "previous": redactor.value(key, previous[key])}
               for key in set(previous) - set(current)]
    changed = [{"name": key, "previous": redactor.value(key, previous[key]),
                "current": redactor.value(key, current[key])}
               for key in set(previous) & set(current) if canonical(previous[key]) != canonical(current[key])]
    # [FullScan3x B2-D25] limit 를 added/removed/changed 가 공유한다(라벨별 3배·스코프별 N배 누적 방지).
    result, omitted, _remaining = {}, 0, limit
    for label, items in (("added", added), ("removed", removed), ("changed", changed)):
        result[label], dropped = _bounded(items, max(0, _remaining))
        _remaining -= len(result[label])
        omitted += dropped
    result["omitted_count"] = omitted
    # "changed" is the per-object list; the scope verdict is a separate key so neither is shadowed.
    result["has_changes"] = bool(added or removed or changed)
    return result


def _objects_of(snapshot, scope):
    return {key: entry for key, entry in snapshot["objects"].items() if entry["scope"] == scope}


def _diff_objects(previous, current, redactor, limit):
    # [FullScan3x B2-D21] 오브젝트 키 이름을 redactor.entry 에 넘겨 키 기준 마스킹이 실제 동작하게 한다.
    added = [{"name": key, "current": redactor.entry(current[key], key)} for key in set(current) - set(previous)]
    removed = [{"name": key, "previous": redactor.entry(previous[key], key)} for key in set(previous) - set(current)]
    changed = [{"name": key, "previous": redactor.entry(previous[key], key), "current": redactor.entry(current[key], key)}
               for key in set(previous) & set(current) if canonical(previous[key]) != canonical(current[key])]
    # [FullScan3x B2-D25] limit 를 added/removed/changed 가 공유한다(라벨별 3배·스코프별 N배 누적 방지).
    result, omitted, _remaining = {}, 0, limit
    for label, items in (("added", added), ("removed", removed), ("changed", changed)):
        result[label], dropped = _bounded(items, max(0, _remaining))
        _remaining -= len(result[label])
        omitted += dropped
    result["omitted_count"] = omitted
    # "changed" is the per-object list; the scope verdict is a separate key so neither is shadowed.
    result["has_changes"] = bool(added or removed or changed)
    return result


def compare(current, baselines, redactor, limit=100):
    """``baselines``: {scope: {"date": 'YYYY-MM-DD', "snapshot": <validated snapshot>}}.

    Baselines are per scope on purpose: a scope that failed yesterday keeps its last fully
    successful reference instead of silently restarting from an incomplete capture.
    """
    compared, skipped, sections = [], [], {}
    # [FullScan3x B2-D05] 기준선에는 있으나 현재 coverage 에 없는 스코프(대상 제거/ DynamoDB ListTables 실패/
    #   DB·스키마 drop)가 '무기록'으로 사라져 daily_no_change 로 처리되던 사각지대를 막는다. 현재 coverage 와
    #   기준선 스코프의 합집합을 순회하고, 현재에 없는 스코프는 scope_absent_from_current 로 명시한다.
    for scope in sorted(set(current["coverage"]) | set(baselines)):
        if scope not in current["coverage"]:
            ref = baselines.get(scope) or {}
            skipped.append({"scope": scope, "reason": "scope_absent_from_current",
                            "baseline_date": ref.get("date")})
            continue
        if not current["coverage"][scope]["complete"]:
            skipped.append({"scope": scope, "reason": "incomplete_current",
                            "error": sanitize_text(current["coverage"][scope].get("error", ""))})
            continue
        reference = baselines.get(scope)
        if not reference:
            skipped.append({"scope": scope, "reason": "no_baseline"})
            continue
        baseline = reference["snapshot"]
        if not baseline["coverage"].get(scope, {}).get("complete"):
            skipped.append({"scope": scope, "reason": "incomplete_baseline", "baseline_date": reference["date"]})
            continue
        if scope == PARAMETER_SCOPE:
            diff = _diff_mapping(baseline["parameters"], current["parameters"], redactor, limit)
        else:
            diff = _diff_objects(_objects_of(baseline, scope), _objects_of(current, scope), redactor, limit)
        diff["baseline_date"] = reference["date"]
        sections[scope] = diff
        compared.append({"scope": scope, "baseline_date": reference["date"]})
    return {"scopes": sections, "compared": compared, "skipped": skipped,
            "changed": any(section["has_changes"] for section in sections.values())}


def changes_notice(server, target_date, snapshot, result, extra=None):
    notice = {"kind": "daily_changes", "server_id": server["server_id"],
              "db_identifier": server["db_identifier"], "engine": server["engine"],
              "target_date": target_date, "captured_at": snapshot["captured_at"],
              "compared_scopes": result["compared"], "skipped_scopes": result["skipped"],
              "changes": result["scopes"],
              "incomplete_scopes": incomplete_scopes(snapshot),
              "capture_errors": [sanitize_text(item) for item in snapshot["errors"]]}
    return {**notice, **(extra or {})}


def failure_notice(kind, server, target_date, error, extra=None):
    detail = classify_error(error)
    return {"kind": kind, "server_id": server["server_id"], "db_identifier": server["db_identifier"],
            "engine": server["engine"], "target_date": target_date,
            "error_class": detail["class"], "error": detail["detail"], **(extra or {})}
