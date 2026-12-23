"""Offline contract regressions: config strictness, manifests, and disabled behaviour.

No AWS, no kubectl, no cluster. Every adapter here is a fake.
"""
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/lib"))

from dbops_autoscaler import config as config_module
from dbops_autoscaler import controller, identity as ident, manifests
from dbops_autoscaler.cli import main
from dbops_autoscaler.errors import ConfigError

GOOD = {"enabled": True, "cluster_name": "dbops-monitoring",
        "nodegroup_name": "monitoring-ng", "region": "ap-northeast-2",
        "account_id": "", "min_nodes": 3, "desired_nodes": 3, "max_nodes": 5,
        "image_tag": "v1.32.0", "namespace": "kube-system"}


def write_config(body):
    handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
    json.dump(body, handle)
    handle.close()
    return handle.name


class ConfigContractTests(unittest.TestCase):
    def test_renderer_contract_accepted(self):
        self.assertEqual(config_module.validate(dict(GOOD)), dict(GOOD))

    def test_unknown_key_is_rejected_not_ignored(self):
        with self.assertRaises(ConfigError):
            config_module.validate(dict(GOOD, instance_type="m5.large"))

    def test_every_field_is_required(self):
        for key in config_module.FIELDS:
            body = dict(GOOD)
            body.pop(key)
            with self.assertRaises(ConfigError):
                config_module.validate(body)

    def test_enabled_must_be_a_real_boolean(self):
        for value in (1, 0, "true", "false", None):
            with self.assertRaises(ConfigError):
                config_module.validate(dict(GOOD, enabled=value))

    def test_counts_must_be_real_integers(self):
        for key in ("min_nodes", "desired_nodes", "max_nodes"):
            for value in ("3", 3.0, True):
                with self.assertRaises(ConfigError):
                    config_module.validate(dict(GOOD, **{key: value}))

    def test_floating_image_tags_are_rejected(self):
        for value in ("latest", "stable", "v1.32", "1.32.0", "v1.32.0-rc1", "v2.0.0"):
            with self.assertRaises(ConfigError):
                config_module.validate(dict(GOOD, image_tag=value))

    def test_node_bounds_enforced(self):
        for body in (dict(GOOD, min_nodes=2, desired_nodes=2),
                     dict(GOOD, min_nodes=4, desired_nodes=3),
                     dict(GOOD, desired_nodes=6),
                     dict(GOOD, min_nodes=3, desired_nodes=3, max_nodes=101)):
            with self.assertRaises(ConfigError):
                config_module.validate(body)

    def test_account_id_empty_or_twelve_digits(self):
        self.assertEqual(config_module.validate(dict(GOOD, account_id="111122223333"))["account_id"],
                         "111122223333")
        with self.assertRaises(ConfigError):
            config_module.validate(dict(GOOD, account_id="1112"))

    def test_malformed_json_file_is_config_invalid(self):
        path = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        path.write("{not json")
        path.close()
        with self.assertRaises(ConfigError):
            config_module.load(path.name)


