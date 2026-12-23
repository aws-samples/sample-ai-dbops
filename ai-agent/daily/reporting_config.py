"""Persisted configuration for the grouped daily parameter/schema report (daily-reporting.yaml).

Pure and self-contained: standard library only, no relative imports, no file or network access in
``validate``. The console loads this file by path, so it must not import ``daily``.
Error messages name the offending field but never echo the submitted value, because a value
typed into the wrong field can be a credential.
"""
import copy
import json
import re
from datetime import time as _time

VERSION = 1
CONFIG_FILENAME = "daily-reporting.yaml"
ENGINES = ("mysql", "postgresql", "sqlserver", "oracle", "valkey", "dynamodb")
SCHEMA_ENGINES = ("mysql", "postgresql", "sqlserver", "oracle")
DEPLOYMENTS = ("standalone", "self_managed", "aurora", "rds_sqlserver")
DEPLOYMENT_ENGINES = {"aurora": ("mysql", "postgresql"), "rds_sqlserver": ("sqlserver",)}
MODES = ("standalone", "primary_only")
MODE_REPLICATION = {"standalone": "none", "primary_only": "physical"}
SQL_ENGINES = SCHEMA_ENGINES
# Parameters are collected only where the scoped collector reads real applied values: DynamoDB has
# no server parameters and the ElastiCache control-plane source does not see the running config.
PARAMETER_ENGINES = ("mysql", "postgresql", "sqlserver", "oracle", "valkey")
SECRETLESS_ENGINES = ("dynamodb",)
ENDPOINTLESS_ENGINES = ("dynamodb",)
DEFAULT_UI_ENGINE = "mysql"
# Mirrors daily.runtime.MAX_SNAPSHOT_BYTES (cross-checked by tests): a larger capture would be
# collected and then refused by the snapshot store every day.
MAX_SNAPSHOT_BYTES = 64 * 1024 * 1024

MAX_NODES, MAX_GROUPS, MAX_RECIPIENT_GROUPS = 200, 200, 50
MAX_EMAILS, MAX_TARGETS, MAX_OPTIONS_BYTES = 100, 400, 8192

ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
NAME_RE = re.compile(r"[^\x00-\x1f\x7f]{1,128}")
REGION_RE = re.compile(r"[a-z]{2}(?:-[a-z]+)+-\d{1,2}")
HOST_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._:-]{0,252})")
DATABASE_RE = re.compile(r"[A-Za-z0-9_$#.-]{1,128}")
# The login name is not a secret: the installer keeps it in config.yaml next to a plain-text password
# Secret, and such a Secret cannot carry it.
USERNAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_$#.@-]{0,127}")
SECRET_ID_RE = re.compile(
    r"arn:aws[a-z-]*:secretsmanager:[a-z0-9-]+:\d{12}:secret:[A-Za-z0-9/_+=.@-]{1,512}|[A-Za-z0-9/_+=.@-]{1,512}")
