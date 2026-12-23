"""Start/rejoin central propagation and stream its actual Kubernetes Job outcome."""
import argparse
from datetime import datetime, timezone
import json
import subprocess
import sys
import time


def kubectl(namespace, *args):
    return subprocess.check_output(["kubectl", "-n", namespace, *args],
                                   text=True, stderr=subprocess.STDOUT, timeout=40)


def terminal(job):
    return next((c for c in job.get("status", {}).get("conditions", [])
                 if c.get("status") == "True" and c["type"] in {"Complete", "Failed"}), None)


def run(namespace, call=kubectl, sleep=time.sleep):
    cron_name = "custom-metrics-propagate"
    cron = json.loads(call(namespace, "get", "cronjob", cron_name, "-o", "json"))
    jobs = json.loads(call(namespace, "get", "jobs", "-o", "json"))["items"]
    active = [j for j in jobs if not terminal(j) and (
        any(r.get("uid") == cron["metadata"]["uid"] for r in j["metadata"].get("ownerReferences", []))
        or j["metadata"]["name"].startswith(cron_name + "-manual-"))]
    if active:
        job = min(active, key=lambda j: j["metadata"].get("creationTimestamp", ""))
        print("진행 중인 동기화 작업에 연결합니다.", flush=True)
    else:
        name = cron_name + "-manual-" + str(time.time_ns())
        job = json.loads(call(namespace, "create", "job", name,
                              "--from=cronjob/" + cron_name, "-o", "json"))
    name = job["metadata"]["name"]
    seconds = int(job["spec"].get("activeDeadlineSeconds", 1800))
    started = job.get("status", {}).get("startTime")
    elapsed = 0
    if started:
        elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(started.replace("Z", "+00:00"))).total_seconds()
    deadline = time.monotonic() + max(60, seconds - elapsed + 60)
    print(f"동기화 완료 대기: {name} (Job 실행 제한 {seconds}초)", flush=True)
    seen = set()
    while time.monotonic() < deadline:
        current = json.loads(call(namespace, "get", "job", name, "-o", "json"))
        pods = json.loads(call(namespace, "get", "pods", "-l", "job-name=" + name, "-o", "json"))["items"]
        for pod in pods:
            pod_name = pod["metadata"]["name"]
            if pod.get("status", {}).get("phase") == "Pending":
                text = f"{pod_name}: Pod 스케줄·이미지 준비 중"
            else:
                text = call(namespace, "logs", pod_name, "--all-containers=true",
                            "--timestamps=true", "--tail=200", "--pod-running-timeout=3s")
            for line in text.splitlines():
                key = (pod_name, line)
                if key not in seen:
                    print(line, flush=True)
                    seen.add(key)
        done = terminal(current)
        if done:
            if done["type"] == "Failed":
                raise RuntimeError(f"동기화 실패: {name}: {done.get('reason', '')} {done.get('message', '')}")
            print("중앙 동기화 완료: " + name, flush=True)
            return name
        sleep(5)
    raise RuntimeError(f"Job 상태 확인 시간 초과: {name}. 다음 실행은 진행 중인 같은 작업에 다시 연결합니다.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--namespace", default="db-monitoring")
    args = parser.parse_args()
    try:
        run(args.namespace)
    except subprocess.CalledProcessError as error:
        print(error.output, file=sys.stderr)
        return 1
    except (RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
