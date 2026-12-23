"""Read-only DynamoDB decision evidence; no AWS calls or remediation execution.

DescribeTable fields distinguish inaccessible encryption credentials from capacity
pressure. SuccessfulRequestLatency Sum/SampleCount gives a request-weighted mean
for the SAME observed intervals only, never a total-attempt or retry denominator.
"""
from datetime import datetime, timezone
import re
from tools.cloudwatch_integrity import finite

KMS_REASON = "INACCESSIBLE_ENCRYPTION_CREDENTIALS"
_TABLE_STATES = {"CREATING", "UPDATING", "DELETING", "ACTIVE", KMS_REASON,
                 "ARCHIVING", "ARCHIVED", "REPLICATION_NOT_AUTHORIZED"}
_SSE_STATES = {"ENABLING", "ENABLED", "DISABLING", "DISABLED", "UPDATING"}
_KEY = re.compile(r"arn:(aws(?:-[a-z0-9-]+)?):kms:([a-z0-9-]+):([0-9]{12}):key/([A-Za-z0-9-]{1,256})")
_TABLE = re.compile(r"arn:(aws(?:-[a-z0-9-]+)?):dynamodb:([a-z0-9-]+):([0-9]{12}):table/([A-Za-z0-9_.-]{3,255})")


def _stamp(value, now, issues, field):
    if value is None:
        return None
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        issues.append("INVALID_" + field)
        return None
    value = value.astimezone(timezone.utc)
    if value > now:
        issues.append("FUTURE_" + field)
        return None
    return value.isoformat()


def encryption_context(desc, table_name, now=None):
    """Normalize only allowlisted control-plane fields; absent SSE is NOT disabled."""
    now = now or datetime.now(timezone.utc)
    issues = []
    state = desc.get("TableStatus")
    if not isinstance(state, str) or state not in _TABLE_STATES:
        state = None
        issues.append("TABLE_STATE_UNKNOWN")
    sse, archive = desc.get("SSEDescription"), desc.get("ArchivalSummary")
    if sse is not None and not isinstance(sse, dict):
        issues.append("INVALID_SSE_DESCRIPTION")
    if archive is not None and not isinstance(archive, dict):
        issues.append("INVALID_ARCHIVAL_SUMMARY")
    sse = sse if isinstance(sse, dict) else {}
    archive = archive if isinstance(archive, dict) else {}
    key, table_arn = sse.get("KMSMasterKeyArn"), desc.get("TableArn")
    km = _KEY.fullmatch(key) if isinstance(key, str) and len(key) <= 1024 else None
    tm = _TABLE.fullmatch(table_arn) if isinstance(table_arn, str) and len(table_arn) <= 1024 else None
    identity_verified = bool(tm and tm.group(4) == table_name)
    key_verified = bool(km and identity_verified and km.groups()[:3] == tm.groups()[:3])
    if key is not None and not key_verified:
        issues.append("KMS_TARGET_IDENTITY_UNVERIFIED")
    sse_state = sse.get("Status")
    if sse_state is not None and (not isinstance(sse_state, str) or sse_state not in _SSE_STATES):
        issues.append("SSE_STATE_UNKNOWN")
        sse_state = None
    inaccessible = _stamp(sse.get("InaccessibleEncryptionDateTime"), now, issues, "INACCESSIBLE_TIME")
    archival_time = _stamp(archive.get("ArchivalDateTime"), now, issues, "ARCHIVAL_TIME")
    reason = archive.get("ArchivalReason")
    if reason is not None and reason != KMS_REASON:
        issues.append("ARCHIVAL_REASON_UNKNOWN")
        reason = None
    return {
        "status": "partial" if issues else "ok", "issues": issues,
        "table_name": table_name, "table_status": state,
        "table_identity_verified": identity_verified,
        "kms_key_arn": key if key_verified else None,
        "kms_target_verified": key_verified, "sse_status": sse_state,
        "inaccessible_since_utc": inaccessible,
        "archival_reason": reason, "archival_started_at_utc": archival_time,
        "archival_backup_present": isinstance(archive.get("ArchivalBackupArn"), str) and bool(archive["ArchivalBackupArn"]),
        "observed_at_utc": now.isoformat(), "source": "DynamoDB.DescribeTable",
        "semantics": "Current control-plane observation; missing SSE fields do not imply encryption disabled. No KMS key-policy diagnosis or backup restorability proof.",
    }


