#!/usr/bin/env python3
"""Per-target real-time monitoring exclusions for the Prometheus scrape jobs this repo renders.

Before the exclusions, ``apply`` can also append the manual (self-managed) scrape jobs that
approved dbops_manual plans wrote under central-console/manual-targets/generated/scrape/, each
verified against the library's own rendering, so manual targets are collected and excludable.

The console writes central-console/target-exclusions.yaml through its approval pipeline. The
deploy script calls ``apply`` on the scrape job list it just generated, right before helm, and
this module appends one exact-scope ``action: drop`` relabel rule per excluded target to every job
whose label contract can carry that scope. Only these jobs stop scraping the target; the
exporter itself keeps running and keeps querying the DB wherever its readinessProbe calls /metrics,
and other scrape paths (chart default annotation jobs, ADOT) are not touched. Nothing else is
touched: no Secret, Deployment, Service or database object, and no other job or rule.

An AWS entry whose engine has no job in this deploy has nothing to drop and is reported as
``no_job`` instead of aborting a deploy that is already half way through.

Fail-closed: a damaged overlay, an unknown engine, a non-manual job whose db_engine cannot be
proven, or a job that would need the scope but cannot prove it (missing account_id/region/instance
relabel) aborts with a non-zero exit and leaves the generated file byte-for-byte unchanged, so helm
is never run with a half-applied config. stdlib + PyYAML, no cloud calls.
"""
import argparse
import copy
import json
import os
import re
import sys
import tempfile

import yaml

SCHEMA = "dbops-target-exclusions/1"
OVERLAY_RELPATH = "central-console/target-exclusions.yaml"
MAX_OVERLAY_BYTES = 256 * 1024
MAX_ENTRIES = 500

SOURCE_AWS = "aws"
SOURCE_MANUAL = "manual"
AWS_KEYS = frozenset(("source", "engine", "instance", "account_id", "region", "cluster"))
MANUAL_REQUIRED = frozenset(("source", "engine", "instance"))
MANUAL_KEYS = MANUAL_REQUIRED | {"cluster"}

# db_engine label values the deploy script assigns per engine job (deploy.sh).
AWS_ENGINE_LABELS = {
    "mysql": ("aurora_mysql",),
    "postgresql": ("aurora_postgresql",),
    "sqlserver": ("rds_sqlserver",),
    "redis": ("elasticache_redis",),
    "oracle": ("rds_oracle",),
}
# scripts/lib/dbops_manual/render.py: db_engine is the plain engine name, db_source is fixed.
MANUAL_ENGINES = ("mysql", "postgresql", "sqlserver", "oracle", "redis", "valkey")
MANUAL_DB_SOURCE = "manual-selfmanaged"

REFUSED_ENGINES = {
    "dynamodb": "DynamoDB 는 CloudWatch API 수집이며 현 job 에 account_id/region 라벨이 없어 대상 범위를 "
                "증명할 수 없습니다. metric_relabel drop 은 API 조회를 멈추지 않는 감시 제외일 뿐이라 "
                "수집 중단으로 표시할 수 없어 거부합니다.",
}

INSTANCE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
ACCOUNT_RE = re.compile(r"[0-9]{12}")
REGION_RE = re.compile(r"[a-z]{2}(-gov)?-[a-z]+-[0-9]")
CLUSTER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}")

EFFECT = "prometheus_relabel_drop"
NOTES = (
    "실시간 감시(Prometheus scrape)만 제외합니다. 배포 시 이 저장소가 생성하는 DB scrape job 에 대상별 relabel drop 을 "
    "넣으며, 서비스 DB·Secret·Deployment·Service 는 삭제하거나 바꾸지 않습니다.",
    "DB 조회는 멈추지 않습니다. exporter Pod·Secret·연결은 그대로이며, readinessProbe 가 /metrics 를 호출하는 exporter"
    "(Production mysqld·postgres·mssql·oracle·sql_exporter, Workshop mssql·sql_exporter 확인)는 kubelet 이 replica 마다 "
    "10~30초 주기로 DB 를 계속 조회합니다. DB 부하·접속을 멈추려는 목적이면 이 제외로는 부족합니다. "
    "수동 대상 exporter 는 TCP probe 이지만 exporter 자체 백그라운드 조회 여부는 엔진별로 확인하지 않았습니다.",
    "이 저장소가 생성한 scrape job 밖의 수집 경로(Prometheus 차트 기본 prometheus.io/scrape 어노테이션 job, ADOT)는 drop "
    "하지 않습니다. Workshop 자동발견(WORKSHOP_AUTO_DISCOVERY=true) exporter 는 어노테이션 경로로도 수집되므로 이 제외로 "
    "수집 중단이 완료되지 않으며, 그 경로 중단은 별도 승인·설계가 필요합니다.",
    "이 배포의 scrape 설정에 해당 엔진 job 이 없으면(예: Workshop oracle, rds_oracle 0개인 Production) drop 할 곳이 없어 "
    "\"미적용(no_job)\" 으로 기록하고 배포는 계속합니다. 제외 완료가 아닙니다.",
    "daily CronJob 등 scrape 와 별개인 DB 조회는 이 제외를 읽지 않으므로 중단되지 않습니다.",
    "로컬 저장만으로는 운영에 반영되지 않습니다. deploy.sh 재배포 때 적용되며, "
    "자동발견이 같은 대상을 다시 만들어도 같은 범위의 scrape drop 은 유지됩니다.",
)


