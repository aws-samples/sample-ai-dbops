"""ai-db-logs 설정 로딩/검증.

표준 라이브러리만으로 import 된다(PyYAML/boto3 는 함수 내부에서 지연 import).
모든 상한은 유한하고, 기본값이 동시에 '하드 상한'이다 — 설정으로 상한을 올릴 수 없다.
하한도 유한하다(상태 메타데이터조차 못 담는 값 금지).

해석 순서 — 명시 경로와 $DB_LOG_CONFIG 는 '권위 있는' 경로다. 지정됐는데 읽을 수 없으면
기본값으로 조용히 되돌아가지 않고 ConfigError(config_unavailable) 로 실패한다. 운영자가 의도한
비활성/제외 설정을 무시하지 않기 위함이다. 지정이 전혀 없을 때만 컨테이너 경로 → 패키지 형제
경로를 탐색하고, 그래도 없으면 in-code 기본값을 쓴다.
"""

import json
import os
import re
from typing import Any, Dict, List, Optional

CONFIG_FILENAME = "ai-db-logs.yaml"
CONTAINER_CONFIG_PATH = "/config/" + CONFIG_FILENAME
ENV_VAR = "DB_LOG_CONFIG"

MAX_CONFIG_BYTES = 262144  # 설정 파일 자체의 유한 상한(거대한 설정으로 출력·메모리 팽창 방지)

# 기본값 = 하드 상한. 설정은 더 작은 값만 지정할 수 있다.
LIMIT_CEILINGS: Dict[str, int] = {
    "max_window_seconds": 3600,
    "default_window_seconds": 900,
    "max_groups": 16,
    "max_pages_per_group": 2,
    "max_events_per_group": 50,
    "max_total_events": 200,
    "max_output_bytes": 64000,
}
# 하한: 이 밑으로 내려가면 증거는커녕 상태 메타데이터조차 담지 못한다.
LIMIT_FLOORS: Dict[str, int] = {
    "max_window_seconds": 60,
    "default_window_seconds": 60,
    "max_groups": 1,
    "max_pages_per_group": 1,
    "max_events_per_group": 1,
    "max_total_events": 1,
    "max_output_bytes": 2048,
}
SDK_CEILINGS: Dict[str, int] = {
    "total_deadline_seconds": 20,
    "connect_timeout_seconds": 2,
    "read_timeout_seconds": 2,
    "retries": 1,
}
SDK_FLOORS: Dict[str, int] = {
    "total_deadline_seconds": 4,
    "connect_timeout_seconds": 1,
    "read_timeout_seconds": 1,
    "retries": 0,
}

# 발췌 모드. 임의 문자열은 어떤 모드에서도 나가지 않는다.
#   structured_only  : 구조화 필드만(기본, 권장)
#   fixed_vocabulary : 이미 구조화된 열거형 필드만 모아 만든 폐쇄 어휘 문자열(원문 미포함)
EXCERPT_MODES = ("structured_only", "fixed_vocabulary")
OUTPUT_DEFAULTS: Dict[str, Any] = {"excerpt_mode": "structured_only"}

# /aws/rds/* 는 AWS 가 정하는 RDS 내보내기 그룹 명명 규칙이다.
# /aws/elasticache/* 는 콘솔 기본값일 뿐 '보장된 규칙이 아니다' — 실제 대상 그룹은 운영자가
# 임의로 정할 수 있다. 그래서 수집기는 절대 이름을 합성하지 않고(실제 LogDeliveryConfigurations
# 값만 사용), 이 패턴은 IAM 편의용 '가정'으로만 쓰이며 설정에서 조정/제거할 수 있다.
# 임의 이름을 쓰는 운영자는 servers[].log_groups 에 정확한 이름을 적는 쪽이 정확하다.
DEFAULT_IAM_DISCOVERY_PATTERNS = ["/aws/rds/*", "/aws/elasticache/*"]
MAX_IAM_DISCOVERY_PATTERNS = 32

