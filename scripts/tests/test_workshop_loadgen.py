"""Offline tests of the scenario-07 load generator (workshop-scenarios/load-generator).

Bash runs the real scripts with the SQL clients and delays replaced by shell functions.
No DB, network, AWS or kubectl call. What the SQL does on a real server needs a live run.
"""
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
LOAD = ROOT / "workshop-scenarios/load-generator"
SCENARIOS = {"mysql": ROOT / "workshop-scenarios/mysql", "postgresql": ROOT / "workshop-scenarios/postgresql"}
SCRIPTS = ("loadgen-common.sh", "mysql-loadgen.sh", "pg-loadgen.sh", "pg-loadgen-init.sh")


def _run_argv(argv, **kwargs):
    """Run a test-built argv list via subprocess.run (list form only, never a shell string).

    Every argv in this file is assembled from fixed test values and repository paths.
    """
    if isinstance(argv, (str, bytes)):
        raise TypeError("argv must be a sequence of arguments, not a command string")
    positional = [argv]
    return subprocess.run(*positional, **kwargs)



def find_bash():
    candidates = [os.environ.get("GIT_BASH", ""),
                  str(Path.home() / "AppData/Local/Programs/Git/bin/bash.exe"),
                  "C:/Program Files/Git/bin/bash.exe"]
    if os.name != "nt":
        candidates.append(shutil.which("bash") or "")
    return next((c for c in candidates if c and Path(c).is_file()), None)


BASH = find_bash()


def run(body, script="loadgen-common.sh", env=None, timeout=8):
    if not BASH:
        pytest.skip("GNU Bash required, set GIT_BASH")
    e = dict(os.environ, MYSQL_HOST="offline.invalid", MYSQL_USER="mock",
             PGHOST="offline.invalid", PGUSER="mock", PGPASSWORD="unused")
    e.pop("WORKSHOP_ENABLED_CASES", None)
    e.update(env or {})
    # SQL clients are fail-closed stubs unless a test explicitly supplies a mock.
    prefix = 'mysql() { return 97; }; psql() { return 97; }; sleep() { :; }; '
    return _run_argv([BASH, "--noprofile", "--norc", "-c",
                           'source "$1"; ' + prefix + body, "test", str(LOAD / script)],
                          capture_output=True, text=True, encoding="utf-8", env=e, timeout=timeout)


# ───────────────────────────── 케이스 선택: 07 만 ─────────────────────────────

@pytest.mark.parametrize("value,expected", [("07", "07"), ("7", "07"), ("07 7,07", "07"), ("none", ""), ("all", "07")])
def test_selection_accepts_only_case_07(value, expected):
    r = run('parse_cases && printf "%s" "${ENABLED_CASES[*]}"', env={"WORKSHOP_ENABLED_CASES": value})
    assert r.returncode == 0, r.stderr
    assert r.stdout == expected


def test_unset_selection_means_case_07():
    r = run('parse_cases && printf "%s" "${ENABLED_CASES[*]}"')
    assert r.returncode == 0 and r.stdout == "07", r.stderr


@pytest.mark.parametrize("value", ["1", "01", "06", "08", "11", "14", "15", "00", "77", "07x", "-7", "all 07",
                                   "07 11", "07;exit", " ", ""])
def test_any_other_selection_is_refused(value):
    r = run('parse_cases', env={"WORKSHOP_ENABLED_CASES": value})
    assert r.returncode != 0
    if value.strip():
        assert "(07, all, none)" in r.stderr


@pytest.mark.parametrize("script", ["mysql-loadgen.sh", "pg-loadgen.sh"])
def test_engine_scripts_define_only_case_07(script):
    text = (LOAD / script).read_text(encoding="utf-8")
    assert set(re.findall(r"(?m)^(?:loop|cycle|fixture_check|preparation_check|topup_\w+?)_(\d\d)\(\)", text)) == {"07"}
    assert set(re.findall(r"workshop_(\d\d)", text)) == {"07"}


@pytest.mark.parametrize("engine", ["mysql", "postgresql"])
def test_only_scenario_07_sql_is_shipped(engine):
    names = sorted(p.name for p in SCENARIOS[engine].iterdir())
    assert names and all(name.startswith("07_lock_blocking_chain") and name.endswith(".sql") for name in names), names
    mains = [name for name in names if "session" not in name]
    assert mains == ["07_lock_blocking_chain.sql"]
    text = (SCENARIOS[engine] / mains[0]).read_text(encoding="utf-8")
    assert len(re.findall(r"(?m)^\s*--\s*\(C\).*문제 유발", text)) == 1


def sql_only(text):
    """Executable statements with -- comment lines removed."""
    return "\n".join(l for l in text.splitlines() if l.strip() and not l.strip().startswith("--"))