class ScaleOutManifestTests(unittest.TestCase):
    def setUp(self):
        self.asg_arn = ("arn:aws:autoscaling:ap-northeast-2:111122223333:autoScalingGroup:"
                        "a1b2c3d4-1111-2222-3333-444455556666:autoScalingGroupName/eks-ng-1")

    def test_set_desired_capacity_is_bound_to_one_exact_asg_arn(self):
        policy = manifests.permission_policy(self.asg_arn)
        statement = policy["Statement"][0]
        self.assertEqual(statement["Action"], ["autoscaling:SetDesiredCapacity"])
        self.assertEqual(statement["Resource"], [self.asg_arn])

    def test_terminate_and_update_permissions_are_absent(self):
        blob = json.dumps(manifests.permission_policy(self.asg_arn))
        for forbidden in ("TerminateInstanceInAutoScalingGroup", "UpdateAutoScalingGroup",
                          "SetInstanceProtection", "DetachInstances"):
            self.assertNotIn(forbidden, blob)

    def test_scale_out_claim_does_not_credit_iam(self):
        # IAM cannot restrict the direction of SetDesiredCapacity; the note must say so.
        self.assertIn("IAM cannot", manifests.SCALE_OUT_ONLY_NOTE)
        self.assertIn("--scale-down-enabled=false", manifests.SCALE_OUT_ONLY_NOTE)

    def test_controller_scope_note_is_not_exporter_only(self):
        self.assertIn("not only database", manifests.CA_SCOPE_NOTE)
        self.assertIn("load generators", manifests.CA_SCOPE_NOTE)

    def test_trust_policy_pins_both_sub_and_aud(self):
        host_path = "oidc.eks.ap-northeast-2.amazonaws.com/id/" + "A" * 32
        trust = manifests.trust_policy(account_id="111122223333", oidc_host_path=host_path,
                                       namespace="kube-system",
                                       service_account=ident.SA_NAME)
        condition = trust["Statement"][0]["Condition"]["StringEquals"]
        self.assertEqual(condition[host_path + ":sub"],
                         "system:serviceaccount:kube-system:cluster-autoscaler")
        self.assertEqual(condition[host_path + ":aud"], "sts.amazonaws.com")

    def test_trust_policy_honours_partition(self):
        host_path = "oidc.eks.us-gov-west-1.amazonaws.com/id/" + "A" * 32
        trust = manifests.trust_policy(account_id="111122223333", oidc_host_path=host_path,
                                       namespace="kube-system", service_account=ident.SA_NAME,
                                       partition="aws-us-gov")
        self.assertIn("arn:aws-us-gov:iam::", trust["Statement"][0]["Principal"]["Federated"])

    def test_controller_flags_are_explicit_single_nodegroup(self):
        flags = manifests.ca_command(asg_name="eks-ng-1", min_nodes=3, max_nodes=5,
                                     namespace="kube-system")
        self.assertIn("--nodes=3:5:eks-ng-1", flags)
        self.assertIn("--scale-down-enabled=false", flags)
        self.assertIn("--balance-similar-node-groups=false", flags)
        self.assertNotIn("--node-autoprovisioning-enabled=false", flags)  # removed in CA v1.35
        self.assertFalse([f for f in flags if f.startswith("--node-group-auto-discovery")])

    def test_rbac_omits_eviction_but_keeps_required_reads(self):
        rules = json.dumps(manifests.cluster_role(labels={}))
        self.assertNotIn("pods/eviction", rules)
        for required in ("leases", "pods/status", "csinodes", "poddisruptionbudgets"):
            self.assertIn(required, rules)

    def test_deployment_targets_the_nodegroup_and_probes_health(self):
        objects = manifests.kubernetes_objects(
            config=GOOD, asg_name="eks-ng-1",
            role_arn="arn:aws:iam::111122223333:role/dbops-ca-x", min_nodes=3, max_nodes=5)
        deployment = objects[-1]
        spec = deployment["spec"]["template"]["spec"]
        self.assertEqual(spec["nodeSelector"],
                         {ident.NODEGROUP_NODE_LABEL: GOOD["nodegroup_name"]})
        container = spec["containers"][0]
        self.assertEqual(container["image"],
                         "registry.k8s.io/autoscaling/cluster-autoscaler:v1.32.0")
        self.assertEqual(container["readinessProbe"]["httpGet"],
                         {"path": "/health-check", "port": 8085})
        self.assertEqual(container["livenessProbe"]["httpGet"],
                         {"path": "/health-check", "port": 8085})

    def test_every_object_carries_full_ownership_identity(self):
        objects = manifests.kubernetes_objects(
            config=dict(GOOD, cluster_name="DBOps-Prod"), asg_name="eks-ng-1",
            role_arn="arn:aws:iam::111122223333:role/dbops-ca-x", min_nodes=3, max_nodes=5)
        for obj in objects:
            self.assertTrue(ident.is_owned(obj["metadata"], cluster_name="DBOps-Prod",
                                           nodegroup_name="monitoring-ng"),
                            obj["kind"])

    def test_uppercase_cluster_name_still_proves_ownership(self):
        # Label values cannot hold "DBOps-Prod", so ownership must rest on annotations.
        labels = ident.object_labels("DBOps-Prod", "monitoring-ng")
        self.assertNotIn(ident.LABEL_CLUSTER, labels)
        metadata = {"labels": labels,
                    "annotations": ident.owner_annotations("DBOps-Prod", "monitoring-ng")}
        self.assertTrue(ident.is_owned(metadata, cluster_name="DBOps-Prod",
                                       nodegroup_name="monitoring-ng"))

    def test_ownership_requires_the_matching_nodegroup(self):
        metadata = {"labels": ident.object_labels("c", "other-ng"),
                    "annotations": ident.owner_annotations("c", "other-ng")}
        self.assertFalse(ident.is_owned(metadata, cluster_name="c", nodegroup_name="monitoring-ng"))

    def test_labels_alone_are_not_ownership(self):
        metadata = {"labels": ident.object_labels("c", "monitoring-ng")}
        self.assertFalse(ident.is_owned(metadata, cluster_name="c", nodegroup_name="monitoring-ng"))

    def test_iam_tags_must_all_match(self):
        tags = ident.iam_tags("c", "monitoring-ng")
        self.assertTrue(ident.is_owned_iam_tags(tags, cluster_name="c",
                                                nodegroup_name="monitoring-ng"))
        self.assertFalse(ident.is_owned_iam_tags(tags, cluster_name="c", nodegroup_name="other"))
        self.assertFalse(ident.is_owned_iam_tags([], cluster_name="c",
                                                 nodegroup_name="monitoring-ng"))


class DisabledPathTests(unittest.TestCase):
    def forbid(self, argv, *, approve=False):
        """Any adapter call at all is a failure for the disabled path."""
        calls = []
        def runner(argv_in, **kwargs):
            calls.append(argv_in)
            raise AssertionError("the disabled path must not call " + " ".join(argv_in[:2]))
        path = write_config(dict(GOOD, enabled=False))
        code = main(argv + ["--config", path] + (["--approve"] if approve else []), runner=runner)
        return code, calls

    def test_validate_disabled_is_exit_zero_and_offline(self):
        code, calls = self.forbid(["validate"])
        self.assertEqual(code, 0)
        self.assertEqual(calls, [])

    def test_plan_disabled_is_exit_zero_and_offline(self):
        code, calls = self.forbid(["plan"])
        self.assertEqual(code, 0)
        self.assertEqual(calls, [])

    def test_apply_disabled_is_exit_zero_and_never_uninstalls(self):
        code, calls = self.forbid(["apply"], approve=True)
        self.assertEqual(code, 0)
        self.assertEqual(calls, [])
        body = controller.run_apply(dict(GOOD, enabled=False), aws=None, kube=None, approve=True)
        self.assertFalse(body["uninstall_performed"])
        self.assertIn("does NOT uninstall", body["detail"])

    def test_validate_enabled_is_offline_too(self):
        def runner(argv_in, **kwargs):
            raise AssertionError("validate must never call " + " ".join(argv_in[:2]))
        path = write_config(dict(GOOD))
        self.assertEqual(main(["validate", "--config", path], runner=runner), 0)

    def test_validate_rejects_a_bad_config_with_exit_six(self):
        path = write_config(dict(GOOD, image_tag="latest"))
        self.assertEqual(main(["validate", "--config", path], runner=None), 6)


if __name__ == "__main__":
    unittest.main()
