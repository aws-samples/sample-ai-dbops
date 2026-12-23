"""대상 정체성 해석 + **전용** 리소스 판별.

정체성은 대상 객체에 적혀 있는 것에서만 온다(주석 우선, 레거시 라벨 차선). 실행 중인
프로세스의 주변 환경(현재 계정/리전/기본 프로필)에서 유추하지 않는다 — 그게 다른 계정의
살아있는 DB 를 NotFound 로 오판하는 1순위 경로다.

전용 리소스는 **이름 규칙으로 추측하지 않는다**. 살아있는 Deployment 의 pod 스펙이 실제로
참조하는 Secret/ConfigMap, 그리고 그 pod 라벨을 정확히 선택하는 Service/PDB 만 후보다.
그중 다른 Deployment/Service 가 함께 참조하는 것은 공유로 분류해 보존한다.
"""
from __future__ import annotations

from . import identity as ident

ANN_PREFIX = "dbops.db-monitoring/"
ANN_IDENTITY_VERSION = ANN_PREFIX + "identity-version"
ANN_ACCOUNT_ID = ANN_PREFIX + "account-id"
ANN_REGION = ANN_PREFIX + "region"
ANN_RESOURCE_KIND = ANN_PREFIX + "resource-kind"
ANN_DB_IDENTITY = ANN_PREFIX + "db-identity"
ANN_ENGINE = ANN_PREFIX + "engine"
ANN_ADOPTED_BY = ANN_PREFIX + "adopted-by"
ANN_ADOPTED_AT = ANN_PREFIX + "adopted-at"
IDENTITY_VERSION = "1"

RESOURCE_KINDS = ("rds_cluster", "rds_instance", "elasticache_replication_group",
                  "elasticache_cluster", "dynamodb_table")

LEGACY_ACCOUNT_LABELS = ("account-id", "account_id")
LEGACY_REGION_LABELS = ("region",)
LEGACY_DB_INSTANCE_LABELS = ("db-instance", "db_instance")
# WORKSHOP 변종은 db.engine 을 쓴다.
LEGACY_ENGINE_LABELS = ("db-engine", "db.engine", "db_engine", "engine")

ENGINE_ALIASES = {"postgres": "postgresql", "postgresql": "postgresql",
                  "aurora-postgresql": "aurora-postgresql", "aurora-mysql": "aurora-mysql",
                  "mysql": "mysql", "mariadb": "mysql",
                  "sqlserver": "sqlserver", "sqlserver-ee": "sqlserver",
                  "sqlserver-se": "sqlserver", "sqlserver-ex": "sqlserver",
                  "sqlserver-web": "sqlserver", "mssql": "sqlserver",
                  "oracle": "oracle", "oracle-ee": "oracle", "oracle-se2": "oracle",
                  "redis": "redis", "valkey": "valkey", "dynamodb": "dynamodb"}

CLASS_AWS = "aws_discovery"
CLASS_MANUAL = "manual"
CLASS_FOREIGN = "foreign"


def normalize_engine(value: str) -> str:
    return ENGINE_ALIASES.get(str(value or "").strip().lower(), str(value or "").strip().lower())


def _meta(obj: dict) -> dict:
    return (obj.get("metadata") or {})


def _labels(obj: dict) -> dict:
    return (_meta(obj).get("labels") or {})


def _annotations(obj: dict) -> dict:
    return (_meta(obj).get("annotations") or {})


def _first(mapping: dict, keys) -> str:
    for key in keys:
        value = str(mapping.get(key) or "").strip()
        if value:
            return value
    return ""


def classify(deployment_obj: dict) -> str:
    labels = _labels(deployment_obj)
    if ident.is_manual_object(labels):
        return CLASS_MANUAL
    if labels.get(ident.LABEL_MANAGED_BY) == ident.MANAGED_BY_DISCOVERY:
        return CLASS_AWS
    return CLASS_FOREIGN


def pod_template(deployment_obj: dict) -> dict:
    return ((deployment_obj.get("spec") or {}).get("template") or {})


def pod_labels(deployment_obj: dict) -> dict:
    return ((pod_template(deployment_obj).get("metadata") or {}).get("labels") or {})


