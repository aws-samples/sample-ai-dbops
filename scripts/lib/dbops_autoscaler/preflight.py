"""라이브 읽기 전용 증거 수집과 **소유권/충돌 판정**. 여기서 어떤 변경도 하지 않는다.

판정 원칙
- 애매하면 거부한다(fail closed). '아마 우리 것' 은 소유 증명이 아니다.
- 소유 증명은 **양성 증거**로만 한다: Kubernetes 는 라벨+주석으로 클러스터/노드그룹까지
  정확히 대조하고, IAM 역할은 세 태그가 모두 일치해야 하며, ASG 는 **EKS 가 직접 붙인**
  태그로 판정한다. 호출자가 만들지 않는 커스텀 태그를 ASG 에 요구하지 않는다.
- 기존 오토스케일러 탐지는 **이름이 아니라 이미지와 실행 인자**로 한다. Helm 릴리스 이름은
  임의이고 워크로드 종류도 Deployment 로 한정되지 않는다.
- 목록 조회 실패는 '충돌 없음' 이 아니다. ApiError 로 올라가 fail closed 된다.
"""
from __future__ import annotations

from . import identity as ident
from . import manifests
from .errors import ApiError, Refused

# 요구사항: 기존 m5.large 를 유지하고 인스턴스 타입을 바꾸지 않는다. 그래서 타입을 **변경하는
# 코드가 없는** 것에 더해, 예상 밖 타입을 조용히 받아들이지 않고 거부한다.
EXPECTED_INSTANCE_TYPES = ("m5.large",)

# 대상 노드그룹이 모니터링 전용임을 노드그룹 자신의 라벨로 확인한다.
REQUIRED_NODEGROUP_LABELS = {"role": "monitoring"}

KARPENTER_CRDS = ("nodepools.karpenter.sh", "nodeclaims.karpenter.sh",
                  "provisioners.karpenter.sh", "ec2nodeclasses.karpenter.k8s.aws",
                  "awsnodetemplates.karpenter.k8s.aws")
AUTO_MODE_CRDS = ("nodeclasses.eks.amazonaws.com", "nodepools.eks.amazonaws.com")

# 컨테이너 이미지/인자에서 찾는 지문. 이름이 무엇이든 '이 프로세스' 는 탐지된다.
AUTOSCALER_IMAGE_MARKERS = ("cluster-autoscaler",)
KARPENTER_IMAGE_MARKERS = ("karpenter",)
AUTOSCALER_ARG_MARKERS = ("./cluster-autoscaler", "/cluster-autoscaler",
                          "--node-group-auto-discovery", "--nodes=", "--scale-down-enabled",
                          "--cloud-provider=aws")

# 워크로드의 모든 형태를 본다. Deployment 만 보면 DaemonSet/StatefulSet/bare Pod 로 돌는
# 설치를 놓친다.
CONFLICT_WORKLOAD_KINDS = ("deployments", "daemonsets", "statefulsets", "pods")


def _tag_map(tags) -> dict:
    mapping = {}
    for tag in tags or []:
        if isinstance(tag, dict) and "Key" in tag:
            mapping[str(tag.get("Key"))] = str(tag.get("Value") or "")
    return mapping


def _pod_spec(kind: str, obj: dict) -> dict:
    """어떤 워크로드든 pod spec 하나로 정규화한다."""
    spec = obj.get("spec") if isinstance(obj.get("spec"), dict) else {}
    if kind == "pods":
        return spec
    template = spec.get("template") if isinstance(spec.get("template"), dict) else {}
    return template.get("spec") if isinstance(template.get("spec"), dict) else {}


def _containers(pod_spec: dict) -> list:
    out = []
    for key in ("initContainers", "containers", "ephemeralContainers"):
        value = pod_spec.get(key)
        if isinstance(value, list):
            out += [c for c in value if isinstance(c, dict)]
    return out


