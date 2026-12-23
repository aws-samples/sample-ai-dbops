"""IAM 문서와 Kubernetes 객체 생성. 순수 함수뿐이고 YAML/PyYAML 을 쓰지 않는다.

RBAC 은 업스트림 cluster-autoscaler 1.32.0 의 AWS 예시
(cluster-autoscaler/cloudprovider/aws/examples/cluster-autoscaler-autodiscover.yaml,
태그 cluster-autoscaler-1.32.0)를 기준으로 하고 **파괴적 축출 권한만 뺀다**:
``pods/eviction: create`` 는 scale-down 이 꺼져 있으면 쓰이지 않으므로 부여하지 않는다.
읽기/leases/pods status/configmaps(status·priority-expander) 권한은 컨트롤러 동작에
필요하므로 그대로 유지한다.
"""
from __future__ import annotations

from . import identity as ident

# 노드그룹 탐색을 태그로 하지 않는다(--node-group-auto-discovery 미사용). 정확히 한 ASG 만
# ``--nodes=min:max:name`` 으로 지정하므로, 다른 ASG 가 같은 태그를 갖고 있어도 대상이 되지 않는다.
BASE_FLAGS = ("--v=4", "--stderrthreshold=info", "--cloud-provider=aws")
SAFETY_FLAGS = ("--scale-down-enabled=false", "--balance-similar-node-groups=false",
                "--skip-nodes-with-local-storage=false", "--expander=least-waste")

SCALE_OUT_ONLY_NOTE = (
    "scale-out only is enforced by the controller flags (--scale-down-enabled=false) and by "
    "omitting autoscaling:TerminateInstanceInAutoScalingGroup from the IAM policy. IAM cannot "
    "restrict the direction of autoscaling:SetDesiredCapacity, so the policy alone does not "
    "prevent lowering capacity.")

CA_SCOPE_NOTE = (
    "cluster-autoscaler reacts to ANY unschedulable Pod in the cluster, not only database "
    "exporters. Only the target managed nodegroup can grow (single --nodes entry), but Workshop "
    "load generators or any other pending workload can trigger that growth.")

READ_ONLY_ACTIONS = (
    "autoscaling:DescribeAutoScalingGroups",
    "autoscaling:DescribeAutoScalingInstances",
    "autoscaling:DescribeLaunchConfigurations",
    "autoscaling:DescribeScalingActivities",
    "autoscaling:DescribeTags",
    "ec2:DescribeImages",
    "ec2:DescribeInstanceTypes",
    "ec2:DescribeLaunchTemplateVersions",
    "eks:DescribeNodegroup",
)


def trust_policy(*, account_id: str, oidc_host_path: str, namespace: str,
                 service_account: str, partition: str = "aws") -> dict:
    """IRSA 신뢰정책. sub 와 aud 를 **둘 다** 고정해 다른 SA 가 이 역할을 쓸 수 없게 한다."""
    if not ident.ACCOUNT_ID_RE.fullmatch(account_id or ""):
        raise ValueError("account_id must be a 12-digit account id")
    if not oidc_host_path:
        raise ValueError("oidc_host_path is required")
    condition_key_sub = oidc_host_path + ":sub"
    condition_key_aud = oidc_host_path + ":aud"
    return {
        "Version": "2012-10-17",
        "Statement": [{
            "Sid": "DbopsClusterAutoscalerIrsa",
            "Effect": "Allow",
            "Principal": {"Federated": ident.oidc_provider_arn(
                account_id, oidc_host_path.split("/", 1)[0],
                "/" + oidc_host_path.split("/", 1)[1], partition)},
            "Action": "sts:AssumeRoleWithWebIdentity",
            "Condition": {"StringEquals": {
                condition_key_sub: "system:serviceaccount:{0}:{1}".format(
                    namespace, service_account),
                condition_key_aud: "sts.amazonaws.com"}}}]}


def permission_policy(asg_arn: str) -> dict:
    """SetDesiredCapacity 는 **정확히 그 ASG ARN** 에만, describe 는 자원 지정 불가라 '*' 다.

    Terminate*/UpdateAutoScalingGroup/SetInstanceProtection 은 포함하지 않는다 — 축소와
    인스턴스 종료 경로를 권한 자체에서 없앤다.
    """
    if not ident.parse_asg_arn(asg_arn):
        raise ValueError("asg_arn must be an exact Auto Scaling group ARN")
    return {
        "Version": "2012-10-17",
        "Statement": [
            {"Sid": "ScaleOutTargetAsgOnly",
             "Effect": "Allow",
             "Action": ["autoscaling:SetDesiredCapacity"],
             "Resource": [asg_arn]},
            {"Sid": "ReadOnlyDiscovery",
             "Effect": "Allow",
             "Action": list(READ_ONLY_ACTIONS),
             "Resource": "*"}]}