def referenced_objects(deployment_obj: dict) -> dict:
    """pod 스펙이 **실제로 참조**하는 Secret/ConfigMap 이름 집합.

    volumes, envFrom, env[].valueFrom, imagePullSecrets, serviceAccount 까지 본다. 이름 규칙이
    repo 마다 다르므로(WORKSHOP: engine-credentials-<endpointhash>, redis-credentials-<id>)
    참조 기반이 유일하게 정확한 출처다.
    """
    secrets, configmaps = set(), set()
    spec = (pod_template(deployment_obj).get("spec") or {})
    for volume in (spec.get("volumes") or []):
        secret = (volume.get("secret") or {}).get("secretName")
        if secret:
            secrets.add(str(secret))
        configmap = (volume.get("configMap") or {}).get("name")
        if configmap:
            configmaps.add(str(configmap))
        for source in ((volume.get("projected") or {}).get("sources") or []):
            if (source.get("secret") or {}).get("name"):
                secrets.add(str(source["secret"]["name"]))
            if (source.get("configMap") or {}).get("name"):
                configmaps.add(str(source["configMap"]["name"]))
    containers = list(spec.get("containers") or []) + list(spec.get("initContainers") or [])
    for container in containers:
        for entry in (container.get("envFrom") or []):
            if (entry.get("secretRef") or {}).get("name"):
                secrets.add(str(entry["secretRef"]["name"]))
            if (entry.get("configMapRef") or {}).get("name"):
                configmaps.add(str(entry["configMapRef"]["name"]))
        for entry in (container.get("env") or []):
            source = entry.get("valueFrom") or {}
            if (source.get("secretKeyRef") or {}).get("name"):
                secrets.add(str(source["secretKeyRef"]["name"]))
            if (source.get("configMapKeyRef") or {}).get("name"):
                configmaps.add(str(source["configMapKeyRef"]["name"]))
    for entry in (spec.get("imagePullSecrets") or []):
        if entry.get("name"):
            # 이미지 풀 시크릿은 거의 항상 네임스페이스 공용이다 → 참조는 기록하되 공유로 본다.
            secrets.add(str(entry["name"]))
    return {"secrets": secrets, "configmaps": configmaps}


def selects(selector: dict, labels: dict) -> bool:
    """equality 셀렉터가 pod 라벨을 선택하는가. 빈 셀렉터는 '선택하지 않음' 으로 본다."""
    if not selector:
        return False
    for key, value in selector.items():
        if str(labels.get(key)) != str(value):
            return False
    return True


def resolve(deployment_obj: dict, *, namespace: str) -> dict:
    """Deployment → 정체성. ``blocked`` 가 True 면 어떤 파괴적 조치도 하지 않는다."""
    meta = _meta(deployment_obj)
    annotations = _annotations(deployment_obj)
    labels = _labels(deployment_obj)
    resolved = {
        "namespace": str(meta.get("namespace") or namespace),
        "deployment": str(meta.get("name") or ""),
        "deployment_uid": str(meta.get("uid") or ""),
        "resource_version": str(meta.get("resourceVersion") or ""),
        "labels": dict(labels),
        "annotations": dict(annotations),
        "pod_labels": dict(pod_labels(deployment_obj)),
        "classification": classify(deployment_obj),
        "identity_source": "",
        "engine": "", "db_identity": "", "account_id": "", "region": "", "resource_kind": "",
        "adoptable": False,
        "blocked": True, "block_reason": "adoption_required", "block_detail": "",
        "retiring_annotation": str(annotations.get(ident.ANNOTATION_RETIRING) or ""),
    }
    if resolved["classification"] == CLASS_MANUAL:
        resolved["block_reason"] = "manual_target"
        resolved["block_detail"] = (
            "the exporter is manually registered (managed-by=dbops-manual or source=manual); "
            "automatic retirement never applies to it and it cannot be adopted")
        return resolved
    if resolved["classification"] == CLASS_FOREIGN:
        resolved["block_reason"] = "adoption_required"
        resolved["block_detail"] = (
            "the exporter does not carry managed-by=auto-discovery (initial platform deployments "
            "are labelled managed-by=deploy-sh); this engine cannot prove ownership of it, it is "
            "PROTECTED, and it is deliberately NOT adoptable - remove it with the tooling that "
            "created it")
        return resolved

    if annotations.get(ANN_IDENTITY_VERSION) == IDENTITY_VERSION:
        resolved["identity_source"] = "annotations"
        resolved["account_id"] = str(annotations.get(ANN_ACCOUNT_ID) or "").strip()
        resolved["region"] = str(annotations.get(ANN_REGION) or "").strip()
        resolved["db_identity"] = str(annotations.get(ANN_DB_IDENTITY) or "").strip()
        resolved["engine"] = normalize_engine(annotations.get(ANN_ENGINE) or "")
        kind = str(annotations.get(ANN_RESOURCE_KIND) or "").strip()
        if kind and kind not in RESOURCE_KINDS:
            resolved["block_reason"] = "identity_unresolved"
            resolved["block_detail"] = "resource-kind " + repr(kind) + " is not a known kind"
            return resolved
        resolved["resource_kind"] = kind
    else:
        # 레거시: 주석이 없는 과거 자원. 라벨에서 읽고 resource_kind 는 비워 둔다 → 엔진의
        # 모든 후보 API 가 각자의 NotFound 를 돌려줘야만 삭제 근거가 된다.
        resolved["identity_source"] = "legacy_labels"
        resolved["account_id"] = _first(labels, LEGACY_ACCOUNT_LABELS)
        resolved["region"] = _first(labels, LEGACY_REGION_LABELS)
        resolved["db_identity"] = _first(labels, LEGACY_DB_INSTANCE_LABELS)
        resolved["engine"] = normalize_engine(_first(labels, LEGACY_ENGINE_LABELS))

    missing = []
    if not ident.UID_RE.fullmatch(resolved["deployment_uid"]):
        missing.append("deployment uid")
    if not ident.ACCOUNT_ID_RE.fullmatch(resolved["account_id"]):
        missing.append("account id")
    if not ident.REGION_RE.fullmatch(resolved["region"]):
        missing.append("region")
    if not resolved["db_identity"]:
        missing.append("db identifier")
    if not resolved["engine"]:
        missing.append("engine")
    if missing:
        resolved["block_reason"] = "adoption_required"
        resolved["adoptable"] = True
        resolved["block_detail"] = (
            "this auto-discovery exporter has no provable " + ", ".join(missing) + " recorded on "
            "the object; account/region are never derived from the ambient environment. An "
            "operator can run `adopt` with reviewed values (adoption records identity only and "
            "deletes nothing), or leave the target protected")
        return resolved

    resolved["blocked"] = False
    resolved["block_reason"] = ""
    return resolved