def test_mysql07_fixture_is_version_compatible_and_non_destructive():
    bootstrap = (SCENARIOS["mysql"] / "07_lock_blocking_chain.sql").read_text(encoding="utf-8").split("-- (C) 문제 유발", 1)[0]
    statements = sql_only(bootstrap)
    # MySQL 8.0.19+ only syntax, MariaDB-only DDL and anything that changes existing rows are not allowed
    assert not re.search(r"\bAS\s+new\s+ON\s+DUPLICATE\s+KEY", statements, re.I)
    assert not re.search(r"\b(?:DELETE|REPLACE|TRUNCATE|DROP)\b", statements, re.I)
    assert not re.search(r"\bON\s+DUPLICATE\s+KEY\s+UPDATE\b", statements, re.I)
    assert not re.search(r"(?:ADD|DROP)\s+COLUMN\s+IF\s+(?:NOT\s+)?EXISTS", statements, re.I)
    rows = re.findall(
        r"INSERT\s+INTO\s+accounts\s*\(([^;]+?)\)\s*SELECT\s+(\d+)\s*,\s*([^,;]+?)\s*,\s*([^;]+?)\s+FROM\s+DUAL"
        r"\s+WHERE\s+NOT\s+EXISTS\s*\(\s*SELECT\s+1\s+FROM\s+accounts\s+WHERE\s+id\s*=\s*\2\s*\)\s*;",
        statements, re.I | re.S)
    assert [(re.sub(r"\s+", " ", cols).strip(), int(i), a.strip(), b.strip()) for cols, i, a, b in rows] == [
        ("id, owner, balance", 1, "'alice'", "1000"), ("id, owner, balance", 2, "'bob'", "2000"),
        ("id, owner, balance", 3, "'carol'", "3000"), ("id, owner, balance", 4, "'dave'", "4000"),
        ("id, owner, balance", 5, "'erin'", "5000")]      # fixture_check_07 expects these five


def test_pg07_fixture_is_non_destructive():
    bootstrap = (SCENARIOS["postgresql"] / "07_lock_blocking_chain.sql").read_text(encoding="utf-8").split("-- (C) 문제 유발", 1)[0]
    statements = sql_only(bootstrap)
    assert not re.search(r"\b(?:DELETE|TRUNCATE|DROP)\b", statements, re.I)
    assert not re.search(r"(?m)^\s*\\", statements)      # no psql meta-command: the bootstrap is piped as plain SQL
    insert = re.search(r"INSERT INTO accounts \(id, balance\)\s+SELECT g, 1000\.00\s+FROM generate_series\(1, (\d+)\) AS g\s+"
                       r"ON CONFLICT \(id\) DO NOTHING;", statements)
    assert insert and int(insert.group(1)) == 10      # fixture_check_07 expects these ten


# ───────────────────────────── 부하 없음 / 부트스트랩 ─────────────────────────────

@pytest.mark.parametrize("engine", ["mysql", "pg"])
def test_none_is_ready_idle_without_sql_or_faults(engine, tmp_path):
    status = tmp_path / "status"
    r = run("main", script=engine + "-loadgen.sh",
            env={"WORKSHOP_ENABLED_CASES": "none", "LOADGEN_MODE": "load", "LOADGEN_STATUS_DIR": str(status)})
    assert r.returncode == 0, r.stdout + r.stderr
    assert (status / "health").read_text().startswith("IDLE ")
    assert "no bootstrap or fault loop started" in r.stdout
    assert "started fault loop" not in r.stdout


@pytest.mark.parametrize("engine", ["mysql", "postgresql"])
def test_real_bootstrap_sends_schema_and_rows_without_the_fault_section(engine, tmp_path):
    r = run('parse_cases; mock() { cat; }; bootstrap_schemas mock',
            script="pg-loadgen.sh" if engine == "postgresql" else "mysql-loadgen.sh",
            env={"WORKSHOP_ENABLED_CASES": "07", "WORKSHOP_SCENARIO_DIR": str(SCENARIOS[engine]),
                 "LOADGEN_STATUS_DIR": str(tmp_path / "status")}, timeout=35)
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.count("bootstrap case ") == 1 and "bootstrap case 07" in r.stdout
    sent = (tmp_path / "status" / "case-07.bootstrap.log").read_text(encoding="utf-8")      # what the client received
    assert "CREATE TABLE IF NOT EXISTS accounts" in sent and "INSERT INTO accounts" in sent
    assert not re.search(r"(?m)^\s*--\s*\(C\).*문제 유발", sent)
    assert "SESSION A" not in sent and "pg_sleep" not in sent and "SLEEP(" not in sent
    assert (tmp_path / "status" / "case-07").read_text(encoding="utf-8").split()[0] == "BOOTSTRAPPED"


def test_pg_bootstrap_leaves_schema_creation_to_the_admin_init(tmp_path):
    # workshop_loadgen has no CREATE on the database: the admin init creates the schema, the bootstrap must skip that line
    capture = tmp_path / "sql.txt"
    r = run('parse_cases; PSQL() { cat >> "$CAPTURE"; }; bootstrap_schemas PSQL', script="pg-loadgen.sh",
            env={"WORKSHOP_ENABLED_CASES": "07", "WORKSHOP_SCENARIO_DIR": str(SCENARIOS["postgresql"]),
                 "LOADGEN_STATUS_DIR": str(tmp_path / "status"), "CAPTURE": str(capture)})
    assert r.returncode == 0, r.stdout + r.stderr
    sent = capture.read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS accounts" in sent
    assert not re.search(r"(?m)^\s*CREATE SCHEMA IF NOT EXISTS workshop_07;", sent)


# pg main runs pg_exporter_prepare first (fail closed on current_user/exporter lookup),
# so the PG mock must answer those probes as workshop_loadgen; only the bootstrap stdin fails.
BOOTSTRAP_FAILURE_MOCKS = {
    "mysql": 'MYSQLC() { if [[ "${1:-}" == "-e" ]]; then return 0; fi; cat >/dev/null; echo "MOCK_BOOTSTRAP_FAILURE rc=42" >&2; return 42; }; ',
    "pg": ('PSQL() { if [[ "${1:-}" == "-c" ]]; then case "${2:-}" in '
           '*"SELECT current_user;"*) echo workshop_loadgen;; '
           '*"rolname=\'exporter\'"*) echo 1;; esac; return 0; fi; '
           'cat >/dev/null; echo "MOCK_BOOTSTRAP_FAILURE rc=42" >&2; return 42; }; '),
}


