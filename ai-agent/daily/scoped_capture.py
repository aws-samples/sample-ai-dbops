"""Component-scoped capture for the grouped daily reporting runner.

    capture_component(node, component, *, require_primary=False, client_factory=None)
        -> {snapshot, identity, role, limitations}
    probe_node(node, *, client_factory=None) -> {identity, role, limitations}

``node`` is a ``daily-reporting.yaml`` node record. ``component`` is ``parameters`` (applied
values of this node only, no catalog/schema query) or ``schema`` (the explicit database or
Oracle schemas only; no parameter query, no instance-level accounts/logins).

Role and identity are read on the same client (session) that runs the capture, once before and
once after it. ``require_primary=True`` rejects the capture unless both reads report the same
identity with role ``primary``. Every capture rejects when the identity is unknown or changes,
so a failover behind one endpoint is never compared as the same node. Role authority per engine
is documented in reports/ai-dbops-daily-reporting-20261112/COLLECTOR_REPORT.md; anything that is
not authoritative is ``unknown``, never inferred from writable flags.

Errors carry a stable ``code`` and never driver text, DSNs or secret values.
"""
from __future__ import annotations

import copy
import re

from . import adapters, collectors, engine, queries
from .collectors import CaptureConfigError, CaptureFailed  # noqa: F401  (re-exported for callers)

COMPONENTS = ("parameters", "schema")
ROLES = ("primary", "secondary", "standalone", "unknown")
DEPLOYMENTS = ("standalone", "self_managed", "aurora", "rds_sqlserver")
SCHEMA_ENGINES = ("mysql", "postgresql", "sqlserver", "oracle")
PARAMETER_ENGINES = ("mysql", "postgresql", "sqlserver", "oracle", "valkey")
NOT_COLLECTED_PREFIX = "not_collected: component="

_DEPLOYMENT_ENGINES = {"aurora": ("mysql", "postgresql"), "rds_sqlserver": ("sqlserver",)}
_INTERNAL_OPTIONS = ("capture_scopes", "applied_parameters_only")
_SCHEMA_SHAPING = ("databases", "schemas", "tables")
_PROBE_MAX_ROWS = 50
_IDENT_PART_RE = re.compile(r"[^A-Za-z0-9_.:\[\]-]")

# Values that the collector's own connection forces (PostgresAdapter options/set_session) or that
# only describe the observing session. They are never reported as server-applied settings.
_PG_OBSERVER_FORCED = ("statement_timeout", "default_transaction_read_only", "transaction_read_only",
                       "transaction_isolation", "transaction_deferrable", "session_authorization",
                       "role", "is_superuser", "application_name")
_PG_SESSION_SOURCES = ("client", "session", "database", "user", "database user", "override")


class ScopedCaptureError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class ScopedCaptureRejected(ScopedCaptureError):
    """Role/identity could not be verified or changed during the capture."""


class ScopedCaptureUnsupported(ScopedCaptureError):
    """The engine/source cannot provide this component truthfully."""


# ─────────────────────────────────────────────────────────────────────────────
# node → legacy target
# ─────────────────────────────────────────────────────────────────────────────
def _fields(node) -> dict:
    if not isinstance(node, dict):
        raise CaptureConfigError("node must be a mapping")
    node_id = node.get("id")
    if not isinstance(node_id, str) or not node_id.strip():
        raise CaptureConfigError("node.id is required")
    eng = str(node.get("engine") or "").strip().lower()
    if eng not in collectors.ENGINES:
        raise CaptureConfigError(f"unsupported engine: {eng or '(missing)'}")
    deployment = node.get("deployment") or "self_managed"
    if deployment not in DEPLOYMENTS:
        raise CaptureConfigError(f"deployment must be one of {DEPLOYMENTS}")
    allowed = _DEPLOYMENT_ENGINES.get(deployment)
    if allowed and eng not in allowed:
        raise CaptureConfigError(f"deployment {deployment} is not valid for engine {eng}")
    options = node.get("options") or {}
    if not isinstance(options, dict):
        raise CaptureConfigError("node.options must be a mapping")
    options = copy.deepcopy(options)
    internal = sorted(set(options) & set(_INTERNAL_OPTIONS))
    if internal:
        raise CaptureConfigError(f"node.options must not set internal keys {internal}")
    timeout = options.pop("timeout_seconds", None)
    database = node.get("database")
    database = database.strip() if isinstance(database, str) and database.strip() else None
    accessible = node.get("accessible", True)
    if not isinstance(accessible, bool):
        raise CaptureConfigError("node.accessible must be boolean")
    return {"id": node_id.strip(), "engine": eng, "deployment": deployment, "database": database,
            "options": options, "timeout": timeout, "accessible": accessible,
            "unavailable_reason": engine.sanitize_text(node.get("unavailable_reason") or "", 160),
            "node": node}


