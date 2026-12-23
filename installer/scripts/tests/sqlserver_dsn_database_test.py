# -*- coding: utf-8 -*-
"""E2E4-M8 오프라인 검증: SQL Server 수집 DSN 의 database 지정.

(1) 정적 설치 deploy.sh 의 선택 키 databases.rds_sqlserver[].database
    실제 deploy_sqlserver_exporters·validate_config 함수를 가짜 kubectl 로 실행한다. AWS·클러스터를 부르지 않는다.
  - validate_config 가 자원 생성 전에 같은 규칙으로 거절한다
  - database 를 비우면 DSN 은 예전과 같다 (로그인 기본 DB, 보통 master)
  - database 를 주면 ConfigMap data_source_name 과 Deployment SQLEXPORTER_TARGET_DSN 둘 다 &database=<이름> 이 붙는다
  - 구분자(& ? # = % / 공백 등)가 든 이름은 거절하고 아무것도 적용하지 않는다
(2) 자동 탐색 auto-discovery/discovery.sh 의 RDS 태그 monitoring:sqlserver-database
  - 실제 is_excluded 가 태그를 읽고, 실제 sqlserver_dsn_db 가 같은 규칙으로 허용·거절한다
  - 형식 검사는 Secret 생성(create_k8s_secret) 전에 있다
  - envsubst 허용 목록에 SQLEXP_DSN_DB 가 있고, 템플릿 두 DSN 이 같은 접미사를 쓴다

  python3 scripts/tests/sqlserver_dsn_database_test.py
"""
import os
import re
import shutil
import functools
import subprocess
import sys
import tempfile

import yaml

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
failures, checks = [], [0]
BASE_DSN = "sqlserver://monitor:{pw}@ss.example.test:1433?encrypt=true&trustservercertificate=true"

FAKE_KUBECTL = r'''#!/usr/bin/env bash
printf '%q ' kubectl "$@" >> "$FAKE_LOG"; echo >> "$FAKE_LOG"
if [[ " $* " == *" apply "* ]]; then cat >> "$FAKE_MANIFESTS"; printf '\n---\n' >> "$FAKE_MANIFESTS"; fi
exit 0
'''
STUBS = ('log_info(){ :; }; log_warn(){ :; }; log_error(){ echo "E:$*" >&2; }; log_step(){ :; }; log_detail(){ :; }\n'
         'create_k8s_secret_from_arn(){ :; }\n'
         'grade_of(){ echo silver; }\n'
         'grade_collectors(){ echo "mssql_realtime, mssql_standard"; }\n'
         '_render_cm(){ cp "$3" "$4"; }\n')

def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def check(cond, msg):
    checks[0] += 1
    if not cond:
        failures.append(msg)
        print("  FAIL", msg)


def fn(text, name):
    return re.search(rf"^{name}\(\) \{{[^\n]*\n.*?^\}}\n", text, re.S | re.M).group(0)


def run(entry):
    tmp = tempfile.mkdtemp()
    try:
        bindir = os.path.join(tmp, "bin")
        os.makedirs(bindir)
        p = os.path.join(bindir, "kubectl")
        with open(p, "w", newline="\n") as f:
            f.write(FAKE_KUBECTL)
        os.chmod(p, 0o755)
        cfg = os.path.join(tmp, "config.yaml")
        with open(cfg, "w", encoding="utf-8") as f:
            f.write("databases:\n  rds_sqlserver:\n    - name: ss1\n      endpoint: ss.example.test\n      port: 1433\n"
                    "      username: monitor\n      password_secret_arn: arn:aws:secretsmanager:us-west-2:111122223333:secret:x\n"
                    + entry)
        text = open(os.path.join(REPO, "deploy.sh"), encoding="utf-8").read()
        script = (STUBS + fn(text, "deploy_sqlserver_exporters") +
                  f'CONFIG_FILE="{cfg}" SCRIPT_DIR="{REPO}" NAMESPACE=db-monitoring EXPORTER_REPLICAS=1\n'
                  'deploy_sqlserver_exporters\n')
        log, manifests = os.path.join(tmp, "calls.log"), os.path.join(tmp, "manifests.yaml")
        env = dict(os.environ, PATH=os.pathsep.join([bindir, os.environ["PATH"]]), FAKE_LOG=log, FAKE_MANIFESTS=manifests)
        r = _run(["bash", "-c", script], capture_output=True, text=True, env=env)
        docs = []
        if os.path.exists(manifests):
            docs = [d for d in yaml.safe_load_all(open(manifests, encoding="utf-8")) if d]
        return r, docs
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def dsns(docs):
    cm = next((d for d in docs if d.get("kind") == "ConfigMap" and d["metadata"]["name"] == "mssql-sqlexporter-config-ss1"), None)
    dep = next((d for d in docs if d.get("kind") == "Deployment" and d["metadata"]["name"] == "mssql-exporter-ss1"), None)
    cfg_dsn = yaml.safe_load(cm["data"]["sql_exporter.yml"])["target"]["data_source_name"] if cm else None
    env_dsn = None
    for c in (dep or {}).get("spec", {}).get("template", {}).get("spec", {}).get("containers", []):
        for e in c.get("env") or []:
            if e.get("name") == "SQLEXPORTER_TARGET_DSN":
                env_dsn = e.get("value")
    return cfg_dsn, env_dsn


