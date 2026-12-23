"""SQL Server 수집기가 서버의 모든 사용자 데이터베이스에서 데이터베이스 단위 지표를 낸다.

SQL Server 도 서버 하나에 데이터베이스가 여럿 있다. 인덱스 사용 · Query Store · 파일 크기 · 조각화 같은 지표는
데이터베이스 안의 뷰에서 나오는데, 수집 연결은 데이터베이스 하나(보통 master)에 붙어 있어 업무 데이터베이스의
값이 비어 있었다. 그리고 RDS 에서는 모니터링 로그인이 다른 데이터베이스에 들어갈 수조차 없었다
(CONNECT ANY DATABASE 를 줄 수 없다 — 2026-12-05 실습 환경의 RDS SQL Server 2019 에서 확인).

  - 계정 스크립트: 로그인을 사용자 데이터베이스마다 사용자로 등록한다. 나중에 만든 데이터베이스는 --databases-only
  - 수집 쿼리 여덟 개: 들어갈 수 있는 사용자 데이터베이스마다 원래 쿼리를 실행해 모은다 (database_name 라벨)
  - 누락 인덱스 쿼리: 서버 전체를 보는 DMV 라 현재 데이터베이스 조건만 푼다
  - 들어갈 수 없는 데이터베이스가 보이도록 sqlserver_std_database_access_accessible
  - 콘솔의 모니터링 계정 만들기: 같은 값으로 다시 실행하면 (비밀이 이미 있으면) 데이터베이스 등록만 다시 한다.
    전에는 "비밀이 이미 있습니다" 로 멈춰, 나중에 만든 데이터베이스를 콘솔에서 등록할 방법이 없었다 (2026-12-05 실습 환경)
"""
import contextlib
import io
import os
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import yaml
from botocore.exceptions import ClientError

INSTALLER = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(INSTALLER / "console" / "lib"))
import mkuser  # noqa: E402
PER_DATABASE = {
    "sqlserver/standard.yaml": ["sqlserver_std_index_usage", "sqlserver_std_query_store_status", "sqlserver_std_log_space_usage"],
    "sqlserver/deep.yaml": ["sqlserver_deep_unused_indexes", "sqlserver_deep_query_store_top_cpu", "sqlserver_deep_database_file_sizes",
                            "sqlserver_deep_index_fragmentation", "sqlserver_deep_plan_regressions"],
}

# 테스트용 가짜 값 (실제 자격 증명 아님)
FAKE_MONITOR_PW = "private-sentinel"
FAKE_ADMIN_PW = "admin-pw"
FAKE_NEW_MONITOR_PW = "new-pw"


def collector(relative):
    return yaml.safe_load((INSTALLER / "custom-metrics" / relative).read_text(encoding="utf-8"))


def query(doc, name):
    return next(q["query"] for q in doc["queries"] if q["query_name"] == name)


def metrics_of(doc, name):
    return [m for m in doc["metrics"] if m.get("query_ref") == name]


