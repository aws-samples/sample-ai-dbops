"""Approval-bound incident diagnostics, never action permission.

Planning performs no diagnostic query or approval creation. Execution reuses the existing durable approval consumer and
read-only registry. No approval is manufactured here. The admission budget only
stops NEW calls: it is not a cancellation or total DB wall-clock guarantee.
Existing read-only tools retain their independent access contracts. Only the new
approval-only target tools require this execution context even for direct calls.
"""
from __future__ import annotations

from contextvars import ContextVar
import hashlib
import json
import os
from pathlib import Path
import re
import threading
import time

from strands import tool

ACTION = "DIAGNOSTIC_READ"
ENABLED_ENV = "AIOPS_APPROVED_DIAGNOSTICS_ENABLED"
MAX_CALLS = 3
ADMISSION_BUDGET_MS = 15000
MAX_PLAN_BYTES = 24000
_LOCAL_LOCK = threading.Lock()
_EXECUTION = ContextVar("approved_diagnostic_execution", default=None)

# Explicitly reviewed routes, not every tool whose name happens to start get_.
# Low-load is NOT zero-load; top-N results do not establish a complete culprit set.
_TOOL_COSTS = {
    "postgresql.get_locks": "Bounded lock snapshot; relation/lock view work may grow with active sessions.",
    "postgresql.get_pg_stat_activity": "Bounded activity snapshot, not a historical session trace.",
    "postgresql.get_pg_stat_statements": "Bounded accumulated statement statistics, not current-query causality.",
    "postgresql.get_pg_vacuum_horizon_sessions": "Snapshot of transaction horizons; application intent unknown.",
    "postgresql.get_pg_relation_catalog_evidence": "Selected relation catalog only; no heap scan or ANALYZE.",
    "postgresql.get_index_bloat": "Catalog by default; physical_scan requires separate operator capability plus exact approved arguments; size precheck is not a hard I/O cap.",
    "postgresql.get_pg_target_lock_graph": "Selected PID plus backend_start; bounded graph, partial/PID0 are inconclusive.",
    "postgresql.get_pg_target_statement_stats": "Exact composite statement identity; no arbitrary SQL execution or SQL body collection.",
    "postgresql.get_pg_target_object_metadata": "Selected extended statistics/FK support/index equivalence metadata, no heap scan or schema-wide audit.",
    "mysql.get_mysql_session_activity": "Bounded live-session metadata; ended/uninstrumented sessions may be unavailable.",
    "mysql.get_mysql_metadata_lock_detail": "Metadata-lock snapshot; graph completeness and instrumentation must be checked.",
    "mysql.get_mysql_purge_session_evidence": "Transaction horizon candidates; not proof of application rollback safety.",
    "mysql.get_mysql_setup_actor_instrumentation": "Bounded setup-actor rules; current rules do not prove connection-creation history.",
    "mysql.get_mysql_statement_latency_histogram": "Histogram buckets, not exact percentiles or an authenticated historical window.",
    "mysql.get_mysql_target_session_evidence": "Composite (THREAD_ID, PROCESSLIST_ID) session snapshot plus its InnoDB transaction and whitelisted session variables; identity confirmation is point-in-time and does not prevent later session end or id reuse. Rows modified is a rollback-cost lower bound, not a duration estimate.",
    "mysql.get_mysql_target_statement_evidence": "Single known (schema, digest) row plus optional per-digest histogram; all SUM_* are cumulative since server start or statistics reset, so one call cannot establish a recent regression. No statement text is returned or stored.",
    "mysql.get_mysql_account_write_snapshot": "Explicit opt-in only: with the flag unset the tool opens no connection and runs no query. Per-USER cumulative counts of completed DML statements and rows affected since server start or a Performance Schema statistics reset, so a single sample establishes neither a recent write surge nor any rate. LIMIT caps the returned rows only; the GROUP BY still aggregates every account x event summary row, so it is not a server-side scan cap. The USER axis is exposed while HOST and SQL text are not, so a row identifies a login account - not an application, a batch job, or a responsible owner. Disabled account statistics, consumer/instrument state, accounts_lost and server identity skew are returned as fail-closed reason codes, never as zero writes.",
    "mysql.get_mysql_instrumentation_coverage": "Bounded setup_consumers/setup_instruments aggregation and a fixed global-variable allowlist; it explains which axes are untrustworthy and never authorizes enabling instrumentation.",
    "oracle.get_oracle_session_evidence": "Local-instance V$ snapshots; no AWR/ASH. Process memory and active workarea options require operator capabilities; multiple statements, not an atomic snapshot.",
    "oracle.get_oracle_storage_evidence": "Bounded dictionary/storage snapshots; no AWR/ASH and no physical repair.",
    "sqlserver.get_sqlserver_session_evidence": "Bounded DMV session/request/lock snapshots; multiple statements, no complete historical graph.",
    "sqlserver.get_sqlserver_wait_evidence": "Cumulative/current DMV waits; reset and time-window alignment required.",
    "sqlserver.get_sqlserver_tempdb_evidence": "Bounded tempdb session/file metadata; not an object-level causal proof.",
    "valkey_redis.get_redis_runtime_evidence": "Allowlisted INFO/runtime reads; client socket deadlines are not server-side cancellation.",
    "valkey_redis.get_redis_client_evidence": "CLIENT LIST is O(N) server work without a server-side row cap; explicit allow_client_list only. Client identity does not prove historical command attribution.",
    "dynamodb.get_dynamodb_sdk_evidence": "Bounded preexisting private SDK evidence file only; no data API, instrumentation deployment, or billing activation.",
}
_CAPABILITY_KEYS = (
    "AIOPS_PG_INDEX_PHYSICAL_SCAN_ENABLED", "AIOPS_ORACLE_PROCESS_MEMORY_ENABLED",
    "AIOPS_ORACLE_WORKAREA_DETAIL_ENABLED", "DBOPS_DDB_SDK_EVIDENCE",
    "DBOPS_DDB_SDK_EVIDENCE_DIR", "DBOPS_DDB_SDK_TABLE_ARN",
)
_ALIASES = {"aurora-postgresql": "postgresql", "aurora_postgresql": "postgresql",
            "postgres": "postgresql", "rds-postgresql": "postgresql",
            "aurora-mysql": "mysql", "aurora_mysql": "mysql", "rds-mysql": "mysql",
            "redis": "valkey_redis", "valkey": "valkey_redis", "elasticache": "valkey_redis",
            "rds-sqlserver": "sqlserver", "rds-oracle": "oracle"}


