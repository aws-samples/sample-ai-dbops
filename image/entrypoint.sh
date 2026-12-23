#!/bin/sh
# 콘솔 기동 전 준비: repo 동기화, 진단 설정 반영, 관리자 계정 초기화.
# 실패는 전부 치명적이다(조용히 넘어가지 않는다). 비밀값은 어떤 경로로도 출력하지 않는다.
set -eu

STATE_DIR="${DBOPS_STATE_DIR:-/state}"
REPO_DIR="${STATE_DIR}/repo"
PRIVATE_DIR="${STATE_DIR}/private"
TLS_CERT="/tls/tls.crt"
TLS_KEY="/tls/tls.key"

for required in "${TLS_CERT}" "${TLS_KEY}"; do
    if [ ! -r "${required}" ]; then
        echo "ERROR: TLS 자료를 읽을 수 없습니다: ${required}" >&2
        echo "  조치: Secret dbops-console-tls 가 /tls 로 마운트되고 defaultMode 가 그룹 읽기(0440)인지 확인하세요." >&2
        echo "        콘솔은 비루프백 바인드에 TLS 를 요구합니다(기존 guard 유지)." >&2
        exit 1
    fi
done

mkdir -p "${PRIVATE_DIR}"

# 1) 이미지 소스 사본을 상태 볼륨의 repo 로 해시 기반 동기화(로컬 수정과 충돌하면 덮지 않고 실패)
python3 /app/bootstrap.py sync-repo --repo "${REPO_DIR}"

# 2) ConfigMap 의 diagnosis.json 을 상태 볼륨에 반영(no-clobber, 해시 기반)
python3 /app/bootstrap.py sync-config --state-dir "${STATE_DIR}" --config-dir /config

# 3) 관리자 계정이 없을 때만 init-user 실행(SQLite 를 직접 조회해 판정)
python3 /app/bootstrap.py init-admin --repo "${REPO_DIR}" --state-dir "${PRIVATE_DIR}"

# 4) 콘솔 기동. serve 인자는 bootstrap.py 가 '값 단위'로 조립한다(셸 문자열 전개 없음).
#    - 수동 AI 진단이 켜져 있으면 --diagnosis-config /state/diagnosis.json + --enable-live
#    - 실행 이력(리전+승인 테이블)이 지정되면 --execution-region/--approval-table/--journal-log-group
#    - --enable-live-writes 는 어떤 경우에도 붙이지 않는다(실 DB 변경은 별도 승인 영역)
#    초기 비밀번호 환경변수는 여기서 제거한다(serve 프로세스는 받지 않는다)
exec env -u DBOPS_CONSOLE_INIT_PASSWORD -u DBOPS_CONSOLE_INIT_USERNAME \
    python3 /app/bootstrap.py serve \
    --repo "${REPO_DIR}" \
    --private-dir "${PRIVATE_DIR}" \
    --state-dir "${STATE_DIR}" \
    --tls-cert "${TLS_CERT}" \
    --tls-key "${TLS_KEY}" \
    --host 0.0.0.0 \
    --port 8765 \
    --origin https://127.0.0.1:8765
