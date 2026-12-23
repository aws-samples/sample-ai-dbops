#!/usr/bin/env bash
# Valkey/Redis 수집기·선언형 Lua의 오프라인/mock 검증이며 실환경 검증이 아니다.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
PYTHON="${PYTHON:-python3}"
export PYTHONDONTWRITEBYTECODE=1 DBOPS_REQUIRE_LUA=1 DBOPS_TEST_LUA51=1
unset DBOPS_PRODUCT_ROOT

"$PYTHON" -c 'from lupa import lua51; import yaml; assert lua51.LuaRuntime().lua_version == (5, 1)' || {
    echo "FAIL: PyYAML 및 lupa.lua51이 설치된 PYTHON이 필요합니다."
    exit 2
}
shopt -s nullglob
missingness=("$HERE"/test_redis_lua_missingness*.py)
registry=("$HERE"/test_redis_lua_registry*.py)
if [ "${#missingness[@]}" -ne 2 ] || [ "${#registry[@]}" -ne 2 ]; then
    echo "FAIL: missingness 2개 및 registry/exec 2개 시험 파일이 모두 필요합니다."
    exit 1
fi

echo "### [1/4] 상시 Lua 수집기 (Lua 5.1)"
"$PYTHON" "$HERE/test_redis_lua_metrics.py"
rc_lua=$?
echo "### [2/4] 기본 제외(D) 외부 진단 수집기 (mock 트랜스포트)"
"$PYTHON" "$HERE/test_valkey_external_diag.py"
rc_diag=$?
echo "### [3/4] 결측/실측0 회귀 (phase1 + phase2)"
"$PYTHON" -m unittest discover -s "$HERE" -p 'test_redis_lua_missingness*.py' -v
rc_missingness=$?
echo "### [4/4] 선언형 registry + Lua 5.1 실행"
"$PYTHON" -m unittest discover -s "$HERE" -p 'test_redis_lua_registry*.py' -v
rc_registry=$?

if [ "$rc_lua" -eq 0 ] && [ "$rc_diag" -eq 0 ] && [ "$rc_missingness" -eq 0 ] && [ "$rc_registry" -eq 0 ]; then
    echo "== 종합: 전원 통과 (Lua/진단/missingness/registry rc=0) — 실 Redis/AWS 미접속"
    exit 0
fi
echo "== 종합: 실패 (Lua=$rc_lua, 진단=$rc_diag, missingness=$rc_missingness, registry=$rc_registry)"
exit 1
