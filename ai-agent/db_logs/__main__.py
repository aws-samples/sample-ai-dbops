"""오프라인 설정 검증 CLI.

    python3 -m db_logs --validate [--config PATH] [--account ID --region REGION]

stdout 에 한 줄 JSON 을 쓰고, 유효하면 종료코드 0, 아니면 2(stderr 에 짧은 사유 — 키 이름과
허용 범위만, 설정 값은 포함하지 않는다). AWS 를 호출하지 않는다.
"""

import argparse
import json
import sys

from .config import ConfigError, load_config, log_group_resources


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m db_logs", add_help=True)
    parser.add_argument("--validate", action="store_true",
                        help="설정을 해석·검증하고 요약을 한 줄 JSON 으로 출력한다")
    parser.add_argument("--config", default=None, help="설정 파일 경로(권위 경로)")
    parser.add_argument("--account", default=None, help="log_group_resources 산출용 계정 ID")
    parser.add_argument("--region", default=None, help="log_group_resources 산출용 리전")
    args = parser.parse_args(argv)

    if not args.validate:
        parser.print_usage(sys.stderr)
        print("--validate is required", file=sys.stderr)
        return 2

    try:
        config = load_config(args.config)
        summary = {
            "valid": True,
            "enabled": bool(config["enabled"]),
            "targets": len(config["servers"]),
            "log_groups": sum(len(s["log_groups"]) for s in config["servers"])
            + sum(1 for s in config["servers"] if s.get("cloudtrail_log_group")),
            "config_source": config.get("config_source"),
            "config_origin": config.get("config_origin"),
            "limits": config["limits"],
            "sdk": config["sdk"],
            "excerpt_mode": config["output"]["excerpt_mode"],
        }
        if args.account and args.region:
            summary["resources"] = log_group_resources(config, args.account, args.region)
    except ConfigError as exc:
        print(json.dumps({"valid": False, "reason": str(exc)}, ensure_ascii=False))
        print(f"invalid db_logs config: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