class EveryUserDatabase(unittest.TestCase):
    def test_eight_queries_run_the_original_select_inside_every_accessible_user_database(self):
        for relative, names in PER_DATABASE.items():
            doc = collector(relative)
            for name in names:
                sql = query(doc, name)
                self.assertIn("SET NOCOUNT ON;", sql, name)                      # 마지막 SELECT 만 결과로 나가게
                self.assertIn("DECLARE @q nvarchar(max) = N'", sql, name)
                self.assertRegex(sql, r"SELECT TOP 50 name FROM sys\.databases\s+WHERE database_id > 4 AND name <> N'rdsadmin' "
                                      r"AND state = 0 AND HAS_DBACCESS\(name\) = 1\s+ORDER BY name;", name)
                self.assertIn("SET @proc = QUOTENAME(@db) + N'.sys.sp_executesql';", sql, name)
                self.assertIn("BEGIN TRY INSERT INTO @r EXEC @proc @q; END TRY BEGIN CATCH END CATCH;", sql, name)
                self.assertIn("CLOSE dbs; DEALLOCATE dbs;", sql, name)

    def test_the_result_has_exactly_the_columns_the_metrics_read_and_says_which_database(self):
        for relative, names in PER_DATABASE.items():
            doc = collector(relative)
            for name in names:
                sql = query(doc, name)
                declared = [c.split()[0] for c in re.search(r"DECLARE @r TABLE \((.*)\);", sql).group(1).split(", ")]
                returned = re.search(r"\nSELECT ([a-z_, ]+) FROM @r;\s*$", sql).group(1).split(", ")
                self.assertEqual(declared, returned, name)
                self.assertEqual(declared[0], "database_name", name)
                rows = metrics_of(doc, name)
                self.assertTrue(rows, name)
                for metric in rows:
                    self.assertEqual(metric["key_labels"][0], "database_name", metric["metric_name"])
                    for column in [*metric["key_labels"], *metric["values"]]:
                        self.assertIn(column, declared, metric["metric_name"])
                self.assertEqual(sorted({c for m in rows for c in [*m["key_labels"], *m["values"]]}), sorted(declared), name)

    def test_the_inner_query_is_quoted_whole(self):
        """작은따옴표가 짝이 맞아야 한다: 안쪽 쿼리의 따옴표는 두 번 쓴다."""
        for relative, names in PER_DATABASE.items():
            doc = collector(relative)
            for name in names:
                inner = re.search(r"DECLARE @q nvarchar\(max\) = N'(.*?)';\nDECLARE dbs CURSOR", query(doc, name), re.S).group(1)
                self.assertEqual(len(re.findall(r"(?<!')'(?!')", inner)), 0, name)       # 홑따옴표 하나만 있는 곳이 없다
                self.assertRegex(inner, r"\bSELECT\b", name)
                self.assertNotIn("DECLARE", inner, name)

    def test_the_missing_index_query_no_longer_looks_at_the_current_database_only(self):
        sql = query(collector("sqlserver/deep.yaml"), "sqlserver_deep_missing_indexes")
        self.assertNotIn("DB_ID()", sql)
        self.assertIn("WHERE mid.database_id > 4 AND DB_NAME(mid.database_id) <> N'rdsadmin'", sql)

    def test_a_metric_shows_which_databases_the_login_cannot_enter(self):
        doc = collector("sqlserver/standard.yaml")
        sql = query(doc, "sqlserver_std_database_access")
        self.assertIn("HAS_DBACCESS(name)", sql)
        self.assertIn("WHERE database_id > 4 AND name <> N'rdsadmin' AND state = 0", sql)
        (metric,) = metrics_of(doc, "sqlserver_std_database_access")
        self.assertEqual((metric["metric_name"], metric["type"], metric["key_labels"], metric["values"]),
                         ("sqlserver_std_database_access_accessible", "gauge", ["database_name"], ["accessible"]))

    def test_every_metric_still_points_at_a_query(self):
        for relative in PER_DATABASE:
            doc = collector(relative)
            names = {q["query_name"] for q in doc["queries"]}
            self.assertEqual(len(names), len(doc["queries"]))
            for metric in doc["metrics"]:
                if metric.get("query_ref"):
                    self.assertIn(metric["query_ref"], names, metric["metric_name"])


class MonitoringLoginInEveryDatabase(unittest.TestCase):
    def setUp(self):
        text = (INSTALLER / "scripts" / "create-monitoring-user.sh").read_text(encoding="utf-8")
        start = text.index("create_sqlserver_user() {")
        self.body = text[start:text.index("\n}\n", start)]
        self.whole = text

    def test_the_login_is_registered_in_every_user_database(self):
        register = self.body[self.body.index("local REGISTER_SQL="):self.body.index("local SQL=")]
        self.assertIn("WHERE database_id > 4 AND name <> N'rdsadmin' AND state = 0 AND is_read_only = 0", register)
        self.assertIn("CREATE USER [${MONITOR_USER}] FOR LOGIN [${MONITOR_USER}];", register)
        self.assertIn("GRANT VIEW DATABASE STATE TO [${MONITOR_USER}];", register)
        self.assertIn("IF NOT EXISTS (SELECT 1 FROM sys.database_principals WHERE name = N''${MONITOR_USER}'')", register)   # 다시 실행해도 된다
        self.assertIn("PRINT N'데이터베이스 등록 실패: '", register)                # 한 데이터베이스의 실패가 나머지를 막지 않는다
        self.assertNotIn("PASSWORD", register)

    def test_connect_any_database_is_tried_but_its_refusal_does_not_stop_the_script(self):
        create = self.body[self.body.index("local SQL="):]
        self.assertRegex(create, r"BEGIN TRY\s+GRANT CONNECT ANY DATABASE TO \[\$\{MONITOR_USER\}\];")
        self.assertIn("RDS 에서는 정상", create)
        self.assertIn("\nGO\n${REGISTER_SQL}\n", create)                          # 로그인을 만든 배치 다음에 등록 배치

    def test_databases_only_reruns_the_registration_without_touching_the_login(self):
        self.assertIn("--databases-only) DATABASES_ONLY=true; shift ;;", self.whole)
        self.assertRegex(self.body, r'if \[\[ "\$DATABASES_ONLY" == true \]\]; then\s+SQL="\$REGISTER_SQL"\s+fi')
        register = self.body[self.body.index("local REGISTER_SQL="):self.body.index("local SQL=")]
        self.assertIn("--databases-only 없이 먼저 계정을 만드세요", register)        # 로그인이 없으면 만들지 않고 알린다
        self.assertNotIn("CREATE LOGIN", register)

    def test_an_sql_error_ends_the_script_with_a_failure(self):
        self.assertIn('sqlcmd -S "$HOST,$PORT" -U "$ADMIN_USER" -b', self.body)

    def test_what_rds_always_refuses_is_caught_so_that_it_does_not_count_as_a_failure(self):
        """RDS 의 마스터 사용자는 master 데이터베이스에 사용자를 만들 수 없고 CONNECT ANY DATABASE 도 줄 수 없다.
        오류가 나면 실패로 끝나게 한 뒤로는(-b) 이 둘을 잡지 않으면 RDS 에서 계정 만들기가 항상 실패한다 (2026-12-05 실습 환경)."""
        create = self.body[self.body.index("local SQL="):]
        self.assertRegex(create, r"USE master;\s+BEGIN TRY\s+IF NOT EXISTS \(SELECT \* FROM sys\.database_principals WHERE name = '\$\{MONITOR_USER\}'\)"
                                 r"\s+CREATE USER \[\$\{MONITOR_USER\}\] FOR LOGIN \[\$\{MONITOR_USER\}\];\s+END TRY\s+BEGIN CATCH")
        # 꼭 돼야 하는 것은 잡지 않는다: 실패하면 스크립트가 실패한다
        for needed in ("CREATE LOGIN [${MONITOR_USER}] WITH PASSWORD", "GRANT VIEW SERVER STATE TO [${MONITOR_USER}];",
                       "GRANT VIEW ANY DEFINITION TO [${MONITOR_USER}];"):
            at = create.index(needed)
            before = create[:at]
            self.assertEqual(before.count("BEGIN TRY"), before.count("END CATCH"), needed)


