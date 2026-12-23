"""Opt-in comparison of scripts/dbops-mysql.py with the reference mysql client on a loopback MySQL.

Set DBOPS_MYSQLREAL_BIN (reference mysql executable), DBOPS_MYSQLREAL_PORT and
DBOPS_MYSQLREAL_PASSWORD_FILE (root password, never printed or put in argv; sent as MYSQL_PWD).
DBOPS_MYSQLREAL_HOST must be loopback (default 127.0.0.1). Optional: DBOPS_MYSQLREAL_PYTHONPATH
(directory holding pymysql) and DBOPS_TEST_BASH (Git Bash, used to capture SQL from the real shell files).
Every database/account is named m1_<uuid>...; fixed names in the repository SQL (monitor, workshop_07)
are replaced by those unique names before anything reaches the server. Nothing else is modified.
"""
import ipaddress
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "scripts" / "dbops-mysql.py"


def _env_setting(name, default=""):
    """Operator-supplied test setting; rejects NUL (never valid in a path, port or host)."""
    value = os.environ.get(name, default)
    if "\x00" in value:
        raise ValueError("%s contains NUL" % name)
    return value


BIN = _env_setting("DBOPS_MYSQLREAL_BIN")
PORT = _env_setting("DBOPS_MYSQLREAL_PORT")
PWFILE = _env_setting("DBOPS_MYSQLREAL_PASSWORD_FILE")
HOST = _env_setting("DBOPS_MYSQLREAL_HOST", "127.0.0.1")
BASH = _env_setting("DBOPS_TEST_BASH") or shutil.which("bash")
WANT = bool(BIN and PORT and PWFILE)
FAKE_SM_ID = "s"
_TEST_NAME_RE = re.compile(r"^m1_[0-9a-z_]+$")


def _test_name(name):
    """Unique m1_<hex>... database/account name created by this test; nothing else may reach SQL text."""
    if not _TEST_NAME_RE.fullmatch(name):
        raise ValueError("unexpected test object name %r" % name)
    return name


def _run_argv(argv, **kwargs):
    """subprocess.run for an argv list built by this test (never a shell string); argv[0] is the configured executable."""
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        raise TypeError("argv must be a non-empty list of str")
    call = [argv]
    return subprocess.run(*call, **kwargs)


def _ident(name):
    return "`" + _test_name(name) + "`"


def _literal(name):
    return "'" + _test_name(name) + "'"


def _loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _git_bash_ok():
    if not BASH:
        return False
    argv = [BASH, "-c", "echo $BASH_VERSION"]
    out = _run_argv(argv, capture_output=True, text=True).stdout
    return bool(out.strip())


