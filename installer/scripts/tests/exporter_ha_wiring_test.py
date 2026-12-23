# -*- coding: utf-8 -*-
"""EXPORTER-HA-1 — Exporter 2개(HA) 수집 배선 오프라인 검증.

두 레포 공용 테스트(PRODUCTION: deploy.sh / WORKSHOP: deploy-all.sh).
문자열 존재 확인이 아니라 (1) 스크립트가 '실제로 생성하는' scrape config 를 bash 로
렌더링하고 (2) relabel 규칙을 시뮬레이션해 Pod 단위 타겟 선택·라벨 결과를 검증한다.

검증 핵심:
  - Service ClusterIP(VIP) static 타겟이 남아 있지 않다(VIP 수집은 replica 2개를 번갈아
    수집해 counter 역행 → HA 불성립).
  - 같은 DB 의 두 replica 가 'pod 라벨만 다른' 두 시계열로 수집된다(동일 라벨셋이면
    중복 샘플로 데이터 손상).
  - instance/db_instance 는 DB 이름으로 고정되고, db-instance 라벨이 없으면 수집하지 않는다.
  - Ready 가 아닌 endpoint/Pod 는 수집하지 않는다.
  - 기본(엔진) job 과 커스텀(사이드카 9399) job 이 서로 섞이지 않는다.
  - Exporter 매니페스트에 prometheus.io/scrape 어노테이션이 없다(차트 기본 job 중복 수집 방지).
  - replicas>=2 / required anti-affinity(같은 DB 의 같은 Exporter 키) / PDB minAvailable=1.

실행: python3 scripts/tests/exporter_ha_wiring_test.py
  bash 가 없으면 렌더 단계는 SKIP 으로 보고한다(환경변수 EXPORTER_HA_TEST_BASH 로 지정 가능).
"""
import io
import os
import re
import shutil
import functools
import subprocess
import sys
import tempfile

try:
    import yaml
except ImportError:                                               # pragma: no cover
    print("PyYAML 필요: pip install pyyaml"); sys.exit(2)

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
failures = []
skips = []
checks = [0]

def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def check(cond, msg):
    checks[0] += 1
    if not cond:
        failures.append(msg)
    return bool(cond)


def read(rel):
    path = os.path.join(REPO, rel)
    if not os.path.exists(path):
        return None
    with io.open(path, encoding="utf-8") as fh:
        return fh.read()


def bash_bin():
    env = os.environ.get("EXPORTER_HA_TEST_BASH")
    if env and os.path.exists(env):
        return env
    found = shutil.which("bash")
    if found:
        return found
    for cand in (r"C:/Users/%s/AppData/Local/Programs/Git/bin/bash.exe" % os.environ.get("USERNAME", ""),
                 r"C:/Program Files/Git/bin/bash.exe"):
        if os.path.exists(cand):
            return cand
    return None


# =============================================================================
# relabel 시뮬레이터 (Prometheus relabel_configs 의 부분집합)
# =============================================================================
def _apply_replacement(repl, match):
    def g(m):
        idx = int(m.group(1) or m.group(2))
        try:
            return match.group(idx) or ""
        except Exception:                                          # noqa: BLE001
            return ""
    return re.sub(r"\$\{(\d+)\}|\$(\d+)", g, repl)


def relabel(job, meta):
    """SD 메타 라벨 dict → 최종 라벨 dict (drop 되면 None)."""
    labels = dict(meta)
    labels.setdefault("job", job.get("job_name"))
    labels.setdefault("instance", meta.get("__address__", ""))
    for rule in job.get("relabel_configs", []) or []:
        action = rule.get("action", "replace")
        regex = rule.get("regex", "(.*)")
        if action == "labelmap":
            for k in list(labels):
                m = re.fullmatch(str(regex), k)
                if m:
                    labels[_apply_replacement(rule.get("replacement", "$1"), m)] = labels[k]
            continue
        srcs = rule.get("source_labels", [])
        value = ";".join(str(labels.get(s, "")) for s in srcs)
        m = re.fullmatch(str(regex), value)
        if action == "keep":
            if not m:
                return None
            continue
        if action == "drop":
            if m:
                return None
            continue
        if action in ("replace", None):
            target = rule.get("target_label")
            if not target:
                continue
            if srcs and not m:
                continue                      # 매칭 실패 시 보존(Prometheus 동작)
            repl = str(rule.get("replacement", "$1"))
            labels[target] = _apply_replacement(repl, m) if m else repl
            continue
        raise AssertionError("지원하지 않는 relabel action: %s" % action)
    return {k: v for k, v in labels.items() if not k.startswith("__")}


# =============================================================================
# PRODUCTION: deploy.sh 가 실제로 생성하는 extra-scrape-configs.yaml 렌더
# =============================================================================
YQ_STUB = r'''
import re, sys, yaml
q, path = sys.argv[1], sys.argv[2]
doc = yaml.safe_load(open(path, encoding="utf-8")) or {}
q = q.strip()
m = re.fullmatch(r"\.databases\.(\w+) \| length", q)
if m:
    print(len(((doc.get("databases") or {}).get(m.group(1))) or [])); sys.exit(0)
m = re.fullmatch(r'\.databases\.(\w+)\[(\d+)\]\.name', q)
if m:
    print(doc["databases"][m.group(1)][int(m.group(2))]["name"]); sys.exit(0)
print("null")
'''

FIXTURES = {
    # 복수 엔진 + 복수 인스턴스
    "multi": {"databases": {
        "aurora_mysql": [{"name": "mysql-db1"}, {"name": "mysql-db2"}],
        "aurora_postgresql": [{"name": "pg-db1"}],
        "rds_sqlserver": [{"name": "mssql-db1"}],
        "elasticache_redis": [{"name": "redis-db1"}],
        "rds_oracle": [{"name": "ora-db1"}],
        "dynamodb": [{"name": "ddb-t1"}]}},
    # config.yaml 이 전부 비어 있어도(= 자동 탐색 전용 환경) 엔진 job 은 나와야 한다
    "empty": {"databases": {"aurora_mysql": [], "aurora_postgresql": [], "rds_sqlserver": [],
                            "elasticache_redis": [], "rds_oracle": [], "dynamodb": []}},
}


def extract_shell_function(text, name):
    start = text.index("%s() {" % name)
    i = text.index("\n", start) + 1
    while True:
        line_end = text.index("\n", i) + 1
        if text[i:line_end].rstrip("\n") == "}":
            return text[start:line_end]
        i = line_end


