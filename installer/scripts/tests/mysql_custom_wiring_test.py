#!/usr/bin/env python3
"""
mysql_custom_wiring_test.py — MySQL 커스텀(sql_exporter) 배선과 E+ 내장 컬렉터 옵션 정적/오프라인 검증

왜 필요한가:
  (1) 커스텀 배선: mysqld_exporter v0.16.0 은 커스텀 쿼리를 읽지 않아 MySQL 심층 지표는
      같은 Pod 의 sql_exporter 사이드카(9399)가 수집한다. 메인 배포(deploy.sh / deploy-all.sh)에는
      사이드카가 있었지만 자동 탐색 경로(auto-discovery 템플릿 / scripts/db-discovery.sh)에는 없어
      자동 탐색으로 배포된 MySQL 대상은 mysql_rt_*/std_*/deep_* 가 전혀 수집되지 않았다.
      사이드카만 붙여도 ① DSN 용 자격증명 키 ② collector ConfigMap 마운트 ③ 등급별 tier 목록
      ④ 9399 포트 이름/스크레이프 job 중 하나가 빠지면 여전히 no-data 다. 전 구간을 함께 본다.
  (2) E+ 옵션: perf_schema.eventsstatements / perf_schema.tablelocks 는 v0.16.0 소스
      (mysqld_exporter.go 의 scrapers 맵)에서 둘 다 기본 비활성이다. "지원 옵션"이지 기본 수집이 아니다.
      켜면 digest 테이블 전체를 매 스크레이프마다 읽으므로 기본 OFF + opt-in 이어야 하고,
      켤 때는 범위를 좁혀야 한다(limit/timelimit/digest_text_limit).
      digest_text_limit=0 → LEFT(DIGEST_TEXT,0) 이 빈 문자열이라 digest_text 라벨로 SQL 원문이 나가지 않는다.
      SUM_CPU_TIME/SUM_ERRORS/SUM_WARNINGS/SUM_LOCK_TIME 은 이 컬렉터가 네이티브로 내보내므로
      Custom 중복 구현 금지이고, 반대로 기존 Custom digest 와 공통 필드가 겹치는 점은 사용 전 안내 대상이다.

  실환경 동작(실제 exporter 실행 결과)은 검증하지 않는다. 클라우드/클러스터 호출 없음.

실행: python3 scripts/tests/mysql_custom_wiring_test.py   (종료코드 0 = 통과)
"""
import os
import re
import shutil
import functools
import subprocess
import sys

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", ".."))

ES_ENV = "MYSQL_ENABLE_EVENTS_STATEMENTS"
TL_ENV = "MYSQL_ENABLE_TABLE_LOCKS"
ES_ON = "--collect.perf_schema.eventsstatements"
ES_OFF = "--no-collect.perf_schema.eventsstatements"
TL_ON = "--collect.perf_schema.tablelocks"
TL_OFF = "--no-collect.perf_schema.tablelocks"
ES_NARROW = [
    "--collect.perf_schema.eventsstatements.limit=20",
    "--collect.perf_schema.eventsstatements.timelimit=3600",
    "--collect.perf_schema.eventsstatements.digest_text_limit=0",
]
SIDECAR_IMAGE = "burningalchemist/sql_exporter:0.14.3"
COLLECTORS_CM = "mysql-collectors"

failures = []

def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def check(cond, msg):
    if not cond:
        failures.append(msg)


def shell_prefix():
    """배포 스크립트 분기는 POSIX 문법이라 bash 가 없는 개발 환경에서는 sh/BusyBox 로 검증한다."""
    for cand in ("bash", "sh"):
        found = shutil.which(cand)
        if found:
            return [found]
    bb = shutil.which("busybox")          # 개발용 Windows 환경(BusyBox) 대비
    return [bb, "sh"] if bb else []


def run_sh(script, env_over=None):
    prefix = shell_prefix()
    if not prefix:
        return None
    env = {k: v for k, v in os.environ.items() if k not in (ES_ENV, TL_ENV)}
    env.update(env_over or {})
    # stdin 차단 + 타임아웃: 추출 조각이 깨져 heredoc 이 열린 채 입력을 기다리는 일을 막는다.
    return _run(prefix + ["-c", script], capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=60, env=env)


def read(rel):
    path = os.path.join(ROOT, rel)
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def sq(value):
    """셸 단일 인용 — 추출한 코드 조각에 스텁 값을 안전하게 주입한다."""
    return "'" + value.replace("'", "'\\''") + "'"


def deploy_sources():
    """레포별로 존재하는 파일만 대상으로 한다(Production/Workshop 공용 테스트)."""
    cands = [
        "deploy.sh",                      # Production 직접 배포
        "deploy-all.sh",                  # Workshop 직접 배포(Helm)
        "auto-discovery/discovery.sh",    # Production 자동 탐색
        "scripts/db-discovery.sh",        # Workshop 자동 탐색
        "scripts/add-target.sh",          # Production 수동 대상 추가
        "scripts/add-manual-target.sh",   # Production 수동(비 AWS) 대상 추가
    ]
    return [(c, read(c)) for c in cands if read(c) is not None]


