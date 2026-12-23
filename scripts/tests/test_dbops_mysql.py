"""Offline contract checks for the narrow, noninteractive MySQL client."""
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import sys
import types
import unittest
from unittest.mock import patch

CLIENT = Path(__file__).resolve().parents[1] / "dbops-mysql.py"
spec = importlib.util.spec_from_file_location("dbops_mysql", CLIENT)
client = importlib.util.module_from_spec(spec)
spec.loader.exec_module(client)

FAKE_DB_CRED = "secret"
SENTINEL_CRED = "private-sentinel"


def _run_argv(argv, **kwargs):
    """subprocess.run for an argv list built by this test (never a shell string)."""
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        raise TypeError("argv must be a non-empty list of str")
    call = [argv]
    return subprocess.run(*call, **kwargs)


class FakeCursor:
    def __init__(self):
        self.description = None
        self.executed = []
        self.rows = []
        self.index = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql):
        self.executed.append(sql)
        if "INVALID" in sql:
            raise ValueError(1064, "syntax error")
        if sql.strip().startswith("SELECT"):
            self.description = [("first",), ("second",)]
            self.rows = [(None, "a\tb\n\\\0"), ("", "ok")]
        else:
            self.description = None
            self.rows = []
        self.index = 0

    def fetchone(self):
        if self.index >= len(self.rows):
            return None
        row = self.rows[self.index]
        self.index += 1
        return row

    def nextset(self):
        return None


class FakeConnection:
    def __init__(self):
        self.cursor_obj = FakeCursor()
        self.closed = False

    def cursor(self):
        return self.cursor_obj

    def close(self):
        self.closed = True


class FakeDriver:
    converters = types.SimpleNamespace(through=str, conversions={1: str, "str": str})
    cursors = types.SimpleNamespace(SSCursor=object())

    def __init__(self):
        self.connection = FakeConnection()
        self.kwargs = None

    def connect(self, **kwargs):
        self.kwargs = kwargs
        return self.connection


class SqlInputTests(unittest.TestCase):
    def test_comments_identifiers_escaped_and_doubled_quotes(self):
        sql = "SELECT 'a;\\\'b', `col;name`, \"double;name\"; -- trailing;\n" \
              "SELECT 'x'';y', \"z\"\";q\"; # ;\n" \
              "SELECT /* ; hidden */ 3; SELECT /*!80000 4; */ 5;"
        parts = list(client.statements(sql))
        self.assertEqual(len(parts), 4)
        self.assertIn("`col;name`", parts[0])
        self.assertNotIn("trailing", " ".join(parts))
        self.assertIn("/*!80000 4; */", parts[3])

    def test_ignore_empty_comments_and_reject_unsupported_delimiter(self):
        self.assertEqual(list(client.statements("/* ; */ -- a;\n#b;\n")), [])
        with self.assertRaisesRegex(client.InputError, "DELIMITER"):
            list(client.statements("SELECT 1; -- a\n DELIMITER //; SELECT 2;"))
        with self.assertRaisesRegex(client.InputError, "unterminated"):
            list(client.statements("SELECT /*"))

    def test_mysql_batch_escaping(self):
        self.assertEqual(client.batch_value(None), "NULL")
        self.assertEqual(client.batch_value("\t\n\0\\"), r"\t\n\0\\")
        self.assertEqual(client.batch_value(b"bytes\t"), r"bytes\t")
        self.assertEqual(client.batch_value(""), "")


class OptionTests(unittest.TestCase):
    def test_short_long_and_positional(self):
        options = client.parse_args(["-h", "127.0.0.1", "-P", "3307", "-u", "u", "--protocol=TCP",
                                     "-B", "-N", "-s", "--unbuffered", "--connect-timeout=12",
                                     "--ssl-mode=DISABLED", "--no-defaults", "-e", "SELECT 1", "db"])
        self.assertEqual((options.host, options.port, options.user, options.database), ("127.0.0.1", 3307, "u", "db"))
        self.assertEqual((options.batch, options.skip_column_names, options.silent, options.execute),
                         (True, True, 1, "SELECT 1"))
        self.assertEqual(client.parse_args(["--host=localhost", "--port=3306"]).ssl_mode, "PREFERRED")

    def test_reject_unknown_password_options_protocol_and_invalid_tls(self):
        for args in (["--password=secret-sentinel"], ["-psecret-sentinel"], ["--hostile=x"],
                     ["--protocol=SOCKET"], ["--ssl-mode=VERIFY_CA"],
                     ["--ssl-mode=VERIFY_IDENTITY"], ["--ssl-mode=PREFERRED", "--ssl-ca=/ca"],
                     ["--ssl-mode=DISABLED", "--ssl-ca=/ca"], ["--port=0"], ["--connect-timeout=0"],
                     ["db", "another"]):
            with self.subTest(args=args), self.assertRaises(SystemExit) as out, patch("sys.stderr", new_callable=io.StringIO) as error:
                client.parse_args(args)
            self.assertEqual(out.exception.code, 2)
            self.assertNotIn("secret-sentinel", error.getvalue())

    def test_tls_modes_no_verify_without_ca(self):
        fake = FakeDriver()
        for mode in ("DISABLED", "PREFERRED", "REQUIRED", "VERIFY_CA", "VERIFY_IDENTITY"):
            args = ["--ssl-mode=" + mode] + (["--ssl-ca=/path/ca.pem"] if mode.startswith("VERIFY_") else [])
            kwargs = client.connection_options(client.parse_args(args), fake, {"MYSQL_PWD": FAKE_DB_CRED})
            self.assertEqual(kwargs["password"], "secret")
            if mode == "DISABLED":
                self.assertTrue(kwargs["ssl_disabled"])
            elif mode == "PREFERRED":
                self.assertNotIn("ssl", kwargs)
                self.assertNotIn("ssl_disabled", kwargs)
            else:
                self.assertEqual(kwargs["ssl"]["check_hostname"], mode == "VERIFY_IDENTITY")
        self.assertEqual(client.connection_options(client.parse_args(["-N"]), fake, {})["autocommit"], True)