class MysqlLoginProbe(unittest.TestCase):
    def test_uses_bundled_client_and_never_leaks_monitor_password(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs))
            return Mock(returncode=0)

        with patch.object(mkuser.subprocess, "run", side_effect=fake_run), \
                patch.dict(os.environ, {"MONITOR_PASSWORD": FAKE_MONITOR_PW}):
            self.assertTrue(mkuser.login_ok("aurora-mysql", "mysql.invalid", "3306", "monitor"))
        argv, kwargs = calls[0]
        self.assertEqual(argv, ["dbops-mysql", "-h", "mysql.invalid", "-P", "3306", "-u", "monitor",
                                "--connect-timeout=10", "-e", "SELECT 1"])
        self.assertEqual(kwargs["env"]["MYSQL_PWD"], FAKE_MONITOR_PW)
        self.assertEqual(kwargs["stdin"], mkuser.subprocess.DEVNULL)
        self.assertNotIn(FAKE_MONITOR_PW, " ".join(argv))

    def test_failed_client_probe_never_verifies_login(self):
        with patch.object(mkuser.subprocess, "run", return_value=Mock(returncode=1)), \
                patch.dict(os.environ, {"MONITOR_PASSWORD": FAKE_MONITOR_PW}):
            self.assertFalse(mkuser.login_ok("aurora-mysql", "mysql.invalid", "3306", "monitor"))