def _check_supported(f: dict, component: str) -> None:
    if component not in COMPONENTS:
        raise CaptureConfigError(f"component must be one of {COMPONENTS}")
    eng = f["engine"]
    if eng == "dynamodb":
        raise ScopedCaptureUnsupported("unsupported: dynamodb has no node parameters or SQL schema component")
    if component == "schema" and eng not in SCHEMA_ENGINES:
        raise ScopedCaptureUnsupported(f"unsupported: schema component is not available for {eng}")
    if eng == "valkey" and f["options"].get("valkey_source", "redis_protocol") != "redis_protocol":
        raise ScopedCaptureUnsupported(
            "unsupported: elasticache parameter group values are not proven applied on a node")


def _session_database(f: dict, component: str):
    """Database whose connection runs the capture (PostgresAdapter keeps one per database)."""
    if f["engine"] == "postgresql":
        return f["database"]
    return None


def _target(f: dict, component: str) -> dict:
    eng, options, database = f["engine"], dict(f["options"]), f["database"]
    if eng in ("mysql", "postgresql", "sqlserver"):
        if options.get("databases") not in (None, [database] if database else None):
            raise CaptureConfigError("node.options.databases must be absent or exactly [node.database]")
        if component == "schema" and not database:
            raise CaptureConfigError(f"{eng} schema capture requires node.database")
    if eng == "postgresql":
        if options.get("parameters_database") not in (None, database):
            raise CaptureConfigError("node.options.parameters_database must be absent or equal node.database")
        if database:
            options["parameters_database"] = database
    if component == "parameters":
        for key in _SCHEMA_SHAPING:
            options.pop(key, None)
    elif eng == "oracle":
        if not options.get("schemas"):
            raise CaptureConfigError("oracle schema capture requires explicit node.options.schemas")
    else:
        options["databases"] = [database]
    options["capture_scopes"] = component
    options["applied_parameters_only"] = component == "parameters"
    target = {"server_id": f["id"], "db_identifier": f["node"].get("name") or f["id"], "engine": eng,
              "region": f["node"].get("region"), "secret_id": f["node"].get("secret_id"),
              "username": f["node"].get("username") or "",
              "endpoint": f["node"].get("endpoint") or {}, "options": options}
    if f["timeout"] is not None:
        target["timeout_seconds"] = f["timeout"]
    collectors.validate_options(eng, options)
    adapters.resolve_timeout(target)
    return target


# ─────────────────────────────────────────────────────────────────────────────
# role / identity probes (read-only, same client as the capture)
# ─────────────────────────────────────────────────────────────────────────────
def _part(value):
    if value is None:
        return None
    text = _IDENT_PART_RE.sub("_", str(value).strip())[:128]
    return text or None


def _boolish(value):
    if isinstance(value, bool):
        return value
    text = str(value).strip().upper() if value is not None else ""
    if text in ("1", "ON", "TRUE", "T", "YES"):
        return True
    if text in ("0", "OFF", "FALSE", "F", "NO"):
        return False
    return None


def _first(rows):
    return rows[0] if rows else {}


def _identity(prefix: str, **parts):
    clean = {k: _part(v) for k, v in parts.items()}
    if not all(clean.values()):
        return None
    return prefix + ":" + ";".join(f"{k}={v}" for k, v in clean.items())


class _Probe:
    def __init__(self, client, f: dict, database):
        self.client, self.f, self.database = client, f, database
        self.limitations: list[str] = []

    def rows(self, name: str, params=None):
        sql = queries.get(self.f["engine"], name)
        return self.client.rows(sql, params, database=self.database, max_rows=_PROBE_MAX_ROWS)

    def guarded(self, label: str, fn):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 — only the stable classification leaves
            self.limitations.append(f"{label}: {adapters.classify(exc)}")
            return None

    def not_primary_role(self, writable_primary: bool) -> str:
        if not writable_primary:
            return "secondary"
        return "standalone" if self.f["deployment"] == "standalone" else "primary"


