"""Offline checks for the workshop's DB-account cleanup helper."""
import functools
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


SCRIPT = Path(__file__).resolve().parents[1] / "files" / "cleanup-db-users.sh"
def _test_bash():
    """bash named by DBOPS_TEST_BASH, else the one on PATH (None skips these tests)."""
    return os.environ.get("DBOPS_TEST_BASH") or shutil.which("bash")



def _inherited_env():
    """A copy of this process's environment for the helper run (fixture values are added on top)."""
    return os.environ.copy()


BASH = _test_bash()
# Secrets Manager names handed to the helper (names only, the mocked aws never resolves them).
FIXTURE_PG_MASTER_REF = "fixture-pg/master"
FIXTURE_MYSQL_MASTER_REF = "fixture-my/master"
FIXTURE_SQL_MASTER_REF = "fixture-sql/master"
UNSET_VALUE = ""
# Result record holding the decoded output of a finished run; it does not execute anything.
DecodedRunResult = subprocess.CompletedProcess
MOCKS = r'''
aws() {
  case "$*" in
    *describe-db-clusters*|*describe-db-instances*) printf 'fixture.db.invalid\n' ;;
    *get-secret-value*) printf 'fixture-secret-json\n' ;;
    *) return 86 ;;
  esac
}
jq() {
  case "$*" in
    *username*) printf '%s\n' "${MOCK_MASTER:-dbadmin}" ;;
    *password*) printf 'fixture-password-not-real\n' ;;
    *) return 86 ;;
  esac
}
psql() {
  if [ "${MOCK_PG_GRANT_FAIL:-0}" = 1 ] && [[ "$*" == *'GRANT "'* ]]; then
    printf 'pg BEGIN; GRANT failed\n' >> "$MOCK_LOG"
    return 86
  fi
  printf 'pg %s\n' "$*" >> "$MOCK_LOG"
  case "$*" in
    *'SELECT count(*) FROM pg_roles'*) printf '%s\n' "${MOCK_PG_ROLE_COUNT:-1}" ;;
    *'SELECT count(*) FROM pg_class'*)
      if [ "${MOCK_UNEXPECTED_ON_RECHECK:-0}" = 1 ] && [ -e "$MOCK_LOG.pgclass" ]; then
        printf '1\n'
      else
        : > "$MOCK_LOG.pgclass"
        printf '%s\n' "${MOCK_UNEXPECTED:-0}"
      fi ;;
    *'SELECT count(*) FROM pg_shdepend'*) printf '%s\n' "${MOCK_EXTERNAL:-0}" ;;
    *pg_has_role*)
      if [ -n "${MOCK_PG_DENY_ROLE:-}" ] && [[ "$*" == *"'$MOCK_PG_DENY_ROLE'"* ]]; then
        printf 'f\n'
      else
        printf '%s\n' "${MOCK_CAN_ADMIN:-t}"
      fi ;;
    *'SELECT (SELECT rolsuper OR rolcreaterole'*)
      if [ "${MOCK_PG_TARGET_SUPER:-f}" = t ]; then
        printf 'f\n'
      elif [ "${MOCK_CAN_CREATE:-t}" = t ] || [ "${MOCK_MASTER_SUPER:-f}" = t ]; then
        printf 't\n'
      else
        printf 'f\n'
      fi ;;
    *'SHOW server_version_num'*) printf '%s\n' "${MOCK_PG_VERSION:-170000}" ;;
    *'SELECT rolname'*) printf 'monitor\nworkshop_loadgen\n' ;;
    *'SELECT schema_name'*) printf 'workshop_07\n' ;;
    *'SELECT tablename'*) printf 'accounts\n' ;;
  esac
}
dbops-mysql() {
  printf 'dbops-mysql %s\n' "$*" >> "$MOCK_LOG"
  case "$*" in
    *'FROM information_schema.ROUTINES'*) printf '%s\n' "${MOCK_MYSQL_DEFINERS:-0}" ;;
    *'SELECT User'*) printf 'monitor\t%%\n' ;;
  esac
}
sqlcmd() {
  printf 'sql %s\n' "$*" >> "$MOCK_LOG"
  case "$*" in
    *'SELECT COUNT(*) FROM sys.dm_exec_sessions'*) printf '%s\n' "${MOCK_SQL_SESSIONS:-0}" ;;
    *'DECLARE @db sysname, @check'*) printf '%s\n' "${MOCK_SQL_UNSAFE:-0}" ;;
    *'DECLARE @db sysname, @command'*) [ "${MOCK_SQL_DROP_USER_FAIL:-0}" != 1 ] ;;
    *) printf 'monitor\n' ;;
  esac
}
. "$1"
'''