class _NoAliasDumper(yaml.SafeDumper):
    def ignore_aliases(self, data):
        return True


def dump_yaml(value, **kwargs):
    return yaml.dump(value, Dumper=_NoAliasDumper, **kwargs)


class ExclusionError(ValueError):
    pass


def _text(value, field):
    if not isinstance(value, str):
        raise ExclusionError("%s 는 문자열이어야 합니다." % field)
    return value


def _match(pattern, value, field, hint):
    _text(value, field)
    if not pattern.fullmatch(value):
        raise ExclusionError("%s 형식이 올바르지 않습니다(%s): %r" % (field, hint, value[:140]))
    return value


def normalize_selector(selector):
    """Exact-scope selector or ExclusionError. No defaults, no wildcard, no alias."""
    if not isinstance(selector, dict):
        raise ExclusionError("selector 객체가 필요합니다.")
    source = selector.get("source")
    engine = selector.get("engine")
    if isinstance(engine, str) and engine in REFUSED_ENGINES:
        raise ExclusionError(REFUSED_ENGINES[engine])
    if source == SOURCE_AWS:
        if set(selector) != AWS_KEYS:
            raise ExclusionError("source=aws selector 는 정확히 %s 키가 필요합니다(누락·추가 키 거부)."
                                 % ",".join(sorted(AWS_KEYS)))
        if engine not in AWS_ENGINE_LABELS:
            raise ExclusionError("지원하지 않는 engine 입니다: %r (허용: %s)"
                                 % (engine, ",".join(sorted(AWS_ENGINE_LABELS))))
        return {"source": SOURCE_AWS, "engine": engine,
                "instance": _match(INSTANCE_RE, selector["instance"], "instance", "영숫자 . _ -, 128자 이하"),
                "account_id": _match(ACCOUNT_RE, selector["account_id"], "account_id", "12자리 숫자"),
                "region": _match(REGION_RE, selector["region"], "region", "예: ap-northeast-2"),
                "cluster": _match(CLUSTER_RE, selector["cluster"], "cluster", "EKS 클러스터 이름")}
    if source == SOURCE_MANUAL:
        keys = set(selector)
        if not MANUAL_REQUIRED <= keys or not keys <= MANUAL_KEYS:
            raise ExclusionError("source=manual selector 는 source,engine,instance(+선택 cluster)만 허용합니다. "
                                 "수동 대상에는 account_id/region 이 없으므로 넣지 마세요.")
        if engine not in MANUAL_ENGINES:
            raise ExclusionError("지원하지 않는 수동 engine 입니다: %r" % (engine,))
        out = {"source": SOURCE_MANUAL, "engine": engine,
               "instance": _match(INSTANCE_RE, selector["instance"], "instance", "수동 대상 id")}
        if "cluster" in selector:
            out["cluster"] = _match(CLUSTER_RE, selector["cluster"], "cluster", "EKS 클러스터 이름")
        return out
    raise ExclusionError("selector.source 는 'aws' 또는 'manual' 이어야 합니다.")


def key(selector):
    if selector["source"] == SOURCE_AWS:
        return ":".join((SOURCE_AWS, selector["cluster"], selector["account_id"], selector["region"],
                         selector["engine"], selector["instance"]))
    return ":".join((SOURCE_MANUAL, selector["engine"], selector["instance"]))


