"""EKS 오토스케일러 읽기 전용 진단 회귀 테스트. AWS/EKS/DB 호출은 전혀 없다.

모든 분기를 fake runner + fixture 로 재현한다. 특히 다음을 고정한다.
- 조회 실패/부분 목록/미검증 ASG/분류 불가는 **절대** healthy 로 보고되지 않는다.
- 상한(at max)은 검증된 ASG 의 현재 용량과 대상 노드그룹 노드로만 판정한다.
- 한 파드의 사유를 하나로 뭉치지 않고, 섞인 경우 상한을 단독 원인으로 선언하지 않는다.
- 'exporter Ready' 가 '메트릭 수집 성공' 으로, '현재 용량 일치' 가 '스케일 이벤트 발생' 으로
  승격되지 않는다.
- 쓰기 동사/신원 플래그/Secret 조회가 조립되지 않는다.
"""
import importlib.util
import json
from pathlib import Path
import sys
import time as _time
import unittest

ROOT = Path(__file__).resolve().parents[2]
LIB = ROOT / "scripts/lib"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

try:  # core 가 패키지 __init__.py 를 소유한다. 아직 없어도 테스트는 돌아야 한다.
    from dbops_autoscaler import diagnostics as diag
except Exception:  # pragma: no cover - 패키지 미완성 시의 경로
    _spec = importlib.util.spec_from_file_location(
        "dbops_autoscaler_diagnostics", str(LIB / "dbops_autoscaler" / "diagnostics.py"))
    diag = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(diag)

NOW = 1800000000
POD_UID = "aaaaaaaa-1111-2222-3333-444444444444"
OTHER_UID = "bbbbbbbb-1111-2222-3333-444444444444"
NG = "db-monitoring-ng"
ASG = "eks-db-monitoring-ng-abc123"

CONFIG = {
    "enabled": True,
    "cluster_name": "dbops-cluster",
    "nodegroup_name": NG,
    "region": "ap-northeast-2",
    "account_id": "",
    "min_nodes": 3,
    "desired_nodes": 3,
    "max_nodes": 5,
    "image_tag": "v1.32.0",
    "namespace": "kube-system",
}
CONFIG_NAMED = dict(CONFIG, autoscaler_deployment_name="dbops-cluster-autoscaler")


def rfc3339(epoch):
    return _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime(epoch))


def pending_pod(name="exporter-orders-0", uid=POD_UID, namespace="db-monitoring",
                message="0/3 nodes are available: 3 Insufficient cpu.", node_selector=None,
                affinity=None, labels=None):
    spec = {"containers": [{"name": "exporter"}]}
    if node_selector:
        spec["nodeSelector"] = node_selector
    if affinity:
        spec["affinity"] = affinity
    conditions = []
    if message is not None:
        conditions.append({"type": "PodScheduled", "status": "False",
                           "reason": "Unschedulable", "message": message})
    return {"metadata": {"name": name, "namespace": namespace, "uid": uid,
                         "labels": labels or {},
                         "creationTimestamp": rfc3339(NOW - 300)},
            "spec": spec,
            "status": {"phase": "Pending", "conditions": conditions}}


def node(name, nodegroup=NG, ready="True", unschedulable=False):
    return {"metadata": {"name": name, "uid": name,
                         "labels": {diag.NODEGROUP_LABEL: nodegroup,
                                    "node.kubernetes.io/instance-type": "m6i.large"},
                         "creationTimestamp": rfc3339(NOW - 600)},
            "spec": {"unschedulable": unschedulable},
            "status": {"conditions": [{"type": "Ready", "status": ready}]}}


def exporter_pod(name="exporter-orders", labels=None, ready=True, phase="Running",
                 namespace="db-monitoring"):
    return {"metadata": {"name": name, "namespace": namespace, "uid": name,
                         "labels": labels if labels is not None else {
                             "app": name, "component": "database-exporter",
                             "exporter-type": "mysql", "managed-by": "auto-discovery",
                             "dbops-deployment": name}},
            "spec": {"nodeName": "ip-10-0-1-10"},
            "status": {"phase": phase,
                       "conditions": [{"type": "Ready",
                                       "status": "True" if ready else "False"}],
                       "containerStatuses": [{"name": "exporter", "ready": ready,
                                              "restartCount": 0}]}}


def nodegroup_json(minimum=3, desired=3, maximum=5, status="ACTIVE", issues=None,
                   asgs=(ASG,)):
    return {"nodegroup": {"nodegroupName": NG, "clusterName": "dbops-cluster",
                          "status": status,
                          "scalingConfig": {"minSize": minimum, "desiredSize": desired,
                                            "maxSize": maximum},
                          "health": {"issues": issues or []},
                          "resources": {"autoScalingGroups": [{"name": name}
                                                              for name in asgs]}}}


def asg_data(name=ASG, desired=3, minimum=3, maximum=5, instances=None):
    ids = instances if instances is not None else ["i-%d" % index for index in range(desired)]
    return {"name": name, "desired_capacity": desired, "min_size": minimum,
            "max_size": maximum, "instance_ids": ids,
            "instance_lifecycle_states": ["InService"]}


def ca_deployment(ready=1, replicas=1, name="cluster-autoscaler"):
    return {"metadata": {"name": name, "namespace": "kube-system"},
            "spec": {"replicas": replicas,
                     "template": {"spec": {"containers": [
                         {"name": "cluster-autoscaler",
                          "image": "registry.k8s.io/autoscaling/cluster-autoscaler:v1.32.0",
                          "env": [{"name": "AWS_SECRET_ACCESS_KEY",
                                   "value": "must-not-leak"}]}]}}},
            "status": {"readyReplicas": ready, "replicas": replicas,
                       "unavailableReplicas": replicas - ready}}


def observation(**overrides):
    base = {
        "schema_version": diag.SCHEMA_VERSION,
        "observed_at": NOW,
        "event_window_seconds": 1800,
        "nodegroup": {"ok": True, "data": nodegroup_json()},
        "asg": {"ok": True, "data": asg_data()},
        "instances": {"ok": True, "ids": ["i-0", "i-1", "i-2"], "running": 3, "pending": 0,
                      "unverified_ids": []},
        "nodes": {"ok": True, "items": [node("n1"), node("n2"), node("n3")]},
        "pending_pods": {"ok": True, "items": []},
        "events": {"ok": True, "items": []},
        "exporter_pods": {"ok": True, "items": [exporter_pod()]},
        "controller_deployment": {"ok": True, "data": ca_deployment(
            name="dbops-cluster-autoscaler"), "present": True},
        "controller_configmap": {"ok": True, "present": True, "data": {}},
        "controller_status_configmap": {"ok": True, "present": True,
                                        "summary": "Health: Healthy"},
        "controller_logs": {"requested": False, "ok": False, "lines": []},
        "unknowns": [],
    }
    base.update(overrides)
    return base


def at_max_observation(**overrides):
    base = dict(
        nodegroup={"ok": True, "data": nodegroup_json(desired=5, maximum=5)},
        asg={"ok": True, "data": asg_data(desired=5, maximum=5)},
        instances={"ok": True, "ids": ["i-%d" % i for i in range(5)], "running": 5,
                   "pending": 0, "unverified_ids": []},
        nodes={"ok": True, "items": [node("n%d" % i) for i in range(5)]})
    base.update(overrides)
    return observation(**base)


def report_of(obs, config=None):
    return diag.assess(obs, config or CONFIG_NAMED, now=NOW)