def _workload_signature(kind: str, obj: dict) -> dict:
    """이미지/커맨드/인자에서 오토스케일러·Karpenter 지문을 찾는다."""
    pod_spec = _pod_spec(kind, obj)
    images, argv = [], []
    for container in _containers(pod_spec):
        images.append(str(container.get("image") or ""))
        for key in ("command", "args"):
            value = container.get(key)
            if isinstance(value, list):
                argv += [str(a) for a in value]
    blob_images = " ".join(images).lower()
    blob_argv = " ".join(argv).lower()
    autoscaler = (any(marker in blob_images for marker in AUTOSCALER_IMAGE_MARKERS)
                  or any(marker in blob_argv for marker in AUTOSCALER_ARG_MARKERS))
    karpenter = (any(marker in blob_images for marker in KARPENTER_IMAGE_MARKERS)
                 or any(marker in blob_argv for marker in KARPENTER_IMAGE_MARKERS))
    return {"autoscaler": autoscaler, "karpenter": karpenter, "images": images}


def resolve_identity(config: dict, aws) -> dict:
    """STS 로 실제 계정을 확인한다. 설정 account_id 가 비어 있으면 여기서 채운다."""
    caller = aws.caller_identity()
    configured = config.get("account_id") or ""
    if configured and configured != caller["account_id"]:
        raise Refused("account_mismatch",
                      "config account_id {0} is not the calling account {1}".format(
                          configured, caller["account_id"]),
                      configured_account_id=configured,
                      caller_account_id=caller["account_id"])
    return {"account_id": caller["account_id"], "caller_arn": caller["arn"],
            "account_id_source": "config" if configured else "sts"}


def inspect_cluster(config: dict, aws, account_id: str) -> dict:
    cluster = aws.describe_cluster(config["cluster_name"])
    status = str(cluster.get("status") or "")
    if status != "ACTIVE":
        raise Refused("cluster_not_active",
                      "cluster {0} is {1}, not ACTIVE".format(config["cluster_name"],
                                                              status or "unknown"))

    # EKS Auto Mode 는 자체 노드 수명주기를 가진다 — CA 와 함께 쓰지 않는다.
    compute = cluster.get("computeConfig") if isinstance(cluster.get("computeConfig"), dict) else {}
    if compute.get("enabled") is True:
        raise Refused("auto_mode_enabled",
                      "EKS Auto Mode compute is enabled on this cluster; "
                      "cluster-autoscaler must not be installed alongside it",
                      compute_config=compute)

    arn = str(cluster.get("arn") or "")
    partition = ident.partition_of(arn)
    if not partition:
        raise ApiError("describe-cluster returned no usable cluster ARN", code="parse_error")
    if partition not in ident.SUPPORTED_PARTITIONS:
        raise Refused("unsupported_partition",
                      "AWS partition {0!r} is not supported by this runtime; it is refused rather "
                      "than assumed to be the commercial 'aws' partition".format(partition),
                      partition=partition)
    parts = arn.split(":")
    if len(parts) > 5:
        if parts[4] != account_id:
            raise Refused("account_mismatch",
                          "cluster ARN account {0} is not the calling account {1}".format(
                              parts[4], account_id))
        if parts[3] != config["region"]:
            raise Refused("region_mismatch",
                          "cluster ARN region {0} is not the configured region {1}".format(
                              parts[3], config["region"]))

    live_minor = ident.minor_version(str(cluster.get("version") or ""))
    if not live_minor:
        raise ApiError("describe-cluster returned an unreadable version", code="parse_error")
    image_minor = ident.minor_version(config["image_tag"])
    if image_minor != live_minor:
        raise Refused("image_minor_mismatch",
                      "image_tag {0} targets Kubernetes {1} but the cluster runs {2}".format(
                          config["image_tag"], image_minor, live_minor),
                      cluster_version=live_minor, image_tag=config["image_tag"])

    identity_block = cluster.get("identity") if isinstance(cluster.get("identity"), dict) else {}
    oidc_block = identity_block.get("oidc") if isinstance(identity_block.get("oidc"), dict) else {}
    issuer = str(oidc_block.get("issuer") or "")
    parsed = ident.parse_oidc_issuer(issuer)
    if not parsed:
        raise Refused("oidc_untrusted",
                      "the cluster OIDC issuer is missing or not an expected EKS issuer URL",
                      issuer=issuer[:120])

    ca_block = (cluster.get("certificateAuthority")
                if isinstance(cluster.get("certificateAuthority"), dict) else {})
    endpoint = str(cluster.get("endpoint") or "")
    if not endpoint:
        raise ApiError("describe-cluster returned no endpoint", code="parse_error")

    return {"version": live_minor, "endpoint": endpoint,
            "certificate_authority_data": str(ca_block.get("data") or ""),
            "oidc": parsed, "arn": arn, "partition": partition,
            "platform_version": str(cluster.get("platformVersion") or "")}


