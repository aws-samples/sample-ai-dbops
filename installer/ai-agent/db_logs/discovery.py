"""수집 대상 로그 그룹 탐색.

핵심 규칙
- 그룹 이름을 '추측'해 수집하지 않는다. RDS 는 AWS 가 보장하는 내보내기 그룹 명명 규칙
  (/aws/rds/{instance|cluster}/{id}/{type})만 쓰고, 그 type 목록도 실제
  EnabledCloudwatchLogsExports 에서만 가져온다. ElastiCache 는 이름 규칙이 보장되지 않으므로
  LogDeliveryConfigurations 의 실제 대상 그룹만 쓴다(합성 금지).
- '내보내기 활성'과 '엔진 파라미터가 실제로 로그를 생성 중'은 다른 사실이다. 후자는 로그
  내보내기 설정만으로 추론할 수 없으므로 항상 engine_param_generation='unknown' 으로 노출하고,
  "비활성이다"라고 단정하지 않는다.
- Aurora 클러스터 레벨 그룹에서 특정 멤버를 볼 때는 스트림을 정확히 그 멤버로 한정하거나,
  한정에 실패하면 '더 넓은 범위'임을 명시한다. 형제 멤버 로그를 대상에 귀속시키지 않는다.
"""

import re
from typing import Any, Dict, List, Optional, Tuple

# ── 상태 어휘 ────────────────────────────────────────────────────────────────
COLLECTED = "collected"
EMPTY_WINDOW = "empty_window"
EXPORT_DISABLED = "export_disabled"
EXPORT_ENABLED_GENERATION_UNVERIFIED = "export_enabled_generation_unverified"
GROUP_MISSING = "group_missing"
STREAM_MISSING = "stream_missing"
ACCESS_DENIED = "access_denied"
THROTTLED = "throttled"
ERROR = "error"
PARTIAL = "partial"
UNSUPPORTED = "unsupported"
EXCLUDED_BY_CONFIG = "excluded_by_config"
UNVERIFIABLE_SCOPE = "unverifiable_scope"
DELIVERY_NOT_CLOUDWATCH = "delivery_not_cloudwatch"
DELIVERY_PENDING = "delivery_pending"
DELIVERY_DELETING = "delivery_deleting"
DELIVERY_ERROR = "delivery_error"
DELIVERY_MISSING = "delivery_missing"
BUDGET_EXHAUSTED = "budget_exhausted"
GROUP_LIMIT_REACHED = "group_limit_reached"
MAPPING_REQUIRED = "mapping_required"
DISCOVERY_FAILED = "discovery_failed"

# ── 문서화된 로그 타입(엔진별). 실제 수집 여부는 '현재 활성 내보내기'가 결정한다. ──
RDS_DOCUMENTED_TYPES: Dict[str, Tuple[str, ...]] = {
    "mysql": ("error", "slowquery", "general", "audit"),
    "postgresql": ("postgresql", "upgrade"),
    "sqlserver": ("error", "agent"),
    "oracle": ("alert", "audit", "trace", "listener", "oemagent"),
}
# PostgreSQL 은 error/slow/lock/audit 이 하나의 'postgresql' 스트림에 섞인다.
PG_UNIFIED_SUBTYPES = ("error", "slow_query", "lock_wait", "deadlock", "audit", "autovacuum", "checkpoint")
ELASTICACHE_DOCUMENTED_TYPES = ("slow-log", "engine-log")

_NOT_FOUND_CODES = {
    "ResourceNotFoundException", "ResourceNotFoundFault",
    "DBInstanceNotFound", "DBInstanceNotFoundFault", "DBClusterNotFoundFault",
    "CacheClusterNotFound", "CacheClusterNotFoundFault", "ReplicationGroupNotFoundFault",
    "NotFoundException",
}
_DENIED_CODES = {
    "AccessDenied", "AccessDeniedException", "UnauthorizedOperation",
    "AuthFailure", "AccessDeniedFault", "InvalidClientTokenId",
}
_THROTTLE_CODES = {
    "Throttling", "ThrottlingException", "ThrottledException", "TooManyRequestsException",
    "RequestLimitExceeded", "LimitExceededException",
}