# =============================================================================== 순수 분류
class PendingClassificationTests(unittest.TestCase):
    def test_cpu_and_memory_are_separate_classes(self):
        self.assertEqual(diag.classify_pending_reasons(
            "0/3 nodes are available: 3 Insufficient cpu."), [diag.REASON_PENDING_CPU])
        self.assertEqual(diag.classify_pending_reasons(
            "0/3 nodes are available: 3 Insufficient memory."), [diag.REASON_PENDING_MEMORY])

    def test_pod_limit_is_not_cpu_or_memory(self):
        for message in ("0/3 nodes are available: 3 Insufficient pods.",
                        "Too many pods", "node has reached the maximum number of pods"):
            self.assertEqual(diag.classify_pending_reasons(message),
                             [diag.REASON_PENDING_POD_LIMIT], message)

    def test_volume_node_affinity_conflict_is_volume_not_node_affinity(self):
        # 'volume node affinity conflict' 는 'node affinity' 를 포함한다. 순서가 틀리면 볼륨 AZ
        # 문제를 셀렉터 문제로 오보고한다.
        self.assertEqual(diag.classify_pending_reasons(
            "0/3 nodes are available: 3 node(s) had volume node affinity conflict."),
            [diag.REASON_PENDING_VOLUME])

    def test_pvc_classes(self):
        for message in ("pod has unbound immediate PersistentVolumeClaims",
                        'persistentvolumeclaim "data-0" not found',
                        "AttachVolume.Attach failed for volume"):
            self.assertEqual(diag.classify_pending_reasons(message),
                             [diag.REASON_PENDING_VOLUME], message)

    def test_pod_anti_affinity_is_its_own_class_and_node_solvable(self):
        for message in ("0/3 nodes are available: 3 node(s) didn't match pod anti-affinity "
                        "rules.",
                        "0/3 nodes are available: 3 node(s) didn't satisfy existing pods "
                        "anti-affinity rules."):
            self.assertEqual(diag.classify_pending_reasons(message),
                             [diag.REASON_PENDING_ANTI_AFFINITY], message)
        self.assertIn(diag.REASON_PENDING_ANTI_AFFINITY, diag.CAP_ATTRIBUTABLE)

    def test_node_affinity_and_taint_classes(self):
        self.assertEqual(diag.classify_pending_reasons(
            "0/5 nodes are available: 5 node(s) didn't match Pod's node affinity/selector."),
            [diag.REASON_PENDING_AFFINITY])
        self.assertEqual(diag.classify_pending_reasons(
            "0/5 nodes are available: 5 node(s) had untolerated taint {dedicated: db}."),
            [diag.REASON_PENDING_TAINT])

    def test_quota_ip_and_provisioning_classes(self):
        self.assertEqual(diag.classify_pending_reasons(
            "Could not launch instances: VcpuLimitExceeded"), [diag.REASON_PENDING_QUOTA])
        self.assertEqual(diag.classify_pending_reasons(
            "InsufficientFreeAddressesInSubnet: subnet-123"), [diag.REASON_PENDING_IP])
        self.assertEqual(diag.classify_pending_reasons(
            "pod triggered scale-up: [{eks-asg-1 3->4}]"),
            [diag.REASON_PENDING_PROVISIONING])

    def test_mixed_message_preserves_every_reason(self):
        # 핵심 회귀: 첫 매칭만 쓰면 CPU 단독 원인으로 오보고하고 상한 상향이 해결책이라는 잘못된
        # 결론으로 이어진다.
        reasons = diag.classify_pending_reasons(
            "0/6 nodes are available: 2 Insufficient cpu, 4 node(s) didn't match Pod's node "
            "affinity/selector.")
        self.assertEqual(sorted(reasons),
                         sorted([diag.REASON_PENDING_CPU, diag.REASON_PENDING_AFFINITY]))

    def test_unknown_message_is_unknown_not_ok(self):
        self.assertEqual(diag.classify_pending_reasons("something nobody parsed"), [])
        self.assertEqual(diag.classify_pending_reason("something nobody parsed"),
                         diag.REASON_PENDING_UNKNOWN)
        self.assertEqual(diag.classify_pending_reason(""), diag.REASON_PENDING_UNKNOWN)
        self.assertEqual(diag.classify_pending_reason(None), diag.REASON_PENDING_UNKNOWN)

    def test_cap_message_detection(self):
        self.assertTrue(diag.cap_message_seen([
            "pod didn't trigger scale-up: 1 max node group size reached"]))
        self.assertFalse(diag.cap_message_seen(["pod triggered scale-up"]))


class TargetingTests(unittest.TestCase):
    def affinity(self, *expressions_per_term):
        return {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {
            "nodeSelectorTerms": [{"matchExpressions": list(expressions)}
                                  for expressions in expressions_per_term]}}}

    def test_node_selector_match_and_mismatch(self):
        self.assertEqual(diag.pod_nodegroup_targeting(
            pending_pod(node_selector={diag.NODEGROUP_LABEL: NG}), NG),
            diag.TARGETING_TARGETS)
        self.assertEqual(diag.pod_nodegroup_targeting(
            pending_pod(node_selector={diag.NODEGROUP_LABEL: "other-ng"}), NG),
            diag.TARGETING_EXCLUDED)

    def test_unconstrained_pod_is_in_scope(self):
        self.assertEqual(diag.pod_nodegroup_targeting(pending_pod(), NG),
                         diag.TARGETING_UNCONSTRAINED)

    def test_terms_are_or_and_expressions_are_and(self):
        # term1 은 우리 노드그룹을 배제하지만 term2 가 허용한다 → OR 이므로 배치 가능.
        affinity = self.affinity(
            [{"key": diag.NODEGROUP_LABEL, "operator": "In", "values": ["apps-ng"]}],
            [{"key": diag.NODEGROUP_LABEL, "operator": "In", "values": [NG]}])
        self.assertEqual(diag.pod_nodegroup_targeting(pending_pod(affinity=affinity), NG),
                         diag.TARGETING_TARGETS)

    def test_and_inside_a_term_is_not_bypassed_by_one_match(self):
        # 한 term 안에서 In 이 맞아도 같은 term 의 NotIn 이 배제한다 → 그 term 은 deny.
        affinity = self.affinity(
            [{"key": diag.NODEGROUP_LABEL, "operator": "In", "values": [NG, "apps-ng"]},
             {"key": diag.NODEGROUP_LABEL, "operator": "NotIn", "values": [NG]}])
        self.assertEqual(diag.pod_nodegroup_targeting(pending_pod(affinity=affinity), NG),
                         diag.TARGETING_EXCLUDED)

    def test_all_terms_denying_is_excluded(self):
        affinity = self.affinity(
            [{"key": diag.NODEGROUP_LABEL, "operator": "NotIn", "values": [NG]}],
            [{"key": diag.NODEGROUP_LABEL, "operator": "In", "values": ["apps-ng"]}])
        self.assertEqual(diag.pod_nodegroup_targeting(pending_pod(affinity=affinity), NG),
                         diag.TARGETING_EXCLUDED)

    def test_unevaluable_operator_is_unknown_not_targets(self):
        affinity = self.affinity(
            [{"key": diag.NODEGROUP_LABEL, "operator": "Gt", "values": ["3"]}])
        self.assertEqual(diag.pod_nodegroup_targeting(pending_pod(affinity=affinity), NG),
                         diag.TARGETING_UNKNOWN)

    def test_terms_on_other_keys_only_remain_unconstrained(self):
        affinity = self.affinity(
            [{"key": "topology.kubernetes.io/zone", "operator": "In",
              "values": ["ap-northeast-2a"]}])
        self.assertEqual(diag.pod_nodegroup_targeting(pending_pod(affinity=affinity), NG),
                         diag.TARGETING_UNCONSTRAINED)


