"""AWS DB deletion retirement CLI. Report-only unless --apply and explicitly enabled."""
from __future__ import annotations
import argparse
import json
import sys

from . import api
from .errors import RetirementError, exit_code


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    sub = result.add_subparsers(dest="command")
    for command in ("candidates", "plan", "retire", "sweep", "verify", "gate", "reactivate", "adopt"):
        cmd = sub.add_parser(command)
        cmd.add_argument("--json", action="store_true", help="structured JSON (also the default)")
        if command not in ("sweep", "candidates"):
            cmd.add_argument("--deployment", required=True)
        if command in ("retire", "sweep", "reactivate", "adopt"):
            cmd.add_argument("--apply", action="store_true", help="request changes; enable flag and shared lease still required")
        if command in ("retire", "sweep", "reactivate", "plan", "candidates"):
            cmd.add_argument("--reason", default="")
        if command == "adopt":
            cmd.add_argument("--account-id", required=True)
            cmd.add_argument("--region", required=True)
            cmd.add_argument("--db-identity", required=True)
            cmd.add_argument("--engine", required=True)
            cmd.add_argument("--resource-kind", required=True, choices=("rds_cluster", "rds_instance", "elasticache_replication_group", "elasticache_cluster", "dynamodb_table"))
            cmd.add_argument("--operator", required=True)
    sub.add_parser("discovery-apply", help="internal guarded discovery manifest apply; takes --deployment and stdin")
    return result


def main(argv=None):
    if sys.version_info < (3, 7):
        print('{"decision":"blocked","reason":"python_unsupported","exit_code":6}', file=sys.stderr)
        return 6
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        if argv and argv[0] == "discovery-apply":
            from .discovery_apply import main as apply_main
            return apply_main(argv[1:])
        options = parser().parse_args(argv)
        if not options.command:
            parser().print_help()
            return 2
        values = vars(options)
        command = values.pop("command")
        values.pop("json", None)
        # module-level `api` import (not a function-local `from .api import run`) so a
        # test's `patch.object(api, "run", ...)` is always visible here even if another
        # test file's fixture purges/re-imports dbops_retirement.api in sys.modules mid-session
        # (see scripts/lib/dbops_manual/engines.py fix for the same bug class).
        output = api.run(command, **values)
        print(json.dumps(output, ensure_ascii=True, sort_keys=True))
        return int(output.get("exit_code", 6))
    except RetirementError as exc:
        output = {"decision":"blocked", "reason":exc.code, "detail":exc.detail, "exit_code":exit_code(exc.code)}
        print(json.dumps(output, ensure_ascii=True, sort_keys=True))
        return output["exit_code"]
    except Exception as exc:
        # Neither arbitrary adapter output nor a rendered Secret is safe for logs.
        print(json.dumps({"decision":"blocked", "reason":"unexpected_error", "error_type":type(exc).__name__, "exit_code":6}))
        return 6