def encryption_decision(context, now=None):
    """Gate a KMS-access restoration recommendation, never execute or change IAM."""
    now = now or datetime.now(timezone.utc)
    out = {"decision": "INSUFFICIENT_EVIDENCE", "reason_code": "ENCRYPTION_CONTEXT_UNAVAILABLE",
           "recommendation_id": "DDB_KMS_ACCESS_RESTORE", "action_target": None,
           "support_stage": "diagnosis_recommendation", "execution_supported": False,
           "execution_route": "external_manual_or_unsupported", "mutation_performed": False,
           "required_external_evidence": ["KMS owner verifies current key state, key policy/grants and recent changes",
                                          "Human authorizes the specific repair; do not expand permissions blindly"],
           "excluded_conclusions": ["Capacity changes repair encryption access", "Every observed error has this single cause"]}
    if not isinstance(context, dict) or context.get("status") != "ok":
        return out
    try:
        observed = datetime.fromisoformat(context["observed_at_utc"])
        fresh = observed.tzinfo is not None and 0 <= (now-observed).total_seconds() <= 300
    except (KeyError, TypeError, ValueError):
        fresh = False
    if not fresh:
        out["reason_code"] = "STALE_OR_INVALID_CONTEXT"
        return out
    state = context.get("table_status")
    if state in {"ARCHIVING", "ARCHIVED"}:
        out.update(decision="DO_NOT_APPLY", reason_code="ARCHIVAL_REQUIRES_SEPARATE_RECOVERY_PLAN",
                   next_step="Have the owner verify archival backup and recovery target. Do not delete or restore any table from this recommendation.")
        return out
    if state != KMS_REASON:
        out.update(decision="NOT_ESTABLISHED", reason_code="NO_CURRENT_INACCESSIBLE_TABLE_STATE")
        return out
    if not context.get("kms_target_verified") or not context.get("inaccessible_since_utc"):
        out["reason_code"] = "KEY_TARGET_OR_INACCESSIBLE_TIME_MISSING"
        return out
    out.update(decision="RECOMMEND", reason_code="KMS_ACCESS_BLOCKS_TABLE_OPERATIONS",
               action_target={"service": "kms", "key_arn": context["kms_key_arn"], "affected_table": context["table_name"]},
               remedy="Urgently ask the KMS owner to restore the intended access after checking key state, policy/grants and approved change history. Do not blindly enable a key or grant access.",
               urgency="AWS documents archival initiation after more than seven days of persistent inaccessibility; this observation does not predict an exact deadline.")
    return out


def successful_request_summary(metric):
    """Request-weighted latency from Sum/SampleCount, never mean-of-means."""
    out = {"operations": [], "semantics": "Successful service requests in observed matching intervals only. Excludes failed requests, client-side time and retry attribution; not a retry/error-rate denominator."}
    if not isinstance(metric, dict):
        out["status"] = "unknown"
        return out
    discovery = metric.get("dimension_discovery") or {}
    for op, stats in (metric.get("by_operation") or {}).items():
        sums, counts = stats.get("Sum", {}), stats.get("SampleCount", {})
        total, count = finite(sums.get("value")), finite(counts.get("value"))
        signature = sums.get("coverage_signature")
        aligned = (isinstance(signature, str) and bool(signature) and signature == counts.get("coverage_signature")
                   and all(sums.get(k) is not None and sums.get(k) == counts.get(k) for k in ("window_start_utc", "window_end_utc", "period_seconds")))
        reliable = (discovery.get("status") == "ok" and not discovery.get("truncated") and not discovery.get("issues")
                    and sums.get("status") == counts.get("status") == "ok"
                    and sums.get("complete") is True and counts.get("complete") is True
                    and not sums.get("issues") and not counts.get("issues") and aligned
                    and total is not None and total >= 0 and count is not None and count >= 0 and (isinstance(count, int) or count.is_integer()))
        mean = finite(total/count) if reliable and count > 0 else None
        if reliable and count == 0 and total != 0:
            reliable = False
        out["operations"].append({"operation": op,
            "status": "ok" if reliable else "unknown",
            "observed_successful_requests": count if reliable else None,
            "request_weighted_latency_ms": mean,
            "reason_code": "MATCHED_SUCCESS_SAMPLES" if reliable and count > 0 else ("ZERO_SUCCESS_SAMPLES" if reliable else "MISSING_INVALID_OR_UNALIGNED_SUM_SAMPLECOUNT"),
            "coverage_aligned": aligned,
            "coverage_signature": signature if reliable else None,
            "formula": "SuccessfulRequestLatency.Sum / SuccessfulRequestLatency.SampleCount",
        })
    states = [r["status"] for r in out["operations"]]
    out["status"] = "ok" if states and all(s == "ok" for s in states) else ("partial" if "ok" in states else "unknown")
    return out