class EventCorrelationTests(unittest.TestCase):
    def event(self, uid, message, age=60, reason="FailedScheduling"):
        return {"involvedObject": {"uid": uid, "kind": "Pod"}, "reason": reason,
                "type": "Warning", "message": message, "count": 2,
                "lastTimestamp": rfc3339(NOW - age)}

    def test_only_uid_matches(self):
        self.assertEqual(diag.correlate_events([self.event(OTHER_UID, "Insufficient cpu")],
                                               uid=POD_UID, now=NOW), [])

    def test_stale_event_is_not_recent_evidence(self):
        events = [self.event(POD_UID, "Insufficient cpu", age=7200)]
        self.assertEqual(diag.correlate_events(events, uid=POD_UID, now=NOW,
                                               window_seconds=1800), [])
        stale = diag.correlate_events(events, uid=POD_UID, now=NOW, window_seconds=1800,
                                      include_stale=True)
        self.assertEqual(len(stale), 1)
        self.assertFalse(stale[0]["recent"])

    def test_future_event_beyond_skew_is_excluded(self):
        # max(0, now-stamp) 로 뭉개면 미래 타임스탬프가 age 0 이 되어 가장 강한 증거로 올라간다.
        events = [self.event(POD_UID, "Insufficient cpu", age=-86400)]
        self.assertEqual(diag.correlate_events(events, uid=POD_UID, now=NOW), [])
        kept = diag.correlate_events(events, uid=POD_UID, now=NOW, include_stale=True)
        self.assertTrue(kept[0]["future_beyond_skew"])
        self.assertFalse(kept[0]["recent"])
        self.assertLess(kept[0]["age_seconds"], 0)

    def test_small_future_skew_is_still_recent(self):
        events = [self.event(POD_UID, "Insufficient cpu", age=-30)]
        rows = diag.correlate_events(events, uid=POD_UID, now=NOW)
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0]["future_beyond_skew"])

    def test_unparsable_timestamp_is_never_recent(self):
        events = [{"involvedObject": {"uid": POD_UID}, "message": "x",
                   "lastTimestamp": "not-a-time"}]
        self.assertEqual(diag.correlate_events(events, uid=POD_UID, now=NOW), [])

    def test_series_last_observed_time_is_used(self):
        events = [{"involvedObject": {"uid": POD_UID}, "message": "Insufficient cpu",
                   "series": {"lastObservedTime": rfc3339(NOW - 30), "count": 5}}]
        rows = diag.correlate_events(events, uid=POD_UID, now=NOW)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["age_seconds"], 30)

    def test_regarding_field_also_correlates(self):
        events = [{"regarding": {"uid": POD_UID}, "note": "Insufficient memory",
                   "eventTime": rfc3339(NOW - 10)}]
        self.assertEqual(diag.correlate_events(events, uid=POD_UID, now=NOW)[0]["message"],
                         "Insufficient memory")

    def test_rfc3339_offset_parsing(self):
        self.assertEqual(diag.parse_rfc3339("2026-10-24T09:00:00+09:00"),
                         diag.parse_rfc3339("2026-10-24T00:00:00Z"))
        self.assertIsNone(diag.parse_rfc3339(""))


# =============================================================================== 용량/노드
class CapacityTests(unittest.TestCase):
    def test_at_max_uses_verified_asg_capacity(self):
        state = diag.capacity_state(nodegroup_json(desired=3, maximum=5), CONFIG,
                                    asg=asg_data(desired=5, maximum=5))
        self.assertTrue(state["asg_verified"])
        self.assertTrue(state["at_max"])
        self.assertEqual(state["headroom"], 0)
        self.assertTrue(state["eks_asg_desired_mismatch"])

    def test_eks_desired_lag_does_not_hide_at_max(self):
        # EKS 가 3 이라고 해도 ASG 가 이미 5/5 면 상한이다. EKS 값을 현재 용량으로 쓰면 놓친다.
        state = diag.capacity_state(nodegroup_json(desired=3, maximum=5), CONFIG,
                                    asg=asg_data(desired=5, maximum=5))
        self.assertEqual(state["current_desired"], 5)
        self.assertEqual(state["eks_desired"], 3)

    def test_unverified_asg_makes_capacity_unknown_not_at_max(self):
        # 다른 이름의 ASG → 노드그룹이 선언한 ASG 가 아니므로 신뢰하지 않는다.
        state = diag.capacity_state(nodegroup_json(desired=5, maximum=5), CONFIG,
                                    asg=asg_data(name="eks-some-other-ng", desired=5))
        self.assertFalse(state["asg_verified"])
        self.assertFalse(state["sizes_known"])
        self.assertFalse(state["at_max"])

    def test_missing_asg_makes_capacity_unknown(self):
        state = diag.capacity_state(nodegroup_json(desired=5, maximum=5), CONFIG, asg=None)
        self.assertFalse(state["asg_verified"])
        self.assertFalse(state["at_max"])
        self.assertTrue(state["bounds_known"])

    def test_not_at_max_with_headroom(self):
        state = diag.capacity_state(nodegroup_json(), CONFIG, asg=asg_data(desired=4))
        self.assertFalse(state["at_max"])
        self.assertEqual(state["headroom"], 1)

    def test_desired_drift_is_not_config_drift(self):
        # 오토스케일러가 desired 를 움직이는 것은 정상이다.
        state = diag.capacity_state(nodegroup_json(desired=5), CONFIG, asg=asg_data(desired=5))
        self.assertEqual(state["config_drift"], [])

    def test_min_max_drift_is_reported(self):
        state = diag.capacity_state(nodegroup_json(minimum=2, maximum=8), CONFIG,
                                    asg=asg_data(maximum=8))
        self.assertEqual(sorted(row["field"] for row in state["config_drift"]),
                         ["max_nodes", "min_nodes"])

    def test_missing_scaling_config_is_unknown_not_at_max(self):
        state = diag.capacity_state({"nodegroup": {}}, CONFIG, asg=None)
        self.assertFalse(state["sizes_known"])
        self.assertFalse(state["bounds_known"])
        self.assertFalse(state["at_max"])

    def test_health_issues_surface(self):
        state = diag.capacity_state(
            nodegroup_json(issues=[{"code": "AsgInstanceLaunchFailures"}]), CONFIG,
            asg=asg_data())
        self.assertEqual(state["health_issues"], ["AsgInstanceLaunchFailures"])


class TargetNodeTests(unittest.TestCase):
    def test_other_nodegroup_nodes_do_not_count(self):
        nodes = diag.target_group_nodes(
            [node("n1"), node("n2"), node("x1", nodegroup="apps-ng"),
             node("x2", nodegroup="apps-ng")], CONFIG)
        self.assertEqual(nodes["target_total"], 2)
        self.assertEqual(nodes["cluster_total"], 4)
        self.assertEqual(nodes["other_nodegroup_total"], 2)

    def test_unknown_ready_is_not_ready(self):
        nodes = diag.target_group_nodes([node("n1", ready="Unknown")], CONFIG)
        self.assertEqual(nodes["target_ready"], 0)
        self.assertEqual(len(nodes["target_not_ready"]), 1)

    def test_cordoned_node_is_not_counted_ready(self):
        nodes = diag.target_group_nodes([node("n1", unschedulable=True)], CONFIG)
        self.assertEqual(nodes["target_ready"], 0)


