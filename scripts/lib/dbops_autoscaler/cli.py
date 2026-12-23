"""CLI. 단일 JSON 객체를 stdout 에 쓰고, 종료코드로 판정을 전달한다.

``validate`` 는 어떤 어댑터도 만들지 않는다 — 오프라인임이 구조로 보장된다.
``plan``/``apply``/``status`` 는 **검증 대상이 될 그 context** 에 kubectl 을 고정한 뒤 돈다.
"""
from __future__ import annotations

import argparse
import json
import sys

COMMANDS = ("validate", "plan", "apply", "status")


def parser():
    result = argparse.ArgumentParser(
        prog="dbops-autoscaler",
        description="Scale-out-only EKS Cluster Autoscaler runtime")
    sub = result.add_subparsers(dest="command")
    for command in COMMANDS:
        cmd = sub.add_parser(command)
        cmd.add_argument("--config", required=True, help="path to the rendered JSON config")
        cmd.add_argument("--json", action="store_true",
                         help="structured JSON output (also the default)")
        if command == "apply":
            cmd.add_argument("--approve", action="store_true",
                             help="required: perform the planned AWS and Kubernetes changes")
    return result


def _clients(config, runner, timeout):
    """kubectl 을 **현재 context 에 고정**해서 돌려준다. 그 context 가 곧 검증 대상이다."""
    from .runner import AwsClient, KubectlClient
    aws = AwsClient(region=config["region"], runner=runner, timeout=timeout)
    probe = KubectlClient(runner=runner, timeout=timeout)
    context = probe.current_context()["current_context"]
    kube = KubectlClient(runner=runner, timeout=timeout, context=context)
    return aws, kube


def main(argv=None, *, runner=None, timeout=60):
    if sys.version_info < (3, 7):
        print('{"decision":"blocked","reason":"python_unsupported","exit_code":6}', file=sys.stderr)
        return 6
    argv = list(sys.argv[1:] if argv is None else argv)
    from .errors import AutoscalerError, exit_code
    from . import config as config_module
    from . import controller
    try:
        options = parser().parse_args(argv)
        if not options.command:
            parser().print_help()
            return 2
        config = config_module.load(options.config)

        if options.command == "validate":
            output = controller.run_validate(config)
        elif options.command == "plan":
            if not config["enabled"]:
                output = controller.run_plan(config, aws=None, kube=None)
            else:
                aws, kube = _clients(config, runner, timeout)
                output = controller.run_plan(config, aws=aws, kube=kube)
        elif options.command == "apply":
            if not config["enabled"]:
                output = controller.run_apply(config, aws=None, kube=None,
                                              approve=bool(options.approve))
            elif not options.approve:
                output = controller.run_apply(config, aws=None, kube=None, approve=False)
            else:
                aws, kube = _clients(config, runner, timeout)
                output = controller.run_apply(config, aws=aws, kube=kube, approve=True)
        else:
            aws, kube = _clients(config, runner, timeout)
            output = controller.run_status(config, kube=kube, aws=aws)

        print(json.dumps(output, ensure_ascii=True, sort_keys=True))
        return int(output.get("exit_code", 6))
    except AutoscalerError as exc:
        body = exc.as_dict()
        body["command"] = (argv[0] if argv else "")
        body["decision"] = "blocked"
        print(json.dumps(body, ensure_ascii=True, sort_keys=True))
        return int(body["exit_code"])
    except SystemExit:
        raise
    except Exception as exc:
        # 어댑터가 뱉은 임의 출력은 로그에 안전하지 않다 — 타입만 싣는다.
        print(json.dumps({"command": (argv[0] if argv else ""), "decision": "blocked",
                          "reason": "unexpected_error", "error_type": type(exc).__name__,
                          "exit_code": exit_code("unexpected_error")},
                         ensure_ascii=True, sort_keys=True))
        return exit_code("unexpected_error")
