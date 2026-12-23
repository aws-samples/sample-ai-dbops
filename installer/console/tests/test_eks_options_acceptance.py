"""Check the user's selections across validation, config and the real shell renderer."""
import copy
import json
import os
from pathlib import Path
import re
import functools
import subprocess
import sys
import tempfile
import unittest

import yaml

from test_console import configgen, example, good_draft
import inventory

ROOT = Path(__file__).resolve().parents[2]
SOURCE = (ROOT / "deploy.sh").read_text()
EKS_PHASE = re.search(r"^deploy_eks_cluster\(\) \{\n.*?^\}\n", SOURCE, re.M | re.S).group(0)

def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def render(draft, directory):
    """Run the shipped EKS phase, intercepting only the external CLI calls."""
    cfg = yaml.safe_load(configgen.to_yaml(configgen.build(draft, example())))
    cfg_path = directory / "config.json"
    cfg_path.write_text(json.dumps(cfg))
    script = """
set -euo pipefail
SKIP_EKS=false
log_step(){ :; }; log_detail(){ :; }; log_info(){ :; }; log_error(){ echo "$1" >&2; }
eksctl(){ [[ "$1" == create && "$2" == cluster && "$3" == -f && -s "$4" ]]; }
kubectl(){ printf 'test-node\\n'; }
""" + EKS_PHASE + "\ndeploy_eks_cluster\n"
    eks = cfg["eks"]
    env = dict(os.environ, SCRIPT_DIR=str(directory), AWS_REGION=cfg["aws_region"],
               PROJECT_NAME=cfg["project_name"], EKS_CLUSTER_NAME=eks["cluster_name"],
               EKS_VERSION=eks["version"], EKS_INSTANCE_TYPE=eks["node_instance_type"],
               EKS_NODE_COUNT=str(eks["node_count"]), EKS_NODE_MIN=str(eks["node_min"]),
               EKS_NODE_MAX=str(eks["node_max"]), EKS_VPC_ID=eks["vpc_id"],
               EKS_SUBNET_IDS=",".join(eks["subnet_ids"]))
    _run(["bash", "-c", script], env=env, check=True, capture_output=True, text=True)
    return yaml.safe_load((directory / ".generated/eksctl-cluster.yaml").read_text())