@pytest.mark.parametrize("engine", ["mysql", "pg"])
def test_bootstrap_failure_never_launches(engine, tmp_path):
    directory = "mysql" if engine == "mysql" else "postgresql"
    status = tmp_path / "status"
    extra = {}
    if engine == "mysql":
        client = tmp_path / "dbops-mysql.py"
        client.write_text("pass\n", encoding="utf-8")
        target = tmp_path / "pydeps"
        (target / "pymysql").mkdir(parents=True)
        (target / "pymysql" / "__init__.py").write_text("", encoding="utf-8")
        requirements = tmp_path / "requirements-mysql.txt"
        requirements.write_text("PyMySQL==1.2.3 --hash=sha256:" + "f" * 64 + "\n", encoding="utf-8")
        extra = {"DBOPS_MYSQL": str(client), "PYMYSQL_TARGET": str(target),
                 "PYMYSQL_REQUIREMENTS": str(requirements)}
    r = run(BOOTSTRAP_FAILURE_MOCKS[engine] + "main", engine + "-loadgen.sh",
            {"WORKSHOP_ENABLED_CASES": "07", "WORKSHOP_SCENARIO_DIR": str(SCENARIOS[directory]),
             "LOADGEN_STATUS_DIR": str(status), "LOADGEN_MODE": "load", **extra})
    assert r.returncode != 0, r.stdout + r.stderr
    assert "started fault loop 07" not in r.stdout
    assert "0/1 fault loops started, 1 case(s) not started" in r.stdout, r.stdout + r.stderr
    assert "schema bootstrap failed" in r.stderr
    bootstrap_log = (status / "case-07.bootstrap.log").read_text(encoding="utf-8")
    assert "MOCK_BOOTSTRAP_FAILURE rc=42" in bootstrap_log
    assert "unbound variable" not in bootstrap_log + r.stderr
    assert (status / "case-07").read_text(encoding="utf-8").split()[0] == "BOOTSTRAP_FAILED"
    assert (status / "health").read_text(encoding="utf-8").startswith("DEGRADED ")


@pytest.mark.parametrize("kind", ["missing", "marker", "duplicate"])
def test_missing_or_ambiguous_schema_fails(tmp_path, kind):
    if kind != "missing":
        (tmp_path / "07_a.sql").write_text("SELECT 1;\n" + ("-- (C) 문제 유발\n" if kind == "duplicate" else ""), encoding="utf-8")
    if kind == "duplicate":
        (tmp_path / "07_b.sql").write_text("-- (C) 문제 유발\n", encoding="utf-8")
    r = run('parse_cases; mock() { cat; }; bootstrap_schemas mock',
            env={"WORKSHOP_ENABLED_CASES": "07", "WORKSHOP_SCENARIO_DIR": str(tmp_path)})
    assert r.returncode != 0


@pytest.mark.parametrize("selection,expected,failed", [
    ("07", "0/1 fault loops started, 1 case(s) not started", True),
    ("none", "IDLE: no selected scenario", False),
])
def test_no_fault_loop_when_sql_unavailable_or_none(selection, expected, failed, tmp_path):
    status = tmp_path / "status"
    r = run('parse_cases; launch_loops postgresql', env={
        "WORKSHOP_ENABLED_CASES": selection, "WORKSHOP_SCENARIO_DIR": str(tmp_path), "LOADGEN_STATUS_DIR": str(status)})
    assert (r.returncode != 0) == failed, r.stdout + r.stderr
    assert "started fault loop" not in r.stdout
    assert expected in r.stdout
    assert (status / "health").read_text(encoding="utf-8").startswith("DEGRADED " if failed else "IDLE ")
    assert (status / "case-07").exists() == failed


# ───────────────────────────── 고정 행 확인 ─────────────────────────────

FIXTURE = {"mysql": ("mysql-loadgen.sh", "MYSQLC", 5), "pg": ("pg-loadgen.sh", "PSQL", 10)}


@pytest.mark.parametrize("engine", ["mysql", "pg"])
@pytest.mark.parametrize("have,state", [("want", "OK"), ("more", "OK"), ("short", "SHORT"), ("zero", "SHORT"),
                                        ("garbage", "UNVERIFIED"), ("error", "UNVERIFIED")])
def test_fixture_check_requires_the_fixed_rows(engine, have, state, tmp_path):
    script, client, want = FIXTURE[engine]
    value = {"want": str(want), "more": str(want + 3), "short": str(want - 1), "zero": "0", "garbage": "many", "error": ""}[have]
    body = (f'{client}() {{ if [[ "$COUNT" == "" ]]; then return 3; fi; printf "%s" "$COUNT"; }}; '
            'fixture_check_07; rc=$?; printf "STATE=%s DETAIL=%s\\n" "$FIXTURE_LAST_STATE" "$FIXTURE_LAST_DETAIL"; exit $rc')
    r = run(body, script, {"COUNT": value, "LOADGEN_STATUS_DIR": str(tmp_path / "status")})
    assert (r.returncode == 0) == (state == "OK"), r.stdout + r.stderr
    assert f"STATE={state} " in r.stdout
    assert "workshop_07.accounts" in r.stdout
    if state == "SHORT":
        assert f"workshop_07.accounts={value}/{want}" in r.stdout and "행수 부족" in r.stderr