# =============================================================================== exporter
class ExporterSelectionTests(unittest.TestCase):
    def test_production_auto_discovery_contract(self):
        pods = diag.select_exporter_pods([exporter_pod()])
        self.assertEqual(len(pods), 1)
        self.assertEqual(pods[0]["exporter_type"], "mysql")

    def test_production_initial_deploy_sh_contract(self):
        # deploy.sh 최초 배포분은 managed-by=deploy-sh 다. 셀렉터에 managed-by 를 넣으면 놓친다.
        pod = exporter_pod(name="mysql-exporter-orders", labels={
            "app": "mysql-exporter", "target": "orders", "component": "database-exporter",
            "exporter-type": "mysql", "managed-by": "deploy-sh"})
        self.assertEqual(len(diag.select_exporter_pods([pod])), 1)

    def test_workshop_auto_discovery_contract(self):
        pod = exporter_pod(name="mysql-exporter", namespace="observability", labels={
            "app": "mysql-exporter", "db-discovery/managed-by": "auto-discovery",
            "db-discovery/exporter-type": "mysql"})
        pods = diag.select_exporter_pods([pod])
        self.assertEqual(len(pods), 1)
        self.assertEqual(pods[0]["exporter_type"], "mysql")

    def test_workshop_repo_helm_chart_contract(self):
        # helm-charts/*-exporter 의 selectorLabels 는 app.kubernetes.io/name 만 붙인다.
        pod = exporter_pod(name="release-mssql-exporter", namespace="observability", labels={
            "app.kubernetes.io/name": "mssql-exporter",
            "app.kubernetes.io/instance": "release",
            "app.kubernetes.io/managed-by": "Helm"})
        pods = diag.select_exporter_pods([pod])
        self.assertEqual(len(pods), 1)
        self.assertEqual(pods[0]["exporter_type"], "mssql-exporter")
        self.assertEqual(pods[0]["deployment"], "release")

    def test_workshop_upstream_prometheus_community_chart_contract(self):
        # WORKSHOP Makefile 은 prometheus-community 차트를 설치한다
        # (svc/mysql-exporter-prometheus-mysql-exporter). 리포 차트 이름만 열거하면 최초
        # Helm 배포분을 전부 놓친다.
        for chart in ("prometheus-mysql-exporter", "prometheus-postgres-exporter",
                      "prometheus-redis-exporter", "prometheus-mssql-exporter"):
            pod = exporter_pod(name="x", namespace="observability", labels={
                "app.kubernetes.io/name": chart,
                "app.kubernetes.io/instance": "mysql-exporter",
                "app.kubernetes.io/managed-by": "Helm"})
            self.assertEqual(len(diag.select_exporter_pods([pod])), 1, chart)

    def test_pod_name_is_never_exporter_ownership(self):
        pod = exporter_pod(labels={})
        pod["metadata"]["name"] = "production-mysql-exporter"
        self.assertEqual(diag.select_exporter_pods([pod]), [])

    def test_only_status_report_is_exposed_as_the_entrypoint(self):
        # core 의 CLI 는 run_status 를 (config, runner) 로 기대한다. 호환되지 않는 같은 이름을
        # 노출하면 core 가 그 경로를 고를 때 TypeError 로 떨어진다.
        self.assertTrue(callable(diag.status_report))
        self.assertFalse(hasattr(diag, "run_status"))

    def test_shared_collection_pods_are_not_selected(self):
        for labels in ({"app": "prometheus"}, {"app": "yace-exporter"},
                       {"app": "cloudwatch-exporter"},
                       {"app.kubernetes.io/name": "prometheus"}, {}):
            self.assertEqual(diag.select_exporter_pods([exporter_pod(labels=labels)]), [],
                             labels)

    def test_namespace_is_not_hardcoded_for_either_repo(self):
        # PRODUCTION 은 db-monitoring, WORKSHOP 은 observability 를 쓴다. 라벨이 계약이고
        # 네임스페이스는 호출자가 필터를 줄 때만 적용된다.
        prod = exporter_pod(namespace="db-monitoring")
        workshop = exporter_pod(name="mysql-exporter", namespace="observability", labels={
            "db-discovery/managed-by": "auto-discovery"})
        self.assertEqual(len(diag.select_exporter_pods([prod, workshop])), 2)
        self.assertEqual(len(diag.select_exporter_pods([prod, workshop],
                                                       namespace="observability")), 1)
        source = (LIB / "dbops_autoscaler" / "diagnostics.py").read_text(encoding="utf-8")
        for token in ('"db-monitoring"', "'db-monitoring'", '"observability"'):
            self.assertNotIn(token, source)

    def test_selector_strings_cover_all_three_contracts(self):
        self.assertEqual(diag.exporter_label_selectors(), [
            "component=database-exporter",
            "db-discovery/managed-by=auto-discovery",
            "app.kubernetes.io/name in (%s)" % ",".join(diag.EXPORTER_CHART_NAMES)])


class ControllerIdentityTests(unittest.TestCase):
    def test_rendered_name_from_config_is_preferred(self):
        self.assertEqual(diag.controller_name(CONFIG_NAMED),
                         ("dbops-cluster-autoscaler", "config:autoscaler_deployment_name"))

    def test_without_a_rendered_name_the_fallback_is_marked(self):
        name, source = diag.controller_name(CONFIG)
        self.assertEqual(name, diag.CONTROLLER_NAME_FALLBACK)
        self.assertEqual(source, "fallback_convention")

    def test_absence_under_a_guessed_name_is_not_proven(self):
        health = diag.controller_health(None, enabled=True, name_source="fallback_convention")
        self.assertFalse(health["present"])
        self.assertFalse(health["absence_proven"])

    def test_absence_under_a_known_name_is_proven(self):
        health = diag.controller_health(None, enabled=True,
                                        name_source="config:autoscaler_deployment_name")
        self.assertTrue(health["absence_proven"])

    def test_absent_controller_while_disabled_is_expected(self):
        health = diag.controller_health(None, enabled=False, name_source="fallback_convention")
        self.assertTrue(health["expected_absent"])

    def test_partially_ready_is_not_ready(self):
        health = diag.controller_health(ca_deployment(ready=0, replicas=1), enabled=True)
        self.assertFalse(health["ready"])

    def test_only_image_tag_is_reported_never_env(self):
        health = diag.controller_health(ca_deployment(), enabled=True)
        self.assertEqual(health["image_tags"], ["v1.32.0"])
        blob = json.dumps(health)
        self.assertNotIn("env", blob)
        self.assertNotIn("must-not-leak", blob)


# =============================================================================== 단계 사다리
class StageLadderTests(unittest.TestCase):
    def sections(self, **overrides):
        base = {
            "enabled": True,
            "capacity": {"sizes_known": True, "asg_verified": True, "asg_name": ASG,
                         "current_desired": 3, "current_max": 5, "at_max": False},
            "instances": {"observed": True, "running": 3, "pending": 0},
            "nodes": {"observed": True, "target_ready": 3, "target_total": 3,
                      "cluster_total": 7},
            "exporters": {"observed": True, "total": 2, "ready": 2},
            "controller": {"observed": True, "present": True, "ready": True,
                           "ready_replicas": 1, "replicas": 1, "absence_proven": True},
        }
        base.update(overrides)
        return base

    def states(self, sections):
        return dict((row["stage"], row["state"]) for row in diag.stage_ladder(sections))

    def test_all_five_stages_are_distinct_facts(self):
        self.assertEqual(sorted(self.states(self.sections())), sorted([
            diag.STAGE_CA_RUNNING, diag.STAGE_AWS_CAPACITY, diag.STAGE_NODES_READY,
            diag.STAGE_EXPORTERS_READY, diag.STAGE_SCRAPE]))

    def test_scrape_stage_is_always_unverified(self):
        for sections in (self.sections(),
                         self.sections(exporters={"observed": True, "total": 9, "ready": 9})):
            self.assertEqual(self.states(sections)[diag.STAGE_SCRAPE], diag.STATE_UNVERIFIED)

    def test_no_stage_claims_a_scale_event_happened(self):
        rows = diag.stage_ladder(self.sections())
        blob = json.dumps(rows)
        self.assertIn("current state, not a scale event", blob)
        for row in rows:
            self.assertNotIn("scaled up", row["evidence"])
            self.assertNotIn("scale event occurred", row["evidence"])

    def test_controller_running_does_not_imply_aws_capacity(self):
        states = self.states(self.sections(instances={"observed": True, "running": 1,
                                                      "pending": 1}))
        self.assertEqual(states[diag.STAGE_CA_RUNNING], diag.STATE_CONFIRMED)
        self.assertEqual(states[diag.STAGE_AWS_CAPACITY], diag.STATE_NOT_CONFIRMED)

    def test_aws_capacity_does_not_imply_nodes_ready(self):
        states = self.states(self.sections(nodes={"observed": True, "target_ready": 1,
                                                  "target_total": 3, "cluster_total": 7}))
        self.assertEqual(states[diag.STAGE_AWS_CAPACITY], diag.STATE_CONFIRMED)
        self.assertEqual(states[diag.STAGE_NODES_READY], diag.STATE_NOT_CONFIRMED)

    def test_nodes_ready_does_not_imply_exporters_ready(self):
        states = self.states(self.sections(exporters={"observed": True, "total": 2,
                                                      "ready": 1}))
        self.assertEqual(states[diag.STAGE_NODES_READY], diag.STATE_CONFIRMED)
        self.assertEqual(states[diag.STAGE_EXPORTERS_READY], diag.STATE_NOT_CONFIRMED)

    def test_unreadable_sections_become_unknown_not_confirmed(self):
        states = self.states(self.sections(
            controller={"observed": False}, instances={"observed": False},
            nodes={"observed": False}, exporters={"observed": False}))
        for stage in (diag.STAGE_CA_RUNNING, diag.STAGE_AWS_CAPACITY, diag.STAGE_NODES_READY,
                      diag.STAGE_EXPORTERS_READY):
            self.assertEqual(states[stage], diag.STATE_UNKNOWN, stage)

    def test_unverified_asg_makes_the_capacity_stage_unknown(self):
        states = self.states(self.sections(
            capacity={"sizes_known": False, "asg_verified": False, "at_max": False}))
        self.assertEqual(states[diag.STAGE_AWS_CAPACITY], diag.STATE_UNKNOWN)

    def test_disabled_controller_absence_is_expected_absent(self):
        states = self.states(self.sections(
            enabled=False, controller={"observed": True, "present": False, "ready": False,
                                       "absence_proven": True}))
        self.assertEqual(states[diag.STAGE_CA_RUNNING], diag.STATE_EXPECTED_ABSENT)

    def test_guessed_name_absence_is_unknown_not_absent(self):
        states = self.states(self.sections(
            controller={"observed": True, "present": False, "ready": False,
                        "absence_proven": False}))
        self.assertEqual(states[diag.STAGE_CA_RUNNING], diag.STATE_UNKNOWN)

    def test_no_matching_exporter_is_not_confirmed_with_selector_evidence(self):
        rows = dict((row["stage"], row) for row in diag.stage_ladder(
            self.sections(exporters={"observed": True, "total": 0, "ready": 0})))
        row = rows[diag.STAGE_EXPORTERS_READY]
        self.assertEqual(row["state"], diag.STATE_NOT_CONFIRMED)
        self.assertIn("db-discovery/managed-by=auto-discovery", row["evidence"])
        self.assertIn("app.kubernetes.io/name in", row["evidence"])