class EKSOptionAcceptanceTests(unittest.TestCase):
    def test_fractional_boolean_empty_and_non_numeric_node_sizes_are_rejected(self):
        for key in ("node_count", "node_min", "node_max"):
            for bad in (1.9, 2.0, True, False, "", "1.9", "1e2", None, [], {}, 0, -1):
                with self.subTest(field=key, value=bad):
                    d = good_draft()
                    d["eks"][key] = bad
                    self.assertIn(f"eks.{key}", {e["field"] for e in configgen.validate(d)})

    def test_integer_strings_preserve_capacity_and_ha_validation(self):
        d = good_draft()
        d["eks"].update(node_min="1", node_count="3", node_max="4")
        self.assertEqual(configgen.validate(d), [])
        cfg = configgen.build(d, example())
        self.assertEqual([cfg["eks"][k] for k in ("node_min", "node_count", "node_max")], [1, 3, 4])
        d["eks"]["node_count"] = "2"
        self.assertIn("eks.node_count", {e["field"] for e in configgen.validate(d)})
        d["monitoring"]["exporter_ha"] = False
        self.assertEqual(configgen.validate(d), [])
        d["eks"]["node_min"] = "3"
        self.assertIn("eks.node_count", {e["field"] for e in configgen.validate(d)})

    def test_selected_values_reach_the_actual_eksctl_manifest(self):
        cases = [("1.37", "m5a.large", 1, 1, 2), ("1.36", "t3.large", 2, 1, 3),
                 ("1.35", "c6i.xlarge", 3, 2, 5), ("1.34", "r6i.large", 3, 1, 4),
                 ("1.33", "m5.large", 2, 1, 3), ("1.32", "m7i.large", 3, 1, 4),
                 ("1.31", "r7i.large", 1, 1, 2)]
        with tempfile.TemporaryDirectory() as temp:
            for version, instance, count, minimum, maximum in cases:
                with self.subTest(version=version, instance=instance):
                    d = good_draft()
                    d["monitoring"]["exporter_ha"] = False
                    d["eks"].update(version=version, node_instance_type=instance, node_count=count,
                                    node_min=minimum, node_max=maximum)
                    self.assertEqual(configgen.validate(d), [])
                    manifest = render(d, Path(temp))
                    self.assertEqual(manifest["metadata"]["version"], version)
                    self.assertEqual(manifest["metadata"]["region"], d["aws_region"])
                    ng = manifest["managedNodeGroups"][0]
                    self.assertEqual((ng["instanceType"], ng["desiredCapacity"], ng["minSize"], ng["maxSize"]),
                                     (instance, count, minimum, maximum))
                    self.assertEqual(manifest["vpc"]["id"], d["eks"]["vpc_id"])
                    self.assertEqual(sorted(v["id"] for v in manifest["vpc"]["subnets"]["private"].values()),
                                     sorted(d["eks"]["subnet_ids"]))
                    self.assertIs(ng["privateNetworking"], True)

    def test_existing_cluster_cannot_silently_ignore_changed_creation_options(self):
        d = good_draft()
        cluster = {"version": d["eks"]["version"], "resourcesVpcConfig": {
            "vpcId": d["eks"]["vpc_id"], "subnetIds": d["eks"]["subnet_ids"]}}
        ng = {"instanceTypes": [d["eks"]["node_instance_type"]],
              "scalingConfig": {"desiredSize": 3, "minSize": 2, "maxSize": 5}}
        self.assertEqual(inventory.validate_existing_eks_options(d, cluster, ng), [])
        for field, changed in (("version", "1.36"), ("node_instance_type", "t3.large"),
                               ("node_count", 4), ("node_min", 1), ("node_max", 6),
                               ("vpc_id", "vpc-other"), ("subnet_ids", ["subnet-a", "subnet-c"])):
            with self.subTest(field=field):
                changed_draft = copy.deepcopy(d)
                changed_draft["eks"][field] = changed
                issues = inventory.validate_existing_eks_options(changed_draft, cluster, ng)
                self.assertEqual([e["field"] for e in issues], [f"eks.{field}"])

    def test_switching_to_existing_does_not_apply_hidden_creation_fields(self):
        d = good_draft()
        d["eks"].update(mode="existing", node_count="1.9", node_min="", node_max=None,
                        node_instance_type="")
        self.assertEqual(configgen.validate(d), [])
        cfg = configgen.build(d, example())
        for key in ("node_count", "node_min", "node_max", "node_instance_type"):
            self.assertNotIn(key, cfg["eks"])
        script = """
set -euo pipefail
SKIP_EKS=true; EKS_CLUSTER_NAME=existing-cluster; AWS_REGION=us-west-2
log_step(){ :; }; log_error(){ echo "$1" >&2; }
eksctl(){ [[ "$1" == get && "$2" == cluster ]]; }
aws(){ [[ "$1" == eks && "$2" == update-kubeconfig ]]; }
""" + EKS_PHASE + "\ndeploy_eks_cluster\n"
        result = _run(["bash", "-c", script], text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)


def _bash_path(path):
    """POSIX spelling of a temporary path for the shell under test (Git Bash on Windows)."""
    text = Path(path).as_posix()
    return re.sub(r"^([A-Za-z]):", lambda m: "/" + m.group(1).lower(), text) if os.name == "nt" else text


