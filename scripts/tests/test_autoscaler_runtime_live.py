"""Fake-AWS / fake-Kubernetes regressions for plan, apply, idempotence and refusals.

Nothing here touches a real cloud: every aws and kubectl invocation is answered from the
``FakeWorld`` below. The central assertion of the refusal tests is that **no mutating argv was
ever issued**, so an unproven world can never produce a write.
"""
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/lib"))

from dbops_autoscaler import identity as ident
from dbops_autoscaler.cli import main
from dbops_autoscaler.errors import ApiError

CLUSTER = "dbops-monitoring"
NODEGROUP = "monitoring-ng"
REGION = "ap-northeast-2"
ACCOUNT = "111122223333"
ASG = "eks-monitoring-ng-a1b2c3d4"
ASG_ARN = ("arn:aws:autoscaling:{0}:{1}:autoScalingGroup:"
           "a1b2c3d4-1111-2222-3333-444455556666:autoScalingGroupName/{2}").format(
    REGION, ACCOUNT, ASG)
ENDPOINT = "https://ABCDEF.gr7.ap-northeast-2.eks.amazonaws.com"
CA_DATA = "Q0VSVElGSUNBVEU="
ISSUER = "https://oidc.eks.ap-northeast-2.amazonaws.com/id/" + "A" * 32
OIDC_ARN = "arn:aws:iam::{0}:oidc-provider/oidc.eks.{1}.amazonaws.com/id/{2}".format(
    ACCOUNT, REGION, "A" * 32)
ROLE_NAME = ident.iam_role_name(CLUSTER)

CONFIG = {"enabled": True, "cluster_name": CLUSTER, "nodegroup_name": NODEGROUP,
          "region": REGION, "account_id": "", "min_nodes": 3, "desired_nodes": 3,
          "max_nodes": 5, "image_tag": "v1.32.0", "namespace": "kube-system"}

MUTATING = ("create-role", "update-assume-role-policy", "put-role-policy",
            "update-nodegroup-config", "create", "replace", "apply", "delete", "patch",
            "set-desired-capacity", "update-auto-scaling-group", "scale")


def owned_metadata(name, namespace="kube-system", resource_version="100"):
    return {"name": name, "namespace": namespace, "resourceVersion": resource_version,
            "uid": "11111111-1111-1111-1111-111111111111",
            "labels": ident.object_labels(CLUSTER, NODEGROUP),
            "annotations": ident.owner_annotations(CLUSTER, NODEGROUP)}