_SEPARATORS = (".", "/")

# 외부에서 온 문자열은 모두 '닫힌 어휘 또는 모양 검증 + 길이 상한'을 통과해야 증거에 들어간다.
_LOG_TYPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$")
_GROUP_NAME_RE = re.compile(r"^[A-Za-z0-9_./#\-]{1,512}$")
EC_DELIVERY_STATUSES = frozenset(
    ("active", "enabled", "enabling", "modifying", "disabling", "deleting", "disabled", "error"))
EC_DESTINATION_TYPES = frozenset(("cloudwatch-logs", "kinesis-firehose"))
EC_LOG_FORMATS = frozenset(("json", "text"))
UNRECOGNIZED = "unrecognized"

# 예외 코드도 닫힌 어휘로만 노출한다(서비스가 보낸 임의 문자열을 증거에 넣지 않는다).
_KNOWN_ERROR_CODES = frozenset(
    set(_NOT_FOUND_CODES) | set(_DENIED_CODES) | set(_THROTTLE_CODES) | {
        "ValidationException", "InvalidParameterValue", "InvalidParameterCombination",
        "InvalidParameterException", "MalformedQueryException", "OperationAbortedException",
        "ServiceUnavailable", "ServiceUnavailableException", "InternalFailure",
        "InternalServerError", "InternalServerErrorException", "RequestTimeout",
        "RequestTimeTooSkewed", "ExpiredTokenException", "InvalidSignatureException",
        "EndpointConnectionError", "ConnectTimeoutError", "ReadTimeoutError", "SSLError",
        "ConnectionClosedError", "NoCredentialsError", "ClientError", "ParamValidationError",
        "InvalidClientTokenId", "SignatureDoesNotMatch", "DBInstanceNotFoundException",
    })
UNRECOGNIZED_ERROR_CODE = "UnrecognizedErrorCode"


def _bounded_token(value: Any, pattern, label: str, sink: Dict[str, Any]) -> Optional[str]:
    """모양이 맞는 토큰만 반환하고, 아니면 None + '<label>_recognized: False'."""
    if isinstance(value, str) and pattern.match(value):
        return value
    if value is not None:
        sink[label + "_recognized"] = False
    return None


def _bounded_enum(value: Any, allowed: frozenset, label: str, sink: Dict[str, Any]) -> Optional[str]:
    if isinstance(value, str) and value.lower() in allowed:
        return value.lower()
    if value is not None:
        sink[label + "_recognized"] = False
    return None


def error_code(exc: BaseException) -> str:
    """boto3 예외에서 '알려진 코드'만 뽑는다. 예외 메시지/페이로드/임의 코드는 쓰지 않는다."""
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        code = (response.get("Error") or {}).get("Code")
        if isinstance(code, str) and code in _KNOWN_ERROR_CODES:
            return code
        if isinstance(code, str) and code:
            return UNRECOGNIZED_ERROR_CODE
    name = type(exc).__name__
    return name if name in _KNOWN_ERROR_CODES else UNRECOGNIZED_ERROR_CODE


def classify_error(exc: BaseException) -> Dict[str, str]:
    """예외 → (status, error_code). 원문 메시지는 포함하지 않는다."""
    code = error_code(exc)
    if code == UNRECOGNIZED_ERROR_CODE:
        raw = getattr(exc, "response", None)
        raw_code = (raw.get("Error") or {}).get("Code") if isinstance(raw, dict) else None
        if isinstance(raw_code, str) and raw_code in _DENIED_CODES:
            return {"status": ACCESS_DENIED, "error_code": code}
    if code in _NOT_FOUND_CODES:
        return {"status": GROUP_MISSING, "error_code": code}
    if code in _DENIED_CODES:
        return {"status": ACCESS_DENIED, "error_code": code}
    if code in _THROTTLE_CODES:
        return {"status": THROTTLED, "error_code": code}
    return {"status": ERROR, "error_code": code}