def verify_oidc_provider(aws, *, account_id: str, oidc: dict, partition: str) -> dict:
    """IRSA OIDC 공급자가 **이미 존재**하는지 확인만 한다. 자동 생성하지 않는다."""
    expected = ident.oidc_provider_arn(account_id, oidc["host"], oidc["path"], partition)
    providers = aws.list_oidc_providers()
    if expected not in providers:
        raise Refused("oidc_provider_missing",
                      "IAM OIDC provider for the cluster issuer does not exist; create it "
                      "before enabling the autoscaler (this runtime never creates it)",
                      expected_provider_arn=expected)
    return {"provider_arn": expected, "provider_count": len(providers)}


def inspect_nodegroup(config: dict, aws) -> dict:
    """정확히 하나의 관리형 노드그룹을 해석한다. ASG 가 1개가 아니면 거부다."""
    nodegroup = aws.describe_nodegroup(config["cluster_name"], config["nodegroup_name"])
    status = str(nodegroup.get("status") or "")
    if status != "ACTIVE":
        raise Refused("nodegroup_not_active",
                      "nodegroup {0} is {1}, not ACTIVE".format(config["nodegroup_name"],
                                                                status or "unknown"))

    node_labels = dict(nodegroup.get("labels") or {})
    missing = {key: value for key, value in REQUIRED_NODEGROUP_LABELS.items()
               if node_labels.get(key) != value}
    if missing:
        raise Refused("nodegroup_label_mismatch",
                      "nodegroup {0} does not carry the required labels {1} (observed {2}); a "
                      "nodegroup that is not the monitoring group is never targeted".format(
                          config["nodegroup_name"], REQUIRED_NODEGROUP_LABELS, node_labels),
                      required_labels=dict(REQUIRED_NODEGROUP_LABELS),
                      observed_labels=node_labels)

    instance_types = nodegroup.get("instanceTypes")
    if not isinstance(instance_types, list) or not instance_types:
        # 타입이 런치 템플릿에만 있으면 DescribeNodegroup 으로는 증명할 수 없다 → fail closed.
        raise ApiError("DescribeNodegroup reports no instanceTypes (launch-template supplied); "
                       "the instance type cannot be proven from the managed nodegroup API",
                       code="instance_type_unprovable")
    unexpected = [t for t in instance_types if t not in EXPECTED_INSTANCE_TYPES]
    if unexpected or len(instance_types) != 1:
        raise Refused("instance_type_unexpected",
                      "nodegroup instanceTypes {0} are not the expected {1}; this runtime never "
                      "resizes instances, so an unexpected or mixed type is refused rather than "
                      "accepted".format(instance_types, list(EXPECTED_INSTANCE_TYPES)),
                      instance_types=instance_types)

    scaling = (nodegroup.get("scalingConfig")
               if isinstance(nodegroup.get("scalingConfig"), dict) else {})
    live = {}
    for key, field in (("min_size", "minSize"), ("max_size", "maxSize"),
                       ("desired_size", "desiredSize")):
        value = scaling.get(field)
        if type(value) is not int:
            raise ApiError("nodegroup scalingConfig.{0} is not an integer".format(field),
                           code="parse_error")
        live[key] = value

    asgs = ((nodegroup.get("resources") or {}).get("autoScalingGroups")
            if isinstance(nodegroup.get("resources"), dict) else None)
    if not isinstance(asgs, list):
        raise ApiError("describe-nodegroup returned no autoScalingGroups list", code="parse_error")
    names = [str(a.get("name") or "") for a in asgs if isinstance(a, dict) and a.get("name")]
    if len(names) != 1:
        raise Refused("nodegroup_asg_ambiguous",
                      "expected exactly 1 Auto Scaling group behind nodegroup {0}, saw {1}".format(
                          config["nodegroup_name"], len(names)),
                      autoscaling_group_names=names)

    return {"asg_name": names[0], "live_scaling": live, "instance_types": list(instance_types),
            "capacity_type": str(nodegroup.get("capacityType") or ""),
            "ami_type": str(nodegroup.get("amiType") or ""),
            "node_labels": node_labels,
            "nodegroup_arn": str(nodegroup.get("nodegroupArn") or ""),
            "node_role": str(nodegroup.get("nodeRole") or "")}


