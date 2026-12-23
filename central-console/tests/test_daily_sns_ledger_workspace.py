"""Offline contract: console-managed SNS addresses stay local through workspace refresh."""
from pathlib import Path
import importlib.util
import json
import subprocess

ROOT = Path(__file__).resolve().parents[2]


def _workspace():
    spec = importlib.util.spec_from_file_location("dbops_workspace_ledger_test", ROOT / "unified-console/central_workspace.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_sns_ledger_is_ignored_by_git():
    path = ".dbops-state/daily-sns-managed.json"
    result = subprocess.run(["git", "-C", str(ROOT), "check-ignore", "--quiet", "--", path],
                            capture_output=True, check=False)
    assert result.returncode == 0, "SNS managed addresses must not be staged by mistake"


def test_workspace_refresh_preserves_the_managed_ledger(tmp_path):
    release = tmp_path / "release"
    _write(release / "scripts/central-sync.sh", "#!/bin/sh\n")
    _write(release / "scripts/lib/dbops_manual/__init__.py", "")
    for relative in ("scripts/cloudwatch-scope.py", "installer/scripts/cloudwatch-scope.py",
                     "installer/scripts/lib/dbops_cloudwatch_scope.py"):
        _write(release / relative, "")
    _write(release / "custom-metrics/monitoring-config.yaml",
           "deployment:\n  namespace: db-monitoring\nengine_tiers: {}\ndaily:\n  enabled: false\n")
    _write(release / "installer/deploy.sh", "#!/bin/sh\n")
    _write(release / "installer/custom-metrics/monitoring-config.yaml", "deployment:\n  namespace: db-monitoring\n")
    workspace = tmp_path / "workspace"
    lib = _workspace()
    lib.refresh(release, workspace)
    ledger = workspace / ".dbops-state/daily-sns-managed.json"
    content = '{"entries":[{"group_id":"group","topic_arn":"test-topic","email":"operator@example.test","subscription_arn":"test-arn"}]}\n'
    _write(ledger, content)
    _write(release / "scripts/central-sync.sh", "#!/bin/sh\necho upgraded\n")
    result = lib.refresh(release, workspace)
    assert result["moved_aside"] is None
    assert ledger.read_text(encoding="utf-8") == content
    assert ".dbops-state/daily-sns-managed.json" not in json.loads((workspace / lib.MARKER).read_text(encoding="utf-8"))["release"]
    assert (workspace / "scripts/central-sync.sh").read_text(encoding="utf-8").endswith("upgraded\n")