# ───────────────────────────── 07: 잠금 체인 한 주기 ─────────────────────────────

ONE_CYCLE = 'sleep() { [[ "$1" == 5 ]] && { echo CYCLE_DONE; exit 0; }; :; }; '


def cycle(tmp_path, script, client, fail_on=""):
    capture, status = tmp_path / "sql.log", tmp_path / "status"
    mock = (f'{client}() {{ local a="$*"; printf "%s\\n" "$a" >> "$CAPTURE"; '
            'if [[ -n "$FAIL_ON" && "$a" == *"$FAIL_ON"* ]]; then return 42; fi; return 0; }; ')
    r = run(mock + ONE_CYCLE + "loop_07", script,
            {"CAPTURE": str(capture), "FAIL_ON": fail_on, "LOADGEN_STATUS_DIR": str(status)})
    lines = sorted(capture.read_text(encoding="utf-8").splitlines()) if capture.exists() else []
    return r, lines, status


def test_mysql07_holder_keeps_the_row_and_a_waiter_blocks_on_it(tmp_path):
    r, lines, status = cycle(tmp_path, "mysql-loadgen.sh", "MYSQLC")
    assert r.returncode == 0 and "CYCLE_DONE" in r.stdout, r.stdout + r.stderr
    assert len(lines) == 2, lines
    holder = next(l for l in lines if "SLEEP(90)" in l)
    waiter = next(l for l in lines if "SLEEP(90)" not in l)
    for line in (holder, waiter):
        assert line.startswith("workshop_07 -e SET autocommit=0;") and line.rstrip().endswith("ROLLBACK;"), line
        assert "WHERE id=1;" in line and "COMMIT" not in line and "DROP" not in line and "DELETE" not in line
    assert "UPDATE accounts SET balance=balance-1 WHERE id=1; SELECT SLEEP(90);" in holder
    # the waiter gives up later than the holder releases, so the wait ends by release and not by timeout
    assert "innodb_lock_wait_timeout=110" in waiter and "UPDATE accounts SET balance=balance+1 WHERE id=1;" in waiter
    assert (status / "case-07.ok").read_text(encoding="utf-8").strip() == "1"


def test_pg07_three_sessions_form_a_chain(tmp_path):
    r, lines, status = cycle(tmp_path, "pg-loadgen.sh", "PSQL")
    assert r.returncode == 0 and "CYCLE_DONE" in r.stdout, r.stdout + r.stderr
    assert len(lines) == 3, lines
    for line in lines:
        assert line.startswith("-c SET search_path TO workshop_07; BEGIN;") and line.rstrip().endswith("ROLLBACK;"), line
        assert "COMMIT" not in line and "DROP" not in line and "DELETE" not in line
    root = next(l for l in lines if "pg_sleep(90)" in l)
    middle = next(l for l in lines if "WHERE id=2; UPDATE" in l)
    leaf = next(l for l in lines if l not in (root, middle))
    assert "UPDATE accounts SET balance=balance-1 WHERE id=1; SELECT pg_sleep(90);" in root
    # middle holds row 2 and waits for row 1 (root); leaf waits for row 2 (middle)
    assert middle.index("WHERE id=2;") < middle.index("WHERE id=1;")
    assert "WHERE id=2;" in leaf and "WHERE id=1;" not in leaf
    assert (status / "case-07.ok").read_text(encoding="utf-8").strip() == "1"


@pytest.mark.parametrize("script,client,fail_on,message", [
    ("mysql-loadgen.sh", "MYSQLC", "balance+1", "MySQL07 holder/waiter failed"),
    ("mysql-loadgen.sh", "MYSQLC", "SLEEP(90)", "MySQL07 holder/waiter failed"),
    ("pg-loadgen.sh", "PSQL", "pg_sleep(90)", "PG07 lock chain sessions failed"),
    ("pg-loadgen.sh", "PSQL", "WHERE id=2; ROLLBACK", "PG07 lock chain sessions failed"),
])
def test_a_failed_session_fails_the_cycle_without_counting_success(tmp_path, script, client, fail_on, message):
    r, lines, status = cycle(tmp_path, script, client, fail_on)
    assert r.returncode != 0 and "CYCLE_DONE" not in r.stdout
    assert message in r.stderr
    assert not (status / "case-07.ok").exists()


# ───────────────────────────── PostgreSQL: 소유자와 exporter 권한 ─────────────────────────────

def pg_prepare_mock(who="workshop_loadgen", exporter="1", grant_rc=0):
    return ('PSQL() { local a="$*"; printf "%s\\n" "$a" >> "$CAPTURE"; case "$a" in '
            f'*"SELECT current_user;"*) echo "{who}";; '
            f'*"rolname=\'exporter\'"*) echo "{exporter}";; '
            f'*"GRANT SELECT ON ALL TABLES"*) return {grant_rc};; '
            'esac; return 0; }; ')