# =============================================================================== 판정
class AssessTests(unittest.TestCase):
    def test_clean_cluster_is_ok(self):
        report = report_of(observation())
        self.assertEqual(report["health"], diag.HEALTH_OK)
        self.assertEqual(report["exit_code"], 0)
        self.assertEqual(report["reasons"], [])
        self.assertEqual(report["unknown_triggers"], [])
        self.assertEqual(report["actions_taken"], [])
        self.assertTrue(report["read_only"])

    def test_at_max_with_cpu_pending_is_attributed_with_evidence(self):
        report = report_of(at_max_observation(
            pending_pods={"ok": True, "items": [pending_pod()]}))
        self.assertIn(diag.REASON_AT_MAX, report["reasons"])
        self.assertIn(diag.REASON_PENDING_CPU, report["reasons"])
        self.assertEqual(report["pending"]["cap_attributed_total"], 1)
        self.assertEqual(report["pending"]["cap_unrelated_total"], 0)
        self.assertEqual(report["health"], diag.HEALTH_AT_MAX)
        self.assertEqual(report["exit_code"], 2)
        self.assertIn("pending_cap_attributed",
                      [row["topic"] for row in report["evidence"]])
        attributed = report["pending"]["cap_attributed"][0]
        self.assertTrue(attributed["has_evidence"])
        self.assertTrue(attributed["cap_sole_cause"])

    def test_at_max_with_affinity_pending_is_not_blamed_on_the_cap(self):
        report = report_of(at_max_observation(pending_pods={"ok": True, "items": [pending_pod(
            message="0/5 nodes are available: 5 node(s) didn't match Pod's node "
                    "affinity/selector.")]}))
        self.assertIn(diag.REASON_AT_MAX, report["reasons"])
        self.assertEqual(report["pending"]["cap_attributed_total"], 0)
        self.assertEqual(report["pending"]["cap_unrelated_total"], 1)
        self.assertEqual(report["health"], diag.HEALTH_DEGRADED)
        self.assertIn("unlikely to schedule",
                      report["pending"]["cap_unrelated"][0]["explanation"])
        self.assertIn("pending_not_caused_by_cap",
                      [row["topic"] for row in report["evidence"]])
        self.assertTrue(any("상한만 올려서는" in line for line in report["guidance_ko"]))

    def test_mixed_reasons_on_one_pod_do_not_declare_the_cap_sole_cause(self):
        report = report_of(at_max_observation(pending_pods={"ok": True, "items": [pending_pod(
            message="0/5 nodes are available: 2 Insufficient cpu, 3 node(s) didn't match "
                    "Pod's node affinity/selector.")]}))
        self.assertEqual(report["pending"]["cap_attributed_total"], 0)
        self.assertEqual(report["pending"]["mixed_causes_total"], 1)
        self.assertIn(diag.REASON_PENDING_MIXED, report["reasons"])
        self.assertIn(diag.REASON_PENDING_CPU, report["reasons"])
        self.assertIn(diag.REASON_PENDING_AFFINITY, report["reasons"])
        self.assertEqual(report["health"], diag.HEALTH_DEGRADED)
        row = report["pending"]["mixed_causes"][0]
        self.assertFalse(row["cap_sole_cause"])
        self.assertIn("NOT proven to be the sole cause", row["explanation"])

    def test_capacity_reason_with_unclassified_text_is_mixed_not_attributed(self):
        events = [{"involvedObject": {"uid": POD_UID}, "reason": "FailedScheduling",
                   "type": "Warning", "lastTimestamp": rfc3339(NOW - 60),
                   "message": "some new scheduler text nobody has a pattern for"}]
        report = report_of(at_max_observation(
            pending_pods={"ok": True, "items": [pending_pod()]},
            events={"ok": True, "items": events}))
        self.assertEqual(report["pending"]["cap_attributed_total"], 0)
        self.assertEqual(report["pending"]["mixed_causes_total"], 1)

    def test_anti_affinity_at_max_is_attributable(self):
        report = report_of(at_max_observation(pending_pods={"ok": True, "items": [pending_pod(
            message="0/5 nodes are available: 5 node(s) didn't match pod anti-affinity "
                    "rules.")]}))
        self.assertEqual(report["pending"]["cap_attributed_total"], 1)
        self.assertTrue(any("노드 증설로 풀릴 수 있고" in line
                            for line in report["guidance_ko"]))

    def test_multiple_pods_are_separated_by_cause(self):
        report = report_of(at_max_observation(pending_pods={"ok": True, "items": [
            pending_pod(name="cap-cpu", uid=POD_UID),
            pending_pod(name="cap-mem", uid="c1", message="3 Insufficient memory."),
            pending_pod(name="pvc", uid="c2",
                        message="pod has unbound immediate PersistentVolumeClaims"),
            pending_pod(name="taint", uid="c3",
                        message="5 node(s) had untolerated taint {dedicated: db}")]}))
        self.assertEqual(sorted(row["name"] for row in report["pending"]["cap_attributed"]),
                         ["cap-cpu", "cap-mem"])
        self.assertEqual(sorted(row["name"] for row in report["pending"]["cap_unrelated"]),
                         ["pvc", "taint"])

    def test_pod_bound_to_another_nodegroup_is_not_attributed_to_our_cap(self):
        report = report_of(at_max_observation(pending_pods={"ok": True, "items": [pending_pod(
            node_selector={diag.NODEGROUP_LABEL: "apps-ng"})]}))
        self.assertEqual(report["pending"]["cap_attributed_total"], 0)
        self.assertEqual(report["pending"]["cap_unrelated_total"], 1)
        self.assertIn("exclude this nodegroup",
                      report["pending"]["cap_unrelated"][0]["explanation"])

    def test_unevaluable_affinity_is_not_attributed_to_our_cap(self):
        affinity = {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {
            "nodeSelectorTerms": [{"matchExpressions": [
                {"key": diag.NODEGROUP_LABEL, "operator": "Gt", "values": ["3"]}]}]}}}
        report = report_of(at_max_observation(pending_pods={"ok": True, "items": [
            pending_pod(affinity=affinity)]}))
        self.assertEqual(report["pending"]["cap_attributed_total"], 0)
        self.assertEqual(report["pending"]["mixed_causes_total"], 1)

    def test_controller_cap_statement_is_strong_evidence(self):
        pod = pending_pod(message=None)
        events = [{"involvedObject": {"uid": POD_UID}, "reason": "NotTriggerScaleUp",
                   "type": "Normal", "lastTimestamp": rfc3339(NOW - 60),
                   "message": "pod didn't trigger scale-up: 1 max node group size reached"}]
        report = report_of(at_max_observation(pending_pods={"ok": True, "items": [pod]},
                                              events={"ok": True, "items": events}))
        self.assertTrue(report["pending"]["unclassified_total"]
                        or report["pending"]["mixed_causes_total"])
        self.assertIn(diag.REASON_AT_MAX, report["reasons"])
        self.assertNotEqual(report["health"], diag.HEALTH_OK)

    def test_at_max_without_pending_is_at_max_not_degraded(self):
        report = report_of(at_max_observation())
        self.assertEqual(report["health"], diag.HEALTH_AT_MAX)
        self.assertIn(diag.REASON_AT_MAX, report["reasons"])

    def test_capacity_pending_below_max_is_degraded(self):
        report = report_of(observation(pending_pods={"ok": True, "items": [pending_pod()]}))
        self.assertEqual(report["health"], diag.HEALTH_DEGRADED)
        self.assertNotIn(diag.REASON_AT_MAX, report["reasons"])

    def test_unclassified_pending_is_never_healthy(self):
        report = report_of(observation(
            pending_pods={"ok": True, "items": [pending_pod(message="mystery")]}))
        self.assertEqual(report["health"], diag.HEALTH_DEGRADED)
        self.assertIn(diag.REASON_PENDING_UNKNOWN, report["reasons"])
        self.assertEqual(report["pending"]["unclassified_total"], 1)

    def test_pending_with_no_message_at_all_is_unknown_class(self):
        report = report_of(observation(
            pending_pods={"ok": True, "items": [pending_pod(message=None)]}))
        self.assertIn(diag.REASON_PENDING_UNKNOWN, report["reasons"])
        self.assertFalse(report["pending"]["unclassified"][0]["has_evidence"])
        self.assertNotEqual(report["health"], diag.HEALTH_OK)

    def test_provisioning_in_flight_is_not_degraded(self):
        report = report_of(observation(pending_pods={"ok": True, "items": [pending_pod(
            message="pod triggered scale-up: [{eks-asg-1 3->4}]")]}))
        self.assertEqual(report["health"], diag.HEALTH_OK)
        self.assertEqual(len(report["pending"]["provisioning_in_flight"]), 1)

    def test_api_failure_is_unknown_never_healthy(self):
        report = report_of(observation(
            nodegroup={"ok": False, "data": None}, asg={"ok": False, "data": None},
            unknowns=[{"probe": "eks_describe_nodegroup",
                       "detail": "aws rc=255: AccessDenied"}]))
        self.assertEqual(report["health"], diag.HEALTH_UNKNOWN)
        self.assertEqual(report["exit_code"], 6)
        self.assertIn(diag.REASON_API_ERROR, report["reasons"])
        self.assertFalse(report["capacity"]["at_max"])

    def test_every_unreadable_section_forces_unknown(self):
        for key in ("nodes", "pending_pods", "events", "exporter_pods",
                    "controller_deployment", "asg", "instances"):
            payload = {"ok": False, "items": [], "data": None}
            report = report_of(observation(**{key: payload}))
            self.assertEqual(report["health"], diag.HEALTH_UNKNOWN, key)
            self.assertEqual(report["exit_code"], 6, key)
            self.assertTrue(report["unknown_triggers"], key)

    def test_unverified_asg_alone_forces_unknown(self):
        report = report_of(observation(asg={"ok": True,
                                            "data": asg_data(name="eks-other-ng")}))
        self.assertEqual(report["health"], diag.HEALTH_UNKNOWN)
        self.assertIn("asg_unverified", report["unknown_triggers"])

    def test_sizes_unknown_with_successful_calls_still_unknown(self):
        report = report_of(observation(
            nodegroup={"ok": True, "data": {"nodegroup": {"nodegroupName": NG}}},
            asg={"ok": True, "data": asg_data(name="")}))
        self.assertEqual(report["health"], diag.HEALTH_UNKNOWN)
        self.assertIn("capacity_sizes_unknown", report["unknown_triggers"])

    def test_guessed_controller_name_absence_is_unknown_not_ok(self):
        report = diag.assess(observation(
            controller_deployment={"ok": True, "data": None, "present": False}),
            CONFIG, now=NOW)
        self.assertEqual(report["health"], diag.HEALTH_UNKNOWN)
        self.assertIn("controller_absence_unproven", report["unknown_triggers"])
        self.assertNotIn(diag.REASON_CONTROLLER_UNHEALTHY, report["reasons"])

    def test_drift_and_node_and_controller_problems_degrade(self):
        report = report_of(observation(
            nodegroup={"ok": True, "data": nodegroup_json(minimum=1, maximum=9)},
            asg={"ok": True, "data": asg_data(maximum=9)},
            nodes={"ok": True, "items": [node("n1"), node("n2", ready="False")]},
            controller_deployment={"ok": True, "data": ca_deployment(ready=0),
                                   "present": True}))
        self.assertEqual(report["health"], diag.HEALTH_DEGRADED)
        for reason in (diag.REASON_CONFIG_DRIFT, diag.REASON_NODES_NOT_READY,
                       diag.REASON_CONTROLLER_UNHEALTHY):
            self.assertIn(reason, report["reasons"])

    def test_disabled_config_reports_disabled_without_controller_defect(self):
        report = diag.assess(observation(
            controller_deployment={"ok": True, "data": None, "present": False}),
            dict(CONFIG_NAMED, enabled=False), now=NOW)
        self.assertIn(diag.REASON_DISABLED, report["reasons"])
        self.assertNotIn(diag.REASON_CONTROLLER_UNHEALTHY, report["reasons"])
        self.assertEqual(report["health"], diag.HEALTH_OK)

    def test_at_max_uses_target_nodegroup_only_not_whole_cluster(self):
        nodes = [node("n%d" % index) for index in range(5)]
        nodes += [node("other-%d" % index, nodegroup="apps-ng") for index in range(20)]
        report = report_of(at_max_observation(nodes={"ok": True, "items": nodes}))
        self.assertEqual(report["health"], diag.HEALTH_AT_MAX)
        self.assertEqual(report["nodes"]["target_total"], 5)
        self.assertEqual(report["nodes"]["cluster_total"], 25)
        self.assertTrue(any("are NOT used" in row["fact"] for row in report["evidence"]
                            if row["topic"] == "nodes"))

    def test_report_never_claims_scrape_verification(self):
        report = report_of(observation())
        self.assertFalse(report["exporters"]["scrape_verified"])
        scrape = [row for row in report["stages"]
                  if row["stage"] == diag.STAGE_SCRAPE][0]
        self.assertEqual(scrape["state"], diag.STATE_UNVERIFIED)
        self.assertTrue(any("수집 성공의 증거가 아닙니다" in line
                            for line in report["guidance_ko"]))

    def test_report_is_json_serialisable(self):
        report = report_of(at_max_observation(
            pending_pods={"ok": True, "items": [pending_pod()]}))
        blob = json.dumps(report, ensure_ascii=True, sort_keys=True)
        self.assertIn("scrape_metrics_confirmed", blob)
        self.assertEqual(json.loads(blob)["health"], diag.HEALTH_AT_MAX)

    def test_exit_code_mapping_is_complete_and_fail_closed(self):
        self.assertEqual(diag.EXIT_BY_HEALTH, {diag.HEALTH_OK: 0, diag.HEALTH_AT_MAX: 2,
                                               diag.HEALTH_DEGRADED: 4,
                                               diag.HEALTH_UNKNOWN: 6})

    def test_config_snapshot_defaults_match_the_declared_contract(self):
        report = diag.assess(observation(), {}, now=NOW)
        self.assertEqual(report["config"]["min_nodes"], 3)
        self.assertEqual(report["config"]["desired_nodes"], 3)
        self.assertEqual(report["config"]["max_nodes"], 5)
        self.assertEqual(report["config"]["image_tag"], "v1.35.0")
        self.assertEqual(report["config"]["namespace"], "kube-system")
        self.assertEqual(report["config"]["account_id"], "")
        self.assertFalse(report["config"]["enabled"])
        self.assertEqual(sorted(report["config"]), sorted(diag.CONFIG_FIELDS))
        self.assertEqual(len(diag.CONFIG_FIELDS), 10)

    def test_object_style_config_is_accepted(self):
        class Cfg(object):
            enabled = True
            cluster_name = "dbops-cluster"
            nodegroup_name = NG
            region = "ap-northeast-2"
            account_id = ""
            min_nodes = 3
            desired_nodes = 3
            max_nodes = 5
            image_tag = "v1.32.0"
            namespace = "kube-system"
            autoscaler_deployment_name = "dbops-cluster-autoscaler"
        report = diag.assess(observation(), Cfg(), now=NOW)
        self.assertEqual(report["health"], diag.HEALTH_OK)


