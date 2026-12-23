#!/usr/bin/env bash
# AI DBOps 콘솔 실행 (어느 디렉터리에서든). 브라우저가 자동으로 열린다.
#   AWS_PROFILE=<프로파일> ./console.sh                # us-east-1
#   DBOPS_PROFILE=<프로파일> ./console.sh              # AWS_PROFILE 대신 지정
set -euo pipefail
PROFILE="${DBOPS_PROFILE:-${AWS_PROFILE:-}}"
[[ -n "$PROFILE" ]] || { echo "AWS_PROFILE 또는 DBOPS_PROFILE 을 지정하세요"; exit 1; }
export AWS_PROFILE="$PROFILE" AWS_DEFAULT_PROFILE="$PROFILE"
export AWS_REGION="${AWS_REGION:-us-east-1}"
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# 자격 증명이 만료됐으면 먼저 알려 준다
if ! aws sts get-caller-identity >/dev/null 2>&1; then
  echo "AWS 자격 증명이 없거나 만료됐습니다 (profile=${AWS_PROFILE}). 자격 증명을 갱신한 뒤 다시 실행하세요."
  exit 1
fi
exec "${DIR}/console/run.sh" --open "$@"
