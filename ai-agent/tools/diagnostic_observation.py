"""Bounded, non-executing diagnostic evidence transport shared by all engines.

Never turn unavailable/partial observations into a zero or discard detail into a
row count. This module does NOT establish causality, freshness for an action, or
execution permission. Timestamps describe observation windows, not atomicity.
"""
from __future__ import annotations
import datetime as dt
import decimal
import json
import math
import re

MAX_ROWS = 50
MAX_NODES = 3000
MAX_BYTES = 98304
MAX_TEXT = 1024
MAX_DEPTH = 10
_OK = {"OK", "SUCCESS", "COMPLETE"}
_BAD = {"ERROR", "BLOCKED", "UNSUPPORTED", "NOT_IMPLEMENTED", "NO_DATA", "UNKNOWN",
        "PARTIAL", "TRUNCATED", "TIMEOUT", "PERMISSION_DENIED", "STALE", "COOLDOWN",
        "DISABLED", "OPT_IN_REQUIRED", "UNAVAILABLE", "INVALID_INPUT", "BUSY"}
# Completeness published beside status (EC-C07): data_status / coverage{"status"}.
_DATA_OK = {"HAS_DATA", "OK", "COMPLETE", "PRESENT"}
_COVERAGE_OK = {"FULL", "COMPLETE", "OK"}
_SAFE_IDENTIFIER = re.compile(r"^(?:sql_id|sql_hash|sql_handle|query_id|queryid|query_hash|query_digest|digest|digest_id|statement_id|statement_digest|sqlstate|sql_state|error_code|query_start|query_age_seconds|query_elapsed_seconds|query_count|statement_count|statement_timeout_ms)$", re.I)
# Producer-declared provenance of a bounded label query (prometheus_tools
# get_engine_label_metrics). Exact key + exact type only: these say what was read,
# never what the answer was, and the count makes the preservation auditable.
_PROVENANCE_FIELDS = {"promql_expr": str, "source_timestamp_expr": str,
                      "series_count_expr": str, "series_scanned": int}
#: Provenance strings are one bounded expression each, and an expression cut in half
#: is not the expression that ran: keep it exact well past MAX_TEXT (a liveness-gated
#: PromQL query is routinely ~600-900 chars) and mark the rare overflow instead.
_PROVENANCE_MAX_CHARS = 4096
# Free error text stays dropped. These two are the producer's message-free cause
# codes: mysql_collection_completeness receiver_last_error_number (_as_int -> int|None)
# and oracle_readonly_evidence fallback_from_error (_public_error ->
# {"type","code","message_included": False}). Dropping them loses the cause while
# keeping no secret, so the exact key and the exact shape are allowlisted.
# mysql_collection_completeness account-axis write snapshot: a completed-DML
# error COUNT and its own conversion status. _PRIVATE_KEY matches "error", so
# both were dropped silently (redacted_fields does not downgrade status), which
# loses the only signal that failed writes happened. Exact keys and exact types
# only: an int|None count, and a fixed status code with no message text.
_SAFE_ERROR_NUMBER_KEYS = {"receiver_last_error_number"}
# A cumulative SUM_ERRORS counter is a measurement, not an error code: it may
# legitimately exceed the error-code bound, so it gets its own non-negative
# ceiling, kept identical to the producer's accepted maximum
# (mysql_collection_completeness._INT_SANE_ABS_MAX) so nothing is dropped by a
# bound the producer already accepted.
_SAFE_ERROR_COUNT_KEYS = {"write_errors_total"}
_SAFE_ERROR_COUNT_MAX = 2 * 18446744073709551615
# Only the producer's fixed conversion statuses, never free text.
_SAFE_ERROR_STATUS_KEYS = {"write_errors_total_status"}
_SAFE_ERROR_STATUS_VALUES = {"OK", "MISSING", "UNPARSEABLE", "INVALID_NEGATIVE"}
_SAFE_STRUCTURED_ERROR_KEYS = {"fallback_from_error"}
_MAX_ERROR_NUMBER = 2 ** 31
_SAFE_CODE_TEXT = re.compile(r"^[A-Za-z][A-Za-z0-9_.\-]{0,63}$")
# Child status a producer declares as structurally not applicable. get_wal_status
# marks writer=NOT_APPLICABLE_STANDBY on a standby and counts it OK in its own
# collection_status; unknown child statuses stay PARTIAL.
_CHILD_NOT_APPLICABLE = {"NOT_APPLICABLE_STANDBY"}
# A top-N query is complete for the scope it declared. Deliberately NOT in _OK so
# consumers stay fail-closed unless they handle the declared scope explicitly.
BOUNDED_SCOPE = "BOUNDED_SCOPE"
_PRIVATE_KEY = re.compile(r"(?:password|passwd|secret|token|credential|authorization|connection_string|conninfo|dsn|sql(?:_text|_full|_masked|$)|query(?:_text|_full|_masked|$)|digest_text|statement_text|bind_values|arguments|command_text|raw|error|exception)", re.I)


