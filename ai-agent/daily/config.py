"""Fail-closed daily configuration. Targets, local times, storage and topic are always explicit.

Nothing here touches the network: ``validate`` must stay usable in an offline deploy gate.
Examples in ai-daily.yaml are never implicit production defaults, and no value is inherited
from a collection grade (gold/silver/bronze) or from the Tier 1 trigger configuration.
"""
from pathlib import Path
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import yaml

CONFIG_FILENAME = "ai-daily.yaml"
ENGINES = ("mysql", "postgresql", "sqlserver", "oracle", "valkey", "dynamodb")
SECRET_OPTIONAL_ENGINES = ("dynamodb",)
SERVER_ID_RE = re.compile(r"[A-Za-z0-9_.:/-]{1,256}")
IDENTIFIER_RE = re.compile(r"[A-Za-z0-9_.:-]{1,255}")
REGION_RE = re.compile(r"[a-z0-9-]{1,32}")
RUN_AT_RE = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
OPTION_KEY_RE = re.compile(r"[A-Za-z0-9_]{1,64}")
SNS_ARN_RE = re.compile(r"arn:aws[a-z-]*:sns:[a-z0-9-]+:\d{12}:[A-Za-z0-9_-]{1,256}")
KMS_KEY_RE = re.compile(r"arn:aws[a-z-]*:kms:[a-z0-9-]+:\d{12}:(?:key/[A-Za-z0-9-]+|alias/[A-Za-z0-9/_-]+)")
BUCKET_RE = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
PREFIX_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9/_.-]{0,255}")

# Reader-side redaction defaults. Collectors must not emit secrets at all; this is the
# second barrier applied when a value is about to leave the process in a notification.
DEFAULT_SENSITIVE_PATTERNS = (
    r"(?i)pass(word|wd)?", r"(?i)secret", r"(?i)credential", r"(?i)token",
    r"(?i)private[_-]?key", r"(?i)auth(entication)?[_-]?(string|hash|plugin)",
    r"(?i)ssl[_-]?(key|cert)", r"(?i)keyring", r"(?i)apikey", r"(?i)api[_-]?key",
)


class ConfigError(ValueError):
    """Configuration is rejected rather than partially applied."""


def fields(obj, allowed, required=(), where="config"):
    if not isinstance(obj, dict):
        raise ConfigError(f"{where} must be a mapping")
    unknown = sorted(set(obj) - set(allowed))
    missing = sorted(set(required) - set(obj))
    if unknown or missing:
        raise ConfigError(f"{where}: unknown fields {unknown}; missing required {missing}")


def positive(value, name, minimum=1, maximum=None):
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum or (maximum is not None and value > maximum):
        raise ConfigError(f"Invalid {name}: {value!r} (expected int in [{minimum},{maximum}])")


def text(value, pattern, name):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ConfigError(f"Invalid {name}: {value!r}")
    return value


def boolean(value, name):
    if not isinstance(value, bool):
        raise ConfigError(f"{name} must be a boolean, got {value!r}")
    return value


def zone(name, where):
    if not isinstance(name, str) or not name.strip():
        raise ConfigError(f"{where}: timezone must be an IANA name, got {name!r}")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(f"{where}: unknown IANA timezone {name!r}") from exc


def _patterns(values, where):
    if not isinstance(values, list) or any(not isinstance(v, str) or not v for v in values):
        raise ConfigError(f"{where} must be a list of non-empty regex strings")
    compiled = []
    for value in values:
        try:
            compiled.append(re.compile(value))
        except re.error as exc:
            raise ConfigError(f"{where}: invalid regex {value!r}: {exc}") from exc
    return compiled