def parse_overlay(text):
    """Entries of an overlay text. ``None`` (file absent) is an empty overlay; anything else that
    is not exactly the schema raises ExclusionError, so a damaged file is never read as 'none'."""
    if text is None:
        return []
    if len(text.encode("utf-8")) > MAX_OVERLAY_BYTES:
        raise ExclusionError("제외 설정 파일이 너무 큽니다.")
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ExclusionError("제외 설정 YAML 파싱 실패: %s" % str(exc).splitlines()[0][:200]) from None
    if not isinstance(doc, dict) or set(doc) != {"schema", "exclusions"} or doc["schema"] != SCHEMA:
        raise ExclusionError("제외 설정 형식이 올바르지 않습니다(schema=%s, exclusions 목록 필요)." % SCHEMA)
    rows = doc["exclusions"]
    if not isinstance(rows, list) or len(rows) > MAX_ENTRIES:
        raise ExclusionError("exclusions 는 %d개 이하의 목록이어야 합니다." % MAX_ENTRIES)
    entries, seen = [], set()
    for index, row in enumerate(rows):
        try:
            entry = normalize_selector(row)
        except ExclusionError as exc:
            raise ExclusionError("exclusions[%d]: %s" % (index, exc)) from None
        k = key(entry)
        if k in seen:
            raise ExclusionError("exclusions[%d]: 중복 항목 %s" % (index, k))
        seen.add(k)
        entries.append(entry)
    return entries


def render_overlay(entries):
    rows = sorted(entries, key=key)
    body = dump_yaml({"schema": SCHEMA, "exclusions": rows}, sort_keys=True,
                          allow_unicode=True, default_flow_style=False)
    text = ("# 실시간 감시 제외 목록. 콘솔 승인 절차로만 수정합니다.\n"
            "# deploy.sh 가 Prometheus scrape job 에 대상별 relabel drop 으로 적용합니다.\n"
            + body)
    if parse_overlay(text) != rows:
        raise ExclusionError("제외 설정 렌더 결과 재검증 실패")
    return text


# ---------------------------------------------------------------------------- scrape jobs

def _escape(value):
    # Values are already restricted to [A-Za-z0-9._-]; only '.' is an RE2 metacharacter there.
    return value.replace(".", r"\.")


def _assignments(rules, label):
    return [r for r in rules if isinstance(r, dict) and r.get("target_label") == label
            and r.get("action", "replace") == "replace"]


def _constant(rules, label):
    """(kind, value): kind is 'missing', 'constant' or 'dynamic' for the label's final value."""
    found = _assignments(rules, label)
    if not found:
        return "missing", None
    if any(r.get("source_labels") for r in found):
        return "dynamic", None
    value = found[-1].get("replacement", "$1")
    return "constant", value if isinstance(value, str) else str(value)


def _job_contract(job):
    rules = job.get("relabel_configs")
    if rules is None:
        rules = []
    if not isinstance(rules, list):
        raise ExclusionError("job %r 의 relabel_configs 가 목록이 아닙니다." % job.get("job_name"))
    engine_kind, engine = _constant(rules, "db_engine")
    source_kind, source = _constant(rules, "db_source")
    return {"rules": rules, "engine_kind": engine_kind, "engine": engine if engine_kind == "constant" else None,
            "manual": source_kind == "constant" and source == MANUAL_DB_SOURCE,
            "instance": _constant(rules, "instance"),
            "account_id": _constant(rules, "account_id"),
            "region": _constant(rules, "region")}


AWS_DB_ENGINE_VALUES = frozenset(v for vs in AWS_ENGINE_LABELS.values() for v in vs)


def _engine_proven(job, contract):
    """True when the job provably carries no AWS engine target other than its constant db_engine:
    a relabel constant, or only static_configs whose db_engine label is a non-AWS-engine constant
    (the CloudWatch dynamodb job). Anything else could hide an AWS target this module cannot see."""
    if contract["manual"] or contract["engine_kind"] == "constant":
        return True
    if contract["engine_kind"] != "missing" or any(k.endswith("_sd_configs") for k in job):
        return False
    configs = job.get("static_configs")
    if not isinstance(configs, list) or not configs:
        return False
    for config in configs:
        labels = config.get("labels") if isinstance(config, dict) else None
        value = labels.get("db_engine") if isinstance(labels, dict) else None
        if not isinstance(value, str) or not value or value in AWS_DB_ENGINE_VALUES:
            return False
    return True