class FakeWorld:
    """Answers aws/kubectl argv from in-memory state. Unknown argv is a loud failure."""

    def __init__(self, **overrides):
        self.cluster_version = overrides.get("cluster_version", "1.32")
        self.cluster_status = overrides.get("cluster_status", "ACTIVE")
        self.compute_config = overrides.get("compute_config")
        self.cluster_arn = overrides.get(
            "cluster_arn", "arn:aws:eks:{0}:{1}:cluster/{2}".format(REGION, ACCOUNT, CLUSTER))
        self.endpoint = overrides.get("endpoint", ENDPOINT)
        self.cluster_ca = overrides.get("cluster_ca", CA_DATA)
        self.issuer = overrides.get("issuer", ISSUER)
        self.oidc_providers = overrides.get("oidc_providers", [OIDC_ARN])
        self.nodegroup_status = overrides.get("nodegroup_status", "ACTIVE")
        self.nodegroup_labels = overrides.get("nodegroup_labels", {"role": "monitoring"})
        self.instance_types = overrides.get("instance_types", ["m5.large"])
        self.scaling = dict(overrides.get("scaling", {"minSize": 3, "maxSize": 3,
                                                      "desiredSize": 3}))
        self.scaling_after_first_read = overrides.get("scaling_after_first_read")
        self.asg_names = overrides.get("asg_names", [ASG])
        self.asg_arn = overrides.get("asg_arn", ASG_ARN)
        self.asg_tags = overrides.get("asg_tags", [
            {"Key": ident.ASG_TAG_CLUSTER, "Value": CLUSTER},
            {"Key": ident.ASG_TAG_NODEGROUP, "Value": NODEGROUP},
            {"Key": "kubernetes.io/cluster/" + CLUSTER, "Value": "owned"}])
        self.scheduled_actions = overrides.get("scheduled_actions", [])
        self.scaling_policies = overrides.get("scaling_policies", [])
        self.role = overrides.get("role")
        self.attached_policies = overrides.get("attached_policies", [])
        self.inline_policies = overrides.get("inline_policies", [])
        self.kube_server = overrides.get("kube_server", ENDPOINT)
        self.kube_ca = overrides.get("kube_ca", CA_DATA)
        self.insecure_skip = overrides.get("insecure_skip", False)
        self.crds = overrides.get("crds", [])
        self.workloads = overrides.get("workloads", {})
        self.owned_objects = dict(overrides.get("owned_objects", {}))
        self.truncate_kind = overrides.get("truncate_kind")
        self.fail_argv = overrides.get("fail_argv")
        self.raise_argv = overrides.get("raise_argv")
        self.create_already_exists = overrides.get("create_already_exists", False)
        self.rollout_ok = overrides.get("rollout_ok", True)
        self.calls = []
        self.nodegroup_reads = 0

    @property
    def mutations(self):
        out = []
        for argv in self.calls:
            tail = argv[1:]
            if any(token in MUTATING for token in tail[:3]):
                out.append(argv)
        return out

    def runner(self, argv, *, stdin=None, timeout=None):
        argv = list(argv)
        self.calls.append(argv)
        joined = " ".join(argv)
        if self.raise_argv and self.raise_argv in joined:
            raise ApiError("fake adapter failure for " + self.raise_argv)
        if self.fail_argv and self.fail_argv in joined:
            return 1, "", "An error occurred (AccessDenied) when calling the Describe operation"
        if argv[0] == "aws":
            return self._aws(argv[1:])
        if argv[0] == "kubectl":
            rest = argv[1:]
            if rest[:1] == ["--context"]:
                rest = rest[2:]
            return self._kubectl(rest, stdin)
        raise AssertionError("unexpected binary " + argv[0])

    # ------------------------------------------------------------------------ aws
    def _aws(self, args):
        head = " ".join(args[:2])
        if head == "sts get-caller-identity":
            return 0, json.dumps({"Account": ACCOUNT, "Arn": "arn:aws:iam::%s:user/x" % ACCOUNT}), ""
        if head == "eks describe-cluster":
            cluster = {"status": self.cluster_status, "version": self.cluster_version,
                       "arn": self.cluster_arn, "endpoint": self.endpoint,
                       "certificateAuthority": {"data": self.cluster_ca},
                       "identity": {"oidc": {"issuer": self.issuer}},
                       "platformVersion": "eks.1"}
            if self.compute_config is not None:
                cluster["computeConfig"] = self.compute_config
            return 0, json.dumps({"cluster": cluster}), ""
        if head == "iam list-open-id-connect-providers":
            return 0, json.dumps({"OpenIDConnectProviderList":
                                  [{"Arn": a} for a in self.oidc_providers]}), ""
        if head == "eks describe-nodegroup":
            self.nodegroup_reads += 1
            scaling = dict(self.scaling)
            if self.nodegroup_reads > 1 and self.scaling_after_first_read:
                scaling = dict(self.scaling_after_first_read)
            return 0, json.dumps({"nodegroup": {
                "status": self.nodegroup_status, "labels": self.nodegroup_labels,
                "instanceTypes": self.instance_types, "scalingConfig": scaling,
                "capacityType": "ON_DEMAND", "amiType": "AL2023_x86_64_STANDARD",
                "nodegroupArn": "arn:aws:eks:%s:%s:nodegroup/%s/%s/x" % (
                    REGION, ACCOUNT, CLUSTER, NODEGROUP),
                "nodeRole": "arn:aws:iam::%s:role/node" % ACCOUNT,
                "resources": {"autoScalingGroups": [{"name": n} for n in self.asg_names]}}}), ""
        if head == "autoscaling describe-auto-scaling-groups":
            return 0, json.dumps({"AutoScalingGroups": [{
                "AutoScalingGroupName": ASG, "AutoScalingGroupARN": self.asg_arn,
                "MinSize": self.scaling["minSize"], "MaxSize": self.scaling["maxSize"],
                "DesiredCapacity": self.scaling["desiredSize"],
                "AvailabilityZones": ["ap-northeast-2a"], "Instances": [],
                "Tags": self.asg_tags}]}), ""
        if head == "autoscaling describe-scheduled-actions":
            return 0, json.dumps({"ScheduledUpdateGroupActions": self.scheduled_actions}), ""
        if head == "autoscaling describe-policies":
            return 0, json.dumps({"ScalingPolicies": self.scaling_policies}), ""
        if head == "iam get-role":
            if self.role is None:
                return 1, "", "An error occurred (NoSuchEntity) when calling the GetRole operation"
            return 0, json.dumps({"Role": self.role}), ""
        if head == "iam list-attached-role-policies":
            return 0, json.dumps({"AttachedPolicies":
                                  [{"PolicyArn": a} for a in self.attached_policies]}), ""
        if head == "iam list-role-policies":
            return 0, json.dumps({"PolicyNames": self.inline_policies}), ""
        if head == "iam create-role":
            return 0, json.dumps({"Role": {
                "Arn": "arn:aws:iam::%s:role/%s" % (ACCOUNT, ROLE_NAME)}}), ""
        if head in ("iam update-assume-role-policy", "iam put-role-policy"):
            return 0, "{}", ""
        if head == "eks update-nodegroup-config":
            return 0, json.dumps({"update": {"id": "u-1"}}), ""
        raise AssertionError("unexpected aws argv " + head)

    # -------------------------------------------------------------------- kubectl
    def _kubectl(self, args, stdin):
        if args[:2] == ["config", "view"]:
            cluster = {"server": self.kube_server,
                       "certificate-authority-data": self.kube_ca}
            if self.insecure_skip:
                cluster["insecure-skip-tls-verify"] = True
            return 0, json.dumps({"current-context": "arn:aws:eks:ctx",
                                  "clusters": [{"name": "ctx", "cluster": cluster}]}), ""
        if args[0] == "get":
            return self._get(args)
        if args[0] == "create":
            if self.create_already_exists:
                return 1, "", 'Error from server (AlreadyExists): object already exists'
            return 0, "created", ""
        if args[0] == "replace":
            return 0, "replaced", ""
        if args[:2] == ["rollout", "status"]:
            return (0, "deployment successfully rolled out", "") if self.rollout_ok \
                else (1, "", "timed out waiting for the condition")
        raise AssertionError("unexpected kubectl argv " + " ".join(args))

    def _get(self, args):
        kind = args[1]
        if "--all-namespaces" in args or kind == "customresourcedefinitions":
            if self.truncate_kind == kind:
                return 0, json.dumps({"kind": "List", "metadata": {"continue": "more"},
                                      "items": []}), ""
            if kind == "customresourcedefinitions":
                items = [{"metadata": {"name": n}} for n in self.crds]
            else:
                items = self.workloads.get(kind, [])
            return 0, json.dumps({"kind": "List", "metadata": {}, "items": items}), ""
        name = args[2]
        obj = self.owned_objects.get(kind)
        if obj is None:
            return 0, "", ""
        return 0, json.dumps(obj), ""