def _probe_mysql(p: _Probe):
    if p.f["deployment"] == "aurora":
        row = p.guarded("identity", lambda: _first(p.rows("aurora_identity")))
        if not row:
            return None, "unknown"
        server_id = row.get("aurora_server_id")
        identity = _identity("aurora-mysql", instance=server_id)
        read_only = _boolish(row.get("innodb_read_only"))
        writer_rows = p.guarded("role", lambda: p.rows("aurora_writer", (server_id,)))
        writer = None
        if writer_rows:
            sessions = {str(r.get("session_id") or "").upper() for r in writer_rows}
            writer = "MASTER_SESSION_ID" in sessions
        if read_only is False and writer is True:
            return identity, "primary"
        if read_only is True and writer is False:
            return identity, "secondary"
        p.limitations.append("role: aurora innodb_read_only and replica_host_status disagree or are unavailable")
        return identity, "unknown"

    row = p.guarded("identity", lambda: _first(p.rows("identity")))
    if not row:
        return None, "unknown"
    identity = _identity("mysql", server_uuid=row.get("server_uuid"))
    members = p.guarded("role", lambda: p.rows("group_replication_member"))
    if members is None:
        return identity, "unknown"
    states = {str(m.get("member_state") or "").upper() for m in members}
    if "ONLINE" in states:
        mode = p.guarded("role", lambda: _first(p.rows("group_replication_mode")))
        if not mode or _boolish(mode.get("variable_value")) is not True:
            p.limitations.append("role: group replication is not single-primary; no unique primary authority")
            return identity, "unknown"
        member_role = str(_first([m for m in members if str(m.get("member_state")).upper() == "ONLINE"])
                          .get("member_role") or "").upper()
        if member_role in ("PRIMARY", "SECONDARY"):
            return identity, member_role.lower()
        p.limitations.append("role: group replication member role is not PRIMARY/SECONDARY")
        return identity, "unknown"
    if states - {"OFFLINE", ""}:
        p.limitations.append("role: group replication member is not ONLINE")
        return identity, "unknown"
    channels = p.guarded("role", lambda: p.rows("replication_channels"))
    if channels is None:
        return identity, "unknown"
    if any(str(c.get("service_state") or "").upper() in ("ON", "CONNECTING") for c in channels):
        return identity, "secondary"
    if channels:
        p.limitations.append("role: a replication channel is configured but not running")
        return identity, "unknown"
    if p.f["deployment"] == "standalone":
        return identity, "standalone"
    p.limitations.append("role: self-managed MySQL without group replication has no authoritative primary "
                         "signal; read_only/super_read_only are not treated as authority")
    return identity, "unknown"


def _probe_postgresql(p: _Probe):
    row = p.guarded("identity", lambda: _first(p.rows("role_probe")))
    if not row:
        return None, "unknown"
    in_recovery = _boolish(row.get("in_recovery"))
    if p.f["deployment"] == "aurora":
        instance = p.guarded("identity", lambda: _first(p.rows("aurora_identity")).get("instance_id"))
        identity = _identity("aurora-postgresql", instance=instance)
        writer_rows = p.guarded("role", lambda: p.rows("aurora_writer", (instance,))) if instance else None
        writer = None
        if writer_rows:
            writer = "MASTER_SESSION_ID" in {str(r.get("session_id") or "").upper() for r in writer_rows}
        if in_recovery is False and writer is True:
            return identity, "primary"
        if in_recovery is True and writer is False:
            return identity, "secondary"
        p.limitations.append("role: aurora pg_is_in_recovery and aurora_replica_status disagree or are unavailable")
        return identity, "unknown"
    sysid = p.guarded("identity", lambda: _first(p.rows("system_identifier")).get("system_identifier"))
    identity = _identity("postgresql", sysid=sysid, addr=row.get("server_addr"), port=row.get("server_port"))
    if identity is None:
        p.limitations.append("identity: system_identifier/server address unavailable")
    if in_recovery is None:
        return identity, "unknown"
    return identity, p.not_primary_role(not in_recovery)