@pytest.mark.parametrize("who", ["", "postgres", "admin"])
def test_pg_main_refuses_non_owner_before_any_grant_or_launch(who, tmp_path):
    capture = tmp_path / "psql.log"
    r = run(pg_prepare_mock(who=who) + "main", "pg-loadgen.sh",
            {"WORKSHOP_ENABLED_CASES": "07", "CAPTURE": capture.as_posix(),
             "WORKSHOP_SCENARIO_DIR": str(SCENARIOS["postgresql"]),
             "LOADGEN_STATUS_DIR": str(tmp_path / "status"), "LOADGEN_MODE": "load"})
    calls = capture.read_text(encoding="utf-8") if capture.exists() else ""
    assert r.returncode != 0
    assert f"exporter 기본권한은 소유자(workshop_loadgen)만 바꿀 수 있다(현재 '{who}')" in r.stderr
    assert "ALTER DEFAULT PRIVILEGES" not in calls and "GRANT SELECT" not in calls
    assert "fault loops started" not in r.stdout
    assert not (tmp_path / "status" / "case-07.bootstrap.log").exists()


@pytest.mark.parametrize("exporter", ["", "2", "ERROR", "1\n1"])
def test_pg_exporter_lookup_garbage_fails_closed(exporter, tmp_path):
    capture = tmp_path / "psql.log"
    r = run(pg_prepare_mock(exporter=exporter) + "parse_cases; pg_exporter_prepare", "pg-loadgen.sh",
            {"WORKSHOP_ENABLED_CASES": "07", "CAPTURE": capture.as_posix()})
    assert r.returncode != 0
    assert "0/1 이 아니다" in r.stderr
    assert "ALTER DEFAULT PRIVILEGES" not in capture.read_text(encoding="utf-8")


def test_pg_exporter_prepare_self_grants_without_for_role(tmp_path):
    capture = tmp_path / "psql.log"
    r = run(pg_prepare_mock() + "parse_cases; pg_exporter_prepare", "pg-loadgen.sh",
            {"WORKSHOP_ENABLED_CASES": "07", "CAPTURE": capture.as_posix()})
    assert r.returncode == 0, r.stderr
    calls = capture.read_text(encoding="utf-8").splitlines()
    adp = [c for c in calls if "ALTER DEFAULT PRIVILEGES" in c]
    assert [c.split("-c ", 1)[1] for c in adp] == [
        "ALTER DEFAULT PRIVILEGES IN SCHEMA workshop_07 GRANT SELECT ON TABLES TO exporter;"]
    assert not any("FOR ROLE" in c for c in calls)
    assert calls.index(next(c for c in calls if "current_user" in c)) < calls.index(adp[0])


def test_pg_exporter_existing_table_grant_failure_fails_closed(tmp_path):
    capture = tmp_path / "psql.log"
    r = run(pg_prepare_mock(grant_rc=1) + "parse_cases; pg_exporter_prepare", "pg-loadgen.sh",
            {"WORKSHOP_ENABLED_CASES": "07", "CAPTURE": capture.as_posix()})
    assert r.returncode != 0
    assert "기존 테이블에 exporter SELECT 부여 실패" in r.stderr


def test_pg_exporter_absent_skips_grants_but_still_requires_owner(tmp_path):
    capture = tmp_path / "psql.log"
    r = run(pg_prepare_mock(exporter="0") + "parse_cases; pg_exporter_prepare", "pg-loadgen.sh",
            {"WORKSHOP_ENABLED_CASES": "07", "CAPTURE": capture.as_posix()})
    assert r.returncode == 0, r.stderr
    calls = capture.read_text(encoding="utf-8")
    assert "SELECT current_user;" in calls and "ALTER DEFAULT PRIVILEGES" not in calls
    assert "조회 권한 준비를 건너뛴다" in r.stdout


# ───────────────────────────── 루프 감시: 실패 격리와 유한 재시도 ─────────────────────────────

def test_retry_attempt_clears_old_db_success_before_running_status():
    common = (LOAD / "loadgen-common.sh").read_text(encoding="utf-8")
    block = common.split("supervise_loop() {", 1)[1].split("# launch_loops", 1)[0]
    reset = "if ! printf '0\\n' > \"$LOADGEN_STATUS_DIR/case-$number.ok\"; then"
    assert reset in block
    assert block.index(reset) < block.index('record_status "$number" RUNNING') < block.index('if "$fn"; then')
    assert 'record_status "$number" EVIDENCE_RESET_FAILED' in block
    failure = block.split('EVIDENCE_RESET_FAILED', 1)[1].split('record_status "$number" RUNNING', 1)[0]
    assert 'return 1' in failure
    assert failure.index('rm -f "$pidfile"') < failure.index('return 1')
    assert block.index('mkdir -p "$LOADGEN_STATUS_DIR"') < block.index(reset)


def test_retry_attempt_requires_new_success_evidence(tmp_path):
    status = tmp_path / "status"
    capture = tmp_path / "attempts.log"
    body = """ENABLED_CASES=(07)
status_init
printf '99\\n' > "$LOADGEN_STATUS_DIR/case-07.ok"
loop_07() {
  printf 'count=%s ' "$(success_count 07)" >> "$CAPTURE"
  cat "$LOADGEN_STATUS_DIR/health" >> "$CAPTURE"
  bump_success 07
  return 42
}
supervise_loop 07
"""
    r = run(body, env={"LOADGEN_STATUS_DIR": str(status), "CAPTURE": str(capture),
                       "LOADGEN_MAX_RESTARTS": "2", "LOADGEN_HEARTBEAT_EVERY": "0",
                       "LOADGEN_READY_GRACE": "300"})
    assert r.returncode != 0, r.stdout + r.stderr
    attempts = capture.read_text(encoding="utf-8").splitlines()
    assert len(attempts) == 2, attempts
    assert all(line.startswith("count=0 WARMING ") for line in attempts), attempts
    assert (status / "case-07").read_text(encoding="utf-8").startswith("GAVE_UP ")
    assert (status / "health").read_text(encoding="utf-8").startswith("DEGRADED ")
    assert not (status / "case-07.pid").exists()


