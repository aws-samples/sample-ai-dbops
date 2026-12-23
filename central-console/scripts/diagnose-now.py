#!/usr/bin/env python3
"""현재 DB 상태 수동 AI 진단 CLI — 콘솔 서버 없이 같은 백엔드를 그대로 쓴다.

사용:
  python3 scripts/diagnose-now.py --config <diagnosis-config.json> --status
  python3 scripts/diagnose-now.py --config <diagnosis-config.json> --list
  python3 scripts/diagnose-now.py --config <diagnosis-config.json> --target mysql-prod-1 \
      --question "지금 접속 수가 왜 늘었나요?"
  python3 scripts/diagnose-now.py --config <diagnosis-config.json> --target mysql-prod-1 --alerts

출력은 항상 JSON 1 건. 임의 PromQL 을 인자로 받지 않는다(질의는 고정 카탈로그뿐).
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dbops_console.diagnosis import (  # noqa: E402
    DiagnosisConfig,
    DiagnosisError,
    DiagnosisService,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="현재 DB 상태 수동 AI 진단(읽기 전용·보고 전용)")
    parser.add_argument("--config", required=True, help="진단 설정 JSON 경로(서버 측 파일)")
    parser.add_argument("--target", help="설정에 등록된 target id")
    parser.add_argument("--question", help="운영자 질문(모델 프롬프트에만 사용)")
    parser.add_argument("--list", action="store_true", help="등록된 target 목록")
    parser.add_argument("--status", action="store_true", help="설정/한계 요약")
    parser.add_argument("--alerts", action="store_true", help="해당 target 의 firing 알람")
    args = parser.parse_args(argv)

    try:
        service = DiagnosisService(DiagnosisConfig.from_file(args.config))
        if args.status:
            payload = service.status()
        elif args.list:
            payload = {"targets": service.targets()}
        elif args.alerts:
            if not args.target:
                parser.error("--alerts 에는 --target 이 필요합니다")
            payload = service.firing_alerts(args.target)
        else:
            if not args.target or not args.question:
                parser.error("--target 과 --question 이 모두 필요합니다")
            payload = service.diagnose(args.target, args.question)
    except DiagnosisError as exc:
        json.dump({"error": type(exc).__name__, "message": str(exc)},
                  sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
        return 2
    json.dump(payload, sys.stdout, ensure_ascii=False, indent=2, default=str)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