def _enclosing_case_labels(text, needle):
    """needle 이 들어있는 줄을 둘러싼 case 분기 라벨들을 안쪽→바깥쪽 순으로 돌려준다.

    "가장 가까운 라벨"만 보면 다른 case 문의 라벨을 집어 통과해 버리므로,
    case/esac 중첩을 세어 실제로 감싸고 있는 분기만 모은다.
    """
    lines = text.splitlines()
    target = next((i for i, line in enumerate(lines) if needle in line), None)
    if target is None:
        return []
    stack = []
    for line in lines[:target]:
        body = line.split("#", 1)[0].rstrip()
        if re.search(r"\bcase\s+.*\s+in\s*$", body):
            stack.append("")
        elif re.match(r"^\s*esac\b", body):
            if stack:
                stack.pop()
        elif stack:
            label = re.match(r"^\s*([\w|.*\-\$\{\}\"]+)\)", body)
            if label:
                stack[-1] = label.group(1)
    return list(reversed([s for s in stack if s]))


# =============================================================================
# 1. E+ 옵션 계약: 기본 OFF / 고정 리터럴 / 잘못된 값 거부 / 범위 축소
# =============================================================================
def test_eplus_env_default_off_everywhere():
    found = 0
    for rel, text in deploy_sources():
        if ES_ENV not in text and TL_ENV not in text:
            continue
        found += 1
        for env in (ES_ENV, TL_ENV):
            check(env in text, f"{rel}: {env} 배선이 없다(한쪽 옵션만 배선됨)")
            check(f'"${{{env}:-false}}"' in text,
                  f"{rel}: {env} 기본값이 false 가 아니다 (${{{env}:-false}} 형태 필요)")
        # 환경변수를 플래그 문자열에 직접 보간하면(예: --collect.$VAR) 주입 위험
        check(not re.search(r"--(no-)?collect\.\S*\$\{?MYSQL_ENABLE", text),
              f"{rel}: 컬렉터 플래그에 환경변수를 직접 보간하고 있다(주입 위험)")
        # true/false 이외의 값은 거부(fail-closed)
        for env in (ES_ENV, TL_ENV):
            block = text[text.index(f"${{{env}:-false}}"):]
            block = block[:block.index("esac") + 4] if "esac" in block else block
            check(re.search(r"\*\)\s*.*(log_error|echo \"ERROR|exit 1|return 1)", block) is not None,
                  f"{rel}: {env} 의 잘못된 값 거부 분기가 없다(조용히 false 로 떨어지면 안 됨)")
    check(found >= 2, "E+ 옵션 배선이 있는 배포 경로를 2개 이상 찾지 못했다")


def test_eplus_on_narrows_scope():
    """ON 으로 켤 때 limit/timelimit/digest_text_limit 축소 인자가 함께 가야 한다.

    v0.16.0 기본값(250 / 86400 / 120)으로 켜면 digest 테이블 전체를 긁고 SQL 정규화 텍스트가
    digest_text 라벨로 나가 카디널리티가 폭발한다.
    """
    for rel, text in deploy_sources():
        if ES_ON not in text:
            continue
        for narrow in ES_NARROW:
            # Helm 경로는 --set 키=값 형태라 플래그 문자열이 아닌 키로 표현된다
            helm_key = narrow.replace("--collect.", "collectors.").replace(".", r"\.")
            helm_key = helm_key.replace(r"collectors\.", "collectors.", 1)
            key_only = narrow.split("=")[0].replace("--collect.", "")
            val = narrow.split("=")[1]
            ok = narrow in text or (key_only.replace(".", r"\.") in text and f"={val}" in text)
            check(ok, f"{rel}: eventsstatements 를 켜는데 범위 축소 인자 {narrow} 가 없다")
        check("digest_text_limit" in text and "0" in text,
              f"{rel}: digest_text_limit 축소(0) 설정이 없다 — SQL 원문이 라벨로 유출된다")


def test_native_overlap_is_documented():
    """네이티브 제공 필드와 기존 Custom digest 중복을 소스 주석/경고로 알리는지 확인한다.

    이번 변경에서 Custom 지표 삭제/tier 재배치는 하지 않으므로, 중복은 '사용 전 안내' 로 다룬다.
    """
    hits = 0
    for rel, text in deploy_sources():
        if ES_ON not in text:
            continue
        hits += 1
        check("SUM_CPU_TIME" in text,
              f"{rel}: SUM_CPU_TIME/ERRORS/WARNINGS/LOCK_TIME 이 네이티브라는 주석이 없다(Custom 중복 구현 위험)")
        check("중복" in text,
              f"{rel}: 기존 Custom digest 와의 중복 안내가 없다")
    check(hits > 0, "eventsstatements ON 분기를 가진 배포 경로가 없다")