def _probe_sqlserver(p: _Probe):
    row = p.guarded("identity", lambda: _first(p.rows("identity")))
    if not row:
        return None, "unknown"
    identity = _identity("sqlserver", server=row.get("server_name"), host=row.get("physical_host"))
    database = p.f["database"]
    if not database:
        p.limitations.append("role: node.database is required for SQL Server per-database HADR role")
        return identity, "unknown"
    db = p.guarded("role", lambda: _first(p.rows("database_role", (database,))))
    if db is None:
        return identity, "unknown"
    if not db:
        p.limitations.append("role: database is not visible on this server")
        return identity, "unknown"
    if str(db.get("state_desc") or "").upper() != "ONLINE":
        p.limitations.append("role: database state is not ONLINE")
        return identity, "unknown"
    if db.get("replica_id") is not None:
        hadr = str(db.get("hadr_role") or "").upper()
        if hadr in ("PRIMARY", "SECONDARY"):
            return identity, hadr.lower()
        p.limitations.append("role: availability group role is not visible (VIEW SERVER STATE) or RESOLVING")
        return identity, "unknown"
    if db.get("mirroring_guid") is not None:
        mirroring = str(db.get("mirroring_role_desc") or "").upper()
        if mirroring == "PRINCIPAL":
            return identity, "primary"
        if mirroring == "MIRROR":
            return identity, "secondary"
        p.limitations.append("role: database mirroring role is not PRINCIPAL/MIRROR")
        return identity, "unknown"
    return identity, "standalone"


def _probe_oracle(p: _Probe):
    row = p.guarded("identity", lambda: _first(p.rows("role_probe")))
    if not row:
        return None, "unknown"
    identity = _identity("oracle", db_unique_name=row.get("db_unique_name"),
                         instance=row.get("instance_name"), dbid=row.get("dbid"))
    role = str(row.get("database_role") or "").upper()
    if role == "PRIMARY":
        if str(row.get("open_mode") or "").upper() == "READ WRITE":
            return identity, p.not_primary_role(True)
        p.limitations.append("role: PRIMARY database is not open READ WRITE")
        return identity, "unknown"
    if role.endswith("STANDBY"):
        return identity, "secondary"
    p.limitations.append("role: v$database.database_role is not recognised")
    return identity, "unknown"


def _probe_valkey(p: _Probe):
    server = p.guarded("identity", lambda: p.client.info("server"))
    if not server:
        return None, "unknown"
    endpoint = p.f["node"].get("endpoint") or {}
    identity = _identity("valkey", endpoint=f"{endpoint.get('host')}:{endpoint.get('port') or 6379}",
                         run_id=server.get("run_id"))
    p.limitations.append("identity: valkey has no stable node id outside cluster mode; INFO run_id changes on "
                         "restart, which starts a new parameter baseline")
    replication = p.guarded("role", lambda: p.client.info("replication")) or {}
    role = str(replication.get("role") or "").lower()
    if role == "master":
        return identity, p.not_primary_role(True)
    if role in ("slave", "replica"):
        return identity, "secondary"
    return identity, "unknown"


_PROBES = {"mysql": _probe_mysql, "postgresql": _probe_postgresql, "sqlserver": _probe_sqlserver,
           "oracle": _probe_oracle, "valkey": _probe_valkey}


def _probe(client, f: dict, database) -> dict:
    p = _Probe(client, f, database)
    identity, role = _PROBES[f["engine"]](p)
    return {"identity": identity, "role": role if role in ROLES else "unknown", "limitations": p.limitations}


# ─────────────────────────────────────────────────────────────────────────────
# applied-value normalisation (parameters component)
# ─────────────────────────────────────────────────────────────────────────────
def _applied(eng: str, parameters: dict) -> tuple[dict, list[str]]:
    out: dict = {}
    hidden: list[str] = []
    for name, value in parameters.items():
        if not isinstance(value, dict):
            out[name] = value
            continue
        if eng == "postgresql":
            source = str(value.get("source") or "").lower()
            if name in _PG_OBSERVER_FORCED or source in _PG_SESSION_SOURCES:
                out[name] = "<not_observable:session_scoped>"
                hidden.append(name)
                continue
            unit = value.get("unit")
            out[name] = {"value": value.get("value"), "unit": unit} if unit else value.get("value")
        else:
            out[name] = value.get("value")
    notes = []
    if hidden:
        listed = ", ".join(sorted(hidden)[:20]) + (" ..." if len(hidden) > 20 else "")
        notes.append(f"parameters: {len(hidden)} postgresql settings are session/role/database scoped or forced "
                     f"by the collector connection and are not reported as server-applied values: {listed}")
    return out, notes


