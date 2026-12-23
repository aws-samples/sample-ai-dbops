#!/usr/bin/env python3
"""
collector_wiring_parity_test.py — 수집 배선(스크레이프/자동 탐색) 오프라인 패리티 검증

왜 필요한가:
  (1) 자동 탐색(auto-discovery)으로 배포된 기본 Exporter(mysqld 9104 / postgres 9187 /
      awaragi mssql 4000 / redis 9121)는 config.yaml 에 없어 Production 의 static_configs
      로 수집되지 않았고, 차트 기본 job(kubernetes-pods / kubernetes-service-endpoints)에만
      걸려 job 라벨이 'mysql|postgresql|mssql|redis' 가 아니었다. 그 결과
      availability/engine 경보(job=~"mysql|postgresql|mssql|redis")와 db_instance 기준
      레코딩 룰/대시보드에서 자동 탐색 대상이 조용히 빠진다.
  (2) sql_exporter 사이드카(9399)는 전용 job 이 Service 포트 이름 'sqlexp' 로 keep 하므로,
      포트 이름이나 선택 라벨(exporter-type) 하나만 빠져도 커스텀 tier 지표가 no-data 가 된다.
  (3) 이미 존재하는 Deployment 는 자동 탐색이 재조정하지 않는다 → 나중에 추가된 배선은
      기존 대상에 반영되지 않는다. 최소한 "무엇이 빠졌는지" 경고가 있어야 한다.
  (4) Redis Lua 커스텀 지표(--script → redis_script_values)는 메인 배포 경로에만 있었다.
      파일이 없으면 exporter 가 기동하지 못하므로 ConfigMap 존재 확인이 반드시 선행돼야 한다.

검증 방식(오프라인):
  - 생성 스크립트의 문자열 블록을 추출해 플레이스홀더를 고정 값으로 치환하여 YAML 로 파싱한다
    (실제 helm/kubectl/AWS 호출 없음, 루프는 대상 1개로 평탄화하므로 "대상 수" 자체는 보지 않는다).
  - keep relabel 규칙은 합성 메타 라벨 집합(static 대상 / 자동 탐색 대상 / 라벨 없는 무명 포트
    endpoint / 다른 엔진)으로 변이 검증한다.
  - 실환경 수집 결과(실제 메트릭 존재)는 검증하지 않는다.

실행: python3 scripts/tests/collector_wiring_parity_test.py   (종료코드 0 = 통과)
"""
import os
import re
import sys

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", ".."))

failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)


def read(rel):
    path = os.path.join(ROOT, rel)
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        return fh.read()


# ---------------------------------------------------------------------------
# keep relabel 변이 검증용 최소 엔진
# ---------------------------------------------------------------------------
def keep_matches(rule, labels):
    """단일 keep 규칙(source_labels 연결 + 완전 앵커 regex)의 판정을 재현한다."""
    joined = ";".join(labels.get(k, "") for k in rule["source_labels"])
    return re.fullmatch(rule["regex"], joined) is not None


STATIC_TARGET = {}                                    # static_configs 대상: 메타 라벨 없음
def ad_endpoint(engine, port_name="metrics", ns="observability"):
    return {
        "__meta_kubernetes_namespace": ns,
        "__meta_kubernetes_service_label_managed_by": "auto-discovery",
        "__meta_kubernetes_service_label_exporter_type": engine,
        "__meta_kubernetes_endpoint_port_name": port_name,
    }


UNLABELED_ENDPOINT = {"__meta_kubernetes_namespace": "observability"}   # 라벨 없음 + 무명 포트


# ---------------------------------------------------------------------------
# Production: deploy.sh 의 extra-scrape-configs 렌더링
# ---------------------------------------------------------------------------
def render_prod_scrape_jobs(deploy_sh):
    """update_prometheus_scrape_config 가 만드는 job 목록을 오프라인 렌더링한다."""
    start = deploy_sh.index("update_prometheus_scrape_config() {")
    body = deploy_sh[start:]
    body = body[: body.index("\n}\n")]

    # 헬퍼(_autodiscovery_relabel_block)의 heredoc 본문
    hstart = deploy_sh.index("_autodiscovery_relabel_block() {")
    helper = deploy_sh[hstart:]
    helper = helper[: helper.index("\nRELEOF\n")]
    helper_body = helper[helper.index("<<RELEOF\n") + len("<<RELEOF\n"):]

    def expand_helper(match):
        args = match.group(1).split()
        out = helper_body
        for idx, val in enumerate(args, 1):
            out = out.replace("${%d}" % idx, val)
        return out

    chunks = re.findall(r'scrape_configs\+="(.*?)"\n', body, re.S)
    text = "\n".join(chunks)
    text = re.sub(r"\$\(_autodiscovery_relabel_block ([^)]*)\)", expand_helper, text)
    text = text.replace("${NAMESPACE}", "observability")
    for var in ("${name}", "${mname}", "${sname}", "${oname}"):
        text = text.replace(var, "db1")
    # deploy.sh 의 후처리와 동일: 선행 4칸 제거 + 빈 줄 삭제
    lines = [ln[4:] if ln.startswith("    ") else ln for ln in text.split("\n") if ln.strip()]
    rendered = "\n".join(lines)
    return rendered, yaml.safe_load(rendered)


