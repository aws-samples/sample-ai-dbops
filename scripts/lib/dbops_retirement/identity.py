"""결정적 식별자 — marker 이름, 라벨/주석 키, 검증 정규식, 보호 리소스 판정.

순수 함수뿐이다(네트워크·파일·subprocess 접근 없음). manual 등록 측과 AWS 정리 측이
**같은 이름을 계산**해야 하므로 해시 규칙은 이 파일 하나에만 존재한다.
"""
from __future__ import annotations

import hashlib
import re

SCHEMA_VERSION = "1"

MARKER_NAME_PREFIX = "dbops-retire-"
MARKER_HASH_LENGTH = 12

SOURCE_MANUAL = "manual_selfmanaged"
SOURCE_AWS = "aws_discovery"
SOURCES = (SOURCE_MANUAL, SOURCE_AWS)

STATE_ACTIVE = "active"
STATE_RETIRING = "retiring"
STATE_RETIRED = "retired"
MARKER_STATES = (STATE_RETIRING, STATE_RETIRED)

# 조정(coordination)은 **공유 DynamoDB 리스 하나뿐**이다. '복구가 없다고 선언만 한' 우회
# 경로는 의도적으로 존재하지 않는다 — 선언은 증명이 아니고, 나중에 복구를 켜면 그 선언이
# 조용히 거짓이 되기 때문이다. 리스를 못 잡으면 쓰기를 하지 않는다(보고 전용으로 남는다).
COORDINATION_DDB = "dynamodb"
COORDINATIONS = (COORDINATION_DDB,)

LABEL_MANAGED_BY = "managed-by"
LABEL_MARKER_KIND = "dbops-marker-kind"
LABEL_SOURCE = "dbops-source"
LABEL_STATE = "dbops-state"
LABEL_TARGET_ID = "dbops-target-id"

MANAGED_BY_MARKER = "dbops-retirement"
MANAGED_BY_MANUAL = "dbops-manual"
MANAGED_BY_DISCOVERY = "auto-discovery"
MARKER_KIND = "retirement"

# 레거시 manual 라벨(scripts/add-manual-target.sh 가 이미 붙이고 있다). 자동 삭제 제외 판정에
# 이 값도 포함해야 기존 배포가 보호된다.
LEGACY_MANUAL_SOURCE_LABEL = ("source", "manual")

ANNOTATION_RETIRING = "retirement.db-monitoring/retiring"
ANNOTATION_NOTFOUND_SINCE = "discovery.db-monitoring/notfound-since"

