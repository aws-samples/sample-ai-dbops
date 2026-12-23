"""Readable nested schema differences for the grouped report, without changing legacy diff.

Only scopes that engine.compare already proved comparable are expanded. Names and values
are bounded/redacted before leaving this module; no raw snapshot is kept in the journal.
"""
from . import engine

LABELS = {"columns": "columns(컬럼)", "indexes": "indexes(인덱스)", "constraints": "constraints(제약조건)",
          "foreign_keys": "foreign_keys(외래키)", "partitions": "partitions(파티션)"}
MISSING = object()


def _named_list(value):
    if not isinstance(value, list) or not value:
        return None
    for key in ("name", "indexname", "column_name", "constraint_name", "relname"):
        if all(isinstance(item, dict) and isinstance(item.get(key), str) for item in value):
            mapped = {item[key]: item for item in value}
            if len(mapped) == len(value):
                return mapped
    return None


def _changes(before, after, path):
    if before is MISSING:
        yield "added", path, MISSING, after
        return
    if after is MISSING:
        yield "removed", path, before, MISSING
        return
    if engine.canonical(before) == engine.canonical(after):
        return
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(set(before) | set(after)):
            yield from _changes(before.get(key, MISSING), after.get(key, MISSING),
                                path + " / " + LABELS.get(key, key))
        return
    if isinstance(before, list) and isinstance(after, list):
        a, b = _named_list(before), _named_list(after)
        if a is not None or b is not None:
            if not before:
                a = {}
            if not after:
                b = {}
            if a is not None and b is not None:
                yield from _changes(a, b, path)
                return
    yield "changed", path, before, after


def _scrub(redactor, path, value):
    if redactor.masked(path):
        return engine.REDACTED
    if isinstance(value, dict):
        return {key: _scrub(redactor, path + "/" + key, item) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrub(redactor, path, item) for item in value]
    return redactor.value(path, value)


def _safe_value(redactor, path, value):
    return redactor.value(path, _scrub(redactor, path, value))


def detail_changes(result, current, baselines, redactor, limit=200):
    """Clone an engine.compare result, exposing e.g. table / index / idx_name additions.

    The budget is shared by all labels within each comparable scope. A newly created or
    dropped table remains one table change, not a claim that each nested member was a
    separately observed DDL operation. Changes within an existing table use named paths.
    """
    out = dict(result, scopes=dict(result["scopes"]))
    for scope, original in result["scopes"].items():
        if scope == engine.PARAMETER_SCOPE:
            continue
        reference = baselines.get(scope)
        if not reference:
            continue
        a = {key: value for key, value in reference["snapshot"]["objects"].items() if value["scope"] == scope}
        b = {key: value for key, value in current["objects"].items() if value["scope"] == scope}
        section = dict(original, added=[], removed=[], changed=[], omitted_count=0,
                       detail_level="named_schema_fields")
        seen = 0
        for label, path, previous, present in _changes(a, b, ""):
            seen += 1
            if seen > limit:
                section["omitted_count"] += 1
                continue
            path = path.lstrip(" / ")
            item = {"name": engine.sanitize_text(path, 600)}
            if previous is not MISSING:
                item["previous"] = _safe_value(redactor, path, previous)
            if present is not MISSING:
                item["current"] = _safe_value(redactor, path, present)
            section[label].append(item)
        section["has_changes"] = bool(seen)
        out["scopes"][scope] = section
    out["changed"] = any(section["has_changes"] for section in out["scopes"].values())
    return out
