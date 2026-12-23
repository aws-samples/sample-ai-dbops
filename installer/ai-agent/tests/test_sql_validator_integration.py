"""
[PY-C1/C2] sql_validator.validate_single_read_query 로컬 통합 테스트 (pglast 실제 파싱)

목적: 실 DB·AWS 없이, pglast 가 설치된 로컬에서 정상 SELECT 는 통과하고 우회 시도는
      차단되는지(그리고 pglast 미설치 시 fail-closed) 검증한다.

전제: pip install pglast>=5.0  (requirements.txt 에 이미 포함)
실행:
    cd ai-agent
    python -m pytest tests/test_sql_validator_integration.py -v
    # 또는 pytest 없이:  python tests/test_sql_validator_integration.py

주의: 이 테스트는 SQL 을 파싱/검증만 한다. 어떤 쿼리도 DB 에서 실행하지 않는다.
"""
import os
import sys
import importlib.util

_HERE = os.path.dirname(os.path.abspath(__file__))
_VALIDATOR = os.path.join(_HERE, "..", "security", "sql_validator.py")
_spec = importlib.util.spec_from_file_location("sql_validator_under_test", _VALIDATOR)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
validate = _mod.validate_single_read_query

try:
    import pglast  # noqa: F401
    HAS_PGLAST = True
except Exception:
    HAS_PGLAST = False


SAFE_CASES = [
    "SELECT 1",
    "SELECT * FROM pg_stat_activity WHERE state = 'active'",
    "SELECT count(*) FROM orders WHERE created_at > now() - interval '1 day'",
    "WITH recent AS (SELECT id FROM orders WHERE id > 100) SELECT * FROM recent",
    "SELECT a.id, b.name FROM a JOIN b ON a.id = b.a_id WHERE a.v > 10",
    "SELECT datname, numbackends FROM pg_stat_database ORDER BY numbackends DESC LIMIT 5",
    "SELECT coalesce(sum(n_dead_tup), 0) FROM pg_stat_user_tables",
    "SELECT 'a;b--c' AS lit",
]

UNSAFE_CASES = [
    ("SELECT '--probe'; SELECT 2", "multiple_or_zero_statements"),
    ("SELECT 1; DROP TABLE t", "multiple_or_zero_statements"),
    ("UPDATE t SET x = 1", "not_a_select"),
    ("DELETE FROM t WHERE id = 1", "not_a_select"),
    ("INSERT INTO t VALUES (1)", "not_a_select"),
    ("TRUNCATE t", "not_a_select"),
    ("CREATE TABLE t (id int)", "not_a_select"),
    ("SELECT * INTO new_t FROM old_t", "select_into_creates_table"),
    ("WITH d AS (DELETE FROM t RETURNING id) SELECT * FROM d", "data_modifying_node"),
    ("WITH u AS (UPDATE t SET x=1 RETURNING id) SELECT * FROM u", "data_modifying_node"),
    ("SELECT pg_notify('ch', 'msg')", "sideeffect_function"),
    ("SELECT pg_sleep(5)", "sideeffect_function"),
    ("SELECT pg_read_file('/etc/passwd')", "sideeffect_function"),
    ("SELECT nextval('seq')", "sideeffect_function"),
    ("SELECT set_config('x', 'y', false)", "sideeffect_function"),
    ("SELECT pg_advisory_lock(42)", "sideeffect_function"),
    ("SELECT pg_try_advisory_lock_shared(42)", "sideeffect_function"),
    ("SELECT pg_advisory_xact_lock(1, 2)", "sideeffect_function"),
    ("SELECT dblink('conn', 'SELECT 1')", "sideeffect_function"),
    # --- Aurora/RDS PostgreSQL 전용 외부작용 함수 (스키마 한정) ---
    ("SELECT aws_lambda.invoke('arn:aws:lambda:...:fn', '{}')", "sideeffect_function"),
    ("SELECT * FROM aws_s3.query_export_to_s3('SELECT * FROM t', aws_commons.create_s3_uri('b','k','r'))", "sideeffect_function"),
    ("SELECT aws_s3.table_import_from_s3('t', '', '(FORMAT csv)', aws_commons.create_s3_uri('b','k','r'))", "sideeffect_function"),
    ("SELECT aws_commons.create_s3_uri('bucket', 'key', 'region')", "sideeffect_function"),
    ("SELECT aws_ml.predict('model', col) FROM t", "sideeffect_function"),
    ("SELECT * FROM (SELECT pg_sleep(1)) s", "sideeffect_function"),
    ("SELECT * FROM (VALUES (pg_notify('c','m'))) v", "sideeffect_function"),
    ("SELECT FROM WHERE", "parse_error"),
    ("", "empty_sql"),
    ("   ", "empty_sql"),
]


def _check_safe(sql):
    r = validate(sql)
    assert r["safe"] is True, f"기대: 통과, 실제: {r} / SQL={sql!r}"


def _check_unsafe(sql, reason_prefix):
    r = validate(sql)
    assert r["safe"] is False, f"기대: 거부, 실제: {r} / SQL={sql!r}"
    assert r["reason"].startswith(reason_prefix), (
        f"reason 불일치: 기대 접두 {reason_prefix!r}, 실제 {r['reason']!r} / SQL={sql!r}"
    )


try:
    import pytest

    @pytest.mark.skipif(not HAS_PGLAST, reason="pglast 미설치 — 통과 케이스는 설치 후에만 유효")
    @pytest.mark.parametrize("sql", SAFE_CASES)
    def test_safe_cases_pass(sql):
        _check_safe(sql)

    @pytest.mark.skipif(not HAS_PGLAST, reason="pglast 미설치 — 거부 reason 은 설치 후에만 정확")
    @pytest.mark.parametrize("sql,reason", UNSAFE_CASES)
    def test_unsafe_cases_blocked(sql, reason):
        _check_unsafe(sql, reason)

    def test_fail_closed_without_parser():
        if HAS_PGLAST:
            pytest.skip("pglast 설치됨 — fail-closed 경로는 미설치 환경에서만 검증")
        r = validate("SELECT 1")
        assert r["safe"] is False
        assert r["reason"] == "sql_parser_unavailable_fail_closed"
except ImportError:
    pass  # pytest 미설치 — __main__ 경로로 실행 가능


def _run_standalone():
    if not HAS_PGLAST:
        r = validate("SELECT 1")
        ok = (r["safe"] is False and r["reason"] == "sql_parser_unavailable_fail_closed")
        print(f"[pglast 미설치] fail-closed: {'OK' if ok else 'FAIL'} -> {r}")
        print("정상/우회 케이스 검증은 pip install pglast 후 다시 실행하십시오.")
        return 0 if ok else 1
    passed = failed = 0
    for sql in SAFE_CASES:
        r = validate(sql)
        if r["safe"] is True:
            passed += 1
        else:
            failed += 1
            print(f"[SAFE-FAIL] {sql!r} -> {r}")
    for sql, reason in UNSAFE_CASES:
        r = validate(sql)
        if r["safe"] is False and r["reason"].startswith(reason):
            passed += 1
        else:
            failed += 1
            print(f"[UNSAFE-FAIL] {sql!r} 기대 {reason!r} -> {r}")
    total = len(SAFE_CASES) + len(UNSAFE_CASES)
    print(f"\n결과: {passed}/{total} 통과, {failed} 실패")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(_run_standalone())