def test_collectors_are_default_disabled_in_v0_16():
    """v0.16.0 에서 기본 비활성이라는 근거가 주석으로 남아 있어야 한다.

    '지원 옵션이라 기본 활성'으로 오해하면 플래그를 빼고 no-data 를 디버깅하게 된다.
    """
    hits = 0
    for rel, text in deploy_sources():
        if ES_ON in text or ES_OFF in text:
            if "기본 비활성" in text or "defaultDisabled" in text or "기본 수집되지 않" in text:
                hits += 1
    check(hits > 0, "기본 비활성(opt-in 필요) 근거 주석이 어떤 배포 경로에도 없다")


# =============================================================================
# 2. Production 직접 배포(deploy.sh) 오프라인 렌더
# =============================================================================
def _prod_mysql_render(es, tl):
    text = read("deploy.sh")
    if text is None:
        return None
    fn = re.search(r"(mysql_collector_args\(\) \{.*?\n\}\n)", text, re.S)
    seg = text[text.index("deploy_mysql_exporters() {"):] if "deploy_mysql_exporters() {" in text else ""
    body = re.search(r'        cat <<EOF \| kubectl apply -n "\$NAMESPACE" -f -\n(.*?)\nEOF\n', seg, re.S)
    cfg = re.search(r'cat <<MYSQLEXPCFG \| kubectl apply -n "\$NAMESPACE" -f -\n(.*?)\nMYSQLEXPCFG\n', seg, re.S)
    if not fn or not body or not cfg:
        return "MISSING"
    script = (
        "set -u\n"
        'log_error(){ echo "$*" >&2; }\nlog_warn(){ echo "$*" >&2; }\n'
        + fn.group(1)
        + "name=db1; grade=gold; EXPORTER_REPLICAS=2; secret_name=sec\n"
          "AWS_ACCOUNT_ID=111122223333; AWS_REGION=ap-northeast-2\n"
          "endpoint=h.example; port=3306; username=u; collectors='mysql_realtime, mysql_standard'\n"
          "mysql_opt_args=$(mysql_collector_args) || exit 1\n"
          "cat <<EOF\n" + cfg.group(1) + "\nEOF\n"
          'echo "---"\n'
          "cat <<EOF\n" + body.group(1) + "\nEOF\n")
    over = {}
    if es is not None:
        over[ES_ENV] = es
    if tl is not None:
        over[TL_ENV] = tl
    return run_sh(script, over)


def test_production_deploy_mysql_render_offline():
    if read("deploy.sh") is None:
        return
    if not shell_prefix():
        print("SKIP: 셸이 없어 Production MySQL 렌더 검증을 건너뜀")
        return
    cases = [
        (None, None, [ES_OFF, TL_OFF]),
        ("false", "false", [ES_OFF, TL_OFF]),
        ("true", "false", [ES_ON] + ES_NARROW + [TL_OFF]),
        ("false", "true", [ES_OFF, TL_ON]),
        ("true", "true", [ES_ON] + ES_NARROW + [TL_ON]),
    ]
    base = ["--config.my-cnf=/etc/mysql/.my.cnf", "--collect.info_schema.innodb_metrics",
            "--mysqld.address=h.example:3306"]
    for es, tl, extra in cases:
        proc = _prod_mysql_render(es, tl)
        if proc == "MISSING":
            check(False, "deploy.sh: mysql_collector_args 또는 MySQL heredoc 을 찾지 못했다")
            return
        label = f"{ES_ENV}={es!r} {TL_ENV}={tl!r}"
        check(proc.returncode == 0, f"{label}: 렌더 실패 {proc.stderr.strip()[:200]}")
        if proc.returncode:
            continue
        docs = [d for d in yaml.safe_load_all(proc.stdout) if d]
        kinds = {d["kind"]: d for d in docs if isinstance(d, dict) and "kind" in d}
        dep = next(d for d in docs if d.get("kind") == "Deployment")
        containers = {c["name"]: c for c in dep["spec"]["template"]["spec"]["containers"]}
        check(containers["mysqld-exporter"]["args"] == base + extra,
              f"{label}: mysqld args={containers['mysqld-exporter']['args']!r}")
        # 커스텀 사이드카 회귀: E+ 토글과 무관하게 항상 붙어 있어야 한다
        sc = containers.get("sql-exporter")
        check(sc is not None, f"{label}: sql_exporter 사이드카가 사라졌다(커스텀 지표 no-data)")
        if sc:
            check(sc["image"] == SIDECAR_IMAGE, f"{label}: 사이드카 이미지={sc['image']}")
            check([p["containerPort"] for p in sc["ports"]] == [9399],
                  f"{label}: 사이드카 포트가 9399 가 아니다")
            vols = {v["name"]: v for v in dep["spec"]["template"]["spec"]["volumes"]}
            check(vols.get("sqlexp-collectors", {}).get("configMap", {}).get("name") == COLLECTORS_CM,
                  f"{label}: collector ConfigMap({COLLECTORS_CM}) 마운트가 없다")
        # 사이드카 설정 ConfigMap: 등급별 tier 목록이 들어가야 한다
        cm = next((d for d in docs if d.get("kind") == "ConfigMap"), None)
        check(cm is not None, f"{label}: sql_exporter config ConfigMap 이 렌더되지 않았다")
        if cm:
            conf = yaml.safe_load(cm["data"]["sql_exporter.yml"])
            check(conf["target"]["collectors"] == ["mysql_realtime", "mysql_standard"],
                  f"{label}: collectors={conf['target']['collectors']!r} (등급별 tier 미반영)")
        # 9399 Service 포트 이름은 Prometheus 사이드카 job 의 keep 조건이다
        svcs = [d for d in docs if d.get("kind") == "Service"]
        sidecar_svc = [s for s in svcs if any(p["port"] == 9399 for p in s["spec"]["ports"])]
        check(len(sidecar_svc) == 1, f"{label}: 9399 Service 가 {len(sidecar_svc)}개")
        if sidecar_svc:
            check(sidecar_svc[0]["spec"]["ports"][0].get("name") == "sqlexp",
                  f"{label}: 9399 Service 포트 이름이 sqlexp 가 아니다(스크레이프 job keep 실패)")
    for bad in ("yes", "TRUE", "1", "true; rm -rf /"):
        proc = _prod_mysql_render(bad, "false")
        check(proc.returncode != 0, f"{ES_ENV}={bad!r} 인데 MySQL 매니페스트가 렌더됐다")
        proc = _prod_mysql_render("false", bad)
        check(proc.returncode != 0, f"{TL_ENV}={bad!r} 인데 MySQL 매니페스트가 렌더됐다")