def inspect_asg(config: dict, aws, *, asg_name: str, account_id: str, partition: str) -> dict:
    """ASG ARN 의 파티션/계정/리전과 EKS 소유 태그를 모두 확인한다. 하나라도 어긋나면 거부."""
    group = aws.describe_asg(asg_name)
    arn = str(group.get("AutoScalingGroupARN") or "")
    parsed = ident.parse_asg_arn(arn)
    if not parsed:
        raise ApiError("the Auto Scaling group ARN is unreadable", code="parse_error")
    if parsed["partition"] != partition:
        raise Refused("unsupported_partition",
                      "ASG ARN partition {0} is not the cluster partition {1}".format(
                          parsed["partition"], partition))
    if parsed["account_id"] != account_id:
        raise Refused("account_mismatch",
                      "ASG ARN account {0} is not the calling account {1}".format(
                          parsed["account_id"], account_id))
    if parsed["region"] != config["region"]:
        raise Refused("region_mismatch",
                      "ASG ARN region {0} is not the configured region {1}".format(
                          parsed["region"], config["region"]))
    if parsed["name"] != asg_name:
        raise Refused("asg_ownership_unproven",
                      "the ASG ARN name does not match the nodegroup-reported ASG name")

    tags = _tag_map(group.get("Tags"))
    cluster_tag = tags.get(ident.ASG_TAG_CLUSTER)
    nodegroup_tag = tags.get(ident.ASG_TAG_NODEGROUP)
    owned_tag = tags.get(ident.asg_tag_kubernetes_cluster(config["cluster_name"]))
    if (cluster_tag != config["cluster_name"] or nodegroup_tag != config["nodegroup_name"]
            or owned_tag != "owned"):
        raise Refused("asg_ownership_unproven",
                      "the ASG does not carry the EKS ownership tags for cluster {0} / "
                      "nodegroup {1}".format(config["cluster_name"], config["nodegroup_name"]),
                      observed_tags={
                          ident.ASG_TAG_CLUSTER: cluster_tag,
                          ident.ASG_TAG_NODEGROUP: nodegroup_tag,
                          ident.asg_tag_kubernetes_cluster(config["cluster_name"]): owned_tag})

    live = {}
    for key, field in (("min_size", "MinSize"), ("max_size", "MaxSize"),
                       ("desired_capacity", "DesiredCapacity")):
        value = group.get(field)
        if type(value) is not int:
            raise ApiError("ASG {0} is not an integer".format(field), code="parse_error")
        live[key] = value

    # 외부 스케줄/정책이 같은 ASG 를 움직이면 우리 min/max 조정과 싸운다 → 거부.
    scheduled = aws.describe_scheduled_actions(asg_name)
    policies = aws.describe_policies(asg_name)
    if scheduled:
        raise Refused("asg_external_scaling",
                      "the target ASG has {0} scheduled scaling action(s); they would fight the "
                      "autoscaler over capacity".format(len(scheduled)),
                      scheduled_action_names=[str(a.get("ScheduledActionName") or "")
                                              for a in scheduled if isinstance(a, dict)])
    if policies:
        raise Refused("asg_external_scaling",
                      "the target ASG has {0} scaling policy/policies; they would fight the "
                      "autoscaler over capacity".format(len(policies)),
                      policy_names=[str(p.get("PolicyName") or "")
                                    for p in policies if isinstance(p, dict)])

    return {"asg_arn": arn, "asg_name": asg_name, "live_capacity": live,
            "availability_zones": list(group.get("AvailabilityZones") or []),
            "instance_count": len(group.get("Instances") or []),
            "scheduled_actions": 0, "scaling_policies": 0}


