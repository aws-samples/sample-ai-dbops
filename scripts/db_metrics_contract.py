#!/usr/bin/env python3
"""DB scrape 전달 및 저장된 Prometheus 응답 검사. 네트워크/배포 호출 없음."""
import argparse
import copy
import json
import math
import re
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

import yaml

DIRECT_JOBS = frozenset({
    "mysql", "postgresql", "mssql", "redis", "oracle",
    "mysql-sqlexporter", "mysql-sqlexporter-autodiscovery",
    "mssql-sqlexporter", "mssql-sqlexporter-autodiscovery",
    "mysql-manual", "postgresql-manual", "sqlserver-manual", "redis-manual", "oracle-manual",
})
IDENTITY = ("job", "cluster", "namespace", "db_instance", "instance", "db_engine", "pod")
LIMIT = 32 * 1024 * 1024


class ContractError(ValueError):
    pass


class UniqueLoader(yaml.SafeLoader):
    pass


def _mapping(loader, node, deep=False):
    out = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, str) or key in out:
            raise ContractError("YAML 중복 또는 비문자열 키")
        out[key] = loader.construct_object(value_node, deep=deep)
    return out


UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def _safe_yaml_load(text, loader_cls):
    """yaml.load(text, Loader=loader_cls) step for step; loader_cls must be a yaml.SafeLoader subclass."""
    if not issubclass(loader_cls, yaml.SafeLoader):
        raise TypeError("loader must derive from yaml.SafeLoader")
    loader = loader_cls(text)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def load_yaml(text):
    if len(text.encode("utf-8")) > LIMIT:
        raise ContractError("입력 크기 제한 초과")
    # 순환 alias / YAML merge 는 설정 해석 차이를 피하기 위해 명시 거부.
    for event in yaml.parse(text):
        if isinstance(event, yaml.events.AliasEvent):
            raise ContractError("YAML alias 미지원, 펼친 설정 필요")
    return _safe_yaml_load(text, UniqueLoader)


def _duration(value):
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]*(ms|s|m|h)", value):
        raise ContractError("수집 시간은 양의 정수 ms/s/m/h 필요")
    match = re.fullmatch(r"([0-9]+)(ms|s|m|h)", value)
    return int(match[1]) * {"ms": .001, "s": 1, "m": 60, "h": 3600}[match[2]]