# =============================================================================
# 3. Production 자동 탐색(템플릿 + discovery.sh) 배선
# =============================================================================
def _envsubst_allowlist(text, values, allow):
    """discovery.sh 의 envsubst 허용목록 동작을 그대로 흉내낸다(목록 밖 ${...} 는 보존)."""
    out = text
    for name in allow:
        out = out.replace("${%s}" % name, values.get(name, ""))
    return out


def test_production_autodiscovery_mysql_template_render():
    tmpl = read("auto-discovery/templates/mysql-exporter-template.yaml")
    disc = read("auto-discovery/discovery.sh")
    if tmpl is None or disc is None:
        return
    m = re.search(r"local _vars='([^']+)'", disc)
    check(m is not None, "discovery.sh: envsubst 변수 허용목록(_vars)을 찾지 못했다")
    if not m:
        return
    allow = re.findall(r"\$\{(\w+)\}", m.group(1))
    for name in ("MYSQL_SQLEXP_COLLECTORS", "MYSQL_ES_ARGS", "MYSQL_TABLE_LOCKS_ARG"):
        check(name in allow, f"discovery.sh: envsubst 허용목록에 ${{{name}}} 가 없다(빈 값으로 렌더됨)")
        check(re.search(r"export %s(=|\s*$)" % name, disc, re.M) is not None,
              f"discovery.sh: {name} 를 export 하지 않는다")
    values = {
        "EXPORTER_NAME": "exporter-db1", "NAMESPACE": "db-monitoring", "REPLICAS": "1",
        "DB_ENDPOINT": "h.example", "DB_PORT": "3306", "DB_IDENTIFIER": "db1",
        "DB_ENGINE": "aurora-mysql", "ACCOUNT_ID": "111122223333", "REGION": "ap-northeast-2",
        "AWS_REGION": "ap-northeast-2", "DISCOVERY_MANAGED": "true", "MONITORING_GRADE": "silver",
        "MYSQL_SQLEXP_COLLECTORS": "mysql_realtime, mysql_standard",
        "MYSQL_ES_ARGS": '            - "%s"' % ES_OFF,
        "MYSQL_TABLE_LOCKS_ARG": TL_OFF,
    }
    rendered = _envsubst_allowlist(tmpl, values, allow)
    docs = [d for d in yaml.safe_load_all(rendered) if d]
    dep = next((d for d in docs if d.get("kind") == "Deployment"), None)
    check(dep is not None, "mysql 템플릿: Deployment 를 파싱하지 못했다")
    if dep is None:
        return
    containers = {c["name"]: c for c in dep["spec"]["template"]["spec"]["containers"]}
    check("sql-exporter" in containers,
          "mysql 템플릿: sql_exporter 사이드카가 없다 — 자동 탐색 MySQL 은 커스텀 지표가 수집되지 않는다")
    args = containers["mysqld-exporter"]["args"]
    check(args[-2:] == [ES_OFF, TL_OFF], f"mysql 템플릿: E+ 인자 렌더 결과={args[-2:]!r}")
    sc = containers.get("sql-exporter", {})
    env = {e["name"]: e for e in sc.get("env", [])}
    for key in ("SQLEXP_USER", "SQLEXP_PASS"):
        ref = env.get(key, {}).get("valueFrom", {}).get("secretKeyRef", {})
        check(ref.get("name") == "exporter-db1-secret",
              f"mysql 템플릿: {key} 가 ${{EXPORTER_NAME}}-secret 을 참조하지 않는다")
        check(ref.get("key") == key.replace("SQLEXP_USER", "USERNAME").replace("SQLEXP_PASS", "PASSWORD"),
              f"mysql 템플릿: {key} 의 secret 키가 USERNAME/PASSWORD 가 아니다")
    dsn = env.get("SQLEXPORTER_TARGET_DSN", {}).get("value", "")
    check("$(SQLEXP_USER)" in dsn and "$(SQLEXP_PASS)" in dsn,
          "mysql 템플릿: DSN 이 K8s dependent-env 형태($(SQLEXP_*))가 아니다(비밀번호 평문/빈 값 위험)")
    check("@h.example:3306/" in dsn and "@tcp(" not in dsn,
          f"mysql 템플릿: sql_exporter URL DSN 대상이 틀렸다: {dsn!r}")
    vols = {v["name"]: v for v in dep["spec"]["template"]["spec"]["volumes"]}
    check(vols.get("sqlexp-collectors", {}).get("configMap", {}).get("name") == COLLECTORS_CM,
          f"mysql 템플릿: {COLLECTORS_CM} 마운트가 없다")
    check(vols.get("sqlexp-config", {}).get("configMap", {}).get("name") == "exporter-db1-sqlexp",
          "mysql 템플릿: 인스턴스별 sql_exporter config 마운트가 없다")
    cm = next((d for d in docs if d.get("kind") == "ConfigMap"), None)
    check(cm is not None and cm["metadata"]["name"] == "exporter-db1-sqlexp",
          "mysql 템플릿: ${EXPORTER_NAME}-sqlexp ConfigMap 이 없다")
    if cm:
        conf = yaml.safe_load(cm["data"]["sql_exporter.yml"])
        check(conf["target"]["collectors"] == ["mysql_realtime", "mysql_standard"],
              f"mysql 템플릿: collectors={conf['target']['collectors']!r}")
        check("${SQLEXP_USER}" in cm["data"]["sql_exporter.yml"],
              "mysql 템플릿: ConfigMap DSN 의 ${SQLEXP_USER} 가 치환되어 평문/빈 값이 됐다")
    svcs = [d for d in docs if d.get("kind") == "Service"]
    sidecar_svc = [s for s in svcs if any(p["port"] == 9399 for p in s["spec"]["ports"])]
    check(len(sidecar_svc) == 1, f"mysql 템플릿: 9399 Service 가 {len(sidecar_svc)}개")
    if sidecar_svc:
        labels = sidecar_svc[0]["metadata"]["labels"]
        check(sidecar_svc[0]["spec"]["ports"][0].get("name") == "sqlexp",
              "mysql 템플릿: 9399 Service 포트 이름이 sqlexp 가 아니다")
        check(labels.get("component") == "sql-exporter-sidecar" and labels.get("exporter-type") == "mysql",
              f"mysql 템플릿: 사이드카 Service 라벨={labels!r} (스크레이프 job 선택 불가)")