def write_config(body):
    handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
    json.dump(body, handle)
    handle.close()
    return handle.name


class RuntimeCase(unittest.TestCase):
    def run_cli(self, command, world, *, config=None, approve=False):
        argv = [command, "--config", write_config(dict(config or CONFIG))]
        if approve:
            argv.append("--approve")
        code = main(argv, runner=world.runner)
        return code, world

    def assertNoWrites(self, world):
        self.assertEqual(world.mutations, [], "a refusal must never issue a mutating call")


class PlanTests(RuntimeCase):
    def test_plan_is_read_only_and_resolves_the_exact_asg(self):
        world = FakeWorld()
        code, world = self.run_cli("plan", world)
        self.assertEqual(code, 0)
        self.assertNoWrites(world)
        argv = " ".join(" ".join(c) for c in world.calls)
        self.assertIn("--auto-scaling-group-names " + ASG, argv)
        self.assertIn("describe-scheduled-actions", argv)
        self.assertIn("describe-policies", argv)

    def test_plan_requires_no_broad_discovery_flag(self):
        world = FakeWorld()
        self.run_cli("plan", world)
        # the controller is pinned to one ASG, so autodiscovery must not appear anywhere
        self.assertNotIn("node-group-auto-discovery",
                         " ".join(" ".join(c) for c in world.calls))


