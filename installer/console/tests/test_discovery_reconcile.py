"""Discovery must reconcile changed options without duplicating static targets."""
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

ROOT = Path(__file__).resolve().parents[2]

def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def function(name):
    source = (ROOT / "auto-discovery/discovery.sh").read_text()
    return re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", source, re.M | re.S).group(0)


class DiscoveryReconcileTests(unittest.TestCase):
    def exists(self, static=False, replicas=1, grade="silver", revision="new"):
        item = {"metadata": {"name": "exporter-db1-hash",
                "labels": {"monitoring-grade": grade},
                "annotations": {"discovery.db-monitoring/template-revision": revision}},
                "spec": {"replicas": replicas}}
        with tempfile.TemporaryDirectory() as directory:
            env = {**os.environ, "STATIC": json.dumps({"items": [{}] if static else []}),
                   "EXISTING": json.dumps({"items": [item]}),
                   "ERROR_FLAG_FILE": directory + "/error"}
            script = r'''
set -eu
NAMESPACE=db-monitoring
DEFAULT_REPLICAS=1
DEFAULT_GRADE=silver
DISCOVERY_TEMPLATE_REVISION=new
log_error() { echo "$*" >&2; }
log_info() { echo "$*" >&2; }
log_debug() { :; }
warn_wiring_drift() { :; }
kubectl() {
  case "$*" in
    "get service "*) printf '%s' "$STATIC";;
    "get deployment "*) printf '%s' "$EXISTING";;
    "delete "*) printf 'DELETE %s\n' "$*";;
    *) echo "Unexpected: $*" >&2; return 2;;
  esac
}
''' + function("exporter_exists") + '''
if exporter_exists db1 123456789012 ap-northeast-2; then echo EXISTS; else echo REAPPLY; fi
'''
            result = _run(["bash", "-c", script], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_static_target_removes_only_its_owned_duplicate(self):
        out = self.exists(static=True)
        self.assertIn("EXISTS", out)
        self.assertIn("managed-by=auto-discovery,app=exporter-db1-hash", out)
        self.assertNotIn("managed-by=deploy-sh", out)

    def test_unchanged_target_is_not_recreated(self):
        out = self.exists()
        self.assertEqual(out.strip(), "EXISTS")

    def test_changed_replica_grade_or_template_reapplies_target(self):
        for options in ({"replicas": 2}, {"grade": "gold"}, {"revision": "old"}):
            with self.subTest(options=options):
                self.assertEqual(self.exists(**options).strip(), "REAPPLY")

    def test_ha_off_removes_pdb_from_rendered_documents(self):
        docs = [{"apiVersion": "apps/v1", "kind": "Deployment",
                 "metadata": {"name": "exporter", "labels": {"account-id": "111122223333", "shard": "0001"}}},
                {"apiVersion": "policy/v1", "kind": "PodDisruptionBudget", "metadata": {"name": "exporter-pdb"}}]
        for replicas, expected in ((1, ["Deployment"]), (2, ["Deployment", "PodDisruptionBudget"])):
            result = _run(["bash", "-c", function("filter_ha_documents") + "\nfilter_ha_documents"],
                input=yaml.safe_dump_all(docs), env={**os.environ, "REPLICAS": str(replicas)},
                text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            rendered = json.loads(result.stdout)["items"]
            self.assertEqual([d["kind"] for d in rendered], expected)
            self.assertEqual(rendered[0]["metadata"]["labels"],
                             {"account-id": "111122223333", "shard": "0001"})

    def test_discovery_role_can_remove_its_pdbs_on_ha_disable(self):
        role = next(d for d in yaml.safe_load_all((ROOT / "auto-discovery/discovery-rbac.yaml").read_text())
                    if d and d.get("kind") == "Role")
        rule = next(r for r in role["rules"] if "poddisruptionbudgets" in r["resources"])
        self.assertIn("delete", rule["verbs"])

    def test_interrupted_cleanup_removes_only_orphan_owned_pdb(self):
        def pdb(app, name=None):
            return {"metadata": {"name": name or app + "-pdb", "labels": {"app": app}},
                    "spec": {"selector": {"matchLabels": {"app": app}}}}
        script = r'''
set -eu
NAMESPACE=db-monitoring
log_info() { :; }
log_error() { echo "$*" >&2; }
kubectl() {
  case "$*" in
    "get deployment "*) cat "$DEPLOYS_FILE";;
    "get poddisruptionbudget "*) printf '%s' "$PDBS";;
    "delete poddisruptionbudget "*) printf '%s\n' "$*";;
    *) return 2;;
  esac
}
jq() { if [ "${JQ_FAIL:-false}" = true ]; then return 1; else command jq "$@"; fi; }
''' + function("cleanup_orphan_pdbs") + "\ncleanup_orphan_pdbs\n"
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / "deployments.json"
            # Large query annotations previously exceeded execve's single-argument limit.
            file.write_text(json.dumps({"items": [{"metadata": {"name": "exporter-live",
                "annotations": {"large-config": "x" * 5_000_000}}}]}))
            env = {**os.environ, "DEPLOYS_FILE": str(file),
                   "ERROR_FLAG_FILE": directory + "/error",
                   "PDBS": json.dumps({"items": [pdb("exporter-gone"), pdb("exporter-live"),
                                                pdb("unrelated"), pdb("exporter-custom", "custom-pdb")]})}
            result = _run(["bash", "-c", script], text=True, capture_output=True, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("delete poddisruptionbudget exporter-gone-pdb", result.stdout)
            self.assertNotIn("exporter-live", result.stdout)
            self.assertNotIn("unrelated", result.stdout)
            self.assertNotIn("custom-pdb", result.stdout)
            failed = _run(["bash", "-c", script], text=True, capture_output=True,
                                    env={**env, "JQ_FAIL": "true"})
            self.assertNotEqual(failed.returncode, 0)
            self.assertTrue(Path(env["ERROR_FLAG_FILE"]).exists())

    def test_account_exclusions_match_literal_identifiers(self):
        script = r'''
set -eu
log_info() { :; }
log_warn() { :; }
''' + function("is_excluded") + '''
if is_excluded "$1" '[]'; then echo EXCLUDED; else echo INCLUDED; fi
'''
        for name, expected in (("db.1", "EXCLUDED"), ("dbX1", "INCLUDED")):
            result = _run(["bash", "-c", script, "test", name],
                env={**os.environ, "ACCOUNT_EXCLUDED_IDENTIFIERS": "db.1"},
                capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), expected)

    def test_account_exclusions_reject_malformed_values(self):
        sys.path.insert(0, str(ROOT / "console/lib"))
        from configgen import default_draft, shape_errors
        draft = default_draft()
        draft["aws_account_id"] = "123456789012"
        account = {"account_id": "123456789012", "role_arn": "",
                   "regions": ["ap-northeast-2"], "excluded_identifiers": ["db.1"]}
        draft["addons"] = {"auto-discovery": {"accounts": [account], "enabled": False, "image": ""}}
        self.assertEqual(shape_errors(draft), [])
        for bad in (None, "db.1", ["*"], [{}]):
            account["excluded_identifiers"] = bad
            self.assertTrue(any("excluded_identifiers" in e["message"] for e in shape_errors(draft)))


if __name__ == "__main__":
    unittest.main()