def test_production_autodiscovery_secret_has_dsn_keys():
    """사이드카는 .my.cnf 를 읽지 않으므로 Secret 에 USERNAME/PASSWORD 가 있어야 한다."""
    disc = read("auto-discovery/discovery.sh")
    tmpl = read("auto-discovery/templates/mysql-exporter-template.yaml")
    if disc is None or tmpl is None:
        return
    m = re.search(r"\n    mysql\|aurora-mysql\)\n(.*?)\n      ;;\n", disc, re.S)
    check(m is not None, "discovery.sh: create_k8s_secret 의 mysql 분기를 찾지 못했다")
    if not m:
        return
    branch = m.group(1)
    for key in ("USERNAME", "PASSWORD"):
        check(f"--from-literal={key}=" in branch,
              f"discovery.sh mysql Secret 에 {key} 키가 없다 — 사이드카 DSN 을 만들 수 없다")
    check("--from-literal=.my.cnf=" in branch,
          "discovery.sh mysql Secret 에서 .my.cnf 가 사라졌다(mysqld_exporter 회귀)")


def test_eplus_validation_scoped_to_mysql_engine():
    """엔진 공통 자동 탐색 경로에서 MySQL 전용 변수 검증은 MySQL 분기 안에만 있어야 한다."""
    for rel in ("auto-discovery/discovery.sh", "scripts/db-discovery.sh"):
        text = read(rel)
        if text is None or ES_ENV not in text:
            continue
        enclosing = _enclosing_case_labels(text, f"${{{ES_ENV}:-false}}")
        check(any("mysql" in label for label in enclosing),
              f"{rel}: {ES_ENV} 검증이 MySQL 엔진 분기 밖에 있다(둘러싼 분기 {enclosing!r}) "
              "— 다른 엔진 배포까지 실패시킬 수 있음")
    disc = read("auto-discovery/discovery.sh")
    tmpl = read("auto-discovery/templates/mysql-exporter-template.yaml")
    if disc and tmpl and "${MYSQL_TABLE_LOCKS_ARG}" in tmpl:
        check(re.search(r"^\s*export MYSQL_TABLE_LOCKS_ARG=\"" + re.escape(TL_OFF) + r"\"", disc, re.M) is not None,
              "discovery.sh: 엔진 분기 밖에서 기본 OFF 리터럴을 export 하지 않는다(빈 인자 렌더 위험)")
        check(re.search(r"^\s*MYSQL_ES_ARGS='\s+- \"" + re.escape(ES_OFF), disc, re.M) is not None,
              "discovery.sh: MYSQL_ES_ARGS 기본 OFF 리터럴이 분기 밖에 없다")


