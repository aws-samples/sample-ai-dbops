#!/usr/bin/env python3
"""Check current Prometheus targets, excluding Pods removed by a rollout."""
import argparse
from datetime import datetime, timezone
import json
import re
import subprocess
import time
from urllib.parse import urlencode


def live_pods(document):
    return {p["metadata"]["name"] for p in document["items"]
            if not p["metadata"].get("deletionTimestamp")
            and p.get("status", {}).get("phase") not in ("Succeeded", "Failed")}


def discovered_pods(document):
    """Pods of collectors that auto-discovery made (not the ones this deployment configured).

    Auto-discovery attaches a collector to every database of the account that has a credentials secret. Such a
    database can be unreachable for reasons this deployment cannot fix (a closed security group, a stopped database).
    Its collector must be reported, but it must not fail the deployment: live, one unreachable discovered database
    failed every later deployment, also the one that only added another database (2026-12-05).
    """
    return {p["metadata"]["name"] for p in document["items"]
            if (p["metadata"].get("labels") or {}).get("managed-by") == "auto-discovery"}


def split(failures, discovered):
    """→ (failures of this deployment's collectors, failures of auto-discovered collectors)."""
    own = [f for f in failures if f.get("pod") not in discovered]
    return own, [f for f in failures if f.get("pod") in discovered]


def warning_lines(scrape, db):
    """One line per auto-discovered database that could not be collected."""
    names = sorted({str(f.get("db_instance") or f.get("pod") or "?") for f in [*scrape, *db]})
    return [f"⚠️ 자동 발견 수집기가 DB 에 접속하지 못했습니다(배포 결과에는 넣지 않음): {name}" for name in names]


def current(labels, namespace, pods):
    return not (labels.get("namespace") == namespace
                and labels.get("pod") and labels["pod"] not in pods)


def interval_seconds(value):
    units = {"ms": 0.001, "s": 1, "m": 60, "h": 3600}
    return sum(float(number) * units[unit]
               for number, unit in re.findall(r"(\d+(?:\.\d+)?)(ms|s|m|h)", value or ""))

def parse_timestamp(value):
    # Prometheus returns RFC3339 nanoseconds. Python 3.9 accepts only 3 or 6
    # fraction digits, so normalize without changing the represented second.
    value = re.sub(r"\.\d+", lambda m: (m.group(0) + "000000")[:7], value)
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Prometheus timestamp has no timezone")
    return parsed.timestamp()


def inspect_targets(document, namespace, pods, now):
    if document.get("status") != "success":
        raise ValueError("Prometheus target 조회 실패")
    active = document.get("data", {}).get("activeTargets")
    if not isinstance(active, list) or not active:
        raise ValueError("Prometheus 활성 target 목록이 비어 있습니다.")
    failures = []
    checked = 0
    for target in active:
        labels = target.get("labels", {})
        if not current(labels, namespace, pods):
            continue
        # Targets that live in another namespace (customer workloads on an existing
        # cluster, annotated for the cluster-wide Kubernetes scrape jobs) are not part
        # of this installation. Their health must not decide whether the deploy passed.
        if labels.get("namespace") and labels["namespace"] != namespace:
            continue
        checked += 1
        try:
            last = parse_timestamp(target["lastScrape"])
            fresh = -5 <= now - last <= max(180, 2 * interval_seconds(target.get("scrapeInterval")))
        except (ValueError, KeyError):
            fresh = False
        if target.get("health") != "up" or not fresh:
            failures.append({k: labels[k] for k in ("job", "pod", "db_instance") if k in labels})
    if not checked:
        raise ValueError("현재 Pod의 활성 target이 아직 없습니다.")
    return checked, failures


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--pod", required=True)
    parser.add_argument("--timeout", type=int, default=180)
    # how long to wait for auto-discovered collectors alone (their first scrape after a rollout) before passing with a warning
    parser.add_argument("--discovered-wait", type=int, default=60)
    args = parser.parse_args()

    def kube(*parts):
        return json.loads(subprocess.check_output(
            ["kubectl", "-n", args.namespace, *parts], text=True, timeout=30))

    def query(path):
        return kube("exec", args.pod, "-c", "prometheus-server", "--",
                    "wget", "-qO-", "http://localhost:9090" + path)

    started = time.monotonic()
    deadline = started + args.timeout
    while True:
        try:
            listing = kube("get", "pods", "-o", "json")
            pods, discovered = live_pods(listing), discovered_pods(listing)
            checked, failures = inspect_targets(query("/api/v1/targets"), args.namespace,
                                                pods, time.time())
            down = query("/api/v1/query?" + urlencode({"query":
                "mysql_up == 0 or pg_up == 0 or mssql_up == 0 or redis_up == 0 or oracledb_up == 0"}))
            if down.get("status") != "success" or not isinstance(down.get("data", {}).get("result"), list):
                raise ValueError("현재 DB 연결 상태 조회 실패")
            db_failures = [r["metric"] for r in down["data"]["result"]
                           if current(r["metric"], args.namespace, pods)]
            failures, found_scrape = split(failures, discovered)
            db_failures, found_db = split(db_failures, discovered)
            if not failures and not db_failures:
                if not found_scrape and not found_db:
                    print(f"현재 활성 target {checked}개 정상, DB 연결 실패 0개", flush=True)
                    return
                if time.monotonic() - started >= args.discovered_wait:
                    print(f"현재 활성 target {checked}개 가운데 이 배포의 수집기는 정상입니다.", flush=True)
                    for line in warning_lines(found_scrape, found_db):
                        print(line, flush=True)
                    return
                message = (f"자동 발견 수집기 scrape 실패 {len(found_scrape)}개, DB 연결 실패 {len(found_db)}개 "
                           "(이 수집기만 남으면 경고로 남기고 통과합니다)")
            else:
                message = (f"현재 target scrape 실패 {len(failures)}개, DB 연결 실패 {len(db_failures)}개"
                           + (" — " + json.dumps(failures, ensure_ascii=False) if failures else ""))
        except (ValueError, subprocess.SubprocessError) as error:
            message = str(error)
        if time.monotonic() >= deadline:
            raise SystemExit("수집 검증 실패: " + message)
        print("첫 수집·연결 복구 대기: " + message, flush=True)
        time.sleep(10)


if __name__ == "__main__":
    main()