KUBECONFIG_FAKES = """
set -euo pipefail
EKS_CLUSTER_NAME=d1-mon-eks; AWS_REGION=ap-northeast-2
log_step(){ :; }; log_detail(){ :; }; log_info(){ :; }; log_error(){ echo "$1" >&2; }
python3(){ "$PYTHON_UNDER_TEST" "$@"; }
eksctl(){
    printf 'eksctl %s\\n' "$*" >> "$CALLS"
    [[ "$1 $2" == "create cluster" && " $* " != *" --write-kubeconfig=false "* ]] || return 0
    printf 'merged-by-eksctl: true\\n' >> "$KUBECONFIG"   # the real eksctl merges into KUBECONFIG
}
kubectl(){ printf 'test-node\\n'; }
aws(){
    printf 'aws %s\\n' "$*" >> "$CALLS"
    [[ "$1 $2" == "eks update-kubeconfig" ]] || return 1
    [[ -z "${FAIL_AWS:-}" ]] || return 1
    local out="" alias="" prev=""
    for arg in "$@"; do
        case "$prev" in --kubeconfig) out=$arg ;; --alias) alias=$arg ;; esac
        prev=$arg
    done
    [[ -n "$out" ]] || out=${KUBECONFIG:-$HOME/.kube/config}
    case "${RACE:-}" in
        file) printf 'raced: true\\n' > "$KUBECONFIG" ;;
        dir) rm -f "$KUBECONFIG"; mkdir "$KUBECONFIG"; printf 'inner: true\\n' > "$KUBECONFIG/config" ;;
    esac
    printf 'current-context: %s\\nfresh: true\\n' "${alias:-arn}" > "$out"
}
"""

ACCOUNT = "111122223333"
ARN = f"arn:aws:eks:ap-northeast-2:{ACCOUNT}:cluster/d1-mon-eks"
EKSCTL = "d1-mon-eks.ap-northeast-2.eksctl.io"


def _kubeconfig(contexts, users=None):
    """contexts: [(context name, cluster name, user name)]; users defaults to the referenced ones."""
    clusters = list(dict.fromkeys(c for _, c, _ in contexts))
    users = list(dict.fromkeys(u for _, _, u in contexts)) if users is None else users
    return yaml.safe_dump({"apiVersion": "v1", "kind": "Config",
                           "clusters": [{"name": n, "cluster": {"server": "https://x"}} for n in clusters],
                           "contexts": [{"name": n, "context": {"cluster": c, "user": u}} for n, c, u in contexts],
                           "users": [{"name": n, "user": {}} for n in users],
                           "current-context": contexts[0][0]})


