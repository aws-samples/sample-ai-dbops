#!/usr/bin/env python3
"""EXTRA_ACTION_TARGETS · EXTRA_MASTER_SECRET_ARNS (환경 변수) → 기반 스택의 ExtraTargets 파라미터 (JSON 한 줄).

deploy.sh 가 부른다. 두 변수는 같은 순서의 목록이다.

  EXTRA_ACTION_TARGETS      <엔진>!<종류>!<식별자>!<주소>!<포트> 를 쉼표로 이은 목록 (엔진: postgresql | mysql)
  EXTRA_MASTER_SECRET_ARNS  그 DB 들의 마스터 시크릿 ARN 을 쉼표로 이은 목록

둘 다 비어 있으면 `[]` 를 낸다. 형식이 어긋나면 아무것도 내지 않고 종료 코드 2 로 끝낸다 (배포가 멈춘다).
표준 라이브러리만 쓴다.
"""
import json
import os
import re
import sys

ENGINES = ("postgresql", "mysql")
KINDS = ("aurora_cluster", "rds_instance")
ID_RE = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,62}", re.ASCII)
HOST_RE = re.compile(r"[a-z0-9][a-z0-9.-]{0,252}", re.ASCII)
ARN_RE = re.compile(r"arn:aws(?:-[a-z]{2,10}){0,2}:secretsmanager:[a-z0-9-]{1,32}:[0-9]{12}:secret:[A-Za-z0-9/_+=.@!-]{1,512}",
                    re.ASCII)
MAX_TARGETS = 8


def parse(targets: str, secrets: str) -> list[dict]:
    """두 목록 → [{"engine", "kind", "id", "host", "port", "master_secret_arn"}]. 어긋나면 ValueError."""
    items = [part for part in (targets or "").split(",") if part]
    arns = [part for part in (secrets or "").split(",") if part]
    if len(items) != len(arns):
        raise ValueError("EXTRA_ACTION_TARGETS 와 EXTRA_MASTER_SECRET_ARNS 의 항목 수가 다릅니다")
    if len(items) > MAX_TARGETS:
        raise ValueError(f"추가 대상은 {MAX_TARGETS}개까지입니다")
    out, seen = [], set()
    for item, arn in zip(items, arns):
        fields = item.split("!")
        if len(fields) != 5:
            raise ValueError("EXTRA_ACTION_TARGETS 의 항목은 <엔진>!<종류>!<식별자>!<주소>!<포트> 여야 합니다")
        engine, kind, target_id, host, port = fields
        if engine not in ENGINES or kind not in KINDS or not ID_RE.fullmatch(target_id) or not HOST_RE.fullmatch(host) \
                or not port.isascii() or not port.isdigit() or not 1 <= int(port) <= 65535 or not ARN_RE.fullmatch(arn):
            raise ValueError("EXTRA_ACTION_TARGETS 또는 EXTRA_MASTER_SECRET_ARNS 의 값이 올바르지 않습니다")
        if target_id in seen:
            raise ValueError("같은 DB 가 추가 대상에 두 번 들어 있습니다")
        seen.add(target_id)
        out.append({"engine": engine, "kind": kind, "id": target_id, "host": host, "port": int(port),
                    "master_secret_arn": arn})
    return out


def main() -> int:
    try:
        targets = parse(os.environ.get("EXTRA_ACTION_TARGETS", ""), os.environ.get("EXTRA_MASTER_SECRET_ARNS", ""))
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 2
    sys.stdout.write(json.dumps(targets, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
