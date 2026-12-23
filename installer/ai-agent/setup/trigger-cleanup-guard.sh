#!/bin/bash
# Source before ANY cleanup mutation. Never automatically erase a trigger journal.
_guard_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -f "${_guard_dir}/.trigger-deployed" ]; then
    echo "ERROR: Tier 1 deployment marker exists. Stop trigger, reconcile in-flight runs, archive the SQLite journal and AMP evidence before decommissioning. See docs/ai-trigger-policy_ko.md. No cleanup performed." >&2
    exit 1
fi
if [ -f "${_guard_dir}/../config/ai-trigger-rules.yaml" ]; then
    if ! python3 - "${_guard_dir}/../config/ai-trigger-rules.yaml" <<'PYGUARD'
import sys, yaml
cfg = yaml.safe_load(open(sys.argv[1], encoding="utf-8"))
if not isinstance(cfg, dict) or cfg.get("enabled") is not False:
    raise SystemExit("ERROR: Trigger enabled/config invalid. Manual decommission and state archive required before cleanup.")
PYGUARD
    then
        echo "ERROR: Cannot prove Tier 1 disabled; no cleanup performed." >&2
        exit 1
    fi
fi
unset _guard_dir