# =============================================================================== I/O (fake)
class FakeCluster(object):
    """kubectl/aws 를 흉내내는 fake runner. 실제 AWS/EKS/DB 호출은 전혀 없다."""

    DEFAULT = object()

    def __init__(self, *, nodes=None, pending=None, events=None, exporters=None,
                 deployment=DEFAULT, nodegroup=None, asg=None, instances=None, logs="",
                 kube_failures=None, aws_failures=None, raise_on=None):
        self.kube_calls = []
        self.aws_calls = []
        self.nodes = nodes if nodes is not None else [node("n1"), node("n2"), node("n3")]
        self.pending = pending or []
        self.events = events or []
        self.exporters = exporters if exporters is not None else [exporter_pod()]
        self.deployment = ca_deployment(name="dbops-cluster-autoscaler") \
            if deployment is self.DEFAULT else deployment
        self.nodegroup = nodegroup if nodegroup is not None else nodegroup_json()
        self.asg = asg if asg is not None else {
            "AutoScalingGroups": [{"AutoScalingGroupName": ASG, "DesiredCapacity": 3,
                                   "MinSize": 3, "MaxSize": 5,
                                   "Instances": [{"InstanceId": "i-%d" % index,
                                                  "LifecycleState": "InService"}
                                                 for index in range(3)]}]}
        self.instances = instances if instances is not None else {
            "Reservations": [{"Instances": [{"InstanceId": "i-%d" % index,
                                             "State": {"Name": "running"}}
                                            for index in range(3)]}]}
        self.logs = logs
        self.kube_failures = kube_failures or {}
        self.aws_failures = aws_failures or {}
        self.raise_on = raise_on or ()

    def _list(self, items):
        return json.dumps({"apiVersion": "v1", "kind": "List", "items": items})

    def kube(self, argv, stdin=None, timeout=None):
        self.kube_calls.append(list(argv))
        joined = " ".join(argv)
        for needle, reply in self.kube_failures.items():
            if needle in joined:
                return reply
        if any(needle in joined for needle in self.raise_on):
            raise OSError("kubectl exploded")
        if argv[0] == "logs":
            return 0, self.logs, ""
        if "nodes" in argv:
            return 0, self._list(self.nodes), ""
        if "status.phase=Pending" in joined:
            return 0, self._list(self.pending), ""
        if "events" in argv:
            return 0, self._list(self.events), ""
        if "-l" in argv:
            selector = argv[argv.index("-l") + 1]
            matched = [pod for pod in self.exporters
                       if diag._matches_selector(
                           (pod.get("metadata") or {}).get("labels") or {},
                           diag.EXPORTER_SELECTORS[
                               diag.exporter_label_selectors().index(selector)])]
            return 0, self._list(matched), ""
        if "deployment" in argv:
            return 0, json.dumps(self.deployment) if self.deployment else "", ""
        if "configmap" in argv:
            return 0, "", ""
        raise AssertionError("unexpected kubectl call: %s" % joined)

    def aws(self, argv, stdin=None, timeout=None):
        self.aws_calls.append(list(argv))
        joined = " ".join(argv)
        for needle, reply in self.aws_failures.items():
            if needle in joined:
                return reply
        if argv[1] == "describe-nodegroup":
            return 0, json.dumps(self.nodegroup), ""
        if argv[1] == "describe-auto-scaling-groups":
            return 0, json.dumps(self.asg), ""
        if argv[1] == "describe-instances":
            return 0, json.dumps(self.instances), ""
        raise AssertionError("unexpected aws call: %s" % joined)

    def run(self, config=None, **kwargs):
        return diag.status_report(config or CONFIG_NAMED, kube_runner=self.kube,
                                  aws_runner=self.aws, now=NOW, **kwargs)


