"""
explain_query 의 'SET search_path TO <스키마>;' 접두 처리 (실 DB 없이 연결을 가짜로 바꿔 확인).

    cd ai-agent && gateway/.venv/bin/python -m pytest -q tests/test_explain_search_path.py
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
# Gateway Lambda 와 같은 strands 대역(@tool 데코레이터)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "gateway", "src"))
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

ddt = pytest.importorskip("tools.db_diagnostic_tools")
pytest.importorskip("pglast")

SQL = "SET search_path TO workshop_01; SELECT count(*) FROM big_events WHERE payload LIKE '%a%'"


class FakeCur:
    def __init__(self, log):
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, q):
        self.log.append(q.as_string(None) if hasattr(q, "as_string") and not isinstance(q, str) else q)

    def fetchone(self):
        return [[{"Plan": {"Node Type": "Seq Scan"}}]]


class FakeConn:
    def __init__(self, log):
        self.log = log

    def cursor(self):
        return FakeCur(self.log)

    def close(self):
        pass


@pytest.fixture
def run(monkeypatch):
    log = []
    monkeypatch.setattr(ddt, "_get_db_connection", lambda *a, **k: FakeConn(log))
    # Identifier.as_string 는 실제 연결이 필요하므로 따옴표 처리만 흉내 낸다
    monkeypatch.setattr(ddt.psycopg2.sql.Composed, "as_string", lambda self, ctx: "".join(
        f'"{p.string}"' if isinstance(p, ddt.psycopg2.sql.Identifier) else p.string for p in self._wrapped))
    fn = getattr(ddt.explain_query, "__wrapped__", None) or getattr(ddt.explain_query, "_tool_func", None) or ddt.explain_query
    return fn, log


def test_split_prefix():
    assert ddt.split_search_path(SQL) == ("SELECT count(*) FROM big_events WHERE payload LIKE '%a%'", "workshop_01")
    assert ddt.split_search_path('set search_path = "w2";select 1') == ("select 1", "w2")
    assert ddt.split_search_path("SELECT 1", "w3") == ("SELECT 1", "w3")
    # 명시한 schema 가 우선
    assert ddt.split_search_path(SQL, "other")[1] == "other"


def test_explain_with_prefix_sets_schema_then_explains(run):
    fn, log = run
    out = fn(sql=SQL)
    assert "error" not in out and out["schema"] == "workshop_01"
    assert log[0] == 'SET search_path TO "workshop_01"'
    assert log[1].startswith("EXPLAIN (FORMAT JSON") and "SET search_path" not in log[1]


@pytest.mark.parametrize("sql, schema", [
    ("SET search_path TO a; SELECT 1; SELECT 2", ""),                  # 접두 뒤가 여전히 다중 문장
    ("SET search_path TO a; DELETE FROM t", ""),                       # 접두 뒤가 쓰기
    ("SET search_path TO public, pg_temp; SELECT 1", ""),              # 여러 스키마는 접두로 인정하지 않음
    ("SELECT 1", "x; DROP TABLE t"),                                   # schema 인자 식별자 검증
])
def test_still_rejected(run, sql, schema):
    fn, log = run
    out = fn(sql=sql, schema=schema)
    assert "error" in out and log == []
