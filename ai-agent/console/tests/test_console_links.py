"""
조사 상세의 AWS 콘솔 바로가기(server.console_links) 오프라인 시험.

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q tests
"""

import sys
from pathlib import Path
from urllib.parse import unquote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server  # noqa: E402

META = {"started_at": "2026-11-08T01:52:36Z", "finished_at": "2026-11-08T01:57:56Z",
        "execution_arn": "arn:aws:states:us-east-1:111122223333:execution:sm:run-1",
        "target": {"cluster_id": "idm-postgresql-cluster", "writer_instance": "idm-postgresql-1", "engine": "postgresql"}}


def _by_id(out):
    return {l["id"]: l for l in out["links"]}


def test_cluster_links_use_incident_window():
    out = server.console_links(META, "us-east-1")
    # 조사 시작 1시간 전 ~ 종료 10분 뒤
    assert out["window"] == {"start": "2026-11-08T00:52:36Z", "end": "2026-11-08T02:07:56Z"}
    links = _by_id(out)
    assert set(links) == {"rds", "metrics", "log-postgresql", "sfn"}
    assert "#database:id=idm-postgresql-1;is-cluster=false;tab=monitoring" in links["rds"]["href"]
    assert links["rds"]["time_in_url"] is False
    # 로그 그룹 /aws/rds/cluster/<id>/postgresql, 시간은 epoch ms
    log = links["log-postgresql"]["href"]
    assert "$252Faws$252Frds$252Fcluster$252Fidm-postgresql-cluster$252Fpostgresql" in log
    assert "start$3D1794099156000$26end$3D1794103676000" in log
    # 지표 그래프: writer 의 CPU·DBLoad·연결 수, 시각의 ':' 는 *3a 로 인코딩
    m = links["metrics"]["href"]
    assert m.count("DBInstanceIdentifier~'idm-postgresql-1") == 3
    assert "~start~'2026-11-08T00*3a52*3a36Z~end~'2026-11-08T02*3a07*3a56Z" in m
    assert links["sfn"]["href"].endswith("#/v2/executions/details/" + META["execution_arn"])


def test_mysql_has_error_and_slowquery_logs():
    meta = {**META, "target": {**META["target"], "engine": "mysql", "cluster_id": "idm-mysql-cluster"}}
    ids = set(_by_id(server.console_links(meta, "us-east-1")))
    assert {"log-error", "log-slowquery"} <= ids


def test_sqlserver_instance_log_scope():
    meta = {"started_at": META["started_at"],
            "target": {"instance_id": "idm-sqlserver", "writer_instance": "idm-sqlserver", "engine": "sqlserver"}}
    log = _by_id(server.console_links(meta, "us-east-1"))["log-error"]["href"]
    assert "instance$252Fidm-sqlserver$252Ferror" in log


def test_running_incident_uses_now_and_missing_start_gives_no_links():
    meta = {**META, "finished_at": None}
    out = server.console_links(meta, "us-east-1", now=1794099156.0 + 60)
    assert out["window"]["end"] == "2026-11-08T01:03:36Z"
    assert server.console_links({"target": META["target"]}, "us-east-1") == {"links": []}


def test_valkey_links():
    meta = {"started_at": META["started_at"], "target": {"replication_group_id": "idm-valkey", "engine": "valkey"}}
    links = _by_id(server.console_links(meta, "us-east-1"))
    assert set(links) == {"elasticache"}
    assert unquote(links["elasticache"]["href"]).endswith("#/valkey/idm-valkey")