def test_production_sidecar_scrape_job_matches_service():
    """자동 탐색 사이드카는 config.yaml 에 없어 static_configs 로는 수집되지 않는다.

    deploy.sh 가 endpoints 디스커버리 job 을 함께 내보내고, 그 keep 조건이
    템플릿 Service 라벨/포트 이름과 일치해야 한다.
    """
    deploy = read("deploy.sh")
    tmpl = read("auto-discovery/templates/mysql-exporter-template.yaml")
    if deploy is None or tmpl is None:
        return
    job = re.search(r"job_name: 'mysql-sqlexporter-autodiscovery'(.*?)(?=\n\s*#|\n\s*- job_name|\Z)",
                    deploy, re.S)
    check(job is not None,
          "deploy.sh: 자동 탐색 MySQL 사이드카용 스크레이프 job 이 없다(사이드카를 붙여도 수집 안 됨)")
    if not job:
        return
    call = "_sidecar_scrape_block mysql aurora_mysql auto-discovery"
    check(call in job.group(1), "자동 탐색 job 이 올바른 엔진·관리자 선택 인자를 사용하지 않는다")
    helper = re.search(r"^_sidecar_scrape_block\(\) \{.*?^\}\n", deploy, re.M | re.S)
    check(helper is not None, "사이드카 scrape 생성 함수를 찾지 못했다")
    if not helper:
        return
    rendered = run_sh("NAMESPACE=db-monitoring\n" + helper.group(0) + "\n" + call)
    check(rendered.returncode == 0, "사이드카 scrape 렌더 실패")
    blk = rendered.stdout
    check("role: endpoints" in blk, "자동 탐색 사이드카 job 이 endpoints 디스커버리가 아니다")
    for cond in ("sql-exporter-sidecar", "service_label_exporter_type", "endpoint_port_name"):
        check(cond in blk, f"자동 탐색 사이드카 job 의 선택 조건에 {cond} 가 없다")
    check("regex: mysql" in blk, "job 이 exporter-type=mysql 로 좁혀지지 않았다(다른 엔진 사이드카 혼입)")


# =============================================================================
# 4. Workshop 자동 탐색(scripts/db-discovery.sh) 오프라인 렌더
# =============================================================================
def _workshop_mysql_render(es, tl, grade):
    text = read("scripts/db-discovery.sh")
    if text is None:
        return None
    anchor = text.find("MYSQL_ARGS_BLOCK=$(cat")
    start = text.rfind("        aurora-mysql|mysql)", 0, anchor) if anchor > 0 else -1
    end = text.find("\n            ;;\n", anchor) if anchor > 0 else -1
    sc_anchor = text.find("SQLEXP_SIDECAR_BLOCK=$(cat")
    sc_start = text.rfind("        aurora-mysql|mysql)", 0, sc_anchor) if sc_anchor > 0 else -1
    sc_end = text.find("\n            ;;\n", sc_anchor) if sc_anchor > 0 else -1
    body = re.search(
        r"    # Deployment 매니페스트 생성 및 적용\n    cat <<EOF \| kubectl apply -f -\n(.*?)\nEOF\n",
        text, re.S)
    if min(anchor, start, end, sc_anchor, sc_start, sc_end) < 0 or not body:
        return "MISSING"
    tail = "\n            ;;\n"
    script = (
        "set -u\n"
        'log_error(){ echo "$*" >&2; }\nlog_warn(){ echo "$*" >&2; }\nlog_info(){ echo "$*" >&2; }\n'
        # kubectl 은 호출하지 않는다: get 은 성공(=중앙본 ConfigMap 이미 존재), apply 는 입력만 버린다.
        'kubectl(){ case "$1" in apply) cat >/dev/null ;; *) : ;; esac; return 0; }\n'
        "exporter_name=mysql-exporter-db1; NAMESPACE=observability; app_label=mysql-exporter\n"
        "instance_id=db1; role=writer; engine=mysql; cluster_id=cl1\n"
        "exporter_image=img; exporter_port=9104; endpoint=h.example; port=3306\n"
        "SECRET_NAME=sec; SECRET_USERNAME=monitor\n"
        f"WORKSHOP_GRADE={sq(grade)}\n"
        + (f"{ES_ENV}={sq(es)}\n" if es is not None else "")
        + (f"{TL_ENV}={sq(tl)}\n" if tl is not None else "")
        + 'PG_ARGS_BLOCK=""; PG_VOLMOUNT_BLOCK=""; PG_VOLUME_BLOCK=""\n'
          'MYSQL_ARGS_BLOCK=""; MYSQL_VOLMOUNT_BLOCK=""; MYSQL_VOLUME_BLOCK=""\n'
          'SQLEXP_SIDECAR_BLOCK=""; SQLEXP_VOLUME_BLOCK=""; SQLEXP_SVC_BLOCK=""\n'
          'LIVENESS_PROBE_BLOCK="          livenessProbe:\n'
          '            httpGet:\n              path: /metrics\n              port: 9104"\n'
          'generate_env_vars(){ printf "%s" ""; }\n'
          "render(){\n  case \"$engine\" in\n"
        + text[start:end + len(tail)]
        + "  esac\n  case \"$engine\" in\n"
        + text[sc_start:sc_end + len(tail)]
        + "  esac\n  cat <<EOF\n" + body.group(1) + "\nEOF\n}\nrender\n")
    return run_sh(script)