def utc_now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _safe_structured_error(item):
    """Keep a producer's message-free error classification, or nothing at all."""
    if not isinstance(item, dict) or set(item) - {"type", "code", "message_included"}:
        return None
    if item.get("message_included") is not False:
        return None
    out = {}
    for key in ("type", "code"):
        value = item.get(key)
        if value is None:
            continue
        if not isinstance(value, str) or not _SAFE_CODE_TEXT.fullmatch(value):
            return None
        out[key] = value
    if not out:
        return None
    out["message_included"] = False
    return out


def _bounded_scope_only(raw):
    """True only when the sole incompleteness is the top-N bound the query declared.

    Every other degradation signal must be absent: an unverified series total, a
    dropped sample or any extra partial reason means rows are missing for reasons
    the producer did not choose, which is not a complete answer for any scope.
    """
    if not isinstance(raw, dict):
        return False
    if raw.get("scope_completeness") != "BOUNDED_TOP_N" or raw.get("bounded_by_design") is not True:
        return False
    if raw.get("unexpected_loss_reasons"):
        return False
    if str(raw.get("status") or "").upper() != "PARTIAL":
        return False
    by_design = raw.get("by_design_reasons")
    if not isinstance(by_design, list) or sorted(by_design) != ["truncated"]:
        return False
    partial = raw.get("partial_reasons")
    if not isinstance(partial, list) or sorted(partial) != ["truncated"]:
        return False
    if raw.get("error") or raw.get("error_code"):
        return False
    if raw.get("implemented") is False or raw.get("incomplete") is True:
        return False
    data_status = str(raw.get("data_status") or "").upper()
    if data_status and data_status not in _DATA_OK:
        return False
    coverage = raw.get("coverage")
    if isinstance(coverage, dict) and coverage.get("status"):
        if str(coverage["status"]).upper() not in _COVERAGE_OK:
            return False
    return True


def source_status(raw):
    """Conservative transport status; any degraded child prevents complete OK."""
    if not isinstance(raw, (dict, list)):
        return "NO_DATA" if raw is None else "UNKNOWN"
    if isinstance(raw, list):
        return "OK"
    if raw.get("implemented") is False:
        return "UNSUPPORTED"
    # A declared top-N scope is reported as its own status, not as a loss.
    if _bounded_scope_only(raw):
        return BOUNDED_SCOPE
    statuses = [str(raw[k]).upper() for k in ("status", "collection_status") if raw.get(k)]
    for status in statuses:
        if status not in _OK:
            return status if status in _BAD else "UNKNOWN"
    if raw.get("error") or raw.get("error_code"):
        return "ERROR"
    if raw.get("truncated") is True or raw.get("incomplete") is True:
        return "TRUNCATED" if raw.get("truncated") else "PARTIAL"
    # Producers that publish completeness beside status (elasticache_diagnostic_tools
    # EC-C07: data_status / coverage) do not fold it into status, so consume it here.
    # Reading a denied or empty window as a complete OK is the misjudgement to close.
    data_status = str(raw.get("data_status") or "").upper()
    if data_status and data_status not in _DATA_OK:
        return data_status if data_status in _BAD else "UNKNOWN"
    # coverage counts as a completeness signal only in the {"status": full|partial}
    # shape; prometheus_tools uses the same key for a data-origin label.
    coverage = raw.get("coverage")
    if isinstance(coverage, dict) and coverage.get("status"):
        if str(coverage["status"]).upper() not in _COVERAGE_OK:
            return "PARTIAL"
    children = raw.get("source_status") or raw.get("sources_status")
    if isinstance(children, dict):
        for v in children.values():
            s = v.get("status") if isinstance(v, dict) else v
            text = str(s).upper()
            if text in _OK or text in _CHILD_NOT_APPLICABLE:
                continue
            return "PARTIAL"
    if raw.get("partial") is True or raw.get("complete") is False:
        return "PARTIAL"
    return "OK" if raw else "NO_DATA"