HHMM_RE = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
TZ_RE = re.compile(r"[A-Za-z][A-Za-z0-9_+-]*(?:/[A-Za-z0-9_+-]+){0,2}")
BUCKET_RE = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
PREFIX_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9/_.-]{0,255}")
KMS_KEY_RE = re.compile(r"arn:aws[a-z-]*:kms:[a-z0-9-]+:\d{12}:(?:key/[A-Za-z0-9-]+|alias/[A-Za-z0-9/_-]+)")
TOPIC_RE = re.compile(r"arn:aws[a-z-]*:sns:[a-z0-9-]+:\d{12}:[A-Za-z0-9_-]{1,256}(?:\.fifo)?")
EMAIL_RE = re.compile(
    r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+")
OPTION_KEY_RE = re.compile(r"[A-Za-z0-9_]{1,64}")
OPTION_IDENTIFIER_RE = re.compile(r"[A-Za-z0-9_$#. -]{1,128}")
OPTION_TEXT_RE = re.compile(r"[^\x00-\x1f\x7f]{1,512}")
# Mirrors the collector option allowlist (daily.collectors._OPTION_SPEC, cross-checked by tests) so a
# bad option fails at save time rather than at the scheduled minute. name: (type, min, max, engines)
_ALL, _SQL = ENGINES, ("mysql", "postgresql", "sqlserver", "oracle")
OPTION_SPEC = {
    "databases": (list, None, None, ("mysql", "postgresql", "sqlserver")),
    "schemas": (list, None, None, ("postgresql", "sqlserver", "oracle")),
    "tables": (list, None, None, _SQL),
    "max_databases": (int, 1, 500, _SQL),
    "max_objects_per_scope": (int, 1, 200000, _ALL),
    "max_rows_per_query": (int, 1, 500000, _ALL),
    "max_bytes": (int, 10_000, 200_000_000, _ALL),
    "max_definition_chars": (int, 64, 100_000, _SQL),
    "include_masked_definitions": (bool, None, None, _SQL),
    "include_routine_source": (bool, None, None, _SQL),
    "tls_required": (bool, None, None, _ALL),
    "timeout_seconds": (int, 1, 600, _ALL),
    "tls_ca_bundle": (str, None, None, _ALL),
    "odbc_driver": (str, None, None, ("sqlserver",)),
    "service_name": (str, None, None, ("oracle",)),
    "wallet_location": (str, None, None, ("oracle",)),
    "parameters_database": (str, None, None, ("postgresql", "sqlserver")),
    "valkey_source": (str, None, None, ("valkey",)),
    "elasticache_cluster_id": (str, None, None, ("valkey",)),
    "elasticache_replication_group_id": (str, None, None, ("valkey",)),
    "dynamodb_include_tags": (bool, None, None, ("dynamodb",)),
    "dynamodb_include_continuous_backups": (bool, None, None, ("dynamodb",)),
    "dynamodb_max_tables": (int, 1, 2500, ("dynamodb",)),
}
VALKEY_SOURCES = ("redis_protocol", "elasticache")
# Options that change what a schema capture contains: members of one primary_only group must agree,
# otherwise a failover alone would look like a schema change.
SCHEMA_SHAPING_OPTIONS = ("schemas", "tables", "max_objects_per_scope", "max_definition_chars",
                          "include_masked_definitions", "include_routine_source")
TARGET_RE = re.compile(r"(node|schema):([A-Za-z0-9][A-Za-z0-9_.-]{0,63})")
SENSITIVE_KEY_RE = re.compile(
    r"(?i)pass(word|wd)?|secret(?!_id$)|credential|token|private[_-]?key|api[_-]?key|access[_-]?key|\bpwd\b")

TOP_KEYS = ("version", "enabled", "timezone", "collection_time", "report_time", "storage",
            "nodes", "schema_groups", "recipient_groups")
STORAGE_KEYS = ("bucket", "prefix", "kms_key_arn", "retention_days")
NODE_KEYS = ("id", "name", "engine", "region", "endpoint", "secret_id", "username", "database", "options",
             "parameters_enabled", "accessible", "unavailable_reason", "deployment")
GROUP_KEYS = ("id", "name", "engine", "database", "node_ids", "enabled", "mode", "replication")
RECIPIENT_KEYS = ("id", "name", "enabled", "topic_arn", "emails", "target_ids")


def default_document():
    return {"version": VERSION, "enabled": False, "timezone": "Asia/Seoul",
            "collection_time": "03:00", "report_time": "04:00",
            "storage": {"bucket": "", "prefix": "", "kms_key_arn": "", "retention_days": 30},
            "nodes": [], "schema_groups": [], "recipient_groups": []}


_BLANK_REF = ""      # 빈 참조 (아직 고르지 않은 시크릿 이름 · ARN 자리)


def new_node_template():
    return {"id": "", "name": "", "engine": DEFAULT_UI_ENGINE, "region": "",
            "endpoint": {"host": "", "port": 3306}, "secret_id": _BLANK_REF, "username": "", "database": "", "options": {},
            "parameters_enabled": True, "accessible": True, "unavailable_reason": "",
            "deployment": "self_managed"}


def new_schema_group_template():
    return {"id": "", "name": "", "engine": DEFAULT_UI_ENGINE, "database": "", "node_ids": [],
            "enabled": True, "mode": "primary_only", "replication": "physical"}


def new_recipient_group_template():
    return {"id": "", "name": "", "enabled": True, "topic_arn": "", "emails": [], "target_ids": []}


def capabilities():
    return {"engines": list(ENGINES), "parameter_engines": list(PARAMETER_ENGINES),
            "schema_group_engines": list(SCHEMA_ENGINES), "deployments": list(DEPLOYMENTS),
            "deployment_engines": {key: list(value) for key, value in DEPLOYMENT_ENGINES.items()},
            "schema_group_modes": list(MODES), "mode_replication": dict(MODE_REPLICATION),
            "default_ui_engine": DEFAULT_UI_ENGINE, "live_supported": False,
            "unsupported": [
                {"capability": "schema_group", "engines": ["valkey", "dynamodb"],
                 "reason": "no SQL schema catalog"},
                {"capability": "parameters", "engines": ["dynamodb"],
                 "reason": "no server parameters to collect"},
                {"capability": "parameters", "value": "valkey_source=elasticache",
                 "reason": "the control plane does not report the running configuration"},
                {"capability": "replication", "value": "logical",
                 "reason": "logically replicated databases are not the same schema history"},
                {"capability": "sns_topic", "value": "fifo", "reason": "email requires a standard SNS topic"}],
            "notes": [
                "Saving recipients stores the desired e-mail list only; it does not subscribe anyone.",
                "Each recipient group needs its own SNS topic: every confirmed subscriber of a topic "
                "receives every message published to it.",
                "Standard SNS is at-least-once; a duplicate e-mail is possible and an unknown publish "
                "outcome is reported as uncertain, never retried automatically."]}


class ConfigError(ValueError):
    """Rejected configuration. The message never contains a submitted value."""


def _fail(message):
    raise ConfigError(message)


def _mapping(value, keys, where):
    if not isinstance(value, dict):
        _fail(f"{where} must be a mapping")
    unknown = [key for key in value if key not in keys]
    if unknown:
        if any(isinstance(key, str) and SENSITIVE_KEY_RE.search(key) for key in unknown):
            _fail(f"{where}: credential-like fields are not accepted; store a secret_id reference only")
        _fail(f"{where}: {len(unknown)} unknown field(s); allowed fields are {list(keys)}")
    return value


def _bool(value, where):
    if not isinstance(value, bool):
        _fail(f"{where} must be true or false")
    return value


def _int(value, where, low, high):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        _fail(f"{where} must be an integer in [{low}, {high}]")
    return value


def _str(value, where, pattern=None, allow_empty=False):
    if not isinstance(value, str):
        _fail(f"{where} must be a string")
    value = value.strip()
    if not value:
        if allow_empty:
            return ""
        _fail(f"{where} is required")
    if pattern is not None and not pattern.fullmatch(value):
        _fail(f"{where} has an invalid format")
    return value


def _hhmm(value, where):
    value = _str(value, where, HHMM_RE)
    hour, minute = value.split(":")
    return value, _time(int(hour), int(minute))


def _timezone(value):
    value = _str(value, "timezone", TZ_RE)
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(value)
    except Exception:
        _fail("timezone must be a known IANA name")
    return value


def _options(value, where, engine):
    if value is None:
        return {}
    if not isinstance(value, dict):
        _fail(f"{where}.options must be a mapping")
    out = {}
    for key, item in value.items():
        if not isinstance(key, str) or key not in OPTION_SPEC:
            if isinstance(key, str) and SENSITIVE_KEY_RE.search(key):
                _fail(f"{where}.options: credential-like options are not accepted; use secret_id")
            _fail(f"{where}.options has an unsupported option; allowed: {sorted(OPTION_SPEC)}")
        kind, low, high, engines = OPTION_SPEC[key]
        path = f"{where}.options.{key}"
        if engine not in engines:
            _fail(f"{path} does not apply to engine {engine}")
        if item is None:
            continue
        if kind is bool:
            item = _bool(item, path)
        elif kind is int:
            item = _int(item, path, low, high)
        elif kind is str:
            item = _str(item, path, OPTION_TEXT_RE)
        else:
            if not isinstance(item, list) or len(item) > 500:
                _fail(f"{path} must be a list of at most 500 identifiers")
            item = [_str(entry, path, OPTION_IDENTIFIER_RE) for entry in item]
            if len(set(item)) != len(item):
                _fail(f"{path} has duplicates")
        out[key] = item
    if out.get("max_bytes") is not None and out["max_bytes"] > MAX_SNAPSHOT_BYTES:
        _fail(f"{where}.options.max_bytes exceeds the snapshot store limit {MAX_SNAPSHOT_BYTES}")
    if out.get("valkey_source") is not None and out["valkey_source"] not in VALKEY_SOURCES:
        _fail(f"{where}.options.valkey_source must be one of {list(VALKEY_SOURCES)}")
    if len(json.dumps(out, sort_keys=True)) > MAX_OPTIONS_BYTES:
        _fail(f"{where}.options exceeds {MAX_OPTIONS_BYTES} bytes")
    return out


def _unique_id(value, where, seen):
    value = _str(value, where, ID_RE)
    if value.lower() in seen:
        _fail(f"{where} duplicates another id (ids are case-insensitive)")
    seen.add(value.lower())
    return value


def _storage(raw, enabled):
    _mapping(raw, STORAGE_KEYS, "storage")
    out = {}
    for key, pattern in (("bucket", BUCKET_RE), ("prefix", PREFIX_RE), ("kms_key_arn", KMS_KEY_RE)):
        value = _str(raw.get(key, ""), f"storage.{key}", pattern, allow_empty=True)
        if enabled and not value:
            _fail(f"storage.{key} is required when daily reporting is enabled")
        out[key] = value
    if out["prefix"] and (out["prefix"].endswith("/") or "//" in out["prefix"] or ".." in out["prefix"]):
        _fail("storage.prefix has an invalid format")
    out["retention_days"] = _int(raw.get("retention_days", 30), "storage.retention_days", 1, 3650)
    return out


def _node(raw, index, seen):
    where = f"nodes[{index}]"
    _mapping(raw, NODE_KEYS, where)
    node = dict(new_node_template(), **raw)
    out = {"id": _unique_id(node["id"], f"{where}.id", seen)}
    where = f"nodes[{out['id']}]"
    out["name"] = _str(node["name"], f"{where}.name", NAME_RE)
    if node["engine"] not in ENGINES:
        _fail(f"{where}.engine must be one of {list(ENGINES)}")
    engine = out["engine"] = node["engine"]
    out["region"] = _str(node["region"], f"{where}.region", REGION_RE)
    out["accessible"] = _bool(node["accessible"], f"{where}.accessible")
    reason = node["unavailable_reason"]
    if not isinstance(reason, str) or len(reason) > 500 or re.search(r"[\x00-\x08\x0b-\x1f\x7f]", reason):
        _fail(f"{where}.unavailable_reason must be text up to 500 characters")
    reason = reason.strip()
    if out["accessible"] and reason:
        _fail(f"{where}.unavailable_reason must be empty while accessible is true")
    if not out["accessible"] and not reason:
        _fail(f"{where}.unavailable_reason is required when accessible is false")
    out["unavailable_reason"] = reason
    # An inaccessible node (for example an RDS SQL Server standby) is recorded honestly without
    # inventing an endpoint or secret for it; anything that is filled in is still format-checked.
    connectable = out["accessible"]
    endpoint = _mapping(node["endpoint"], ("host", "port"), f"{where}.endpoint")
    host = _str(endpoint.get("host", ""), f"{where}.endpoint.host", HOST_RE, allow_empty=True)
    port = endpoint.get("port")
    if host or (connectable and engine not in ENDPOINTLESS_ENGINES):
        if not host:
            _fail(f"{where}.endpoint.host is required for engine {engine}")
        port = _int(port, f"{where}.endpoint.port", 1, 65535)
    elif port not in (None, 0, ""):
        _int(port, f"{where}.endpoint.port", 1, 65535)
    else:
        port = None
    out["endpoint"] = {"host": host, "port": port}
    options = _options(node["options"], where, engine)
    secret = _str(node["secret_id"], f"{where}.secret_id", SECRET_ID_RE, allow_empty=True)
    elasticache = engine == "valkey" and options.get("valkey_source") == "elasticache"
    if connectable and not secret and not (engine in SECRETLESS_ENGINES or elasticache):
        _fail(f"{where}.secret_id is required for engine {engine} (a Secrets Manager reference, never a password)")
    out["secret_id"] = secret
    username = _str(node["username"], f"{where}.username", USERNAME_RE, allow_empty=True)
    if username:
        out["username"] = username
    out["database"] = _str(node["database"], f"{where}.database", DATABASE_RE,
                           allow_empty=engine not in SQL_ENGINES)
    if "databases" in options and options["databases"] != [out["database"]]:
        _fail(f"{where}.options.databases must be absent or exactly [database]; one node record "
              "never widens the collected database set")
    if "parameters_database" in options and options["parameters_database"] != out["database"]:
        _fail(f"{where}.options.parameters_database must be absent or equal to database")
    out["options"] = options
    out["parameters_enabled"] = _bool(node["parameters_enabled"], f"{where}.parameters_enabled")
    if out["parameters_enabled"] and (engine not in PARAMETER_ENGINES or elasticache):
        _fail(f"{where}: parameter collection is unsupported for this engine/source; set parameters_enabled false")
    if node["deployment"] not in DEPLOYMENTS:
        _fail(f"{where}.deployment must be one of {list(DEPLOYMENTS)}")
    allowed = DEPLOYMENT_ENGINES.get(node["deployment"])
    if allowed and engine not in allowed:
        _fail(f"{where}.deployment {node['deployment']} only applies to {list(allowed)}")
    out["deployment"] = node["deployment"]
    return out


def _group(raw, index, seen, nodes, memberships):
    where = f"schema_groups[{index}]"
    _mapping(raw, GROUP_KEYS, where)
    group = dict(new_schema_group_template(), **raw)
    out = {"id": _unique_id(group["id"], f"{where}.id", seen)}
    where = f"schema_groups[{out['id']}]"
    out["name"] = _str(group["name"], f"{where}.name", NAME_RE)
    if group["engine"] not in ENGINES:
        _fail(f"{where}.engine must be one of {list(ENGINES)}")
    if group["engine"] not in SCHEMA_ENGINES:
        _fail(f"{where}: schema groups are unsupported for engine {group['engine']} (parameters only)")
    out["engine"] = group["engine"]
    out["database"] = _str(group["database"], f"{where}.database", DATABASE_RE)
    out["enabled"] = _bool(group["enabled"], f"{where}.enabled")
    if group["mode"] not in MODES:
        _fail(f"{where}.mode must be one of {list(MODES)}")
    out["mode"] = group["mode"]
    if group["replication"] == "logical":
        _fail(f"{where}: logical replication is not the same schema history; use one standalone group per node")
    if group["replication"] != MODE_REPLICATION[out["mode"]]:
        _fail(f"{where}.replication must be '{MODE_REPLICATION[out['mode']]}' for mode {out['mode']}")
    out["replication"] = group["replication"]
    node_ids = group["node_ids"]
    if not isinstance(node_ids, list) or not node_ids or not all(isinstance(x, str) for x in node_ids):
        _fail(f"{where}.node_ids must list at least one node id")
    if len(set(node_ids)) != len(node_ids):
        _fail(f"{where}.node_ids has duplicates")
    if out["mode"] == "standalone" and len(node_ids) != 1:
        _fail(f"{where}: standalone mode requires exactly one node")
    for node_id in node_ids:
        node = nodes.get(node_id)
        if node is None:
            _fail(f"{where}.node_ids references an unknown node")
        if node["engine"] != out["engine"]:
            _fail(f"{where}: node {node_id} engine does not match the group engine")
        if node["database"] != out["database"]:
            _fail(f"{where}: node {node_id} database must equal the group database")
        if out["mode"] == "primary_only" and node["deployment"] == "standalone":
            _fail(f"{where}: node {node_id} is a standalone deployment; use mode standalone")
        key = (node_id, out["database"].lower())
        if key in memberships:
            _fail(f"{where}: node {node_id} already belongs to schema group {memberships[key]} for this database")
        memberships[key] = out["id"]
    if out["enabled"] and not any(nodes[node_id]["accessible"] for node_id in node_ids):
        _fail(f"{where}: an enabled group needs at least one accessible node")
    if out["mode"] == "primary_only":
        shapes = {json.dumps({key: nodes[node_id]["options"].get(key) for key in SCHEMA_SHAPING_OPTIONS},
                             sort_keys=True) for node_id in node_ids}
        if len(shapes) > 1:
            _fail(f"{where}: member nodes must use identical schema options {list(SCHEMA_SHAPING_OPTIONS)}; "
                  "otherwise a failover would be reported as a schema change")
    if out["engine"] == "oracle" and not all(nodes[node_id]["options"].get("schemas") for node_id in node_ids):
        _fail(f"{where}: oracle schema groups need explicit options.schemas on every member node "
              "(database is the Oracle database; schemas selects what is collected)")
    out["node_ids"] = list(node_ids)
    return out


def _recipient(raw, index, seen, topics, nodes, groups):
    where = f"recipient_groups[{index}]"
    _mapping(raw, RECIPIENT_KEYS, where)
    item = dict(new_recipient_group_template(), **raw)
    out = {"id": _unique_id(item["id"], f"{where}.id", seen)}
    where = f"recipient_groups[{out['id']}]"
    out["name"] = _str(item["name"], f"{where}.name", NAME_RE)
    out["enabled"] = _bool(item["enabled"], f"{where}.enabled")
    topic = _str(item["topic_arn"], f"{where}.topic_arn", TOPIC_RE, allow_empty=True)
    if topic.endswith(".fifo"):
        _fail(f"{where}.topic_arn must be a standard SNS topic (FIFO topics cannot deliver e-mail)")
    if topic:
        if topic in topics:
            _fail(f"{where}.topic_arn is already used by recipient group {topics[topic]}; "
                  "every subscriber of a topic receives every message, so groups cannot share one")
        topics[topic] = out["id"]
    out["topic_arn"] = topic
    emails = item["emails"]
    if (not isinstance(emails, list) or len(emails) > MAX_EMAILS
            or not all(isinstance(x, str) for x in emails)):
        _fail(f"{where}.emails must be a list of at most {MAX_EMAILS} addresses")
    normalized, lowered = [], set()
    for position, email in enumerate(emails):
        email = _str(email, f"{where}.emails[{position}]", EMAIL_RE)
        if len(email) > 254:
            _fail(f"{where}.emails[{position}] is too long")
        if email.lower() in lowered:
            _fail(f"{where}.emails[{position}] duplicates another address")
        lowered.add(email.lower())
        normalized.append(email)
    out["emails"] = normalized
    targets = item["target_ids"]
    if (not isinstance(targets, list) or len(targets) > MAX_TARGETS
            or not all(isinstance(x, str) for x in targets)):
        _fail(f"{where}.target_ids must be a list of at most {MAX_TARGETS} references")
    if len(set(targets)) != len(targets):
        _fail(f"{where}.target_ids has duplicates")
    for position, target in enumerate(targets):
        match = TARGET_RE.fullmatch(target) if isinstance(target, str) else None
        if not match:
            _fail(f"{where}.target_ids[{position}] must be node:<id> or schema:<id>")
        kind, ref = match.groups()
        if kind == "node":
            if ref not in nodes:
                _fail(f"{where}.target_ids[{position}] references an unknown node")
            if out["enabled"] and not nodes[ref]["parameters_enabled"]:
                _fail(f"{where}.target_ids[{position}]: node {ref} has parameters_enabled false, "
                      "so this target would never report anything")
        else:
            if ref not in groups:
                _fail(f"{where}.target_ids[{position}] references an unknown schema group")
            if out["enabled"] and not groups[ref]["enabled"]:
                _fail(f"{where}.target_ids[{position}]: schema group {ref} is disabled, "
                      "so this target would never report anything")
    out["target_ids"] = list(targets)
    if out["enabled"]:
        if not topic:
            _fail(f"{where}.topic_arn is required for an enabled recipient group")
        if not normalized:
            _fail(f"{where}.emails needs at least one address for an enabled recipient group")
        if not targets:
            _fail(f"{where}.target_ids needs at least one target; there is no implicit broadcast")
    return out


def _list(document, key, limit):
    value = document.get(key, [])
    if not isinstance(value, list) or len(value) > limit:
        _fail(f"{key} must be a list of at most {limit} entries")
    return value


def validate(document):
    """Return the normalized document or raise ConfigError (a ValueError). Idempotent."""
    if document is None:
        _fail("configuration document is empty")
    document = copy.deepcopy(document)
    _mapping(document, TOP_KEYS, "config")
    if isinstance(document.get("version"), bool) or document.get("version") != VERSION:
        _fail(f"version must be {VERSION}")
    merged = dict(default_document(), **document)
    enabled = _bool(merged["enabled"], "enabled")
    out = {"version": VERSION, "enabled": enabled, "timezone": _timezone(merged["timezone"])}
    out["collection_time"], collect_at = _hhmm(merged["collection_time"], "collection_time")
    out["report_time"], report_at = _hhmm(merged["report_time"], "report_time")
    if report_at <= collect_at:
        _fail("report_time must be later than collection_time on the same local day; "
              "it is the collection deadline")
    out["storage"] = _storage(merged["storage"], enabled)
    seen_nodes, seen_groups, seen_recipients = set(), set(), set()
    out["nodes"] = [_node(raw, i, seen_nodes) for i, raw in enumerate(_list(merged, "nodes", MAX_NODES))]
    nodes = {node["id"]: node for node in out["nodes"]}
    memberships = {}
    out["schema_groups"] = [_group(raw, i, seen_groups, nodes, memberships)
                            for i, raw in enumerate(_list(merged, "schema_groups", MAX_GROUPS))]
    groups = {group["id"]: group for group in out["schema_groups"]}
    topics = {}
    out["recipient_groups"] = [_recipient(raw, i, seen_recipients, topics, nodes, groups)
                               for i, raw in enumerate(_list(merged, "recipient_groups", MAX_RECIPIENT_GROUPS))]
    if enabled:
        _readiness(out)
    return out


def collected_targets(cfg):
    """Targets with something to collect: node:<id> (parameters) and schema:<id> (enabled groups)."""
    return ([f"node:{node['id']}" for node in cfg["nodes"] if node["parameters_enabled"]]
            + [f"schema:{group['id']}" for group in cfg["schema_groups"] if group["enabled"]])


def _readiness(cfg):
    targets = collected_targets(cfg)
    if not targets:
        _fail("enabled daily reporting needs at least one node with parameters_enabled or an enabled schema group")
    active = [group for group in cfg["recipient_groups"] if group["enabled"]]
    if not active:
        _fail("enabled daily reporting needs at least one enabled recipient group")
    regions = sorted({group["topic_arn"].split(":")[3] for group in active})
    if len(regions) > 1:
        _fail(f"enabled recipient topics span {len(regions)} regions; one runner publishes through one SNS "
              "region, so every enabled recipient group must use a topic in the same region")
    covered = {target for group in active for target in group["target_ids"]}
    uncovered = [target for target in targets if target not in covered]
    if uncovered:
        _fail(f"enabled daily reporting: targets without an enabled recipient group {uncovered[:20]}")


def summary(cfg):
    return {"valid": True, "enabled": cfg["enabled"], "timezone": cfg["timezone"],
            "collection_time": cfg["collection_time"], "report_time": cfg["report_time"],
            "nodes": len(cfg["nodes"]), "schema_groups": len(cfg["schema_groups"]),
            "recipient_groups": len(cfg["recipient_groups"]),
            "collected_targets": collected_targets(cfg),
            "topics": sorted(group["topic_arn"] for group in cfg["recipient_groups"]
                             if group["enabled"] and group["topic_arn"])}


MAX_FILE_BYTES = 1024 * 1024


def parse_yaml(text):
    """Safe YAML with duplicate keys rejected; the console applies the same rule."""
    import yaml

    class _Loader(yaml.SafeLoader):
        pass

    def _mapping_no_duplicates(loader, node, deep=False):
        keys = set()
        for key_node, _ in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if key in keys:
                raise ConfigError("configuration has a duplicate key")
            keys.add(key)
        return loader.construct_mapping(node, deep=deep)

    _Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping_no_duplicates)
    if len(text.encode("utf-8")) > MAX_FILE_BYTES:
        _fail(f"configuration exceeds {MAX_FILE_BYTES} bytes")
    try:
        # yaml.load(text, Loader=_Loader) 와 같은 절차. _Loader 는 SafeLoader 파생이다
        loader = _Loader(text)
        try:
            return loader.get_single_data()
        finally:
            loader.dispose()
    except yaml.YAMLError:
        _fail("configuration is not valid YAML")


def load(path):
    """Read and validate a YAML file. File access lives here, never in ``validate``."""
    from pathlib import Path
    path = Path(path)
    if path.is_dir():
        path = path / CONFIG_FILENAME
    if not path.is_file():
        _fail(f"missing daily reporting configuration file {path.name}")
    return validate(parse_yaml(path.read_text(encoding="utf-8")))