def test_default_unchanged():
    r, docs = run("")
    check(r.returncode == 0, f"database 없음: 성공 {r.stderr[-300:]}")
    cfg_dsn, env_dsn = dsns(docs)
    check(cfg_dsn == BASE_DSN.format(pw="${SQLSERVER_PASSWORD}"), f"database 없음: ConfigMap DSN 그대로 {cfg_dsn!r}")
    check(env_dsn == BASE_DSN.format(pw="$(SQLSERVER_PASSWORD)"), f"database 없음: Deployment DSN 그대로 {env_dsn!r}")


def test_database_appended():
    r, docs = run("      database: payments\n")
    check(r.returncode == 0, f"database 지정: 성공 {r.stderr[-300:]}")
    cfg_dsn, env_dsn = dsns(docs)
    check(cfg_dsn == BASE_DSN.format(pw="${SQLSERVER_PASSWORD}") + "&database=payments", f"database 지정: ConfigMap DSN {cfg_dsn!r}")
    check(env_dsn == BASE_DSN.format(pw="$(SQLSERVER_PASSWORD)") + "&database=payments", f"database 지정: Deployment DSN {env_dsn!r}")
    r, docs = run('      database: "App_DB-2.v1"\n')
    check(r.returncode == 0 and dsns(docs)[1].endswith("&database=App_DB-2.v1"), "영문·숫자·_ . - 조합 허용")
    r, docs = run('      database: "' + "x" * 128 + '"\n')
    check(r.returncode == 0 and dsns(docs)[1].endswith("&database=" + "x" * 128), "128자 경계 허용")


def test_unsafe_names_rejected():
    for bad in ("pay&encrypt=false", "a b", "x?y", "x#y", "x%26y", "x/y", "-lead", ".lead", "a'b", "x" * 129):
        r, docs = run(f'      database: "{bad}"\n')
        check(r.returncode != 0 and "database" in r.stderr, f"거절: {bad!r} rc={r.returncode} {r.stderr[-200:]}")
        check(not docs, f"거절: {bad!r} 이면 아무것도 적용하지 않음")