def safe_payload(value):
    """Bound output and omit SQL/credentials/exception text, including nested keys.

Not a free-text anonymizer: object names and diagnostic descriptions can remain
sensitive. Known safe fingerprint identifiers survive; arbitrary objects are
never stringified. New collectors must suppress secrets at their source too.
"""
    info = {"truncated": False, "redacted_fields": 0, "unsupported_values": 0,
            "provenance_preserved": 0}
    remaining = [MAX_NODES]
    # Provenance is only honoured on a producer that declares no free PromQL.
    allow_provenance = isinstance(value, dict) and value.get("free_promql_allowed") is False
    def visit(v, depth):
        remaining[0] -= 1
        if remaining[0] < 0 or depth > MAX_DEPTH:
            info["truncated"] = True
            return None
        if v is None or isinstance(v, bool):
            return v
        if isinstance(v, int):
            if v.bit_length() > 256:
                info["unsupported_values"] += 1
                return None
            return v
        if isinstance(v, (float, decimal.Decimal)):
            try:
                f = float(v)
            except (ValueError, OverflowError):
                info["unsupported_values"] += 1
                return None
            if math.isfinite(f):
                return f
            info["unsupported_values"] += 1
            return None
        if isinstance(v, (dt.datetime, dt.date)):
            return v.isoformat()
        if isinstance(v, str):
            if len(v) > MAX_TEXT:
                info["truncated"] = True
            return v[:MAX_TEXT]
        if isinstance(v, dict):
            out = {}
            for k, item in v.items():
                if not isinstance(k, str):
                    info["unsupported_values"] += 1
                    continue
                # Exact CloudWatch count names are measurements, not exception text.
                # Keep the recursive private-field checks inside their payloads.
                safe_cw_count = (k in {"SystemErrors", "UserErrors", "FaultInjectionServiceInducedErrors"}
                                 and isinstance(item, dict) and item.get("unit") == "Count"
                                 and isinstance(item.get("dimensions"), list))
                if allow_provenance and depth == 0 and k in _PROVENANCE_FIELDS:
                    expected = _PROVENANCE_FIELDS[k]
                    if isinstance(item, expected) and not isinstance(item, bool):
                        if expected is str and len(item) > _PROVENANCE_MAX_CHARS:
                            out[k] = item[:MAX_TEXT]
                            info["truncated"] = True
                            info["provenance_truncated"] = info.get("provenance_truncated", 0) + 1
                        else:
                            out[k] = item
                            info["provenance_preserved"] += 1
                    else:
                        info["redacted_fields"] += 1
                    continue
                if k in _SAFE_ERROR_NUMBER_KEYS:
                    if item is None or (isinstance(item, int) and not isinstance(item, bool)
                                        and abs(item) <= _MAX_ERROR_NUMBER):
                        out[k] = item
                    else:
                        info["redacted_fields"] += 1
                    continue
                if k in _SAFE_ERROR_COUNT_KEYS:
                    if item is None or (isinstance(item, int) and not isinstance(item, bool)
                                        and 0 <= item <= _SAFE_ERROR_COUNT_MAX):
                        out[k] = item
                    else:
                        info["redacted_fields"] += 1
                    continue
                if k in _SAFE_ERROR_STATUS_KEYS:
                    # Membership alone raises TypeError on an unhashable value,
                    # so the type check comes first: a non-string is simply not
                    # one of the producer's statuses.
                    if isinstance(item, str) and item in _SAFE_ERROR_STATUS_VALUES:
                        out[k] = item
                    else:
                        info["redacted_fields"] += 1
                    continue
                if k in _SAFE_STRUCTURED_ERROR_KEYS:
                    safe_error = _safe_structured_error(item)
                    if safe_error is None:
                        info["redacted_fields"] += 1
                    else:
                        out[k] = safe_error
                    continue
                if _PRIVATE_KEY.search(k) and not _SAFE_IDENTIFIER.fullmatch(k) and not safe_cw_count:
                    info["redacted_fields"] += 1
                    continue
                if len(k) > 128:
                    info["truncated"] = True
                    continue
                if remaining[0] <= 0:
                    info["truncated"] = True
                    break
                out[k] = visit(item, depth + 1)
            return out
        if isinstance(v, (list, tuple)):
            if len(v) > MAX_ROWS:
                info["truncated"] = True
            out = []
            for item in v[:MAX_ROWS]:
                if remaining[0] <= 0:
                    info["truncated"] = True
                    break
                out.append(visit(item, depth + 1))
            return out
        info["unsupported_values"] += 1
        return None
    payload = visit(value, 0)
    def encoded_size(v):
        return len(json.dumps(v, ensure_ascii=False, allow_nan=False).encode("utf8"))

    omitted = object()
    def fit(v, budget):
        """Keep a deterministic useful prefix, including inside a large child.

        Account for JSON separators and UTF-8 bytes, not character count. Input
        is already node/depth/type bounded; never stringify unsupported objects.
        """
        if encoded_size(v) <= budget:
            return v
        if isinstance(v, str):
            if budget < 2:
                return omitted
            lo, hi = 0, len(v)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if encoded_size(v[:mid]) <= budget:
                    lo = mid
                else:
                    hi = mid - 1
            return v[:lo]
        if isinstance(v, (dict, list)):
            if budget < 2:
                return omitted
            out = {} if isinstance(v, dict) else []
            used = 2
            items = v.items() if isinstance(v, dict) else enumerate(v)
            for key, item in items:
                overhead = (2 if out else 0)
                if isinstance(v, dict):
                    overhead += encoded_size(key) + 2
                room = budget - used - overhead
                if room < 0:
                    continue
                child = fit(item, room)
                if child is omitted:
                    continue
                if isinstance(v, dict):
                    out[key] = child
                else:
                    out.append(child)
                used += overhead + encoded_size(child)
            return out
        return omitted

    if encoded_size(payload) > MAX_BYTES:
        payload = fit(payload, MAX_BYTES)
        if payload is omitted:
            payload = None
        info["truncated"] = True
        info["byte_limit_exceeded"] = True
    info["payload_bytes"] = encoded_size(payload)
    info["max_bytes"] = MAX_BYTES
    info["max_rows_per_list"] = MAX_ROWS
    return payload, info