def _cluster(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", value):
        raise ContractError("cluster 식별자 형식 오류")
    return value


def unpack(document):
    """raw job list, extraScrapeConfigs, Prometheus scrape_configs만 명시 지원."""
    if isinstance(document, list):
        return document, {}
    if not isinstance(document, dict):
        raise ContractError("scrape 설정 형식 오류")
    if "scrape_configs" in document and "extraScrapeConfigs" in document:
        raise ContractError("입력 scrape 경로가 둘, 하나를 명시")
    if "extraScrapeConfigs" in document:
        value = document["extraScrapeConfigs"]
        if not isinstance(value, str):
            raise ContractError("extraScrapeConfigs는 문자열 필요")
        return load_yaml(value), {}
    if "scrape_configs" in document:
        return document["scrape_configs"], document.get("global", {})
    raise ContractError("지원하지 않는 설정, 렌더된 scrape job 목록 필요")


def prepare(document, *, cluster, inherited_interval=None, inherited_timeout=None):
    """기존 DB job을 복사, 주기를 고정하고 로컬 TSDB용 cluster 라벨만 추가."""
    cluster = _cluster(cluster)
    jobs, global_config = unpack(document)
    if not isinstance(jobs, list) or not jobs or not isinstance(global_config, dict):
        raise ContractError("비어 있거나 잘못된 scrape 설정")
    seen = set()
    for job in jobs:
        if not isinstance(job, dict) or not isinstance(job.get("job_name"), str):
            raise ContractError("job_name 누락")
        if job["job_name"] in seen:
            raise ContractError("중복 job_name: " + job["job_name"])
        seen.add(job["job_name"])
    for key, explicit in (("scrape_interval", inherited_interval), ("scrape_timeout", inherited_timeout)):
        if explicit is not None and key in global_config and global_config[key] != explicit:
            raise ContractError("원본 global과 명시 상속값 충돌: " + key)
    interval = global_config.get("scrape_interval", inherited_interval)
    timeout = global_config.get("scrape_timeout", inherited_timeout)
    if not isinstance(global_config.get("external_labels", {}), dict):
        raise ContractError("external_labels 매핑 필요")
    if global_config.get("external_labels", {}).get("cluster", cluster) != cluster:
        raise ContractError("external_labels.cluster 충돌")
    out, excluded, warnings = [], [], []
    for source in jobs:
        name = source["job_name"]
        if name not in DIRECT_JOBS:
            excluded.append(name)
            continue
        job = copy.deepcopy(source)
        if re.search(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}|\$[A-Za-z_][A-Za-z0-9_]*|__[A-Z][A-Z0-9_]*__", json.dumps(job)):
            raise ContractError(name + ": 환경변수 미치환, 렌더된 입력 필요")
        if job.get("honor_labels", False) is not False:
            raise ContractError(name + ": honor_labels=true는 DB 식별자 충돌 위험")
        if "static_configs" in job or not job.get("kubernetes_sd_configs"):
            raise ContractError(name + ": DB HA는 Pod별 Kubernetes discovery 필요, Service VIP 금지")
        if (not isinstance(job["kubernetes_sd_configs"], list)
                or not all(isinstance(sd, dict) for sd in job["kubernetes_sd_configs"])):
            raise ContractError(name + ": discovery 목록 오류")
        for sd in job["kubernetes_sd_configs"]:
            if sd.get("role") not in ("pod", "endpoints", "endpointslice"):
                raise ContractError(name + ": 미지원 discovery role")
            if not sd.get("namespaces", {}).get("names"):
                raise ContractError(name + ": discovery namespace 명시 필요")
        rules = job.get("relabel_configs", [])
        if not isinstance(rules, list) or not all(isinstance(r, dict) for r in rules):
            raise ContractError(name + ": relabel 목록 오류")
        assigned = {r.get("target_label") for r in rules if r.get("action", "replace") == "replace"}
        missing = set(IDENTITY) - {"job", "cluster"} - assigned
        if missing:
            raise ContractError(name + ": 식별 라벨 배선 누락: " + ",".join(sorted(missing)))
        metric_rules = job.get("metric_relabel_configs", [])
        if not isinstance(metric_rules, list) or not all(isinstance(r, dict) for r in metric_rules):
            raise ContractError(name + ": metric relabel 목록 오류")
        cluster_rules = []
        for stage, r in [("target", r) for r in rules] + [("metric", r) for r in metric_rules]:
            action = r.get("action", "replace")
            if action in ("labelmap", "labeldrop", "labelkeep"):
                raise ContractError(name + ": 광역 라벨 변환은 별도 검토 필요")
            if r.get("target_label") == "cluster":
                if (stage != "target" or action != "replace" or r.get("source_labels")
                        or r.get("replacement") != cluster or r.get("regex", "(.*)") != "(.*)"):
                    raise ContractError(name + ": cluster 변환 충돌/동적 값은 추정 덮어쓰기 금지")
                cluster_rules.append(r)
            if stage == "metric" and r.get("target_label") in IDENTITY:
                raise ContractError(name + ": metric relabel이 식별 라벨을 변경")
        if len(cluster_rules) > 1:
            raise ContractError(name + ": cluster 중복 정의")
        if not cluster_rules:
            rules.append({"target_label": "cluster", "replacement": cluster})
        job["relabel_configs"] = rules
        for key, inherited in (("scrape_interval", interval), ("scrape_timeout", timeout)):
            if key not in job:
                if inherited is None:
                    raise ContractError(name + ": 기존 유효 " + key + " 명시 필요, 새 차트 기본값 추정 금지")
                job[key] = inherited
        if _duration(job["scrape_timeout"]) > _duration(job["scrape_interval"]):
            raise ContractError(name + ": timeout > interval")
        if job.get("metric_relabel_configs"):
            warnings.append(name + ": 기존 metric 필터 유지, 커스텀 표본의 실제 도착 확인 필요")
        out.append(job)
    if not out:
        raise ContractError("지원 DB job이 없음, 이름을 임의로 바꾸지 말고 연결 계약 검토")
    return out, {"included_jobs": [j["job_name"] for j in out], "excluded_jobs": excluded,
                 "warnings": warnings, "scope": "DB scrape 전달 후보, 설치/실수집 검증 아님",
                 "platform_changed": False}


def _number(value):
    try:
        result = float(value)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ContractError("수치 형식 오류") from exc
    if not math.isfinite(result):
        raise ContractError("NaN/Inf 허용 안 함")
    return result


def _vector(response):
    if (not isinstance(response, dict) or response.get("status") != "success"
            or response.get("data", {}).get("resultType") != "vector"
            or not isinstance(response["data"].get("result"), list)):
        raise ContractError("성공한 instant-vector JSON 응답 필요")
    if response.get("warnings") or response.get("infos"):
        raise ContractError("Prometheus 부분 응답 경고 존재")
    return response["data"]["result"]


def verify_snapshot(snapshot, *, historical=False, checked_at=None):
    """저장된 targets + raw-selector + timestamp(raw-selector) 응답을 검사.

    응답 수집/쿼리 실행은 하지 않음. 표본 timestamp() 값으로 신선도 검사하며,
    instant query 응답의 평가시각을 원본 수집시각으로 오인하지 않음.
    """
    cluster = _cluster(snapshot["cluster"])
    now = _number(snapshot["evaluated_at"])
    max_age = _number(snapshot["max_age_seconds"])
    wall_time = _number(time.time() if checked_at is None else checked_at)
    snapshot_age = wall_time - now
    if now <= 0 or max_age <= 0:
        raise ContractError("평가시각/신선도 한도 오류")
    expected = snapshot.get("expected")
    if not isinstance(expected, list) or not expected:
        raise ContractError("명시적 예상 DB/job/필수 metric 목록 필요")
    response = snapshot["targets"]
    if (response.get("status") != "success" or not isinstance(response.get("data", {}).get("activeTargets"), list)):
        raise ContractError("targets 성공 응답 필요")
    if response.get("warnings") or response.get("infos"):
        raise ContractError("targets 부분 응답 경고 존재")
    targets = response["data"]["activeTargets"]
    for target in targets:
        if (not isinstance(target, dict) or not isinstance(target.get("labels"), dict)
                or not isinstance(target["labels"].get("job"), str) or not target["labels"]["job"]):
            raise ContractError("activeTargets 항목에 유효한 job 라벨 필요")
    endpoint_counts = Counter(t.get("scrapeUrl") for t in targets)
    errors, checked, expectation_keys = [], [], set()
    matched_indexes = set()
    if not historical and not 0 <= snapshot_age <= max_age:
        errors.append("스냅샷 자체가 오래되었거나 미래 시각임")
    for expect in expected:
        labels = expect["labels"]
        required = {"job", "cluster", "namespace", "db_instance", "db_engine"}
        if not required <= labels.keys() or labels["cluster"] != cluster or labels["job"] not in DIRECT_JOBS:
            raise ContractError("예상 DB 식별자 계약 오류")
        if not all(isinstance(v, str) and v for v in labels.values()):
            raise ContractError("예상 라벨 값은 비어 있지 않은 문자열 필요")
        ekey = tuple(sorted(labels.items()))
        if ekey in expectation_keys:
            raise ContractError("예상 DB/job 중복")
        expectation_keys.add(ekey)
        replicas = expect["min_healthy_replicas"]
        if type(replicas) is not int or replicas < 1:
            raise ContractError("min_healthy_replicas 양의 정수 필요")
        maximum = expect.get("max_replicas")
        if type(maximum) is not int or maximum < replicas:
            raise ContractError("max_replicas는 최소 정상 복제본 수 이상 정수 필요")
        metrics = expect["metrics"]
        if (not isinstance(metrics, list) or not metrics or len(set(metrics)) != len(metrics)
                or not all(isinstance(m, str) and re.fullmatch(r"[a-zA-Z_:][a-zA-Z0-9_:]*", m) for m in metrics)):
            raise ContractError("필수 원시 metric 이름 목록 오류")
        title = labels["job"] + "/" + labels["db_instance"]
        def matches(observed):
            return all(observed.get(k) == v for k, v in labels.items())
        matched = []
        for index, target in enumerate(targets):
            if matches(target.get("labels", {})):
                if index in matched_indexes:
                    errors.append(title + ": 예상 DB 목록의 선택 조건 중첩")
                matched_indexes.add(index)
                matched.append(target)
        if len(matched) > maximum:
            errors.append(title + ": target 과다, DB 기본 식별자 공유/중복 수집 확인 필요")
        healthy_pods = set()
        pod_counts = Counter(t.get("labels", {}).get("pod") for t in matched)
        for target in matched:
            observed = target["labels"]
            pod = observed.get("pod")
            if not pod or observed.get("instance") != labels["db_instance"]:
                errors.append(title + ": target pod/instance 불일치")
                continue
            address = target.get("scrapeUrl")
            if not address or endpoint_counts[address] != 1 or pod_counts[pod] != 1:
                errors.append(title + ": 중복/불명확 endpoint 또는 pod (다른 job 포함)")
                continue
            try:
                stamp = datetime.fromisoformat(target["lastScrape"].replace("Z", "+00:00"))
                if stamp.tzinfo is None:
                    raise ValueError("timezone required")
                age = now - stamp.timestamp()
            except (KeyError, ValueError, TypeError):
                age = math.inf
            if target.get("health") != "up" or target.get("lastError") or not 0 <= age <= max_age:
                errors.append(title + ": target 실패/오래됨")
                continue
            healthy_pods.add(pod)
        if len(healthy_pods) < replicas:
            errors.append(title + ": 정상 target 복제본 부족")
        for metric in metrics:
            matchers = ",".join(k + "=" + json.dumps(v) for k, v in sorted(labels.items()))
            query = metric + "{" + matchers + "}"
            record = snapshot.get("queries", {}).get(query)
            if not record or record.get("timestamp_query") != "timestamp(" + query + ")":
                errors.append(title + ": 필수 raw/timestamp 질의 누락 " + metric)
                continue
            values, stamps = _vector(record["response"]), _vector(record["timestamp_response"])
            stamps_by_labels = {}
            for item in stamps:
                if len(item["value"]) != 2 or _number(item["value"][0]) != now:
                    errors.append(title + ": timestamp 질의 평가시각 불일치")
                key = tuple(sorted((k, v) for k, v in item["metric"].items() if k != "__name__"))
                if key in stamps_by_labels:
                    errors.append(title + ": 중복 timestamp 라벨")
                stamps_by_labels[key] = _number(item["value"][1])
            present, identities = set(), set()
            for item in values:
                if len(item["value"]) != 2 or _number(item["value"][0]) != now:
                    errors.append(title + ": raw 질의 평가시각 불일치")
                observed = item["metric"]
                key = tuple(sorted((k, v) for k, v in observed.items() if k != "__name__"))
                if key in identities:
                    errors.append(title + ": 중복 sample 라벨")
                identities.add(key)
                pod = observed.get("pod")
                if (observed.get("__name__") != metric or not matches(observed)
                        or pod not in healthy_pods or observed.get("instance") != labels["db_instance"]
                        or any(k.startswith("exported_") and k[9:] in IDENTITY for k in observed)):
                    errors.append(title + ": sample 식별자 충돌 " + metric)
                    continue
                _number(item["value"][1])
                stamp = stamps_by_labels.get(key)
                if stamp is None or not 0 <= now - stamp <= max_age:
                    errors.append(title + ": 원본 sample 시각 누락/오래됨 " + metric)
                    continue
                present.add(pod)
            if identities != set(stamps_by_labels):
                errors.append(title + ": raw/timestamp 계열 집합 불일치")
            if len(present) < replicas:
                errors.append(title + ": 필수 metric 복제본 부족 " + metric)
            checked.append({"target": title, "metric": metric, "fresh_pods": sorted(present)})
    for index, target in enumerate(targets):
        observed = target.get("labels", {})
        if observed.get("job") in DIRECT_JOBS and index not in matched_indexes:
            errors.append("예상 목록에 없는 DB target 또는 cluster/DB 식별 라벨 누락: " + str(observed.get("job")))
    return {"ok": not errors, "errors": errors, "checked": checked,
            "mode": "historical" if historical else "current-snapshot",
            "evaluated_at": now, "checked_at": wall_time, "snapshot_age_seconds": snapshot_age,
            "live_collection_verified": False,
            "scope": "제공 JSON의 선언된 DB/지표만 검사, 실제 질의 실행/collector SQL 성공/전체 지표 보증 아님"}


def _read(path):
    with Path(path).open("r", encoding="utf-8") as stream:
        text = stream.read(LIMIT + 1)
    if len(text.encode("utf-8")) > LIMIT:
        raise ContractError("입력 크기 제한 초과")
    return text


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    render = sub.add_parser("render", help="DB job 목록만 stdout 출력, 설치하지 않음")
    render.add_argument("source")
    render.add_argument("--cluster", required=True)
    render.add_argument("--inherited-interval")
    render.add_argument("--inherited-timeout")
    verify = sub.add_parser("verify-snapshot", help="저장된 JSON 응답만 오프라인 검사")
    verify.add_argument("source")
    verify.add_argument("--historical", action="store_true", help="과거 표본 재검토 전용, 현재 정상 판정 아님")
    args = parser.parse_args(argv)
    try:
        if args.command == "render":
            jobs, report = prepare(load_yaml(_read(args.source)), cluster=args.cluster,
                                   inherited_interval=args.inherited_interval,
                                   inherited_timeout=args.inherited_timeout)
            sys.stderr.write(json.dumps(report, ensure_ascii=False) + "\n")
            sys.stdout.write(yaml.safe_dump(jobs, sort_keys=False, allow_unicode=True))
            return 0
        result = verify_snapshot(json.loads(_read(args.source)), historical=args.historical)
        sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        return 0 if result["ok"] else 1
    except (ContractError, yaml.YAMLError, OSError, KeyError, TypeError, ValueError, AttributeError, IndexError, RecursionError) as exc:
        sys.stderr.write("DB_METRICS_CONTRACT_ERROR: " + str(exc) + "\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