class RegisteringAgainFromTheConsole(unittest.TestCase):
    """계정을 만든 뒤에 생긴 데이터베이스: 콘솔의 모니터링 계정 만들기를 같은 값으로 다시 실행한다 (lib/mkuser.py)."""

    HOST = "orders-mssql.abcdefghijkl.ap-northeast-2.rds.amazonaws.com"
    SM_NAME = "db-monitoring/orders-mssql/monitor"
    ARN = "arn:aws:secretsmanager:ap-northeast-2:111122223333:secret:db-monitoring/orders-mssql/monitor-AbCdEf"

    def run_main(self, engine, existing, script_exit=0):
        """→ (Secrets Manager 대역, 실행한 명령들, 로그인 확인 대역, 출력, 종료 사유 또는 None)"""
        sm = Mock()
        if existing:
            sm.describe_secret.return_value = {"ARN": self.ARN, "Name": self.SM_NAME}
        else:
            sm.describe_secret.side_effect = ClientError({"Error": {"Code": "ResourceNotFoundException"}}, "DescribeSecret")
        sm.create_secret.return_value = {"ARN": self.ARN}
        session = Mock()
        session.client.return_value = sm
        runs, login, out = [], Mock(return_value=True), io.StringIO()

        def fake_run(cmd, **_):
            runs.append(list(cmd))
            return Mock(returncode=script_exit)

        argv = [engine, self.HOST, "1433", "admin", "monitor", self.SM_NAME, "ap-northeast-2"]
        with patch.object(mkuser.boto3, "Session", return_value=session), patch.object(mkuser.subprocess, "run", side_effect=fake_run), \
                patch.object(mkuser.socket, "create_connection", return_value=Mock()), patch.object(mkuser, "login_ok", login), \
                patch.dict(os.environ, {"ADMIN_PASSWORD": FAKE_ADMIN_PW, "MONITOR_PASSWORD": FAKE_NEW_MONITOR_PW}), contextlib.redirect_stdout(out):
            try:
                mkuser.main(argv)
                stopped = None
            except SystemExit as stop:
                stopped = stop.code
        return sm, runs, login, out.getvalue(), stopped

    def test_sqlserver_with_an_existing_secret_registers_the_databases_again_and_changes_nothing_else(self):
        sm, runs, login, out, stopped = self.run_main("sqlserver", existing=True)
        self.assertIsNone(stopped)
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0][-1], "--databases-only")
        self.assertEqual(runs[0][2:], ["sqlserver", "-h", self.HOST, "-P", "1433", "-u", "admin", "-m", "monitor", "--databases-only"])
        # 로그인 · 암호 · 비밀은 건드리지 않는다: 새 암호로 로그인해 보지 않고 (암호를 바꾸지 않았다), 비밀을 만들거나 바꾸지 않는다
        login.assert_not_called()
        sm.create_secret.assert_not_called()
        sm.put_secret_value.assert_not_called()
        self.assertIn("다시 등록합니다", out)
        self.assertEqual(out.strip().splitlines()[-1], f"SECRET_ARN={self.ARN}")       # 있던 비밀의 ARN
        self.assertNotIn(FAKE_NEW_MONITOR_PW, out)
        self.assertNotIn(FAKE_ADMIN_PW, out)

    def test_sqlserver_without_a_secret_creates_the_account_as_before(self):
        sm, runs, login, out, stopped = self.run_main("sqlserver", existing=False)
        self.assertIsNone(stopped)
        self.assertEqual(len(runs), 1)
        self.assertNotIn("--databases-only", runs[0])
        login.assert_called_once()
        self.assertEqual(sm.create_secret.call_args.kwargs["SecretString"], FAKE_NEW_MONITOR_PW)
        self.assertEqual(sm.create_secret.call_args.kwargs["Name"], self.SM_NAME)

    def test_other_engines_still_stop_at_an_existing_secret(self):
        for engine in ("aurora-mysql", "aurora-postgresql"):
            sm, runs, login, out, stopped = self.run_main(engine, existing=True)
            self.assertIn("덮어쓰지 않습니다", str(stopped), engine)
            self.assertEqual(runs, [], engine)
            sm.create_secret.assert_not_called()

    def test_a_failed_registration_fails_the_job_and_says_what_to_check(self):
        sm, runs, login, out, stopped = self.run_main("sqlserver", existing=True, script_exit=1)
        self.assertIn("데이터베이스 등록 실패 (exit 1)", str(stopped))
        self.assertIn("다른 Secrets Manager 이름으로", str(stopped))
        self.assertNotIn("SECRET_ARN=", out)
        sm.create_secret.assert_not_called()

    def test_the_script_refuses_databases_only_when_the_login_does_not_exist(self):
        script = (INSTALLER / "scripts" / "create-monitoring-user.sh").read_text(encoding="utf-8")
        register = script[script.index("local REGISTER_SQL="):script.index("local SQL=$(cat <<EOSQL", script.index("local REGISTER_SQL="))]
        self.assertRegex(register, r"IF NOT EXISTS \(SELECT 1 FROM sys\.server_principals WHERE name = N'\$\{MONITOR_USER\}'\)\s+BEGIN\s+RAISERROR")
        self.assertIn("sqlcmd -S \"$HOST,$PORT\" -U \"$ADMIN_USER\" -b", script)        # -b: 그 오류가 종료 코드로 나온다

    def test_the_form_says_what_running_again_does_for_sqlserver(self):
        page = (INSTALLER / "console" / "web" / "src" / "pages" / "Accounts.jsx").read_text(encoding="utf-8")
        self.assertIn('f.engine === "sqlserver"', page)
        self.assertIn("그 계정을 지금 있는 모든 사용자 데이터베이스에 다시 등록합니다(계정을 만든 뒤에 생긴 데이터베이스용).", page)
        self.assertIn('"이미 있으면 덮어쓰지 않고 멈춥니다."', page)                        # 다른 엔진은 전과 같다


if __name__ == "__main__":
    unittest.main()