class ReadOnlyContractTests(unittest.TestCase):
    def test_only_read_verbs_and_read_only_aws_operations_are_issued(self):
        cluster = FakeCluster()
        cluster.run()
        for argv in cluster.kube_calls:
            self.assertIn(argv[0], diag.KUBE_READ_VERBS, argv)
        for argv in cluster.aws_calls:
            self.assertIn((argv[0], argv[1]), diag.AWS_READ_OPERATIONS, argv)

    def test_no_secret_is_ever_requested(self):
        cluster = FakeCluster()
        cluster.run()
        for argv in cluster.kube_calls:
            self.assertNotIn("secret", " ".join(argv))
            self.assertNotIn("secrets", argv)

    def test_no_identity_or_context_flag_is_added(self):
        cluster = FakeCluster()
        cluster.run()
        for argv in cluster.kube_calls:
            joined = " ".join(argv)
            for flag in ("--context", "--kubeconfig", "--server", "--token", "--as="):
                self.assertNotIn(flag, joined)

    def test_write_verb_is_refused_as_a_wiring_error(self):
        with self.assertRaises(diag.ReadOnlyViolation):
            diag._run_kube(lambda argv, **kwargs: (0, "", ""), ["delete", "pod", "x"],
                           timeout=5, unknowns=[], probe="t")
        with self.assertRaises(diag.ReadOnlyViolation):
            diag._run_kube(lambda argv, **kwargs: (0, "", ""), ["apply", "-f", "-"],
                           timeout=5, unknowns=[], probe="t")

    def test_non_allowlisted_aws_operation_is_refused(self):
        with self.assertRaises(diag.ReadOnlyViolation):
            diag._run_aws(lambda argv, **kwargs: (0, "{}", ""),
                          ["autoscaling", "set-desired-capacity"], timeout=5, unknowns=[],
                          probe="t")

    def test_identity_flags_from_a_buggy_caller_are_refused(self):
        with self.assertRaises(diag.ReadOnlyViolation):
            diag._run_kube(lambda argv, **kwargs: (0, "", ""),
                           ["get", "pods", "--context", "other"], timeout=5, unknowns=[],
                           probe="t")

    def test_ec2_filter_pins_both_cluster_and_nodegroup_tags(self):
        cluster = FakeCluster()
        cluster.run()
        ec2 = [argv for argv in cluster.aws_calls if argv[1] == "describe-instances"][0]
        joined = " ".join(ec2)
        self.assertIn("Name=tag:eks:cluster-name,Values=dbops-cluster", joined)
        self.assertIn("Name=tag:eks:nodegroup-name,Values=%s" % NG, joined)

    def test_asg_is_queried_by_the_name_the_nodegroup_declares(self):
        cluster = FakeCluster()
        cluster.run()
        asg_calls = [argv for argv in cluster.aws_calls
                     if argv[1] == "describe-auto-scaling-groups"]
        self.assertEqual(len(asg_calls), 1)
        self.assertIn(ASG, asg_calls[0])

    def test_logs_are_optional_and_bounded(self):
        cluster = FakeCluster(logs="\n".join("line %d" % index for index in range(500)))
        report = cluster.run(include_logs=False)
        self.assertFalse(report["controller"]["log_requested"])
        self.assertEqual(report["controller"]["log_lines"], [])
        report = cluster.run(include_logs=True, log_tail_lines=10000)
        self.assertTrue(report["controller"]["log_observed"])
        self.assertEqual(len(report["controller"]["log_lines"]), 200)


