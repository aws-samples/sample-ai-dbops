#!/bin/bash
# Remove installer AI resources. Preserve external Runtime, execution role and S3 data.
# Missing resources are idempotent; permissions and other AWS failures stop cleanup.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SCRIPT_DIR}/trigger-cleanup-guard.sh"
source "${SCRIPT_DIR}/daily-cleanup-guard.sh"

REGION="${2:-${AWS_REGION:-$(aws configure get region 2>/dev/null || true)}}"
if [ -z "${REGION}" ]; then
    echo "ERROR: 리전을 인자로 전달하거나 AWS_REGION을 설정하세요." >&2
    exit 1
fi
exec python3 "${SCRIPT_DIR}/cleanup_resources.py" --region "${REGION}"