def test_workshop_discovery_mysql_render_offline():
    if read("scripts/db-discovery.sh") is None:
        return
    if not shell_prefix():
        print("SKIP: 셸이 없어 Workshop MySQL 렌더 검증을 건너뜀")
        return
    cases = [
        (None, None, "gold", [ES_OFF, TL_OFF], ["mysql_realtime", "mysql_standard", "mysql_deep"]),
        ("true", "true", "silver", [ES_ON] + ES_NARROW + [TL_ON], ["mysql_realtime", "mysql_standard"]),
        ("false", "false", "bronze", [ES_OFF, TL_OFF], ["mysql_realtime"]),
        ("false", "false", "none", [ES_OFF, TL_OFF], ["mysql_realtime"]),
    ]
    base = ["--config.my-cnf=/etc/mysql/.my.cnf", "--mysqld.address=h.example:3306"]
    for es, tl, grade, extra, tiers in cases:
        proc = _workshop_mysql_render(es, tl, grade)
        if proc == "MISSING":
            check(False, "db-discovery.sh: MySQL args/사이드카 분기 또는 Deployment heredoc 을 찾지 못했다")
            return
        label = f"{ES_ENV}={es!r} {TL_ENV}={tl!r} WORKSHOP_GRADE={grade!r}"
        check(proc.returncode == 0, f"{label}: 렌더 실패 {proc.stderr.strip()[:200]}")
        if proc.returncode:
            continue
        docs = [d for d in yaml.safe_load_all(proc.stdout) if d]
        dep = next(d for d in docs if d.get("kind") == "Deployment")
        containers = {c["name"]: c for c in dep["spec"]["template"]["spec"]["containers"]}
        check(containers["exporter"]["args"] == base + extra,
              f"{label}: mysqld args={containers['exporter']['args']!r}")
        sc = containers.get("sql-exporter")
        check(sc is not None,
              f"{label}: sql_exporter 사이드카가 없다 — 자동 탐색 MySQL 커스텀 지표 no-data")
        if sc is None:
            continue
        check(sc["image"] == SIDECAR_IMAGE, f"{label}: 사이드카 이미지={sc['image']}")
        env = {e["name"]: e for e in sc.get("env", [])}
        check(env.get("MYSQL_PASSWORD", {}).get("valueFrom", {}).get("secretKeyRef", {}).get("name") == "sec",
              f"{label}: 사이드카 비밀번호가 인스턴스별 Secret 에서 오지 않는다")
        check("$(MYSQL_PASSWORD)" in env.get("SQLEXPORTER_TARGET_DSN", {}).get("value", ""),
              f"{label}: DSN 이 K8s dependent-env 형태가 아니다(비밀번호 평문 위험)")
        # volumes: mysqld_exporter 의 .my.cnf + 사이드카 config/collectors 가 모두 있어야 한다
        vols = {v["name"]: v for v in dep["spec"]["template"]["spec"]["volumes"]}
        check("mysql-config" in vols, f"{label}: mysqld_exporter 의 .my.cnf volume 이 사라졌다")
        check(vols.get("sqlexporter-collectors", {}).get("configMap", {}).get("name") == COLLECTORS_CM,
              f"{label}: {COLLECTORS_CM} 마운트가 없다")
        check(vols.get("sqlexporter-config", {}).get("configMap", {}).get("name")
              == "mysql-sqlexporter-config-db1",
              f"{label}: 인스턴스별 sql_exporter config 마운트가 없다")
        svcs = [d for d in docs if d.get("kind") == "Service"]
        sidecar_svc = [s for s in svcs if any(p["port"] == 9399 for p in s["spec"]["ports"])]
        check(len(sidecar_svc) == 1, f"{label}: 9399 Service 가 {len(sidecar_svc)}개")
        if sidecar_svc:
            check(sidecar_svc[0]["spec"]["ports"][0].get("name") == "sqlexp",
                  f"{label}: 9399 Service 포트 이름이 sqlexp 가 아니다 — "
                  "deploy-all.sh 의 mysql-sqlexporter job 이 endpoint_port_name=sqlexp 로 keep 한다")
            check(sidecar_svc[0]["metadata"]["labels"].get("component") == "sql-exporter-sidecar",
                  f"{label}: 사이드카 Service 라벨 component 가 틀렸다")
    # 잘못된 값/등급은 렌더 자체가 거부되어야 한다
    for bad in ("yes", "TRUE", "1"):
        check(_workshop_mysql_render(bad, "false", "gold").returncode != 0,
              f"{ES_ENV}={bad!r} 인데 Workshop MySQL 매니페스트가 렌더됐다")
        check(_workshop_mysql_render("false", bad, "gold").returncode != 0,
              f"{TL_ENV}={bad!r} 인데 Workshop MySQL 매니페스트가 렌더됐다")
    bad_grade = _workshop_mysql_render("false", "false", "bogus")
    check(bad_grade.returncode != 0,
          "WORKSHOP_GRADE=bogus 인데 MySQL 사이드카가 렌더됐다(등급 fail-closed 아님)")
    check("mysql_deep" not in (bad_grade.stdout or ""),
          "알 수 없는 등급이 gold tier 로 승격됐다")