def _entry(log_group: Optional[str], log_type: str, *, scope: str, status: Optional[str] = None,
           reason: Optional[str] = None, documented: bool = True,
           discovery_source: str = "", stream_selection: Optional[Dict[str, Any]] = None,
           **extra: Any) -> Dict[str, Any]:
    entry: Dict[str, Any] = {
        "log_group": log_group,
        "log_type": log_type,
        "scope": scope,
        "status": status,
        "documented": documented,
        "discovery_source": discovery_source,
        "stream_selection": stream_selection or {"mode": "all_streams_in_group"},
        # 내보내기 활성 여부로는 엔진 파라미터 기반 '생성 여부'를 알 수 없다 — 항상 unknown.
        "engine_param_generation": "unknown",
        "engine_param_generation_basis": "not_inferable_from_export_settings",
    }
    if reason:
        entry["reason"] = reason
    entry.update(extra)
    return entry


def rds_log_group(target_type: str, identifier: str, log_type: str) -> str:
    prefix = "cluster" if target_type == "cluster" else "instance"
    return f"/aws/rds/{prefix}/{identifier}/{log_type}"


def member_stream_owner(stream_name: str, member_ids: List[str]) -> Optional[str]:
    """스트림 이름이 어느 멤버에 귀속되는지 '가장 긴 일치'로 판정한다(접두 충돌 방지).

    'db-1' 과 'db-10' 이 공존할 때 'db-10...' 스트림이 'db-1' 로 잘못 귀속되지 않는다.
    """
    best: Optional[str] = None
    for member in member_ids:
        if not member:
            continue
        if stream_name == member or any(
                stream_name.startswith(member + sep) for sep in _SEPARATORS):
            if best is None or len(member) > len(best):
                best = member
    return best


def _family(engine: Optional[str]) -> str:
    from . import normalize
    return normalize.engine_family(engine)