SCOPE_DEFAULTS: Dict[str, Any] = {
    "allow_broad_cluster_scope": False,
    "require_exact_stream_for_shared": True,
    "iam_discovery_group_patterns": list(DEFAULT_IAM_DISCOVERY_PATTERNS),
}

# 유한 목록 상한
MAX_SERVERS = 64
MAX_GROUPS_PER_SERVER = 16
MAX_LOG_TYPES = 32
MAX_MEMBERS = 64
MAX_STREAMS = 16

_SERVER_KEYS = {
    "account_id", "region", "identifier",
    "include_log_types", "exclude_log_types", "members_allowlist",
    "cloudtrail_log_group", "log_groups",
}
_GROUP_KEYS = {"log_group", "log_type", "scope", "stream_names"}
_GROUP_SCOPES = {"dedicated", "shared"}
_TOP_KEYS = {"version", "enabled", "limits", "sdk", "output", "scope", "servers"}

_ACCOUNT_RE = re.compile(r"^\d{12}$")
_REGION_RE = re.compile(r"^[a-z]{2,}(?:-[a-z]+)+-\d$")
_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,255}$")
_LOG_TYPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$")
_GROUP_NAME_RE = re.compile(r"^[A-Za-z0-9_./#\-]{1,512}$")
_GROUP_PATTERN_RE = re.compile(r"^[A-Za-z0-9_./#*\-]{1,512}$")
_STREAM_RE = re.compile(r"^[^:*\s][^:*]{0,511}$")

# 파티션: 지원 리전만. 미지원(격리 리전 등)은 ARN 을 추측하지 않고 거부한다.
_PARTITIONS = (("cn-", "aws-cn"), ("us-gov-", "aws-us-gov"))
_UNSUPPORTED_REGION_PREFIXES = ("us-iso", "eu-isoe", "us-isob")


class ConfigError(ValueError):
    """설정이 계약을 위반했을 때. 메시지는 키 이름/허용 범위만 담는다(값·비밀 미포함)."""


def partition_for_region(region: str) -> str:
    """리전에 맞는 ARN 파티션. 지원 파티션 밖이면 ConfigError(추측 금지)."""
    if not isinstance(region, str) or not _REGION_RE.match(region or ""):
        raise ConfigError("region: region string required (e.g. ap-northeast-2)")
    for prefix in _UNSUPPORTED_REGION_PREFIXES:
        if region.startswith(prefix):
            raise ConfigError(f"region: partition for '{prefix}*' regions is not supported")
    for prefix, partition in _PARTITIONS:
        if region.startswith(prefix):
            return partition
    return "aws"


def default_config() -> Dict[str, Any]:
    return {
        "version": 1,
        "enabled": True,
        "limits": dict(LIMIT_CEILINGS),
        "sdk": dict(SDK_CEILINGS),
        "output": dict(OUTPUT_DEFAULTS),
        "scope": {k: (list(v) if isinstance(v, list) else v) for k, v in SCOPE_DEFAULTS.items()},
        "servers": [],
    }


def _require_mapping(value: Any, where: str) -> Dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: mapping required")
    return value


def _reject_unknown(mapping: Dict[str, Any], allowed: set, where: str) -> None:
    unknown = sorted(k for k in mapping if k not in allowed)
    if unknown:
        raise ConfigError(f"{where}: unknown keys {unknown}; allowed {sorted(allowed)}")


def _bounded_int(mapping: Dict[str, Any], key: str, floor: int, ceiling: int, where: str) -> int:
    if key not in mapping or mapping[key] is None:
        return ceiling
    raw = mapping[key]
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ConfigError(f"{where}.{key}: integer required")
    if raw < floor:
        raise ConfigError(f"{where}.{key}: must be >= {floor} (hard floor)")
    if raw > ceiling:
        raise ConfigError(f"{where}.{key}: must be <= {ceiling} (hard ceiling)")
    return raw


