# -*- coding: utf-8 -*-
"""E2E4-M8 오프라인 검증(Workshop 자동 탐색): scripts/db-discovery.sh 의 선택 환경변수 WORKSHOP_SQLSERVER_DATABASE.

AWS·kubectl 을 부르지 않는다. deploy_exporter 의 실제 검사 블록을 그대로 bash 로 실행한다.
  - 비어 있으면 접미사가 없다(종전 DSN, 로그인 기본 DB)
  - 식별자 문자만 허용하고, 그 밖의 값은 return 1 (installer/deploy.sh·discovery.sh 와 같은 규칙)
  - SQL Server 가 아닌 엔진은 값과 무관하게 접미사가 없다
  - 검사는 Secret 생성보다 먼저이고, sql_exporter 두 DSN(ConfigMap·SQLEXPORTER_TARGET_DSN)이 같은 접미사를 쓴다

  python3 scripts/tests/sqlserver_workshop_dsn_database_test.py
"""
import os
import re
import shutil
import subprocess
import sys

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
DISC = os.path.join(REPO, "scripts", "db-discovery.sh")
failures, checks = [], [0]
BAD_NAMES = ("pay&encrypt=false", "a b", "x?y", "x#y", "x%26y", "x/y", "-lead", ".lead", "a'b", "x" * 129)


def _run_argv(argv, **kwargs):
    """Run a test-built argv list via subprocess.run (list form only, never a shell string).

    Every argv in this file is assembled from fixed test values and repository paths.
    """
    if isinstance(argv, (str, bytes)):
        raise TypeError("argv must be a sequence of arguments, not a command string")
    positional = [argv]
    return subprocess.run(*positional, **kwargs)



def check(cond, msg):
    checks[0] += 1
    if not cond:
        failures.append(msg)
        print("  FAIL", msg)


def sq(value):
    return "'" + value.replace("'", "'\\''") + "'"


def block(text):
    start = text.find('    local _ss_dsn_db=""\n')
    end = text.find("\n    esac\n", start)
    return text[start:end + len("\n    esac\n")] if start >= 0 and end >= 0 else None


def run(text, engine, value):
    body = block(text)
    env_line = f"WORKSHOP_SQLSERVER_DATABASE={sq(value)}\n" if value is not None else ""
    script = ("set -u\nlog_error(){ echo \"E:$*\" >&2; }\n" + env_line +
              f"f(){{\n    local engine={sq(engine)}\n" + body + "    printf '%s' \"${_ss_dsn_db}\"\n}\nf; echo \"|rc=$?\"\n")
    return _run_argv(["bash", "-c", script], capture_output=True, text=True)


def main():
    if not os.path.exists(DISC):
        print("SKIP: scripts/db-discovery.sh 없음(Production 레포)")
        return 0
    if not shutil.which("bash"):
        print("SKIP: bash 필요")
        return 0
    text = open(DISC, encoding="utf-8").read()
    check(block(text) is not None, "db-discovery.sh: E2E4-M8 검사 블록을 찾지 못함")
    if failures:
        return 1
    print("- 허용·거절 규칙")
    for engine in ("sqlserver-ex", "sqlserver-se", "sqlserver-ee", "sqlserver-web"):
        for value, out, rc in ((None, "", 0), ("", "", 0), ("payments", "&database=payments", 0),
                               ("App_DB-2.v1", "&database=App_DB-2.v1", 0), ("x" * 128, "&database=" + "x" * 128, 0)):
            r = run(text, engine, value)
            check(r.stdout == f"{out}|rc={rc}\n", f"{engine} {str(value)[:20]!r}: {r.stdout!r} {r.stderr[-200:]}")
    for bad in BAD_NAMES:
        r = run(text, "sqlserver-se", bad)
        check(r.stdout == "|rc=1\n" and "WORKSHOP_SQLSERVER_DATABASE" in r.stderr, f"거절 {bad[:20]!r}: {r.stdout!r} {r.stderr[-200:]}")
    print("- 다른 엔진은 접미사 없음")
    for engine in ("aurora-mysql", "postgres", "aurora-postgresql", "mysql"):
        r = run(text, engine, "payments")
        check(r.stdout == "|rc=0\n", f"{engine}: {r.stdout!r}")
        r = run(text, engine, "bad&x")
        check(r.stdout == "|rc=0\n", f"{engine}: SQL Server 아닌 엔진은 값 검사로 실패하지 않음 {r.stdout!r}")
    print("- 순서와 두 DSN")
    fn = re.search(r"^deploy_exporter\(\) \{\n.*?^\}\n", text, re.S | re.M)
    body = fn.group(0) if fn else ""
    i_chk, i_sec = body.find('local _ss_dsn_db=""'), body.find('kubectl create secret generic "$SECRET_NAME"')
    check(0 <= i_chk < i_sec, f"검사가 Secret 생성보다 먼저 ({i_chk}, {i_sec})")
    tail = "?encrypt=true&trustservercertificate=true${_ss_dsn_db}"
    check(body.count(tail) == 2, f"sql_exporter DSN 2곳(ConfigMap·SQLEXPORTER_TARGET_DSN)이 같은 접미사 사용: {body.count(tail)}")
    check("sqlserver://" in body and body.count("sqlserver://") == 2, "sqlserver DSN 은 2곳뿐")
    print(f"\n{checks[0] - len(failures)}/{checks[0]} checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