def drop_rule(entry):
    if entry["source"] == SOURCE_AWS:
        return {"source_labels": ["db_engine", "instance", "account_id", "region"],
                "regex": ";".join((_escape(AWS_ENGINE_LABELS[entry["engine"]][0]), _escape(entry["instance"]),
                                   entry["account_id"], _escape(entry["region"]))),
                "action": "drop"}
    # Manual ids are unique across engines (dbops_manual.registry.load refuses a repeated id), and
    # render.scrape_job_name shares one job between redis and valkey, so the engine label of a
    # manual series is not a reliable scope; db_source + id is.
    return {"source_labels": ["db_source", "instance"],
            "regex": ";".join((_escape(MANUAL_DB_SOURCE), _escape(entry["instance"]))),
            "action": "drop"}


def plan_jobs(jobs, entries, *, cluster):
    """Pure: (new_jobs, report). Raises ExclusionError on anything it cannot prove."""
    if not isinstance(jobs, list) or not jobs:
        raise ExclusionError("scrape job 목록이 비어 있거나 목록이 아닙니다.")
    names = set()
    for job in jobs:
        if not isinstance(job, dict) or not isinstance(job.get("job_name"), str):
            raise ExclusionError("job_name 이 없는 scrape job 이 있습니다.")
        if job["job_name"] in names:
            raise ExclusionError("중복 job_name: %s" % job["job_name"])
        names.add(job["job_name"])
    if cluster is not None and cluster != "" and not CLUSTER_RE.fullmatch(cluster):
        raise ExclusionError("배포 cluster 이름 형식이 올바르지 않습니다: %r" % cluster)
    contracts = [_job_contract(job) for job in jobs]
    additions = {job["job_name"]: [] for job in jobs}
    unprovable = [job["job_name"] for job, contract in zip(jobs, contracts) if not _engine_proven(job, contract)]
    report = {"schema": SCHEMA, "cluster": cluster or None, "applied": [], "ignored": [], "unverified": [],
              "no_job": []}
    for entry in entries:
        k = key(entry)
        if entry["source"] == SOURCE_AWS or "cluster" in entry:
            if not cluster:
                raise ExclusionError("%s: 배포 cluster 를 알 수 없어 범위를 판정할 수 없습니다." % k)
            if entry["cluster"] != cluster:
                report["ignored"].append({"key": k, "reason": "다른 클러스터 대상(이 배포의 Prometheus 가 수집하지 않음)"})
                continue
        rule = drop_rule(entry)
        hit, skipped = [], []
        for job, contract in zip(jobs, contracts):
            if entry["source"] == SOURCE_AWS:
                if contract["manual"] or contract["engine"] not in AWS_ENGINE_LABELS[entry["engine"]]:
                    continue
                for label in ("instance", "account_id", "region"):
                    kind, value = contract[label]
                    if kind == "missing" or (kind == "constant" and not value):
                        raise ExclusionError("%s: job %s 에 %s 라벨 계약이 없어 범위를 증명할 수 없습니다. "
                                             "전체 drop 은 하지 않습니다." % (k, job["job_name"], label))
                mismatch = [label for label in ("account_id", "region")
                            if contract[label][0] == "constant" and contract[label][1] != entry[label]]
                if mismatch:
                    skipped.append({"job": job["job_name"], "reason": "고정 %s 불일치(다른 계정/리전 job)" % ",".join(mismatch)})
                    continue
            else:
                if not contract["manual"]:
                    continue
                kind, value = contract["instance"]
                if kind == "missing" or (kind == "constant" and not value):
                    raise ExclusionError("%s: 수동 job %s 에 instance 라벨 계약이 없습니다." % (k, job["job_name"]))
            if rule not in contract["rules"] and rule not in additions[job["job_name"]]:
                additions[job["job_name"]].append(rule)
            hit.append(job["job_name"])
        if hit:
            report["applied"].append({"key": k, "jobs": hit, "skipped_jobs": skipped, "rule": rule,
                                      "scope": "rendered_scrape_jobs_only"})
        elif entry["source"] == SOURCE_MANUAL:
            report["unverified"].append({"key": k, "reason": "이 scrape 설정에 수동 대상 job(db_source=%s)이 없어 drop 을 "
                                                             "넣지 않았습니다. 다른 경로 수집 여부는 정적으로 확인할 수 없습니다."
                                                             % MANUAL_DB_SOURCE})
        elif skipped:
            report["unverified"].append({"key": k, "reason": "같은 엔진 job 이 모두 다른 고정 계정/리전이라 drop 을 넣지 "
                                                             "않았습니다. 다른 경로 수집 여부는 정적으로 확인할 수 없습니다.",
                                         "skipped_jobs": skipped})
        elif unprovable:
            raise ExclusionError("%s: engine %s 의 db_engine 라벨 계약을 가진 job 이 없고, db_engine 을 증명할 수 없는 "
                                 "job(%s)이 있어 라벨 계약이 바뀌었을 수 있으므로 배포를 중단합니다."
                                 % (k, entry["engine"], ",".join(unprovable)))
        else:
            report["no_job"].append({"key": k, "reason": "이 배포의 scrape 설정에 engine %s job 이 없어 drop 을 넣지 "
                                                         "않았습니다(미적용, 제외 완료 아님). 다른 수집 경로는 정적으로 "
                                                         "확인할 수 없습니다." % entry["engine"]})
    new_jobs = []
    for job in jobs:
        extra = additions[job["job_name"]]
        if not extra:
            new_jobs.append(job)
            continue
        clone = dict(job)
        clone["relabel_configs"] = list(job.get("relabel_configs") or []) + copy.deepcopy(extra)
        new_jobs.append(clone)
    _verify_preserved(jobs, new_jobs, additions)
    report["changed_jobs"] = sorted(n for n, extra in additions.items() if extra)
    return new_jobs, report


