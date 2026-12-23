"""Per-engine exporter facts and the TLS proof model.

Images, ports, port names and label values are copied from what the deploy scripts already run,
so a manual target is scraped and queried exactly like a discovered one. Nothing here reads a
file or the network.

TLS proof: a declared ``mode`` is never treated as a guarantee. Only a mode this renderer puts
into the exporter's own argument/URI is ``rendered`` (we can prove what the exporter was told).
A mode that lives inside the operator's Secret or is enforced server-side is ``unproven`` until a
live verifier returns evidence; without that evidence the plan fails closed.
"""
from __future__ import annotations

from .errors import ManualTargetError, REASON_INVALID_INPUT, REASON_UNSUPPORTED_ENGINE

PROOF_RENDERED = "rendered_arg"
_PROOF_UNPROVEN_OPERATOR_STORE = "unproven_secret"   # proof-level label, not a credential
PROOF_SECRET = _PROOF_UNPROVEN_OPERATOR_STORE
PROOF_SERVER = "unproven_server"

# Probes never hit /metrics. A scrape of /metrics is what makes an exporter query the database,
# so probing it would add a second, hidden collection at probe cadence and silently defeat the
# configured scrape interval. None of these exporter images documents a cheap health endpoint we
# can rely on across versions, so ``liveness_path`` is empty everywhere and both probes are plain
# TCP connects to the metrics port: liveness proves the process holds the port, readiness proves
# it accepts a connection, and neither touches the database.
PROBE_POLICY = ("liveness and readiness are tcpSocket probes on the metrics port; no probe "
                "requests /metrics, so probing never provokes a database query and the "
                "configured scrape interval stays the only collection cadence")

# mode -> (encrypted, server_certificate_verified)
_MODE_EFFECT = {
    # PostgreSQL libpq sslmode
    "verify-full": (True, True),
    "verify-ca": (True, True),
    "require": (True, False),
    "prefer": (False, False),
    "allow": (False, False),
    "disable": (False, False),
    # MySQL client ssl-mode (declared inside the operator's .my.cnf)
    "VERIFY_IDENTITY": (True, True),
    "VERIFY_CA": (True, True),
    "REQUIRED": (True, False),
    "PREFERRED": (False, False),
    "DISABLED": (False, False),
    # Redis / Valkey
    "rediss-verify": (True, True),
    "rediss-skip-verify": (True, False),
    "plaintext": (False, False),
    # Oracle
    "tcps": (True, True),
    "tcp": (False, False),
    # SQL Server (awaragi exporter exposes no client TLS switch)
    "server-enforced": (True, False),
}

# Secret KEY NAMES and operator notes shown in the plan. None of these is a credential value.
_PW_KEY_NAME = "password"
_AUTH_KEY_NAME = "auth_token"
_AUTH_OMITTABLE = True
_MYSQL_KEY_NOTE = ("the operator's Secret must hold a complete [client] .my.cnf "
                   "(user/password/ssl-mode); this tool never reads or writes its value")
_POSTGRESQL_KEY_NOTE = ("DATA_SOURCE_USER / DATA_SOURCE_PASS are read from those Secret keys; "
                        "no credential value passes through this tool")
_SQLSERVER_KEY_NOTE = "USERNAME / PASSWORD are read from those Secret keys"
_ORACLE_KEY_NOTE = ("the exporter config references ${DB_USERNAME} and ${DB_PASSWORD} "
                    "from those Secret keys, so the console's flat form needs no extra "
                    "field; an explicit non-secret username in the registry entry "
                    "overrides the reference")
_REDIS_KEY_NOTE = ("REDIS_PASSWORD is read from that Secret key; omit the Secret only for "
                   "an instance with no AUTH, which must be acknowledged explicitly")
_VALKEY_KEY_NOTE = ("Map secret.keys.auth_token to password for a noauth Secret. "
                    "An empty value requires auth_mode=noauth in the same "
                    "pre-existing Secret; credential values never enter the console.")