class CollectStatusTests(unittest.TestCase):
    def test_happy_path_end_to_end_is_ok(self):
        report = FakeCluster().run()
        self.assertEqual(report["health"], diag.HEALTH_OK)
        self.assertEqual(report["exit_code"], 0)
        self.assertEqual(report["capacity"]["asg_name"], ASG)
        self.assertTrue(report["capacity"]["asg_verified"])
        self.assertEqual(report["instances"]["running"], 3)
        self.assertEqual(report["instances"]["pending"], 0)

    def test_pending_and_running_instances_are_counted_separately(self):
        cluster = FakeCluster(
            asg={"AutoScalingGroups": [{"AutoScalingGroupName": ASG, "DesiredCapacity": 4,
                                        "MinSize": 3, "MaxSize": 5,
                                        "Instances": [{"InstanceId": "i-%d" % index}
                                                      for index in range(4)]}]},
            instances={"Reservations": [{"Instances": [
                {"InstanceId": "i-0", "State": {"Name": "running"}},
                {"InstanceId": "i-1", "State": {"Name": "running"}},
                {"InstanceId": "i-2", "State": {"Name": "running"}},
                {"InstanceId": "i-3", "State": {"Name": "pending"}}]}]})
        report = cluster.run()
        self.assertEqual(report["instances"]["running"], 3)
        self.assertEqual(report["instances"]["pending"], 1)
        stage = [row for row in report["stages"]
                 if row["stage"] == diag.STAGE_AWS_CAPACITY][0]
        # running 만으로는 DesiredCapacity 4 에 못 미친다 → confirmed 가 아니다.
        self.assertEqual(stage["state"], diag.STATE_NOT_CONFIRMED)
        self.assertIn("pending=1", stage["evidence"])

    def test_same_named_nodegroup_in_another_cluster_is_excluded(self):
        # 태그 필터를 통과했더라도 검증된 ASG 멤버가 아니면 집계하지 않고 드러낸다.
        cluster = FakeCluster(instances={"Reservations": [{"Instances": [
            {"InstanceId": "i-0", "State": {"Name": "running"}},
            {"InstanceId": "i-1", "State": {"Name": "running"}},
            {"InstanceId": "i-2", "State": {"Name": "running"}},
            {"InstanceId": "i-foreign", "State": {"Name": "running"}}]}]})
        report = cluster.run()
        self.assertEqual(report["instances"]["running"], 3)
        self.assertEqual(report["instances"]["unverified_ids"], ["i-foreign"])

    def test_multiple_declared_asgs_make_capacity_unknown(self):
        cluster = FakeCluster(nodegroup=nodegroup_json(asgs=(ASG, "eks-second-asg")))
        report = cluster.run()
        self.assertEqual(report["health"], diag.HEALTH_UNKNOWN)
        self.assertFalse(report["capacity"]["asg_verified"])
        self.assertTrue(any("Auto Scaling groups" in entry["detail"]
                            for entry in report["unknowns"]))
        asg_calls = [argv for argv in cluster.aws_calls
                     if argv[1] == "describe-auto-scaling-groups"]
        self.assertEqual(asg_calls, [])

    def test_asg_not_returned_is_unknown(self):
        cluster = FakeCluster(asg={"AutoScalingGroups": []})
        report = cluster.run()
        self.assertEqual(report["health"], diag.HEALTH_UNKNOWN)
        self.assertFalse(report["capacity"]["asg_verified"])

    def test_kubectl_failure_is_unknown_not_absence(self):
        cluster = FakeCluster(kube_failures={"nodes": (1, "", "Unauthorized")})
        report = cluster.run()
        self.assertEqual(report["health"], diag.HEALTH_UNKNOWN)
        self.assertEqual(report["exit_code"], 6)
        self.assertTrue(any(entry["probe"] == "kube_get_nodes"
                            for entry in report["unknowns"]))

    def test_runner_exception_is_unknown_not_a_crash(self):
        cluster = FakeCluster(raise_on=("events",))
        report = cluster.run()
        self.assertEqual(report["health"], diag.HEALTH_UNKNOWN)
        self.assertTrue(any("OSError" in entry["detail"] for entry in report["unknowns"]))

    def test_partial_list_is_unknown(self):
        body = json.dumps({"items": [], "metadata": {"continue": "more"}})
        cluster = FakeCluster(kube_failures={"status.phase=Pending": (0, body, "")})
        report = cluster.run()
        self.assertEqual(report["health"], diag.HEALTH_UNKNOWN)
        self.assertTrue(any("partial list" in entry["detail"]
                            for entry in report["unknowns"]))

    def test_api_status_body_is_unknown(self):
        body = json.dumps({"kind": "Status", "reason": "Forbidden"})
        cluster = FakeCluster(kube_failures={"nodes": (0, body, "")})
        report = cluster.run()
        self.assertEqual(report["health"], diag.HEALTH_UNKNOWN)
        self.assertTrue(any("Forbidden" in entry["detail"] for entry in report["unknowns"]))

    def test_unparsable_json_is_unknown(self):
        cluster = FakeCluster(kube_failures={"nodes": (0, "not json", "")})
        report = cluster.run()
        self.assertEqual(report["health"], diag.HEALTH_UNKNOWN)

    def test_aws_failure_is_unknown(self):
        cluster = FakeCluster(aws_failures={"describe-nodegroup": (1, "", "AccessDenied")})
        report = cluster.run()
        self.assertEqual(report["health"], diag.HEALTH_UNKNOWN)
        self.assertFalse(report["capacity"]["at_max"])

    def test_absent_deployment_with_rendered_name_is_absent_not_unknown(self):
        cluster = FakeCluster(deployment=None)
        report = cluster.run()
        stage = [row for row in report["stages"]
                 if row["stage"] == diag.STAGE_CA_RUNNING][0]
        self.assertEqual(stage["state"], diag.STATE_ABSENT)
        self.assertIn(diag.REASON_CONTROLLER_UNHEALTHY, report["reasons"])

    def test_absent_deployment_with_guessed_name_is_unknown(self):
        cluster = FakeCluster(deployment=None)
        report = cluster.run(config=CONFIG)
        stage = [row for row in report["stages"]
                 if row["stage"] == diag.STAGE_CA_RUNNING][0]
        self.assertEqual(stage["state"], diag.STATE_UNKNOWN)
        self.assertEqual(report["health"], diag.HEALTH_UNKNOWN)

    def test_rendered_name_is_the_one_queried(self):
        cluster = FakeCluster()
        cluster.run()
        joined = [" ".join(argv) for argv in cluster.kube_calls]
        self.assertTrue(any("deployment dbops-cluster-autoscaler" in line
                            for line in joined))

    def test_exporters_from_all_three_contracts_are_collected_and_deduped(self):
        prod = exporter_pod(name="prod-exporter")
        workshop = exporter_pod(name="ws-exporter", namespace="observability", labels={
            "db-discovery/managed-by": "auto-discovery"})
        helm = exporter_pod(name="helm-exporter", namespace="observability", labels={
            "app.kubernetes.io/name": "postgres-exporter",
            "app.kubernetes.io/instance": "release"})
        both = exporter_pod(name="both-contracts", labels={
            "component": "database-exporter", "db-discovery/managed-by": "auto-discovery"})
        report = FakeCluster(exporters=[prod, workshop, helm, both]).run()
        self.assertEqual(report["exporters"]["total"], 4)
        self.assertEqual(report["exporters"]["ready"], 4)

    def test_at_max_scenario_end_to_end(self):
        asg = {"AutoScalingGroups": [{"AutoScalingGroupName": ASG, "DesiredCapacity": 5,
                                      "MinSize": 3, "MaxSize": 5,
                                      "Instances": [{"InstanceId": "i-%d" % index}
                                                    for index in range(5)]}]}
        instances = {"Reservations": [{"Instances": [
            {"InstanceId": "i-%d" % index, "State": {"Name": "running"}}
            for index in range(5)]}]}
        events = [{"involvedObject": {"uid": POD_UID}, "reason": "NotTriggerScaleUp",
                   "type": "Normal", "lastTimestamp": rfc3339(NOW - 60),
                   "message": "pod didn't trigger scale-up: 1 max node group size reached"}]
        report = FakeCluster(
            nodegroup=nodegroup_json(desired=5, maximum=5), asg=asg, instances=instances,
            nodes=[node("n%d" % index) for index in range(5)],
            pending=[pending_pod()], events=events).run()
        self.assertEqual(report["health"], diag.HEALTH_AT_MAX)
        self.assertEqual(report["exit_code"], 2)
        self.assertIn(diag.REASON_AT_MAX, report["reasons"])
        self.assertEqual(report["pending"]["cap_attributed_total"], 1)
        self.assertEqual(report["actions_taken"], [])
        json.dumps(report, ensure_ascii=True, sort_keys=True)


if __name__ == "__main__":
    unittest.main()