class ApplyTests(RuntimeCase):
    def test_apply_without_approve_changes_nothing(self):
        world = FakeWorld()
        code, world = self.run_cli("apply", world, approve=False)
        self.assertEqual(code, 3)
        self.assertEqual(world.calls, [])

    def test_apply_writes_min_and_max_only_never_desired(self):
        world = FakeWorld()
        code, world = self.run_cli("apply", world, approve=True)
        self.assertEqual(code, 0)
        updates = [c for c in world.calls if "update-nodegroup-config" in c]
        self.assertEqual(len(updates), 1)
        scaling = updates[0][updates[0].index("--scaling-config") + 1]
        self.assertEqual(scaling, "minSize=3,maxSize=5")
        self.assertNotIn("desiredSize", scaling)

    def test_apply_creates_absent_objects_and_waits_for_health(self):
        world = FakeWorld()
        code, world = self.run_cli("apply", world, approve=True)
        self.assertEqual(code, 0)
        creates = [c for c in world.calls if c[-2:] == ["-f", "-"] and "create" in c]
        self.assertEqual(len(creates), 6)
        self.assertFalse([c for c in world.calls if "replace" in c])
        rollouts = [c for c in world.calls if "rollout" in c]
        self.assertEqual(len(rollouts), 1)
        # every write-phase call is pinned to the context that was verified against AWS
        self.assertEqual(rollouts[0][:2], ["kubectl", "--context"])
        self.assertIn("--timeout=180s", rollouts[0])

    def test_apply_scopes_iam_to_the_exact_asg_arn(self):
        world = FakeWorld()
        self.run_cli("apply", world, approve=True)
        put = [c for c in world.calls if "put-role-policy" in c][0]
        document = json.loads(put[put.index("--policy-document") + 1])
        self.assertEqual(document["Statement"][0]["Resource"], [ASG_ARN])
        self.assertNotIn("TerminateInstanceInAutoScalingGroup", json.dumps(document))

    def test_rollout_timeout_is_not_reported_as_success(self):
        world = FakeWorld(rollout_ok=False)
        code, world = self.run_cli("apply", world, approve=True)
        self.assertEqual(code, 5)

    def test_already_converged_bounds_issue_no_capacity_call(self):
        world = FakeWorld(scaling={"minSize": 3, "maxSize": 5, "desiredSize": 3})
        code, world = self.run_cli("apply", world, approve=True)
        self.assertEqual(code, 0)
        self.assertEqual([c for c in world.calls if "update-nodegroup-config" in c], [])

    def test_rerun_at_desired_four_never_lowers_capacity(self):
        world = FakeWorld(scaling={"minSize": 3, "maxSize": 5, "desiredSize": 4})
        code, world = self.run_cli("apply", world, approve=True)
        self.assertEqual(code, 0)
        self.assertEqual([c for c in world.calls if "update-nodegroup-config" in c], [])

    def test_rerun_at_desired_five_at_the_ceiling_is_still_safe(self):
        world = FakeWorld(scaling={"minSize": 3, "maxSize": 5, "desiredSize": 5})
        code, world = self.run_cli("apply", world, approve=True)
        self.assertEqual(code, 0)
        self.assertEqual([c for c in world.calls if "update-nodegroup-config" in c], [])

    def test_idempotent_rerun_replaces_owned_objects_under_precondition(self):
        owned = {kind: {"metadata": owned_metadata(name)} for kind, name in (
            ("serviceaccount", ident.SA_NAME), ("clusterrole", ident.CLUSTER_ROLE_NAME),
            ("clusterrolebinding", ident.CLUSTER_ROLE_BINDING_NAME),
            ("role", ident.ROLE_NAME), ("rolebinding", ident.ROLE_BINDING_NAME),
            ("deployment", ident.DEPLOYMENT_NAME))}
        world = FakeWorld(
            scaling={"minSize": 3, "maxSize": 5, "desiredSize": 4},
            owned_objects=owned,
            workloads={"deployments": [{"metadata": owned_metadata(ident.DEPLOYMENT_NAME),
                                        "spec": {"template": {"spec": {"containers": [
                                            {"image": "registry.k8s.io/autoscaling/"
                                                      "cluster-autoscaler:v1.32.0"}]}}}}]},
            role={"Arn": "arn:aws:iam::%s:role/%s" % (ACCOUNT, ROLE_NAME),
                  "Tags": ident.iam_tags(CLUSTER, NODEGROUP)},
            inline_policies=[ident.INLINE_POLICY_NAME])
        code, world = self.run_cli("apply", world, approve=True)
        self.assertEqual(code, 0)
        replaces = [c for c in world.calls if "replace" in c]
        self.assertEqual(len(replaces), 6)
        self.assertEqual([c for c in world.calls if "create" in c and "create-role" not in c], [])
        self.assertEqual([c for c in world.calls if "update-nodegroup-config" in c], [])
        self.assertEqual([c for c in world.calls if "create-role" in c], [])