def test_production():
    deploy_sh = read("deploy.sh")
    if deploy_sh is None:
        return  # Workshop 레포
    rendered, jobs = render_prod_scrape_jobs(deploy_sh)
    check(isinstance(jobs, list) and jobs, "deploy.sh scrape config 렌더링 결과가 job 목록이 아님")
    names = [j["job_name"] for j in jobs]
    check(len(names) == len(set(names)),
          "Prometheus 는 job_name 중복을 거부한다 — 중복 job: %s" % names)

    by_name = {j["job_name"]: j for j in jobs}
    for job, etype in (("mysql", "mysql"), ("postgresql", "postgresql"),
                       ("mssql", "sqlserver"), ("redis", "redis")):
        j = by_name.get(job)
        check(j is not None, "엔진 job 누락: %s" % job)
        if not j:
            continue
        # (1) 기존 static 대상 보존
        check("static_configs" in j, "%s job 의 static_configs(기존 config.yaml 대상)가 사라짐" % job)
        # (2) 자동 탐색 대상 수집 배선
        sd = j.get("kubernetes_sd_configs")
        check(bool(sd) and sd[0].get("role") == "endpoints",
              "%s job 에 자동 탐색(endpoints) 디스커버리가 없음 → 기본 exporter 미수집" % job)
        check(sd and sd[0].get("namespaces", {}).get("names") == ["observability"],
              "%s job 의 디스커버리가 배포 네임스페이스로 제한되지 않음" % job)
        keeps = [r for r in j.get("relabel_configs", []) if r.get("action") == "keep"]
        check(len(keeps) == 1, "%s job 의 keep 규칙이 1개가 아님(%d)" % (job, len(keeps)))
        if not keeps:
            continue
        rule = keeps[0]
        # (3) 변이 검증: static 보존 / 해당 엔진 자동 탐색 수집 / 그 외 전부 제외
        check(keep_matches(rule, STATIC_TARGET),
              "%s job: static 대상이 drop 된다(기존 수집 중단)" % job)
        check(keep_matches(rule, ad_endpoint(etype)),
              "%s job: 자동 탐색 %s Exporter(metrics)가 drop 된다" % (job, etype))
        check(not keep_matches(rule, UNLABELED_ENDPOINT),
              "%s job: 라벨 없는 무명 포트 endpoint 가 통과한다(job 오염)" % job)
        for other in ("mysql", "postgresql", "sqlserver", "redis"):
            if other == etype:
                continue
            check(not keep_matches(rule, ad_endpoint(other)),
                  "%s job: 다른 엔진(%s) 자동 탐색 대상이 통과한다" % (job, other))
        check(not keep_matches(rule, ad_endpoint(etype, port_name="sqlexp")),
              "%s job: 사이드카 포트(sqlexp)가 기본 exporter job 에 섞인다" % job)

    # 사이드카 전용 자동 탐색 job (mysql 기존 + sqlserver 신규)
    for job, etype in (("mysql-sqlexporter-autodiscovery", "mysql"),
                       ("mssql-sqlexporter-autodiscovery", "sqlserver")):
        j = by_name.get(job)
        check(j is not None, "사이드카 자동 탐색 job 누락: %s (9399 커스텀 tier 미수집)" % job)
        if not j:
            continue
        keeps = [r for r in j.get("relabel_configs", []) if r.get("action") == "keep"]
        srcs = {tuple(r["source_labels"]): r["regex"] for r in keeps}
        check(("__meta_kubernetes_service_label_component",) in srcs
              and srcs[("__meta_kubernetes_service_label_component",)] == "sql-exporter-sidecar",
              "%s: component=sql-exporter-sidecar keep 누락" % job)
        check(("__meta_kubernetes_service_label_exporter_type",) in srcs
              and srcs[("__meta_kubernetes_service_label_exporter_type",)] == etype,
              "%s: exporter-type=%s keep 누락(static 경로와 중복 수집 위험)" % (job, etype))
        check(("__meta_kubernetes_endpoint_port_name",) in srcs
              and srcs[("__meta_kubernetes_endpoint_port_name",)] == "sqlexp",
              "%s: 포트 이름 sqlexp keep 누락" % job)

    # static 대상 중복 금지
    targets = []
    for j in jobs:
        for sc in j.get("static_configs", []) or []:
            targets.extend(sc.get("targets", []))
    check(len(targets) == len(set(targets)), "static 대상이 중복 수집된다: %s" % targets)

    # 기본값/등급 보존 (기본 enable 로 바뀌지 않았는지)
    check('"--no-collector.stat_wal_receiver"' in deploy_sh,
          "deploy.sh: stat_wal_receiver 기본 OFF 리터럴이 사라짐")
    check("--no-collect.perf_schema.eventsstatements" in deploy_sh,
          "deploy.sh: MySQL eventsstatements 기본 OFF 리터럴이 사라짐")


