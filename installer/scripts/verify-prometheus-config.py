#!/usr/bin/env python3
"""Check the mounted configuration and require a successful Prometheus reload."""
import argparse
import json
import subprocess
import time


def verify(namespace):
    def run(*args, check=True):
        return subprocess.run(["kubectl", "-n", namespace, *args], text=True, capture_output=True,
                              check=check, timeout=30)

    expected = json.loads(run("get", "configmap", "prometheus-server", "-o", "json").stdout
                          )["data"]["prometheus.yml"]
    deadline = time.monotonic() + 150
    pod = None
    while time.monotonic() < deadline:
        pods = json.loads(run("get", "pods", "-l",
                             "app.kubernetes.io/name=prometheus,app.kubernetes.io/component=server",
                             "-o", "json").stdout)["items"]
        ready = [p for p in pods if not p["metadata"].get("deletionTimestamp") and
                 any(c["type"] == "Ready" and c["status"] == "True"
                     for c in p.get("status", {}).get("conditions", []))]
        if ready:
            pod = ready[0]["metadata"]["name"]
            mounted = run("exec", pod, "-c", "prometheus-server", "--",
                          "cat", "/etc/config/prometheus.yml", check=False)
            if mounted.returncode == 0 and mounted.stdout == expected:
                break
        time.sleep(3)
    else:
        raise ValueError("Prometheus가 준비되지 않았거나 저장한 설정이 Pod에 반영되지 않았습니다."
                         " Pod 준비 상태와 ConfigMap 마운트를 확인하세요.")
    checked = run("exec", pod, "-c", "prometheus-server", "--",
                  "promtool", "check", "config", "/etc/config/prometheus.yml", check=False)
    if checked.returncode:
        raise ValueError("Prometheus 설정 검사 실패: " + (checked.stdout + checked.stderr)[-2000:])
    reloaded = run("exec", pod, "-c", "prometheus-server", "--", "wget", "-qO-",
                   "--post-data=", "http://localhost:9090/-/reload", check=False)
    if reloaded.returncode:
        raise ValueError("Prometheus 설정 다시 읽기 실패: " + reloaded.stderr[-1000:])
    print("Prometheus: 저장된 설정의 Pod 반영·promtool 검사·실제 다시 읽기 성공", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--namespace", default="db-monitoring")
    try:
        verify(parser.parse_args().namespace)
    except (ValueError, KeyError, subprocess.SubprocessError) as error:
        raise SystemExit("[ERROR] " + str(error)) from None