class RefusalTests(RuntimeCase):
    def assertRefused(self, world, expected_code, *, command="apply", config=None):
        code, world = self.run_cli(command, world, config=config, approve=True)
        self.assertEqual(code, expected_code)
        self.assertNoWrites(world)

    def test_foreign_autoscaler_is_never_overwritten(self):
        self.assertRefused(FakeWorld(workloads={"deployments": [
            {"metadata": {"name": "ca-release-aws-cluster-autoscaler", "namespace": "platform"},
             "spec": {"template": {"spec": {"containers": [
                 {"image": "registry.k8s.io/autoscaling/cluster-autoscaler:v1.30.0"}]}}}}]}), 4)

    def test_autoscaler_running_as_a_daemonset_is_detected(self):
        self.assertRefused(FakeWorld(workloads={"daemonsets": [
            {"metadata": {"name": "scaler", "namespace": "ops"},
             "spec": {"template": {"spec": {"containers": [
                 {"image": "mycorp/scaler:1", "args": ["--cloud-provider=aws", "--nodes=1:9:x"]}]}}}}]}), 4)

    def test_karpenter_workload_is_refused(self):
        self.assertRefused(FakeWorld(workloads={"statefulsets": [
            {"metadata": {"name": "kpt", "namespace": "karpenter"},
             "spec": {"template": {"spec": {"containers": [
                 {"image": "public.ecr.aws/karpenter/controller:1.0.0"}]}}}}]}), 4)

    def test_karpenter_crd_is_refused(self):
        self.assertRefused(FakeWorld(crds=["nodepools.karpenter.sh"]), 4)

    def test_auto_mode_compute_is_refused(self):
        self.assertRefused(FakeWorld(compute_config={"enabled": True}), 4)

    def test_auto_mode_crd_is_refused(self):
        self.assertRefused(FakeWorld(crds=["nodeclasses.eks.amazonaws.com"]), 4)

    def test_unowned_service_account_is_not_overwritten(self):
        self.assertRefused(FakeWorld(owned_objects={"serviceaccount": {
            "metadata": {"name": ident.SA_NAME, "namespace": "kube-system",
                         "labels": {"app": "someone-else"}}}}), 4)

    def test_image_minor_must_match_the_live_cluster(self):
        self.assertRefused(FakeWorld(cluster_version="1.31"), 4)

    def test_configured_account_must_be_the_calling_account(self):
        self.assertRefused(FakeWorld(), 4, config=dict(CONFIG, account_id="999988887777"))

    def test_kube_context_pointing_elsewhere_blocks_mutation(self):
        self.assertRefused(FakeWorld(kube_server="https://other.eks.amazonaws.com"), 5)

    def test_redacted_kubeconfig_ca_is_never_treated_as_a_match(self):
        self.assertRefused(FakeWorld(kube_ca="DATA+OMITTED"), 6)

    def test_mismatched_kubeconfig_ca_blocks_mutation(self):
        self.assertRefused(FakeWorld(kube_ca="T1RIRVI="), 5)

    def test_insecure_skip_tls_verify_blocks_mutation(self):
        self.assertRefused(FakeWorld(insecure_skip=True), 5)

    def test_missing_oidc_provider_is_never_created(self):
        self.assertRefused(FakeWorld(oidc_providers=[]), 5)

    def test_two_asgs_behind_the_nodegroup_is_ambiguous(self):
        self.assertRefused(FakeWorld(asg_names=[ASG, ASG + "-b"]), 4)

    def test_asg_without_eks_ownership_tags_is_refused(self):
        self.assertRefused(FakeWorld(asg_tags=[{"Key": "Name", "Value": "something"}]), 4)

    def test_scheduled_action_on_the_target_asg_is_refused(self):
        self.assertRefused(FakeWorld(scheduled_actions=[{"ScheduledActionName": "nightly"}]), 4)

    def test_scaling_policy_on_the_target_asg_is_refused(self):
        self.assertRefused(FakeWorld(scaling_policies=[{"PolicyName": "cpu-tracking"}]), 4)

    def test_unexpected_instance_type_is_refused_not_resized(self):
        self.assertRefused(FakeWorld(instance_types=["m5.xlarge"]), 4)

    def test_mixed_instance_types_are_refused(self):
        self.assertRefused(FakeWorld(instance_types=["m5.large", "m6i.large"]), 4)

    def test_launch_template_only_instance_type_fails_closed(self):
        self.assertRefused(FakeWorld(instance_types=[]), 6)

    def test_nodegroup_without_the_monitoring_label_is_refused(self):
        self.assertRefused(FakeWorld(nodegroup_labels={"role": "workload"}), 4)

    def test_foreign_iam_role_is_not_repurposed(self):
        self.assertRefused(FakeWorld(role={"Arn": "arn:aws:iam::%s:role/%s" % (ACCOUNT, ROLE_NAME),
                                           "Tags": [{"Key": "Project", "Value": "other"}]}), 4)

    def test_owned_role_with_extra_managed_policies_fails_closed(self):
        self.assertRefused(FakeWorld(
            role={"Arn": "arn:aws:iam::%s:role/%s" % (ACCOUNT, ROLE_NAME),
                  "Tags": ident.iam_tags(CLUSTER, NODEGROUP)},
            attached_policies=["arn:aws:iam::aws:policy/AdministratorAccess",
                               "arn:aws:iam::aws:policy/AmazonEC2FullAccess"]), 4)

    def test_owned_role_with_extra_inline_policies_fails_closed(self):
        self.assertRefused(FakeWorld(
            role={"Arn": "arn:aws:iam::%s:role/%s" % (ACCOUNT, ROLE_NAME),
                  "Tags": ident.iam_tags(CLUSTER, NODEGROUP)},
            inline_policies=[ident.INLINE_POLICY_NAME, "legacy-admin"]), 4)

    def test_max_below_live_desired_is_refused(self):
        self.assertRefused(FakeWorld(scaling={"minSize": 3, "maxSize": 6, "desiredSize": 6}), 4)

    def test_lowering_the_ceiling_is_refused_outright(self):
        self.assertRefused(FakeWorld(scaling={"minSize": 3, "maxSize": 8, "desiredSize": 3}), 4)

    def test_unsupported_partition_is_refused(self):
        self.assertRefused(FakeWorld(
            cluster_arn="arn:aws-iso:eks:%s:%s:cluster/%s" % (REGION, ACCOUNT, CLUSTER)), 4)

    def test_adapter_timeout_fails_closed(self):
        self.assertRefused(FakeWorld(raise_argv="describe-nodegroup"), 6)

    def test_read_failure_is_not_absence(self):
        self.assertRefused(FakeWorld(fail_argv="describe-cluster"), 6)

    def test_truncated_listing_fails_closed(self):
        self.assertRefused(FakeWorld(truncate_kind="deployments"), 6)

    def test_role_lookup_failure_fails_closed(self):
        self.assertRefused(FakeWorld(fail_argv="list-role-policies", role={
            "Arn": "arn:aws:iam::%s:role/%s" % (ACCOUNT, ROLE_NAME),
            "Tags": ident.iam_tags(CLUSTER, NODEGROUP)}), 6)