def add_cluster_label(jobs, cluster):
    """Append ``cluster=<deploy cluster>`` as the last relabel of every DB job (engine or manual)
    so inventory queries such as up{cluster=...} can scope to this deployment. Pure."""
    if not cluster or not CLUSTER_RE.fullmatch(cluster):
        raise ExclusionError("cluster 라벨 값이 비었거나 형식이 올바르지 않습니다: %r" % (cluster,))
    rule = {"target_label": "cluster", "replacement": cluster}
    out, labelled, skipped = [], [], []
    for job in jobs:
        contract = _job_contract(job)
        is_db = contract["manual"] or contract["engine"] in {v for vs in AWS_ENGINE_LABELS.values() for v in vs}
        if not is_db:
            out.append(job)
            skipped.append(job["job_name"])
            continue
        existing = _assignments(contract["rules"], "cluster")
        labels = [c.get("labels") or {} for c in job.get("static_configs") or [] if isinstance(c, dict)]
        if existing or any("cluster" in l for l in labels):
            if existing == [rule] and contract["rules"][-1] == rule:
                out.append(job)
                labelled.append(job["job_name"])
                continue
            raise ExclusionError("job %s 에 이미 다른 cluster 라벨 규칙이 있습니다." % job["job_name"])
        clone = dict(job)
        clone["relabel_configs"] = list(contract["rules"]) + [rule]
        out.append(clone)
        labelled.append(job["job_name"])
    return out, {"value": cluster, "jobs": labelled, "skipped_jobs": skipped}


def _verify_preserved(old, new, additions):
    """Every original job and rule survives unchanged; the only difference is the appended drops."""
    if [j["job_name"] for j in old] != [j["job_name"] for j in new]:
        raise ExclusionError("job 순서/구성이 바뀌었습니다.")
    for before, after in zip(old, new):
        extra = additions[before["job_name"]]
        rules = after.get("relabel_configs") or []
        original = list(before.get("relabel_configs") or [])
        if rules[:len(original)] != original or rules[len(original):] != extra:
            raise ExclusionError("job %s 원본 relabel 규칙 보존 검증 실패" % before["job_name"])
        if {k: v for k, v in after.items() if k != "relabel_configs"} != \
                {k: v for k, v in before.items() if k != "relabel_configs"}:
            raise ExclusionError("job %s 의 relabel 외 설정이 바뀌었습니다." % before["job_name"])
        for rule in extra:
            if rule.get("action") != "drop" or not rule.get("regex") or ".*" in rule["regex"]:
                raise ExclusionError("범위 없는 drop 규칙은 허용하지 않습니다.")


DURATION_RE = re.compile(r"[0-9]+(ms|s|m|h)")
MANUAL_JOB_SUFFIX = "-manual"