# =============================================================================
# 5. Workshop Helm 경로 (deploy-all.sh + values.yaml)
# =============================================================================
def test_workshop_helm_eplus_default_off():
    values = read("helm-charts/mysql-exporter/values.yaml")
    deploy = read("deploy-all.sh")
    if values is None or deploy is None:
        return
    conf = yaml.safe_load(values)
    collectors = conf.get("collectors") or {}
    for key in ("perf_schema.eventsstatements", "perf_schema.tablelocks"):
        check(key in collectors, f"values.yaml: collectors.{key} 선언이 없다(기본값 불명확)")
        check(collectors.get(key) is False,
              f"values.yaml: collectors.{key}={collectors.get(key)!r} — 기본 OFF 여야 한다")
    # 기존에 켜져 있던 컬렉터는 보존(회귀 방지)
    for key in ("global_status", "global_variables", "slave_status", "info_schema.innodb_metrics"):
        check(collectors.get(key) is True, f"values.yaml: 기존 활성 컬렉터 {key} 가 꺼졌다")
    check(re.search(r"--set\s+collectors\.perf_schema\\\.eventsstatements=true", deploy) is not None,
          "deploy-all.sh: eventsstatements 를 --set 으로 켜는 분기가 없다(환경변수가 Helm 에 전달 안 됨)")
    check(re.search(r"--set\s+collectors\.perf_schema\\\.tablelocks=true", deploy) is not None,
          "deploy-all.sh: tablelocks 를 --set 으로 켜는 분기가 없다")
    check("${MYSQL_EPLUS_SET}" in deploy,
          "deploy-all.sh: 조립한 --set 인자를 helm 호출에 전달하지 않는다")
    helm = re.search(r"helm upgrade --install mysql-exporter(.*?)--wait", deploy, re.S)
    check(helm is not None and "${MYSQL_EPLUS_SET}" in helm.group(1),
          "deploy-all.sh: MySQL exporter helm 호출 안에 E+ --set 인자가 없다")


# =============================================================================
# 6. 등급 tier 이름이 실제 collector 파일과 일치하는지
# =============================================================================
def test_tier_names_match_collector_files():
    cm_dir = os.path.join(ROOT, "custom-metrics", "mysql", "sql-exporter")
    if not os.path.isdir(cm_dir):
        return
    names = set()
    for fn in sorted(os.listdir(cm_dir)):
        if not fn.endswith((".yaml", ".yml")):
            continue
        with open(os.path.join(cm_dir, fn), encoding="utf-8") as fh:
            doc = yaml.safe_load(fh)
        if isinstance(doc, dict) and doc.get("collector_name"):
            names.add(doc["collector_name"])
    check(bool(names), "custom-metrics/mysql/sql-exporter 에서 collector_name 을 읽지 못했다")
    referenced = set()
    for rel, text in deploy_sources():
        referenced |= set(re.findall(r"\bmysql_(?:realtime|standard|deep)\b", text))
    missing = referenced - names
    check(not missing,
          f"배포 스크립트가 참조하는 collector 이름이 파일에 없다: {sorted(missing)} "
          f"(존재: {sorted(names)}) — sql_exporter 가 기동 실패하거나 지표가 비게 된다")


def main():
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    if failures:
        print("FAIL (%d)" % len(failures))
        for f in failures:
            print("  - " + f)
        return 1
    print("PASS: MySQL 커스텀 사이드카 배선 + E+ 내장 컬렉터 옵션 배선 검증 통과")
    return 0


if __name__ == "__main__":
    sys.exit(main())