def verify_kube_context(kube, *, cluster: dict) -> dict:
    """kubeconfig 가 가리키는 API 서버가 **AWS 가 설명한 그 클러스터**인지 확인한다."""
    context = kube.current_context()
    if context.get("insecure_skip_tls_verify"):
        raise Refused("kube_context_mismatch",
                      "the current kubeconfig context sets insecure-skip-tls-verify; the API "
                      "server identity cannot be verified, so no mutation is allowed")
    if context["server"].rstrip("/") != cluster["endpoint"].rstrip("/"):
        raise Refused("kube_context_mismatch",
                      "the current kubeconfig server is not the described EKS cluster endpoint",
                      kube_server=context["server"][:120],
                      eks_endpoint=cluster["endpoint"][:120])
    expected_ca = cluster["certificate_authority_data"]
    if not expected_ca:
        raise ApiError("describe-cluster returned no certificateAuthority data to compare against",
                       code="parse_error")
    if not context.get("certificate_authority_present"):
        raise Refused("kube_context_mismatch",
                      "the current kubeconfig carries no certificate authority to compare with "
                      "the described EKS cluster CA")
    # 원문 대신 지문을 비교한다 — 자격증명을 출력하지 않는다.
    if context["certificate_authority_fingerprint"] != kube.fingerprint(expected_ca):
        raise Refused("kube_context_mismatch",
                      "the current kubeconfig certificate authority does not match the described "
                      "EKS cluster CA")
    return {"current_context": context["current_context"], "context_cluster": context["name"],
            "endpoint_match": True, "certificate_authority_match": True,
            "insecure_skip_tls_verify": False}


def detect_conflicts(config: dict, kube) -> dict:
    """기존 CA / Karpenter / Auto Mode 를 **이미지·인자**로 찾는다. 목록 실패는 '없음' 이 아니다."""
    namespace = config["namespace"]
    cluster_name, nodegroup_name = config["cluster_name"], config["nodegroup_name"]

    crd_names = set()
    for item in kube.list("customresourcedefinitions"):
        name = ((item.get("metadata") or {}).get("name") if isinstance(item, dict) else "") or ""
        crd_names.add(str(name))
    karpenter_crds = sorted(crd_names & set(KARPENTER_CRDS))
    if karpenter_crds:
        raise Refused("existing_karpenter",
                      "Karpenter CRDs are installed; two node provisioners must not manage the "
                      "same cluster", karpenter_crds=karpenter_crds)
    auto_mode_crds = sorted(crd_names & set(AUTO_MODE_CRDS))
    if auto_mode_crds:
        raise Refused("auto_mode_enabled",
                      "EKS Auto Mode CRDs are installed on this cluster",
                      auto_mode_crds=auto_mode_crds)

    owned_deployment = None
    foreign = []
    for kind in CONFLICT_WORKLOAD_KINDS:
        for item in kube.list(kind, all_namespaces=True):
            if not isinstance(item, dict):
                continue
            meta = item.get("metadata") or {}
            name = str(meta.get("name") or "")
            item_namespace = str(meta.get("namespace") or "")
            signature = _workload_signature(kind, item)
            if not (signature["autoscaler"] or signature["karpenter"]):
                continue
            mine = ident.is_owned(meta, cluster_name=cluster_name, nodegroup_name=nodegroup_name)
            if signature["karpenter"] and not mine:
                raise Refused("existing_karpenter",
                              "a Karpenter workload ({0} {1}/{2}) already provisions nodes".format(
                                  kind, item_namespace, name),
                              images=signature["images"])
            if mine:
                if kind == "deployments" and item_namespace == namespace \
                        and name == ident.DEPLOYMENT_NAME:
                    owned_deployment = {"namespace": item_namespace, "name": name,
                                        "uid": str(meta.get("uid") or ""),
                                        "resource_version": str(meta.get("resourceVersion") or "")}
                # 우리 Deployment 가 띄운 Pod/ReplicaSet 은 충돌이 아니다.
                continue
            foreign.append({"kind": kind, "namespace": item_namespace, "name": name,
                            "images": signature["images"]})
    if foreign:
        raise Refused("existing_autoscaler",
                      "a cluster-autoscaler workload that this runtime does not own is already "
                      "installed; it is never overwritten or removed", foreign=foreign)

    # 우리가 만들 이름의 객체가 이미 있고 우리 것이 아니면 그것도 남의 것이다.
    existing = {}
    for kind, name, ns in (("serviceaccount", ident.SA_NAME, namespace),
                           ("clusterrole", ident.CLUSTER_ROLE_NAME, ""),
                           ("clusterrolebinding", ident.CLUSTER_ROLE_BINDING_NAME, ""),
                           ("role", ident.ROLE_NAME, namespace),
                           ("rolebinding", ident.ROLE_BINDING_NAME, namespace),
                           ("deployment", ident.DEPLOYMENT_NAME, namespace)):
        obj = kube.get(kind, name, ns)
        if obj is None:
            existing[kind] = {"state": "absent", "resource_version": ""}
            continue
        meta = obj.get("metadata") if isinstance(obj, dict) else {}
        if not ident.is_owned(meta, cluster_name=cluster_name, nodegroup_name=nodegroup_name):
            raise Refused("ownership_unproven",
                          "{0}/{1} exists without this runtime's ownership labels and "
                          "annotations; refusing to overwrite a foreign object".format(kind, name),
                          object_kind=kind, object_name=name,
                          observed_managed_by=str(((meta or {}).get("labels") or {}).get(
                              ident.LABEL_MANAGED_BY) or ""))
        existing[kind] = {"state": "owned",
                          "resource_version": str((meta or {}).get("resourceVersion") or ""),
                          "uid": str((meta or {}).get("uid") or "")}
    return {"controller_deployment": "owned" if owned_deployment else "absent",
            "owned_deployment": owned_deployment, "objects": existing,
            "karpenter": "absent", "auto_mode": "absent"}