class CentralKubeconfigTests(unittest.TestCase):
    """F-D1-2: a central-bound redeploy must leave a dedicated kubeconfig that matches the host pin."""

    def run_phase(self, directory, skip=True, helper=True, existing=None, kubeconfig=None, fail_aws=False,
                  account=ACCOUNT, race=""):
        target = directory / "kubeconfig"
        if existing is not None:
            target.write_text(existing)
        calls = directory / "calls.log"
        calls.write_text("")
        script = KUBECONFIG_FAKES + ("SKIP_EKS=true\n" if skip else "SKIP_EKS=false\n") + EKS_PHASE \
            + "\ndeploy_eks_cluster\n"
        env = dict(os.environ, CALLS=_bash_path(calls), PYTHON_UNDER_TEST=_bash_path(sys.executable),
                   KUBECONFIG=_bash_path(target) if kubeconfig is None else kubeconfig,
                   SCRIPT_DIR=_bash_path(directory), PROJECT_NAME="dbops-d1", EKS_VERSION="1.37",
                   EKS_INSTANCE_TYPE="m5d.large", EKS_NODE_COUNT="3", EKS_NODE_MIN="2", EKS_NODE_MAX="5",
                   EKS_VPC_ID="vpc-1", EKS_SUBNET_IDS="subnet-a,subnet-b", HOME=_bash_path(directory),
                   AWS_ACCOUNT_ID=account)
        env.pop("DBOPS_REDEPLOY_HELPER", None)
        env.pop("FAIL_AWS", None)
        env["RACE"] = race
        if helper:
            env["DBOPS_REDEPLOY_HELPER"] = "/release/scripts/lib/dbops_redeploy.py"
        if fail_aws:
            env["FAIL_AWS"] = "1"
        script_file = directory / "phase.sh"
        script_file.write_text(script, encoding="utf-8", newline="\n")
        result = subprocess.run(["bash", _bash_path(script_file)], env=env, capture_output=True, text=True)
        script_file.unlink()
        lines = calls.read_text().splitlines()
        self.eksctl_calls = [line for line in lines if line.startswith("eksctl ")]
        return result, target, [line for line in lines if line.startswith("aws ")]

    def assert_dedicated(self, directory, target, aws_calls):
        self.assertEqual(len(aws_calls), 1, aws_calls)
        args = aws_calls[0].split()
        self.assertEqual(args[args.index("--alias") + 1], "d1-mon-eks")
        self.assertEqual(args[args.index("--name") + 1], "d1-mon-eks")
        self.assertEqual(args[args.index("--region") + 1], "ap-northeast-2")
        staged = args[args.index("--kubeconfig") + 1]
        self.assertNotEqual(staged, _bash_path(target))
        self.assertIn("/.dbops-kubeconfig.", staged)
        self.assertEqual(yaml.safe_load(target.read_text()), {"current-context": "d1-mon-eks", "fresh": True})
        self.assertEqual([p.name for p in directory.iterdir() if p.name.startswith(".dbops-kubeconfig.")], [])
        if os.name != "nt":
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)

    def test_skip_eks_with_helper_writes_alias_context_when_no_file_exists(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            result, target, aws_calls = self.run_phase(directory)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assert_dedicated(directory, target, aws_calls)

    def test_skip_eks_with_helper_replaces_a_file_that_only_holds_this_cluster(self):
        cases = {"arn": _kubeconfig([(ARN, ARN, ARN)]),
                 "eksctl": _kubeconfig([("i-1@" + EKSCTL, EKSCTL, "i-1@" + EKSCTL)]),
                 "alias plus appended arn": _kubeconfig([("d1-mon-eks", ARN, ARN), (ARN, ARN, ARN)]),
                 "stale arn plus eksctl": _kubeconfig([(ARN, ARN, ARN), ("i-1@" + EKSCTL, EKSCTL, "i-1@" + EKSCTL)]),
                 "empty": ""}
        for label, text in cases.items():
            with self.subTest(case=label), tempfile.TemporaryDirectory() as temp:
                directory = Path(temp)
                result, target, aws_calls = self.run_phase(directory, existing=text)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_dedicated(directory, target, aws_calls)

    def test_create_with_helper_rebuilds_the_eksctl_kubeconfig(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            eksctl_written = _kubeconfig([("i-1@" + EKSCTL, EKSCTL, "i-1@" + EKSCTL)])
            result, target, aws_calls = self.run_phase(directory, skip=False, existing=eksctl_written)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(len(self.eksctl_calls), 1)
            self.assertIn(" --write-kubeconfig=false", self.eksctl_calls[0])
            self.assert_dedicated(directory, target, aws_calls)

    def test_create_with_helper_keeps_the_previous_file_when_the_rebuild_fails(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            before = _kubeconfig([("d1-mon-eks", ARN, ARN)])
            result, target, aws_calls = self.run_phase(directory, skip=False, existing=before, fail_aws=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(target.read_text(), before)
            self.assertEqual((len(self.eksctl_calls), len(aws_calls)), (1, 1))
            self.assertEqual([p.name for p in directory.iterdir() if p.name.startswith(".dbops-kubeconfig.")], [])

    def test_a_kubeconfig_changed_during_the_update_is_not_overwritten(self):
        for race in ("file", "dir"):
            with self.subTest(race=race), tempfile.TemporaryDirectory() as temp:
                directory = Path(temp)
                result, target, aws_calls = self.run_phase(directory, existing=_kubeconfig([(ARN, ARN, ARN)]),
                                                           race=race)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("바뀌어 교체하지 않습니다", result.stderr)
                if race == "file":
                    self.assertEqual(target.read_text(), "raced: true\n")
                else:
                    self.assertEqual(sorted(p.name for p in target.iterdir()), ["config"])
                    self.assertEqual((target / "config").read_text(), "inner: true\n")
                self.assertEqual([p.name for p in directory.iterdir() if p.name.startswith(".dbops-kubeconfig.")],
                                 [])

    @unittest.skipIf(os.name == "nt", "symbolic links need POSIX")
    def test_a_symlinked_kubeconfig_or_parent_is_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp).resolve()
            real = directory / "real"
            real.mkdir()
            (real / "kubeconfig").write_text(_kubeconfig([(ARN, ARN, ARN)]))
            (directory / "linked").symlink_to(real, target_is_directory=True)
            (directory / "kubeconfig").symlink_to(real / "kubeconfig")
            for value in (directory / "linked" / "kubeconfig", directory / "kubeconfig"):
                with self.subTest(kubeconfig=str(value)):
                    result, _, aws_calls = self.run_phase(directory, kubeconfig=str(value))
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("전용 kubeconfig 경로", result.stderr)
                    self.assertEqual(aws_calls, [])

    def foreign_cases(self):
        other = f"arn:aws:eks:ap-northeast-2:{ACCOUNT}:cluster/s1-mon-eks"
        return {"other cluster": _kubeconfig([(other, other, other)]),
                "other region": _kubeconfig([("x", ARN.replace("ap-northeast-2", "us-east-1"), "u")]),
                "other account": _kubeconfig([("x", ARN.replace(ACCOUNT, "999999999999"), "u")]),
                "name lookalike": _kubeconfig([("x", ARN + "-old", "u")]),
                "this plus another cluster": _kubeconfig([("d1-mon-eks", ARN, ARN), (other, other, other)]),
                "extra unreferenced user": _kubeconfig([("d1-mon-eks", ARN, ARN)], users=[ARN, "someone-else"]),
                "context without its user": _kubeconfig([("d1-mon-eks", ARN, ARN)], users=[]),
                "context without a body": yaml.safe_dump({"clusters": [{"name": ARN}], "contexts": [{"name": "x"}]}),
                "not a mapping": "- just\n- a list\n",
                "list is not a list": yaml.safe_dump({"clusters": {"name": ARN}})}

    def test_foreign_or_merged_kubeconfig_is_left_untouched(self):
        for label, text in self.foreign_cases().items():
            with self.subTest(case=label), tempfile.TemporaryDirectory() as temp:
                directory = Path(temp)
                result, target, aws_calls = self.run_phase(directory, existing=text)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("교체하지 않습니다", result.stderr)
                self.assertEqual(target.read_text(), text)
                self.assertEqual(aws_calls, [])

    def test_create_refuses_a_foreign_kubeconfig_before_eksctl_runs(self):
        for label, text in self.foreign_cases().items():
            with self.subTest(case=label), tempfile.TemporaryDirectory() as temp:
                directory = Path(temp)
                result, target, aws_calls = self.run_phase(directory, skip=False, existing=text)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("교체하지 않습니다", result.stderr)
                self.assertEqual(target.read_text(), text)
                self.assertEqual((aws_calls, self.eksctl_calls), ([], []))

    def test_unsafe_kubeconfig_path_or_missing_account_is_refused_before_any_aws_call(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            (directory / "folder").mkdir()
            for value in ("", "relative/config", _bash_path(directory / "a") + ":" + _bash_path(directory / "b"),
                          _bash_path(directory / "folder")):
                with self.subTest(kubeconfig=value):
                    result, _, aws_calls = self.run_phase(directory, kubeconfig=value)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("전용 kubeconfig 경로", result.stderr)
                    self.assertEqual(aws_calls, [])
            for account in ("", "12345", "abcdefghijkl"):
                with self.subTest(account=account):
                    result, _, aws_calls = self.run_phase(directory, account=account)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("aws_account_id", result.stderr)
                    self.assertEqual(aws_calls, [])

    def test_failed_update_keeps_the_previous_file_and_cleans_the_staging_folder(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            before = _kubeconfig([(ARN, ARN, ARN)])
            result, target, aws_calls = self.run_phase(directory, existing=before, fail_aws=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("만들지 못했습니다", result.stderr)
            self.assertEqual(target.read_text(), before)
            self.assertEqual(len(aws_calls), 1)
            self.assertEqual([p.name for p in directory.iterdir() if p.name.startswith(".dbops-kubeconfig.")], [])

    def test_without_helper_the_existing_behaviour_is_unchanged(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            foreign = _kubeconfig([("a", "arn:aws:eks:us-east-1:111122223333:cluster/other", "u"),
                                   ("b", "arn:aws:eks:us-east-1:111122223333:cluster/other", "u")])
            result, target, aws_calls = self.run_phase(directory, helper=False, existing=foreign, account="")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(aws_calls, ["aws eks update-kubeconfig --name d1-mon-eks --region ap-northeast-2"])
            result, target, aws_calls = self.run_phase(directory, skip=False, helper=False, account="")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((aws_calls, len(self.eksctl_calls)), ([], 1))
            self.assertNotIn("--write-kubeconfig", self.eksctl_calls[0])