def test_evidence_reset_failure_never_launches_and_removes_pid(tmp_path):
    status = tmp_path / "status"
    status.mkdir()
    (status / "case-07.ok").mkdir()  # Redirecting a file onto a directory must fail.
    body = """ENABLED_CASES=(07)
status_init
loop_07() { printf 'UNEXPECTED_LOOP_LAUNCH\\n'; return 0; }
supervise_loop 07
"""
    r = run(body, env={"LOADGEN_STATUS_DIR": str(status), "LOADGEN_MAX_RESTARTS": "2"})
    assert r.returncode != 0, r.stdout + r.stderr
    assert "UNEXPECTED_LOOP_LAUNCH" not in r.stdout
    assert "cannot reset per-attempt DB success evidence" in r.stderr
    assert (status / "case-07").read_text(encoding="utf-8").startswith("EVIDENCE_RESET_FAILED ")
    assert (status / "health").read_text(encoding="utf-8").startswith("DEGRADED ")
    assert not (status / "case-07.pid").exists()


def test_failed_loop_stops_supervisor(tmp_path):
    status = tmp_path / "status"
    body = 'ENABLED_CASES=(07); status_init; loop_07() { return 42; }; supervise_loop 07'
    r = run(body, env={"LOADGEN_STATUS_DIR": str(status), "LOADGEN_MAX_RESTARTS": "2"})
    assert r.returncode != 0, r.stdout + r.stderr
    assert "2회 실패로 중단" in r.stderr
    assert (status / "case-07").read_text(encoding="utf-8").split()[0] == "GAVE_UP"
    assert (status / "health").read_text(encoding="utf-8").startswith("DEGRADED ")


def test_mysql_main_missing_client_requirements_fails_before_waiting(tmp_path):
    client = tmp_path / "dbops-mysql.py"
    client.write_text("pass\n", encoding="utf-8")
    missing = tmp_path / "missing.txt"
    r = run("main", script="mysql-loadgen.sh", timeout=8,
            env={"WORKSHOP_ENABLED_CASES": "07", "LOADGEN_MODE": "bootstrap",
                 "DBOPS_MYSQL": str(client), "PYMYSQL_REQUIREMENTS": str(missing),
                 "PYMYSQL_TARGET": str(tmp_path / "deps")})
    assert r.returncode != 0
    assert "requirements-mysql.txt 없음" in r.stderr
    assert "waiting for mysql" not in r.stdout + r.stderr


PIP_FAKE = ('python3() { printf "%s\\n" "$*" >> "$PIP_LOG"; '
            'echo "https://user:secret@pypi.internal/simple" ; echo "https://user:secret@pypi.internal/simple" >&2; '
            'return "${PIP_RC:-0}"; }; ')


def pip_env(tmp_path, cases, rc):
    client = tmp_path / "dbops-mysql.py"
    client.write_text("pass\n", encoding="utf-8")
    req = tmp_path / "requirements-mysql.txt"
    req.write_text("PyMySQL==1.2.3 --hash=sha256:" + "f" * 64 + "\n", encoding="utf-8")
    return {"WORKSHOP_ENABLED_CASES": cases, "LOADGEN_MODE": "load", "DBOPS_MYSQL": str(client),
            "PYMYSQL_REQUIREMENTS": str(req), "PYMYSQL_TARGET": str(tmp_path / "deps"),
            "LOADGEN_STATUS_DIR": str(tmp_path / "status"), "PIP_LOG": str(tmp_path / "pip.log"), "PIP_RC": str(rc)}


def test_pip_failure_is_fixed_message_fail_closed_before_waiting(tmp_path):
    env = pip_env(tmp_path, "07", 1)
    r = run(PIP_FAKE + "main", script="mysql-loadgen.sh", env=env)
    assert r.returncode != 0
    assert "부하 시작 실패: PyPI 접근 필요" in r.stderr.splitlines()
    assert "waiting for mysql" not in r.stdout + r.stderr
    assert "secret" not in r.stdout + r.stderr and "pypi.internal" not in r.stdout + r.stderr
    assert "PyMySQL install failed" not in r.stdout + r.stderr


def test_pip_install_is_bounded_and_uncached(tmp_path):
    env = pip_env(tmp_path, "07", 0)
    run(PIP_FAKE + "ensure_pymysql", script="mysql-loadgen.sh", env=env)
    args = (tmp_path / "pip.log").read_text(encoding="utf-8").split()
    assert "--no-cache-dir" in args and "--require-hashes" in args and "--only-binary=:all:" in args
    for opt, val in (("--timeout", "15"), ("--retries", "2")):
        assert args[args.index(opt) + 1] == val