def _options(value, where):
    """Opaque to this module by contract; bounded and JSON-safe so it can be journalled."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{where}.options must be a mapping")
    for key, item in value.items():
        text(key, OPTION_KEY_RE, f"{where}.options key")
        if isinstance(item, (str, int, float, bool)) or item is None or isinstance(item, (list, dict)):
            continue
        raise ConfigError(f"{where}.options.{key} must be a JSON value")
    if len(yaml.safe_dump(value)) > 8192:
        raise ConfigError(f"{where}.options exceeds 8 KiB; collectors validate its semantics, not its size")
    return value


def _endpoint(value, where):
    if value is None:
        return None
    fields(value, {"host", "port"}, {"host", "port"}, f"{where}.endpoint")
    if not isinstance(value["host"], str) or not value["host"].strip():
        raise ConfigError(f"{where}.endpoint.host must be a non-empty string")
    positive(value["port"], f"{where}.endpoint.port", 1, 65535)
    return {"host": value["host"], "port": value["port"]}


def _storage(cfg, needed):
    storage = cfg.setdefault("storage", {})
    fields(storage, {"bucket", "prefix", "kms_key_arn", "retention_days", "max_deletes_per_run"}, where="storage")
    storage.setdefault("retention_days", 30)
    storage.setdefault("max_deletes_per_run", 50)
    positive(storage["retention_days"], "storage.retention_days", 1, 3650)
    positive(storage["max_deletes_per_run"], "storage.max_deletes_per_run", 1, 1000)
    for key, pattern in (("bucket", BUCKET_RE), ("prefix", PREFIX_RE), ("kms_key_arn", KMS_KEY_RE)):
        value = storage.get(key)
        if needed:
            # Encrypted snapshots require an explicitly named bucket/prefix/CMK. No account default key.
            text(value, pattern, f"storage.{key}")
        elif value not in (None, ""):
            text(value, pattern, f"storage.{key}")
        else:
            storage[key] = None
    return storage


def _notifications(cfg, needed):
    notifications = cfg.setdefault("notifications", {})
    fields(notifications, {"topic_arn"}, where="notifications")
    arn = notifications.get("topic_arn")
    if needed:
        text(arn, SNS_ARN_RE, "notifications.topic_arn")
    elif arn not in (None, ""):
        text(arn, SNS_ARN_RE, "notifications.topic_arn")
    else:
        notifications["topic_arn"] = None
    return notifications


def _redaction(cfg):
    redaction = cfg.setdefault("redaction", {})
    fields(redaction, {"sensitive_name_patterns", "value_allowlist", "max_value_chars"}, where="redaction")
    redaction.setdefault("sensitive_name_patterns", list(DEFAULT_SENSITIVE_PATTERNS))
    redaction.setdefault("value_allowlist", [])
    redaction.setdefault("max_value_chars", 256)
    positive(redaction["max_value_chars"], "redaction.max_value_chars", 16, 4096)
    # Compiled copies are kept beside the raw lists so a reload still compares equal by value.
    redaction["_sensitive"] = _patterns(redaction["sensitive_name_patterns"], "redaction.sensitive_name_patterns")
    redaction["_allowlist"] = _patterns(redaction["value_allowlist"], "redaction.value_allowlist")
    return redaction


def _server(raw, seen, default_retention):
    fields(raw, {"server_id", "db_identifier", "engine", "enabled", "timezone", "run_at", "region",
                 "secret_id", "endpoint", "timeout_seconds", "options", "retention_days"},
           {"server_id", "db_identifier", "engine", "enabled", "timezone", "run_at", "region"}, "servers[]")
    server_id = text(raw["server_id"], SERVER_ID_RE, "server_id")
    if server_id in seen:
        raise ConfigError(f"duplicate server_id {server_id!r}")
    seen.add(server_id)
    where = f"servers[{server_id}]"
    if raw["engine"] not in ENGINES:
        raise ConfigError(f"{where}.engine must be one of {ENGINES}")
    server = {
        "server_id": server_id,
        "db_identifier": text(raw["db_identifier"], IDENTIFIER_RE, f"{where}.db_identifier"),
        "engine": raw["engine"],
        # Daily activation is per server and independent of any collection grade.
        "enabled": boolean(raw["enabled"], f"{where}.enabled"),
        "timezone": str(raw["timezone"]),
        "run_at": text(raw["run_at"], RUN_AT_RE, f"{where}.run_at (local HH:MM)"),
        "region": text(raw["region"], REGION_RE, f"{where}.region"),
        "secret_id": raw.get("secret_id"),
        "endpoint": _endpoint(raw.get("endpoint"), where),
        "timeout_seconds": raw.get("timeout_seconds", 60),
        "options": _options(raw.get("options"), where),
        "retention_days": raw.get("retention_days", default_retention),
    }
    zone(server["timezone"], where)
    positive(server["timeout_seconds"], f"{where}.timeout_seconds", 5, 600)
    positive(server["retention_days"], f"{where}.retention_days", 1, 3650)
    # [FullScan3x B2-D26] ElastiCacheAdapter 는 Secrets Manager 를 호출하지 않는다(제어평면 전용). valkey +
    #   valkey_source=elasticache 경로도 secret 을 쓰지 않으므로 secret-optional 로 처리한다(불필요한 비밀
    #   생성·IAM GetSecretValue 범위 포함 방지). 그 외 valkey(직접 접속)는 종전대로 secret 필수.
    _secret_optional = (server["engine"] in SECRET_OPTIONAL_ENGINES
                        or (server["engine"] == "valkey"
                            and server["options"].get("valkey_source") == "elasticache"))
    if _secret_optional:
        if server["secret_id"] is not None and not isinstance(server["secret_id"], str):
            raise ConfigError(f"{where}.secret_id must be a string when present")
    elif not isinstance(server["secret_id"], str) or not server["secret_id"].strip():
        raise ConfigError(f"{where}.secret_id is required for engine {server['engine']}")
    return server


def validate(document):
    """Normalize a parsed document or raise ConfigError. Pure function, no I/O."""
    cfg = dict(document or {})
    fields(cfg, {"version", "enabled", "poll_seconds", "lease_seconds", "max_notify_attempts",
                 "notify_retry_seconds", "max_changes_per_notice", "storage", "notifications",
                 # [FullScan3x B2-D04] 아래 루프(positive 검증)가 쓰는 두 키를 allowlist 에 포함.
                 #   누락 시 운영자가 명시하면 'unknown fields' 로 설정 전체가 거부됐다(튜닝 불가).
                 "max_compare_retries", "compare_retry_seconds",
                 "redaction", "servers"}, {"version", "enabled", "servers"})
    if cfg["version"] != 1:
        raise ConfigError("version must be 1")
    boolean(cfg["enabled"], "enabled")
    for key, default, low, high in (("poll_seconds", 30, 5, 60), ("lease_seconds", 1800, 60, 7200),
                                    ("max_notify_attempts", 5, 1, 20), ("notify_retry_seconds", 300, 60, 86400),
                                    ("max_changes_per_notice", 100, 1, 1000),
                                    ("max_compare_retries", 5, 1, 100),  # [FC-08] 저장 스냅샷 비교 재시도 상한
                                    ("compare_retry_seconds", 300, 10, 3600)):  # [AI-FC-03] 비교 재시도 backoff 단위
        cfg.setdefault(key, default)
        positive(cfg[key], key, low, high)
    if not isinstance(cfg["servers"], list):
        raise ConfigError("servers must be a list")
    storage = _storage(cfg, needed=bool(cfg["enabled"] or cfg["servers"]))
    _notifications(cfg, needed=bool(cfg["enabled"] or cfg["servers"]))
    _redaction(cfg)
    seen = set()
    cfg["servers"] = [_server(raw, seen, storage["retention_days"]) for raw in cfg["servers"]]
    if cfg["enabled"] and not any(server["enabled"] for server in cfg["servers"]):
        raise ConfigError("enabled configuration needs at least one enabled server with explicit run_at/timezone")
    slowest = max((server["timeout_seconds"] for server in cfg["servers"]), default=0)
    if cfg["servers"] and cfg["lease_seconds"] < slowest + 300:
        # A lease must outlast the capture it protects, or a second process could take over mid-capture.
        raise ConfigError(f"lease_seconds must be at least the slowest timeout_seconds plus 300 ({slowest + 300})")
    return cfg


def load(directory):
    path = Path(directory) / CONFIG_FILENAME if Path(directory).is_dir() else Path(directory)
    if not path.is_file():
        raise ConfigError(f"missing daily configuration file: {path}")
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path} is not valid YAML: {exc}") from exc
    return validate(document)


def active_servers(cfg):
    return [server for server in cfg["servers"] if server["enabled"]]


def summary(cfg):
    """One-line payload for the offline deploy gate. run_at/timezone are per server by policy."""
    servers = active_servers(cfg)
    run_at = {server["run_at"] for server in servers}
    zones = {server["timezone"] for server in servers}
    storage, notifications = cfg["storage"], cfg["notifications"]
    return {"valid": True, "enabled": cfg["enabled"], "targets": len(servers),
            "run_at": run_at.pop() if len(run_at) == 1 else None,
            "timezone": zones.pop() if len(zones) == 1 else None,
            "servers": [{"server_id": s["server_id"], "run_at": s["run_at"], "timezone": s["timezone"]}
                        for s in servers],
            # Authoritative identifiers for the deploy renderer; env is only cross-checked, never a fallback.
            "snapshot_bucket": storage.get("bucket"), "snapshot_prefix": storage.get("prefix"),
            "snapshot_kms_key_arn": storage.get("kms_key_arn"),
            "report_topic_arn": notifications.get("topic_arn"),
            # Engine-dependent IAM scope: reported so the deploy renderer never has to guess.
            "engines": sorted({server["engine"] for server in servers}),
            "valkey_sources": sorted({str(server["options"]["valkey_source"]) for server in servers
                                      if server["engine"] == "valkey" and "valkey_source" in server["options"]})}