def test_production_templates():
    tpl = read("auto-discovery/templates/sqlserver-exporter-template.yaml")
    if tpl is None:
        return
    # 사이드카 Service 선택 라벨/포트 이름 — 문서 단위로 구조 파싱한다
    rendered = tpl.replace("${EXPORTER_NAME}", "exporter-db1").replace("${DB_IDENTIFIER}", "db1")
    rendered = re.sub(r"\$\{[A-Z_]+\}", "x", rendered)
    try:
        docs = [d for d in yaml.safe_load_all(rendered) if d]
    except Exception as exc:                                      # noqa: BLE001
        failures.append("sqlserver 템플릿 YAML 파싱 실패(라벨 키 중복 등): %s" % exc)
        docs = []
    svc = next((d for d in docs
                if d.get("kind") == "Service"
                and d["metadata"]["name"].endswith("-sqlexp")), None)
    check(svc is not None, "sqlserver 템플릿: 사이드카 Service 문서 없음")
    if svc:
        labels = svc["metadata"].get("labels", {})
        check(labels.get("exporter-type") == "sqlserver",
              "sqlserver 템플릿: 사이드카 Service 에 exporter-type 라벨 없음 → 전용 job 미수집")
        check(labels.get("db-instance") == "db1",
              "sqlserver 템플릿: 사이드카 Service 에 db-instance 라벨 없음 → db_instance 라벨 공백")
        check(labels.get("component") == "sql-exporter-sidecar",
              "sqlserver 템플릿: 사이드카 Service 의 component 라벨 변경(전용 job 선택 조건)")
        check([p.get("name") for p in svc["spec"]["ports"]] == ["sqlexp"],
              "sqlserver 템플릿: 사이드카 Service 포트 이름 sqlexp 없음")
    base = next((d for d in docs
                 if d.get("kind") == "Service"
                 and not d["metadata"]["name"].endswith("-sqlexp")), None)
    check(base is not None and base["metadata"]["labels"].get("exporter-type") == "sqlserver",
          "sqlserver 템플릿: 기본 exporter Service 의 exporter-type 라벨이 바뀜(엔진 job 선택 조건)")
    check(base is not None and base["spec"]["selector"] == {"app": "exporter-db1",
                                                            "managed-by": "auto-discovery"},
          "sqlserver 템플릿: 기본 exporter Service selector 계약이 바뀜")

    # 기본 exporter Service 는 포트 이름 metrics 여야 엔진 job 이 선택한다
    for name, port in (("mysql", "metrics"), ("postgresql", "metrics"),
                       ("redis", "metrics"), ("sqlserver", "metrics")):
        t = read("auto-discovery/templates/%s-exporter-template.yaml" % name)
        if t is None:
            continue
        check("- name: %s" % port in t,
              "%s 템플릿: 기본 exporter Service/포트 이름 %s 없음" % (name, port))
        check("managed-by: auto-discovery" in t,
              "%s 템플릿: managed-by=auto-discovery 라벨 없음(job 선택 조건)" % name)

    # Redis Lua 배선: 블록이 비어도/채워져도 YAML 이 유효해야 한다
    redis_tpl = read("auto-discovery/templates/redis-exporter-template.yaml")
    check("${REDIS_SCRIPT_ARGS}" in redis_tpl, "redis 템플릿: --script 배선 플레이스홀더 없음")
    subs_filled = {
        "${REDIS_SCRIPT_ARGS}": '          args:\n            - "--script=/etc/redis-exporter/redis-custom-metrics.lua"',
        "${REDIS_SCRIPT_VOLMOUNT}": "          volumeMounts:\n            - name: redis-custom-lua\n              mountPath: /etc/redis-exporter\n              readOnly: true",
        "${REDIS_SCRIPT_VOLUME}": "      volumes:\n        - name: redis-custom-lua\n          configMap:\n            name: redis-custom-lua",
    }
    for label, subs in (("배선 있음", subs_filled),
                        ("배선 없음", {k: "" for k in subs_filled})):
        text = redis_tpl
        for k, v in subs.items():
            text = text.replace(k, v)
        text = re.sub(r"\$\{[A-Z_]+\}", "x", text)
        try:
            docs = [d for d in yaml.safe_load_all(text) if d]
        except Exception as exc:                                  # noqa: BLE001
            failures.append("redis 템플릿(%s) YAML 파싱 실패: %s" % (label, exc))
            continue
        dep = next((d for d in docs if d.get("kind") == "Deployment"), None)
        check(dep is not None, "redis 템플릿(%s): Deployment 문서 없음" % label)
        if dep is None:
            continue
        cont = dep["spec"]["template"]["spec"]["containers"][0]
        if subs["${REDIS_SCRIPT_ARGS}"]:
            check(any("--script=" in a for a in cont.get("args", [])),
                  "redis 템플릿(배선 있음): --script 인자 누락")
            vols = [v["name"] for v in dep["spec"]["template"]["spec"].get("volumes", [])]
            check("redis-custom-lua" in vols, "redis 템플릿(배선 있음): Lua ConfigMap 볼륨 누락")
        else:
            check("args" not in cont, "redis 템플릿(배선 없음): 빈 args 가 남아 기동 실패 위험")

    disc = read("auto-discovery/discovery.sh")
    check("kubectl get configmap redis-custom-lua" in disc,
          "discovery.sh: Lua ConfigMap 존재 확인 없이 --script 를 연결하면 기동 실패한다")
    for var in ("${REDIS_SCRIPT_ARGS}", "${REDIS_SCRIPT_VOLMOUNT}", "${REDIS_SCRIPT_VOLUME}"):
        check(var in disc.split("envsubst")[0].split("local _vars=")[-1] or var in disc,
              "discovery.sh: envsubst allowlist 에 %s 없음" % var)
    allow = re.search(r"local _vars='([^']*)'", disc)
    check(allow is not None, "discovery.sh: envsubst allowlist 를 찾지 못함")
    if allow:
        for var in ("${REDIS_SCRIPT_ARGS}", "${REDIS_SCRIPT_VOLMOUNT}", "${REDIS_SCRIPT_VOLUME}"):
            check(var in allow.group(1),
                  "discovery.sh: envsubst allowlist 에 %s 누락(치환되지 않아 YAML 깨짐)" % var)
    check("warn_wiring_drift" in disc,
          "discovery.sh: 기존 Exporter 배선 누락 경고(WIRE-DRIFT-1)가 없음")