class RaceTests(RuntimeCase):
    def test_capacity_drift_between_read_and_write_stops_the_apply(self):
        world = FakeWorld(scaling={"minSize": 3, "maxSize": 3, "desiredSize": 3},
                          scaling_after_first_read={"minSize": 3, "maxSize": 5, "desiredSize": 4})
        code, world = self.run_cli("apply", world, approve=True)
        self.assertEqual(code, 5)
        self.assertEqual([c for c in world.calls if "update-nodegroup-config" in c], [])

    def test_object_created_by_someone_else_mid_apply_is_refused(self):
        world = FakeWorld(create_already_exists=True)
        code, world = self.run_cli("apply", world, approve=True)
        self.assertEqual(code, 5)
        self.assertEqual([c for c in world.calls if "replace" in c], [])


class StatusDelegationTests(RuntimeCase):
    """status is delegated to the lead-owned diagnostics module; core only adapts and maps."""

    MODULE = "dbops_autoscaler.diagnostics"

    def setUp(self):
        import dbops_autoscaler
        self.package = dbops_autoscaler
        self.saved_module = sys.modules.get(self.MODULE, "absent")
        self.saved_attribute = getattr(dbops_autoscaler, "diagnostics", "absent")

    def tearDown(self):
        # Restore both the sys.modules entry and the package attribute: "from . import x"
        # reads the cached attribute first, so leaving a stub behind would leak into the
        # lead-owned diagnostics suite running in the same process.
        if self.saved_module == "absent":
            sys.modules.pop(self.MODULE, None)
        else:
            sys.modules[self.MODULE] = self.saved_module
        if self.saved_attribute == "absent":
            if hasattr(self.package, "diagnostics"):
                delattr(self.package, "diagnostics")
        else:
            setattr(self.package, "diagnostics", self.saved_attribute)

    def install(self, module):
        sys.modules[self.MODULE] = module
        if module is None:
            if hasattr(self.package, "diagnostics"):
                delattr(self.package, "diagnostics")
        else:
            setattr(self.package, "diagnostics", module)

    def stub(self, report, *, attribute="run_status"):
        import types
        module = types.ModuleType(self.MODULE)
        self.seen = {}
        if attribute == "run_status":
            def run_status(config, runner):
                self.seen["config"] = config
                self.seen["runner"] = runner
                return report
            module.run_status = run_status
        else:
            def status_report(config, *, kube_runner, aws_runner, **kwargs):
                self.seen["config"] = config
                self.seen["kube_runner"] = kube_runner
                self.seen["aws_runner"] = aws_runner
                return report
            module.status_report = status_report
        self.install(module)
        return module

    def test_missing_diagnostics_is_never_reported_healthy(self):
        # An absent module must fail closed, never a silent healthy zero.
        self.install(None)
        world = FakeWorld()
        code, world = self.run_cli("status", world)
        self.assertEqual(code, 6)
        self.assertNoWrites(world)

    def test_declared_exit_code_is_preserved(self):
        self.stub({"health": "at_max", "reasons": ["NODEGROUP_AT_MAX"], "exit_code": 2})
        code, world = self.run_cli("status", FakeWorld())
        self.assertEqual(code, 2)
        self.assertNoWrites(world)

    def test_reason_is_mapped_when_no_exit_code_is_declared(self):
        self.stub({"health": "at_max", "reasons": ["NODEGROUP_AT_MAX"]})
        code, _ = self.run_cli("status", FakeWorld())
        self.assertEqual(code, 2)

    def test_unknown_health_never_becomes_zero(self):
        self.stub({"health": "surprising-new-state", "reasons": []})
        code, _ = self.run_cli("status", FakeWorld())
        self.assertEqual(code, 6)

    def test_non_dict_report_fails_closed(self):
        self.stub(["not", "a", "dict"])
        code, _ = self.run_cli("status", FakeWorld())
        self.assertEqual(code, 6)

    def test_status_report_variant_receives_prefix_free_argv(self):
        self.stub({"health": "ok", "exit_code": 0}, attribute="status_report")
        code, world = self.run_cli("status", FakeWorld())
        self.assertEqual(code, 0)
        self.assertNoWrites(world)
        self.assertEqual(self.seen["config"]["autoscaler_deployment_name"], ident.DEPLOYMENT_NAME)
        # diagnostics passes argv without the binary; the adapter supplies it plus the
        # verified context and region bindings.
        rc, out, err = self.seen["kube_runner"](["get", "pods", "-o", "json"])
        self.assertEqual(rc, 0)
        self.assertEqual(world.calls[-1][:2], ["kubectl", "--context"])
        self.assertIn("get", world.calls[-1])
        self.seen["aws_runner"](["eks", "describe-nodegroup", "--cluster-name", CLUSTER,
                                 "--nodegroup-name", NODEGROUP])
        self.assertEqual(world.calls[-1][0], "aws")
        self.assertIn("--region", world.calls[-1])

    def test_status_is_reported_even_when_disabled(self):
        # Disabled must not be answered with a healthy-looking status that has no evidence.
        self.stub({"health": "ok", "exit_code": 0})
        code, _ = self.run_cli("status", FakeWorld(), config=dict(CONFIG, enabled=False))
        self.assertEqual(code, 0)
        self.assertIs(self.seen["config"]["enabled"], False)


class DiagnosticsContractTests(unittest.TestCase):
    """The real lead-owned module must stay callable from the core status path."""

    def test_real_diagnostics_exposes_a_supported_entrypoint(self):
        try:
            from dbops_autoscaler import diagnostics
        except ImportError:
            self.skipTest("diagnostics.py is owned by the lead and is not installed here")
        self.assertTrue(hasattr(diagnostics, "run_status")
                        or hasattr(diagnostics, "status_report"),
                        "core calls run_status(config, runner) or "
                        "status_report(config, kube_runner=, aws_runner=)")
        if hasattr(diagnostics, "status_report"):
            import inspect
            parameters = inspect.signature(diagnostics.status_report).parameters
            for required in ("config", "kube_runner", "aws_runner"):
                self.assertIn(required, parameters)


if __name__ == "__main__":
    unittest.main()
