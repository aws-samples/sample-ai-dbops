#!/usr/bin/env bash
# 로컬 인시던트 콘솔 실행 (127.0.0.1 전용). 출력되는 URL(토큰 포함)로 접속하세요.
set -euo pipefail
: "${AWS_PROFILE:?AWS_PROFILE 을 설정하세요}"
export AWS_REGION="${AWS_REGION:-us-east-1}"
export AWS_DEFAULT_PROFILE="$AWS_PROFILE"
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${PYTHON:-${DIR}/../gateway/.venv/bin/python}"
# 화면(Cloudscape) 빌드 결과가 없으면 먼저 빌드한다 (npm 패키지는 lock 파일 기준, 외부 CDN 없음)
if [[ ! -f "${DIR}/web/dist/index.html" ]]; then
  command -v npm >/dev/null || { echo "Node.js(npm) 가 필요합니다: 화면 빌드"; exit 1; }
  (cd "${DIR}/web" && npm ci --no-audit --no-fund && npm run build)
fi
exec "$PY" -u "${DIR}/server.py" "$@"