def identity_annotations(*, account_id: str, region: str, db_identity: str, engine: str,
                         resource_kind: str = "", adopted_by: str = "",
                         adopted_at: str = "") -> dict:
    annotations = {ANN_IDENTITY_VERSION: IDENTITY_VERSION, ANN_ACCOUNT_ID: account_id,
                   ANN_REGION: region, ANN_DB_IDENTITY: db_identity,
                   ANN_ENGINE: normalize_engine(engine)}
    if resource_kind:
        annotations[ANN_RESOURCE_KIND] = resource_kind
    if adopted_by:
        annotations[ANN_ADOPTED_BY] = adopted_by
    if adopted_at:
        annotations[ANN_ADOPTED_AT] = adopted_at
    return annotations


def binding_failure(obj: dict, *, deployment: str, pod_label_values: dict,
                    db_identity: str, account_id: str, region: str) -> str:
    """**양성(positive) 정확 결속** 검사. 비어 있지 않은 근거가 하나 이상 있어야 통과한다.

    managed-by=auto-discovery 만으로는 통과하지 못한다. 그 라벨은 네임스페이스의 거의 모든
    exporter 자원에 붙어 있어 '이름이 비슷하다' 와 사실상 같기 때문이다.
    """
    labels = _labels(obj)
    if labels.get(ident.LABEL_MANAGED_BY) != ident.MANAGED_BY_DISCOVERY:
        return ("managed-by=" + repr(labels.get(ident.LABEL_MANAGED_BY)) + " is not "
                + repr(ident.MANAGED_BY_DISCOVERY))
    # 모순되는 라벨은 즉시 거부한다.
    for keys, expected, what in ((LEGACY_DB_INSTANCE_LABELS, db_identity, "db-instance"),
                                 (LEGACY_ACCOUNT_LABELS, account_id, "account-id"),
                                 (LEGACY_REGION_LABELS, region, "region")):
        seen = _first(labels, keys)
        if seen and expected and seen != expected:
            return what + " label " + repr(seen) + " does not match " + repr(expected)
    # 결속 라벨이 **다른** 배포를 가리키면 그 즉시 거부한다. 멤버별 exporter 여럿이 같은 DB
    # 정체성을 공유할 수 있으므로, 계정/리전/DB 3종이 일치한다는 사실은 반증이 되지 못한다.
    for key in (ident.LABEL_DEPLOYMENT_BINDING, ident.LABEL_TARGET_ID):
        seen = str(labels.get(key) or "")
        if seen and seen != deployment:
            return (key + " label " + repr(seen) + " binds this object to a different deployment "
                    "than " + repr(deployment))
    positive = []
    if labels.get(ident.LABEL_DEPLOYMENT_BINDING) == deployment:
        positive.append(ident.LABEL_DEPLOYMENT_BINDING + "=" + deployment)
    if labels.get(ident.LABEL_TARGET_ID) == deployment:
        positive.append(ident.LABEL_TARGET_ID + "=" + deployment)
    target = str(labels.get("target") or "")
    if target and pod_label_values.get("target") == target:
        positive.append("target=" + target + " equals the pod label")
    seen_db = _first(labels, LEGACY_DB_INSTANCE_LABELS)
    seen_account = _first(labels, LEGACY_ACCOUNT_LABELS)
    seen_region = _first(labels, LEGACY_REGION_LABELS)
    if seen_db and seen_db == db_identity and seen_account == account_id \
            and seen_region == region:
        positive.append("the complete db-instance/account-id/region identity matches exactly")
    if not positive:
        return ("no positive exact binding to " + repr(deployment) + " (needs "
                + ident.LABEL_DEPLOYMENT_BINDING + "=<deployment>, "
                + ident.LABEL_TARGET_ID + "=<deployment>, a matching target pod label, or the "
                "complete exact db-instance/account-id/region identity); name similarity is "
                "never accepted")
    return ""


