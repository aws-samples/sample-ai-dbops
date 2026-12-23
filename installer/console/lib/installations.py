"""Read installed resources and their current state; never infer health from job success."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import re
from pathlib import Path
from urllib.parse import quote

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
import yaml
import addons

from jobs import redact
from kube import CLUSTER_RE, KubeError

ADDON = "amazon-cloudwatch-observability"
AWS_ERRORS = (BotoCoreError, ClientError)
READ_ERRORS = (*AWS_ERRORS, KubeError, OSError, ValueError)
CLIENT_CONFIG = Config(connect_timeout=3, read_timeout=6, retries={"total_max_attempts": 2, "mode": "standard"})


def now():
    return datetime.now(timezone.utc).isoformat()


def timestamp(value):
    return value.isoformat() if hasattr(value, "isoformat") else value


def error_info(error):
    code = error.response.get("Error", {}).get("Code", "") if isinstance(error, ClientError) else ""
    missing = code in {"ResourceNotFoundException", "ResourceNotFound", "NotFoundException"}
    return ("missing" if missing else "unknown"), redact(str(error))[:300]


def aws_state(status):
    if status in {"ACTIVE", "Active"}:
        return "ready"
    if status in {"CREATING", "UPDATING", "DELETING", "PENDING", "ASSOCIATING"}:
        return "pending"
    if status in {"DEGRADED", "FAILED", "CREATE_FAILED", "UPDATE_FAILED", "DELETE_FAILED", "CREATION_FAILED", "DELETION_FAILED"}:
        return "degraded"
    return "unknown"


# 방금 만든 Pod 는 준비될 때까지 몇 분 걸린다 (이미지 내려받기, 수집기 시작). 그동안을 "문제 있음" 으로 보여 주지 않는다.
START_GRACE_SECONDS = 600
_FAILING_REASONS = {"CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull", "CreateContainerConfigError",
                    "CreateContainerError", "InvalidImageName"}


def _age_seconds(metadata, at):
    """만든 지 몇 초 됐는가. 시각을 읽지 못하면 None (그때는 시작하는 중으로 보지 않는다)."""
    try:
        created = datetime.fromisoformat(str(metadata.get("creationTimestamp")).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (at - created).total_seconds()


def _starting(pod, at):
    """준비되지 않은 Pod 가 아직 시작하는 중인가: 만든 지 얼마 안 됐고, 실패를 되풀이하는 표시가 없다."""
    md, st = pod.get("metadata", {}), pod.get("status", {})
    age = _age_seconds(md, at)
    if age is None or age > START_GRACE_SECONDS or st.get("phase") not in ("Pending", "Running"):
        return False
    for container in [*st.get("containerStatuses", []), *st.get("initContainerStatuses", [])]:
        waiting = ((container.get("state") or {}).get("waiting") or {}).get("reason")
        if waiting in _FAILING_REASONS or container.get("restartCount", 0) >= 3:
            return False
    return True


def pod_summary(items, at=None):
    """상시 실행 Pod 와 컨트롤러의 준비 상태. state: ready | pending(시작하는 중) | degraded | missing | stopped."""
    # Completed or historical Job pods do not describe the readiness of long-running services.
    at = at or datetime.now(timezone.utc)
    pods = []
    controllers = []
    starting = stuck = 0
    for pod in items:
        md, st = pod.get("metadata", {}), pod.get("status", {})
        if pod.get("kind") in {"Deployment", "StatefulSet", "DaemonSet"}:
            spec = pod.get("spec") or {}
            desired = st.get("desiredNumberScheduled", 0) if pod["kind"] == "DaemonSet" else spec.get("replicas", 1)
            ready = st.get("numberReady", 0) if pod["kind"] == "DaemonSet" else st.get("readyReplicas", 0)
            age = _age_seconds(md, at)
            controllers.append({"name": md.get("name"), "kind": pod["kind"], "desired": desired, "ready": ready,
                                "new": (age is not None and age <= START_GRACE_SECONDS) or addons.rolling_out(pod)})
            continue
        if any(owner.get("kind") == "Job" for owner in md.get("ownerReferences", [])):
            continue
        ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in st.get("conditions", []))
        if not ready:
            if _starting(pod, at):
                starting += 1
            else:
                stuck += 1
        pods.append({"name": md.get("name"), "phase": st.get("phase", "Unknown"), "ready": ready,
                     "component": (md.get("labels") or {}).get("app.kubernetes.io/name", ""),
                     "restarts": sum(c.get("restartCount", 0) for c in st.get("containerStatuses", []))})
    ready = sum(p["ready"] for p in pods)
    short = [c for c in controllers if c["ready"] < c["desired"]]
    if stuck:
        state = "degraded"
    elif starting:
        state = "pending"                   # 준비되지 않은 Pod 가 모두 방금 만든 것이다
    elif short:
        # Pod 는 문제가 없는데 (또는 하나도 없는데) 컨트롤러의 준비된 수가 모자란다: 방금 만든 컨트롤러면 시작하는 중,
        # 오래된 컨트롤러면 Pod 를 만들지 못하는 것이다 (할당량 · 승인 거부 · 서비스 계정 없음)
        state = "pending" if all(c["new"] for c in short) else "degraded"
    else:
        state = "ready" if pods else "missing"
    if not short and controllers and not any(c["desired"] for c in controllers):
        state = "stopped"                   # 모든 컨트롤러를 0 으로 줄여 둔 설치
    for controller in controllers:
        controller.pop("new")
    return {"state": state, "ready": ready, "total": len(pods), "pods": sorted(pods, key=lambda p: p["name"]),
            "controllers": controllers}


class Installations:
    def __init__(self, session, repo, data_dir, jobs, kube):
        self.session, self.repo, self.data, self.kube = session, Path(repo), Path(data_dir), kube
        self.region = session.region_name
        self.eks = session.client("eks", config=CLIENT_CONFIG)
        identity = session.client("sts", config=CLIENT_CONFIG).get_caller_identity()
        self.account = identity["Account"]
        self.partition = identity["Arn"].split(":")[1]
        self.errors = []
        self.record = self._json(self.data / "deployed.json")
        self.scoped = bool(self.record) and self.record.get("aws_account_id") == self.account \
            and self.record.get("aws_region") == self.region
        self.config = {}
        if self.scoped:
            try:
                self.config = yaml.safe_load((self.data / "config.yaml").read_text()) or {}
                if not isinstance(self.config, dict):
                    raise ValueError("invalid config")
            except (OSError, ValueError, yaml.YAMLError):
                self.errors.append("저장된 배포 설정을 읽을 수 없습니다. AWS 리소스 목록은 계속 조회합니다.")
                self.config = {}
            applied = self._json(self.data / "applied-config.json").get("config") or {}
            if all(applied.get(key) == self.record.get(key)
                   for key in ("aws_account_id", "aws_region", "project_name")) and applied:
                self.config = applied
        elif self.record:
            self.errors.append("저장된 배포 기록의 계정·리전이 현재 조회 범위와 달라 해당 기록은 제외했습니다.")
        self.project = self.record.get("project_name") if self.scoped else None
        self.cluster = (self.record.get("cluster_name") or (self.config.get("eks") or {}).get("cluster_name")) if self.scoped else None
        self.backend = self.record.get("backend") or (self.config.get("backend") or {}).get("type", "eks")
        self.jobs = jobs.list(limit=None)
        self.marked = set()
        for path in (self.repo / ".generated" / "app-signals").glob("*"):
            if path.suffix not in {".addon", ".role"} or not CLUSTER_RE.fullmatch(path.stem):
                continue
            parts = self._text(path).split("|")
            if len(parts) == 4 and parts[:2] == [self.account, self.region]:
                self.marked.add(path.stem)

    def _json(self, path):
        try:
            value = json.loads(path.read_text())
            if not isinstance(value, dict):
                raise ValueError("not an object")
            return value
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            self.errors.append("배포 기록을 읽을 수 없습니다. 리소스의 현재 상태를 별도로 조회합니다.")
            return {}

    @staticmethod
    def _text(path):
        try:
            return path.read_text().strip()
        except OSError:
            return ""

    def marker(self, name):
        return self._text(self.repo / ".generated" / name) if self.scoped else ""

    def console_url(self, service, fragment):
        domain = "amazonaws.cn" if self.partition == "aws-cn" else "aws.amazon.com"
        return f"https://{self.region}.console.{domain}/{service}/home?region={self.region}#{fragment}"

    def latest_job(self, kind, cluster):
        for job in self.jobs:
            argv = job.get("argv") or []
            if "--dry-run" in argv or "dry-run" in job.get("kind", ""):
                continue
            if kind == "app-signals":
                meta = job.get("meta") or {}
                matches = ("app-signals/deploy-app-signals.sh" in argv and cluster in argv) or (
                    meta.get("addon") == "app-signals" and meta.get("action") in {"deploy", "cleanup"}
                    and cluster in meta.get("clusters", []))
                if (not matches and "clusters" not in meta and meta.get("addon") == "app-signals"
                        and meta.get("action") == "cleanup" and meta.get("project") == self.project
                        and cluster == self.cluster):
                    # Older cleanup jobs removed all marked addons but omitted the cluster list.
                    matches = True
            else:
                matches = bool(self.project) and (job.get("meta") or {}).get("project") == self.project \
                    and (job.get("kind") in {"deploy", "cleanup"} or
                         (job.get("meta") or {}).get("action") == "apply")
            if matches:
                return {k: job.get(k) for k in ("id", "title", "status", "started", "ended", "exit_code")}
        return None

    def row(self, kind, name, cluster=None, owned=False):
        return {"id": f"{kind}/{name}", "kind": kind, "name": name, "cluster": cluster,
                "source": "console" if owned else "existing", "state": "unknown", "status": "확인 중",
                "checked_at": now(), "version": None, "facts": [], "issues": [],
                "last_job": self.latest_job(kind, cluster) if owned else None}

    def eks_row(self, name):
        owns = self._text(self.data / "eks-created-by-console") == f"{name}|{self.region}|{self.account}"
        row = self.row("eks", name, name, owns)
        row["console_url"] = self.console_url("eks", f"/clusters/{quote(name, safe='')}")
        try:
            c = self.eks.describe_cluster(name=name)["cluster"]
            row.update(state=aws_state(c["status"]), status=c["status"], version=c.get("version"),
                       created_at=timestamp(c.get("createdAt")), arn=c.get("arn"))
            vpc = c.get("resourcesVpcConfig") or {}
            row["facts"] = [
                {"label": "VPC", "value": vpc.get("vpcId", "-")},
                {"label": "서브넷", "value": ", ".join(vpc.get("subnetIds", []))},
                {"label": "상태 기준", "value": "EKS 제어 영역 상태"},
            ]
            row["issues"] = [i.get("message") or i.get("code") for i in (c.get("health") or {}).get("issues", [])]
            if row["issues"] and row["state"] == "ready":
                row["state"] = "degraded"
        except AWS_ERRORS as error:
            row["state"], message = error_info(error)
            row.update(status="리소스 없음" if row["state"] == "missing" else "조회 불가", issues=[message])
        return row

    def signals_row(self, name):
        row = self.row("app-signals", f"{name} · Application Signals", name, name in self.marked)
        row["id"] = f"app-signals/{name}"
        row["console_url"] = self.console_url("eks", f"/clusters/{quote(name, safe='')}")
        try:
            a = self.eks.describe_addon(clusterName=name, addonName=ADDON)["addon"]
            row.update(state=aws_state(a["status"]), status=a["status"], version=a.get("addonVersion"),
                       created_at=timestamp(a.get("createdAt")), arn=a.get("addonArn"))
            row["facts"] = [
                {"label": "EKS 애드온", "value": ADDON},
                {"label": "IAM 역할", "value": a.get("serviceAccountRoleArn") or "Pod Identity 또는 노드 역할"},
                {"label": "상태 기준", "value": "애드온 설치 상태. 앱 계측과 서비스 보고 여부는 상세에서 확인합니다."},
            ]
            row["issues"] = [i.get("message") or i.get("code") for i in (a.get("health") or {}).get("issues", [])]
            if row["issues"] and row["state"] == "ready":
                row["state"] = "degraded"
        except AWS_ERRORS as error:
            row["state"], message = error_info(error)
            if row["state"] == "missing" and name not in self.marked:
                return None
            row.update(status="리소스 없음" if row["state"] == "missing" else "설치 여부 조회 불가", issues=[message])
        return row

    def monitoring_row(self):
        row = self.row("monitoring", f"{self.project} · 모니터링", self.cluster, True)
        row["id"] = f"monitoring/{self.cluster}"
        row["console_url"] = self.console_url("eks", f"/clusters/{quote(self.cluster, safe='')}")
        mirror = self.marker("amp-mirror") if self.backend != "managed" else ""
        row["facts"] = [{"label": "지표 백엔드", "value": "AMP·AMG" if self.backend == "managed" else "EKS Prometheus·Grafana"},
                        *([{"label": "AI용 AMP 지표 미러", "value": mirror}] if mirror else []),
                        {"label": "네임스페이스", "value": "db-monitoring"},
                        {"label": "상태 기준", "value": "상시 실행 Pod의 Ready 상태. DB 연결·지표 수집 결과와는 별도입니다."}]
        row["databases"] = [
            {"name": db.get("name", "-"), "engine": engine, "endpoint": db.get("endpoint", ""),
             "grade": db.get("grade", "기본값")}
            for engine, entries in (self.config.get("databases") or {}).items()
            for db in entries or [] if isinstance(db, dict)
        ]
        try:
            raw = self.kube.run(self.cluster, ["-n", "db-monitoring", "get", "pods,deployments,statefulsets,daemonsets", "-o", "json", "--request-timeout=6s"], timeout=10)
            summary = pod_summary(json.loads(raw).get("items") or [])
            row.update(state=summary["state"], status=f"Pod 준비 {summary['ready']}/{summary['total']}",
                       pods=summary["pods"])
            if summary["state"] == "missing":
                row["status"] = "실행 중인 수집 구성 없음"
            elif summary["state"] == "pending":
                row["status"] = f"Pod 시작하는 중 {summary['ready']}/{summary['total']}"
            row["issues"] = [
                f"{c['kind']} {c['name']}: 준비 {c['ready']}/{c['desired']}"
                for c in summary["controllers"] if c["ready"] < c["desired"]
            ]
            if summary["state"] != "ready" and (row.get("last_job") or {}).get("status") in {"running", "cancelling"}:
                row["state"] = "pending"
        except READ_ERRORS as error:
            row.update(state="unknown", status="Pod 조회 불가", issues=[redact(str(error))[:300]])
        return row

    def managed_row(self, kind, name):
        row = self.row(kind, name, self.cluster, True)
        row["console_url"] = self.console_url("prometheus" if kind == "amp" else "grafana", f"/workspaces/{quote(name, safe='')}")
        try:
            workspace = self.session.client("amp" if kind == "amp" else "grafana", config=CLIENT_CONFIG).describe_workspace(workspaceId=name)["workspace"]
            status = workspace["status"]["statusCode"] if kind == "amp" else workspace["status"]
            row.update(state=aws_state(status), status=status, arn=workspace.get("arn"),
                       version=workspace.get("grafanaVersion"), created_at=timestamp(workspace.get("createdAt") or workspace.get("created")))
        except AWS_ERRORS as error:
            row["state"], message = error_info(error)
            row.update(status="리소스 없음" if row["state"] == "missing" else "조회 불가", issues=[message])
        return row

    def inventory(self):
        """Legacy resource inventory; the installation page uses grouped deployments."""
        names = set(self.marked)
        if self.cluster and CLUSTER_RE.fullmatch(self.cluster):
            names.add(self.cluster)
        try:
            for page in self.eks.get_paginator("list_clusters").paginate():
                names.update(page.get("clusters") or [])
        except AWS_ERRORS as error:
            self.errors.append("EKS 목록 조회 실패: " + error_info(error)[1])
        tasks = [(self.eks_row, name) for name in sorted(names)]
        tasks += [(self.signals_row, name) for name in sorted(names)]
        # Create clients inside managed_row only in the main thread (boto3 Sessions are not thread-safe).
        resources = []
        for kind, mark in (("amp", "amp-workspace-id"), ("amg", "amg-workspace-id")):
            if self.marker(mark):
                resources.append(self.managed_row(kind, self.marker(mark)))
        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(fn, name) for fn, name in tasks]
            if self.cluster and CLUSTER_RE.fullmatch(self.cluster):
                futures.append(pool.submit(self.monitoring_row))
            for future in futures:
                row = future.result()
                if row is not None:
                    resources.append(row)
        return {"account": self.account, "region": self.region, "project": self.project,
                "checked_at": now(), "resources": sorted(resources, key=lambda r: (r["source"] != "console", r["kind"], r["name"])),
                "errors": self.errors}

    def job_result(self, job):
        result = {key: job.get(key) for key in ("id", "title", "status", "started", "ended", "exit_code", "step")}
        key = (job.get("meta") or {}).get("result_name", "")
        if re.fullmatch(r"[a-f0-9]{32}", key):
            result["result"] = self._json(self.data / "results" / f"{key}.json")
        return result

    def addon_rows(self, signals):
        # Project settings belong to the base installation. Application Signals
        # belongs to the EKS where it actually runs, not every marked cluster.
        cfg = {**self.config, "project_name": self.project,
               "aws_account_id": self.account, "aws_region": self.region}
        states = addons.status(self.session, str(self.repo), cfg, self.kube, self.data,
                               [{**job, **self.job_result(job)} for job in self.jobs], app_cluster=self.cluster)
        rows = []
        for addon in addons.CATALOG:
            key = addon["id"]
            state = dict(states.get(key) or {})
            state.setdefault("state", "unknown")
            if key == "app-signals":
                state = {"state": signals["state"] if signals else "off",
                         "detail": signals["status"] if signals else "이 EKS에 설치되어 있지 않습니다.",
                         "last_job": self.latest_job("app-signals", self.cluster),
                         "version": signals.get("version") if signals else None}
                installed = bool(signals and signals["state"] not in {"missing", "unknown"})
            else:
                installed = state.get("installed", state.get("state") in {"on", "verified", "ready", "degraded", "waiting", "pending"})
            if state.get("state") == "unknown":
                installed = None
            rows.append({"id": key, "name": addon["name"], "cluster": self.cluster,
                         **state, "installed": installed})
        return rows

    def installation_row(self, detailed=False):
        eks = self.eks_row(self.cluster)
        monitoring = self.monitoring_row()
        signals = self.signals_row(self.cluster)
        components = [eks, monitoring]
        for kind, mark in (("amp", "amp-workspace-id"), ("amg", "amg-workspace-id")):
            if self.marker(mark):
                components.append(self.managed_row(kind, self.marker(mark)))
        addon_rows = self.addon_rows(signals)
        states = [r["state"] for r in components]
        states += [r["state"] for r in addon_rows if r["installed"] or r["state"] in {"unknown", "degraded"}]
        state = ("pending" if "pending" in states else "degraded" if any(
            s in {"degraded", "missing", "stopped"} for s in states) else
            "unknown" if "unknown" in states else "ready")
        row = {**eks, "id": f"installation/{self.cluster}", "kind": "installation",
               "name": self.project, "source": "console", "state": state,
               "status": f"EKS {eks['status']} · {monitoring['status']}",
               "last_job": self.latest_job("installation", self.cluster),
               "addons": addon_rows, "components": components,
               "databases": monitoring.get("databases", []),
               "pods": monitoring.get("pods", []),
               "issues": [issue for component in components for issue in component.get("issues", [])],
               "account": self.account, "region": self.region}
        if detailed:
            row["jobs"] = [
                self.job_result(job) for job in self.jobs
                if (job.get("meta") or {}).get("project") == self.project
                and (not (job.get("meta") or {}).get("clusters") or
                     self.cluster in job["meta"]["clusters"])
            ][:40]
            row["eks_addons"] = []
            try:
                for page in self.eks.get_paginator("list_addons").paginate(clusterName=self.cluster):
                    for name in page.get("addons", []):
                        addon = self.eks.describe_addon(clusterName=self.cluster, addonName=name)["addon"]
                        row["eks_addons"].append({"name": name, "status": addon["status"],
                                                  "state": aws_state(addon["status"]),
                                                  "version": addon.get("addonVersion")})
            except AWS_ERRORS as error:
                row["eks_addons_error"] = error_info(error)[1]
            if signals and signals["state"] not in {"missing", "unknown"}:
                app = self.detail("app-signals", self.cluster)
                for key in ("workloads", "workloads_error", "services", "services_error"):
                    if key in app:
                        row[key] = app[key]
        return row

    def list(self):
        """One row per base installation. Existing account resources are not deployments."""
        rows = []
        if self.scoped and self.cluster and CLUSTER_RE.fullmatch(self.cluster):
            rows.append(self.installation_row())
        return {"account": self.account, "region": self.region, "project": self.project,
                "checked_at": now(), "installations": rows, "errors": self.errors}

    def detail(self, kind, name):
        if kind == "installation":
            if not self.scoped or name != self.cluster:
                raise ValueError("현재 콘솔의 배포 기록에 없는 설치입니다.")
            return self.installation_row(detailed=True)
        if kind not in {"eks", "app-signals", "monitoring", "amp", "amg"}:
            raise ValueError("지원하지 않는 리소스 종류입니다.")
        if kind in {"eks", "app-signals", "monitoring"} and not CLUSTER_RE.fullmatch(name):
            raise ValueError("클러스터 이름이 올바르지 않습니다.")
        if kind in {"amp", "amg"}:
            marker = "amp-workspace-id" if kind == "amp" else "amg-workspace-id"
            if name != self.marker(marker):
                raise ValueError("현재 배포 기록에 없는 워크스페이스입니다.")
            row = self.managed_row(kind, name)
        elif kind == "monitoring":
            if name != self.cluster:
                raise ValueError("현재 배포 기록에 없는 모니터링 구성입니다.")
            row = self.monitoring_row()
        elif kind == "eks":
            row = self.eks_row(name)
        else:
            row = self.signals_row(name)
            if row is None:
                row = self.row(kind, name, name)
                row.update(state="missing", status="설치된 애드온 없음")
            if row["state"] not in {"missing", "unknown"}:
                try:
                    row["workloads"] = [w for w in self.kube.workloads(name, timeout=10) if w["languages"]]
                except READ_ERRORS as error:
                    row["workloads_error"] = redact(str(error))[:300]
                try:
                    client = self.session.client("application-signals", config=CLIENT_CONFIG)
                    end = datetime.now(timezone.utc)
                    row["services"] = []
                    for page in client.get_paginator("list_services").paginate(StartTime=end - timedelta(hours=3), EndTime=end):
                        for item in page.get("ServiceSummaries") or []:
                            attrs = item.get("KeyAttributes") or {}
                            if (attrs.get("Environment") or "").startswith(f"eks:{name}/"):
                                row["services"].append({"name": attrs.get("Name"), "environment": attrs.get("Environment")})
                except AWS_ERRORS as error:
                    row["services_error"] = error_info(error)[1]
        row.update(checked_at=now(), account=self.account, region=self.region)
        return row