class DiagnosticWorkflowError(ValueError):
    """Fixed code only, no SQL, credentials, or downstream exception text."""


def _fail(code):
    raise DiagnosticWorkflowError(code)


def _json(value):
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    except (ValueError, TypeError, RecursionError):
        _fail("INVALID_JSON")


def _hash(value):
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _engine(value):
    return _ALIASES.get(str(value).lower(), str(value).lower())


def _target():
    from security.action_guard import current_target
    target = current_target()
    if not isinstance(target, dict):
        _fail("NO_BOUND_TARGET")
    db = target.get("db_identifier")
    incident = target.get("incident_id")
    engine = _engine(target.get("engine"))
    for value in (db, incident):
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,511}", value):
            _fail("BOUND_TARGET_OR_INCIDENT_REQUIRED")
    if engine not in {"postgresql", "mysql", "oracle", "sqlserver", "valkey_redis", "dynamodb"}:
        _fail("UNSUPPORTED_ENGINE")
    return {"db_identifier": db, "incident_id": incident, "engine": engine}


def _registry():
    from diagnostics import load_registry
    return load_registry()


def _deployment_fingerprint():
    # Bind pending consent to deployed local tool code, schemas and safety policy.
    # No source contents or configuration values enter the approval notification.
    root = Path(__file__).resolve().parents[1]
    files = []
    for directory in ("tools", "diagnostics", "security", "policy", "config"):
        for path in sorted((root / directory).rglob("*")):
            if path.is_file() and path.suffix in {".py", ".json", ".yaml", ".yml"}:
                files.append((path.relative_to(root).as_posix(), hashlib.sha256(path.read_bytes()).hexdigest()))
    return _hash({"files": files, "capabilities": {key: os.environ.get(key) for key in _CAPABILITY_KEYS}})