def merge_manual(jobs, fragments_dir, *, namespace, variant, interval, timeout):
    """Append the manual scrape jobs that approved dbops_manual plans wrote under fragments_dir.

    Each fragment must parse identically to what dbops_manual.render.scrape_fragment produces for
    this namespace/variant, so a hand-edited or stale file is refused rather than scraped.
    """
    report = {"merged": [], "skipped": []}
    if not fragments_dir or not os.path.isdir(fragments_dir):
        return jobs, report
    for value, field in ((interval, "scrape_interval"), (timeout, "scrape_timeout")):
        if not isinstance(value, str) or not DURATION_RE.fullmatch(value):
            raise ExclusionError("수동 job 에 주입할 %s 가 올바르지 않습니다: %r" % (field, value))
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        from dbops_manual import engines, render
    finally:
        sys.path.pop(0)
    by_job = {}
    for engine in engines.SUPPORTED:
        by_job.setdefault(render.scrape_job_name(engine), []).append(engine)
    names = {j["job_name"] for j in jobs}
    merged = list(jobs)
    for name in sorted(os.listdir(fragments_dir)):
        path = os.path.join(fragments_dir, name)
        if name.startswith("."):
            continue
        stem, ext = os.path.splitext(name)
        if ext != ".yaml" or not os.path.isfile(path) or stem not in by_job:
            raise ExclusionError("수동 scrape 디렉터리에 알 수 없는 파일이 있습니다: %s" % name)
        with open(path, encoding="utf-8") as fh:
            doc = yaml.safe_load(fh.read())
        if doc is None:
            report["skipped"].append({"file": name, "reason": "빈 파일"})
            continue
        if not isinstance(doc, list) or len(doc) != 1 or not isinstance(doc[0], dict) \
                or doc[0].get("job_name") != stem:
            raise ExclusionError("수동 scrape 파일 %s 는 job_name=%s 인 job 하나여야 합니다." % (name, stem))
        engine = next((e for e in by_job[stem]
                       if yaml.safe_load(render.scrape_fragment(e, namespace=namespace, variant=variant)) == doc),
                      None)
        if engine is None:
            raise ExclusionError("수동 scrape 파일 %s 가 현재 라이브러리 생성 결과(namespace=%s, variant=%s)와 다릅니다."
                                 % (name, namespace, variant))
        if stem in names:
            raise ExclusionError("수동 job %s 가 기존 scrape job 과 이름이 겹칩니다." % stem)
        names.add(stem)
        job = {"job_name": stem, "scrape_interval": interval, "scrape_timeout": timeout}
        job.update((k, v) for k, v in doc[0].items() if k != "job_name")
        merged.append(job)
        report["merged"].append({"file": name, "job": stem, "engine": engine})
    return merged, report


def _load_jobs(text, values_key):
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ExclusionError("scrape 설정 YAML 파싱 실패: %s" % str(exc).splitlines()[0][:200]) from None
    if values_key is None:
        return doc
    if not isinstance(doc, dict) or set(doc) != {values_key} or not isinstance(doc[values_key], str):
        raise ExclusionError("values 파일은 %s 문자열 키 하나만 가져야 합니다." % values_key)
    try:
        return yaml.safe_load(doc[values_key])
    except yaml.YAMLError as exc:
        raise ExclusionError("%s 내부 YAML 파싱 실패: %s" % (values_key, str(exc).splitlines()[0][:200])) from None


def _dump_jobs(jobs, values_key):
    body = dump_yaml(jobs, sort_keys=False, allow_unicode=True, default_flow_style=False, width=4096)
    if values_key is None:
        return body
    return "%s: |\n%s" % (values_key, "".join("  " + line if line.strip() else line
                                              for line in body.splitlines(True)))


def transform_text(scrape_text, overlay_text, *, cluster, values_key=None, manual=None, cluster_label=False):
    """(new_text or None when nothing changes, report). ``manual`` = merge_manual keyword args."""
    entries = parse_overlay(overlay_text)
    jobs = _load_jobs(scrape_text, values_key)
    with_manual, manual_report = merge_manual(jobs, **manual) if manual else (jobs, {"merged": [], "skipped": []})
    new_jobs, report = plan_jobs(with_manual, entries, cluster=cluster)
    report["entries"] = len(entries)
    report["manual"] = manual_report
    report["cluster_label"] = None
    if cluster_label:
        new_jobs, report["cluster_label"] = add_cluster_label(new_jobs, cluster)
    if new_jobs == jobs:
        return None, report
    text = _dump_jobs(new_jobs, values_key)
    if _load_jobs(text, values_key) != new_jobs:
        raise ExclusionError("변환 결과 재파싱 검증 실패")
    return text, report


