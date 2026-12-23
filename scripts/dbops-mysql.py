#!/usr/bin/env python3
"""Noninteractive MySQL batch client for the repository's automation."""
import argparse
import getpass
import os
import re
import ssl
import sys


class InputError(ValueError):
    pass


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "dbops-mysql: unsupported or invalid arguments; use --help; passwords require MYSQL_PWD\n")


def parse_args(argv):
    parser = Parser(prog="dbops-mysql", allow_abbrev=False, add_help=False)
    parser.add_argument("--help", action="help")
    parser.add_argument("--host", "-h", default="localhost")
    parser.add_argument("--port", "-P", type=int, default=3306)
    parser.add_argument("--user", "-u", default=getpass.getuser())
    parser.add_argument("--protocol", choices=["TCP"], default="TCP")
    parser.add_argument("--batch", "-B", action="store_true")
    parser.add_argument("--skip-column-names", "-N", action="store_true")
    parser.add_argument("--silent", "-s", action="count", default=0)
    parser.add_argument("--unbuffered", action="store_true")
    parser.add_argument("--execute", "-e")
    parser.add_argument("--connect-timeout", type=int, default=10)
    parser.add_argument("--ssl-mode", choices=["DISABLED", "PREFERRED", "REQUIRED", "VERIFY_CA", "VERIFY_IDENTITY"], default="PREFERRED")
    parser.add_argument("--ssl-ca")
    parser.add_argument("--no-defaults", action="store_true")
    parser.add_argument("database", nargs="?")
    options = parser.parse_args(argv)
    if not 1 <= options.port <= 65535 or not 1 <= options.connect_timeout <= 31536000:
        parser.error("port or timeout out of range")
    if options.ssl_mode.startswith("VERIFY_") and not options.ssl_ca:
        parser.exit(2, "dbops-mysql: VERIFY_CA and VERIFY_IDENTITY require --ssl-ca\n")
    if options.ssl_ca and options.ssl_mode in ("DISABLED", "PREFERRED"):
        parser.exit(2, "dbops-mysql: --ssl-ca requires REQUIRED, VERIFY_CA or VERIFY_IDENTITY\n")
    return options


def statements(text):
    """Split SQL, retaining executable comments but never interpreting client commands."""
    buf = []
    quote = None
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            buf.append(ch)
            if ch == "\\" and quote != "`" and i + 1 < len(text):
                i += 1
                buf.append(text[i])
            elif ch == quote:
                if i + 1 < len(text) and text[i + 1] == quote:
                    i += 1
                    buf.append(text[i])
                else:
                    quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            buf.append(ch)
        elif ch == "#" or (text[i:i + 2] == "--" and (i + 2 == len(text) or text[i + 2].isspace())):
            end = text.find("\n", i)
            i = len(text) if end < 0 else end
            buf.append("\n")
            continue
        elif text[i:i + 2] == "/*":
            end = text.find("*/", i + 2)
            if end < 0:
                raise InputError("unterminated block comment")
            comment = text[i:end + 2]
            buf.append(comment if text[i + 2:i + 3] in ("!", "+") else " ")
            i = end + 2
            continue
        elif ch == ";":
            sql = "".join(buf).strip()
            if sql:
                yield checked_statement(sql)
            buf = []
        else:
            buf.append(ch)
        i += 1
    sql = "".join(buf).strip()
    if sql:
        yield checked_statement(sql)


def checked_statement(sql):
    if re.match(r"(?i)^DELIMITER(?:\s|$)", sql):
        raise InputError("DELIMITER is not supported; provide ordinary SQL statements")
    return sql


def batch_value(value):
    if value is None:
        return "NULL"
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    return str(value).replace("\\", "\\\\").replace("\0", "\\0").replace("\t", "\\t").replace("\n", "\\n")


def connection_options(options, driver, environ):
    kwargs = dict(host=options.host, port=options.port, user=options.user,
                  password=environ.get("MYSQL_PWD", ""), database=options.database,
                  connect_timeout=options.connect_timeout, charset="utf8mb4", autocommit=True,
                  cursorclass=driver.cursors.SSCursor,
                  conv={key: driver.converters.through for key in driver.converters.conversions if isinstance(key, int)})
    if options.ssl_mode == "DISABLED":
        kwargs["ssl_disabled"] = True
    elif options.ssl_mode == "PREFERRED":
        # PyMySQL 1.2.3 negotiates TLS by default, without retrying authentication.
        pass
    else:
        verify = options.ssl_mode.startswith("VERIFY_")
        kwargs["ssl"] = dict(ca=options.ssl_ca if verify else None,
                             check_hostname=options.ssl_mode == "VERIFY_IDENTITY",
                             verify_mode=ssl.CERT_REQUIRED if verify else ssl.CERT_NONE)
    return kwargs


def error_line(error, password):
    code = error.args[0] if error.args and isinstance(error.args[0], int) else 0
    state = getattr(error, "sqlstate", None) or "HY000"
    message = str(error.args[1]) if len(error.args) > 1 else str(error)
    if password:
        for secret in (password, password.replace("\\", "\\\\").replace("'", "\\'")):
            message = message.replace(secret, "[REDACTED]")
    message = " ".join(message.splitlines())
    return f"ERROR {code} ({state}) {message}"


def main(argv=None, *, stdin=None, stdout=None, stderr=None, driver=None, environ=None):
    options = parse_args(sys.argv[1:] if argv is None else argv)
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    environ = os.environ if environ is None else environ
    if options.execute is None and stdin.isatty():
        print("dbops-mysql: interactive mode is not supported; use -e SQL or redirect a SQL file", file=stderr)
        return 2
    password = environ.get("MYSQL_PWD", "")
    connection = None
    try:
        if driver is None:
            import pymysql as driver
        kwargs = connection_options(options, driver, environ)
        sql_input = options.execute if options.execute is not None else stdin.read()
        connection = driver.connect(**kwargs)
        with connection.cursor() as cursor:
            for sql in statements(sql_input):
                cursor.execute(sql)
                while True:
                    if cursor.description:
                        row = cursor.fetchone()
                        if row is not None:
                            if not options.skip_column_names:
                                print("\t".join(str(column[0]) for column in cursor.description), file=stdout, flush=options.unbuffered)
                            while row is not None:
                                print("\t".join(batch_value(value) for value in row), file=stdout, flush=options.unbuffered)
                                row = cursor.fetchone()
                    if not cursor.nextset():
                        break
        return 0
    except InputError as error:
        print("dbops-mysql: " + str(error), file=stderr)
        return 2
    except Exception as error:
        message = error_line(error, password)
        if "cryptography' package is required for sha256_password" in message or (
            options.ssl_mode == "DISABLED" and isinstance(error, AttributeError)
            and "is_auth_switch_request" in str(error)
        ):
            message = ("ERROR 0 (HY000) caching_sha2_password/sha256_password full authentication "
                       "without TLS requires unsupported RSA; enable server TLS and use --ssl-mode=REQUIRED")
        print(message, file=stderr)
        return 1
    finally:
        if connection is not None:
            connection.close()


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
        sys.stderr.reconfigure(encoding="utf-8", newline="\n")
    raise SystemExit(main())