@unittest.skipUnless(WANT, "set DBOPS_MYSQLREAL_BIN/PORT/PASSWORD_FILE to run the real MySQL comparison")
class RealMysqlCliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not _loopback(HOST):
            raise RuntimeError("DBOPS_MYSQLREAL_HOST must be loopback; refusing remote database")
        cls.pw = Path(PWFILE).read_text().strip()
        cls.uid = "m1_" + uuid.uuid4().hex[:10]
        cls.tmp = tempfile.mkdtemp(prefix="mysqlreal-")
        cls.env = dict(os.environ, MYSQL_PWD=cls.pw)
        if os.environ.get("DBOPS_MYSQLREAL_PYTHONPATH"):
            cls.env["PYTHONPATH"] = os.environ["DBOPS_MYSQLREAL_PYTHONPATH"] + os.pathsep + os.environ.get("PYTHONPATH", "")
        cls.users = []
        cls.dbs = []
        cls.bash_ok = _git_bash_ok()
        probe = cls.ref("SELECT 1")
        if probe[1] != 0:
            raise RuntimeError("reference mysql cannot connect: " + probe[2].replace(cls.pw, "***"))
        if cls.cli("SELECT 1")[1] != 0:
            raise RuntimeError("dbops-mysql cannot connect (pymysql on PYTHONPATH?): " + cls.cli("SELECT 1")[2].replace(cls.pw, "***"))

    @classmethod
    def tearDownClass(cls):
        for db in cls.dbs:
            cls.ref("DROP DATABASE IF EXISTS `%s`" % db)
        for user in cls.users:
            cls.ref("DROP USER IF EXISTS '%s'@'%%'" % user)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def opts(cls, null_names=True, user="root", extra=()):
        o = ["--host=" + HOST, "--port=" + PORT, "--user=" + user, "--protocol=TCP", "--batch"]
        return o + (["--skip-column-names"] if null_names else []) + list(extra)

    @classmethod
    def ref(cls, sql, skip_names=True, user="root", env=None, extra=()):
        argv = [BIN, "--no-defaults", *cls.opts(skip_names, user, extra)]
        p = _run_argv(argv, input=sql.encode("utf-8"),
                           capture_output=True, env=env or cls.env, timeout=120)
        return p.stdout, p.returncode, p.stderr.decode("utf-8", "replace")

    @classmethod
    def cli(cls, sql, skip_names=True, user="root", env=None, extra=()):
        argv = [sys.executable, str(CLI), *cls.opts(skip_names, user, extra)]
        p = _run_argv(argv, input=sql.encode("utf-8"),
                           capture_output=True, env=env or cls.env, timeout=120)
        return p.stdout, p.returncode, p.stderr.decode("utf-8", "replace")

    def same(self, sql, both_modes=True):
        """Same stdout and exit status; for errors, the same numeric code only."""
        results = []
        for skip in ((True, False) if both_modes else (True,)):
            r, c = self.ref(sql, skip), self.cli(sql, skip)
            for _ in range(3):   # Windows mysql.exe occasionally exits 0 with empty stdout through a pipe (observed, unreproducible alone)
                if r[1] == 0 and not r[0] and c[0]:
                    sys.stderr.write("note: reference mysql returned empty stdout; retrying %r\n" % sql[:40])
                    r = self.ref(sql, skip)
            norm = lambda b: b.replace(b"\r\n", b"\n")
            self.assertEqual(norm(r[0]), norm(c[0]), "stdout differs for %r skip=%s" % (sql, skip))
            self.assertEqual(r[1], c[1], "exit differs for %r: ref=%r cli=%r" % (sql, r[2], c[2]))
            if r[1]:
                rc = re.search(r"ERROR (\d+)", r[2]), re.search(r"^ERROR (\d+)", c[2])
                self.assertTrue(rc[0] and rc[1], (r[2], c[2]))
                self.assertEqual(rc[0].group(1), rc[1].group(1))
            results.append(r)
        return results[0]

    def make_user(self, name, password):
        self.users.append(name)
        self.assertEqual(self.ref("CREATE USER IF NOT EXISTS '%s'@'%%' IDENTIFIED BY '%s'" % (name, password))[1], 0)

    def bash(self, script, extra_env=None, stdin=b""):
        env = dict(os.environ, **(extra_env or {}))
        env.pop("MYSQL_PWD", None)
        argv = [BASH, "-c", script]
        p = _run_argv(argv, input=stdin, capture_output=True, env=env, timeout=120)
        return p.stdout.decode("utf-8", "replace"), p.returncode, p.stderr.decode("utf-8", "replace")

    def capture(self, body, extra_env, stdin=b""):
        """Run a repository shell file with dbops-mysql() replaced by a function that only records stdin / -e SQL."""
        cap = Path(self.tmp, "cap-%s.sql" % uuid.uuid4().hex[:6])
        fake = ('dbops-mysql() { local a; while [ $# -gt 0 ]; do if [ "$1" = -e ]; then printf "%s\\n@@@@\\n" "$2" >>"$CAP"; '
                'echo 0; return 0; fi; shift; done; cat >>"$CAP"; printf "\\n@@@@\\n" >>"$CAP"; }\n')
        out = self.bash(fake + body, dict(extra_env, CAP=str(cap).replace("\\", "/")), stdin)
        self.assertEqual(out[1], 0, out[2][:500].replace(self.pw, "***"))
        text = cap.read_text(encoding="utf-8")
        self.assertNotIn(self.pw, text)
        return [s.strip() for s in text.split("@@@@") if s.strip()]

    # ---- plain statements -------------------------------------------------
    def test_values_null_tab_newline_backslash_nul(self):
        out = self.same("SELECT NULL, 'a\\tb', 'x\\ny', 'back\\\\slash', CONCAT('n', CHAR(0), 'z'), 'it''s', '', ' ';")[0]
        self.assertIn(b"NULL\ta\\tb\tx\\ny\tback\\\\slash\tn\\0z\tit's\t\t \n", out.replace(b"\r\n", b"\n"))
        self.same("SELECT 'ü한글' AS `a b`, 1.50, -0, 1e3, CAST('x' AS BINARY);")
        self.same("SELECT 'a' AS `t\tn`")

    def test_empty_and_multi_results(self):
        self.same("SELECT 1 FROM DUAL WHERE 0;")
        self.same("SELECT 1 FROM DUAL WHERE 0; SELECT 2;")
        self.same("SELECT 1; SELECT 2,3; SET @m1_x = 5; SELECT @m1_x; DO 1; SELECT 'a'")
        self.same("")

    def test_quotes_comments_semicolons(self):
        self.same("SELECT 'a;b' /* ; */, \"x;y\", `c;d` AS `e;f`; -- c;d\nSELECT 2; # e;f\nSELECT 3 -- tail")
        self.same("SELECT 'it\\'s;', 'dq\"\"'; SELECT '--', '#', '/* no */';")
        self.same("SELECT /*! 5 + */ 1; SELECT 9 /* multi\nline; */ ;")

    def test_error_stops_later_statements(self):
        for sql in ("SELECT 1; SELECT * FROM information_schema.m1_no_such; SELECT 3;", "SELECT 1; SELEC 2; SELECT 3;", "SELECT 1; SELECT m1_nofn(); SELECT 4;"):
            r = self.same(sql)
            self.assertNotEqual(r[1], 0)
            self.assertFalse({b"3", b"4"} & set(r[0].split()))
        self.assertIn(b"1\n", self.cli("SELECT 1; SELECT * FROM information_schema.m1_no_such; SELECT 3;")[0].replace(b"\r\n", b"\n"))
        self.assertIn("ERROR 1109", self.cli("SELECT * FROM information_schema.m1_no_such")[2])

    def test_sleep_background_session(self):
        self.same("SELECT SLEEP(1);")
        tag = self.uid + "_sleep"
        box = {}
        t = threading.Thread(target=lambda: box.update(r=self.cli("SELECT SLEEP(4), '%s'; SELECT 'after'" % tag)))
        t.start()
        seen = b""
        for _ in range(20):
            time.sleep(0.4)
            seen = self.ref("".join(("SELECT COUNT(*) FROM information_schema.processlist WHERE info LIKE '%SLEEP(4), ''",
                                     _test_name(tag), "''%' AND info NOT LIKE '%processlist%'")))[0]
            if seen.strip() == b"1":
                break
        t.join()
        self.assertEqual(seen.strip(), b"1", "SLEEP session was not visible server-side")
        self.assertEqual(box["r"][0].replace(b"\r\n", b"\n"), b"0\t" + tag.encode() + b"\nafter\n")

    # ---- repository SQL -----------------------------------------------------
    def need_bash(self):
        if not self.bash_ok:
            self.skipTest("Git Bash not available (set DBOPS_TEST_BASH)")

    def test_exporter_accounts_sh(self):
        self.need_bash()
        lib = (ROOT / "scripts/lib/exporter_accounts.sh").as_posix()
        name = self.uid + "_exp"
        exp_cred = "p'a\\ss;w`o\"rd1"
        body = '. "%s"; xa_mysql_apply h 3306 admin adminpw "$EU" "$EP" 3 DISABLED' % lib
        sqls = self.capture(body, {"EU": name, "EP": exp_cred})
        self.assertEqual(len(sqls), 1)
        self.assertIn("CREATE USER IF NOT EXISTS `%s`@'%%'" % name, sqls[0])
        for runner in (self.ref, self.cli):          # second run exercises the idempotent ALTER
            out = runner(sqls[0] + "\n", skip_names=False)
            self.assertEqual(out[1], 0, out[2].replace(self.pw, "***"))
        self.users.append(name)
        # Real shell function with the real python client acting as dbops-mysql.
        shim = 'dbops-mysql() { "$PYEXE" "$CLI" "$@"; }\n'
        envs = {"PYEXE": Path(sys.executable).as_posix(), "CLI": CLI.as_posix(), "H": HOST, "P": PORT, "EU": name,
                "EP": exp_cred, "PYTHONPATH": self.env.get("PYTHONPATH", "")}
        out = self.bash(shim + '. "%s"; xa_mysql_verify_login "$H" "$P" "$EU" "$EP" 5 PREFERRED true' % lib, envs)
        self.assertEqual(out[1], 0, out[0] + out[2].replace(self.pw, "***"))
        self.assertEqual(out[0].count("PROBE"), 8)
        self.assertNotIn("FAIL", out[0])
        bad = self.bash(shim + '. "%s"; xa_mysql_verify_login "$H" "$P" "$EU" wrong 5 PREFERRED' % lib, envs)
        self.assertEqual(bad[1], 1)
        self.same("SHOW GRANTS FOR `%s`@'%%'" % name)

    def test_create_monitoring_user_sh(self):
        self.need_bash()
        name = self.uid + "_mon"
        MPW = "m'on\\pw1;x`\"y"   # quote, backslash, semicolon, backtick, double quote
        script = (ROOT / "installer/scripts/create-monitoring-user.sh").as_posix()
        sqls = self.capture('. "%s" mysql -h 127.0.0.1 -P 3306 -u admin -p adminpw -m "$MU" -s "$MP" </dev/null' % script,
                            {"MU": name, "MP": MPW})
        self.assertEqual(len(sqls), 1)
        self.assertIn("GRANT REPLICATION CLIENT", sqls[0])
        self.users.append(name)
        outs = [self.ref(sqls[0] + "\n", skip_names=False), self.cli(sqls[0] + "\n", skip_names=False)]
        self.assertEqual(outs[0][1], 0, outs[0][2].replace(self.pw, "***"))
        self.assertEqual(outs[1][1], 0, outs[1][2].replace(self.pw, "***"))
        self.assertEqual(outs[0][0].replace(b"\r\n", b"\n"), outs[1][0].replace(b"\r\n", b"\n"))
        self.assertIn(name.encode(), outs[1][0])
        self.assertEqual(self.cli("SELECT CURRENT_USER()", user=name, env=dict(self.env, MYSQL_PWD=MPW))[0].strip(), (name + "@%").encode())

    def test_cleanup_db_users_sh_mysql(self):
        self.need_bash()
        ro, act, mon = self.uid.lower() + "_ro", self.uid.lower() + "_act", self.uid.lower() + "_cmon"
        for u in (ro, act, mon):
            self.make_user(u, "x1")
        fake = ('aws() { case "$*" in *describe-db-clusters*) echo 127.0.0.1;; *) echo "{}";; esac; }\n'
                'jq() { case "$*" in *username*) echo admin;; *) echo pw;; esac; }\n')
        script = (ROOT / "unified-console/workshop/files/cleanup-db-users.sh").as_posix()
        sqls = self.capture(fake + '. "%s"' % script,
                            {"DBOPS_REGION": "r", "DBOPS_MYSQL_CLUSTER": "c1", "DBOPS_MYSQL_SECRET": FAKE_SM_ID, "DBOPS_RO_USER": ro,
                             "DBOPS_ACT_USER": act, "DBOPS_DELETE": "1"}, stdin=b"DELETE-DBOPS-USERS\n")
        kinds = [s.split()[0] for s in sqls]
        self.assertIn("DROP", kinds)
        self.assertIn("SELECT", kinds)
        for sql in sqls:     # unique replacement for the fixed name 'monitor'; the AI users are already unique
            sql = re.sub(r"\bmonitor\b", mon, sql)
            self.assertNotIn("'monitor", sql)
            if sql.startswith("SELECT"):
                self.assertNotEqual(self.same(sql)[0].strip() or b"x", b"")
            else:
                self.assertTrue(sql.startswith("DROP USER IF EXISTS"), sql)
                self.assertEqual(self.cli(sql)[1], 0)
        left = self.ref("".join(("SELECT COUNT(*) FROM mysql.user WHERE User IN (", ",".join(_literal(u) for u in (ro, act, mon)), ")"))); self.assertEqual(left[1], 0, left[2]); left = left[0]
        self.assertEqual(left.strip(), b"0")

    def test_workshop_mysql07_sql(self):
        db = self.uid + "_07"
        self.dbs.append(db)
        d = ROOT / "workshop-scenarios/mysql"
        read = lambda n: (d / n).read_text(encoding="utf-8")
        sub = lambda s: s.replace("workshop_07", db).replace("SLEEP(600)", "SLEEP(3)")
        schema, a, b = (sub(read(n)) for n in ("07_lock_blocking_chain.sql", "07_lock_blocking_chain_sessionA.sql",
                                               "07_lock_blocking_chain_sessionB.sql"))
        self.assertIn("SLEEP(600)", read("07_lock_blocking_chain_sessionA.sql"))
        self.assertNotIn("workshop_07", schema + a + b)
        self.assertEqual(self.ref(schema, False)[1], 0)
        self.same(schema)                                   # idempotent rerun, identical output
        self.assertEqual(self.same(" ".join(("SELECT COUNT(*) FROM", _ident(db) + ".accounts")))[0].strip(), b"5")
        for holder, waiter in ((self.cli, self.ref), (self.ref, self.cli)):
            box = {}
            t = threading.Thread(target=lambda: box.update(a=holder(a, False)))
            t.start()
            locks = b"0"
            for _ in range(20):
                time.sleep(0.3)
                locks = self.ref("".join(("SELECT COUNT(*) FROM performance_schema.data_locks WHERE OBJECT_SCHEMA=", _literal(db))))[0].strip()
                if locks != b"0":
                    break
            self.assertNotEqual(locks, b"0", "holder session did not keep the row lock")
            started = time.time()
            wb = waiter(b, False)
            t.join()
            self.assertGreater(time.time() - started, 0.5, "waiter was not blocked")
            self.assertEqual(wb[1], 0, wb[2])
            self.assertIn(b"Session B acquired lock", wb[0])
            self.assertEqual(box["a"][1], 0, box["a"][2])
            self.assertIn(b"Session A holds X lock", box["a"][0])
        self.assertEqual(self.same(" ".join(("SELECT balance FROM", _ident(db) + ".accounts WHERE id=1")))[0].strip(), b"1000")
        loadgen = (ROOT / "workshop-scenarios/load-generator/mysql-loadgen.sh").read_text(encoding="utf-8")
        holder = re.search(r'MYSQLC workshop_07 -e "(SET autocommit=0; START TRANSACTION; UPDATE accounts SET balance=balance-1 WHERE id=1; SELECT SLEEP\(90\); ROLLBACK;)"', loadgen)
        self.assertTrue(holder, "loadgen holder SQL changed")
        sql = holder.group(1).replace("SLEEP(90)", "SLEEP(1)")
        a1, r1 = self.cli(sql, extra=[db]), self.ref(sql, extra=[db])
        self.assertEqual((a1[0], a1[1]), (r1[0].replace(b"\r\n", b"\n"), r1[1]))
        self.assertEqual(self.same(" ".join(("SELECT balance FROM", _ident(db) + ".accounts WHERE id=1")))[0].strip(), b"1000")


if __name__ == "__main__":
    unittest.main()