# ---------------------------------------------------------------------------
# Workshop: scripts/db-discovery.sh
# ---------------------------------------------------------------------------
def test_workshop():
    disc = read("scripts/db-discovery.sh")
    if disc is None:
        return  # Production 레포
    # 사이드카 Service 포트 이름 — 전용 job 의 keep 조건
    for kind in ("mysql", "mssql"):
        svc_start = disc.find("name: %s-sqlexporter-${instance_id}" % kind)
        check(svc_start > 0, "db-discovery.sh: %s 사이드카 Service 정의 없음" % kind)
        if svc_start < 0:
            continue
        svc = disc[svc_start: svc_start + 900]
        check("- name: sqlexp" in svc,
              "db-discovery.sh: %s 사이드카 Service 포트 이름 sqlexp 누락 → 전용 job 미수집(no-data)" % kind)

    # Redis Lua 배선 — ConfigMap 존재 확인 선행
    check("kubectl get configmap redis-custom-lua" in disc,
          "db-discovery.sh: Lua ConfigMap 존재 확인 없이 --script 를 연결하면 기동 실패한다")
    check("--script=/etc/redis-exporter/redis-custom-metrics.lua" in disc,
          "db-discovery.sh: 자동 탐색 Redis 에 Lua 커스텀 지표 배선 없음")
    # 기존 대상 재적용: 최소한 무엇이 빠졌는지 경고
    check("WIRE-DRIFT-1" in disc,
          "db-discovery.sh: 기존 Deployment 배선 누락 경고가 없음(조용한 커스텀 지표 공백)")
    # 옵션 기본값 보존
    check("--no-collector.stat_wal_receiver" in disc,
          "db-discovery.sh: stat_wal_receiver 기본 OFF 리터럴이 사라짐")
    check("--no-collect.perf_schema.eventsstatements" in disc,
          "db-discovery.sh: MySQL eventsstatements 기본 OFF 리터럴이 사라짐")


def main():
    test_production()
    test_production_templates()
    test_workshop()
    if failures:
        print("FAIL (%d)" % len(failures))
        for f in failures:
            print("  - %s" % f)
        return 1
    print("PASS collector_wiring_parity_test")
    return 0


if __name__ == "__main__":
    sys.exit(main())
