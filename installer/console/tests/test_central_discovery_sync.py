"""Regression: discovered exporters must consume newly published central queries."""
from pathlib import Path
import functools
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = (ROOT / "custom-metrics/custom-metrics-propagate.sh").read_text()
FUNCTIONS = SCRIPT.rsplit('main "$@"', 1)[0]
BASH_MAJOR = int(subprocess.check_output(
    ["bash", "-c", 'echo "${BASH_VERSINFO[0]}"'], text=True).strip())

def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


class CentralDiscoverySync(unittest.TestCase):
    def run_bash(self, body):
        return _run(["bash", "-c", FUNCTIONS + "\n" + body],
                              text=True, capture_output=True)

    def test_discovered_exporter_selected_with_unique_app_name(self):
        result = self.run_bash("""
kubectl() {
  case "$*" in
    *managed-by=auto-discovery,exporter-type=mysql*) echo exporter-unique-db-123 ;;
  esac
}
deploys_for mysql
""")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "exporter-unique-db-123")

    @unittest.skipUnless(BASH_MAJOR >= 4, "The deployment host uses Bash 4+")
    def test_missing_applied_version_requires_rollout(self):
        result = self.run_bash("""
deploys_for() { echo exporter-unique-db-123; }
central_checksum() { echo new-central-checksum; }
param_get() { echo version-2; }
kubectl() { return 0; }
annot() { printf 'ANNOTATE %s\\n' "$*"; }
sync_one() { printf 'APPLY %s\\n' "$*"; }
sync_engine mysql
""")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("APPLY mysql exporter-unique-db-123 new-central-checksum version-2", result.stdout)
        self.assertIn("custom-metrics/sync-status=synced", result.stdout)
        self.assertNotIn("sync-status=baseline", result.stdout)

    def test_config_read_failure_never_reports_success(self):
        result = self.run_bash("""
deploys_for() { echo exporter-unique-db-123; }
kubectl() { echo 'Forbidden' >&2; return 1; }
sync_engine mysql
exit "$TOTAL_FAIL"
""")
        self.assertEqual(result.returncode, 1)
        self.assertIn("ConfigMap 조회 실패", result.stdout)


if __name__ == "__main__":
    unittest.main()
