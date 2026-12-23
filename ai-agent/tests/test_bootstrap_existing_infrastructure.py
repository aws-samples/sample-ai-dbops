"""Credentials and account isolation when adding the agent to existing databases."""
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

# 가짜 마스터 비밀번호(테스트 픽스처)와 시크릿 ARN 환경변수 — 실제 자격증명이 아니다.
FAKE_PG_MASTER_PW = "pg-private"
FAKE_MY_MASTER_PW = "my-private"
FAKE_MS_MASTER_PW = "ms-private"
MYSQL_AGENT_ARN_ENV = dict([("MYSQL_READONLY_SECRET_ARN", "ro"), ("MYSQL_ACTION_SECRET_ARN", "ac")])


@pytest.fixture
def bootstrap():
    path = Path(__file__).resolve().parents[1] / "bootstrap/src/bootstrap.py"
    spec = importlib.util.spec_from_file_location("bootstrap_test", path)
    module = importlib.util.module_from_spec(spec)
    with patch("boto3.client"):
        spec.loader.exec_module(module)
    return module


def test_engine_secret_uses_its_own_username_and_password(bootstrap):
    values = {
        "pg-master": {"username": "postgres", "password": FAKE_PG_MASTER_PW},
        "my-master": {"username": "admin", "password": FAKE_MY_MASTER_PW},
        "ms-master": {"username": "sqladmin", "password": FAKE_MS_MASTER_PW},
    }
    bootstrap._sm.get_secret_value.side_effect = lambda SecretId: {"SecretString": json.dumps(values[SecretId])}
    with patch.dict(os.environ, dict([("MASTER_SECRET_ID", "unused"), ("MASTER_USERNAME", "fallback"),
                                      ("PG_MASTER_SECRET_ID", "pg-master"), ("MYSQL_MASTER_SECRET_ID", "my-master"),
                                      ("MSSQL_MASTER_SECRET_ID", "ms-master")])):
        assert bootstrap._master_credentials("PG") == ("postgres", "pg-private")
        assert bootstrap._master_credentials("MYSQL") == ("admin", "my-private")
        assert bootstrap._master_credentials("MSSQL") == ("sqladmin", "ms-private")
    assert bootstrap._redact("pg-private/my-private/ms-private") == "****/****/****"


def test_shared_plaintext_secret_remains_supported(bootstrap):
    bootstrap._sm.get_secret_value.return_value = {"SecretString": "legacy-private"}
    with patch.dict(os.environ, dict([("MASTER_SECRET_ID", "shared"), ("MASTER_USERNAME", "dbadmin"),
                                      ("PG_MASTER_SECRET_ID", "")])):
        assert bootstrap._master_credentials("PG") == ("dbadmin", "legacy-private")
    bootstrap._sm.get_secret_value.assert_called_once_with(SecretId="shared")


def agent_secret(user):
    return {"username": user, "password": "A" * 32, "host": "private-db", "port": 3306}


def test_sql_identifier_is_validated_before_use(bootstrap):
    bootstrap._sm.get_secret_value.return_value = {
        "SecretString": json.dumps(agent_secret("unsafe';DROP USER admin;--"))
    }
    with pytest.raises(ValueError, match="username"):
        bootstrap._secret("owned-agent-secret")


def test_mysql_creates_only_installation_specific_users(bootstrap):
    cur = MagicMock()
    cur.fetchone.return_value = None
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    mysql = SimpleNamespace(connect=MagicMock(return_value=conn))
    secrets = [agent_secret("dbops_unified_readonly"), agent_secret("dbops_unified_action")]
    with patch.dict("sys.modules", {"pymysql": mysql}), patch.object(bootstrap, "_secret", side_effect=secrets), \
         patch.dict(os.environ, MYSQL_AGENT_ARN_ENV):
        result = bootstrap._bootstrap_mysql("admin", "master-private")
    assert result["users"] == ["dbops_unified_readonly", "dbops_unified_action"]
    statements = [str(call.args[0]) for call in cur.execute.call_args_list]
    assert sum(statement.startswith("CREATE USER") for statement in statements) == 2
    assert all("dbagent_" not in statement for statement in statements)
    assert all("IDENTIFIED BY" not in statement for statement in statements if statement.startswith("ALTER USER"))


def test_mysql_existing_other_installation_is_not_rotated(bootstrap):
    cur = MagicMock()
    cur.fetchone.return_value = (1,)
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    mysql = SimpleNamespace(connect=MagicMock(side_effect=[conn, RuntimeError("authentication failed")]))
    secrets = [agent_secret("dbops_unified_readonly"), agent_secret("dbops_unified_action")]
    with patch.dict("sys.modules", {"pymysql": mysql}), patch.object(bootstrap, "_secret", side_effect=secrets), \
         patch.dict(os.environ, MYSQL_AGENT_ARN_ENV):
        with pytest.raises(RuntimeError, match="no password changed"):
            bootstrap._bootstrap_mysql("admin", "master-private")
    assert all(str(call.args[0]).startswith("SELECT") for call in cur.execute.call_args_list)