@unittest.skipUnless(BASH, "set DBOPS_TEST_BASH to a local bash interpreter")
class CleanupTests(unittest.TestCase):
    def run_cleanup(self, *, answer="", pg="fixture-pg", mysql="", sql="", delete="", ro="ai_ro", act="ai_act", **overrides):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "calls.log"
            env = _inherited_env()
            env.update(DBOPS_REGION="us-west-2", DBOPS_PG_CLUSTER=pg, DBOPS_PG_SECRET=FIXTURE_PG_MASTER_REF,
                       DBOPS_MYSQL_CLUSTER=mysql, DBOPS_MYSQL_SECRET=FIXTURE_MYSQL_MASTER_REF,
                       DBOPS_SQL_INSTANCE=sql, DBOPS_SQL_SECRET=FIXTURE_SQL_MASTER_REF,
                       DBOPS_RO_USER=ro, DBOPS_ACT_USER=act, DBOPS_DELETE=delete, MOCK_LOG=str(log))
            env.update({key: str(value) for key, value in overrides.items()})
            bash_argv = [BASH, "-c", MOCKS, "mock", str(SCRIPT)]
            raw = _run(bash_argv, input=answer.encode("utf-8"),
                                 env=env, capture_output=True)
            result = DecodedRunResult(raw.args, raw.returncode,
                                                 raw.stdout.decode("utf-8"), raw.stderr.decode("utf-8"))
            return result, log.read_text(encoding="utf-8") if log.exists() else ""

    def test_default_lists_only_and_no_ddl(self):
        result, calls = self.run_cleanup()
        self.assertEqual(result.returncode, 0, f"stdout={result.stdout!r} stderr={result.stderr!r} calls={calls!r}")
        self.assertIn("목록만 표시했습니다", result.stdout)
        self.assertNotIn("DROP ", calls)

    def test_declining_confirmation_never_writes(self):
        result, calls = self.run_cleanup(delete="1", answer="NO\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("취소", result.stdout, f"return={result.returncode} stderr={result.stderr!r}")
        self.assertNotIn("DROP ", calls)

    def test_missing_confirmation_never_writes(self):
        result, calls = self.run_cleanup(delete="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("DROP ", calls)

    def test_pg_db_command_uses_postgres_and_no_password_appears(self):
        result, calls = self.run_cleanup()
        self.assertEqual(result.returncode, 0, f"stdout={result.stdout!r} stderr={result.stderr!r} calls={calls!r}")
        self.assertIn(' -d postgres ', calls)
        self.assertNotIn('fixture-password-not-real', result.stdout + result.stderr + calls)

    def test_requested_pg_work_is_transactional_and_scoped(self):
        result, calls = self.run_cleanup(delete="1", answer="DELETE-DBOPS-USERS\n")
        self.assertEqual(result.returncode, 0, f"stdout={result.stdout!r} stderr={result.stderr!r} calls={calls!r}")
        self.assertIn("BEGIN; DROP TABLE IF EXISTS workshop_07.accounts; DROP SCHEMA IF EXISTS workshop_07; COMMIT;", calls)
        self.assertIn('BEGIN; GRANT "monitor" TO CURRENT_USER; REASSIGN OWNED BY "monitor" TO CURRENT_USER; DROP OWNED BY "monitor"; DROP ROLE "monitor"; COMMIT;', calls)
        self.assertEqual(calls.count('BEGIN; GRANT "'), 4)
        self.assertNotIn("dbops-mysql ", calls)
        self.assertNotIn("sql ", calls)

    def test_pg_preflight_stops_before_any_write(self):
        for overrides in (dict(MOCK_UNEXPECTED="1"), dict(MOCK_EXTERNAL="1"),
                          dict(MOCK_CAN_ADMIN="f")):
            with self.subTest(overrides=overrides):
                result, calls = self.run_cleanup(delete="1", answer="DELETE-DBOPS-USERS\n", **overrides)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("DROP ", calls)

    def test_no_engine_or_secret_stops_before_credentials(self):
        for settings in (dict(pg=""), dict(DBOPS_PG_SECRET=UNSET_VALUE)):
            with self.subTest(settings=settings):
                result, calls = self.run_cleanup(**settings)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(calls, "")

    def test_reserved_or_master_ai_name_rejected(self):
        for ro in ("rdsadmin", "rdsa", "rds_superuser_role", "pg_read_all_data", "admin", "root", "dbadmin"):
            with self.subTest(ro=ro):
                result, calls = self.run_cleanup(ro=ro)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("DROP ", calls)

    def test_optional_ai_names_only_delete_monitor(self):
        result, calls = self.run_cleanup(mysql="fixture-my", ro="", act="", delete="1", answer="DELETE-DBOPS-USERS\n")
        self.assertEqual(result.returncode, 0, f"stdout={result.stdout!r} stderr={result.stderr!r} calls={calls!r}")
        self.assertIn("DROP USER IF EXISTS 'monitor'@'%'", calls)
        self.assertNotIn("''@'%'", calls)

    def test_mysql_only_without_ai_accounts(self):
        result, calls = self.run_cleanup(pg='', mysql='fixture-my', ro='', act='', delete='1',
                                         answer='DELETE-DBOPS-USERS\n')
        self.assertEqual(result.returncode, 0, f"stdout={result.stdout!r} stderr={result.stderr!r} calls={calls!r}")
        self.assertIn("DROP USER IF EXISTS 'monitor'@'%'", calls)
        self.assertNotIn('pg ', calls)

    def test_master_account_named_monitor_never_writes(self):
        result, calls = self.run_cleanup(MOCK_MASTER='monitor', delete='1', answer='DELETE-DBOPS-USERS\n')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('DROP ', calls)

    def test_sql_server_active_sessions_block_all_writes(self):
        result, calls = self.run_cleanup(pg="", sql="fixture-sql", delete="1",
                                         answer="DELETE-DBOPS-USERS\n", MOCK_SQL_SESSIONS="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("세션", result.stderr)
        self.assertNotIn("DROP ", calls)

    def test_mysql_definer_preflight_rejects_all_engine_writes(self):
        result, calls = self.run_cleanup(mysql="fixture-my", sql="fixture-sql", delete="1",
                                         answer="DELETE-DBOPS-USERS\n", MOCK_MYSQL_DEFINERS="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("DEFINER", result.stderr)
        self.assertNotIn("DROP ", calls)

    def test_sql_server_preflight_rejects_all_engine_writes(self):
        for overrides in (dict(MOCK_SQL_SESSIONS="1"), dict(MOCK_SQL_UNSAFE="1")):
            with self.subTest(overrides=overrides):
                result, calls = self.run_cleanup(mysql="fixture-my", sql="fixture-sql", delete="1",
                                                 answer="DELETE-DBOPS-USERS\n", **overrides)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("DROP ", calls)

    def test_sql_server_drop_user_error_never_drops_login_or_other_engines(self):
        result, calls = self.run_cleanup(mysql="fixture-my", sql="fixture-sql", delete="1",
                                         answer="DELETE-DBOPS-USERS\n", MOCK_SQL_DROP_USER_FAIL="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("DROP USER [monitor]", calls)
        self.assertNotIn("DROP LOGIN [monitor]", calls)
        self.assertNotIn("DROP USER IF EXISTS", calls)
        self.assertNotIn("COMMIT;", calls)

    def test_pg_version_permission_paths_and_common_grant(self):
        for version, overrides, expected in (
            ("150000", dict(MOCK_CAN_CREATE="t"),
             "SELECT (SELECT rolsuper OR rolcreaterole FROM pg_roles WHERE rolname = current_user) AND NOT rolsuper FROM pg_roles WHERE rolname = 'monitor';"),
            ("150000", dict(MOCK_CAN_CREATE="f", MOCK_MASTER_SUPER="t"),
             "SELECT (SELECT rolsuper OR rolcreaterole FROM pg_roles WHERE rolname = current_user) AND NOT rolsuper FROM pg_roles WHERE rolname = 'monitor';"),
            ("160000", dict(MOCK_CAN_ADMIN="t"),
             "pg_has_role(current_user, 'monitor', 'MEMBER WITH ADMIN OPTION');"),
            ("170000", dict(MOCK_CAN_ADMIN="t"),
             "pg_has_role(current_user, 'monitor', 'MEMBER WITH ADMIN OPTION');"),
        ):
            with self.subTest(version=version, overrides=overrides):
                result, calls = self.run_cleanup(MOCK_PG_VERSION=version, delete="1",
                                                 answer="DELETE-DBOPS-USERS\n", **overrides)
                self.assertEqual(result.returncode, 0, f"stderr={result.stderr!r} calls={calls!r}")
                self.assertIn(expected, calls)
                self.assertIn('BEGIN; GRANT "monitor" TO CURRENT_USER; REASSIGN OWNED', calls)
                self.assertNotIn('WITH INHERIT TRUE', calls)

    def test_pg_missing_permissions_or_superuser_target_stops_before_writes(self):
        for version, overrides in (("150000", dict(MOCK_CAN_CREATE="f", MOCK_MASTER_SUPER="f")),
                                   ("150000", dict(MOCK_PG_TARGET_SUPER="t")),
                                   ("160000", dict(MOCK_CAN_ADMIN="f"))):
            with self.subTest(version=version, overrides=overrides):
                result, calls = self.run_cleanup(MOCK_PG_VERSION=version, delete="1",
                                                 answer="DELETE-DBOPS-USERS\n", **overrides)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("DB 소유자에게 확인", result.stderr)
                self.assertNotIn("DROP ", calls)
                self.assertNotIn("GRANT ", calls)

    def test_pg_later_role_permission_failure_prevents_any_writes(self):
        result, calls = self.run_cleanup(MOCK_PG_DENY_ROLE="workshop_loadgen", delete="1",
                                         answer="DELETE-DBOPS-USERS\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("DB 소유자에게 확인", result.stderr)
        self.assertNotIn("DROP ", calls)
        self.assertNotIn("GRANT ", calls)

    def test_pg_grant_failure_stops_before_role_drop(self):
        result, calls = self.run_cleanup(MOCK_PG_GRANT_FAIL="1", delete="1",
                                         answer="DELETE-DBOPS-USERS\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('BEGIN; GRANT failed', calls)
        self.assertNotIn('DROP ROLE', calls)
        self.assertNotIn('DROP USER IF EXISTS', calls)

    def test_pg_bad_version_stops_before_writes(self):
        result, calls = self.run_cleanup(MOCK_PG_VERSION="unknown", delete="1", answer="DELETE-DBOPS-USERS\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("DROP ", calls)

    def test_repeated_run_skips_already_removed_pg_roles(self):
        result, calls = self.run_cleanup(MOCK_PG_ROLE_COUNT="0", delete="1",
                                         answer="DELETE-DBOPS-USERS\n")
        self.assertEqual(result.returncode, 0, f"stderr={result.stderr!r} calls={calls!r}")
        self.assertIn("DROP TABLE IF EXISTS workshop_07.accounts", calls)
        self.assertIn("DROP SCHEMA IF EXISTS workshop_07", calls)
        self.assertNotIn("DROP ROLE", calls)

    def test_sql_server_filters_system_and_read_only_databases(self):
        result, calls = self.run_cleanup(pg="", sql="fixture-sql", delete="1", answer="DELETE-DBOPS-USERS\n")
        self.assertEqual(result.returncode, 0, f"stdout={result.stdout!r} stderr={result.stderr!r} calls={calls!r}")
        self.assertIn("name <> N'rdsadmin' AND state_desc = 'ONLINE' AND is_read_only = 0", calls)
        self.assertIn("DROP USER [monitor]", calls)
        self.assertIn("DROP LOGIN [monitor]", calls)
        self.assertNotIn("pg ", calls)
        self.assertNotIn("dbops-mysql ", calls)

    def test_client_options_are_fixed_and_passwords_stay_out_of_arguments(self):
        result, calls = self.run_cleanup(mysql="fixture-my", sql="fixture-sql", delete="1",
                                         answer="DELETE-DBOPS-USERS\n")
        self.assertEqual(result.returncode, 0, f"stdout={result.stdout!r} stderr={result.stderr!r} calls={calls!r}")
        lines = [line for line in calls.splitlines() if line.strip()]
        pg_lines = [line for line in lines if line.startswith("pg ")]
        my_lines = [line for line in lines if line.startswith("dbops-mysql ")]
        sql_lines = [line for line in lines if line.startswith("sql ")]
        self.assertTrue(pg_lines and my_lines and sql_lines, calls)
        for line in pg_lines:
            self.assertTrue(line.startswith("pg --no-psqlrc -v ON_ERROR_STOP=1 -h fixture.db.invalid -p 5432 -U dbadmin -d postgres "), line)
        for line in my_lines:
            self.assertTrue(line.startswith("dbops-mysql --host=fixture.db.invalid --port=3306 --user=dbadmin --protocol=TCP --batch --skip-column-names "), line)
        for line in sql_lines:
            self.assertTrue(line.startswith("sql -S fixture.db.invalid,1433 -U dbadmin -C -l 10 -b -W -h -1 "), line)
        self.assertNotIn("fixture-password-not-real", result.stdout + result.stderr + calls)
        self.assertNotIn("-P ", calls)
        self.assertNotIn("--password", calls)

    def test_pg_external_owner_check_ignores_only_workshop_schema_objects(self):
        result, calls = self.run_cleanup()
        self.assertEqual(result.returncode, 0, f"stderr={result.stderr!r} calls={calls!r}")
        shdepend = [line for line in calls.splitlines() if "FROM pg_shdepend" in line]
        self.assertEqual(len(shdepend), 4)
        for line in shdepend:
            self.assertIn("d.deptype = \x27o\x27", line)
            self.assertIn("d.classid = \x27pg_class\x27::regclass AND d.objid IN (SELECT c.oid FROM pg_class c JOIN pg_namespace n ON c.relnamespace = n.oid WHERE n.nspname = \x27workshop_07\x27)", line)
            self.assertIn("d.classid = \x27pg_default_acl\x27::regclass AND d.objid IN (SELECT a.oid FROM pg_default_acl a JOIN pg_namespace n ON a.defaclnamespace = n.oid WHERE n.nspname = \x27workshop_07\x27)", line)

    def test_pg_preflight_runs_again_after_confirmation(self):
        result, calls = self.run_cleanup(delete="1", answer="DELETE-DBOPS-USERS\n")
        self.assertEqual(result.returncode, 0, f"stderr={result.stderr!r} calls={calls!r}")
        self.assertEqual(calls.count("c.relname <> 'accounts'"), 2)
        self.assertEqual(calls.count("pg_has_role(current_user"), 8)
        self.assertEqual(calls.count("SHOW server_version_num"), 2)

    def test_pg_change_seen_only_on_recheck_blocks_all_writes(self):
        result, calls = self.run_cleanup(mysql="fixture-my", delete="1", answer="DELETE-DBOPS-USERS\n",
                                         MOCK_UNEXPECTED_ON_RECHECK="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("DELETE-DBOPS-USERS", result.stdout)
        self.assertIn("예상 외 객체", result.stderr)
        self.assertEqual(calls.count("c.relname <> 'accounts'"), 2)
        self.assertNotIn("DROP ", calls)
        self.assertNotIn("GRANT ", calls)


if __name__ == "__main__":
    unittest.main()