def _bool(mapping: Dict[str, Any], key: str, fallback: bool, where: str) -> bool:
    if key not in mapping or mapping[key] is None:
        return fallback
    if not isinstance(mapping[key], bool):
        raise ConfigError(f"{where}.{key}: boolean required")
    return mapping[key]


def _str_list(mapping: Dict[str, Any], key: str, pattern, where: str, cap: int) -> List[str]:
    raw = mapping.get(key)
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ConfigError(f"{where}.{key}: list of strings required")
    if len(raw) > cap:
        raise ConfigError(f"{where}.{key}: at most {cap} entries")
    out: List[str] = []
    for item in raw:
        if not isinstance(item, str) or not pattern.match(item):
            raise ConfigError(f"{where}.{key}: entries must match {pattern.pattern}")
        if item not in out:
            out.append(item)
    return sorted(out)


def _validate_group(entry: Any, where: str) -> Dict[str, Any]:
    entry = _require_mapping(entry, where)
    _reject_unknown(entry, _GROUP_KEYS, where)
    name = entry.get("log_group")
    if not isinstance(name, str) or name.startswith("arn:") or not _GROUP_NAME_RE.match(name):
        raise ConfigError(f"{where}.log_group: log group NAME required (not an ARN)")
    log_type = entry.get("log_type")
    if not isinstance(log_type, str) or not _LOG_TYPE_RE.match(log_type):
        raise ConfigError(f"{where}.log_type: short token required")
    scope = entry.get("scope")
    if scope not in _GROUP_SCOPES:
        raise ConfigError(f"{where}.scope: one of {sorted(_GROUP_SCOPES)} required")
    streams = _str_list(entry, "stream_names", _STREAM_RE, where, MAX_STREAMS)
    if scope == "shared" and not streams:
        raise ConfigError(f"{where}: scope 'shared' requires non-empty stream_names (exact streams)")
    return {"log_group": name, "log_type": log_type, "scope": scope, "stream_names": streams}


def _validate_server(entry: Any, index: int) -> Dict[str, Any]:
    where = f"servers[{index}]"
    entry = _require_mapping(entry, where)
    _reject_unknown(entry, _SERVER_KEYS, where)
    account = entry.get("account_id")
    if not isinstance(account, str) or not _ACCOUNT_RE.match(account):
        raise ConfigError(f"{where}.account_id: 12-digit string required")
    region = entry.get("region")
    if not isinstance(region, str) or not _REGION_RE.match(region):
        raise ConfigError(f"{where}.region: region string required")
    partition_for_region(region)  # 미지원 파티션 조기 거부
    identifier = entry.get("identifier")
    if not isinstance(identifier, str) or not _IDENT_RE.match(identifier):
        raise ConfigError(f"{where}.identifier: identifier string required")
    include = _str_list(entry, "include_log_types", _LOG_TYPE_RE, where, MAX_LOG_TYPES)
    exclude = _str_list(entry, "exclude_log_types", _LOG_TYPE_RE, where, MAX_LOG_TYPES)
    overlap = sorted(set(include) & set(exclude))
    if overlap:
        raise ConfigError(f"{where}: log types in both include and exclude {overlap}")
    members = _str_list(entry, "members_allowlist", _IDENT_RE, where, MAX_MEMBERS)
    trail = entry.get("cloudtrail_log_group")
    if trail is not None:
        if not isinstance(trail, str) or trail.startswith("arn:") or not _GROUP_NAME_RE.match(trail):
            raise ConfigError(f"{where}.cloudtrail_log_group: log group NAME required")
    groups_raw = entry.get("log_groups")
    if groups_raw is not None and not isinstance(groups_raw, list):
        raise ConfigError(f"{where}.log_groups: list required")
    if groups_raw and len(groups_raw) > MAX_GROUPS_PER_SERVER:
        raise ConfigError(f"{where}.log_groups: at most {MAX_GROUPS_PER_SERVER} entries")
    groups = [_validate_group(g, f"{where}.log_groups[{i}]") for i, g in enumerate(groups_raw or [])]
    seen = set()
    for group in groups:
        key = (group["log_group"], group["log_type"])
        if key in seen:
            raise ConfigError(f"{where}.log_groups: duplicate (log_group, log_type)")
        seen.add(key)
    return {
        "account_id": account, "region": region, "identifier": identifier,
        "include_log_types": include, "exclude_log_types": exclude,
        "members_allowlist": members,
        "cloudtrail_log_group": trail,
        "log_groups": sorted(groups, key=lambda g: (g["log_group"], g["log_type"])),
    }


