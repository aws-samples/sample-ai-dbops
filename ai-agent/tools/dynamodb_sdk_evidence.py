"""Opt-in SDK response evidence. Monitor reads local files only, never service data.

An application owner can wrap an EXISTING boto3 get_item/query/scan call. This
wrapper does not paginate, retry, alter arguments or expose write operations.
Only safe numeric metadata and validated target identity leave the application.
"""
from __future__ import annotations
import datetime as dt
import json
import math
import os
from pathlib import Path
import re
import stat
import time

SCHEMA = "dbops.ddb.sdk.v1"
MAX_BYTES = 1048576
MAX_LINE = 16384
MAX_RECORDS = 1000
MAX_ROWS = 50
OPS = {"get_item": "GetItem", "query": "Query", "scan": "Scan"}
NAME = re.compile(r"[A-Za-z0-9_.-]{3,255}")
BASENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}\.jsonl")
ARN = re.compile(r"arn:(aws(?:-[a-z0-9-]+)?):dynamodb:([a-z0-9-]+):([0-9]{12}):table/([A-Za-z0-9_.-]{3,255})(?:/index/([A-Za-z0-9_.-]{3,255}))?")
REASON = re.compile(r"(Table|Index)(Read|Write)(ProvisionedThroughputExceeded|AccountLimitExceeded|KeyRangeThroughputExceeded|MaxOnDemandThroughputExceeded)")
ERRORS = {"ProvisionedThroughputExceededException", "ThrottlingException", "RequestLimitExceeded", "InternalServerError", "ResourceNotFoundException", "AccessDeniedException", "ValidationException", "RequestTimeout", "OTHER"}
CAP_FIELDS = ("CapacityUnits", "ReadCapacityUnits", "WriteCapacityUnits")
CAP_COMPONENTS = ("table", "local_secondary_indexes", "global_secondary_indexes", "vector_indexes")
CAP_SOURCES = (("Table", "table"), ("LocalSecondaryIndexes", "local_secondary_indexes"), ("GlobalSecondaryIndexes", "global_secondary_indexes"), ("VectorIndexes", "vector_indexes"))
# A vector index reports request bytes, not capacity units: a different unit must not be summed
# with RCU/WCU, so it keeps its own field names.
CAP_VECTOR_FIELDS = ("VectorSearchRequestBytes", "VectorWriteRequestBytes")
CAP_SEMANTICS = "Request total; do not add Table/LSI/GSI components to this total. Missing capacity is not zero."
MAX_CAPACITY_COMPONENTS = 32
FIELDS = {"schema", "table_arn", "index_name", "operation", "started_at_utc", "ended_at_utc", "duration_ms", "outcome", "retry_attempts", "returned_count", "scanned_count", "page_has_more", "consumed_capacity", "error_code", "throttling_reasons", "producer_dropped_records"}
# Write attempts are a separate schema so an existing read evidence file stays byte-valid.
WRITE_SCHEMA = "dbops.ddb.sdk.write.v1"
WRITE_OPS = {"put_item": "PutItem", "update_item": "UpdateItem", "delete_item": "DeleteItem", "transact_write_items": "TransactWriteItems"}
WRITE_ERRORS = ERRORS | {"ConditionalCheckFailedException", "TransactionCanceledException", "TransactionInProgressException", "ItemCollectionSizeLimitExceededException"}
THROTTLE_ERRORS = {"ProvisionedThroughputExceededException", "ThrottlingException", "RequestLimitExceeded"}
CANCEL_CODES = {"None", "ConditionalCheckFailed", "ItemCollectionSizeLimitExceeded", "TransactionConflict", "ProvisionedThroughputExceeded", "ThrottlingError", "ValidationError", "OTHER"}
TRANSACT_ACTIONS = {"Put", "Update", "Delete", "ConditionCheck"}
MAX_TRANSACT_ITEMS = 100
WRITE_FIELDS = {"schema", "table_arn", "operation", "started_at_utc", "ended_at_utc", "duration_ms", "outcome", "retry_attempts", "consumed_capacity", "error_code", "throttling_reasons", "conditional_request", "transact_item_count", "cancellation_reason_counts", "producer_dropped_records"}

# Batch/transact reads and writes are a third schema so an existing read/write evidence file
# stays byte-valid. Only counts and response metadata are recorded: no key or item values.
BATCH_SCHEMA = "dbops.ddb.sdk.batch.v1"
BATCH_OPS = {"batch_get_item": "BatchGetItem", "batch_write_item": "BatchWriteItem",
             "transact_get_items": "TransactGetItems"}
BATCH_ERRORS = ERRORS | {"ReplicatedWriteConflictException", "ItemCollectionSizeLimitExceededException",
                         "TransactionCanceledException"}
# Official per-request item limits (dynamodb 2012-08-10): BatchGetItem 100 keys,
# BatchWriteItem 25 requests, TransactGetItems 100 items.
MAX_BATCH_GET_ITEMS = 100
MAX_BATCH_WRITE_ITEMS = 25
# UnprocessedKeys/UnprocessedItems proves the items were not processed. It does NOT prove a
# throttle: an internal failure returns the same field, so the cause stays unattributed and
# only an explicit throttle error code or ThrottlingReasons may be read as a throttle.
UNPROCESSED_CAUSE = "not_processed_cause_unattributed"
BATCH_FIELDS = {"schema", "table_arn", "operation", "started_at_utc", "ended_at_utc", "duration_ms",
                "outcome", "retry_attempts", "requested_item_count", "returned_item_count",
                "unprocessed_item_count", "unprocessed_cause_state", "item_collection_metrics_count",
                "item_collection_size_estimate_gb_max", "consumed_capacity", "error_code",
                "throttling_reasons", "cancellation_reason_counts", "producer_dropped_records"}


def enabled():
    return os.environ.get("DBOPS_DDB_SDK_EVIDENCE") == "enabled"