# ── ElastiCache 노드 행 소비 계약 ────────────────────────────────────────────
#: 생산자가 **행 단위로 전송 status 를 내려주는** 유일한 모양만 읽는다. 임의의 행
#: "status" 를 일반 규칙으로 접으면 DB 세션 상태(active/idle) 같은 값에서 거짓 강등이
#: 생기므로, 아래 세 조건이 동시에 맞을 때만 소비한다(전 엔진 일반 롤업 금지).
_EC_ROW_SOURCE = "elasticache"
_EC_ROW_KEY = "nodes"
_EC_ROW_ID_FIELD = "cache_node_id"
#: 알려진 생산자 사유만 강등한다. 전용 수집기
#: (elasticache_diagnostic_tools._roll_status / unresolved 행)의 어휘와,
#: cloudwatch_tools 가 ElastiCache 네임스페이스에서 쓰는 OK|PARTIAL|NO_DATA 가 같은
#: 토큰으로 접히므로 대소문자 무시로 맞춘다. CW 의 issues 코드(MULTI_NODE_...,
#: CACHE_NODE_CAP 등)는 status 가 아니므로 읽지 않는다.
_EC_ROW_DEGRADED = {"access_denied": "PERMISSION_DENIED",
                    "error": "ERROR",
                    "partial": "PARTIAL",
                    "unresolved_target": "PARTIAL",
                    "unresolved_node_dimension": "PARTIAL"}
#: 값 없음은 목록 완결성과 분리해 공시한다(행 입력값 자체는 그대로 보존한다).
_EC_ROW_NO_DATA = {"no_data"}
_EC_ROW_OK = {"ok"}
#: 행 순서에 의존하지 않도록 최악값을 고른다.
_EC_ROW_SEVERITY = ("PARTIAL", "ERROR", "PERMISSION_DENIED")


def _ec_node_row_contract(safe_rows, rows_key, source):
    """EC 노드 행의 생산자 status 만 bounded 하게 집계한다. 승격은 하지 않는다.

    입력은 이미 safe_payload 로 행 수/깊이/민감키가 제한된 사본이며, 원본 raw 와
    observation 은 읽지도 바꾸지도 않는다. 알려지지 않은 status 값은 사유로 쓰지 않고
    건수만 남긴다(미지 사유로 강등하지 않는다).
    """
    if source != _EC_ROW_SOURCE or rows_key != _EC_ROW_KEY:
        return None
    if not isinstance(safe_rows, list):
        return None
    report = {"scope": _EC_ROW_SOURCE + "." + _EC_ROW_KEY,
              "inspected_rows": 0, "degraded_rows": 0, "degraded_reasons": [],
              "degraded_status": None, "no_data_rows": 0, "ok_rows": 0,
              "unknown_status_rows": 0, "rows_without_node_id_field": 0,
              "max_rows_inspected": MAX_ROWS,
              "no_data_affects_list_completeness": False}
    reasons, worst = set(), None
    for row in safe_rows[:MAX_ROWS]:
        if not isinstance(row, dict):
            continue
        if _EC_ROW_ID_FIELD not in row:
            report["rows_without_node_id_field"] += 1
            continue
        report["inspected_rows"] += 1
        value = row.get("status")
        token = value.strip().lower() if isinstance(value, str) else None
        if token in _EC_ROW_DEGRADED:
            report["degraded_rows"] += 1
            reasons.add(token)
            mapped = _EC_ROW_DEGRADED[token]
            if worst is None or _EC_ROW_SEVERITY.index(mapped) > _EC_ROW_SEVERITY.index(worst):
                worst = mapped
        elif token in _EC_ROW_NO_DATA:
            report["no_data_rows"] += 1
        elif token in _EC_ROW_OK:
            report["ok_rows"] += 1
        else:
            report["unknown_status_rows"] += 1
    report["degraded_reasons"] = sorted(reasons)
    report["degraded_status"] = worst
    return report


