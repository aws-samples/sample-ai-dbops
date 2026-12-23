"""The host release carries the AI threshold trigger and it runs on the host's Python packages."""
import functools
import importlib.util
import subprocess
import sys
import unittest
from pathlib import Path


def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


HOST = Path(__file__).resolve().parents[1]
ROOT = HOST.parents[1]
spec = importlib.util.spec_from_file_location("package_for_trigger_test", HOST / "package.py")
package = importlib.util.module_from_spec(spec)
spec.loader.exec_module(package)


class TriggerPackage(unittest.TestCase):
    def test_every_trigger_file_exists_is_eligible_and_is_required(self):
        for name in sorted(package.AI_TRIGGER_FILES):
            self.assertTrue((ROOT / name).is_file(), name)
            self.assertTrue(package.eligible(name), name)
            self.assertIn(name, package.REQUIRED)
        for name in ("ai-agent/trigger/rules.py", "ai-agent/config/ai-trigger-rules.yaml"):
            self.assertIn(name, package.REQUIRED)

    def test_required_set_covers_every_module_the_host_trigger_imports(self):
        """trigger/*.py that the host path imports must all be required, or a release could start half a trigger."""
        imported = {"__init__", "hostd", "service", "config", "rules", "engine", "store", "amp", "prometheus",
                    "runtime", "workflow_runtime"}
        present = {path.stem for path in (ROOT / "ai-agent/trigger").glob("*.py")}
        self.assertLessEqual(imported, present)
        required = {Path(name).stem for name in package.REQUIRED if name.startswith("ai-agent/trigger/")}
        self.assertLessEqual(imported, required)

    def test_host_trigger_runs_without_the_requests_package(self):
        """unified-console/requirements.txt has boto3 and PyYAML only. The host path must not need requests."""
        self.assertEqual(
            sorted(line.split(">=")[0].split("==")[0].strip().lower()
                   for line in (ROOT / "unified-console/requirements.txt").read_text().splitlines() if line.strip()),
            ["boto3", "pyyaml"])
        code = (
            "import sys\n"
            "sys.modules['requests'] = None\n"            # importing it now raises ImportError
            "import trigger.hostd, trigger.service, trigger.prometheus, trigger.workflow_runtime\n"
            "from trigger.service import build_backends\n"
            "arn = 'arn:aws:states:ap-northeast-2:123456789012:stateMachine:demo-incident'\n"
            "for env in ({'PROMETHEUS_URL': 'http://127.0.0.1:19090'},\n"
            "            {'AMP_ENDPOINT': 'https://aps-workspaces.ap-northeast-2.amazonaws.com/workspaces/ws-12345678-aaaa'}):\n"
            "    source, runtime = build_backends({'context_lookback_seconds': 300}, {\n"
            "        'AWS_REGION': 'ap-northeast-2', 'TRIGGER_DISPATCH': 'workflow',\n"
            "        'INCIDENT_STATE_MACHINE_ARN': arn, 'TRIGGER_STATE_DIR': '/tmp', **env})\n"
            "    assert type(source._requester).__module__ == 'trigger.prometheus', type(source._requester)\n"
            "print('ok')\n")
        python_argv = [sys.executable, "-c", code]
        result = _run(python_argv, cwd=ROOT / "ai-agent", capture_output=True, text=True,
                                timeout=120)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "ok"), result.stderr[-1500:])


if __name__ == "__main__":
    unittest.main()