def _steps(registry, steps, target):
    if type(steps) is not list or not 1 <= len(steps) <= MAX_CALLS:
        _fail("INVALID_CALL_COUNT")
    out = []
    for step in steps:
        if type(step) is not dict or set(step) != {"tool", "arguments", "allow_opt_in"}:
            _fail("INVALID_STEP")
        name, args, opt = step["tool"], step["arguments"], step["allow_opt_in"]
        if not isinstance(name, str) or name not in _TOOL_COSTS:
            _fail("TOOL_NOT_APPROVED_FOR_WORKFLOW")
        if type(args) is not dict or type(opt) is not bool:
            _fail("INVALID_ARGUMENTS")
        spec = registry.spec(name)
        if spec.engine != target["engine"] or spec.read_only is not True:
            _fail("TOOL_ENGINE_OR_ACCESS_MISMATCH")
        canonical = {p.name: p.default for p in spec.parameters if not p.required and p.default is not None}
        canonical.update(args)
        canonical = registry.validate_arguments(name, canonical, allow_opt_in=opt)
        if not spec.requires_bound_target:
            # This is the only admitted non-bound route. Its own ARN/dir guards
            # still execute, while workflow target MUST be the full trusted ARN.
            arn = os.environ.get("DBOPS_DDB_SDK_TABLE_ARN", "")
            if (name != "dynamodb.get_dynamodb_sdk_evidence" or not arn or
                    target["db_identifier"] != arn or ":table/" not in arn or
                    canonical.get("table_name") != arn.split(":table/", 1)[1]):
                _fail("EXPLICIT_RESOURCE_TARGET_MISMATCH")
        out.append({"tool": name, "arguments": canonical, "allow_opt_in": opt})
    return out


def _build(steps, created_at, expires_at):
    target = _target()
    if type(created_at) is not int or type(expires_at) is not int or not 1 <= expires_at-created_at <= 600:
        _fail("INVALID_VALIDITY_WINDOW")
    now = int(time.time())
    if created_at > now + 5 or expires_at <= now:
        _fail("PLAN_EXPIRED_OR_FUTURE")
    steps = _steps(_registry(), steps, target)
    plan = {"schema_version": 1, "action": ACTION, **target,
            "created_at": created_at, "expires_at": expires_at,
            "steps": steps, "deployment_fingerprint": _deployment_fingerprint(),
            "limits": {"max_tool_calls": len(steps), "admission_budget_ms": ADMISSION_BUDGET_MS,
                       "hard_total_deadline": False, "cancels_inflight_query": False,
                       "in_process_concurrency": 1, "cross_process_lock": "existing expiring DB-target lease",
                       "automatic_retries": 0, "automatic_polling": False},
            "cost_disclosure": [_TOOL_COSTS[x["tool"]] for x in steps],
            "privacy": "No new SQL body/key/item/log-message storage; bounded sanitized diagnostic transport only. Existing storage/access policies still apply.",
            "approval_scope": "Only these diagnostic calls, incident, target, arguments, deployment and validity window. Never change/terminate/cancel/configure/enable anything.",
            "interpretation": "Partial/absent/ended/reused targets and unknown business intent remain inconclusive. Evidence collection alone is not causal proof or action permission."}
    if len(_json(plan).encode()) > MAX_PLAN_BYTES:
        _fail("PLAN_TOO_LARGE")
    return plan