def validate_config(raw: Any) -> Dict[str, Any]:
    """원본 설정(dict)을 검증하고 정규화된 dict 를 돌려준다. 위반 시 ConfigError."""
    if raw is None:
        raise ConfigError("config: empty document (declare 'enabled: false' to disable explicitly)")
    if isinstance(raw, dict) and not raw:
        raise ConfigError("config: empty mapping (declare 'enabled: false' to disable explicitly)")
    raw = _require_mapping(raw, "config")
    _reject_unknown(raw, _TOP_KEYS, "config")
    version = raw.get("version", 1)
    if isinstance(version, bool) or not isinstance(version, int) or version != 1:
        raise ConfigError("config.version: must be 1")

    limits_raw = _require_mapping(raw.get("limits"), "config.limits")
    _reject_unknown(limits_raw, set(LIMIT_CEILINGS), "config.limits")
    limits = {
        key: _bounded_int(limits_raw, key, LIMIT_FLOORS[key], ceiling, "config.limits")
        for key, ceiling in LIMIT_CEILINGS.items()
    }
    if limits["default_window_seconds"] > limits["max_window_seconds"]:
        raise ConfigError("config.limits.default_window_seconds: must be <= max_window_seconds")
    if limits["max_events_per_group"] > limits["max_total_events"]:
        raise ConfigError("config.limits.max_events_per_group: must be <= max_total_events")

    sdk_raw = _require_mapping(raw.get("sdk"), "config.sdk")
    _reject_unknown(sdk_raw, set(SDK_CEILINGS), "config.sdk")
    sdk = {
        key: _bounded_int(sdk_raw, key, SDK_FLOORS[key], ceiling, "config.sdk")
        if key != "retries" else _retries(sdk_raw)
        for key, ceiling in SDK_CEILINGS.items()
    }
    per_attempt = sdk["connect_timeout_seconds"] + sdk["read_timeout_seconds"]
    if per_attempt * (sdk["retries"] + 1) > sdk["total_deadline_seconds"]:
        raise ConfigError("config.sdk: (connect+read) * (retries+1) must be <= total_deadline_seconds")

    output_raw = _require_mapping(raw.get("output"), "config.output")
    _reject_unknown(output_raw, set(OUTPUT_DEFAULTS), "config.output")
    mode = output_raw.get("excerpt_mode", OUTPUT_DEFAULTS["excerpt_mode"])
    if mode is None:
        mode = OUTPUT_DEFAULTS["excerpt_mode"]
    if mode not in EXCERPT_MODES:
        raise ConfigError(
            f"config.output.excerpt_mode: one of {list(EXCERPT_MODES)} required "
            "(raw log text is never emitted in any mode)")
    output = {"excerpt_mode": mode}

    scope_raw = _require_mapping(raw.get("scope"), "config.scope")
    _reject_unknown(scope_raw, set(SCOPE_DEFAULTS), "config.scope")
    scope = {
        "allow_broad_cluster_scope": _bool(
            scope_raw, "allow_broad_cluster_scope", False, "config.scope"),
        "require_exact_stream_for_shared": _bool(
            scope_raw, "require_exact_stream_for_shared", True, "config.scope"),
    }
    if not scope["require_exact_stream_for_shared"]:
        raise ConfigError(
            "config.scope.require_exact_stream_for_shared: cannot be false "
            "(shared groups must be filtered to the exact target)")
    if "iam_discovery_group_patterns" in scope_raw and scope_raw["iam_discovery_group_patterns"] is not None:
        scope["iam_discovery_group_patterns"] = _str_list(
            scope_raw, "iam_discovery_group_patterns", _GROUP_PATTERN_RE,
            "config.scope", MAX_IAM_DISCOVERY_PATTERNS)
    else:
        scope["iam_discovery_group_patterns"] = sorted(DEFAULT_IAM_DISCOVERY_PATTERNS)

    servers_raw = raw.get("servers")
    if servers_raw is not None and not isinstance(servers_raw, list):
        raise ConfigError("config.servers: list required")
    if servers_raw and len(servers_raw) > MAX_SERVERS:
        raise ConfigError(f"config.servers: at most {MAX_SERVERS} entries")
    servers = [_validate_server(s, i) for i, s in enumerate(servers_raw or [])]
    keys = [(s["account_id"], s["region"], s["identifier"]) for s in servers]
    dupes = sorted({k for k in keys if keys.count(k) > 1})
    if dupes:
        raise ConfigError(f"config.servers: duplicate account/region/identifier keys {dupes}")

    return {
        "version": 1,
        "enabled": _bool(raw, "enabled", True, "config"),
        "limits": limits, "sdk": sdk, "output": output, "scope": scope,
        "servers": sorted(servers, key=lambda s: (s["account_id"], s["region"], s["identifier"])),
    }


