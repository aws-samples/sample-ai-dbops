#!/usr/bin/env bash
# =============================================================================
# run-sqlserver-oracle-metric-tests.sh — SQL Server/Oracle 커스텀 메트릭 확장
# (GAP-EXPANSION) 오프라인 검증 래퍼. AWS·kubectl·DB 접속 없이 소스만 검사한다.
#
# 실행: scripts/tests/run-sqlserver-oracle-metric-tests.sh
# 종료코드 0 = 전원 통과.
# =============================================================================
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
PY="${PYTHON:-python3}"
printf '=== SQL Server / Oracle custom-metrics 오프라인 검증 ===\n'
"$PY" "$HERE/validate_ss_oracle_metrics.py"
rc=$?
if [ "$rc" -eq 0 ]; then
    printf '\n[OK] 전부 통과 (정적/오프라인 검증 — 실제 DB·AWS 미접속)\n'
else
    printf '\n[NG] 실패 항목 존재 (종료코드 %s)\n' "$rc"
fi
exit "$rc"