def ca_command(*, asg_name: str, min_nodes: int, max_nodes: int, namespace: str) -> list:
    """정확히 하나의 ASG 를 지정한다. 태그 기반 광범위 탐색 플래그는 쓰지 않는다."""
    return (["./cluster-autoscaler"] + list(BASE_FLAGS)
            + ["--namespace={0}".format(namespace),
               "--nodes={0}:{1}:{2}".format(min_nodes, max_nodes, asg_name)]
            + list(SAFETY_FLAGS))


def _meta(name: str, labels: dict, namespace: str = "", annotations: dict = None) -> dict:
    metadata = {"name": name, "labels": dict(labels)}
    if namespace:
        metadata["namespace"] = namespace
    if annotations:
        metadata["annotations"] = dict(annotations)
    return metadata


def service_account(*, namespace: str, role_arn: str, labels: dict) -> dict:
    metadata = _meta(ident.SA_NAME, labels, namespace)
    metadata["annotations"] = {ident.ANNOTATION_SA_ROLE: role_arn}
    return {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": metadata}


def cluster_role(*, labels: dict) -> dict:
    return {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRole",
            "metadata": _meta(ident.CLUSTER_ROLE_NAME, labels),
            "rules": [
                {"apiGroups": [""], "resources": ["events", "endpoints"],
                 "verbs": ["create", "patch"]},
                {"apiGroups": [""], "resources": ["pods/status"], "verbs": ["update"]},
                {"apiGroups": [""], "resources": ["endpoints"],
                 "resourceNames": ["cluster-autoscaler"], "verbs": ["get", "update"]},
                {"apiGroups": [""], "resources": ["nodes"],
                 "verbs": ["watch", "list", "get", "update"]},
                {"apiGroups": [""],
                 "resources": ["namespaces", "pods", "services", "replicationcontrollers",
                               "persistentvolumeclaims", "persistentvolumes"],
                 "verbs": ["watch", "list", "get"]},
                {"apiGroups": ["extensions"], "resources": ["replicasets", "daemonsets"],
                 "verbs": ["watch", "list", "get"]},
                {"apiGroups": ["policy"], "resources": ["poddisruptionbudgets"],
                 "verbs": ["watch", "list"]},
                {"apiGroups": ["apps"], "resources": ["statefulsets", "replicasets", "daemonsets"],
                 "verbs": ["watch", "list", "get"]},
                {"apiGroups": ["storage.k8s.io"],
                 "resources": ["storageclasses", "csinodes", "csidrivers", "csistoragecapacities"],
                 "verbs": ["watch", "list", "get"]},
                {"apiGroups": ["batch", "extensions"], "resources": ["jobs"],
                 "verbs": ["get", "list", "watch", "patch"]},
                {"apiGroups": ["coordination.k8s.io"], "resources": ["leases"],
                 "verbs": ["create"]},
                {"apiGroups": ["coordination.k8s.io"], "resources": ["leases"],
                 "resourceNames": ["cluster-autoscaler"], "verbs": ["get", "update"]}]}


def namespaced_role(*, namespace: str, labels: dict) -> dict:
    return {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "Role",
            "metadata": _meta(ident.ROLE_NAME, labels, namespace),
            "rules": [
                {"apiGroups": [""], "resources": ["configmaps"],
                 "verbs": ["create", "list", "watch"]},
                {"apiGroups": [""], "resources": ["configmaps"],
                 "resourceNames": ["cluster-autoscaler-status",
                                   "cluster-autoscaler-priority-expander"],
                 "verbs": ["delete", "get", "update", "watch"]}]}


def cluster_role_binding(*, namespace: str, labels: dict) -> dict:
    return {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRoleBinding",
            "metadata": _meta(ident.CLUSTER_ROLE_BINDING_NAME, labels),
            "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole",
                        "name": ident.CLUSTER_ROLE_NAME},
            "subjects": [{"kind": "ServiceAccount", "name": ident.SA_NAME,
                          "namespace": namespace}]}


def role_binding(*, namespace: str, labels: dict) -> dict:
    return {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding",
            "metadata": _meta(ident.ROLE_BINDING_NAME, labels, namespace),
            "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role",
                        "name": ident.ROLE_NAME},
            "subjects": [{"kind": "ServiceAccount", "name": ident.SA_NAME,
                          "namespace": namespace}]}