ENGINES = {
    "mysql": {
        "engine": "mysql",
        "label": "MySQL (self-managed / EC2 / on-prem)",
        "app": "manual-mysql-exporter",
        "exporter_type": "mysql",
        "db_engine": "mysql",
        "image": "prom/mysqld-exporter:v0.16.0",
        "container": "mysqld-exporter",
        "port": 9104,
        "port_name": "metrics",
        "default_db_port": 3306,
        "liveness_path": "",
        "secret_keys": {"my_cnf": ".my.cnf"},
        "secret_key_note": _MYSQL_KEY_NOTE,
        "tls_proof": PROOF_SECRET,
        "tls_modes": ("VERIFY_IDENTITY", "VERIFY_CA", "REQUIRED", "PREFERRED", "DISABLED"),
        "tls_default": "VERIFY_IDENTITY",
        "database_field": False,
    },
    "postgresql": {
        "engine": "postgresql",
        "label": "PostgreSQL (self-managed / EC2 / on-prem)",
        "app": "manual-postgres-exporter",
        "exporter_type": "postgresql",
        "db_engine": "postgresql",
        "image": "prometheuscommunity/postgres-exporter:v0.16.0",
        "container": "postgres-exporter",
        "port": 9187,
        "port_name": "metrics",
        "default_db_port": 5432,
        "liveness_path": "",
        "secret_keys": {"username": "username", "password": _PW_KEY_NAME},
        "secret_key_note": _POSTGRESQL_KEY_NOTE,
        "tls_proof": PROOF_RENDERED,
        "tls_modes": ("verify-full", "verify-ca", "require", "prefer", "allow", "disable"),
        "tls_default": "verify-full",
        "database_field": True,
        "default_database": "postgres",
    },
    "sqlserver": {
        "engine": "sqlserver",
        "label": "SQL Server (self-managed / EC2 / on-prem)",
        "app": "manual-mssql-exporter",
        "exporter_type": "sqlserver",
        "db_engine": "sqlserver",
        "image": "awaragi/prometheus-mssql-exporter:v1.3.0",
        "container": "mssql-exporter",
        "port": 4000,
        "port_name": "metrics",
        "default_db_port": 1433,
        "liveness_path": "",
        "secret_keys": {"username": "username", "password": _PW_KEY_NAME},
        "secret_key_note": _SQLSERVER_KEY_NOTE,
        "tls_proof": PROOF_SERVER,
        "tls_modes": ("server-enforced",),
        "tls_default": "server-enforced",
        "database_field": True,
        "default_database": "master",
        "notes": ("awaragi/prometheus-mssql-exporter v1.3.0 exposes no client TLS switch, so this "
                  "tool cannot prove encryption; it must be enforced on the instance "
                  "(FORCE ENCRYPTION) and verified live.",
                  "The exporter supports no custom SQL, so sqlserver_rt_*/std_*/deep_* custom "
                  "metrics are not collected for manual targets."),
    },
    "oracle": {
        "engine": "oracle",
        "label": "Oracle (self-managed / EC2 / on-prem)",
        "app": "manual-oracle-exporter",
        "exporter_type": "oracle",
        "db_engine": "oracle",
        "image": "container-registry.oracle.com/database/observability-exporter:2.5.0",
        "container": "oracle-exporter",
        "port": 9161,
        "port_name": "metrics",
        "default_db_port": 1521,
        "liveness_path": "",
        "secret_keys": {"username": "username", "password": _PW_KEY_NAME},
        "secret_key_note": _ORACLE_KEY_NOTE,
        "tls_proof": PROOF_RENDERED,
        "tls_modes": ("tcps", "tcp"),
        "tls_default": "tcps",
        "database_field": False,
        "service_name_field": True,
        "default_service_name": "ORCL",
    },
    "redis": {
        "engine": "redis",
        "label": "Redis (self-managed / EC2 / on-prem)",
        "app": "manual-redis-exporter",
        "exporter_type": "redis",
        "db_engine": "redis",
        "image": "oliver006/redis_exporter:v1.62.0",
        "container": "redis-exporter",
        "port": 9121,
        "port_name": "metrics",
        "default_db_port": 6379,
        "liveness_path": "",
        "secret_keys": {"auth_token": _AUTH_KEY_NAME},
        "secret_key_note": _REDIS_KEY_NOTE,
        "tls_proof": PROOF_RENDERED,
        "tls_modes": ("rediss-verify", "rediss-skip-verify", "plaintext"),
        "tls_default": "rediss-verify",
        "database_field": False,
        "secret_optional": _AUTH_OMITTABLE,
    },
}

# redis_exporter drives Valkey unchanged; the engine label stays distinct so queries can tell them
# apart.
ENGINES["valkey"] = dict(ENGINES["redis"], engine="valkey", db_engine="valkey",
                         app="manual-valkey-exporter",
                         label="Valkey (self-managed / EC2 / on-prem)",
                         secret_key_note=_VALKEY_KEY_NOTE)

SUPPORTED = tuple(sorted(ENGINES))

# Engines deliberately refused, with the reason the operator needs to hear.
REFUSED = {
    "dynamodb": "DynamoDB has no self-managed form and no exporter to run against a host; it is "
                "collected through CloudWatch only.",
    "aurora-mysql": "Aurora is an AWS-managed engine; register it through config.yaml or "
                    "auto-discovery, not as a manual self-managed target.",
    "aurora-postgresql": "Aurora is an AWS-managed engine; register it through config.yaml or "
                         "auto-discovery, not as a manual self-managed target.",
    "mongodb": "no exporter, collector set, recording rule or dashboard exists for MongoDB in "
               "this platform.",
    "mariadb": "MariaDB is close to MySQL but its performance-schema collectors differ and are "
               "untested here; register it as 'mysql' only after that is validated.",
    "cassandra": "no exporter, collector set, recording rule or dashboard exists for Cassandra "
                 "in this platform.",
}