def render_prod_scrape(deploy_sh, fixture):
    bash = bash_bin()
    if not bash:
        return "NO_BASH"
    tmp = tempfile.mkdtemp(prefix="exphatest-")
    os.makedirs(os.path.join(tmp, ".generated"), exist_ok=True)
    os.makedirs(os.path.join(tmp, "scripts"), exist_ok=True)
    shutil.copyfile(os.path.join(REPO, "scripts", "dbops_redis_scrape.py"),
                    os.path.join(tmp, "scripts", "dbops_redis_scrape.py"))
    with io.open(os.path.join(tmp, "yq_stub.py"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(YQ_STUB)
    with io.open(os.path.join(tmp, "config.yaml"), "w", encoding="utf-8", newline="\n") as fh:
        yaml.safe_dump(fixture, fh)
    funcs = "".join(extract_shell_function(deploy_sh, n) for n in
                    ("_exporter_scrape_block", "_sidecar_scrape_block", "update_prometheus_scrape_config"))
    harness = (
        "set -u\n"
        'SCRIPT_DIR="%s"\n' % tmp.replace("\\", "/") +
        'NAMESPACE="observability"\n'
        'CONFIG_FILE="%s/config.yaml"\n' % tmp.replace("\\", "/") +
        "log_step(){ :; }; log_info(){ :; }; log_warn(){ :; }; log_error(){ :; }\n"
        # Git bash PATH 에 python3 가 없는 환경이 있다. 조용히 빈 값이 되면 count 기반
        # 조건부 job(oracle/dynamodb)이 렌더되지 않은 채 테스트가 통과해 버리므로
        # 부모 인터프리터 절대 경로로 호출한다.
        'yq(){ "%s" "%s/yq_stub.py" "$1" "$2"; }\n' % (
            sys.executable.replace("\\", "/"), tmp.replace("\\", "/")) +
        "helm(){ :; }\n"
        # This test renders scrape YAML only. Live reload/promtool behavior has
        # its own tests and real-cluster evidence; do not run it against stubs.
        "python3(){ case \"$1\" in */verify-prometheus-config.py) return 0;; *) \"%s\" \"$@\";; esac; }\n" % sys.executable.replace("\\", "/")
        + funcs +
        "update_prometheus_scrape_config\n")
    hpath = os.path.join(tmp, "harness.sh")
    with io.open(hpath, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(harness)
    proc = _run([bash, hpath], capture_output=True)
    out = os.path.join(tmp, ".generated", "extra-scrape-configs.yaml")
    if proc.returncode != 0 or not os.path.exists(out):
        return "RENDER_FAIL: rc=%s err=%s" % (proc.returncode, proc.stderr.decode("utf-8", "replace")[-800:])
    with io.open(out, encoding="utf-8") as fh:
        text = fh.read()
    return text


def ep(managed_by="deploy-sh", etype="mysql", db="mysql-db1", port="metrics",
       pod="mysql-exporter-mysql-db1-aaaa", ready="true", component="database-exporter",
       ns="observability", addr="10.0.1.11:9104", account="111122223333", region="ap-northeast-2"):
    """endpoints role SD 메타 라벨 1개 타겟."""
    out = {
        "__address__": addr,
        "__meta_kubernetes_namespace": ns,
        "__meta_kubernetes_endpoint_port_name": port,
        "__meta_kubernetes_endpoint_ready": ready,
        "__meta_kubernetes_pod_name": pod,
        "__meta_kubernetes_service_label_component": component,
    }
    if managed_by is not None:
        out["__meta_kubernetes_service_label_managed_by"] = managed_by
    if etype is not None:
        out["__meta_kubernetes_service_label_exporter_type"] = etype
    if db is not None:
        out["__meta_kubernetes_service_label_db_instance"] = db
    if account is not None:
        out["__meta_kubernetes_service_label_account_id"] = account
    if region is not None:
        out["__meta_kubernetes_service_label_region"] = region
    return out


REQUIRED_LABELS = ("job", "instance", "db_instance", "db_engine", "pod", "namespace")


def assert_two_replicas(job, meta_a, meta_b, where):
    a = relabel(job, meta_a)
    b = relabel(job, meta_b)
    if not check(a is not None and b is not None, "%s: 두 replica 중 수집되지 않는 타겟이 있다" % where):
        return
    for lbl in REQUIRED_LABELS:
        check(a.get(lbl), "%s: 필수 라벨 %s 누락 (%r)" % (where, lbl, a))
    check(a["instance"] == a["db_instance"],
          "%s: instance 가 DB 이름(db_instance)이 아니다 — Pod 교체마다 시계열이 끊긴다 (%r)" % (where, a))
    diff = {k for k in set(a) | set(b) if a.get(k) != b.get(k)}
    check(diff == {"pod"},
          "%s: 두 replica 시계열이 pod 라벨만으로 구분되지 않는다(차이: %s). "
          "동일하면 중복 샘플, 그 외 라벨이 다르면 max without(pod) 중복 제거가 깨진다" % (where, sorted(diff)))


def test_production():
    deploy_sh = read("deploy.sh")
    if deploy_sh is None:
        return
    for fx_name, fixture in FIXTURES.items():
        rendered = render_prod_scrape(deploy_sh, fixture)
        if rendered == "NO_BASH":
            skips.append("PRODUCTION 렌더 SKIP: bash 없음 (EXPORTER_HA_TEST_BASH 로 지정)")
            return
        if rendered.startswith("RENDER_FAIL"):
            check(False, "PRODUCTION[%s] scrape config 렌더 실패: %s" % (fx_name, rendered))
            return
        try:
            jobs = yaml.safe_load(rendered)
        except Exception as exc:                                   # noqa: BLE001
            check(False, "PRODUCTION[%s] 렌더 결과 YAML 파싱 실패: %s" % (fx_name, exc)); continue
        if not check(isinstance(jobs, list) and jobs, "PRODUCTION[%s] job 목록이 아니다" % fx_name):
            continue
        names = [j["job_name"] for j in jobs]
        check(len(names) == len(set(names)),
              "PRODUCTION[%s] job_name 중복 — Prometheus 가 설정을 거부한다: %s" % (fx_name, names))
        for want in ("mysql", "postgresql", "mssql", "redis",
                     "mysql-sqlexporter", "mysql-sqlexporter-autodiscovery",
                     "mssql-sqlexporter", "mssql-sqlexporter-autodiscovery"):
            check(want in names, "PRODUCTION[%s] job 누락: %s" % (fx_name, want))
        by = {j["job_name"]: j for j in jobs}
        sys.path.insert(0, os.path.join(REPO, "scripts"))
        from dbops_redis_scrape import redis_scrape_relabel
        expected_redis_relabel = yaml.safe_load(redis_scrape_relabel("endpoints", 0))
        for job in jobs:
            job_name = job["job_name"]
            scrape_rules = [rule for rule in job.get("relabel_configs", [])
                            if rule.get("target_label", "").startswith("__scrape_")]
            check(scrape_rules == (expected_redis_relabel if job_name == "redis" else []),
                  "PRODUCTION[%s] %s job scrape relabel 계약 불일치: %r" % (fx_name, job_name, scrape_rules))
        if fx_name == "multi":
            # EXPORTER-HA-2: 모든 엔진 job 이 존재하는 fixture 에서만 교차 검증(oracle 포함)
            check("oracle" in names,
                  "PRODUCTION[%s] oracle job 누락 — config 에 rds_oracle 가 있으면 전용 job 이 필요하다" % fx_name)
            test_service_keep_crosscheck(jobs)
            # freeze v2 §7c: base job 과 사이드카 job 의 조인 라벨이 같은 DB 에서 동일해야 한다
            for base_job, side_job, etype, db in (
                    ("mysql", "mysql-sqlexporter", "mysql", "mysql-db1"),
                    ("mysql", "mysql-sqlexporter-autodiscovery", "mysql", "mysql-db1"),
                    ("mssql", "mssql-sqlexporter", "sqlserver", "mssql-db1"),
                    ("mssql", "mssql-sqlexporter-autodiscovery", "sqlserver", "mssql-db1")):
                if base_job not in by or side_job not in by:
                    continue
                mb = "auto-discovery" if side_job.endswith("-autodiscovery") else "deploy-sh"
                base_meta = ep(managed_by=mb, etype=etype, db=db, port="metrics",
                               component="database-exporter", pod="base-a")
                side_meta = ep(managed_by=mb, etype=etype, db=db, port="sqlexp",
                               component="sql-exporter-sidecar", pod="side-a")
                assert_crossjob_identity(by[base_job], by[side_job], base_meta, side_meta,
                                         "PRODUCTION %s↔%s" % (base_job, side_job))

        # (1) VIP(static_configs) 금지 — cloudwatch-exporter(단일 replica) 만 예외
        for j in jobs:
            for sc in j.get("static_configs") or []:
                for tgt in sc.get("targets") or []:
                    check(tgt.startswith("cloudwatch-exporter:"),
                          "PRODUCTION[%s] job %s 가 Service VIP static 타겟을 쓴다(%s) — "
                          "replica 2개를 번갈아 수집해 HA/rate 가 깨진다" % (fx_name, j["job_name"], tgt))

        # (2) 엔진 job: endpoints 디스커버리 + 네임스페이스 한정
        for job_name, etype in (("mysql", "mysql"), ("postgresql", "postgresql"),
                                ("mssql", "sqlserver"), ("redis", "redis")):
            j = by.get(job_name)
            if not j:
                continue
            sd = j.get("kubernetes_sd_configs") or []
            check(bool(sd) and sd[0].get("role") == "endpoints",
                  "PRODUCTION[%s] %s job 이 endpoints 디스커버리가 아니다" % (fx_name, job_name))
            check(sd and sd[0].get("namespaces", {}).get("names") == ["observability"],
                  "PRODUCTION[%s] %s job 디스커버리가 배포 네임스페이스로 한정되지 않았다" % (fx_name, job_name))

            # 두 replica (static 경로)
            assert_two_replicas(
                j,
                ep(etype=etype, db="db-%s" % etype, pod="exp-%s-aaaa" % etype),
                ep(etype=etype, db="db-%s" % etype, pod="exp-%s-bbbb" % etype),
                "PRODUCTION[%s] %s static" % (fx_name, job_name))
            # 두 replica (자동 탐색 경로)
            assert_two_replicas(
                j,
                ep(managed_by="auto-discovery", etype=etype, db="db-%s" % etype, pod="ad-%s-aaaa" % etype),
                ep(managed_by="auto-discovery", etype=etype, db="db-%s" % etype, pod="ad-%s-bbbb" % etype),
                "PRODUCTION[%s] %s autodiscovery" % (fx_name, job_name))

            # 음성 케이스
            check(relabel(j, ep(etype=etype, ready="false")) is None,
                  "PRODUCTION[%s] %s job: Ready 아닌 endpoint 가 수집된다(기동/종료 중 up=0 혼입)" % (fx_name, job_name))
            no_db = relabel(j, ep(etype=etype, db=None))
            check(no_db is None,
                  "PRODUCTION[%s] %s job: db-instance 라벨 없는 Service 가 수집된다 → instance 가 "
                  "PodIP:port 로 남아 DB 식별이 깨진다 (결과=%r)" % (fx_name, job_name, no_db))
            check(relabel(j, ep(managed_by=None, etype=None, db=None, component=None)) is None,
                  "PRODUCTION[%s] %s job: 라벨 없는 제3의 Service endpoint 가 통과한다(job 오염)" % (fx_name, job_name))
            check(relabel(j, ep(etype=etype, port="sqlexp")) is None,
                  "PRODUCTION[%s] %s job: 사이드카 포트(sqlexp)가 기본 job 에 섞인다" % (fx_name, job_name))
            for other in ("mysql", "postgresql", "sqlserver", "redis"):
                if other == etype:
                    continue
                check(relabel(j, ep(etype=other)) is None,
                      "PRODUCTION[%s] %s job: 다른 엔진(%s) 대상이 통과한다" % (fx_name, job_name, other))

        # (3) 사이드카 job: managed-by 로 경로 분리, 기본 job 과 중복 없음
        for job_name, etype, managed in (("mysql-sqlexporter", "mysql", "deploy-sh"),
                                         ("mysql-sqlexporter-autodiscovery", "mysql", "auto-discovery"),
                                         ("mssql-sqlexporter", "sqlserver", "deploy-sh"),
                                         ("mssql-sqlexporter-autodiscovery", "sqlserver", "auto-discovery")):
            j = by.get(job_name)
            if not j:
                continue
            mine = dict(managed_by=managed, etype=etype, port="sqlexp",
                        component="sql-exporter-sidecar", db="db-%s" % etype)
            assert_two_replicas(j, ep(pod="side-a", **mine), ep(pod="side-b", **mine),
                                "PRODUCTION[%s] %s" % (fx_name, job_name))
            other = "auto-discovery" if managed == "deploy-sh" else "deploy-sh"
            check(relabel(j, ep(managed_by=other, etype=etype, port="sqlexp",
                                component="sql-exporter-sidecar")) is None,
                  "PRODUCTION[%s] %s: 다른 배포 경로(managed-by=%s) 사이드카까지 수집해 중복된다"
                  % (fx_name, job_name, other))
            check(relabel(j, ep(managed_by=managed, etype=etype, port="metrics",
                                component="database-exporter")) is None,
                  "PRODUCTION[%s] %s: 기본 Exporter(metrics) 가 커스텀 job 에 섞인다" % (fx_name, job_name))
            check(relabel(j, ep(managed_by=managed, etype=etype, port="sqlexp",
                                component="sql-exporter-sidecar", ready="false")) is None,
                  "PRODUCTION[%s] %s: Ready 아닌 사이드카 endpoint 가 수집된다" % (fx_name, job_name))

    # (4) 어노테이션 기반 중복 수집 경로가 남아 있지 않다
    check("prometheus.io/scrape" not in deploy_sh,
          "deploy.sh: Exporter 매니페스트에 prometheus.io/scrape 가 남아 있다 — 차트 기본 job"
          "(kubernetes-pods/kubernetes-service-endpoints)이 같은 endpoint 를 중복 수집한다")

    # (5) replica 기본 2 / PDB / required anti-affinity
    check("_yq_bool EXPORTER_HA '.monitoring.exporter_ha' true" in deploy_sh,
          "deploy.sh: exporter_ha 기본값이 true(HA 2개)가 아니거나 _yq_bool 안전 읽기를 쓰지 않는다")
    # EXPORTER-HA-2: yq 의 `//` 는 false 도 '없음' 으로 보므로 불리언 플래그에 쓰면 안 된다.
    for bad in re.findall(r"yq '[^']*// *(?:true|false)'", deploy_sh):
        check(False, "deploy.sh: 불리언에 yq `//` 사용 — 명시한 false 가 기본값으로 뒤집힌다: %s" % bad)
    check('if [[ "${EXPORTER_REPLICAS}" -ge 2 ]]; then' in deploy_sh,
          "deploy.sh: PDB 생성 조건이 replicas>=2 기준이 아니다")
    check(deploy_sh.count("requiredDuringSchedulingIgnoredDuringExecution") >= 5,
          "deploy.sh: required(hard) anti-affinity 가 엔진별로 적용되지 않았다")
    check("preferredDuringSchedulingIgnoredDuringExecution" not in deploy_sh,
          "deploy.sh: soft anti-affinity 가 남아 있다(두 replica 가 같은 노드에 몰릴 수 있음)")
    for app in ("mysql-exporter", "postgres-exporter", "mssql-exporter", "oracle-exporter", "redis-exporter"):
        check(re.search(r"matchLabels:\n                  app: %s\n                  target: \$\{name\}" % app,
                        deploy_sh) is not None,
              "deploy.sh: %s anti-affinity 키가 (app + target=DB) 조합이 아니다 — 엔진 전체를 키로 쓰면 "
              "DB 수 > 노드 수에서 Pending, DB 를 빼면 다른 DB replica 까지 배제된다" % app)

    # (6) HA 룰 계층: canonical/aliases 는 필수 인자, 호환 파일은 선택(opt:) 인자로 전달된다
    check('"$RECORDING_HA_CANONICAL" "$RECORDING_HA_ALIASES"' in deploy_sh,
          "deploy.sh: canonical/aliases 가 병합 인자로 전달되지 않는다(파일만 있고 로드되지 않음)")
    check("recording-rules-exporter-ha.yaml" not in deploy_sh,
          "deploy.sh: 제거된 placeholder(recording-rules-exporter-ha.yaml) 참조가 남아 있다")


def test_production_templates():
    """자동 탐색 템플릿: replicas/affinity/PDB/라벨 계약 (렌더 후 구조 검증)."""
    vals = {"EXPORTER_NAME": "exporter-db1-abc", "NAMESPACE": "observability", "REPLICAS": "2",
            "DB_IDENTIFIER": "db1", "DB_ENGINE": "aurora_mysql", "ACCOUNT_ID": "111122223333",
            "REGION": "ap-northeast-2"}
    base = "auto-discovery/templates"
    if not os.path.isdir(os.path.join(REPO, base)):
        return
    for engine in ("mysql", "postgresql", "redis", "sqlserver"):
        rel = "%s/%s-exporter-template.yaml" % (base, engine)
        text = read(rel)
        if text is None:
            continue
        for k, v in vals.items():
            text = text.replace("${%s}" % k, v)
        # ${MYSQL_ES_ARGS}/${REDIS_SCRIPT_ARGS} 는 여러 줄로 전개되는 변수이고,
        # 전개 내용이 "args: 키 포함"인 경우와 "리스트 항목만"인 경우가 섞여 있다.
        # 빈 값(기본값)으로 전개되는 경로를 검증하려면 주석 줄로 치환하는 것이 안전하다.
        text = re.sub(r"(?m)^[ \t]*\$\{[A-Za-z_]+\}[ \t]*$", "          # expanded-elsewhere", text)
        text = re.sub(r"\$\{[A-Za-z_]+\}", "x", text)
        try:
            docs = [d for d in yaml.safe_load_all(text) if d]
        except Exception as exc:                                   # noqa: BLE001
            check(False, "%s YAML 파싱 실패: %s" % (rel, exc)); continue
        kinds = [d.get("kind") for d in docs]
        dep = next((d for d in docs if d.get("kind") == "Deployment"), None)
        if not check(dep is not None, "%s: Deployment 없음" % rel):
            continue
        check(str(dep["spec"].get("replicas")) == "2",
              "%s: replicas 가 2(HA)가 아니다" % rel)
        pod = dep["spec"]["template"]
        check(not pod["metadata"].get("annotations", {}).get("prometheus.io/scrape"),
              "%s: Pod 에 prometheus.io/scrape 가 남아 차트 기본 job 과 중복 수집된다" % rel)
        aff = (pod["spec"].get("affinity") or {}).get("podAntiAffinity") or {}
        check("requiredDuringSchedulingIgnoredDuringExecution" in aff,
              "%s: anti-affinity 가 required(hard) 가 아니다" % rel)
        check("preferredDuringSchedulingIgnoredDuringExecution" not in aff,
              "%s: soft anti-affinity 가 남아 있다" % rel)
        term = aff.get("requiredDuringSchedulingIgnoredDuringExecution", [{}])[0]
        check(term.get("topologyKey") == "kubernetes.io/hostname",
              "%s: anti-affinity topologyKey 가 hostname 이 아니다" % rel)
        sel = yaml.safe_dump(term.get("labelSelector", {}))
        check("exporter-db1-abc" in sel,
              "%s: anti-affinity 키가 이 Exporter(=DB 단위 app 라벨)로 한정되지 않았다" % rel)
        pdb = next((d for d in docs if d.get("kind") == "PodDisruptionBudget"), None)
        if check(pdb is not None, "%s: PodDisruptionBudget 없음 — 드레인/롤링 중 2개 동시 종료 가능" % rel):
            check(pdb["spec"].get("minAvailable") == 1, "%s: PDB minAvailable 이 1 이 아니다" % rel)
        for svc in [d for d in docs if d.get("kind") == "Service"]:
            lb = svc["metadata"].get("labels") or {}
            check(not (svc["metadata"].get("annotations") or {}).get("prometheus.io/scrape"),
                  "%s: Service %s 에 prometheus.io/scrape 가 남아 중복 수집된다" % (rel, svc["metadata"]["name"]))
            for key in ("managed-by", "exporter-type", "db-instance"):
                check(lb.get(key), "%s: Service %s 라벨 %s 누락 — 전용 job 이 선택하지 못한다"
                      % (rel, svc["metadata"]["name"], key))
        check("PodDisruptionBudget" in kinds, "%s: PDB 문서 누락" % rel)


# =============================================================================
# WORKSHOP: deploy-all.sh extraScrapeConfigs 렌더 + 계약 검증
# =============================================================================
def render_workshop_scrape(text):
    m = re.search(r"cat > /tmp/prometheus-extra-scrape\.yaml <<PROMSIDECAR\n(.*?)\nPROMSIDECAR\n", text, re.S)
    if not m:
        return None
    body = m.group(1)
    env = {"WS_MYSQL_DB_INSTANCE": "ws-mysql-writer", "WS_PG_DB_INSTANCE": "ws-postgresql-writer",
           "WS_MSSQL_DB_INSTANCE": "ws-sqlserver", "WS_REDIS_DB_INSTANCE": "ws-valkey",
           "ACCOUNT_ID": "111122223333", "AWS_REGION": "ap-northeast-2"}
    for k, v in env.items():
        body = body.replace("${%s}" % k, v)
    check("${" not in body, "WORKSHOP extraScrapeConfigs 에 미치환 변수가 남아 있다")
    return yaml.safe_load(yaml.safe_load(body)["extraScrapeConfigs"])


def pod_meta(release="mysql-exporter", app=None, port="9104", ready="true",
             pod="mysql-exporter-aaaa", ns="observability", addr="10.0.2.11:9104"):
    out = {"__address__": addr,
           "__meta_kubernetes_namespace": ns,
           "__meta_kubernetes_pod_name": pod,
           "__meta_kubernetes_pod_ready": ready,
           "__meta_kubernetes_pod_container_port_number": port}
    if release is not None:
        out["__meta_kubernetes_pod_label_app_kubernetes_io_instance"] = release
    if app is not None:
        out["__meta_kubernetes_pod_label_app"] = app
    return out


def test_workshop():
    text = read("deploy-all.sh")
    if text is None:
        return
    jobs = render_workshop_scrape(text)
    if not check(jobs is not None, "WORKSHOP: extraScrapeConfigs 히어독을 찾지 못했다"):
        return
    names = [j["job_name"] for j in jobs]
    check(len(names) == len(set(names)), "WORKSHOP job_name 중복: %s" % names)
    for want in ("mysql", "postgresql", "mssql", "redis", "mysql-sqlexporter", "mssql-sqlexporter"):
        check(want in names,
              "WORKSHOP job 누락: %s — 차트 기본 job(kubernetes-pods)만으로는 db_instance 라벨이 "
              "없어 레코딩 룰/경보(job=~\"mysql|postgresql|mssql|redis\")가 비게 된다" % want)
    by = {j["job_name"]: j for j in jobs}

    for j in jobs:
        check(not (j.get("static_configs")),
              "WORKSHOP job %s 가 static 타겟(Service VIP)을 쓴다 — replica 2개가 번갈아 수집된다"
              % j["job_name"])

    for job_name, release, port in (("mysql", "mysql-exporter", "9104"),
                                    ("postgresql", "postgres-exporter", "9187"),
                                    ("mssql", "mssql-exporter", "4000"),
                                    ("redis", "redis-exporter", "9121")):
        j = by.get(job_name)
        if not j:
            continue
        sd = (j.get("kubernetes_sd_configs") or [{}])[0]
        check(sd.get("role") == "pod",
              "WORKSHOP %s job 이 Pod 단위 디스커버리가 아니다" % job_name)
        check(sd.get("namespaces", {}).get("names") == ["observability"],
              "WORKSHOP %s job 디스커버리가 observability 로 한정되지 않았다" % job_name)
        assert_two_replicas(j,
                            pod_meta(release=release, port=port, pod="%s-aaaa" % release),
                            pod_meta(release=release, port=port, pod="%s-bbbb" % release),
                            "WORKSHOP %s" % job_name)
        # 인라인 매니페스트(app 라벨 규약)도 같은 job 이 수집한다
        assert_two_replicas(j,
                            pod_meta(release=None, app=release, port=port, pod="%s-inline-a" % release),
                            pod_meta(release=None, app=release, port=port, pod="%s-inline-b" % release),
                            "WORKSHOP %s(app 라벨 규약)" % job_name)
        check(relabel(j, pod_meta(release=release, port=port, ready="false")) is None,
              "WORKSHOP %s job: Ready 아닌 Pod 가 수집된다" % job_name)
        check(relabel(j, pod_meta(release=release, port="9399")) is None,
              "WORKSHOP %s job: 사이드카 포트(9399)가 기본 job 에 섞인다" % job_name)
        check(relabel(j, pod_meta(release="other-exporter", port=port)) is None,
              "WORKSHOP %s job: 다른 Exporter 릴리스가 통과한다" % job_name)

    # freeze v2 §7c: WORKSHOP 은 base job 이 환경변수 기본값으로, 사이드카 job 이 Service 라벨로
    #   db_instance 를 만든다. 두 값이 어긋나면 교차 job join 이 조용히 빈다.
    for base_job, side_job, release, port, db in (
            ("mysql", "mysql-sqlexporter", "mysql-exporter", "9104", "ws-mysql-writer"),
            ("mssql", "mssql-sqlexporter", "mssql-exporter", "4000", "ws-sqlserver")):
        if base_job not in by or side_job not in by:
            continue
        side_meta = ep(etype=None, managed_by=None, port="sqlexp",
                       component="sql-exporter-sidecar", db=db, pod="side-a")
        side_meta["__meta_kubernetes_service_label_app"] = release
        assert_crossjob_identity(by[base_job], by[side_job],
                                 pod_meta(release=release, port=port, pod="base-a"),
                                 side_meta,
                                 "WORKSHOP %s↔%s" % (base_job, side_job))

    for job_name, etype in (("mysql-sqlexporter", "mysql"), ("mssql-sqlexporter", "sqlserver")):
        j = by.get(job_name)
        if not j:
            continue
        mine = dict(etype=None, managed_by=None, port="sqlexp", component="sql-exporter-sidecar",
                    db="ws-%s" % etype)
        meta_a = ep(pod="side-a", **mine)
        meta_b = ep(pod="side-b", **mine)
        app = "mysql-exporter" if etype == "mysql" else "mssql-exporter"
        for m in (meta_a, meta_b):
            m["__meta_kubernetes_service_label_app"] = app
        assert_two_replicas(j, meta_a, meta_b, "WORKSHOP %s" % job_name)
        bad = ep(pod="side-c", **mine); bad["__meta_kubernetes_service_label_app"] = app
        bad["__meta_kubernetes_endpoint_ready"] = "false"
        check(relabel(j, bad) is None, "WORKSHOP %s: Ready 아닌 endpoint 가 수집된다" % job_name)
        bad2 = ep(pod="side-d", **mine); bad2["__meta_kubernetes_service_label_app"] = app
        del bad2["__meta_kubernetes_service_label_db_instance"]
        check(relabel(j, bad2) is None,
              "WORKSHOP %s: db_instance 라벨 없는 Service 가 수집된다(instance 가 PodIP 로 남음)" % job_name)

    # 비활성 경로(참고용)를 되살리지 않았는지 — db-discovery.sh 는 실행하지 않는다
    check(re.search(r"(?m)^\s*\./scripts/db-discovery\.sh", text) is None,
          "WORKSHOP: 참고용(reference-only) scripts/db-discovery.sh 가 다시 실행 경로에 들어왔다")
    check(re.search(r"(?m)^\s*source\s+\./ha-config/db-discovery-ha-patch\.sh", text) is None,
          "WORKSHOP: 미연결 패치(ha-config/db-discovery-ha-patch.sh)가 활성화됐다")
    check("ha-config/exporter-pdb.yaml" in text,
          "WORKSHOP: Exporter PDB 매니페스트가 배포 경로에 연결되지 않았다")
    check("recording-rules-exporter-ha.yaml" not in text,
          "WORKSHOP: 제거된 placeholder(recording-rules-exporter-ha.yaml) 참조가 남아 있다")
    check(re.search(r"replicas: 1\n  selector:\n    matchLabels:\n      app: mssql-exporter", text) is None,
          "WORKSHOP: mssql-exporter 가 아직 replicas: 1(단일 장애점)이다")

    # 차트 values: 어노테이션 제거 + required anti-affinity + replicaCount 2
    for rel in ("helm-charts/mysql-exporter/values.yaml", "helm-charts/postgres-exporter/values.yaml",
                "helm-charts/redis-exporter/values.yaml", "helm-charts/mssql-exporter/values.yaml"):
        vtext = read(rel)
        if vtext is None:
            continue
        v = yaml.safe_load(vtext)
        check("podAnnotations" not in v or not (v.get("podAnnotations") or {}).get("prometheus.io/scrape"),
              "%s: podAnnotations prometheus.io/scrape 가 남아 차트 기본 job 과 중복 수집된다" % rel)
        check(v.get("replicaCount") == 2, "%s: replicaCount 가 2(HA)가 아니다" % rel)
        aff = (v.get("affinity") or {}).get("podAntiAffinity") or {}
        check("requiredDuringSchedulingIgnoredDuringExecution" in aff,
              "%s: anti-affinity 가 required(hard) 가 아니다" % rel)
        term = aff.get("requiredDuringSchedulingIgnoredDuringExecution", [{}])[0]
        check(term.get("topologyKey") == "kubernetes.io/hostname",
              "%s: anti-affinity topologyKey 가 hostname 이 아니다" % rel)
        check("instance" in yaml.safe_dump(term.get("labelSelector", {})),
              "%s: anti-affinity 키가 릴리스(app.kubernetes.io/instance) 단위가 아니다" % rel)

    pdb_text = read("ha-config/exporter-pdb.yaml")
    if check(pdb_text is not None, "WORKSHOP: ha-config/exporter-pdb.yaml 없음"):
        docs = [d for d in yaml.safe_load_all(pdb_text) if d]
        check(len(docs) >= 5, "WORKSHOP PDB 문서 수 부족(%d) — Exporter 릴리스별 PDB 필요" % len(docs))
        for d in docs:
            check(d.get("kind") == "PodDisruptionBudget", "WORKSHOP PDB 파일에 다른 리소스가 섞였다")
            check(d["spec"].get("minAvailable") == 1, "WORKSHOP PDB minAvailable 이 1 이 아니다")


def test_ha_rule_loaders():
    """EXPORTER-HA-2: canonical + aliases 가 '필수' 로 로드되는지 — 없으면 배포 실패여야 한다."""
    canonical = "prometheus/recording-rules-ha-canonical.yaml"
    aliases = "prometheus/recording-rules-ha-aliases.yaml"
    docs = {}
    for rel in (canonical, aliases):
        text = read(rel)
        if not check(text is not None, "%s 없음 — HA 룰 필수 계층이 레포에 없다" % rel):
            continue
        docs[rel] = yaml.safe_load(text) or {}
        check(bool(docs[rel].get("groups")), "%s 에 groups 가 없다" % rel)

    # 세 파일의 record 이름이 겹치면 같은 시계열을 두 룰이 써서 평가가 충돌한다.
    seen = {}
    for rel in list(docs):
        text = read(rel)
        if text is None:
            continue
        for g in (yaml.safe_load(text) or {}).get("groups") or []:
            for r in g.get("rules") or []:
                name = r.get("record")
                if not name:
                    continue
                check(name not in seen,
                      "record 이름 중복: %s (%s, %s)" % (name, seen.get(name), rel))
                seen[name] = rel

    loader = read("deploy.sh")
    if loader:                                    # PRODUCTION
        for rel in (canonical, aliases):
            check(rel in loader, "deploy.sh 로더가 %s 를 참조하지 않는다" % rel)
        check("필수 recording rule 파일 누락" in loader,
              "deploy.sh: 필수 룰 파일 누락 시 배포를 중단하는 검사가 없다")
        check("recording-rules.yaml 없음 — recording rule 등록 건너뜀" not in loader,
              "deploy.sh: 룰 파일이 없을 때 경고 후 건너뛰는 분기가 남아 있다(조용한 부분 반영)")
        check("recording-rules-exporter-ha.yaml" not in loader,
              "deploy.sh: 제거된 placeholder(recording-rules-exporter-ha.yaml) 참조가 남아 있다")
    loader = read("deploy-all.sh")
    if loader:                                    # WORKSHOP
        for rel in (canonical, aliases):
            check(rel in loader, "deploy-all.sh 로더가 %s 를 참조하지 않는다" % rel)
        check("필수 HA recording rule 파일 누락" in loader,
              "deploy-all.sh: 필수 룰 파일 누락 시 배포를 중단하는 검사가 없다")
        check("Exporter HA 중복 제거 룰 건너뜀" not in loader,
              "deploy-all.sh: HA 룰을 경고 후 건너뛰는 분기가 남아 있다")
        check("db-monitoring-ha-canonical" in loader and "db-monitoring-ha-aliases" in loader,
              "deploy-all.sh: canonical/aliases 전용 AMP rule namespace 등록이 없다")


# =============================================================================
# EXPORTER-HA-2: HA 플래그/replica 검증 — load_config 의 실제 코드 조각을 bash 로 실행
# =============================================================================
BOOL_YQ_STUB = r'''
import re, sys, yaml
q, path = sys.argv[1].strip(), sys.argv[2]
doc = yaml.safe_load(open(path, encoding="utf-8")) or {}
if not re.fullmatch(r"(\.[A-Za-z_][\w]*)+", q):
    print("null"); sys.exit(0)
cur = doc
for part in q.lstrip(".").split("."):
    if not isinstance(cur, dict) or part not in cur:
        print("null"); sys.exit(0)
    cur = cur[part]
if cur is None:
    print("null")
elif isinstance(cur, bool):
    print("true" if cur else "false")
else:
    print(cur)
'''


def extract_block(text, start_marker, end_prefix):
    i = text.index(start_marker)
    j = text.index("\n", text.index(end_prefix, i)) + 1
    return text[i:j]


def run_ha_flag(deploy_sh, fixture):
    """config fixture → (rc, EXPORTER_HA, EXPORTER_REPLICAS, stderr)"""
    bash = bash_bin()
    if not bash:
        return None
    tmp = tempfile.mkdtemp(prefix="exphaflag-")
    with io.open(os.path.join(tmp, "yq_stub.py"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(BOOL_YQ_STUB)
    with io.open(os.path.join(tmp, "config.yaml"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(fixture)
    t = tmp.replace("\\", "/")
    body = extract_block(deploy_sh, "    _yq_bool EXPORTER_HA", '    log_info "Exporter HA:')
    harness = (
        "set -u\n"
        'CONFIG_FILE="%s/config.yaml"\n' % t +
        "log_info(){ :; }; log_warn(){ :; }; log_error(){ echo \"ERR: $*\" >&2; }\n"
        'yq(){ "%s" "%s/yq_stub.py" "$1" "$2"; }\n' % (sys.executable.replace("\\", "/"), t) +
        extract_shell_function(deploy_sh, "_yq_bool") +
        "load_config_ha(){\n" + body + "}\n"
        "load_config_ha\n"
        'printf "HA=%s REPLICAS=%s\\n" "$EXPORTER_HA" "$EXPORTER_REPLICAS"\n')
    hpath = os.path.join(tmp, "harness.sh")
    with io.open(hpath, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(harness)
    proc = _run([bash, hpath], capture_output=True)
    out = proc.stdout.decode("utf-8", "replace")
    m = re.search(r"HA=(\S+) REPLICAS=(\S+)", out)
    return (proc.returncode, m.group(1) if m else None, m.group(2) if m else None,
            proc.stderr.decode("utf-8", "replace"))


def test_exporter_ha_flag():
    deploy_sh = read("deploy.sh")
    if deploy_sh is None:
        return
    cases = [
        # (fixture, 기대 rc, 기대 HA, 기대 replicas, 설명)
        ("monitoring: {}\n", 0, "true", "2",
         "플래그 미지정 → 기본 HA(2)"),
        ("monitoring:\n  exporter_ha: true\n", 0, "true", "2",
         "exporter_ha: true → HA(2)"),
        ("monitoring:\n  exporter_ha: false\n", 0, "false", "1",
         "exporter_ha: false 를 명시하면 비HA(1) — yq `//` 버그 회귀 테스트"),
        ("monitoring:\n  exporter_ha: false\n  default_replicas: 4\n", 0, "false", "1",
         "비HA 명시는 default_replicas 와 무관하게 1"),
        ("monitoring:\n  exporter_ha: true\n  default_replicas: 3\n", 0, "true", "3",
         "HA + default_replicas 3 → 3"),
        ("monitoring:\n  exporter_ha: ~\n", 0, "true", "2",
         "명시적 null → 기본 HA(2)"),
        ("monitoring:\n  default_replicas: 1\n", 1, None, None,
         "HA 모드 + default_replicas 1 → HA 가 아니므로 실패해야 한다"),
        ("monitoring:\n  default_replicas: 0\n", 1, None, None,
         "HA 모드 + default_replicas 0 → 실패"),
        ("monitoring:\n  default_replicas: -2\n", 1, None, None,
         "HA 모드 + 음수 replica → 실패"),
        ("monitoring:\n  default_replicas: two\n", 1, None, None,
         "HA 모드 + 비정수 replica → 실패"),
        ("monitoring:\n  exporter_ha: yes-please\n", 1, None, None,
         "불리언이 아닌 플래그 값 → 실패(조용히 기본값으로 넘기지 않는다)"),
    ]
    for fixture, want_rc, want_ha, want_rep, desc in cases:
        res = run_ha_flag(deploy_sh, fixture)
        if res is None:
            skips.append("HA 플래그 테스트: bash 없음")
            return
        rc, ha, rep, err = res
        if want_rc != 0:
            check(rc != 0, "HA 플래그(%s): 실패해야 하는데 rc=0 (HA=%s replicas=%s)" % (desc, ha, rep))
            continue
        if not check(rc == 0, "HA 플래그(%s): rc=%s err=%s" % (desc, rc, err[-300:])):
            continue
        check(ha == want_ha, "HA 플래그(%s): EXPORTER_HA=%s (기대 %s)" % (desc, ha, want_ha))
        check(rep == want_rep, "HA 플래그(%s): EXPORTER_REPLICAS=%s (기대 %s)" % (desc, rep, want_rep))


# =============================================================================
# EXPORTER-HA-2: "실제 Service 문서" ↔ "실제 job keep" 교차 검증
#   수동(deploy.sh 히어독) / 자동 탐색(auto-discovery 템플릿) 양쪽의 Service 라벨·포트 이름을
#   파일에서 그대로 읽어 endpoints SD 메타 라벨로 만들고, 렌더된 전체 job 목록에 통과시킨다.
#   - 각 Service endpoint 는 '정확히 한 job' 에만 선택돼야 한다(중복 수집 금지).
#   - 두 replica 는 pod 라벨만 달라야 한다(독립 타겟 + max without(pod) 중복 제거).
# =============================================================================
SVC_VARS = {"name": "db1", "AWS_ACCOUNT_ID": "111122223333", "AWS_REGION": "ap-northeast-2",
            "EXPORTER_NAME": "exporter-db1-abc", "NAMESPACE": "observability", "REPLICAS": "2",
            "DB_IDENTIFIER": "db1", "DB_ENGINE": "aurora_mysql", "ACCOUNT_ID": "111122223333",
            "REGION": "ap-northeast-2"}

_TERMINATORS = re.compile(r"^(---|[A-Z][A-Z0-9_]*EOF|EOF|apiVersion:|[a-z_]+\(\)|\}|fi|done)\s*$")


def _subst(text):
    for k, v in SVC_VARS.items():
        text = text.replace("${%s}" % k, v)
    return re.sub(r"\$\{[A-Za-z_]+[^}]*\}", "x", text)


def iter_service_docs(text):
    """파일 텍스트에서 kind: Service 문서를 뽑아 (labels, [port names]) 로 반환."""
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if line.strip() != "kind: Service":
            continue
        block = ["kind: Service"]
        for nxt in lines[i + 1:]:
            if _TERMINATORS.match(nxt) or (nxt and not nxt[0].isspace() and not nxt.startswith("#")
                                           and not nxt.rstrip().endswith(":")):
                break
            if nxt.lstrip().startswith("#"):
                continue
            block.append(nxt)
        try:
            doc = yaml.safe_load(_subst("\n".join(block)))
        except Exception:                                          # noqa: BLE001
            continue
        if not isinstance(doc, dict) or doc.get("kind") != "Service":
            continue
        labels = (doc.get("metadata") or {}).get("labels") or {}
        ports = [p.get("name") for p in ((doc.get("spec") or {}).get("ports") or []) if isinstance(p, dict)]
        yield (doc.get("metadata") or {}).get("name"), labels, ports


def meta_from_service(labels, port, pod, ns="observability"):
    meta = {"__address__": "10.0.1.11:9999",
            "__meta_kubernetes_namespace": ns,
            "__meta_kubernetes_endpoint_port_name": port,
            "__meta_kubernetes_endpoint_ready": "true",
            "__meta_kubernetes_pod_name": pod}
    for k, v in labels.items():
        meta["__meta_kubernetes_service_label_" + k.replace("-", "_")] = str(v)
    return meta


def test_service_keep_crosscheck(jobs):
    deploy_sh = read("deploy.sh")
    sources = []
    if deploy_sh:
        sources.append(("deploy.sh(수동)", deploy_sh))
    for engine in ("mysql", "postgresql", "redis", "sqlserver"):
        rel = "auto-discovery/templates/%s-exporter-template.yaml" % engine
        t = read(rel)
        if t:
            sources.append((rel + "(자동 탐색)", t))
    seen = 0
    for where, text in sources:
        for svc_name, labels, ports in iter_service_docs(text):
            if labels.get("component") not in ("database-exporter", "sql-exporter-sidecar"):
                continue            # dynamodb/cloudwatch 등 엔진 exporter 가 아닌 Service
            if labels.get("exporter-type") in (None, "dynamodb-cloudwatch"):
                continue
            for port in ports:
                if port not in ("metrics", "sqlexp"):
                    continue
                seen += 1
                a = meta_from_service(labels, port, "pod-a")
                b = meta_from_service(labels, port, "pod-b")
                # static_configs 전용 job(cloudwatch 등)은 K8s SD 대상이 아니므로 제외한다.
                sd_jobs = [j for j in jobs if j.get("kubernetes_sd_configs")]
                hits = [j["job_name"] for j in sd_jobs if relabel(j, a) is not None]
                desc = "%s / Service %s / port %s" % (where, svc_name, port)
                if not check(len(hits) == 1,
                             "%s: 이 endpoint 를 선택하는 job 이 %d 개다(%s) — 0 이면 미수집, "
                             "2 이상이면 같은 타겟을 여러 job 이 중복 수집한다" % (desc, len(hits), hits)):
                    continue
                job = next(j for j in sd_jobs if j["job_name"] == hits[0])
                assert_two_replicas(job, a, b, desc)
                nr = dict(a); nr["__meta_kubernetes_endpoint_ready"] = "false"
                check(relabel(job, nr) is None,
                      "%s: Ready=false endpoint 가 job %s 에 수집된다" % (desc, hits[0]))
                noid = dict(a); noid.pop("__meta_kubernetes_service_label_db_instance", None)
                check(relabel(job, noid) is None,
                      "%s: db-instance 라벨 없는 Service 가 job %s 에 수집된다" % (desc, hits[0]))
    check(seen >= 8, "교차 검증 대상 Service endpoint 가 %d 개뿐이다 — 파서가 문서를 놓쳤을 수 있다" % seen)


# =============================================================================
# EXPORTER-HA-2 (freeze v2 §7c): 같은 DB 에 대해 base job 과 사이드카 job 이
#   account_id / region / namespace / instance / db_instance / db_engine 을 '동일한 값'으로
#   내보내야 한다. 하나라도 다르면 교차 job 상관 join 이 조용히 빈 결과를 낸다.
#   또한 한쪽에만 있는 추가 라벨(app 등)도 라벨 집합을 어긋나게 하므로 금지한다.
# =============================================================================
JOIN_KEYS = ("account_id", "region", "namespace", "instance", "db_instance", "db_engine")


def assert_crossjob_identity(base, side, base_meta, side_meta, where):
    a = relabel(base, base_meta)
    b = relabel(side, side_meta)
    if not check(a is not None and b is not None,
                 "%s: base/사이드카 중 수집되지 않는 쪽이 있다 (base=%s, side=%s)"
                 % (where, a is not None, b is not None)):
        return
    for key in JOIN_KEYS:
        check(a.get(key) and a.get(key) == b.get(key),
              "%s: %s 가 base(%r) 와 사이드카(%r) 에서 다르다 — 교차 job join 결과가 빈다"
              % (where, key, a.get(key), b.get(key)))
    extra_a = set(a) - set(b)
    extra_b = set(b) - set(a)
    check(not (extra_a or extra_b),
          "%s: 라벨 집합이 다르다(base 전용 %s / 사이드카 전용 %s) — ignoring/without 조인이 깨진다"
          % (where, sorted(extra_a), sorted(extra_b)))


def test_chart_label_contract():
    """로컬에 차트 소스가 있는 경우에 한해 keep 라벨 계약을 실제 템플릿으로 확인한다."""
    helpers = read("helm-charts/mssql-exporter/templates/_helpers.tpl")
    deploy_tpl = read("helm-charts/mssql-exporter/templates/deployment.yaml")
    if helpers is None or deploy_tpl is None:
        skips.append("차트 라벨 계약: 로컬 차트 소스 없음(업스트림 차트는 helm 없이 검증 불가)")
        return
    sel = re.search(r'define "mssql-exporter\.selectorLabels"(.*?){{- end }}', helpers, re.S)
    if not check(sel is not None, "mssql-exporter 차트: selectorLabels 정의를 찾을 수 없다"):
        return
    body = sel.group(1)
    check("app.kubernetes.io/instance: {{ .Release.Name }}" in body,
          "mssql-exporter 차트: Pod 라벨 app.kubernetes.io/instance 가 Release.Name 이 아니다 "
          "— keep 정규식(릴리스명 기준)이 Pod 를 선택하지 못한다")
    check("selectorLabels" in deploy_tpl.split("template:")[1],
          "mssql-exporter 차트: Pod template 라벨이 selectorLabels 가 아니다")
    # Pod 어노테이션은 values 에서만 올 수 있으므로 values 에 prometheus.io/* 가 없어야 한다
    vals = read("helm-charts/mssql-exporter/values.yaml") or ""
    check("prometheus.io/scrape" not in vals,
          "mssql-exporter values: prometheus.io/scrape 가 남아 차트 기본 job 과 중복 수집된다")


def test_db_instance_defaults_vs_cfn():
    """WS_*_DB_INSTANCE 기본값이 CloudFormation 이 실제로 만드는 식별자와 같은지 확인한다.

    db_instance 는 라벨 계약의 조인 키이므로, 기본값이 실제 RDS/ElastiCache 식별자와
    다르면 CloudWatch 쪽 시계열과 조인되지 않는다(경보가 조용히 비어 버린다).
    """
    text = read("deploy-all.sh")
    db_cfn = read("infrastructure/database-stack.yaml")
    cache_cfn = read("infrastructure/cache-stack.yaml")
    if text is None or db_cfn is None or cache_cfn is None:
        skips.append("db_instance↔CFN 대조: workshop 인프라 템플릿 없음(PRODUCTION 은 config.yaml 계약)")
        return

    # CFN 이 선언한 식별자 접미사 수집 (!Sub '${EnvironmentName}-<suffix>')
    declared = set()
    for src in (db_cfn, cache_cfn):
        for m in re.finditer(
                r"(?:DBInstanceIdentifier|DBClusterIdentifier|ReplicationGroupId):\s*!Sub\s*"
                r"[\"']\$\{EnvironmentName\}-([^\"']+)[\"']", src):
            declared.add(m.group(1))
    check(declared, "CFN 템플릿에서 ${EnvironmentName}- 기반 DB 식별자를 찾지 못했다")

    expected = {
        "WS_MYSQL_DB_INSTANCE": "mysql-writer",
        "WS_PG_DB_INSTANCE": "postgresql-writer",
        "WS_MSSQL_DB_INSTANCE": "sqlserver",
        "WS_REDIS_DB_INSTANCE": "valkey-cluster",
    }
    for var, suffix in expected.items():
        m = re.search(r'^%s="\$\{%s:-\$\{WORKSHOP_NAME\}-([^}"]+)\}"' % (var, var),
                      text, re.M)
        if not check(m is not None, "deploy-all.sh: %s 기본값 정의를 찾지 못했다" % var):
            continue
        got = m.group(1)
        check(got in declared,
              "%s 기본값 접미사 '%s' 가 CFN 선언 식별자(%s)에 없다 — 존재하지 않는 "
              "db_instance 라벨이 붙는다" % (var, got, sorted(declared)))
        check(got == suffix,
              "%s 기본값이 '%s' 인데 CFN 실제 식별자는 '%s' 다" % (var, got, suffix))

    # EnvironmentName 은 반드시 WORKSHOP_NAME 으로 전달돼야 위 접두사 가정이 성립한다
    for stack in ("database-stack.yaml", "cache-stack.yaml"):
        i = text.find(stack)
        check(i > 0, "deploy-all.sh: %s 배포 호출을 찾지 못했다" % stack)
        if i > 0:
            window = text[i:i + 1500]
            check("ParameterKey=EnvironmentName,ParameterValue=${WORKSHOP_NAME}" in window,
                  "%s 배포에 EnvironmentName=${WORKSHOP_NAME} 가 전달되지 않는다 — "
                  "db_instance 기본값 접두사 가정이 깨진다" % stack)


def main():
    test_ha_rule_loaders()
    test_db_instance_defaults_vs_cfn()
    test_chart_label_contract()
    test_exporter_ha_flag()
    test_production()
    test_production_templates()
    test_workshop()
    print("checks=%d  failures=%d" % (checks[0], len(failures)))
    for s in skips:
        print("  [SKIP] %s" % s)
    for f in failures:
        print("  [FAIL] %s" % f)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
