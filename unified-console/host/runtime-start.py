#!/usr/bin/env python3
"""Start the three modules with the host's instance role and persistent state."""
import functools
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
STATE = Path("/var/lib/dbops-unified")


def _reexec(executable, argv):
    """os.execv(executable, argv): replace this process (same PID) with a plain argv list, no shell."""
    if (not isinstance(argv, list) or not argv or not all(isinstance(item, str) for item in argv)
            or not isinstance(executable, str) or not executable):
        raise ValueError("execv needs an executable path and a non-empty list of str arguments")
    functools.partial(os.execv, executable)(argv)


cfg = json.loads((STATE / "host.json").read_text())
os.environ.update({
    "AWS_REGION": cfg["region"], "AWS_DEFAULT_REGION": cfg["region"],
    "ENV_NAME": cfg["env_name"], "INFRA_PREFIX": cfg["infra_prefix"],
    "WEB_CONFIG_PARAM": cfg["parameter"], "HOME": str(STATE),
    "KUBECONFIG": str(STATE / "kubeconfig"),
    # Default account for targets declared on the AI threshold page (central management).
    "DBOPS_ACCOUNT_ID": str(cfg.get("account_id") or ""),
})
command = [
    sys.executable, "-u", str(ROOT / "unified-console/run.py"),
    "--web", "--port", "8790", "--state-dir", str(STATE / "modules"),
    "--central-repo", str(STATE / "central-source"),
    "--central-options", str(STATE / "central-options.json"),
    # Central manages what this host's installer deployed; see central_workspace.py.
    "--central-bind-installer",
]
# The AI threshold trigger may read the same local Prometheus forward the stack configured
# (dbops-metrics-forward) when the AI stack has no AMP workspace.
metrics = cfg.get("metrics_source")
if isinstance(metrics, dict) and isinstance(metrics.get("local_port"), int):
    command.extend(["--trigger-metrics-url", f"http://127.0.0.1:{metrics['local_port']}"])
if cfg.get("metrics_source"):
    command += ["--metrics-source", json.dumps(cfg["metrics_source"])]
_reexec(sys.executable, command)