ALIASES = {"postgres": "postgresql", "pgsql": "postgresql", "mssql": "sqlserver",
           "sql-server": "sqlserver", "sqlserver-se": "sqlserver", "ora": "oracle"}


def normalize_engine(value) -> str:
    text = str(value or "").strip().lower()
    return ALIASES.get(text, text)


def spec(engine) -> dict:
    """Engine facts, or ValueError naming what is supported and why this one is refused."""
    name = normalize_engine(engine)
    if name in ENGINES:
        return dict(ENGINES[name])
    detail = REFUSED.get(name)
    if detail:
        raise ManualTargetError(REASON_UNSUPPORTED_ENGINE,
                                "engine %r is not supported for manual registration: %s"
                                % (name, detail))
    raise ManualTargetError(REASON_UNSUPPORTED_ENGINE,
                            "engine %r is not supported for manual registration (supported: %s)"
                            % (name, ", ".join(SUPPORTED)))


def mode_effect(mode: str) -> tuple:
    """(encrypted, server_certificate_verified) for a declared mode."""
    return _MODE_EFFECT.get(str(mode or ""), (False, False))


def tls_assessment(engine, mode) -> dict:
    """What we can honestly say about TLS before any live check.

    ``proven`` is True only when this renderer itself places the mode in the exporter's argument
    or URI. Otherwise the claim is the operator's, not ours, and ``live_verification_required``
    stays True.
    """
    engine_spec = spec(engine)
    mode = str(mode or engine_spec["tls_default"])
    if mode not in engine_spec["tls_modes"]:
        raise ManualTargetError(REASON_INVALID_INPUT,
                                "tls.mode %r is not valid for engine %r (allowed: %s)"
                                % (mode, engine_spec["engine"], ", ".join(engine_spec["tls_modes"])))
    encrypted, verified = mode_effect(mode)
    proof = engine_spec["tls_proof"]
    rendered = proof == PROOF_RENDERED
    return {
        "mode": mode,
        "enforced_by": {PROOF_RENDERED: "exporter_arg", PROOF_SECRET: "secret",
                        PROOF_SERVER: "server"}[proof],
        "proof": proof,
        "declared_encrypted": bool(encrypted),
        "declared_server_verified": bool(verified),
        # Proven only when we render it ourselves AND the mode actually verifies the certificate.
        "proven_encrypted": bool(encrypted) and rendered,
        "proven_server_verified": bool(verified) and rendered,
        "live_verification_required": not (bool(verified) and rendered),
        "detail": ("this renderer writes the mode into the exporter argument/URI"
                   if rendered else
                   "the mode lives in the operator's Secret or on the server; this tool cannot "
                   "read it and therefore makes no TLS guarantee"),
    }


# The console's flat registration form. Every supported engine must be registerable from exactly
# these fields, or the catalog has to say which extra field it needs - never imply more.
UI_FLAT_FIELDS = ("id", "engine", "host", "port", "database", "secret_name", "grade")


def ui_requirements(name: str) -> dict:
    """What the flat console form must send for this engine, and what it means."""
    spec = ENGINES[name]
    fields = ["id", "engine", "host", "secret_name"]
    meaning = {"secret_name": "name of a pre-existing Kubernetes Secret with keys %s"
                              % ", ".join(sorted(spec["secret_keys"]))}
    if spec.get("database_field"):
        meaning["database"] = "database name (default %s)" % spec.get("default_database")
    elif spec.get("service_name_field"):
        meaning["database"] = ("the flat 'database' field is read as the Oracle SERVICE NAME "
                               "(default %s)" % spec.get("default_service_name"))
    else:
        meaning["database"] = "not used by this engine; leave it empty"
    extra = []
    if spec.get("secret_optional"):
        meaning["secret_name"] += "; may be empty only with secret.absent_ack for an "\
                                  "instance with no AUTH"
    if spec["tls_proof"] != PROOF_RENDERED:
        extra.append("tls.insecure_ack is required because this exporter's transport cannot be "
                     "proven from the rendered manifest")
    return {"flat_fields": list(UI_FLAT_FIELDS), "required": fields, "field_meaning": meaning,
            "extra_requirements": extra,
            "registerable_from_flat_form": not extra,
            "advanced_only_fields": [] if not extra else ["tls.insecure_ack"]}


def catalog() -> dict:
    """Serializable engine catalog for the console."""
    engines = []
    for name in SUPPORTED:
        item = dict(ENGINES[name])
        item["supported"] = True
        item["ui"] = ui_requirements(name)
        item["tls_assessment_by_mode"] = dict(
            (mode, tls_assessment(name, mode)) for mode in item["tls_modes"])
        engines.append(item)
    return {"supported": engines,
            "refused": [{"engine": name, "supported": False, "reason": reason}
                        for name, reason in sorted(REFUSED.items())],
            "aliases": dict(ALIASES)}
