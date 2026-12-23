"""Turning a selected feature off must stop its previously installed behavior."""
import importlib.util
import json
from pathlib import Path
import re
import functools
import subprocess
import tempfile
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("disable_alerting", ROOT / "scripts/disable-alerting.py")
alerts = importlib.util.module_from_spec(spec)
spec.loader.exec_module(alerts)

def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def function(name):
    return re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", (ROOT / "deploy.sh").read_text(),
                     re.M | re.S).group(0)


class OffTests(unittest.TestCase):
    def test_cloudwatch_off_removes_owned_collector_and_related_config(self):
        result = _run(["bash", "-c", r'''
set -eu
NAMESPACE=db-monitoring
log_info() { :; }
log_error() { echo "$*" >&2; }
kubectl() {
  if [[ "$*" == *" get "* ]]; then
    echo '{"metadata":{"labels":{"app.kubernetes.io/part-of":"db-monitoring"}}}'
  else echo "$*"; fi
}
''' + function("remove_cloudwatch_exporter") + "\nremove_cloudwatch_exporter"],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        for resource in ("deployment/cloudwatch-exporter", "service/cloudwatch-exporter",
                         "configmap/cloudwatch-exporter-config"):
            self.assertIn(resource, result.stdout)

    def test_cloudwatch_off_refuses_unowned_collector(self):
        result = _run(["bash", "-c", r'''
set -eu
NAMESPACE=db-monitoring
log_info() { :; }
log_error() { echo "$*" >&2; }
kubectl() {
  if [[ "$*" == *" get "* ]]; then echo '{"metadata":{"labels":{}}}'
  else echo 'unexpected deletion'; fi
}
''' + function("remove_cloudwatch_exporter") + "\nremove_cloudwatch_exporter"],
            capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("unexpected deletion", result.stdout)

    def test_eks_alerting_off_keeps_recording_rules(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            (state / "eks-rules").mkdir()
            for name in (*alerts.ALERT_NAMES, "db-monitoring-recording"):
                (state / "eks-rules" / (name + ".yaml")).write_text("groups: []")
            (state / "eks-alertmanager.yaml").write_text("old SNS receiver")
            alerts.disable({"backend": {"type": "eks"}}, state)
            self.assertEqual([p.name for p in (state / "eks-rules").iterdir()],
                             ["db-monitoring-recording.yaml"])
            self.assertFalse((state / "eks-alertmanager.yaml").exists())

    def test_managed_off_stops_receiver_and_only_deletes_its_alert_namespaces(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            for file in ("amp-alerting-workspace-id", "amp-workspace-id"):
                (state / file).write_text("ws-owned")
            session, sts, amp = Mock(), Mock(), Mock()
            sts.get_caller_identity.return_value = {"Account": "123456789012"}
            session.client.side_effect = {"sts": sts, "amp": amp}.__getitem__
            alerts.disable({"backend": {"type": "managed"}, "aws_account_id": "123456789012",
                            "aws_region": "ap-northeast-2"}, state, session)
            self.assertEqual({c.kwargs["name"] for c in amp.delete_rule_groups_namespace.call_args_list},
                             set(alerts.ALERT_NAMES))
            self.assertNotIn(b"sns_configs", amp.put_alert_manager_definition.call_args.kwargs["data"])
            self.assertTrue((state / "amp-alerting-workspace-id").exists())

    def test_managed_off_refuses_mismatched_workspace(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            (state / "amp-alerting-workspace-id").write_text("ws-old")
            (state / "amp-workspace-id").write_text("ws-other")
            session = Mock()
            with self.assertRaisesRegex(ValueError, "워크스페이스"):
                alerts.disable({"backend": {"type": "managed"}}, state, session)
            session.client.assert_not_called()