def test_none_idle_never_runs_pip(tmp_path):
    env = pip_env(tmp_path, "none", 1)
    r = run(PIP_FAKE + "main", script="mysql-loadgen.sh", env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not (tmp_path / "pip.log").exists()


# ───────────────────────────── 스크립트 전체 ─────────────────────────────

@pytest.mark.parametrize("script", SCRIPTS)
def test_loadgen_bash_syntax(script):
    if not BASH:
        pytest.skip("GNU Bash unavailable")
    r = _run_argv([BASH, "-n", str(LOAD / script)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def shell_code(text):
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


@pytest.mark.parametrize("script", SCRIPTS)
def test_no_script_can_drop_or_reset_database_objects(script):
    code = shell_code((LOAD / script).read_text(encoding="utf-8"))
    for word in ("DROP ", "TRUNCATE", "DELETE FROM", "WORKSHOP_RESET", "pg_terminate_backend"):
        assert word not in code, word


def test_db_failures_are_not_silently_discarded():
    for script, client in (("mysql-loadgen.sh", "MYSQLC "), ("pg-loadgen.sh", "PSQL ")):
        block = (LOAD / script).read_text(encoding="utf-8").split("loop_07()", 1)[1].split("\ndone; }", 1)[0]
        assert "join_sessions" in block and "return 1" in block
        for line in block.splitlines():
            if client in line:
                assert "2>" not in line, line      # stderr of the sessions stays in the pod log


# ───────────────────────────── 관리자 initContainer (pg-loadgen-init.sh) ─────────────────────────────

PG_INIT_PASSWORD = "0123456789abcdef" * 3
PG_INIT_MOCK = (
    'psql() { local sql="${@: -1}"; printf "%s\\n" "$*" >> "$CAPTURE"; '
    'if [[ "$sql" == - ]]; then cat >> "$CAPTURE.stdin"; return 0; fi; '
    'case "$sql" in *rolsuper*) echo "${ROLE_RISK:-0}";; '
    '*"rolname=\'exporter\'"*) echo "${EXPORTER:-1}";; '
    '*"rolname=\'dbagent_action\'"*) echo "${ACTION:-0}";; esac; return 0; }; ')


def run_pg_init(tmp_path, cases="07", **env):
    if not BASH:
        pytest.skip("GNU Bash required, set GIT_BASH")
    capture = tmp_path / "init.log"
    e = dict(os.environ, PGHOST="offline.invalid", PGUSER="mock", PGPASSWORD="unused",
             PG_LOADGEN_PASSWORD=PG_INIT_PASSWORD, WORKSHOP_ENABLED_CASES=cases,
             WORKSHOP_STATE_DIR=(tmp_path / "state").as_posix(), CAPTURE=capture.as_posix())
    e.update(env)
    r = _run_argv([BASH, "--noprofile", "--norc", "-c", PG_INIT_MOCK + 'source "$1"', "test", str(LOAD / "pg-loadgen-init.sh")],
                       capture_output=True, text=True, encoding="utf-8", env=e, timeout=8)
    calls = capture.read_text(encoding="utf-8") if capture.exists() else ""
    stdin = (tmp_path / "init.log.stdin").read_text(encoding="utf-8") if (tmp_path / "init.log.stdin").exists() else ""
    return r, calls, stdin


@pytest.mark.parametrize("cases,created", [("07", ["workshop_07"]), ("7", ["workshop_07"]), ("all", ["workshop_07"]), ("none", [])])
def test_pg_init_creates_the_role_and_only_the_selected_schema(tmp_path, cases, created):
    r, calls, stdin = run_pg_init(tmp_path, cases=cases)
    assert r.returncode == 0, r.stderr
    assert re.findall(r"CREATE SCHEMA IF NOT EXISTS (\w+);", calls) == created
    assert ("GRANT USAGE, CREATE ON SCHEMA workshop_07 TO workshop_loadgen;" in calls) == bool(created)
    assert ("GRANT USAGE ON SCHEMA workshop_07 TO exporter;" in calls) == bool(created)
    # the role is prepared even with no case selected: the installed Deployment starts with "none"
    assert "CREATE ROLE workshop_loadgen LOGIN" in stdin and "ALTER ROLE workshop_loadgen LOGIN PASSWORD" in stdin
    assert "ALTER ROLE workshop_loadgen RESET statement_timeout;" in stdin
    # the generated password travels on stdin only
    assert PG_INIT_PASSWORD in stdin and PG_INIT_PASSWORD not in calls
    assert "ALTER DEFAULT PRIVILEGES" not in calls + stdin and "GRANT workshop_loadgen TO" not in calls + stdin


@pytest.mark.parametrize("cases", ["11", "01", "07 12", "07;x", " "])
def test_pg_init_refuses_other_cases_before_any_sql(tmp_path, cases):
    r, calls, stdin = run_pg_init(tmp_path, cases=cases)
    assert r.returncode != 0
    assert calls == "" and stdin == ""


def test_pg_init_requires_a_case_selection(tmp_path):
    r, calls, stdin = run_pg_init(tmp_path, cases="")
    assert r.returncode != 0 and "WORKSHOP_ENABLED_CASES must be set" in r.stderr and calls == ""


@pytest.mark.parametrize("password", ["short", "0123456789ABCDEF" * 3, "0123456789abcdef" * 3 + "0", "x'; DROP ROLE y; --" + "a" * 29])
def test_pg_init_rejects_a_password_that_is_not_48_hex(tmp_path, password):
    r, calls, stdin = run_pg_init(tmp_path, PG_LOADGEN_PASSWORD=password)
    assert r.returncode != 0 and "invalid generated loadgen password" in r.stderr
    assert calls == "" and stdin == ""


def test_pg_init_rejects_elevated_loadgen_role_before_password(tmp_path):
    r, calls, stdin = run_pg_init(tmp_path, ROLE_RISK="1")
    assert r.returncode != 0
    assert "unexpected privileges" in r.stderr
    assert stdin == "" and "CREATE SCHEMA" not in calls


@pytest.mark.parametrize("action,granted", [("1", True), ("0", False)])
def test_pg_init_grants_schema_usage_to_dbagent_action_when_it_exists(tmp_path, action, granted):
    r, calls, _ = run_pg_init(tmp_path, ACTION=action)
    assert r.returncode == 0, r.stderr
    assert ("GRANT USAGE ON SCHEMA workshop_07 TO dbagent_action;" in calls) == granted


@pytest.mark.parametrize("name,value,message", [("ACTION", "2", "dbagent_action role lookup failed"),
                                                ("ACTION", "ERROR", "dbagent_action role lookup failed"),
                                                ("EXPORTER", "2", "exporter role lookup failed"),
                                                ("EXPORTER", "1\n1", "exporter role lookup failed")])
def test_pg_init_role_lookup_garbage_fails_before_schema_changes(tmp_path, name, value, message):
    r, calls, _ = run_pg_init(tmp_path, **{name: value})
    assert r.returncode != 0
    assert message in r.stderr
    assert "CREATE SCHEMA" not in calls


def test_pg_init_without_exporter_role_grants_nothing_to_it(tmp_path):
    r, calls, _ = run_pg_init(tmp_path, EXPORTER="0")
    assert r.returncode == 0, r.stderr
    assert "TO exporter" not in calls and "CREATE SCHEMA IF NOT EXISTS workshop_07;" in calls


# ───────────────────────────── 매니페스트 ─────────────────────────────

PLACEHOLDERS = {"MYSQL_WRITER_ENDPOINT": "mysql.invalid", "PG_WRITER_ENDPOINT": "pg.invalid", "DB_MASTER_USERNAME": "admin",
                "WORKSHOP_MYSQL_CASES": "none", "WORKSHOP_PG_CASES": "none", "WORKSHOP_PG_INIT_CASES": "07",
                "MYSQL_REPLICAS": "1", "PG_REPLICAS": "1"}


def rendered_manifest():
    manifest = (LOAD / "load-generator.yaml").read_text(encoding="utf-8")
    assert set(re.findall(r"__([A-Z0-9_]+)__", manifest)) == set(PLACEHOLDERS)
    for token, value in PLACEHOLDERS.items():
        manifest = manifest.replace(f"__{token}__", value)
    return list(yaml.safe_load_all(manifest))


def env_of(container):
    return {e["name"]: e for e in container["env"]}


def test_manifest_renders_to_a_namespace_and_two_idle_deployments():
    namespace, mysql, pg = rendered_manifest()
    assert (namespace["kind"], namespace["metadata"]["name"]) == ("Namespace", "workshop-load")
    assert namespace["metadata"]["labels"] == {"purpose": "workshop-fault-injection"}
    assert [(d["kind"], d["metadata"]["name"], d["spec"]["replicas"]) for d in (mysql, pg)] == [
        ("Deployment", "mysql-load-generator", 1), ("Deployment", "postgresql-load-generator", 1)]
    for deployment in (mysql, pg):
        spec = deployment["spec"]["template"]["spec"]
        assert spec["automountServiceAccountToken"] is False
        runtime = spec["containers"][0]
        assert env_of(runtime)["WORKSHOP_ENABLED_CASES"]["value"] == "none"
        assert runtime["readinessProbe"]["exec"]["command"][-1] == "grep -Eq '^(OK|IDLE) ' /tmp/loadgen-status/health"
        assert {m["name"]: m["mountPath"] for m in runtime["volumeMounts"]}.items() >= {
            "loadgen-scripts": "/loadgen", "scenario-sql": "/scenarios"}.items()


def test_manifest_env_names_are_accepted_by_the_cli():
    import importlib.util
    spec = importlib.util.spec_from_file_location("loadgen_cli_for_manifest_test", ROOT / "tools" / "loadgen.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    for deployment in rendered_manifest()[1:]:
        pod = deployment["spec"]["template"]["spec"]
        for container in [*pod["containers"], *pod.get("initContainers", [])]:
            assert set(env_of(container)) <= cli.ENV_ALLOWED, container["name"]


def test_pg_admin_secret_only_in_init_container():
    _, mysql, pg = rendered_manifest()
    pod = pg["spec"]["template"]["spec"]
    init, runtime = pod["initContainers"][0], pod["containers"][0]
    assert env_of(init)["PGUSER"]["value"] == "admin"
    assert env_of(init)["PGPASSWORD"]["valueFrom"]["secretKeyRef"] == {"name": "workshop-loadgen-db", "key": "pg-password"}
    assert env_of(init)["PG_LOADGEN_PASSWORD"]["valueFrom"]["secretKeyRef"]["key"] == "pg-loadgen-password"
    # the idle Deployment prepares the empty schema of case 07 (the admin init container only); the runtime stays idle
    assert env_of(init)["WORKSHOP_ENABLED_CASES"]["value"] == "07"
    assert env_of(runtime)["WORKSHOP_ENABLED_CASES"]["value"] == "none"
    assert env_of(runtime)["PGUSER"]["value"] == "workshop_loadgen"
    assert env_of(runtime)["PGPASSWORD"]["valueFrom"]["secretKeyRef"]["key"] == "pg-loadgen-password"
    assert "PG_LOADGEN_PASSWORD" not in env_of(runtime)
    mysql_pod = mysql["spec"]["template"]["spec"]
    assert "initContainers" not in mysql_pod
    assert env_of(mysql_pod["containers"][0])["MYSQL_PWD"]["valueFrom"]["secretKeyRef"] == {
        "name": "workshop-loadgen-db", "key": "mysql-password"}