def discover_rds(invoke, ctx: Dict[str, Any], override: Optional[Dict[str, Any]],
                 scope_cfg: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """현재 활성 내보내기(EnabledCloudwatchLogsExports)로부터 대상 그룹을 만든다."""
    target_type = ctx.get("target_type") or "instance"
    instance = ctx.get("instance") or {}
    cluster = ctx.get("cluster") or {}
    instance_id = instance.get("id") or (ctx.get("identifier") if target_type == "instance" else None)
    cluster_id = cluster.get("id") or instance.get("parent_cluster_id")
    family = _family(ctx.get("engine"))
    meta: Dict[str, Any] = {
        "service": "rds", "engine_family": family,
        "instance_exports": None, "cluster_exports": None, "errors": [],
    }
    entries: List[Dict[str, Any]] = []

    instance_exports: Optional[List[str]] = None
    cluster_exports: Optional[List[str]] = None

    if instance_id:
        ok, data, failure = invoke("rds", "describe_db_instances", DBInstanceIdentifier=instance_id)
        records = (data or {}).get("DBInstances") if ok else None
        if ok and records:
            instance_exports = sorted(
                t for t in (records[0].get("EnabledCloudwatchLogsExports") or [])
                if isinstance(t, str) and _LOG_TYPE_RE.match(t))
            meta["instance_exports"] = instance_exports
        elif ok:
            # 성공했는데 목록이 비었다 = '내보내기 없음'이 아니라 '대상 미확인'이다.
            meta["errors"].append({"call": "rds:DescribeDBInstances",
                                   "status": DISCOVERY_FAILED,
                                   "error_code": "EmptyDescribeResult"})
        else:
            meta["errors"].append({"call": "rds:DescribeDBInstances", **failure})
    if cluster_id:
        ok, data, failure = invoke("rds", "describe_db_clusters", DBClusterIdentifier=cluster_id)
        records = (data or {}).get("DBClusters") if ok else None
        if ok and records:
            cluster_exports = sorted(
                t for t in (records[0].get("EnabledCloudwatchLogsExports") or [])
                if isinstance(t, str) and _LOG_TYPE_RE.match(t))
            meta["cluster_exports"] = cluster_exports
        elif ok:
            meta["errors"].append({"call": "rds:DescribeDBClusters",
                                   "status": DISCOVERY_FAILED,
                                   "error_code": "EmptyDescribeResult"})
        else:
            meta["errors"].append({"call": "rds:DescribeDBClusters", **failure})

    documented = set(RDS_DOCUMENTED_TYPES.get(family, ()))
    member_ids = sorted({m.get("instance") for m in (cluster.get("members") or []) if m.get("instance")})

    def add_enabled(exports: List[str], level: str) -> None:
        source_id = cluster_id if level == "cluster" else instance_id
        for log_type in exports:
            group = rds_log_group("cluster" if level == "cluster" else "instance", source_id, log_type)
            extra: Dict[str, Any] = {}
            if level == "cluster" and target_type == "instance" and instance_id:
                # Aurora 멤버 대상: 클러스터 그룹에는 형제 멤버 스트림도 있다 → 멤버로 한정해야 한다.
                selection = {"mode": "member_exact", "member_id": instance_id,
                             "member_ids_known": member_ids or [instance_id]}
                scope = "cluster_group_member_scoped"
                extra["attribution"] = "member_scoped_streams_only"
            elif level == "cluster":
                selection = {"mode": "all_streams_in_group"}
                scope = "cluster_all_members"
                extra["attribution"] = "cluster_wide_target_is_cluster"
            else:
                selection = {"mode": "all_streams_in_group"}
                scope = "instance_dedicated"
                extra["attribution"] = "instance_dedicated_group"
            entries.append(_entry(
                group, log_type, scope=scope, documented=log_type in documented,
                discovery_source=f"rds:EnabledCloudwatchLogsExports:{level}",
                stream_selection=selection, export_enabled=True, export_level=level,
                **extra))
            if family == "postgresql" and log_type == "postgresql":
                entries[-1]["unified_subtypes"] = list(PG_UNIFIED_SUBTYPES)
                entries[-1]["unified_note"] = (
                    "postgresql group mixes error/slow/lock/audit; subtype comes from "
                    "per-event classification, not from a separate log type")

    if instance_exports:
        add_enabled(instance_exports, "instance")
    if cluster_exports:
        add_enabled(cluster_exports, "cluster")

    enabled_types = set(instance_exports or []) | set(cluster_exports or [])
    # '확인됨'은 describe 가 성공하고 레코드가 있었을 때만이다. 적용 가능한 레벨 중 '하나라도'
    # 미확인이면 export 상태는 불명이다 — 다른 레벨이 성공했어도 'export_disabled' 로 단정하지
    # 않는다(예: 인스턴스 조회 성공 + 클러스터 조회 권한 거부인 Aurora 멤버).
    unresolved: List[str] = []
    if instance_id and instance_exports is None:
        unresolved.append("instance")
    if cluster_id and cluster_exports is None:
        unresolved.append("cluster")
    if not instance_id and not cluster_id:
        unresolved.append("no_identifier_in_context")
    meta["export_levels_unresolved"] = unresolved
    lookup_failed = bool(unresolved)
    for log_type in sorted(documented - enabled_types):
        if lookup_failed:
            entries.append(_entry(
                None, log_type, scope="unknown", status=DISCOVERY_FAILED,
                reason="export_state_unknown_describe_failed",
                discovery_source="rds:describe_failed",
                export_levels_unresolved=list(unresolved)))
        else:
            entries.append(_entry(
                None, log_type, scope="not_applicable", status=EXPORT_DISABLED,
                reason="log_type_not_in_EnabledCloudwatchLogsExports",
                discovery_source="rds:EnabledCloudwatchLogsExports", export_enabled=False))
    if family == "unknown":
        meta["engine_family_note"] = "engine family unrecognized; only enabled exports are used"
    return entries, meta


def discover_elasticache(invoke, ctx: Dict[str, Any], override: Optional[Dict[str, Any]],
                         scope_cfg: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """LogDeliveryConfigurations 의 '실제' 대상만 쓴다. 그룹 이름을 합성하지 않는다."""
    target_type = ctx.get("target_type") or "node"
    identifier = ctx.get("identifier")
    cluster = ctx.get("cluster") or {}
    meta: Dict[str, Any] = {"service": "elasticache", "delivery": [], "errors": []}
    entries: List[Dict[str, Any]] = []

    allowlist = set()
    if target_type == "node" and identifier:
        allowlist.add(identifier)
    else:
        for member in cluster.get("members") or []:
            if member.get("instance"):
                allowlist.add(member["instance"])
    for member in (override or {}).get("members_allowlist", []) or []:
        allowlist.add(member)

    configs: Optional[List[Dict[str, Any]]] = None
    if target_type == "node":
        ok, data, failure = invoke("elasticache", "describe_cache_clusters", CacheClusterId=identifier)
        records = (data or {}).get("CacheClusters") if ok else None
        if ok and records:
            configs = records[0].get("LogDeliveryConfigurations") or []
        elif ok:
            meta["errors"].append({"call": "elasticache:DescribeCacheClusters",
                                   "status": DISCOVERY_FAILED, "error_code": "EmptyDescribeResult"})
        else:
            meta["errors"].append({"call": "elasticache:DescribeCacheClusters", **failure})
    else:
        ok, data, failure = invoke("elasticache", "describe_replication_groups",
                                   ReplicationGroupId=cluster.get("id") or identifier)
        records = (data or {}).get("ReplicationGroups") if ok else None
        if ok and records:
            configs = records[0].get("LogDeliveryConfigurations") or []
        elif ok:
            meta["errors"].append({"call": "elasticache:DescribeReplicationGroups",
                                   "status": DISCOVERY_FAILED, "error_code": "EmptyDescribeResult"})
        else:
            meta["errors"].append({"call": "elasticache:DescribeReplicationGroups", **failure})

    if configs is None:
        for log_type in ELASTICACHE_DOCUMENTED_TYPES:
            entries.append(_entry(None, log_type, scope="unknown", status=DISCOVERY_FAILED,
                                  reason="log_delivery_state_unknown_describe_failed",
                                  discovery_source="elasticache:describe_failed"))
        return entries, meta

    seen_types = set()
    for config in configs:
        if not isinstance(config, dict):
            continue
        flags: Dict[str, Any] = {}
        log_type = _bounded_token(config.get("LogType"), _LOG_TYPE_RE, "log_type", flags)
        if log_type is None:
            entries.append(_entry(None, UNRECOGNIZED, scope="not_applicable", status=UNSUPPORTED,
                                  reason="log_type_shape_rejected", documented=False,
                                  discovery_source="elasticache:LogDeliveryConfigurations"))
            continue
        seen_types.add(log_type)
        destination_type = _bounded_enum(
            config.get("DestinationType"), EC_DESTINATION_TYPES, "destination_type", flags)
        status_value = _bounded_enum(config.get("Status"), EC_DELIVERY_STATUSES, "delivery_status", flags)
        log_format = _bounded_enum(config.get("LogFormat"), EC_LOG_FORMATS, "log_format", flags)
        details = (config.get("DestinationDetails") or {}).get("CloudWatchLogsDetails") or {}
        group = _bounded_token(details.get("LogGroup"), _GROUP_NAME_RE, "log_group", flags)
        meta["delivery"].append({
            "log_type": log_type, "destination_type": destination_type,
            "status": status_value, "log_format": log_format,
            "log_group_present": bool(group), **flags,
        })
        documented = log_type in ELASTICACHE_DOCUMENTED_TYPES
        common = {
            "documented": documented,
            "discovery_source": "elasticache:LogDeliveryConfigurations",
            "delivery_status": status_value,
            "destination_type": destination_type,
            "log_format": log_format,
            **flags,
        }
        if destination_type is None:
            entries.append(_entry(None, log_type, scope="not_applicable", status=DELIVERY_ERROR,
                                  reason="destination_type_unrecognized", **common))
            continue
        if destination_type != "cloudwatch-logs":
            entries.append(_entry(None, log_type, scope="not_applicable",
                                  status=DELIVERY_NOT_CLOUDWATCH,
                                  reason="destination_is_not_cloudwatch_logs", **common))
            continue
        if not group:
            entries.append(_entry(None, log_type, scope="not_applicable", status=DELIVERY_ERROR,
                                  reason="cloudwatch_destination_without_log_group_name",
                                  **common))
            continue
        if status_value in ("enabling", "modifying"):
            entries.append(_entry(group, log_type, scope="pending", status=DELIVERY_PENDING,
                                  reason=f"delivery_status_{status_value}", **common))
            continue
        if status_value in ("disabling", "deleting"):
            entries.append(_entry(group, log_type, scope="pending", status=DELIVERY_DELETING,
                                  reason=f"delivery_status_{status_value}", **common))
            continue
        if status_value is None:
            entries.append(_entry(group, log_type, scope="pending", status=DELIVERY_ERROR,
                                  reason="delivery_status_unrecognized", **common))
            continue
        if status_value not in ("active", "enabled"):
            entries.append(_entry(group, log_type, scope="pending", status=DELIVERY_ERROR,
                                  reason=f"delivery_status_{status_value}", **common))
            continue
        entries.append(_entry(
            group, log_type, scope="shared_group_locally_filtered",
            stream_selection={"mode": "all_streams_in_group"},
            attribution="record_identity_must_match_allowlist",
            identity_allowlist=sorted(allowlist),
            **common))

    for log_type in ELASTICACHE_DOCUMENTED_TYPES:
        if log_type not in seen_types:
            entries.append(_entry(None, log_type, scope="not_applicable", status=DELIVERY_MISSING,
                                  reason="no_log_delivery_configuration_for_log_type",
                                  discovery_source="elasticache:LogDeliveryConfigurations"))
    return entries, meta


def discover_dynamodb(ctx: Dict[str, Any], override: Optional[Dict[str, Any]]
                      ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """DynamoDB 는 엔진 로그가 없다. CloudTrail 은 '정확한 그룹 매핑'이 있을 때만."""
    entries = [_entry(None, "engine", scope="not_applicable", status=UNSUPPORTED,
                      reason="dynamodb_has_no_engine_log_stream",
                      discovery_source="service_capability")]
    meta: Dict[str, Any] = {"service": "dynamodb"}
    trail_group = (override or {}).get("cloudtrail_log_group")
    if trail_group:
        entries.append(_entry(
            trail_group, "cloudtrail", scope="shared_group_locally_filtered",
            discovery_source="config:servers[].cloudtrail_log_group",
            attribution="event_must_match_dynamodb_event_source_and_table_identity",
            identity_validation={"event_source": "dynamodb.amazonaws.com",
                                 "table_name": ctx.get("identifier")}))
    else:
        meta["cloudtrail"] = ("no explicit cloudtrail_log_group mapping; generic CloudTrail groups "
                              "are never queried")
    return entries, meta


def discover_explicit(ctx: Dict[str, Any], override: Optional[Dict[str, Any]],
                      scope_cfg: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """EC2/온프레미스/ODB 등: 사전 전달(pre-forwarded)된 그룹을 설정에 명시해야 한다."""
    mappings = (override or {}).get("log_groups") or []
    meta: Dict[str, Any] = {"service": ctx.get("service") or "unknown",
                            "explicit_mappings": len(mappings)}
    if not mappings:
        return [_entry(None, "engine", scope="not_applicable", status=MAPPING_REQUIRED,
                       reason="explicit_server_log_group_mapping_required_for_this_service",
                       discovery_source="config:servers[].log_groups")], meta
    entries = []
    for mapping in mappings:
        if mapping["scope"] == "dedicated":
            entries.append(_entry(
                mapping["log_group"], mapping["log_type"], scope="dedicated_declared",
                discovery_source="config:servers[].log_groups",
                stream_selection={"mode": "all_streams_in_group"},
                attribution="operator_declared_dedicated_group"))
        else:
            entries.append(_entry(
                mapping["log_group"], mapping["log_type"], scope="shared_exact_streams",
                discovery_source="config:servers[].log_groups",
                stream_selection={"mode": "exact", "names": list(mapping["stream_names"])},
                attribution="operator_declared_exact_streams"))
    return entries, meta


def apply_config_filters(entries: List[Dict[str, Any]], override: Optional[Dict[str, Any]],
                         explicit_mappings_present: bool = False) -> List[Dict[str, Any]]:
    """include/exclude 와 명시 그룹 매핑을 적용한다(정확 일치 오버라이드만).

    의미 정의
    - include_log_types: '탐색으로 발견된' 항목에만 적용되는 허용목록이다. 비어 있으면 전부 허용.
    - exclude_log_types: 거부목록이며 가장 강하다. 탐색 항목이든 운영자 명시 매핑이든 모두 제외한다.
    - servers[].log_groups(명시 매핑): 운영자가 직접 선언한 '의도'다. include 목록에 없더라도
      수집한다(명시가 암묵 허용목록보다 강함). 단 exclude 에 걸리면 수집하지 않는다.
    """
    include = set((override or {}).get("include_log_types", []) or [])
    exclude = set((override or {}).get("exclude_log_types", []) or [])
    result = []
    for entry in entries:
        log_type = entry["log_type"]
        if log_type in exclude:  # 거부목록이 가장 강하다
            entry = dict(entry, status=EXCLUDED_BY_CONFIG, reason="in_exclude_log_types")
        elif include and log_type not in include:
            entry = dict(entry, status=EXCLUDED_BY_CONFIG, reason="not_in_include_log_types")
        result.append(entry)
    for mapping in (override or {}).get("log_groups", []) or []:
        if any(e["log_group"] == mapping["log_group"] and e["log_type"] == mapping["log_type"]
               for e in result):
            continue
        if mapping["log_type"] in exclude:
            result.append(_entry(
                mapping["log_group"], mapping["log_type"], scope="not_applicable",
                status=EXCLUDED_BY_CONFIG, reason="in_exclude_log_types_overrides_explicit_mapping",
                discovery_source="config:servers[].log_groups"))
            continue
        if mapping["scope"] == "dedicated":
            result.append(_entry(
                mapping["log_group"], mapping["log_type"], scope="dedicated_declared",
                discovery_source="config:servers[].log_groups",
                attribution="operator_declared_dedicated_group"))
        else:
            result.append(_entry(
                mapping["log_group"], mapping["log_type"], scope="shared_exact_streams",
                discovery_source="config:servers[].log_groups",
                stream_selection={"mode": "exact", "names": list(mapping["stream_names"])},
                attribution="operator_declared_exact_streams"))
    return result


def sort_entries(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """결정적 순서: 조회 대상(status 미정) 우선, 그다음 그룹명/타입."""
    return sorted(entries, key=lambda e: (e.get("status") is not None,
                                          e.get("log_group") or "~",
                                          e.get("log_type") or ""))
