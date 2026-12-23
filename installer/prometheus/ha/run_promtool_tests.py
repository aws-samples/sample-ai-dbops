#!/usr/bin/env python3
"""Offline PromQL verification of the dbha: HA layer.

Runs the official promtool binary over the generated rule files:
  1. `promtool check rules`  — syntax/structure of canonical + alias rules
  2. `promtool test rules`   — HA failover semantics unit tests
  3. generator --check       — rules/map on disk still match the spec
  4. generator --inventory   — every consumed raw leaf is covered by the spec

No Docker, no EKS, no AWS, no network. promtool is located via
$PROMTOOL, else the pinned offline copy under ~/.aki/tmp.
"""
from __future__ import annotations

import functools
import os
import subprocess
import sys


def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


HERE = os.path.dirname(os.path.abspath(__file__))
PROM_DIR = os.path.dirname(HERE)
REPO = os.path.dirname(PROM_DIR)

PINNED_PROMTOOL = os.path.join(
    os.path.expanduser("~"), ".aki", "tmp", "prometheus-ha-test-2.54.1", "promtool.exe"
)
RULE_FILES = ["recording-rules-ha-canonical.yaml", "recording-rules-ha-aliases.yaml",
               "recording-rules-correlation.yaml"]
TEST_FILES = ["ha_failover_test.yaml", "ha_correlation_crossjob_test.yaml"]


def promtool_path() -> str:
    override = os.environ.get("PROMTOOL")
    if override:
        return override
    for candidate in (PINNED_PROMTOOL, "promtool"):
        if candidate == "promtool" or os.path.isfile(candidate):
            return candidate
    return "promtool"


def run(label: str, argv: list[str], cwd: str) -> bool:
    print(f"\n=== {label}\n$ {' '.join(argv)}")
    # argv is built only by main(): promtool_path() or sys.executable plus fixed repo arguments.
    proc = _run(argv, cwd=cwd, capture_output=True, text=True)
    out = (proc.stdout or "") + (proc.stderr or "")
    print(out.rstrip() or "(no output)")
    print(f"--- exit {proc.returncode}")
    return proc.returncode == 0


def main() -> int:
    promtool = promtool_path()
    results: list[tuple[str, bool]] = []

    results.append((
        "promtool check rules",
        run("promtool check rules", [promtool, "check", "rules", *RULE_FILES], PROM_DIR),
    ))
    results.append((
        "promtool test rules",
        run("promtool test rules (HA failover semantics)",
            [promtool, "test", "rules", *TEST_FILES], os.path.join(HERE, "tests")),
    ))
    results.append((
        "generator --check",
        run("generator drift check",
            [sys.executable, os.path.join(HERE, "generate_ha_rules.py"),
             "--out-dir", PROM_DIR, "--check"], HERE),
    ))
    results.append((
        "generator --inventory",
        run("raw-leaf coverage inventory",
            [sys.executable, os.path.join(HERE, "generate_ha_rules.py"),
             "--inventory", REPO], HERE),
    ))

    print("\n================ SUMMARY ================")
    for label, ok in results:
        print(f"{'PASS' if ok else 'FAIL'}  {label}")
    failed = [label for label, ok in results if not ok]
    print(f"{len(results) - len(failed)}/{len(results)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
