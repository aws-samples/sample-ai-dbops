#!/usr/bin/env bash
# 설치 콘솔 실행. 화면이 빌드되어 있지 않으면 먼저 빌드한다(Node 18+).
#   ./console/run.sh [--port 8800] [--open]
# AWS 자격 증명: 인스턴스 역할 또는 AWS_PROFILE. 리전: AWS_REGION(설치 마법사에서 바꿀 수 있음)
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if ! aws sts get-caller-identity >/dev/null 2>&1; then
  echo "AWS 자격 증명이 없거나 만료됐습니다. 인스턴스 역할 또는 AWS_PROFILE을 확인하세요." >&2
  exit 1
fi
if [ ! -f "$HERE/web/dist/index.html" ]; then
  command -v npm >/dev/null || { echo "화면 빌드에 Node.js 18+가 필요합니다" >&2; exit 1; }
  (cd "$HERE/web" && npm ci --no-audit --no-fund && npm run build)
fi
PY="${PYTHON:-python3}"
"$PY" -c 'import boto3, yaml' 2>/dev/null || { echo "python3에 boto3, PyYAML이 필요합니다 (pip install boto3 pyyaml)" >&2; exit 1; }
exec "$PY" "$HERE/server.py" "$@"
