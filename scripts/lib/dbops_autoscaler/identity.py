"""결정적 식별자와 검증 정규식. 순수 함수뿐이다(네트워크·파일·subprocess 없음).

이름 계산이 이 파일 하나에만 있으므로 plan 이 만들 이름과 apply 가 찾을 이름이 갈라질 수 없다.
"""
from __future__ import annotations

import hashlib
import re

SCHEMA_VERSION = "1"

MANAGED_BY = "dbops-autoscaler"
COMPONENT = "cluster-autoscaler"

# 업스트림 샘플과 같은 객체 이름을 쓴다. 같은 이름의 **우리 것이 아닌** 객체를 만나면
# 덮어쓰지 않고 거부한다(소유권 증명은 라벨로 한다).
SA_NAME = "cluster-autoscaler"
DEPLOYMENT_NAME = "cluster-autoscaler"
CLUSTER_ROLE_NAME = "cluster-autoscaler"
CLUSTER_ROLE_BINDING_NAME = "cluster-autoscaler"
ROLE_NAME = "cluster-autoscaler"
ROLE_BINDING_NAME = "cluster-autoscaler"

IMAGE_REPO = "registry.k8s.io/autoscaling/cluster-autoscaler"

LABEL_MANAGED_BY = "app.kubernetes.io/managed-by"
LABEL_NAME = "app.kubernetes.io/name"
LABEL_COMPONENT = "dbops-component"
LABEL_CLUSTER = "dbops-cluster"
LABEL_NODEGROUP = "dbops-nodegroup"
ANNOTATION_SA_ROLE = "eks.amazonaws.com/role-arn"
ANNOTATION_OWNER = "autoscaler.db-monitoring/owned-by"
ANNOTATION_OWNER_CLUSTER = "autoscaler.db-monitoring/cluster"
ANNOTATION_OWNER_NODEGROUP = "autoscaler.db-monitoring/nodegroup"

NODEGROUP_NODE_LABEL = "eks.amazonaws.com/nodegroup"

IAM_TAG_MANAGED_BY = "dbops:managed-by"
IAM_TAG_CLUSTER = "dbops:cluster"
IAM_TAG_NODEGROUP = "dbops:nodegroup"
INLINE_POLICY_NAME = "dbops-cluster-autoscaler-scaleout"

# ASG 에 EKS 가 붙이는 소유 태그. 셋이 모두 우리 클러스터/노드그룹을 가리켜야 '우리 MNG' 다.
ASG_TAG_CLUSTER = "eks:cluster-name"
ASG_TAG_NODEGROUP = "eks:nodegroup-name"


def asg_tag_kubernetes_cluster(cluster_name: str) -> str:
    return "kubernetes.io/cluster/" + cluster_name