def validate(entry):
    """deploy.sh 의 실제 validate_config 를 실행한다(자원 생성 전 사전검증)."""
    tmp = tempfile.mkdtemp()
    try:
        cfg = os.path.join(tmp, "config.yaml")
        with open(cfg, "w", encoding="utf-8") as f:
            f.write("databases:\n  rds_sqlserver:\n    - name: ss1\n      endpoint: ss.example.test\n" + entry)
        text = open(os.path.join(REPO, "deploy.sh"), encoding="utf-8").read()
        script = (STUBS + fn(text, "validate_config") +
                  f'CONFIG_FILE="{cfg}" PROJECT_NAME=p AWS_REGION=us-west-2 AWS_ACCOUNT_ID=111122223333 '
                  'EKS_VPC_ID=vpc-1 EKS_SUBNET_IDS=subnet-1,subnet-2\nvalidate_config\necho VALID\n')
        return _run(["bash", "-c", script], capture_output=True, text=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_validate_config_rejects_before_any_resource():
    text = open(os.path.join(REPO, "deploy.sh"), encoding="utf-8").read()
    main_order = [text.find("\n    validate_config\n"), text.find("\n    deploy_eks_cluster\n"), text.find("\n    deploy_prometheus\n")]
    check(0 <= main_order[0] < main_order[1] < main_order[2], f"validate_config 가 EKS·Prometheus 배포보다 먼저 호출 {main_order}")
    for entry, ok in (("", True), ("      database: payments\n", True), ('      database: "' + "x" * 128 + '"\n', True),
                      ('      database: "pay&encrypt=false"\n', False), ('      database: "a b"\n', False),
                      ('      database: "' + "x" * 129 + '"\n', False), ('      database: ".lead"\n', False)):
        r = validate(entry)
        if ok:
            check(r.returncode == 0 and "VALID" in r.stdout, f"validate_config 통과 {entry.strip()[:40]!r}: rc={r.returncode} {r.stderr[-200:]}")
        else:
            check(r.returncode != 0 and "VALID" not in r.stdout and "rds_sqlserver[0].database" in r.stderr,
                  f"validate_config 거절 {entry.strip()[:40]!r}: rc={r.returncode} {r.stderr[-200:]}")


DISC = os.path.join(REPO, "auto-discovery", "discovery.sh")
TPL = os.path.join(REPO, "auto-discovery", "templates", "sqlserver-exporter-template.yaml")
BAD_NAMES = ("pay&encrypt=false", "a b", "x?y", "x#y", "x%26y", "x/y", "-lead", ".lead", "a'b", "x" * 129)


def sq(value):
    return "'" + value.replace("'", "'\\''") + "'"


def test_discovery_suffix_rule():
    text = open(DISC, encoding="utf-8").read()
    f = fn(text, "sqlserver_dsn_db")
    cases = [("", 0, ""), ("payments", 0, "&database=payments"), ("App_DB-2.v1", 0, "&database=App_DB-2.v1"),
             ("x" * 128, 0, "&database=" + "x" * 128)] + [(b, 1, "") for b in BAD_NAMES]
    for value, rc, out in cases:
        r = _run(["bash", "-c", f + f"sqlserver_dsn_db {sq(value)}; echo \"|rc=$?\"\n"],
                           capture_output=True, text=True)
        check(r.stdout == f"{out}|rc={rc}\n", f"discovery sqlserver_dsn_db({value[:20]!r}): {r.stdout!r} {r.stderr[-200:]}")


def test_discovery_reads_tag():
    if not shutil.which("jq"):
        print("  SKIP: jq 없음")
        return
    text = open(DISC, encoding="utf-8").read()
    f = fn(text, "is_excluded")
    for tags, want in (('[{"Key":"monitoring:sqlserver-database","Value":"payments"},{"Key":"monitoring:grade","Value":"silver"}]', "payments"),
                       ('[{"Key":"monitoring:grade","Value":"gold"}]', ""), ("[]", "")):
        r = _run(["bash", "-c", "log_warn(){ :; }; log_info(){ :; }\nDISCOVERY_SQLSERVER_DB=stale\n" + f +
                            f"is_excluded ss1 {sq(tags)}; echo \"rc=$? db=[$DISCOVERY_SQLSERVER_DB]\"\n"],
                           capture_output=True, text=True)
        check(r.stdout.strip() == f"rc=1 db=[{want}]", f"discovery 태그 읽기 {tags[:50]}: {r.stdout!r} {r.stderr[-200:]}")


def test_discovery_order_and_template():
    text = open(DISC, encoding="utf-8").read()
    body = fn(text, "deploy_exporter")
    i_chk, i_sec = body.find("sqlserver_dsn_db \"${DISCOVERY_SQLSERVER_DB:-}\""), body.find('create_k8s_secret "${exporter_name}"')
    check(0 <= i_chk < i_sec, f"discovery: 형식 검사가 Secret 생성보다 먼저여야 함 ({i_chk}, {i_sec})")
    check(re.search(r'^  export SQLEXP_DSN_DB=""$', body, re.M) is not None, "discovery: 비-SQL Server 엔진도 SQLEXP_DSN_DB 를 빈 값으로 export")
    allow = re.search(r"local _vars='([^']*)'", text)
    check(allow is not None and "${SQLEXP_DSN_DB}" in allow.group(1), "discovery: envsubst 허용 목록에 SQLEXP_DSN_DB")
    tpl = open(TPL, encoding="utf-8").read()
    names = re.findall(r"\$\{([A-Z_][A-Z0-9_]*)\}", allow.group(1)) if allow else []
    for suffix in ("", "&database=payments"):
        values = {n: "" for n in names}
        values.update(EXPORTER_NAME="exporter-ss1-abcd1234", NAMESPACE="db-monitoring", REPLICAS="1", DB_ENDPOINT="ss.example.test",
                      DB_PORT="1433", DB_IDENTIFIER="ss1", DB_ENGINE="sqlserver", SQLEXP_COLLECTORS="sqlserver_realtime",
                      SQLEXP_DSN_DB=suffix, MONITORING_GRADE="bronze")
        rendered = re.sub(r"\$\{([A-Z_][A-Z0-9_]*)\}", lambda m: values.get(m.group(1), m.group(0)) if m.group(1) in names else m.group(0), tpl)
        docs = [d for d in yaml.safe_load_all(rendered) if d]
        cm = [d for d in docs if d.get("kind") == "ConfigMap" and "sql_exporter.yml" in (d.get("data") or {})]
        cfg_dsn = yaml.safe_load(cm[0]["data"]["sql_exporter.yml"])["target"]["data_source_name"] if cm else None
        env_dsn = [e.get("value") for d in docs if d.get("kind") == "Deployment"
                   for c in d["spec"]["template"]["spec"]["containers"] for e in (c.get("env") or [])
                   if e.get("name") == "SQLEXPORTER_TARGET_DSN"]
        base = "@ss.example.test:1433?encrypt=true&trustservercertificate=true" + suffix
        check(cfg_dsn == "sqlserver://${SQLEXP_USER}:${SQLEXP_PASS}" + base, f"discovery 템플릿 ConfigMap DSN({suffix!r}): {cfg_dsn!r}")
        check(env_dsn == ["sqlserver://$(SQLEXP_USER):$(SQLEXP_PASS)" + base], f"discovery 템플릿 Deployment DSN({suffix!r}): {env_dsn!r}")


def main():
    if not shutil.which("yq") or not shutil.which("bash"):
        print("SKIP: yq·bash 필요")
        return 0
    for t in (test_default_unchanged, test_database_appended, test_unsafe_names_rejected,
              test_validate_config_rejects_before_any_resource, test_discovery_suffix_rule, test_discovery_reads_tag, test_discovery_order_and_template):
        print(f"- {t.__name__}")
        t()
    print(f"\n{checks[0] - len(failures)}/{checks[0]} checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