def _atomic_write(path, text):
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".dbops-te-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _read_optional(path):
    if not os.path.exists(path):
        return None
    with open(path, "rb") as fh:
        raw = fh.read(MAX_OVERLAY_BYTES + 1)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ExclusionError("제외 설정 파일이 UTF-8 이 아닙니다.") from None


def cmd_apply(args):
    with open(args.scrape_file, encoding="utf-8") as fh:
        scrape_text = fh.read()
    manual = None
    if args.manual_fragments_dir:
        manual = {"fragments_dir": args.manual_fragments_dir, "namespace": args.namespace,
                  "variant": args.variant, "interval": args.scrape_interval, "timeout": args.scrape_timeout}
    text, report = transform_text(scrape_text, _read_optional(args.overlay), cluster=args.cluster,
                                  values_key=args.values_key, manual=manual, cluster_label=args.cluster_label)
    if text is not None:
        _atomic_write(args.scrape_file, text)
    report["written"] = text is not None
    for line in summary_lines(report):
        print(line)
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


def summary_lines(report):
    lines = ["[감시 제외] 항목 %d개: 적용 %d, 다른 클러스터 무시 %d, 확인 불가 %d, 미적용(job 없음) %d / 수동 job 병합 %d"
             % (report["entries"], len(report["applied"]), len(report["ignored"]), len(report["unverified"]),
                len(report["no_job"]), len(report["manual"]["merged"]))]
    if report["entries"]:
        lines.append("[감시 제외] 범위: 이 scrape job 목록의 relabel drop 만. readinessProbe(/metrics) 의 DB 조회, "
                     "차트 기본 어노테이션 job·ADOT·Workshop 자동발견 경로의 수집은 그대로입니다.")
    for row in report["applied"]:
        lines.append("[감시 제외] 적용 %s -> job %s" % (row["key"], ",".join(row["jobs"])))
    for row in report["no_job"]:
        lines.append("[감시 제외] 미적용 %s: %s" % (row["key"], row["reason"]))
    for row in report["ignored"]:
        lines.append("[감시 제외] 무시 %s: %s" % (row["key"], row["reason"]))
    for row in report["unverified"]:
        lines.append("[감시 제외] 확인 불가 %s: %s" % (row["key"], row["reason"]))
    for row in report["manual"]["merged"]:
        lines.append("[수동 대상] scrape job 병합 %s (%s)" % (row["job"], row["file"]))
    if report.get("cluster_label"):
        lines.append("[cluster 라벨] cluster=%s -> job %s" % (report["cluster_label"]["value"],
                                                            ",".join(report["cluster_label"]["jobs"])))
    return lines


def cmd_validate(args):
    entries = parse_overlay(_read_optional(args.overlay))
    print(json.dumps({"schema": SCHEMA, "status": "ok" if entries else "empty", "entries": len(entries)},
                     ensure_ascii=False))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    apply_p = sub.add_parser("apply", help="생성된 scrape job 목록에 대상별 drop 규칙 삽입")
    apply_p.add_argument("--scrape-file", required=True)
    apply_p.add_argument("--overlay", required=True)
    apply_p.add_argument("--cluster", default="")
    apply_p.add_argument("--values-key", default=None,
                         help="helm values 파일 안의 job 목록 문자열 키(예: extraScrapeConfigs)")
    apply_p.add_argument("--manual-fragments-dir", default="",
                         help="dbops_manual 승인 plan 이 쓴 수동 scrape job 디렉터리(없으면 병합 안 함)")
    apply_p.add_argument("--cluster-label", action="store_true",
                         help="DB job 마지막 relabel 로 cluster=<--cluster> 라벨 부여")
    apply_p.add_argument("--namespace", default="")
    apply_p.add_argument("--variant", choices=("production", "workshop"), default="production")
    apply_p.add_argument("--scrape-interval", default="")
    apply_p.add_argument("--scrape-timeout", default="")
    validate_p = sub.add_parser("validate", help="제외 설정 파일 형식 검증")
    validate_p.add_argument("--overlay", required=True)
    args = parser.parse_args(argv)
    try:
        return {"apply": cmd_apply, "validate": cmd_validate}[args.command](args)
    except (ValueError, OSError, yaml.YAMLError) as exc:
        print("dbops_target_exclusions: 실패(fail-closed, 생성 파일 미변경): %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