ACCOUNT_ID_RE = re.compile(r"[0-9]{12}\Z")
REGION_RE = re.compile(r"[a-z]{2}(-[a-z]+)+-[1-9][0-9]*\Z")
DNS1123_LABEL = re.compile(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?\Z")
# EKS 클러스터/노드그룹 이름 규칙(AWS 문서상 패턴).
CLUSTER_NAME_RE = re.compile(r"[0-9A-Za-z][A-Za-z0-9\-_]{0,99}\Z")
NODEGROUP_NAME_RE = re.compile(r"[0-9A-Za-z][A-Za-z0-9\-_]{0,99}\Z")
# 정확히 v1.<minor>.<patch>. 접미사·floating 태그(latest 포함)는 전부 거부한다.
# major 를 1 로 고정하는 이유: scripts/render-autoscaler-config.py 가 내보내는 계약이
# v1.MINOR.PATCH 이고, CA 는 Kubernetes 1.x 마이너를 따라간다.
IMAGE_TAG_RE = re.compile(r"v(1)\.([0-9]+)\.([0-9]+)\Z")
# EKS 가 보고하는 클러스터 버전은 "1.32" 형태다.
EKS_VERSION_RE = re.compile(r"([0-9]+)\.([0-9]+)(\.[0-9]+)?\Z")
ASG_NAME_RE = re.compile(r"[A-Za-z0-9\-_/.:+=@]{1,255}\Z")
ASG_ARN_RE = re.compile(
    r"arn:(?P<partition>aws[a-z0-9\-]*):autoscaling:(?P<region>[a-z0-9\-]+):"
    r"(?P<account>[0-9]{12}):autoScalingGroup:(?P<uuid>[0-9A-Za-z\-]+):"
    r"autoScalingGroupName/(?P<name>.+)\Z")
# IRSA OIDC issuer: https://oidc.eks.<region>.amazonaws.com/id/<32 hex>
OIDC_ISSUER_RE = re.compile(
    r"https://(?P<host>oidc\.eks\.[a-z0-9\-]+\.amazonaws\.com(?:\.cn)?)"
    r"(?P<path>/id/[0-9A-F]{32})\Z")

# 지원 파티션. 파티션을 "aws" 로 가정하지 않고 라이브 ARN 에서 뽑아 쓰되, 검증되지 않은
# 파티션은 조용히 진행하지 않고 거부한다.
SUPPORTED_PARTITIONS = ("aws", "aws-us-gov", "aws-cn")

IAM_ROLE_NAME_MAX = 64
_ROLE_PREFIX = "dbops-ca-"
_ROLE_HASH_LENGTH = 8


def _sanitize_for_iam(value: str) -> str:
    """IAM 이름에 허용되는 문자만 남긴다. 충돌은 해시 접미사가 막는다."""
    return "".join(ch if (ch.isalnum() or ch in "-_") else "-" for ch in value)


def iam_role_name(cluster_name: str) -> str:
    """IRSA 전용 역할 이름. 64자 제한 안에서 **클러스터마다 고유**하다."""
    if not cluster_name:
        raise ValueError("cluster_name is required")
    digest = hashlib.sha256(cluster_name.encode("utf-8")).hexdigest()[:_ROLE_HASH_LENGTH]
    budget = IAM_ROLE_NAME_MAX - len(_ROLE_PREFIX) - 1 - _ROLE_HASH_LENGTH
    return _ROLE_PREFIX + _sanitize_for_iam(cluster_name)[:budget] + "-" + digest


def partition_of(arn: str) -> str:
    """ARN 에서 파티션만 뽑는다. 모양이 아니면 빈 문자열."""
    parts = (arn or "").split(":")
    if len(parts) > 1 and parts[0] == "arn" and parts[1]:
        return parts[1]
    return ""


def iam_role_arn(account_id: str, role_name: str, partition: str = "aws") -> str:
    return "arn:{0}:iam::{1}:role/{2}".format(partition, account_id, role_name)


def oidc_provider_arn(account_id: str, host: str, path: str, partition: str = "aws") -> str:
    return "arn:{0}:iam::{1}:oidc-provider/{2}{3}".format(partition, account_id, host, path)


def parse_oidc_issuer(issuer: str) -> dict:
    """issuer URL 을 (host, path) 로 쪼갠다. 모양이 다르면 None — 추측하지 않는다."""
    match = OIDC_ISSUER_RE.fullmatch((issuer or "").strip())
    if not match:
        return None
    return {"host": match.group("host"), "path": match.group("path"),
            "host_path": match.group("host") + match.group("path")}


def parse_asg_arn(arn: str) -> dict:
    match = ASG_ARN_RE.fullmatch((arn or "").strip())
    if not match:
        return None
    return {"partition": match.group("partition"), "region": match.group("region"),
            "account_id": match.group("account"), "name": match.group("name")}


def minor_version(value: str) -> str:
    """'1.32' / '1.32.0' / 'v1.32.0' → '1.32'. 못 읽으면 None."""
    text = (value or "").strip()
    if text.startswith("v"):
        text = text[1:]
    match = EKS_VERSION_RE.fullmatch(text)
    if not match:
        return None
    return "{0}.{1}".format(match.group(1), match.group(2))


def image_reference(image_tag: str) -> str:
    return IMAGE_REPO + ":" + image_tag


def object_labels(cluster_name: str, nodegroup_name: str) -> dict:
    """셀렉터용 라벨. 라벨 값 제약(63자/소문자)을 못 맞추는 이름은 **생략**된다.

    그래서 소유 증명은 라벨에만 의존하지 않는다 — 전체 신원은 ``owner_annotations`` 에 있고
    ``is_owned`` 가 그 주석을 정확히 대조한다.
    """
    labels = {LABEL_MANAGED_BY: MANAGED_BY, LABEL_NAME: COMPONENT,
              LABEL_COMPONENT: COMPONENT}
    if DNS1123_LABEL.fullmatch(cluster_name or ""):
        labels[LABEL_CLUSTER] = cluster_name
    if DNS1123_LABEL.fullmatch(nodegroup_name or ""):
        labels[LABEL_NODEGROUP] = nodegroup_name
    return labels


def owner_annotations(cluster_name: str, nodegroup_name: str) -> dict:
    """전체 신원. 주석 값에는 라벨의 문자/길이 제약이 없어 이름을 **그대로** 담을 수 있다."""
    return {ANNOTATION_OWNER: MANAGED_BY,
            ANNOTATION_OWNER_CLUSTER: cluster_name,
            ANNOTATION_OWNER_NODEGROUP: nodegroup_name}


def iam_tags(cluster_name: str, nodegroup_name: str) -> list:
    return [{"Key": IAM_TAG_MANAGED_BY, "Value": MANAGED_BY},
            {"Key": IAM_TAG_CLUSTER, "Value": cluster_name},
            {"Key": IAM_TAG_NODEGROUP, "Value": nodegroup_name}]


def is_owned(metadata, *, cluster_name: str, nodegroup_name: str) -> bool:
    """이 객체가 **이 클러스터/노드그룹을 위한 우리 객체**인지. 부분 일치는 소유 증명이 아니다.

    라벨(managed-by/component)과 주석(owner/cluster/nodegroup)을 모두 요구한다. 대소문자나
    길이 때문에 라벨이 생략될 수 있는 이름도 주석으로 정확히 판정된다.
    """
    metadata = metadata or {}
    labels = metadata.get("labels") or {}
    annotations = metadata.get("annotations") or {}
    return (labels.get(LABEL_MANAGED_BY) == MANAGED_BY
            and labels.get(LABEL_COMPONENT) == COMPONENT
            and annotations.get(ANNOTATION_OWNER) == MANAGED_BY
            and annotations.get(ANNOTATION_OWNER_CLUSTER) == cluster_name
            and annotations.get(ANNOTATION_OWNER_NODEGROUP) == nodegroup_name)


def is_owned_iam_tags(tags, *, cluster_name: str, nodegroup_name: str) -> bool:
    """IAM 태그 리스트([{Key,Value}]) 또는 dict. 세 태그가 **모두** 일치해야 우리 역할이다."""
    if isinstance(tags, dict):
        mapping = tags
    else:
        mapping = {}
        for tag in tags or []:
            if isinstance(tag, dict) and "Key" in tag:
                mapping[str(tag.get("Key"))] = str(tag.get("Value") or "")
    return (mapping.get(IAM_TAG_MANAGED_BY) == MANAGED_BY
            and mapping.get(IAM_TAG_CLUSTER) == cluster_name
            and mapping.get(IAM_TAG_NODEGROUP) == nodegroup_name)