def _retries(sdk_raw: Dict[str, Any]) -> int:
    value = sdk_raw.get("retries", SDK_CEILINGS["retries"])
    if value is None:
        value = SDK_CEILINGS["retries"]
    if isinstance(value, bool) or not isinstance(value, int) \
            or value < SDK_FLOORS["retries"] or value > SDK_CEILINGS["retries"]:
        raise ConfigError(
            f"config.sdk.retries: integer {SDK_FLOORS['retries']}..{SDK_CEILINGS['retries']} required")
    return value


def candidate_paths(path: Optional[str] = None) -> List[Dict[str, Any]]:
    """해석 순서와 '권위' 여부. 권위 경로가 읽히지 않으면 기본값으로 되돌아가지 않는다."""
    if path:
        return [{"path": path, "origin": "argument", "authoritative": True}]
    env_path = os.environ.get(ENV_VAR) or None
    here = os.path.dirname(os.path.abspath(__file__))
    found: List[Dict[str, Any]] = []
    if env_path:
        found.append({"path": env_path, "origin": ENV_VAR, "authoritative": True})
    found.append({"path": CONTAINER_CONFIG_PATH, "origin": "container", "authoritative": False})
    found.append({"path": os.path.join(os.path.dirname(here), "config", CONFIG_FILENAME),
                  "origin": "package_sibling", "authoritative": False})
    found.append({"path": os.path.join(here, CONFIG_FILENAME),
                  "origin": "package_dir", "authoritative": False})
    return found


def _read_document(candidate: str) -> str:
    try:
        size = os.path.getsize(candidate)
    except OSError:
        raise ConfigError(f"{os.path.basename(candidate)}: config_unavailable (stat failed)")
    if size > MAX_CONFIG_BYTES:
        raise ConfigError(f"{os.path.basename(candidate)}: config file exceeds {MAX_CONFIG_BYTES} bytes")
    try:
        with open(candidate, "r", encoding="utf-8") as handle:
            return handle.read(MAX_CONFIG_BYTES + 1)
    except OSError:
        raise ConfigError(f"{os.path.basename(candidate)}: config_unavailable (unreadable)")
    except UnicodeDecodeError:
        raise ConfigError(f"{os.path.basename(candidate)}: config file is not valid UTF-8")