def shared_reason(obj: dict) -> str:
    """객체 자체의 속성으로 보는 공유 판정(참조 기반 공유는 ``shared_by_reference``)."""
    labels = _labels(obj)
    if labels.get("secret-scope") == "rg-shared":
        return ("the Secret is shared by every node of the ElastiCache replication group "
                "(secret-scope=rg-shared)")
    if ident.is_manual_object(labels):
        return "the object is owned by a manual registration"
    protected = ident.protected_reason(str(_meta(obj).get("name") or ""))
    if protected:
        return protected
    return ""


def workload_name(obj: dict) -> str:
    meta = _meta(obj)
    kind = str(meta.get("dbops_workload_kind") or "deployments")
    return kind.rstrip("s") + "/" + str(meta.get("name") or "")


def shared_by_reference(kind: str, name: str, *, deployment: str, other_workloads: list,
                        selector_objects: list, pod_label_values: dict) -> str:
    """**다른** 워크로드가 함께 쓰는 자원이면 공유다 → 보존하고, 정리 완료라고 말하지 않는다.

    ``other_workloads`` 는 Deployment 뿐 아니라 StatefulSet/DaemonSet/ReplicaSet/Job/CronJob/
    독립 Pod 까지 정규화해 넘긴다(한 종류라도 빠지면 공용 Secret 을 전용으로 오판한다).
    목록이 불완전한 경우의 '증명 불가 → 보존' 판단은 호출자(controller)가 한다.
    """
    if kind in ("secrets", "configmaps"):
        for other in other_workloads:
            refs = referenced_objects(other)
            bucket = refs["secrets"] if kind == "secrets" else refs["configmaps"]
            if name in bucket:
                return "referenced by the pod spec of " + workload_name(other) + "; preserved as shared"
        return ""
    if kind in ("services", "poddisruptionbudgets"):
        for obj in selector_objects:
            if str(_meta(obj).get("name") or "") != name:
                continue
            spec = (obj.get("spec") or {})
            selector = spec.get("selector") or {}
            if isinstance(selector, dict) and isinstance(selector.get("matchLabels"), dict):
                selector = selector["matchLabels"]
            if not isinstance(selector, dict):
                continue
            for other in other_workloads:
                if selects(selector, pod_labels(other)):
                    return ("it also selects the pods of " + workload_name(other)
                            + "; preserved as shared")
    return ""


def dedicated_candidates(deployment_obj: dict, *, services: list, pdbs: list) -> list:
    """이 Deployment 전용 자원 후보. 참조/선택 기반으로만 만든다(이름 규칙 아님)."""
    name = str(_meta(deployment_obj).get("name") or "")
    labels = pod_labels(deployment_obj)
    candidates = []
    for service in services:
        selector = ((service.get("spec") or {}).get("selector") or {})
        if selects(selector, labels):
            candidates.append({"kind": "services",
                               "name": str(_meta(service).get("name") or ""),
                               "evidence": "its selector exactly matches this exporter's pods"})
    for pdb in pdbs:
        selector = (((pdb.get("spec") or {}).get("selector") or {}).get("matchLabels") or {})
        if selects(selector, labels):
            candidates.append({"kind": "poddisruptionbudgets",
                               "name": str(_meta(pdb).get("name") or ""),
                               "evidence": "its matchLabels exactly match this exporter's pods"})
    refs = referenced_objects(deployment_obj)
    for secret in sorted(refs["secrets"]):
        candidates.append({"kind": "secrets", "name": secret,
                           "evidence": "referenced by this exporter's pod spec"})
    for configmap in sorted(refs["configmaps"]):
        candidates.append({"kind": "configmaps", "name": configmap,
                           "evidence": "referenced by this exporter's pod spec"})
    candidates.append({"kind": "deployments", "name": name, "evidence": "the exporter itself"})
    return candidates