DNS1123_LABEL = re.compile(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?\Z")
DNS1123_SUBDOMAIN = re.compile(r"[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?\Z")
UID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
ACCOUNT_ID_RE = re.compile(r"[0-9]{12}\Z")
REGION_RE = re.compile(r"[a-z]{2}(-[a-z]+)+-[0-9]\Z")
RFC3339_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\Z")

DELETABLE_KINDS = ("deployments", "services", "configmaps", "secrets",
                   "poddisruptionbudgets")
KIND_SINGULAR = {"deployments": "deployment", "services": "service",
                 "configmaps": "configmap", "secrets": "secret",
                 "poddisruptionbudgets": "poddisruptionbudget"}

# 전용 자원임을 **양성으로** 증명하는 라벨. app 라벨은 WORKSHOP 에서 엔진 단위
# (mysql-exporter 등)이고 Prometheus 셀렉터가 그걸 쓰므로 바꿀 수 없다 → 별도 키를 둔다.
LABEL_DEPLOYMENT_BINDING = "dbops-deployment"

DENIED_NAMESPACES = ("default", "kube-system", "kube-public", "kube-node-lease")

# 어떤 인벤토리가 뭐라고 선언하든 **절대 삭제하지 않는다**. 공유 수집 경로(Prometheus/YACE/
# Grafana/AMP), 서비스 DB, AWS Secrets Manager 원본 동기화 Secret 이 여기에 속한다.
# 이름 패턴 기반이라 과차단 가능성이 있다 — 과차단은 '삭제 거부' 이므로 안전한 방향이다.
PROTECTED_PATTERNS = (
    (re.compile(r"(^|-)prometheus($|-)"), "shared Prometheus"),
    (re.compile(r"(^|-)yace($|-)"), "shared YACE exporter"),
    (re.compile(r"(^|-)cloudwatch-exporter($|-)"), "shared CloudWatch exporter"),
    (re.compile(r"(^|-)grafana($|-)"), "shared Grafana"),
    (re.compile(r"(^|-)alertmanager($|-)"), "shared Alertmanager"),
    (re.compile(r"(^|-)amp($|-)"), "shared AMP wiring"),
    (re.compile(r"(^|-)thanos($|-)"), "shared Thanos"),
    (re.compile(r"service-db"), "service DB"),
    (re.compile(r"(^|-)aiops-service($|-)"), "service DB / AI DBOps service"),
    (re.compile(r"(^|-)dbops-service($|-)"), "service DB / AI DBOps service"),
    (re.compile(r"secretsmanager"), "AWS Secrets Manager source secret"),
    (re.compile(r"(^|-)sm-source($|-)"), "AWS Secrets Manager source secret"),
    (re.compile(r"(^|-)aws-sm($|-)"), "AWS Secrets Manager source secret"),
    (re.compile(r"(^|-)external-secret"), "External Secrets source object"),
    # 엔진 전체가 공유하는 커스텀 수집 ConfigMap — 한 대상의 은퇴가 같은 엔진 모든 대상의 수집을 끊는다.
    (re.compile(r"(^|-)mysql-collectors($|-)"), "engine-wide MySQL collector ConfigMap"),
    (re.compile(r"(^|-)mssql-collectors($|-)"), "engine-wide SQL Server collector ConfigMap"),
    (re.compile(r"(^|-)postgresql-custom-queries($|-)"), "engine-wide PostgreSQL custom query ConfigMap"),
    (re.compile(r"(^|-)oracle-custom-metrics($|-)"), "engine-wide Oracle custom metric ConfigMap"),
    (re.compile(r"(^|-)redis-custom-lua($|-)"), "engine-wide Redis custom Lua ConfigMap"),
)


def deployment_hash(namespace: str, deployment: str) -> str:
    """sha256("<namespace>/<deployment>") 의 앞 12자리 소문자 hex."""
    if not namespace or not deployment:
        raise ValueError("namespace and deployment are both required")
    digest = hashlib.sha256(f"{namespace}/{deployment}".encode("utf-8")).hexdigest()
    return digest[:MARKER_HASH_LENGTH]


def marker_name(namespace: str, deployment: str) -> str:
    """retirement marker ConfigMap 이름. manual/AWS 양측이 이 함수만 쓴다."""
    return MARKER_NAME_PREFIX + deployment_hash(namespace, deployment)


def is_marker_name(name: str) -> bool:
    if not isinstance(name, str) or not name.startswith(MARKER_NAME_PREFIX):
        return False
    tail = name[len(MARKER_NAME_PREFIX):]
    return len(tail) == MARKER_HASH_LENGTH and all(ch in "0123456789abcdef" for ch in tail)


def marker_labels(*, source: str, state: str, target_id: str = "") -> dict:
    labels = {LABEL_MANAGED_BY: MANAGED_BY_MARKER, LABEL_MARKER_KIND: MARKER_KIND,
              LABEL_SOURCE: source, LABEL_STATE: state}
    # 라벨 값은 DNS-1123 보다 느슨하지만 63자/문자 제약이 있다. 안전하지 않으면 라벨을 생략하고
    # data.target_id 로만 식별한다(라벨 거부로 marker 쓰기 자체가 실패하면 안 된다).
    if target_id and DNS1123_LABEL.fullmatch(target_id):
        labels[LABEL_TARGET_ID] = target_id
    return labels


def protected_reason(name: str) -> str | None:
    """삭제 금지 리소스면 사람이 읽을 사유, 아니면 None."""
    if not isinstance(name, str) or not name:
        return "empty resource name"
    if is_marker_name(name):
        return "retirement marker (lifecycle controller owns it)"
    lowered = name.lower()
    for pattern, reason in PROTECTED_PATTERNS:
        if pattern.search(lowered):
            return reason
    return None


def manual_owned_labels(target_id: str) -> dict:
    """manual 등록 측이 자신의 리소스에 붙여야 하는 라벨(계약 MSG A 2항)."""
    return {LABEL_MANAGED_BY: MANAGED_BY_MANUAL, LABEL_TARGET_ID: target_id,
            LABEL_SOURCE: SOURCE_MANUAL}


def is_manual_object(labels: dict | None) -> bool:
    """자동 정리 경로가 **반드시** 건너뛰어야 하는 manual 소유 객체 판정."""
    labels = labels or {}
    if labels.get(LABEL_MANAGED_BY) == MANAGED_BY_MANUAL:
        return True
    if labels.get(LABEL_SOURCE) == SOURCE_MANUAL:
        return True
    legacy_key, legacy_value = LEGACY_MANUAL_SOURCE_LABEL
    return labels.get(legacy_key) == legacy_value
