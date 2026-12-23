#!/bin/bash
# Source before ANY cleanup mutation. Never automatically erase a daily journal or snapshot index.
# Mirrors setup/trigger-cleanup-guard.sh but keyed on the DAILY marker and the DAILY config.
# The two guards are independent: a disabled trigger does not authorise erasing daily state,
# and a disabled daily does not authorise erasing trigger state. Source both.
_daily_guard_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -f "${_daily_guard_dir}/.daily-deployed" ]; then
    echo "ERROR: DAILY deployment marker exists. Stop deployment/ai-daily, let any in-flight collection finish, archive the PVC journal (/state/daily.db) and the S3 snapshot prefix before decommissioning. See docs/ai-daily-deployment_ko.md. No cleanup performed." >&2
    exit 1
fi
if [ -f "${_daily_guard_dir}/../config/ai-daily.yaml" ]; then
    if ! python3 - "${_daily_guard_dir}/../config/ai-daily.yaml" <<'PYGUARD'
import sys, yaml
cfg = yaml.safe_load(open(sys.argv[1], encoding="utf-8"))
if not isinstance(cfg, dict) or cfg.get("enabled") is not False:
    raise SystemExit("ERROR: Daily enabled/config invalid. Manual decommission and state archive required before cleanup.")
PYGUARD
    then
        echo "ERROR: Cannot prove DAILY disabled; no cleanup performed." >&2
        exit 1
    fi
fi
unset _daily_guard_dir