class ExecutionTests(unittest.TestCase):
    def run_client(self, argv, sql="", password=SENTINEL_CRED):
        driver = FakeDriver()
        stdout, stderr = io.StringIO(), io.StringIO()
        code = client.main(argv, stdin=io.StringIO(sql), stdout=stdout, stderr=stderr,
                           driver=driver, environ={"MYSQL_PWD": password})
        self.assertNotIn(password, stdout.getvalue() + stderr.getvalue())
        return code, stdout.getvalue(), stderr.getvalue(), driver

    def test_multiple_queries_and_batch_header(self):
        code, out, err, driver = self.run_client(["-h", "localhost", "--batch"], "SELECT 1; UPDATE t SET a=1; SELECT 2")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(driver.connection.cursor_obj.executed, ["SELECT 1", "UPDATE t SET a=1", "SELECT 2"])
        self.assertEqual(out, "first\tsecond\nNULL\ta\\tb\\n\\\\\\0\n\tok\n" * 2)
        self.assertTrue(driver.connection.closed)

    def test_no_header_and_stop_on_first_error(self):
        code, out, err, driver = self.run_client(["-N", "--unbuffered"], "SELECT 1; INVALID; SELECT 2;")
        self.assertEqual(code, 1)
        self.assertTrue(out.startswith("NULL\t"))
        self.assertEqual(driver.connection.cursor_obj.executed, ["SELECT 1", "INVALID"])
        self.assertRegex(err, r"^ERROR 1064 \(HY000\) syntax error\n$")
        self.assertTrue(driver.connection.closed)

    def test_error_redaction_and_noninteractive_mode(self):
        self.assertEqual(client.error_line(ValueError(1045, "private-sentinel access denied"), "private-sentinel"),
                         "ERROR 1045 (HY000) [REDACTED] access denied")
        tty = io.StringIO()
        tty.isatty = lambda: True
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(client.main([], stdin=tty, stdout=out, stderr=err, driver=FakeDriver()), 2)
        self.assertIn("interactive mode is not supported", err.getvalue())

    def test_rsa_auth_without_tls_fails_closed(self):
        class AuthErrorDriver(FakeDriver):
            def connect(self, **kwargs):
                raise RuntimeError("'cryptography' package is required for sha256_password or caching_sha2_password")

        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(client.main(["--ssl-mode=DISABLED", "-e", "SELECT 1"],
                                     stdin=io.StringIO(""), stdout=out, stderr=err,
                                     driver=AuthErrorDriver(), environ={"MYSQL_PWD": SENTINEL_CRED}), 1)
        self.assertIn("enable server TLS", err.getvalue())
        self.assertNotIn("private-sentinel", err.getvalue())

    def test_non_tls_full_auth_fails_with_actionable_message(self):
        class AuthErrorDriver(FakeDriver):
            def connect(self, **kwargs):
                raise AttributeError("NoneType has no attribute is_auth_switch_request")

        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(client.main(["--ssl-mode=DISABLED", "-e", "SELECT 1"],
                                     stdin=io.StringIO(""), stdout=out, stderr=err,
                                     driver=AuthErrorDriver(), environ={"MYSQL_PWD": SENTINEL_CRED}), 1)
        self.assertIn("enable server TLS", err.getvalue())
        self.assertNotIn("private-sentinel", err.getvalue())
        self.assertNotIn("NoneType", err.getvalue())

    def test_password_never_in_subprocess_argv_or_log(self):
        env = dict(os.environ, MYSQL_PWD=SENTINEL_CRED)
        argv = [sys.executable, str(CLIENT), "--password=private-sentinel"]
        done = _run_argv(argv,
                              input="", text=True, capture_output=True, env=env, timeout=15)
        self.assertEqual(done.returncode, 2)
        self.assertNotIn("private-sentinel", done.stderr + done.stdout)


if __name__ == "__main__":
    unittest.main()