def number(value, integer=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        if not math.isfinite(value) or value < 0 or value > 2**53:
            return None
    except (ValueError, OverflowError):
        return None
    if integer and (not isinstance(value, int)):
        return None
    return value


def timestamp(value):
    if not isinstance(value, str) or len(value) > 64:
        raise ValueError("INVALID_TIMESTAMP")
    parsed = dt.datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("INVALID_TIMESTAMP")
    return parsed.astimezone(dt.timezone.utc)


def target(arn):
    match = ARN.fullmatch(arn) if isinstance(arn, str) else None
    if not match or match.group(5):
        raise ValueError("INVALID_TABLE_ARN")
    return match


def same_table(value, table_name, table_arn):
    """ConsumedCapacity.TableName echoes what the request used: the bare name or the ARN.

    Both name one table, so both are accepted. A different table, account, region or
    partition stays refused, and a bare name is only accepted as this table's own name.
    """
    if value is None or value == table_name:
        return True
    if table_arn is None or not isinstance(value, str):
        return False
    match = ARN.fullmatch(value)
    return bool(match) and not match.group(5) and match.groups()[:4] == target(table_arn).groups()[:4]


def capacity_units(raw, fields=CAP_FIELDS):
    if not isinstance(raw, dict) or set(raw) - set(fields):
        raise ValueError("INVALID_CAPACITY_COMPONENT")
    out = {k: number(raw.get(k)) for k in fields}
    if any(raw.get(k) is not None and out[k] is None for k in fields):
        raise ValueError("INVALID_CAPACITY_COMPONENT")
    return out


def capacity_components(raw, fields=CAP_FIELDS):
    if not isinstance(raw, dict) or len(raw) > MAX_CAPACITY_COMPONENTS:
        raise ValueError("INVALID_CAPACITY_COMPONENT")
    out = {}
    for name in sorted(raw):
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise ValueError("INVALID_CAPACITY_COMPONENT")
        out[name] = capacity_units(raw[name], fields)
    return out


def capacity(raw, table_name, table_arn=None):
    if raw is None:
        return None
    if not isinstance(raw, dict) or not same_table(raw.get("TableName"), table_name, table_arn):
        raise ValueError("CAPACITY_TARGET_MISMATCH")
    out = {k: number(raw.get(k)) for k in CAP_FIELDS}
    out["semantics"] = CAP_SEMANTICS
    # The per-index components already arrived in the response the application asked for with
    # its own ReturnConsumedCapacity=INDEXES; keeping them needs no extra AWS call and is the
    # only per-index attribution available. They remain components, never added to the total.
    for source, key in CAP_SOURCES:
        component = raw.get(source)
        if component is None:
            component = raw.get(key)
        if component is None:
            continue
        fields = CAP_VECTOR_FIELDS if key == "vector_indexes" else CAP_FIELDS
        value = capacity_units(component) if key == "table" else capacity_components(component, fields)
        if value:
            out[key] = value
    return out


def stored_capacity(cap, table_name):
    """Re-validate a capacity object already written to evidence; components are optional.

    Records written before components existed stay valid, so an existing evidence file is
    not invalidated by the newer producer.
    """
    if cap is None:
        return None
    required = set(CAP_FIELDS) | {"semantics"}
    if not isinstance(cap, dict) or not required <= set(cap) or set(cap) - (required | set(CAP_COMPONENTS)):
        raise ValueError("INVALID_CAPACITY")
    if any(cap[k] is not None and number(cap[k]) is None for k in CAP_FIELDS):
        raise ValueError("INVALID_CAPACITY")
    return capacity(cap, table_name)


def throttle_reasons(raw, table_arn):
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > 16:
        raise ValueError("INVALID_THROTTLE_REASONS")
    tm = target(table_arn)
    rows = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("INVALID_THROTTLE_REASON")
        reason, resource = item.get("reason"), item.get("resource")
        rm = REASON.fullmatch(reason) if isinstance(reason, str) else None
        am = ARN.fullmatch(resource) if isinstance(resource, str) else None
        if not rm or not am or am.groups()[:4] != tm.groups()[:4]:
            raise ValueError("THROTTLE_TARGET_UNVERIFIED")
        if (rm.group(1) == "Index") != bool(am.group(5)):
            raise ValueError("THROTTLE_RESOURCE_KIND_MISMATCH")
        rows.append({"reason": reason, "resource": resource})
    return rows


def reported_reasons(raw):
    """ThrottlingException spells the field throttlingReasons; the other throttle errors
    spell it ThrottlingReasons (official model, dynamodb 2012-08-10). Reading one spelling
    silently loses the throttled resource on the most common throttle error, and two
    conflicting spellings in one response are not evidence.
    """
    upper, lower = raw.get("ThrottlingReasons"), raw.get("throttlingReasons")
    if upper is not None and lower is not None and upper != lower:
        raise ValueError("CONFLICTING_THROTTLE_REASON_FIELDS")
    return upper if upper is not None else lower


def write_capacity(raw, table_name, table_arn=None):
    """TransactWriteItems reports a per-table list; refuse to attribute other tables here."""
    if isinstance(raw, list):
        if len(raw) > MAX_TRANSACT_ITEMS:
            raise ValueError("INVALID_CAPACITY")
        rows = [e for e in raw if isinstance(e, dict) and e.get("TableName") is not None
                and same_table(e.get("TableName"), table_name, table_arn)]
        if len(rows) > 1 or len(rows) != len(raw):
            raise ValueError("CAPACITY_TARGET_MISMATCH")
        raw = rows[0] if rows else None
    return capacity(raw, table_name, table_arn)


def cancellation_counts(raw, expected_items):
    """Count cancellation codes only. Item images and messages are never read."""
    if raw is None:
        return None
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_TRANSACT_ITEMS or len(raw) != expected_items:
        raise ValueError("INVALID_CANCELLATION_REASONS")
    counts = {}
    for entry in raw:
        if not isinstance(entry, dict):
            raise ValueError("INVALID_CANCELLATION_REASON")
        code = entry.get("Code")
        code = code if isinstance(code, str) and code in CANCEL_CODES else "OTHER"
        counts[code] = counts.get(code, 0) + 1
    return counts


def transact_targets(items, table_arn):
    """One instrumented table per transaction; a multi-table transaction is not attributable."""
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_TRANSACT_ITEMS:
        raise ValueError("INVALID_TRANSACT_ITEMS")
    conditional = False
    for entry in items:
        if not isinstance(entry, dict) or len(entry) != 1:
            raise ValueError("INVALID_TRANSACT_ITEM")
        kind, body = next(iter(entry.items()))
        if kind not in TRANSACT_ACTIONS or not isinstance(body, dict):
            raise ValueError("INVALID_TRANSACT_ITEM")
        if body.get("TableName") != table_arn:
            raise ValueError("TRANSACT_TARGET_MISMATCH")
        if kind == "ConditionCheck" or "ConditionExpression" in body:
            conditional = True
    return len(items), conditional


def configured_target(table_name):
    arn = os.environ.get("DBOPS_DDB_SDK_TABLE_ARN")
    tm = target(arn)
    if tm.group(4) != table_name:
        raise ValueError("CONFIGURED_TARGET_MISMATCH")
    return arn


def _safe_path(filename):
    if not isinstance(filename, str) or not BASENAME.fullmatch(filename):
        raise ValueError("INVALID_EVIDENCE_FILENAME")
    configured = os.environ.get("DBOPS_DDB_SDK_EVIDENCE_DIR")
    if not configured:
        raise ValueError("EVIDENCE_ROOT_NOT_CONFIGURED")
    root = Path(configured)
    if not root.is_absolute() or str(root).startswith(("\\\\", "//")):
        raise ValueError("LOCAL_ABSOLUTE_ROOT_REQUIRED")
    for entry in [root, *root.parents]:
        st = entry.lstat()
        if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400:
            raise ValueError("REPARSE_PATH_FORBIDDEN")
    if not root.is_dir():
        raise ValueError("INVALID_EVIDENCE_ROOT")
    path = root / filename
    if path.exists() or path.is_symlink():
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400 or st.st_nlink != 1:
            raise ValueError("UNSAFE_EVIDENCE_FILE")
    return path


def _identity(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


class EvidenceSink:
    """One bounded local JSONL, no directory creation or silent rotation.

    Administrator supplies a private local directory. Exclusive lock file avoids
    concurrent cooperating writers; crashed lock requires owner inspection.
    """
    def __init__(self, filename):
        self.filename = filename
        self.dropped = 0
        self.last_status = "NOT_USED"

    def emit(self, row):
        lock = None
        try:
            if not enabled():
                self.last_status = "DISABLED"
                return False
            path = _safe_path(self.filename)
            row = dict(row, producer_dropped_records=self.dropped)
            tm = target(row.get("table_arn"))
            if row["table_arn"] != configured_target(tm.group(4)):
                raise ValueError("CONFIGURED_TARGET_MISMATCH")
            now = dt.datetime.now(dt.timezone.utc)
            schema = row.get("schema")
            if schema == BATCH_SCHEMA:
                normalize, fields = normalize_batch_record, BATCH_FIELDS
            elif schema == WRITE_SCHEMA:
                normalize, fields = normalize_write_record, WRITE_FIELDS
            else:
                normalize, fields = normalize_record, FIELDS
            checked = normalize(row, tm.group(4), now-dt.timedelta(days=1), now)
            row = {k: checked[k] for k in fields}
            payload = (json.dumps(row, allow_nan=False, separators=(",", ":")) + "\n").encode("utf8")
            if len(payload) > MAX_LINE:
                raise ValueError("RECORD_TOO_LARGE")
            lock_path = path.with_suffix(".lock")
            try:
                lock = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                self.dropped += 1
                self.last_status = "LOCK_CONTENDED_OR_STALE"
                return False
            flags = os.O_CREAT | os.O_APPEND | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
            fd = os.open(str(path), flags, 0o600)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or getattr(st, "st_file_attributes", 0) & 0x400 or st.st_size + len(payload) > MAX_BYTES:
                    raise ValueError("FILE_LIMIT_OR_TYPE")
                if path.stat().st_ino != st.st_ino:
                    raise ValueError("FILE_REPLACED")
                if os.write(fd, payload) != len(payload):
                    raise ValueError("PARTIAL_WRITE")
            finally:
                os.close(fd)
            self.last_status = "RECORDED"
            return True
        except (OSError, ValueError, TypeError):
            self.dropped += 1
            self.last_status = "DROPPED"
            return False
        finally:
            if lock is not None:
                os.close(lock)
                try:
                    lock_path.unlink()
                except OSError:
                    self.last_status = "LOCK_CLEANUP_FAILED"


def instrument_read(client, operation, table_arn, sink, **kwargs):
    """Wrap one existing read call, preserving its return value and exception.

    The application supplies the ARN from trusted configuration and must use that
    full ARN as the original TableName. Bare names cannot prove account/region
    identity without an extra AWS call and are rejected while enabled. The response's own
    ConsumedCapacity.TableName echoes whichever form the request used, so both that ARN and
    the bare table name are accepted there while another account/region/partition/table is
    refused. ReturnConsumedCapacity is never injected; explicitly request it in the original
    application if needed.
    """
    if operation not in OPS:
        raise ValueError("READ_OPERATION_REQUIRED")
    method = getattr(client, operation)
    if not enabled():
        return method(**kwargs)
    tm = target(table_arn)
    if kwargs.get("TableName") != table_arn:
        raise ValueError("REQUEST_TARGET_MISMATCH")
    index = kwargs.get("IndexName")
    if index is not None and (not isinstance(index, str) or not NAME.fullmatch(index)):
        raise ValueError("INVALID_INDEX_NAME")
    started = dt.datetime.now(dt.timezone.utc)
    tic = time.perf_counter()
    response, error = None, None
    try:
        response = method(**kwargs)
        return response
    except Exception as exc:
        error = exc
        raise
    finally:
        try:
            raw = getattr(error, "response", None) if error else response
            raw = raw if isinstance(raw, dict) else {}
            meta = raw.get("ResponseMetadata")
            meta = meta if isinstance(meta, dict) else {}
            code = (raw.get("Error") or {}).get("Code") if isinstance(raw.get("Error"), dict) else None
            row = {"schema": SCHEMA, "table_arn": table_arn, "index_name": index,
                   "operation": OPS[operation], "started_at_utc": started.isoformat(),
                   "ended_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                   "duration_ms": max(0, (time.perf_counter()-tic)*1000),
                   "outcome": "error" if error else "success",
                   "retry_attempts": number(meta.get("RetryAttempts"), True),
                   "returned_count": number(raw.get("Count"), True),
                   "scanned_count": number(raw.get("ScannedCount"), True),
                   "page_has_more": bool(raw.get("LastEvaluatedKey")) if not error and operation in ("query", "scan") else None,
                   "consumed_capacity": capacity(raw.get("ConsumedCapacity"), tm.group(4), table_arn),
                   "error_code": (code if code in ERRORS else "OTHER") if error else None,
                   "throttling_reasons": throttle_reasons(reported_reasons(raw), table_arn),
                   "producer_dropped_records": 0}
            sink.emit(row)
        except Exception:
            # Instrumentation cannot replace the original application result/error.
            if isinstance(sink, EvidenceSink):
                sink.dropped += 1
                sink.last_status = "DROPPED"


def instrument_write(client, operation, table_arn, sink, **kwargs):
    """Observe one write call the application already makes; never issue a new one.

    Arguments are delegated once and unchanged: no ReturnConsumedCapacity or
    ReturnValuesOnConditionCheckFailure injection, no pagination, no retry, no new API call.
    Supported configured targets only, like the read wrapper: while evidence is disabled the
    call is delegated before any validation, but while it is enabled an unsupported target
    (bare table name, another table, a multi-table transaction) is rejected before the
    original invocation rather than recorded wrongly - that refusal is a visible behaviour
    change the owner opts into, not a no-op.
    Item images, keys and condition expressions are never recorded - only the attempt itself,
    a condition-attempt flag (ConditionExpression or legacy Expected) and bounded failure
    codes, which is the denominator ConditionalCheckFailedRequests and TransactionConflict lack.
    """
    if operation not in WRITE_OPS:
        raise ValueError("WRITE_OPERATION_REQUIRED")
    method = getattr(client, operation)
    if not enabled():
        return method(**kwargs)
    tm = target(table_arn)
    if operation == "transact_write_items":
        items, conditional = transact_targets(kwargs.get("TransactItems"), table_arn)
    else:
        if kwargs.get("TableName") != table_arn:
            raise ValueError("REQUEST_TARGET_MISMATCH")
        # 레거시 Expected 도 조건부 쓰기 시도다. 두 표현 모두 분모에 넣되 내용은 기록하지 않는다.
        items, conditional = None, bool({"ConditionExpression", "Expected"} & set(kwargs))
    started = dt.datetime.now(dt.timezone.utc)
    tic = time.perf_counter()
    response, error = None, None
    try:
        response = method(**kwargs)
        return response
    except Exception as exc:
        error = exc
        raise
    finally:
        try:
            raw = getattr(error, "response", None) if error else response
            raw = raw if isinstance(raw, dict) else {}
            meta = raw.get("ResponseMetadata")
            meta = meta if isinstance(meta, dict) else {}
            code = (raw.get("Error") or {}).get("Code") if isinstance(raw.get("Error"), dict) else None
            row = {"schema": WRITE_SCHEMA, "table_arn": table_arn,
                   "operation": WRITE_OPS[operation], "started_at_utc": started.isoformat(),
                   "ended_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                   "duration_ms": max(0, (time.perf_counter()-tic)*1000),
                   "outcome": "error" if error else "success",
                   "retry_attempts": number(meta.get("RetryAttempts"), True),
                   "consumed_capacity": write_capacity(raw.get("ConsumedCapacity"), tm.group(4), table_arn),
                   "error_code": (code if code in WRITE_ERRORS else "OTHER") if error else None,
                   "throttling_reasons": throttle_reasons(reported_reasons(raw), table_arn),
                   "conditional_request": conditional,
                   "transact_item_count": items,
                   "cancellation_reason_counts": cancellation_counts(raw.get("CancellationReasons"), items),
                   "producer_dropped_records": 0}
            sink.emit(row)
        except Exception:
            # Instrumentation cannot replace the original application result/error.
            if isinstance(sink, EvidenceSink):
                sink.dropped += 1
                sink.last_status = "DROPPED"


def normalize_record(raw, table_name, start, now):
    if not isinstance(raw, dict) or set(raw) != FIELDS or raw.get("schema") != SCHEMA:
        raise ValueError("INVALID_RECORD_SCHEMA")
    tm = target(raw["table_arn"])
    if tm.group(4) != table_name:
        raise ValueError("WRONG_TABLE")
    begun, ended = timestamp(raw["started_at_utc"]), timestamp(raw["ended_at_utc"])
    if not start <= begun <= ended <= now:
        raise ValueError("OUT_OF_WINDOW")
    index = raw["index_name"]
    if index is not None and (not isinstance(index, str) or not NAME.fullmatch(index)):
        raise ValueError("INVALID_INDEX_NAME")
    if raw["operation"] not in OPS.values() or raw["outcome"] not in ("success", "error"):
        raise ValueError("INVALID_OPERATION_OR_OUTCOME")
    row = {k: raw[k] for k in ("schema", "table_arn", "index_name", "operation", "outcome")}
    row.update(started_at_utc=begun.isoformat(), ended_at_utc=ended.isoformat())
    for key in ("duration_ms", "retry_attempts", "returned_count", "scanned_count", "producer_dropped_records"):
        value = raw[key]
        checked = number(value, key != "duration_ms")
        if value is not None and checked is None:
            raise ValueError("INVALID_NUMERIC_FIELD")
        if key in ("duration_ms", "producer_dropped_records") and checked is None:
            raise ValueError("MISSING_REQUIRED_NUMBER")
        row[key] = checked
    if raw["page_has_more"] is not None and type(raw["page_has_more"]) is not bool:
        raise ValueError("INVALID_PAGE_FLAG")
    row["page_has_more"] = raw["page_has_more"]
    row["consumed_capacity"] = stored_capacity(raw["consumed_capacity"], table_name)
    code = raw["error_code"]
    if code is not None and (not isinstance(code, str) or code not in ERRORS):
        raise ValueError("INVALID_ERROR_CODE")
    if (raw["outcome"] == "success" and code is not None) or (raw["outcome"] == "error" and code is None):
        raise ValueError("INCONSISTENT_ERROR_STATE")
    row["error_code"] = code
    row["throttling_reasons"] = throttle_reasons(raw["throttling_reasons"], raw["table_arn"])
    for reason in row["throttling_reasons"]:
        rm = REASON.fullmatch(reason["reason"])
        expected_resource = raw["table_arn"] + ("/index/" + index if index else "")
        if rm.group(2) != "Read" or reason["resource"] != expected_resource:
            raise ValueError("READ_THROTTLE_SCOPE_MISMATCH")
    if raw["outcome"] == "success" and row["throttling_reasons"]:
        raise ValueError("SUCCESS_WITH_THROTTLE_REASON")
    count, scanned = row["returned_count"], row["scanned_count"]
    if count is not None and scanned is not None and count > scanned:
        raise ValueError("COUNT_EXCEEDS_SCANNED")
    page_pair = row["operation"] in ("Query", "Scan") and row["outcome"] == "success" and count is not None and scanned is not None
    row["page_filter_discard_fraction"] = (scanned-count)/scanned if page_pair and scanned > 0 else None
    row["retry_observed"] = None if row["retry_attempts"] is None else row["retry_attempts"] > 0
    row["decision"] = "THROTTLE_TARGET_IDENTIFIED" if row["throttling_reasons"] else ("RETRY_OBSERVED_CAUSE_UNKNOWN" if row["retry_observed"] else "NO_CAUSE_ESTABLISHED")
    return row


def normalize_write_record(raw, table_name, start, now):
    if not isinstance(raw, dict) or set(raw) != WRITE_FIELDS or raw.get("schema") != WRITE_SCHEMA:
        raise ValueError("INVALID_RECORD_SCHEMA")
    tm = target(raw["table_arn"])
    if tm.group(4) != table_name:
        raise ValueError("WRONG_TABLE")
    begun, ended = timestamp(raw["started_at_utc"]), timestamp(raw["ended_at_utc"])
    if not start <= begun <= ended <= now:
        raise ValueError("OUT_OF_WINDOW")
    operation = raw["operation"]
    if operation not in WRITE_OPS.values() or raw["outcome"] not in ("success", "error"):
        raise ValueError("INVALID_OPERATION_OR_OUTCOME")
    row = {k: raw[k] for k in ("schema", "table_arn", "operation", "outcome")}
    row.update(started_at_utc=begun.isoformat(), ended_at_utc=ended.isoformat())
    for key in ("duration_ms", "retry_attempts", "producer_dropped_records"):
        value = raw[key]
        checked = number(value, key != "duration_ms")
        if value is not None and checked is None:
            raise ValueError("INVALID_NUMERIC_FIELD")
        if key != "retry_attempts" and checked is None:
            raise ValueError("MISSING_REQUIRED_NUMBER")
        row[key] = checked
    if type(raw["conditional_request"]) is not bool:
        raise ValueError("INVALID_CONDITIONAL_FLAG")
    row["conditional_request"] = raw["conditional_request"]
    items = raw["transact_item_count"]
    if operation == "TransactWriteItems":
        if number(items, True) is None or not 1 <= items <= MAX_TRANSACT_ITEMS:
            raise ValueError("INVALID_TRANSACT_ITEM_COUNT")
    elif items is not None:
        raise ValueError("TRANSACT_COUNT_ON_SINGLE_WRITE")
    row["transact_item_count"] = items
    row["consumed_capacity"] = stored_capacity(raw["consumed_capacity"], table_name)
    code = raw["error_code"]
    if code is not None and (not isinstance(code, str) or code not in WRITE_ERRORS):
        raise ValueError("INVALID_ERROR_CODE")
    if (raw["outcome"] == "success" and code is not None) or (raw["outcome"] == "error" and code is None):
        raise ValueError("INCONSISTENT_ERROR_STATE")
    row["error_code"] = code
    row["throttling_reasons"] = throttle_reasons(raw["throttling_reasons"], raw["table_arn"])
    for reason in row["throttling_reasons"]:
        rm = REASON.fullmatch(reason["reason"])
        resource = reason["resource"]
        # A write amplifies into the table's own indexes, so an Index reason is in scope only
        # when the throttled index belongs to this table; a read reason never is.
        if rm.group(2) != "Write" or (resource != raw["table_arn"]
                                      and not resource.startswith(raw["table_arn"] + "/index/")):
            raise ValueError("WRITE_THROTTLE_SCOPE_MISMATCH")
    if raw["outcome"] == "success" and row["throttling_reasons"]:
        raise ValueError("SUCCESS_WITH_THROTTLE_REASON")
    counts = raw["cancellation_reason_counts"]
    if counts is not None:
        # 취소 사유는 TransactWriteItems 의 TransactionCanceledException 응답만 담는다.
        if (operation != "TransactWriteItems" or code != "TransactionCanceledException"
                or not isinstance(counts, dict) or not counts or set(counts) - CANCEL_CODES
                or any(number(v, True) is None or v < 1 for v in counts.values())
                or sum(counts.values()) != items):
            raise ValueError("INVALID_CANCELLATION_COUNTS")
    elif code == "TransactionCanceledException":
        raise ValueError("MISSING_CANCELLATION_COUNTS")
    if code == "TransactionCanceledException" and operation != "TransactWriteItems":
        raise ValueError("CANCELLATION_ON_SINGLE_WRITE")
    if code == "ConditionalCheckFailedException" and operation == "TransactWriteItems":
        # 트랜잭션의 조건 실패는 TransactionCanceledException 의 사유 코드로만 보고된다.
        raise ValueError("CONDITIONAL_CODE_ON_TRANSACTION")
    row["cancellation_reason_counts"] = counts
    failed = counts or {}
    # 분자는 분모(조건부 시도) 안에서만 셀 수 있다. 조건부 시도가 아닌 기록에 조건 실패가 붙으면
    # 비율이 1을 넘으므로 보정하지 않고 그 기록을 무효 증거로 격리한다.
    if not raw["conditional_request"] and (code == "ConditionalCheckFailedException"
                                           or failed.get("ConditionalCheckFailed")):
        raise ValueError("CONDITIONAL_FAILURE_WITHOUT_ATTEMPT")
    row["conditional_failure_observed"] = bool(code == "ConditionalCheckFailedException"
                                               or failed.get("ConditionalCheckFailed"))
    row["transaction_conflict_observed"] = bool(failed.get("TransactionConflict"))
    row["throttle_observed"] = bool(row["throttling_reasons"] or code in THROTTLE_ERRORS
                                    or failed.get("ProvisionedThroughputExceeded")
                                    or failed.get("ThrottlingError"))
    row["retry_observed"] = None if row["retry_attempts"] is None else row["retry_attempts"] > 0
    causes = [name for name, seen in (("CONDITIONAL_FAILURE", row["conditional_failure_observed"]),
                                      ("TRANSACTION_CONFLICT", row["transaction_conflict_observed"]),
                                      ("THROTTLE", row["throttle_observed"])) if seen]
    row["decision"] = ("MIXED_WRITE_FAILURE_CAUSES" if len(causes) > 1 else
                       causes[0] + "_OBSERVED" if causes else
                       "RETRY_OBSERVED_CAUSE_UNKNOWN" if row["retry_observed"] else
                       "NO_CAUSE_ESTABLISHED")
    return row


def write_summary(rows):
    """Per-operation totals over the instrumented write attempts only, never workload totals."""
    out = {}
    for row in rows:
        entry = out.setdefault(row["operation"], {
            "calls": 0, "conditional_requests": 0, "conditional_failures": 0,
            "transaction_conflicts": 0, "throttled": 0, "retries_observed": 0,
            "transact_item_count_max": None})
        entry["calls"] += 1
        entry["conditional_requests"] += int(row["conditional_request"])
        entry["conditional_failures"] += int(row["conditional_failure_observed"])
        entry["transaction_conflicts"] += int(row["transaction_conflict_observed"])
        entry["throttled"] += int(row["throttle_observed"])
        entry["retries_observed"] += int(bool(row["retry_observed"]))
        if row["transact_item_count"] is not None:
            entry["transact_item_count_max"] = max(entry["transact_item_count_max"] or 0,
                                                   row["transact_item_count"])
    for entry in out.values():
        attempts = entry["conditional_requests"]
        entry["conditional_failure_fraction"] = entry["conditional_failures"]/attempts if attempts else None
        entry["denominator_basis"] = "instrumented_conditional_write_attempts" if attempts else "unavailable"
    return out


def read_summary(rows):
    """Per-operation totals over the instrumented read calls only, never workload totals.

    A sum stays None until some record carried that value, because a missing response
    field is not zero, and every fraction names the denominator it was computed on.
    Returned as a list carrying its own operation field: the shared consumer redacts a dict
    key matching 'query', so an operation-keyed map would lose the Query entry outright.
    """
    out = {}
    pairs = {}
    for row in rows:
        entry = out.setdefault(row["operation"], {
            "calls": 0, "errors": 0, "throttled": 0, "retries_observed": 0,
            "pages_with_more": 0, "index_capacity_observed": 0,
            "returned_count_total": None, "scanned_count_total": None,
            "capacity_units_total": None, "duration_ms_max": None,
            "index_capacity_units_total": {}, "index_capacity_names_truncated": False})
        pair = pairs.setdefault(row["operation"], {"records": 0, "returned": 0, "scanned": 0})
        entry["calls"] += 1
        entry["errors"] += int(row["outcome"] == "error")
        entry["throttled"] += int(bool(row["throttling_reasons"]) or row["error_code"] in THROTTLE_ERRORS)
        entry["retries_observed"] += int(bool(row["retry_observed"]))
        entry["pages_with_more"] += int(bool(row["page_has_more"]))
        for key in ("returned_count", "scanned_count"):
            if row[key] is not None:
                entry[key + "_total"] = (entry[key + "_total"] or 0) + row[key]
        cap = row["consumed_capacity"]
        if cap:
            if cap.get("CapacityUnits") is not None:
                entry["capacity_units_total"] = (entry["capacity_units_total"] or 0) + cap["CapacityUnits"]
            if any(cap.get(key) for key in CAP_COMPONENTS[1:]):
                entry["index_capacity_observed"] += 1
            # Per-index attribution is kept as a window aggregate too, so it survives even when
            # the consumer truncates the row page.
            totals = entry["index_capacity_units_total"]
            for key in CAP_COMPONENTS[1:]:
                for name, units in sorted((cap.get(key) or {}).items()):
                    value = units.get("CapacityUnits")
                    if value is None:
                        continue
                    if name not in totals and len(totals) >= MAX_CAPACITY_COMPONENTS:
                        entry["index_capacity_names_truncated"] = True
                        continue
                    totals[name] = totals.get(name, 0) + value
        entry["duration_ms_max"] = max(entry["duration_ms_max"] or 0, row["duration_ms"])
        if row["page_filter_discard_fraction"] is not None:
            pair["records"] += 1
            pair["returned"] += row["returned_count"]
            pair["scanned"] += row["scanned_count"]
    for operation, entry in out.items():
        pair = pairs[operation]
        scanned = pair["scanned"]
        entry["throttle_fraction"] = entry["throttled"]/entry["calls"]
        entry["denominator_basis"] = "instrumented_read_calls"
        entry["filter_discard_fraction"] = (scanned-pair["returned"])/scanned if scanned > 0 else None
        entry["filter_discard_basis"] = ("instrumented_pages_with_count_and_scanned_count"
                                        if scanned > 0 else "unavailable")
    return [dict(entry, operation=operation) for operation, entry in sorted(out.items())]


def _one_table_entry(raw, table_name, table_arn):
    """Return the single entry of a per-table response map that belongs to this table.

    A map naming another table is refused rather than attributed, and more than one table in
    one request is unsupported by this wrapper (the configured target is a single table).
    """
    if raw is None:
        return None
    if not isinstance(raw, dict) or len(raw) > 1:
        raise ValueError("BATCH_TARGET_MISMATCH")
    for key, value in raw.items():
        if not same_table(key, table_name, table_arn) or key is None:
            raise ValueError("BATCH_TARGET_MISMATCH")
        return value
    return None


def batch_request_items(operation, kwargs, table_name, table_arn):
    """Count the requested items of an existing batch/transact call; no key value is read."""
    if operation == "transact_get_items":
        items = kwargs.get("TransactItems")
        if not isinstance(items, list) or not items or len(items) > MAX_BATCH_GET_ITEMS:
            raise ValueError("INVALID_BATCH_REQUEST")
        for item in items:
            get = item.get("Get") if isinstance(item, dict) else None
            if not isinstance(get, dict) or not same_table(get.get("TableName"), table_name, table_arn) \
                    or get.get("TableName") is None:
                raise ValueError("REQUEST_TARGET_MISMATCH")
        return len(items)
    request = kwargs.get("RequestItems")
    if not isinstance(request, dict) or len(request) != 1:
        raise ValueError("REQUEST_TARGET_MISMATCH")
    entry = _one_table_entry(request, table_name, table_arn)
    if operation == "batch_get_item":
        keys = entry.get("Keys") if isinstance(entry, dict) else None
        if not isinstance(keys, list) or not keys or len(keys) > MAX_BATCH_GET_ITEMS:
            raise ValueError("INVALID_BATCH_REQUEST")
        return len(keys)
    if not isinstance(entry, list) or not entry or len(entry) > MAX_BATCH_WRITE_ITEMS:
        raise ValueError("INVALID_BATCH_REQUEST")
    return len(entry)


def batch_returned(operation, raw, table_name, table_arn):
    if operation == "batch_get_item":
        entry = _one_table_entry(raw.get("Responses"), table_name, table_arn)
        if entry is None:
            return None
        if not isinstance(entry, list) or len(entry) > MAX_BATCH_GET_ITEMS:
            raise ValueError("INVALID_BATCH_RESPONSE")
        return len(entry)
    if operation == "transact_get_items":
        entry = raw.get("Responses")
        if entry is None:
            return None
        if not isinstance(entry, list) or len(entry) > MAX_BATCH_GET_ITEMS:
            raise ValueError("INVALID_BATCH_RESPONSE")
        return len(entry)
    return None


def batch_unprocessed(operation, raw, table_name, table_arn):
    """Count what the service says it did not process; never record the keys themselves."""
    if operation == "batch_get_item":
        entry = _one_table_entry(raw.get("UnprocessedKeys"), table_name, table_arn)
        if entry is None:
            return None
        keys = entry.get("Keys") if isinstance(entry, dict) else None
        if not isinstance(keys, list) or len(keys) > MAX_BATCH_GET_ITEMS:
            raise ValueError("INVALID_BATCH_RESPONSE")
        return len(keys)
    if operation == "batch_write_item":
        entry = _one_table_entry(raw.get("UnprocessedItems"), table_name, table_arn)
        if entry is None:
            return None
        if not isinstance(entry, list) or len(entry) > MAX_BATCH_WRITE_ITEMS:
            raise ValueError("INVALID_BATCH_RESPONSE")
        return len(entry)
    return None


def item_collection_metrics(raw, table_name, table_arn):
    """Only the size estimate range is kept: ItemCollectionKey is item data and is dropped."""
    entry = _one_table_entry(raw.get("ItemCollectionMetrics"), table_name, table_arn)
    if entry is None:
        return None, None
    if not isinstance(entry, list) or len(entry) > MAX_BATCH_WRITE_ITEMS:
        raise ValueError("INVALID_ITEM_COLLECTION_METRICS")
    largest = None
    for metric in entry:
        if not isinstance(metric, dict):
            raise ValueError("INVALID_ITEM_COLLECTION_METRICS")
        estimate = metric.get("SizeEstimateRangeGB")
        if estimate is None:
            continue
        if not isinstance(estimate, list) or len(estimate) > 2:
            raise ValueError("INVALID_ITEM_COLLECTION_METRICS")
        for value in estimate:
            checked = number(value)
            if checked is None:
                raise ValueError("INVALID_ITEM_COLLECTION_METRICS")
            largest = checked if largest is None else max(largest, checked)
    return len(entry), largest


def instrument_batch(client, operation, table_arn, sink, **kwargs):
    """Observe one batch/transact call the application already makes; never issue a new one.

    Arguments are delegated once and unchanged: no ReturnConsumedCapacity or
    ReturnItemCollectionMetrics injection, no retry of UnprocessedKeys/UnprocessedItems, no
    new API call. Only counts leave the application - no key, item or expression value. While
    evidence is disabled the call is delegated before any validation; while it is enabled an
    unsupported request (multi-table batch, another table, an oversized batch) is refused
    before the original invocation rather than recorded wrongly.
    """
    if operation not in BATCH_OPS:
        raise ValueError("UNSUPPORTED_OPERATION")
    method = getattr(client, operation)
    if not enabled():
        return method(**kwargs)
    tm = target(table_arn)
    if table_arn != os.environ.get("DBOPS_DDB_SDK_TABLE_ARN"):
        raise ValueError("TARGET_NOT_CONFIGURED")
    items = batch_request_items(operation, kwargs, tm.group(4), table_arn)
    started = dt.datetime.now(dt.timezone.utc)
    tic = time.perf_counter()
    response, error = None, None
    try:
        response = method(**kwargs)
        return response
    except Exception as exc:
        error = exc
        raise
    finally:
        try:
            raw = getattr(error, "response", None) if error else response
            raw = raw if isinstance(raw, dict) else {}
            meta = raw.get("ResponseMetadata")
            meta = meta if isinstance(meta, dict) else {}
            code = (raw.get("Error") or {}).get("Code") if isinstance(raw.get("Error"), dict) else None
            metrics_count, metrics_max = item_collection_metrics(raw, tm.group(4), table_arn)
            unprocessed = batch_unprocessed(operation, raw, tm.group(4), table_arn)
            row = {"schema": BATCH_SCHEMA, "table_arn": table_arn,
                   "operation": BATCH_OPS[operation], "started_at_utc": started.isoformat(),
                   "ended_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                   "duration_ms": max(0, (time.perf_counter()-tic)*1000),
                   "outcome": "error" if error else "success",
                   "retry_attempts": number(meta.get("RetryAttempts"), True),
                   "requested_item_count": items,
                   "returned_item_count": batch_returned(operation, raw, tm.group(4), table_arn),
                   "unprocessed_item_count": unprocessed,
                   "unprocessed_cause_state": UNPROCESSED_CAUSE if unprocessed else None,
                   "item_collection_metrics_count": metrics_count,
                   "item_collection_size_estimate_gb_max": metrics_max,
                   "consumed_capacity": write_capacity(raw.get("ConsumedCapacity"), tm.group(4), table_arn),
                   "error_code": (code if code in BATCH_ERRORS else "OTHER") if error else None,
                   "throttling_reasons": throttle_reasons(reported_reasons(raw), table_arn),
                   "cancellation_reason_counts": cancellation_counts(raw.get("CancellationReasons"), items)
                   if operation == "transact_get_items" else None,
                   "producer_dropped_records": 0}
            sink.emit(row)
        except Exception:
            # Instrumentation cannot replace the original application result/error.
            if isinstance(sink, EvidenceSink):
                sink.dropped += 1
                sink.last_status = "DROPPED"


def normalize_batch_record(raw, table_name, start, now):
    if not isinstance(raw, dict) or set(raw) != BATCH_FIELDS or raw.get("schema") != BATCH_SCHEMA:
        raise ValueError("INVALID_RECORD_SCHEMA")
    tm = target(raw["table_arn"])
    if tm.group(4) != table_name:
        raise ValueError("WRONG_TABLE")
    begun, ended = timestamp(raw["started_at_utc"]), timestamp(raw["ended_at_utc"])
    if not start <= begun <= ended <= now:
        raise ValueError("OUT_OF_WINDOW")
    operation = raw["operation"]
    if operation not in BATCH_OPS.values() or raw["outcome"] not in ("success", "error"):
        raise ValueError("INVALID_OPERATION_OR_OUTCOME")
    row = {k: raw[k] for k in ("schema", "table_arn", "operation", "outcome")}
    row.update(started_at_utc=begun.isoformat(), ended_at_utc=ended.isoformat())
    for key in ("duration_ms", "retry_attempts", "requested_item_count", "returned_item_count",
                "unprocessed_item_count", "item_collection_metrics_count", "producer_dropped_records"):
        value = raw[key]
        checked = number(value, key != "duration_ms")
        if value is not None and checked is None:
            raise ValueError("INVALID_NUMERIC_FIELD")
        if key in ("duration_ms", "producer_dropped_records", "requested_item_count") and checked is None:
            raise ValueError("MISSING_REQUIRED_NUMBER")
        row[key] = checked
    limit = MAX_BATCH_WRITE_ITEMS if operation == "BatchWriteItem" else MAX_BATCH_GET_ITEMS
    if not 1 <= row["requested_item_count"] <= limit:
        raise ValueError("INVALID_BATCH_ITEM_COUNT")
    for key in ("returned_item_count", "unprocessed_item_count"):
        if row[key] is not None and row[key] > row["requested_item_count"]:
            raise ValueError("COUNT_EXCEEDS_REQUESTED")
    estimate = number(raw["item_collection_size_estimate_gb_max"])
    if raw["item_collection_size_estimate_gb_max"] is not None and estimate is None:
        raise ValueError("INVALID_NUMERIC_FIELD")
    row["item_collection_size_estimate_gb_max"] = estimate
    state = raw["unprocessed_cause_state"]
    if state not in (None, UNPROCESSED_CAUSE) or (bool(row["unprocessed_item_count"]) != (state is not None)):
        raise ValueError("INVALID_UNPROCESSED_STATE")
    row["unprocessed_cause_state"] = state
    row["consumed_capacity"] = stored_capacity(raw["consumed_capacity"], table_name)
    code = raw["error_code"]
    if code is not None and (not isinstance(code, str) or code not in BATCH_ERRORS):
        raise ValueError("INVALID_ERROR_CODE")
    if (raw["outcome"] == "success" and code is not None) or (raw["outcome"] == "error" and code is None):
        raise ValueError("INCONSISTENT_ERROR_STATE")
    row["error_code"] = code
    row["throttling_reasons"] = throttle_reasons(raw["throttling_reasons"], raw["table_arn"])
    if raw["outcome"] == "success" and row["throttling_reasons"]:
        raise ValueError("SUCCESS_WITH_THROTTLE_REASON")
    counts = raw["cancellation_reason_counts"]
    if counts is not None:
        # 이미 집계된 dict 를 다시 집계하지 않고, 저장된 형태 그대로 검증한다. 취소 사유는
        # TransactGetItems 의 TransactionCanceledException 응답만 담을 수 있다.
        if (operation != "TransactGetItems" or code != "TransactionCanceledException"
                or not isinstance(counts, dict) or not counts or set(counts) - CANCEL_CODES
                or any(number(v, True) is None or v < 1 for v in counts.values())
                or sum(counts.values()) != row["requested_item_count"]):
            raise ValueError("INVALID_CANCELLATION_COUNTS")
    elif code == "TransactionCanceledException":
        raise ValueError("MISSING_CANCELLATION_COUNTS")
    if code == "TransactionCanceledException" and operation != "TransactGetItems":
        raise ValueError("CANCELLATION_ON_NON_TRANSACTION")
    row["cancellation_reason_counts"] = counts
    row["retry_observed"] = None if row["retry_attempts"] is None else row["retry_attempts"] > 0
    row["throttle_observed"] = bool(row["throttling_reasons"]) or code in THROTTLE_ERRORS
    # 미처리 건수는 '처리되지 않았다' 는 직접 증거이지만 원인 증거가 아니다.
    row["unprocessed_observed"] = bool(row["unprocessed_item_count"])
    row["unprocessed_attributable_to_throttle"] = (row["throttle_observed"]
                                                   if row["unprocessed_observed"] else None)
    return row


def batch_summary(rows):
    """Per-operation totals over the instrumented batch/transact calls only.

    unprocessed_fraction names its denominator and is never read as a throttle rate: the
    service returns the same field for internal failures, so attribution stays separate.
    """
    out = {}
    for row in rows:
        entry = out.setdefault(row["operation"], {
            "calls": 0, "errors": 0, "throttled": 0, "retries_observed": 0,
            "calls_with_unprocessed": 0, "requested_item_total": 0,
            "returned_item_total": None, "unprocessed_item_total": None,
            "item_collection_size_estimate_gb_max": None, "duration_ms_max": None,
            "unprocessed_with_throttle_signal": 0, "unprocessed_without_throttle_signal": 0})
        entry["calls"] += 1
        entry["errors"] += int(row["outcome"] == "error")
        entry["throttled"] += int(row["throttle_observed"])
        entry["retries_observed"] += int(bool(row["retry_observed"]))
        entry["requested_item_total"] += row["requested_item_count"]
        for key in ("returned_item_count", "unprocessed_item_count"):
            if row[key] is not None:
                name = key.replace("_count", "_total")
                entry[name] = (entry[name] or 0) + row[key]
        if row["unprocessed_observed"]:
            entry["calls_with_unprocessed"] += 1
            if row["unprocessed_attributable_to_throttle"]:
                entry["unprocessed_with_throttle_signal"] += 1
            else:
                entry["unprocessed_without_throttle_signal"] += 1
        if row["item_collection_size_estimate_gb_max"] is not None:
            entry["item_collection_size_estimate_gb_max"] = max(
                entry["item_collection_size_estimate_gb_max"] or 0,
                row["item_collection_size_estimate_gb_max"])
        entry["duration_ms_max"] = max(entry["duration_ms_max"] or 0, row["duration_ms"])
    for entry in out.values():
        entry["unprocessed_call_fraction"] = entry["calls_with_unprocessed"]/entry["calls"]
        entry["denominator_basis"] = "instrumented_batch_calls"
        entry["unprocessed_cause_basis"] = ("미처리는 처리되지 않았다는 직접 증거이지만 스로틀 원인 "
                                            "증거가 아니다 — 내부 실패도 같은 필드를 반환한다.")
    return [dict(entry, operation=operation) for operation, entry in sorted(out.items())]


def _unique_keys(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("DUPLICATE_JSON_KEY")
        out[key] = value
    return out


def _invalid_constant(value):
    raise ValueError("NONFINITE_JSON")


def read_evidence(table_name, evidence_file, period_minutes=30):
    # Summaries are emitted before the row pages: diagnostic_observation.safe_payload walks a
    # bounded node budget in insertion order, and a window aggregate must not be the part it drops.
    out = {"status": "unknown", "read_summary": [], "write_summary": {}, "batch_summary": [],
           "rows": [], "write_rows": [], "batch_rows": [],
           "read_semantics": "Instrumented read calls only. read_summary is one row per observed operation and aggregates every valid read record in the window, not only the returned rows page, and is not the table's total read traffic. Index components are the response's own per-index capacity and are never added to the request total. Missing is not zero.",
           "issues": [], "execution_supported": False,
           "source": "owner-deployed SDK response JSONL", "complete": False,
           "batch_semantics": "Instrumented batch/transact calls only, counts never keys or items. UnprocessedKeys/UnprocessedItems proves the items were not processed, not why: an internal failure returns the same field, so a throttle is only claimed when a throttle error code or ThrottlingReasons is present. Missing is not zero.",
           "write_semantics": "Instrumented write attempts only. conditional_requests is the observed denominator for conditional-failure share and is not the table's total conditional writes. Cancellation codes are counts, never item identities. Missing is not zero.",
           "semantics": "Observed SDK invocations/pages only, not workload coverage or whole-query totals. RetryAttempts is SDK retry count, not proof of throttle. Final error reasons cannot explain earlier successful retries. Owner-approved app deployment required."}
    if not enabled():
        out["status"] = "disabled"
        return out
    if not isinstance(table_name, str) or not NAME.fullmatch(table_name) or type(period_minutes) is not int or not 1 <= period_minutes <= 1440:
        out.update(status="invalid_input", issues=["INVALID_TARGET_OR_WINDOW"])
        return out
    now = dt.datetime.now(dt.timezone.utc)
    start = now - dt.timedelta(minutes=period_minutes)
    out["observation"] = {"start_utc": start.isoformat(), "end_utc": now.isoformat()}
    try:
        expected_arn = configured_target(table_name)
        path = _safe_path(evidence_file)
        if path.with_suffix(".lock").exists():
            raise ValueError("WRITER_BUSY_OR_STALE_LOCK")
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
        with os.fdopen(fd, "rb") as handle:
            before = os.fstat(handle.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or getattr(before, "st_file_attributes", 0) & 0x400 or before.st_size > MAX_BYTES:
                raise ValueError("FILE_LIMIT_OR_TYPE")
            data = handle.read(MAX_BYTES+1)
            after = os.fstat(handle.fileno())
        if len(data) > MAX_BYTES or _identity(before) != _identity(after) or _identity(after) != _identity(path.stat()) or path.with_suffix(".lock").exists():
            raise ValueError("FILE_CHANGED_DURING_READ")
        if data and not data.endswith(b"\n"):
            raise ValueError("INCOMPLETE_FINAL_RECORD")
        lines = data.splitlines()
        if len(lines) > MAX_RECORDS:
            raise ValueError("RECORD_LIMIT")
        parsed = []
        writes = []
        batches = []
        identities = set()
        for line in lines:
            try:
                if not line or len(line) > MAX_LINE:
                    raise ValueError("INVALID_RECORD_SIZE")
                raw = json.loads(line, object_pairs_hook=_unique_keys, parse_constant=_invalid_constant)
                if not isinstance(raw, dict) or raw.get("table_arn") != expected_arn:
                    raise ValueError("CONFIGURED_TARGET_MISMATCH")
                if raw.get("schema") == BATCH_SCHEMA:
                    row = normalize_batch_record(raw, table_name, start, now)
                    batches.append(row)
                elif raw.get("schema") == WRITE_SCHEMA:
                    row = normalize_write_record(raw, table_name, start, now)
                    writes.append(row)
                else:
                    row = normalize_record(raw, table_name, start, now)
                    parsed.append(row)
                identities.add(row["table_arn"])
            except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
                out["issues"].append("INVALID_OR_OUT_OF_WINDOW_RECORD")
        if len(identities) > 1:
            raise ValueError("MIXED_ACCOUNT_REGION_TARGETS")
        for rows in (parsed, writes, batches):
            rows.sort(key=lambda r: r["ended_at_utc"], reverse=True)
            if len(rows) > MAX_ROWS:
                out["issues"].append("ROW_LIMIT")
            if any(r["producer_dropped_records"] for r in rows):
                out["issues"].append("PRODUCER_DROPPED_RECORDS")
        out["rows"] = parsed[:MAX_ROWS]
        out["write_rows"] = writes[:MAX_ROWS]
        out["batch_rows"] = batches[:MAX_ROWS]
        out["batch_summary"] = batch_summary(batches)
        # Summarised over every valid write record, not only the returned page.
        out["write_summary"] = write_summary(writes)
        # Same basis for reads: every valid record in the window, not the returned page.
        out["read_summary"] = read_summary(parsed)
        out["observed_records"] = len(parsed)
        out["observed_write_records"] = len(writes)
        out["observed_batch_records"] = len(batches)
        out["status"] = "partial" if out["issues"] else ("ok" if parsed or writes or batches else "no_data")
        out["complete"] = False
        out["issues"] = sorted(set(out["issues"]))
        out["record_integrity_verified"] = bool(parsed or writes or batches) and not out["issues"]
        for row in out["rows"] + out["write_rows"] + out["batch_rows"]:
            row["decision_eligible"] = out["record_integrity_verified"]
    except (OSError, ValueError, TypeError) as exc:
        out.update(status="error", rows=[], write_rows=[], batch_rows=[], write_summary={},
                   read_summary=[], batch_summary=[],
                   issues=[str(exc) if isinstance(exc, ValueError) else type(exc).__name__])
    return out
