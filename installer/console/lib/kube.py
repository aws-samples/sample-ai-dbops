"""앱 클러스터의 워크로드를 읽고 Application Signals 계측 주석을 붙이거나 뗀다 (kubectl, 인자 배열만, 셸 없음).

클러스터마다 콘솔 전용 kubeconfig(<data>/kube/<cluster>)를 만들어 쓴다 — 사용자의 현재 context를 바꾸지 않는다.
주석은 Deployment·StatefulSet·DaemonSet의 Pod 템플릿에 붙인다. 템플릿이 바뀌므로 쿠버네티스가 롤링 재시작한다.
"""
import json
import os
import re
import subprocess
import time

LANG_ANNOTATIONS = {
    "java": "instrumentation.opentelemetry.io/inject-java",
    "python": "instrumentation.opentelemetry.io/inject-python",
    "nodejs": "instrumentation.opentelemetry.io/inject-nodejs",
    "dotnet": "instrumentation.opentelemetry.io/inject-dotnet",
}
KINDS = ("deployment", "statefulset", "daemonset")
NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")
CLUSTER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$")
# 이 플랫폼·시스템 네임스페이스는 계측 대상 목록에서 뺀다
SYSTEM_NS = {"kube-system", "kube-public", "kube-node-lease", "amazon-cloudwatch", "db-monitoring", "cert-manager"}


class KubeError(RuntimeError):
    pass


class Kube:
    def __init__(self, data_dir, region):
        self.dir = os.path.join(data_dir, "kube")
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        self.region = region

    def _config(self, cluster):
        if not CLUSTER_RE.match(cluster or ""):
            raise ValueError("bad cluster name")
        path = os.path.join(self.dir, f"{self.region}--{cluster}")
        # 같은 이름으로 다시 만든 클러스터는 엔드포인트·CA가 바뀌므로 오래된 파일(10분)은 다시 만든다
        if not os.path.exists(path) or time.time() - os.path.getmtime(path) > 600:
            try:
                r = subprocess.run(["aws", "eks", "update-kubeconfig", "--name", cluster, "--region", self.region,
                                    "--kubeconfig", path, "--alias", cluster], capture_output=True, text=True, timeout=60)
            except subprocess.TimeoutExpired:
                raise KubeError("update-kubeconfig 시간 초과")
            if r.returncode != 0:
                raise KubeError((r.stderr or r.stdout).strip()[-300:])
            os.chmod(path, 0o600)
        return path

    def run(self, cluster, args, timeout=60):
        try:
            r = subprocess.run(["kubectl", "--kubeconfig", self._config(cluster), *args], capture_output=True, text=True,
                               timeout=timeout)
        except subprocess.TimeoutExpired:
            raise KubeError(f"kubectl 시간 초과({timeout}초) — 클러스터 API 엔드포인트에 이 호스트가 닿는지 확인하세요")
        if r.returncode != 0:
            raise KubeError((r.stderr or r.stdout).strip()[-300:])
        return r.stdout

    def workloads(self, cluster, timeout=60):
        """계측할 수 있는 워크로드 목록 + 지금 붙은 언어 주석·주입 상태."""
        data = json.loads(self.run(cluster, ["get", ",".join(KINDS), "-A", "-o", "json",
                                              f"--request-timeout={max(1, timeout - 2)}s"], timeout=timeout))
        out = []
        for it in data.get("items") or []:
            md = it["metadata"]
            if md["namespace"] in SYSTEM_NS:
                continue
            tmpl = ((it.get("spec") or {}).get("template") or {}).get("metadata") or {}
            ann = tmpl.get("annotations") or {}
            langs = [lang for lang, key in LANG_ANNOTATIONS.items() if str(ann.get(key, "")).lower() == "true"]
            images = [c.get("image", "") for c in (((it.get("spec") or {}).get("template") or {}).get("spec") or {})
                      .get("containers") or []]
            st = it.get("status") or {}
            out.append({"kind": it["kind"].lower(), "namespace": md["namespace"], "name": md["name"],
                        "languages": langs, "images": images,
                        "ready": st.get("readyReplicas", st.get("numberReady", 0)) or 0,
                        "desired": (it.get("spec") or {}).get("replicas", st.get("desiredNumberScheduled", 0)) or 0})
        return sorted(out, key=lambda w: (w["namespace"], w["name"]))

    def set_language(self, cluster, kind, namespace, name, language):
        """language=None이면 계측 주석을 모두 뗀다. 같은 워크로드에는 언어 하나만 둔다."""
        if kind not in KINDS or not NAME_RE.match(namespace or "") or not NAME_RE.match(name or ""):
            raise ValueError("bad workload")
        if namespace in SYSTEM_NS:
            raise ValueError("시스템·모니터링 namespace는 앱 계측 대상이 아닙니다")
        if language is not None and language not in LANG_ANNOTATIONS:
            raise ValueError("bad language")
        ann = {key: ("true" if lang == language else None) for lang, key in LANG_ANNOTATIONS.items()}
        patch = {"spec": {"template": {"metadata": {"annotations": ann}}}}
        self.run(cluster, ["-n", namespace, "patch", kind, name, "--type", "merge", "-p", json.dumps(patch)])
        return {"kind": kind, "namespace": namespace, "name": name, "language": language}

    def pods_by_label(self, cluster, namespace, selector=None):
        args = ["-n", namespace, "get", "pods", "-o", "json"]
        if selector:
            args += ["-l", selector]
        items = json.loads(self.run(cluster, args)).get("items") or []
        return [{"name": p["metadata"]["name"], "labels": p["metadata"].get("labels") or {},
                 "phase": (p.get("status") or {}).get("phase"),
                 "ready": bool((p.get("status") or {}).get("containerStatuses")) and
                          all(c.get("ready") for c in (p.get("status") or {}).get("containerStatuses") or [])}
                for p in items]
