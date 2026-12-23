"""Selected managed components must fail the deployment when unavailable."""
from pathlib import Path
import importlib.util
import re
import functools
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("managed_verifier", ROOT / "scripts/verify-managed-backend.py")
VERIFIER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(VERIFIER)

def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def function(name, filename="deploy.sh"):
    return re.search(rf"^{name}\(\) \{{\n.*?^\}}\n",
                     (ROOT / filename).read_text(), re.M | re.S).group(0)


class ManagedBackendAcceptanceTests(unittest.TestCase):
    def shell(self, code):
        with tempfile.TemporaryDirectory() as directory:
            setup = f"""
set -euo pipefail
SCRIPT_DIR={directory}
mkdir -p "$SCRIPT_DIR/.generated"
AWS_REGION=ap-northeast-2
PROJECT_NAME=test-managed
AMG_WORKSPACE_NAME=test-managed
AMG_EXISTING_ID=""
CONFIG_FILE=unused
setup_amg_role() {{ AMG_ROLE_ARN=arn:aws:iam::123456789012:role/fixture; }}
log_step() {{ :; }}
log_detail() {{ :; }}
log_info() {{ printf '%s\\n' "$*"; }}
log_warn() {{ printf '%s\\n' "$*" >&2; }}
log_error() {{ printf '%s\\n' "$*" >&2; }}
sleep() {{ :; }}
"""
            return _run(["bash", "-c", setup + code],
                                  text=True, capture_output=True)

    def test_workspace_creation_failure_is_not_success(self):
        result = self.shell("""
aws() { printf '%s\\n' 'AccessDenied: grafana:CreateWorkspace' >&2; return 1; }
""" + function("deploy_amg") + "\ndeploy_amg\n")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("AccessDenied", result.stderr + result.stdout)

    def test_failed_workspace_is_not_reported_active(self):
        result = self.shell("""
aws() {
  case "$2" in
    create-workspace)
      [[ "$*" == *'--permission-type CUSTOMER_MANAGED'* ]] || exit 98
      [[ "$*" == *'--workspace-role-arn arn:aws:iam::123456789012:role/fixture'* ]] || exit 97
      echo '{"workspace":{"id":"g-test"}}';;
    describe-workspace) echo CREATION_FAILED;;
    *) echo 'unexpected downstream AWS call' >&2; exit 99;;
  esac
}
configure_amg_datasource() { echo 'unexpected datasource setup' >&2; exit 99; }
""" + function("deploy_amg") + "\ndeploy_amg\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("unexpected datasource", result.stderr)
        self.assertIn("CREATION_FAILED", result.stderr + result.stdout)

    def test_grafana_role_refuses_an_unowned_name_collision(self):
        result = self.shell("""
AWS_ACCOUNT_ID=123456789012
AMP_WORKSPACE_ID=ws-test
aws() {
  if [[ "$2" == get-role ]]; then echo '{"Role":{"Tags":[{"Key":"Project","Value":"other"}]}}'
  else echo 'unexpected role mutation' >&2; exit 99; fi
}
""" + function("setup_amg_role") + "\nsetup_amg_role\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("다른 설치", result.stderr)
        self.assertNotIn("unexpected role mutation", result.stderr)

    def test_role_cleanup_after_failed_creation_and_repeated_cleanup(self):
        for absent in ("role", "policy"):
            with self.subTest(absent=absent):
                result = self.shell("""
GENERATED_DIR="$SCRIPT_DIR/.generated"
echo test-managed-grafana-role > "$GENERATED_DIR/amg-role-name"
BACKEND=managed
AMG_WORKSPACE_ID=""
DELETE_REUSED=false
DRY_RUN=false
log_skip() { :; }
aws() {
  case "$2" in
    list-workspaces) :;;
    get-role)
      if [[ "$ABSENT" == role ]]; then echo NoSuchEntity >&2; return 1; fi
      echo '{"Role":{"Tags":[{"Key":"Project","Value":"test-managed"},{"Key":"ManagedBy","Value":"db-monitoring-platform"}]}}';;
    get-role-policy) echo NoSuchEntity >&2; return 1;;
    *) echo "unexpected lookup $*" >&2; exit 99;;
  esac
}
run_or_dry() {
  [[ "$*" == 'aws iam delete-role --role-name test-managed-grafana-role' ]] || exit 98
  echo deleted-role
}
""" + f"\nABSENT={absent}\n" + function("aws_lookup_or_gone", "cleanup.sh") +
                    function("cleanup_amg", "cleanup.sh") + "\ncleanup_amg\n")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual("deleted-role" in result.stdout, absent == "policy")

    def test_datasource_http_failure_stops_deployment(self):
        result = self.shell("""
AMG_WORKSPACE_ID=g-test
AMG_ENDPOINT=g-test.grafana-workspace.example
AMP_ENDPOINT=https://aps-workspaces.ap-northeast-2.amazonaws.com/workspaces/ws-test/
aws() {
  case "$2" in
    create-workspace-service-account) echo sa-test;;
    create-workspace-service-account-token)
      if [[ "$*" == *'--output json'* ]]; then
        echo '{"serviceAccountToken":{"key":"fixture-key","id":"fixture-token"}}'
      else echo fixture-key; fi;;
    delete-workspace-service-account-token) :;;
    *) return 1;;
  esac
}
curl() { if [[ "$*" == *'%{http_code}'* ]]; then echo 403; else echo '{}'; fi; }
""" + function("configure_amg_datasource") + "\nconfigure_amg_datasource\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("403", result.stderr + result.stdout)

    def test_missing_dashboard_token_is_not_success(self):
        result = self.shell("""
AMG_SKIP=false
AMG_WORKSPACE_ID=g-test
GRAFANA_SA_ID=sa-test
aws() { return 1; }
""" + function("deploy_grafana_dashboards") + "\ndeploy_grafana_dashboards\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("token", (result.stderr + result.stdout).lower())


class ManagedMetricsTests(unittest.TestCase):
    def test_one_healthy_replica_cannot_hide_a_missing_replica(self):
        response = {"status": "success", "data": {"result": [
            {"metric": {"pod": "mysql-a"}, "value": [1, "1"]}]}}
        self.assertEqual(VERIFIER.missing_series(response, {"mysql-a", "mysql-b"}, False), ["mysql-b"])
        response["data"]["result"].append({"metric": {"pod": "mysql-b"}, "value": [1, "0"]})
        self.assertEqual(VERIFIER.missing_series(response, {"mysql-a", "mysql-b"}, False), ["mysql-b"])
        response["data"]["result"][1]["value"][1] = "1"
        self.assertEqual(VERIFIER.missing_series(response, {"mysql-a", "mysql-b"}, False), [])

    def test_empty_cloudwatch_result_is_not_zero_usage(self):
        response = {"status": "success", "data": {"result": []}}
        self.assertEqual(VERIFIER.missing_series(response, set(), True), ["DynamoDB CloudWatch metric"])
        response["data"]["result"].append(
            {"metric": {"__name__": VERIFIER.DYNAMODB}, "value": [1, "0"]})
        self.assertEqual(VERIFIER.missing_series(response, set(), True), [])

    def test_query_failure_is_not_no_data(self):
        with self.assertRaisesRegex(ValueError, "access denied"):
            VERIFIER.missing_series({"status": "error", "error": "access denied"}, {"a"}, False)

    def test_query_requires_recent_current_pods(self):
        pods = {"items": [
            {"metadata": {"name": "mysql-a", "labels": {"exporter-type": "mysql"}}},
            {"metadata": {"name": "mysql-old", "deletionTimestamp": "past",
                          "labels": {"exporter-type": "mysql"}}}]}
        query, expected = VERIFIER.query_plan(pods, False)
        self.assertEqual(expected, {"mysql-a"})
        self.assertIn('pod=~"mysql-a"', query)
        self.assertIn("timestamp", query)
        self.assertIn("< 300", query)
        self.assertNotIn("mysql-old", query)


if __name__ == "__main__":
    unittest.main()