def inspect_iam_role(config: dict, aws) -> dict:
    """IRSA 역할이 이미 있으면 **우리 태그 전부가 맞고 권한 범위가 우리 것뿐일 때만** 재사용한다."""
    role_name = ident.iam_role_name(config["cluster_name"])
    role = aws.get_role(role_name)
    if role is None:
        return {"role_name": role_name, "state": "absent", "role_arn": "",
                "attached_managed_policies": [], "inline_policies": [],
                "inline_policy_present": False}
    if not ident.is_owned_iam_tags(role.get("Tags"), cluster_name=config["cluster_name"],
                                   nodegroup_name=config["nodegroup_name"]):
        raise Refused("foreign_resource",
                      "IAM role {0} exists without this runtime's full ownership tags; refusing "
                      "to repurpose a role we do not own".format(role_name),
                      role_name=role_name)

    # 우리 역할이라도 다른 권한이 붙어 있으면 그 역할의 실효 범위는 우리가 아는 범위가 아니다.
    attached = [str(p.get("PolicyArn") or "") for p in aws.list_attached_role_policies(role_name)
                if isinstance(p, dict)]
    if attached:
        raise Refused("foreign_resource",
                      "IAM role {0} has {1} attached managed policy/policies; the effective "
                      "permissions would exceed the scale-out-only scope this runtime asserts"
                      .format(role_name, len(attached)),
                      role_name=role_name, attached_managed_policies=attached)
    inline = aws.list_role_policies(role_name)
    extra_inline = [name for name in inline if name != ident.INLINE_POLICY_NAME]
    if extra_inline:
        raise Refused("foreign_resource",
                      "IAM role {0} carries additional inline policy/policies {1}; the effective "
                      "permissions would exceed the scale-out-only scope this runtime asserts"
                      .format(role_name, extra_inline),
                      role_name=role_name, extra_inline_policies=extra_inline)

    return {"role_name": role_name, "state": "owned",
            "role_arn": str(role.get("Arn") or ""),
            "attached_managed_policies": [], "inline_policies": list(inline),
            "inline_policy_present": ident.INLINE_POLICY_NAME in inline}


def gather(config: dict, *, aws, kube) -> dict:
    """plan 과 apply 가 **같은 순서로** 쓰는 단일 증거 수집 경로."""
    identity = resolve_identity(config, aws)
    account_id = identity["account_id"]
    cluster = inspect_cluster(config, aws, account_id)
    partition = cluster["partition"]
    oidc = verify_oidc_provider(aws, account_id=account_id, oidc=cluster["oidc"],
                               partition=partition)
    nodegroup = inspect_nodegroup(config, aws)
    asg = inspect_asg(config, aws, asg_name=nodegroup["asg_name"], account_id=account_id,
                      partition=partition)
    kube_context = verify_kube_context(kube, cluster=cluster)
    conflicts = detect_conflicts(config, kube)
    iam_role = inspect_iam_role(config, aws)
    return {"identity": identity, "cluster": cluster, "oidc": oidc, "nodegroup": nodegroup,
            "asg": asg, "kube_context": kube_context, "conflicts": conflicts,
            "iam_role": iam_role, "partition": partition,
            "notes": [manifests.SCALE_OUT_ONLY_NOTE, manifests.CA_SCOPE_NOTE,
                      "node capacity is granted through IRSA only; the shared node instance "
                      "role is never given autoscaling write permissions"]}