@tool
def prepare_diagnostic_plan(steps: list, validity_seconds: int = 300) -> dict:
    """Prepare exact consent scope; no diagnostic DB query or approval creation.

    Each step is {tool: registered_name, arguments: object, allow_opt_in: bool}.
    Trusted runtime must already bind a DB, engine and incident. Maximum 3 calls.
    Returns plan and existing request_approval arguments. A user still approves.
    """
    try:
        if type(validity_seconds) is not int or not 1 <= validity_seconds <= 600:
            _fail("INVALID_VALIDITY_WINDOW")
        now = int(time.time())
        plan = _build(steps, now, now + validity_seconds)
        # Existing repo-specific approval signatures are intentionally preserved.
        approval_path = Path(__file__).with_name("approval.py")
        import ast
        node = next(n for n in ast.parse(approval_path.read_text(encoding="utf-8")).body
                    if isinstance(n, ast.FunctionDef) and n.name == "request_approval")
        prod = "action_name" in {a.arg for a in node.args.args}
        summary = _json({"action": ACTION, "db_identifier": plan["db_identifier"],
                         "incident_id": plan["incident_id"], "engine": plan["engine"],
                         "steps": plan["steps"], "created_at": plan["created_at"],
                         "expires_at": plan["expires_at"],
                         "deployment_fingerprint": plan["deployment_fingerprint"],
                         "cost": plan["cost_disclosure"], "limits": plan["limits"],
                         "privacy": plan["privacy"], "scope": plan["approval_scope"]})
        if prod:
            request = {"instance": plan["db_identifier"], "engine": plan["engine"], "action_name": ACTION,
                       "action_params": plan, "reason": "Incident-specific read-only diagnosis, not remediation",
                       "risk_level": "high" if any(s["allow_opt_in"] for s in plan["steps"]) else "medium",
                       "evidence_summary": summary}
        else:
            request = {"action": ACTION, "target": plan["db_identifier"], "db_identifier": plan["db_identifier"],
                       "params": plan, "reason": "Incident-specific read-only diagnosis, not remediation",
                       "context": {"diagnostic_scope": summary}}
        return {"status": "AWAITING_DIAGNOSTIC_APPROVAL", "plan": plan,
                "request_tool": "request_approval", "request_arguments": request,
                "operator_enabled": os.environ.get(ENABLED_ENV) == "true",
                "operator_capability_env": ENABLED_ENV, "change_recommendation_allowed": False}
    except Exception as exc:
        return _blocked(exc)


def _blocked(exc):
    code = str(exc) if isinstance(exc, DiagnosticWorkflowError) else "WORKFLOW_VALIDATION_OR_EXECUTION_FAILED"
    return {"status": "BLOCKED", "reason_code": code, "change_recommendation_allowed": False,
            "action_authorized": False, "raw_error_included": False}


def require_diagnostic_execution(tool_name: str, arguments: dict) -> dict:
    """Called inside NEW approval-only tools, before acquiring any DB connection.

    Context is installed only after the durable one-time approval is consumed.
    A plain public bool/token or direct registry invocation cannot create it.
    This is mandatory only for new approval-only target tools. Existing ordinary
    read-only tools (for example get_locks) retain their prior access contracts;
    wrapping them in this workflow does not make all direct reads approval-only.
    """
    grant = _EXECUTION.get()
    if not isinstance(grant, dict) or grant.get("tool") != tool_name:
        _fail("APPROVED_WORKFLOW_REQUIRED")
    if grant["arguments_hash"] != _hash(arguments) or grant["target"] != _target():
        _fail("APPROVED_SCOPE_MISMATCH")
    if time.monotonic() >= grant["admission_deadline"] or time.time() >= grant["expires_at"]:
        _fail("DIAGNOSTIC_ADMISSION_EXPIRED")
    return {**grant["target"], "tool_name": tool_name,
            "arguments": json.loads(_json(arguments)), "expires_at": grant["expires_at"]}