def _not_collected(snapshot: dict, component: str) -> None:
    snapshot["coverage"][collectors.PARAMETERS_SCOPE] = {
        "complete": False,
        "error": f"{NOT_COLLECTED_PREFIX}{component} (parameters are captured by the parameters component)"}


def _unavailable_snapshot(f: dict, component: str) -> dict:
    reason = f"node_inaccessible: {f['unavailable_reason'] or 'node is marked accessible=false'}"
    snapshot = {"schema_version": collectors.SCHEMA_VERSION, "engine": f["engine"],
                "captured_at": collectors._now(), "parameters": {}, "objects": {}, "coverage": {},
                "errors": [reason]}
    if component == "parameters":
        snapshot["coverage"][collectors.PARAMETERS_SCOPE] = {"complete": False, "error": reason}
    else:
        _not_collected(snapshot, component)
        if f["engine"] == "oracle":
            scopes = [f"schema={s}" for s in f["options"].get("schemas") or []]
        else:
            scopes = [f"database={f['database']}"] if f["database"] else []
        for scope in scopes:
            snapshot["coverage"][scope] = {"complete": False, "error": reason}
    return snapshot


# ─────────────────────────────────────────────────────────────────────────────
# public API
# ─────────────────────────────────────────────────────────────────────────────
def probe_node(node, *, client_factory=None) -> dict:
    """Current identity/role of one node for primary candidate selection. Never guesses."""
    f = _fields(node)
    if not f["accessible"]:
        return {"identity": None, "role": "unknown",
                "limitations": [f"node_inaccessible: {f['unavailable_reason'] or 'accessible=false'}"]}
    component = "schema" if f["engine"] in SCHEMA_ENGINES and f["database"] and f["engine"] != "oracle" \
        else "parameters"
    try:
        _check_supported(f, component)
    except ScopedCaptureUnsupported as exc:
        return {"identity": None, "role": "unknown", "limitations": [exc.code]}
    target = _target(f, component)
    options = collectors.validate_options(f["engine"], target["options"])
    factory = client_factory or adapters.default_client_factory
    try:
        client = factory(f["engine"], target, options)
    except Exception as exc:  # noqa: BLE001
        return {"identity": None, "role": "unknown", "limitations": [f"connect: {adapters.classify(exc)}"]}
    try:
        return _probe(client, f, _session_database(f, component))
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass


def capture_component(node, component, *, require_primary=False, client_factory=None) -> dict:
    f = _fields(node)
    _check_supported(f, component)
    if not isinstance(require_primary, bool):
        raise CaptureConfigError("require_primary must be boolean")
    limitations: list[str] = []
    if component == "schema":
        limitations.append("schema: instance-level accounts/logins/roles/jobs are excluded; only the explicit "
                           "database/schema scopes are captured")
    if not f["accessible"]:
        if require_primary:
            raise ScopedCaptureRejected("node_inaccessible: primary role cannot be verified")
        snapshot = _unavailable_snapshot(f, component)
        engine.validate_snapshot(snapshot, f["engine"])
        return {"snapshot": snapshot, "identity": None, "role": "unknown",
                "limitations": limitations + [snapshot["errors"][0]]}

    target = _target(f, component)
    database = _session_database(f, component)
    observed: dict = {}

    def session_probe(client, phase):
        result = _probe(client, f, database)
        observed[phase] = result
        if result["identity"] is None:
            raise ScopedCaptureRejected(f"identity_unknown: {phase} capture")
        if require_primary and result["role"] != "primary":
            raise ScopedCaptureRejected(f"not_primary: role={result['role']} {phase} capture")
        if phase == "after":
            before = observed["before"]
            if result["identity"] != before["identity"]:
                raise ScopedCaptureRejected("identity_changed: server identity differs before/after capture")

    snapshot = collectors.capture_target(target, client_factory=client_factory, session_probe=session_probe)
    before, after = observed["before"], observed["after"]
    for note in before["limitations"] + after["limitations"]:
        if note not in limitations:
            limitations.append(note)
    if before["role"] != after["role"]:
        limitations.append(f"role changed during capture: {before['role']} -> {after['role']}")
    if component == "parameters":
        snapshot["parameters"], notes = _applied(f["engine"], snapshot["parameters"])
        limitations.extend(notes)
    else:
        _not_collected(snapshot, component)
    engine.validate_snapshot(snapshot, f["engine"])
    return {"snapshot": snapshot, "identity": after["identity"], "role": after["role"],
            "limitations": limitations}