def _parse_document(text: str, source: str) -> Any:
    if not text.strip():
        raise ConfigError(
            f"{os.path.basename(source)}: config file is empty "
            "(declare 'enabled: false' to disable explicitly)")
    try:
        import yaml  # 지연 import — 설정 파일이 없으면 PyYAML 도 필요 없다.
    except Exception:
        try:
            return json.loads(text)
        except Exception:
            raise ConfigError(f"{os.path.basename(source)}: PyYAML unavailable and content is not JSON")
    try:
        return yaml.safe_load(text)
    except Exception:
        raise ConfigError(f"{os.path.basename(source)}: YAML parse failed")


def load_config(path: Optional[str] = None) -> Dict[str, Any]:
    """설정을 찾아 읽고 검증한다.

    명시 경로/$DB_LOG_CONFIG(권위)가 지정됐으면 그 파일이 반드시 있어야 한다 — 없거나 비었거나
    잘못됐으면 ConfigError. 지정이 없을 때만 컨테이너/패키지 경로를 탐색하고, 아무것도 없으면
    in-code 기본값(enabled=true, 오버라이드 0건)을 쓴다.
    """
    for candidate in candidate_paths(path):
        target = candidate["path"]
        exists = os.path.isfile(target)
        if not exists:
            if candidate["authoritative"]:
                raise ConfigError(
                    f"{os.path.basename(str(target))}: config_unavailable "
                    f"({candidate['origin']} path is authoritative and must exist)")
            continue
        document = _parse_document(_read_document(target), str(target))
        config = validate_config(document)
        config["config_source"] = os.path.abspath(target)
        config["config_origin"] = candidate["origin"]
        return config
    config = default_config()
    config["config_source"] = "defaults"
    config["config_origin"] = "defaults"
    return config


def server_override(config: Dict[str, Any], account_id: Optional[str],
                    region: Optional[str], identifier: Optional[str]) -> Optional[Dict[str, Any]]:
    """account/region/identifier 가 정확히 일치하는 오버라이드만 반환(접두 일치·와일드카드 없음)."""
    if not (account_id and region and identifier):
        return None
    for entry in config.get("servers", []):
        if (entry["account_id"] == account_id and entry["region"] == region
                and entry["identifier"] == identifier):
            return entry
    return None


def log_group_resources(config: Dict[str, Any], account: str, region: str) -> List[str]:
    """IAM 정책용 CloudWatch Logs 리소스 ARN 목록(해당 account/region 한정, 교차계정 없음).

    명시 매핑은 설정에 적힌 그룹 '이름'만 사용한다 — 이름을 합성하지 않는다. 동적 탐색용
    패턴(scope.iam_discovery_group_patterns, 기본 /aws/rds/* + /aws/elasticache/*)은 IAM 편의
    '가정'이며 설정에서 조정·제거할 수 있다. ElastiCache 대상 그룹 이름은 운영자가 임의로 정할
    수 있으므로(보장된 규칙이 아님) 정확성이 필요하면 servers[].log_groups 에 이름을 명시한다.
    필요 액션: logs:FilterLogEvents, logs:DescribeLogStreams.
    """
    if not isinstance(config, dict):
        raise ConfigError("log_group_resources: normalized config dict required")
    if not (isinstance(account, str) and _ACCOUNT_RE.match(account or "")):
        raise ConfigError("log_group_resources: account must be a 12-digit string")
    partition = partition_for_region(region)
    if not config.get("enabled", True):
        return []  # 운영자 명시 비활성 → IAM logs 문장 자체를 생략한다.
    names = set((config.get("scope") or {}).get(
        "iam_discovery_group_patterns", DEFAULT_IAM_DISCOVERY_PATTERNS))
    for entry in config.get("servers", []):
        if entry["account_id"] != account or entry["region"] != region:
            continue
        for group in entry.get("log_groups", []):
            names.add(group["log_group"])
        if entry.get("cloudtrail_log_group"):
            names.add(entry["cloudtrail_log_group"])
    return sorted(f"arn:{partition}:logs:{region}:{account}:log-group:{name}:*" for name in names)