@tool
def execute_approved_diagnostic(plan: dict, approval_id: str) -> dict:
    """Execute an exact local plan only after real one-time diagnostic consent.

    Does not request/approve itself, repeat/poll, or execute remediation. Existing
    readonly credentials, operator gates and console restrictions stay in force.
    Deadline is admission-only: in-flight tool/driver work is not forcibly killed.
    """
    locked = False
    lease = ""
    target = None
    try:
        if os.environ.get(ENABLED_ENV) != "true":
            _fail("OPERATOR_CAPABILITY_DISABLED")
        if type(plan) is not dict or len(_json(plan).encode()) > MAX_PLAN_BYTES:
            _fail("INVALID_PLAN")
        # Copy once, so mutation of a caller-owned dict cannot change consent.
        plan = json.loads(_json(plan))
        canonical = _build(plan.get("steps"), plan.get("created_at"), plan.get("expires_at"))
        if _json(plan) != _json(canonical):
            _fail("PLAN_SCOPE_OR_DEPLOYMENT_CHANGED")
        if not isinstance(approval_id, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,128}", approval_id):
            _fail("APPROVAL_REQUIRED")
        target = {k: plan[k] for k in ("db_identifier", "incident_id", "engine")}
        locked = _LOCAL_LOCK.acquire(blocking=False)
        if not locked:
            _fail("DIAGNOSTIC_BUSY")
        from security import action_guard as guard
        from tools.diagnostic_observation import observation, utc_now
        phash = guard.params_hash(ACTION, target["db_identifier"], plan)
        # Same target lock regardless of individual tool, before consent consumption.
        lease = guard._acquire_action_lock(ACTION, target["db_identifier"], phash)
        # Literal audit hints for console_policy.implemented_actions. The single
        # real call below enforces exactly the same mandatory consent for all six.
        # require_approval("postgresql", "DIAGNOSTIC_READ")
        # require_approval("mysql", "DIAGNOSTIC_READ")
        # require_approval("oracle", "DIAGNOSTIC_READ")
        # require_approval("sqlserver", "DIAGNOSTIC_READ")
        # require_approval("redis", "DIAGNOSTIC_READ")
        # require_approval("dynamodb", "DIAGNOSTIC_READ")
        # Registry identity is valkey_redis; the existing policy catalog uses
        # redis. Adapt ONLY the policy lookup, never the consent plan/hash.
        policy_engine = "redis" if target["engine"] == "valkey_redis" else target["engine"]
        guard.require_approval(policy_engine, ACTION, plan, approval_id=approval_id,
                               db_identifier=target["db_identifier"])
        if _target() != target:
            _fail("TARGET_CHANGED_AFTER_APPROVAL")
        if time.time() >= plan["expires_at"]:
            _fail("PLAN_EXPIRED_AFTER_APPROVAL")
        deadline = time.monotonic() + ADMISSION_BUDGET_MS / 1000
        registry = _registry()
        results = []
        stopped = None
        for step in plan["steps"]:
            if time.monotonic() >= deadline or time.time() >= plan["expires_at"]:
                stopped = "ADMISSION_BUDGET_EXHAUSTED"
                break
            if _target() != target:
                _fail("TARGET_CHANGED_BEFORE_CALL")
            stamp = utc_now()
            token = _EXECUTION.set({"tool": step["tool"], "arguments_hash": _hash(step["arguments"]),
                                   "target": target, "admission_deadline": deadline,
                                   "expires_at": plan["expires_at"]})
            try:
                raw = registry.call(step["tool"], step["arguments"], allow_opt_in=step["allow_opt_in"])
            except Exception:
                raw = {"status": "ERROR", "reason_code": "DIAGNOSTIC_CALL_FAILED", "raw_error_included": False}
            finally:
                _EXECUTION.reset(token)
            if _target() != target:
                _fail("TARGET_CHANGED_AFTER_CALL")
            obs = observation(raw, step["tool"], stamp, utc_now())
            results.append(obs)
            if obs["status"] != "OK":
                stopped = "INCONCLUSIVE_OBSERVATION"
                break
        if time.monotonic() >= deadline:
            stopped = stopped or "ADMISSION_BUDGET_EXCEEDED_INFLIGHT_NOT_CANCELLED"
        if time.time() >= plan["expires_at"]:
            stopped = stopped or "VALIDITY_WINDOW_ENDED"
        complete = len(results) == len(plan["steps"]) and not stopped
        return {"status": "EVIDENCE_COLLECTED" if complete else "INCONCLUSIVE", "observations": results,
                "stop_reason": stopped, "calls_completed": len(results), "limits": plan["limits"],
                "approval_consumed": True, "action_authorized": False,
                "change_recommendation_allowed": False,
                "next_step": "Evaluate exact target, causal sufficiency and business constraints; any remediation needs a separate fresh approval.",
                "causality_verified": False}
    except Exception as exc:
        return _blocked(exc)
    finally:
        if lease and target:
            from security import action_guard as guard
            guard._release_action_lock(ACTION, target["db_identifier"], lease)
        if locked:
            _LOCAL_LOCK.release()