def observation(raw, source, started_at, ended_at):
    """Keep data, source status, and collection interval separate."""
    payload, transport = safe_payload(raw)
    status = source_status(raw)
    if status == "OK" and (transport["truncated"] or transport["unsupported_values"]):
        status = "TRUNCATED" if transport["truncated"] else "PARTIAL"
    observed = None
    if isinstance(raw, dict):
        for k in ("observed_at", "observation_time", "collected_at", "timestamp"):
            if isinstance(raw.get(k), (str, dt.datetime)):
                observed = raw[k].isoformat() if isinstance(raw[k], dt.datetime) else raw[k]
                break
    return {"source": source, "status": status, "source_status": source_status(raw),
            "started_at": started_at, "ended_at": ended_at,
            "observed_at": observed, "atomic_snapshot": False,
            "freshness": "NOT_EVALUATED", "data": payload, "transport": transport}


def normalize_rows(raw, rows_key, source):
    """Adapter contract retains bounded details and refuses partial scalar counts."""
    obs = observation(raw, source, None, None)
    rows = raw.get(rows_key) if isinstance(raw, dict) else raw
    status = obs["status"]
    received_row_count = len(rows) if isinstance(rows, list) else None
    # This is completeness of this input only, never an inferred remote total.
    # A PARTIAL/TRUNCATED source may have omitted arbitrarily many other rows.
    complete_input_count = received_row_count if obs["source_status"] == "OK" else None
    # A bounded top-N input is complete for the scope it declared, which is not a
    # complete remote total: count stays None and the declaration travels with it.
    bounded_scope = obs["source_status"] == BOUNDED_SCOPE
    if not isinstance(rows, list):
        rows = []
        if status == "OK":
            status = "NO_DATA"
    elif len(rows) > MAX_ROWS and status == "OK":
        status = "TRUNCATED"
    safe_rows, row_info = safe_payload(rows)
    if status == "OK" and row_info["unsupported_values"]:
        status = "PARTIAL"
    if status == "OK" and row_info["truncated"]:
        status = "TRUNCATED"
    # EC 노드 행만: 생산자가 행 단위로 내려준 알려진 사유를 소비한다. 이미 ERROR/
    # TRUNCATED 등으로 내려간 status 를 OK 로 올리는 경로는 없다(강등 전용).
    row_contract = _ec_node_row_contract(safe_rows, rows_key, source)
    rows_degraded = bool(row_contract and row_contract["degraded_rows"])
    if rows_degraded:
        # 강등된 행이 하나라도 있으면 이 입력의 완결성을 주장하지 않는다.
        complete_input_count = None
        if status in _OK:
            status = row_contract["degraded_status"]
    return {"implemented": not (isinstance(raw, dict) and raw.get("implemented") is False),
            "status": status, "count": len(rows) if status == "OK" else None,
            "received_row_count": received_row_count,
            "complete_input_count": complete_input_count,
            "input_completeness": ("COMPLETE" if complete_input_count is not None
                                   else "COMPLETE_FOR_DECLARED_SCOPE"
                                   if bounded_scope and not rows_degraded
                                   else "UNKNOWN"),
            "row_status_contract": row_contract,
            "scope_declaration": (raw.get("scope_declaration")
                                  if bounded_scope and isinstance(raw, dict) else None),
            "sample_count": len(safe_rows or []), "rows": safe_rows or [],
            "source": source, "observation": obs,
            "observed_at": obs["observed_at"], "truncated": status == "TRUNCATED"}