def deployment(*, namespace: str, image_tag: str, region: str, asg_name: str,
               min_nodes: int, max_nodes: int, nodegroup_name: str, labels: dict) -> dict:
    pod_labels = dict(labels)
    pod_labels["app"] = ident.DEPLOYMENT_NAME
    return {
        "apiVersion": "apps/v1", "kind": "Deployment",
        "metadata": _meta(ident.DEPLOYMENT_NAME, labels, namespace),
        "spec": {
            "replicas": 1,
            "selector": {"matchLabels": {"app": ident.DEPLOYMENT_NAME}},
            "template": {
                "metadata": {"labels": pod_labels,
                             "annotations": {"prometheus.io/scrape": "true",
                                             "prometheus.io/port": "8085"}},
                "spec": {
                    "priorityClassName": "system-cluster-critical",
                    "securityContext": {"runAsNonRoot": True, "runAsUser": 65534,
                                        "fsGroup": 65534,
                                        "seccompProfile": {"type": "RuntimeDefault"}},
                    "serviceAccountName": ident.SA_NAME,
                    # 컨트롤러 자신은 대상 관리형 노드그룹 위에서만 돈다.
                    "nodeSelector": {ident.NODEGROUP_NODE_LABEL: nodegroup_name},
                    "containers": [{
                        "name": ident.DEPLOYMENT_NAME,
                        "image": ident.image_reference(image_tag),
                        "imagePullPolicy": "IfNotPresent",
                        "command": ca_command(asg_name=asg_name, min_nodes=min_nodes,
                                              max_nodes=max_nodes, namespace=namespace),
                        "env": [{"name": "AWS_REGION", "value": region},
                                {"name": "AWS_STS_REGIONAL_ENDPOINTS", "value": "regional"}],
                        "ports": [{"containerPort": 8085, "name": "metrics"}],
                        # /health-check on the --address port (default :8085) is served by
                        # cluster-autoscaler 1.32.0 (main.go registers pathRecorderMux
                        # "/health-check"), so the rollout proves the process is healthy
                        # rather than merely started.
                        "readinessProbe": {"httpGet": {"path": "/health-check", "port": 8085},
                                           "initialDelaySeconds": 10, "periodSeconds": 10,
                                           "timeoutSeconds": 5, "failureThreshold": 3},
                        "livenessProbe": {"httpGet": {"path": "/health-check", "port": 8085},
                                          "initialDelaySeconds": 30, "periodSeconds": 20,
                                          "timeoutSeconds": 5, "failureThreshold": 3},
                        "resources": {"limits": {"cpu": "100m", "memory": "600Mi"},
                                      "requests": {"cpu": "100m", "memory": "600Mi"}},
                        "securityContext": {"allowPrivilegeEscalation": False,
                                            "capabilities": {"drop": ["ALL"]},
                                            "readOnlyRootFilesystem": True},
                        "volumeMounts": [{"name": "ssl-certs",
                                          "mountPath": "/etc/ssl/certs/ca-certificates.crt",
                                          "readOnly": True}]}],
                    "volumes": [{"name": "ssl-certs",
                                 "hostPath": {"path": "/etc/ssl/certs/ca-bundle.crt"}}]}}}}


def kubernetes_objects(*, config: dict, asg_name: str, role_arn: str,
                       min_nodes: int, max_nodes: int) -> list:
    """적용 순서대로: SA → RBAC → 바인딩 → Deployment. 모든 객체에 소유 주석을 찍는다."""
    namespace = config["namespace"]
    labels = ident.object_labels(config["cluster_name"], config["nodegroup_name"])
    annotations = ident.owner_annotations(config["cluster_name"], config["nodegroup_name"])
    objects = [service_account(namespace=namespace, role_arn=role_arn, labels=labels),
               cluster_role(labels=labels),
               namespaced_role(namespace=namespace, labels=labels),
               cluster_role_binding(namespace=namespace, labels=labels),
               role_binding(namespace=namespace, labels=labels),
               deployment(namespace=namespace, image_tag=config["image_tag"],
                          region=config["region"], asg_name=asg_name, min_nodes=min_nodes,
                          max_nodes=max_nodes, nodegroup_name=config["nodegroup_name"],
                          labels=labels)]
    for obj in objects:
        metadata = obj.setdefault("metadata", {})
        merged = dict(annotations)
        merged.update(metadata.get("annotations") or {})
        metadata["annotations"] = merged
    # Pod 템플릿에도 같은 주석을 찍어, 우리 컨트롤러가 띄운 Pod 가 '남의 CA' 로 오인되지 않게 한다.
    pod_metadata = objects[-1]["spec"]["template"].setdefault("metadata", {})
    pod_annotations = dict(annotations)
    pod_annotations.update(pod_metadata.get("annotations") or {})
    pod_metadata["annotations"] = pod_annotations
    return objects
