"""PostgreSQL 의 모든 데이터베이스를 보는 조사 흐름.

  - 지표 점검이 비정상이면 가리키는 대상(어느 데이터베이스의 어느 테이블)을 결과에 싣는다 (healthcheck subject)
  - 죽은 행 점검은 테이블을 datname 까지 묶는다, 버퍼 캐시 점검은 데이터베이스마다 본다 (checks)
  - 조치 실행기는 승인된 단계의 database 인자가 가리키는 데이터베이스로 접속한다 (test_run_fixes.py 의 executor 시험)

실행: cd ai-agent/workflow && python -m pytest -q tests/test_pg_databases.py
"""
import sys
from pathlib import Path

import pytest

WF = Path(__file__).resolve().parents[1]
FIXTURES = WF / "tests" / "fixtures_app"
sys.path[:0] = [str(WF / "src"), str(WF), str(FIXTURES)]

import app_testkit as kit  # noqa: E402

kit.set_test_env()

import checks  # noqa: E402
import healthcheck  # noqa: E402

PG = {c["id"]: c for c in checks.PG}
CTX = {"engine": "postgresql", "grade": "gold", "kind": "aurora_cluster", "role": "writer",
       "L": 'db_instance="example-postgresql-writer"', "C": "example-postgresql-cluster", "W": "w", "DBI": "", "CACHE": "none",
       "C_PREFIX": "example-postgresql", "window": {}}


def series(value, **labels):
    return {"result": [{"metric": labels, "value": [0, str(value)]}]}


@pytest.fixture
def prometheus(monkeypatch):
    """query_prometheus 대역: 식에 든 글자로 답을 고른다. → (부른 식 목록, 답을 정하는 dict)"""
    asked, answers = [], {"value": 0.9, "subject": series(0.9, datname="appdb", schemaname="app", relname="events")}

    def call_tool(name, args):
        assert name == "query_prometheus"
        expr = args["promql"]
        asked.append(expr)
        if expr.startswith(("topk(1, ", "bottomk(1, ")):
            if isinstance(answers["subject"], Exception):
                raise answers["subject"]
            return answers["subject"]
        return series(answers["value"])

    monkeypatch.setattr(healthcheck, "call_tool", call_tool)
    monkeypatch.setattr(healthcheck, "s3_put_json", lambda key, body: f"s3://example/{key}")
    monkeypatch.setattr(healthcheck, "load_grade_thresholds", lambda: {})
    return asked, answers


def run(check_id):
    return healthcheck.run_check({"incident_id": "INC-1", "check_id": check_id, "ctx": dict(CTX)})


def test_an_abnormal_dead_row_check_names_the_database_and_the_table(prometheus):
    asked, _ = prometheus
    out = run("HC-PG-DEADTUP")
    assert out["status"] == "ABNORMAL" and out["value"] == 0.9
    assert out["subject"] == {"datname": "appdb", "schemaname": "app", "relname": "events"}
    assert out["note"].startswith("appdb.app.events: ") and "임계 >= 0.2" in out["note"]
    subject = [e for e in asked if e.startswith("topk(1, ")]
    assert len(subject) == 1 and 'db_instance="example-postgresql-writer"' in subject[0] and "by (datname, schemaname, relname)" in subject[0]


def test_a_normal_check_asks_nothing_more_and_names_nothing(prometheus):
    asked, answers = prometheus
    answers["value"] = 0.01
    out = run("HC-PG-DEADTUP")
    assert out["status"] == "OK" and "subject" not in out and not [e for e in asked if e.startswith("topk(")]


def test_the_judgement_stands_when_the_subject_cannot_be_read(prometheus):
    _, answers = prometheus
    for broken in (RuntimeError("amp down"), {"result": []}, {"error": "bad query"}, series(0.9)):
        answers["subject"] = broken
        out = run("HC-PG-DEADTUP")
        assert out["status"] == "ABNORMAL" and "subject" not in out and out["note"] == "임계 >= 0.2", broken


def test_the_cache_hit_check_looks_at_every_database_and_names_the_lowest(prometheus):
    asked, answers = prometheus
    answers.update(value=0.5, subject=series(0.5, datname="salesdb"))
    out = run("HC-PG-CACHE")
    assert out["status"] == "ABNORMAL" and out["subject"] == {"datname": "salesdb"} and out["note"].startswith("salesdb: ")
    assert out["title"] == "buffer cache hit ratio 최근 5분 (데이터베이스별 최솟값)"
    assert 'datname!~"|template[01]|rdsadmin"' in asked[0] and 'datname="postgres"' not in asked[0]


def test_only_the_two_database_aware_checks_have_a_subject():
    with_subject = sorted(c["id"] for engine in ("postgresql", "mysql", "sqlserver", "valkey") for c in checks.CHECKS[engine] if "subject" in c)
    assert with_subject == ["HC-PG-CACHE", "HC-PG-DEADTUP"]
    for check in (PG["HC-PG-CACHE"], PG["HC-PG-DEADTUP"]):
        expr, names = check["subject"]
        assert "{L}" in expr and all(name in expr for name in names)
        assert healthcheck.render(expr, CTX).count('db_instance="example-postgresql-writer"') >= 3


def test_dead_rows_are_grouped_by_database_so_that_same_named_tables_do_not_merge():
    expr = healthcheck.render(PG["HC-PG-DEADTUP"]["expr"], CTX)
    assert "by (schemaname, relname)" not in expr and expr.count("by (datname, schemaname, relname)") == 4
