"""Installation operations with preflight, verification and durable results."""
from datetime import datetime, timezone
import functools
import json
import base64
import os
from pathlib import Path
import re
import socket
import subprocess
import shutil
import tempfile
import time
import boto3
from urllib.parse import urlparse
from urllib.request import (HTTPDefaultErrorHandler, HTTPErrorProcessor, HTTPHandler, HTTPRedirectHandler, OpenerDirector,
                            ProxyHandler, Request, UnknownHandler)

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from jobs import redact
from kube import Kube, KubeError, LANG_ANNOTATIONS, SYSTEM_NS
from installations import pod_summary
from storage import ensure_not_shrinking

AWS_CONFIG = Config(connect_timeout=3, read_timeout=8, retries={"total_max_attempts": 2, "mode": "standard"})
ADDON = "amazon-cloudwatch-observability"
RDS_CA_SHA256_ARG = re.compile(r"^ARG RDS_CA_BUNDLE_SHA256=([0-9a-f]{64})$", re.M)
DAILY_IMAGE_PROBE = ("import hashlib, os, daily.reporting_service, daily.adapters; "
                     "print(hashlib.sha256(open('/etc/dbops/tls/rds-global-bundle.pem', 'rb').read()).hexdigest(), os.getuid())")


def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def stamp():
    return datetime.now(timezone.utc).isoformat()


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    temporary.chmod(0o600)
    temporary.replace(path)


def read_json(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}


def discovered_collector_warnings(repo):
    """deploy.sh 의 수집 검증이 남긴 "자동 발견 수집기가 DB 에 접속하지 못함" 경고에서 DB 이름을 뽑는다 (없으면 빈 목록).

    두 가지 줄이 온다: "⚠️ <DB>: 자동 발견 수집기 <Pod>의 …" 와 "⚠️ 자동 발견 수집기가 … : <DB>".
    """
    try:
        lines = (Path(repo) / ".generated" / "discovered-collector-warnings").read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    names = set()
    for line in lines:
        body = line.strip().removeprefix("⚠️").strip()
        if not body:
            continue
        if ": 자동 발견 수집기 " in body:
            names.add(body.split(":", 1)[0].strip())
        elif ": " in body:
            names.add(body.rsplit(": ", 1)[1].strip())
    return sorted(name for name in names if name)


def clear_discovered_collector_warnings(repo):
    """앞선 배포가 남긴 경고 파일을 지운다 (이번 배포가 검증까지 가지 못하면 예전 경고가 이번 것으로 읽히지 않게)."""
    try:
        (Path(repo) / ".generated" / "discovered-collector-warnings").unlink()
    except OSError:
        pass


def discovered_collector_note(repo):
    """→ (결과 표의 경고 한 줄, 요약 뒤에 붙일 문장) 또는 None. 자동 발견 수집기의 접속 실패는 배포를 실패로 만들지 않고 이렇게 남는다."""
    unreachable = discovered_collector_warnings(repo)
    if not unreachable:
        return None
    return ({"name": "자동 발견 수집기", "status": "warning", "detail": "DB 에 접속하지 못함: " + ", ".join(unreachable)[:400]},
            f" · 자동 발견 수집기 {len(unreachable)}개는 DB에 접속하지 못함 (작업 로그의 ⚠️ 줄)")


def rds_ca_bundle_sha256(dockerfile):
    """ai-agent/daily/Dockerfile 이 고정한 RDS CA 번들 SHA-256. 빌드는 다른 번들이면 실패한다."""
    found = RDS_CA_SHA256_ARG.findall(Path(dockerfile).read_text(encoding="utf-8"))
    if len(found) != 1:
        raise ValueError("ai-agent/daily/Dockerfile 에서 RDS CA 번들 SHA-256 고정값(ARG RDS_CA_BUNDLE_SHA256)을 찾지 못했습니다.")
    return found[0]


IMDS_ROOT = "http://169.254.169.254/latest/"       # 고정된 EC2 인스턴스 메타데이터 주소 (http 만 쓴다)


def _imds_open(request, timeout):
    """IMDS 주소의 요청만 연다. file:// 같은 다른 스킴은 처리기를 두지 않아 열 수 없다.

    처리기 구성은 urlopen 기본 opener 에서 http 에 필요한 것만 남긴 것이다(프록시 환경 변수 · 리다이렉트 · HTTP 오류 처리 동일)."""
    if not request.full_url.startswith(IMDS_ROOT):
        raise ValueError("IMDS 주소가 아닙니다")
    opener = OpenerDirector()
    for handler in (ProxyHandler(), UnknownHandler(), HTTPHandler(), HTTPDefaultErrorHandler(), HTTPRedirectHandler(),
                    HTTPErrorProcessor()):
        opener.add_handler(handler)
    return opener.open(request, timeout=timeout)


def host_instance_id():
    """Read only the instance ID from IMDSv2; never retrieve credentials."""
    root = IMDS_ROOT
    with _imds_open(Request(root + "api/token", method="PUT",
                            headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"}), timeout=2) as response:
        token = response.read().decode()
    with _imds_open(Request(root + "meta-data/instance-id",
                            headers={"X-aws-ec2-metadata-token": token}), timeout=2) as response:
        return response.read().decode()


class Operations:
    def __init__(self, session, repo, data, request, kube=None):
        self.session, self.repo, self.data, self.request = session, Path(repo), Path(data), request
        self.region = session.region_name
        self.kube = kube or Kube(str(data), self.region)
        self.clients = {name: session.client(name, config=AWS_CONFIG)
                        for name in ("sts", "eks", "iam", "ec2", "lambda", "bedrock-agentcore-control")}
        self.config = request["config"]
        self.project = self.config["project_name"]
        self.identity = self.clients["sts"].get_caller_identity()
        if self.identity["Account"] != str(self.config["aws_account_id"]) or self.region != self.config["aws_region"]:
            raise ValueError("실행 계정·리전이 설치 설정과 다릅니다. 실행을 중단했습니다.")
        self.account = self.identity["Account"]
        self.result = {"status": "running", "started": stamp(), "checks": [], "resources": [],
                       "addon": request["addon"], "action": request["action"], "summary": ""}

    def step(self, title):
        self.result["stage"] = title
        print(f"[STEP] {title}", flush=True)

    def checked(self, title, detail=""):
        # 같은 점검을 일부러 두 번 하는 단계가 있다(접근 준비의 재확인). 결과 표에는 한 줄만 남긴다.
        entry = {"name": title, "status": "passed", "detail": detail}
        if entry not in self.result["checks"]:
            self.result["checks"].append(entry)
        print(f"[OK] {title}" + (f": {detail}" if detail else ""), flush=True)

    def noted(self, title, detail=""):
        """작업을 실패로 만들지 않는 경고 한 줄 (결과 표에 "경고"로 나온다)."""
        entry = {"name": title, "status": "warning", "detail": detail}
        if entry not in self.result["checks"]:
            self.result["checks"].append(entry)
        print(f"[WARN] {title}" + (f": {detail}" if detail else ""), flush=True)

    def command(self, argv, env=None):
        completed = _run(argv, cwd=self.repo, env={**os.environ, **(env or {})}, check=False)
        if completed.returncode:
            raise RuntimeError(f"설치 명령이 종료 코드 {completed.returncode}로 실패했습니다. 위 로그의 오류를 확인하세요.")

    def base_ready(self, allow_unhealthy=False):
        self.step("기본 설치 상태 확인")
        record = read_json(self.data / "deployed.json")
        if any(record.get(key) != self.config.get(key) for key in ("project_name", "aws_account_id", "aws_region")):
            raise ValueError("이 콘솔의 기본 설치 기록이 없습니다. 기본 배포를 먼저 완료하세요.")
        cluster = self.config["eks"]["cluster_name"]
        info = self.clients["eks"].describe_cluster(name=cluster)["cluster"]
        if info["status"] != "ACTIVE":
            raise ValueError(f"기본 EKS 상태가 {info['status']}입니다. 기본 설치 완료 후 다시 실행하세요.")
        items = json.loads(self.kube.run(cluster, [
            "-n", "db-monitoring", "get", "pods,deployments,statefulsets,daemonsets", "-o", "json",
            "--request-timeout=8s"], timeout=12)).get("items", [])
        summary = pod_summary(items)
        if summary["state"] != "ready":
            detail = f"Pod {summary['ready']}/{summary['total']}"
            if not allow_unhealthy:
                raise ValueError(f"기본 모니터링이 준비되지 않았습니다: {detail}. "
                                 "설치 현황에서 Pod 상태와 기본 배포 로그를 확인하세요.")
            print(f"[WARN] {detail}. 저장된 설정을 다시 적용해 수집기를 복구하고 완료 후 검증합니다.", flush=True)
            self.checked("기본 EKS 접근 확인", cluster)
            return cluster
        self.checked("기본 설치 준비", f"{cluster}, Pod {summary['ready']}/{summary['total']}")
        return cluster

    def cluster_access(self, cluster):
        self.step(f"{cluster}: 클러스터 접근 확인")
        info = self.clients["eks"].describe_cluster(name=cluster)["cluster"]
        if info["status"] != "ACTIVE":
            raise ValueError(f"{cluster} 상태가 {info['status']}입니다.")
        for attempt in range(7):
            try:
                self.kube.run(cluster, ["get", "deployments", "-A", "-o", "name", "--request-timeout=6s"], timeout=10)
                break
            except KubeError as error:
                # EKS access-policy changes propagate asynchronously. Retry a
                # bounded number of times; persistent denial stays a failure.
                if attempt < 6 and any(word in str(error) for word in ("Forbidden", "Unauthorized", "logged in")):
                    print("[WAIT] EKS 접근 권한 반영 대기", flush=True)
                    time.sleep(5)
                    continue
                raise ValueError(f"{cluster}에 설치 호스트가 접근할 수 없습니다. 애드온 화면의 "
                                 f"'클러스터 접근 준비'를 실행하세요. 원인: {error}") from error
        self.checked("Kubernetes API 접근", cluster)
        return info

    def prepare_access(self, cluster):
        """Scope network access to this EC2's SG; preserve all existing rules and policies."""
        self.step(f"{cluster}: 설치 호스트 접근 준비")
        info = self.clients["eks"].describe_cluster(name=cluster)["cluster"]
        mode = (info.get("accessConfig") or {}).get("authenticationMode")
        if mode not in {"API", "API_AND_CONFIG_MAP"}:
            raise ValueError("클러스터의 EKS API 인증이 꺼져 있습니다. EKS 액세스 화면에서 "
                             "'EKS API 및 ConfigMap'을 활성화한 뒤 다시 실행하세요.")
        try:
            instance_id = host_instance_id()
        except (OSError, ValueError) as error:
            raise ValueError("EC2 설치 호스트를 확인할 수 없습니다. 설치 콘솔의 EC2에서 실행해야 합니다.") from error
        ec2, iam, eks = self.clients["ec2"], self.clients["iam"], self.clients["eks"]
        instance = ec2.describe_instances(InstanceIds=[instance_id])["Reservations"][0]["Instances"][0]
        profile_arn = (instance.get("IamInstanceProfile") or {}).get("Arn", "")
        profile = iam.get_instance_profile(InstanceProfileName=profile_arn.rsplit("/", 1)[-1])["InstanceProfile"]
        roles = profile.get("Roles") or []
        if len(roles) != 1 or f":assumed-role/{roles[0]['RoleName']}/" not in self.identity["Arn"]:
            raise ValueError("현재 실행 역할과 설치 호스트 역할이 일치하지 않습니다.")
        principal = roles[0]["Arn"]
        network = info["resourcesVpcConfig"]
        same_vpc = instance["VpcId"] == network["vpcId"]
        if not same_vpc:
            try:
                with socket.create_connection((urlparse(info["endpoint"]).hostname, 443), timeout=3):
                    pass
            except OSError as error:
                raise ValueError("다른 VPC의 클러스터 API에 연결할 수 없습니다. VPC 연결 또는 접근 가능한 "
                                 "엔드포인트를 먼저 구성하세요. 네트워크 설정은 변경하지 않았습니다.") from error
        if same_vpc and network.get("endpointPrivateAccess"):
            group = network["clusterSecurityGroupId"]
            source = instance["SecurityGroups"][0]["GroupId"]
            permission = {"IpProtocol": "tcp", "FromPort": 443, "ToPort": 443,
                          "UserIdGroupPairs": [{"GroupId": source, "Description": f"dbmon-console {self.project} API access"}]}
            try:
                created = ec2.authorize_security_group_ingress(GroupId=group, IpPermissions=[permission])
                rule_ids = [rule["SecurityGroupRuleId"] for rule in created.get("SecurityGroupRules", [])]
            except ClientError as error:
                if error.response["Error"]["Code"] != "InvalidPermission.Duplicate":
                    raise
                rule_ids = []
            self.checked("클러스터 API 네트워크", f"{source} → {group}:443")
        else:
            rule_ids = []
        try:
            eks.describe_access_entry(clusterName=cluster, principalArn=principal)
        except eks.exceptions.ResourceNotFoundException:
            eks.create_access_entry(clusterName=cluster, principalArn=principal, type="STANDARD",
                                    tags={"Project": self.project, "ManagedBy": "dbmon-console"})
        policies = [policy for page in eks.get_paginator("list_associated_access_policies").paginate(
            clusterName=cluster, principalArn=principal) for policy in page["associatedAccessPolicies"]]
        existing = {policy["policyArn"]: policy for policy in policies}
        partition = principal.split(":")[1]
        admin = f"arn:{partition}:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy"
        edit = f"arn:{partition}:eks::aws:cluster-access-policy/AmazonEKSEditPolicy"
        if not any(existing.get(arn, {}).get("accessScope", {}).get("type") == "cluster" for arn in (admin, edit)):
            eks.associate_access_policy(clusterName=cluster, principalArn=principal, policyArn=edit,
                                        accessScope={"type": "cluster"})
        self.checked("설치 호스트 EKS 접근 항목", principal)
        mark = self.data / "cluster-access" / f"{cluster}.json"
        previous = read_json(mark)
        write_json(mark, {"account": self.account, "region": self.region, "cluster": cluster,
                          "principal": principal, "security_group_rules": sorted(set(previous.get("security_group_rules", []) + rule_ids)),
                          "updated": stamp()})
        issuer = info["identity"]["oidc"]["issuer"]
        try:
            iam.get_open_id_connect_provider(OpenIDConnectProviderArn=f"arn:{partition}:iam::{self.account}:oidc-provider/{issuer.removeprefix('https://')}")
        except iam.exceptions.NoSuchEntityException:
            self.command(["eksctl", "utils", "associate-iam-oidc-provider", "--cluster", cluster,
                          "--region", self.region, "--approve"])
        self.checked("IAM OIDC 공급자", cluster)
        for attempt in range(18):
            try:
                self.cluster_access(cluster)
                break
            except (ValueError, KubeError):
                if attempt == 17:
                    raise
                time.sleep(5)
        # Check again after a short interval so one responding API replica does
        # not mark the whole cluster ready during policy propagation.
        time.sleep(5)
        self.cluster_access(cluster)
        self.result["summary"] = f"{cluster}: 클러스터 접근과 OIDC 준비 완료"
        self.result["resources"].append({"kind": "cluster-access", "name": cluster, "state": "ready"})

    def addon_ready(self, cluster):
        addon = self.clients["eks"].describe_addon(clusterName=cluster, addonName=ADDON)["addon"]
        if addon["status"] != "ACTIVE":
            issues = "; ".join(i.get("message", i.get("code", "")) for i in addon.get("health", {}).get("issues", []))
            raise ValueError(f"{cluster}: 애드온 상태 {addon['status']}. {issues}")
        configuration = json.loads(addon.get("configurationValues") or "{}")
        agent_config = configuration.get("agent", {}).get("config")
        enabled = (agent_config or {}).get("logs", {}).get(
            "metrics_collected", {}).get("application_signals")
        # Add-on v5+ enables Signals in its default agent config. A supplied custom
        # agent config must preserve the explicit Signals metrics section.
        if configuration.get("applicationSignals", {}).get("enabled") is False or (
                enabled is None and (agent_config is not None or int(addon["addonVersion"].lstrip("v").split(".")[0]) < 5)):
            raise ValueError(f"{cluster}: 애드온은 ACTIVE이지만 Application Signals 활성 설정이 없습니다. "
                             "기존 애드온 설정을 확인한 뒤 앱 계측을 진행하세요.")
        self.checked("Application Signals 애드온 ACTIVE", f"{cluster}: {addon['addonVersion']}")
        return addon

    def apply_config(self):
        cluster = self.base_ready(allow_unhealthy=True)
        backend = self.config.get("backend") or {}
        if backend.get("type") == "eks":
            raw = self.kube.run(cluster, ["-n", "db-monitoring", "get", "pvc",
                "prometheus-server", "--ignore-not-found", "-o", "json"])
            if raw.strip():
                volume = json.loads(raw)
                requested = (backend.get("eks") or {}).get("prometheus_storage", "100Gi")
                ensure_not_shrinking(volume, requested)
        self.step("저장된 설정 배포")
        clear_discovered_collector_warnings(self.repo)
        self.command(["bash", "deploy.sh", "--config", self.request["config_file"], "--skip-eks"])
        self.base_ready()
        write_json(self.data / "applied-config.json", {"config": self.config, "verified_at": stamp()})
        self.checked("배포 및 수집 검증", "배포 스크립트의 DB 연결·필수 지표 검증 통과")
        self.result["summary"] = "저장된 설정 적용 및 기본 수집 검증 완료"
        # 자동 발견 수집기가 DB 에 접속하지 못한 것은 배포를 실패로 만들지 않는다 (deploy.sh). 대신 결과에 적는다
        note = discovered_collector_note(self.repo)
        if note:
            self.noted(note[0]["name"], note[0]["detail"])
            self.result["summary"] += note[1]

    def central_sync(self):
        # A prior query publication may itself have made an exporter unhealthy.
        # Allow observing/reapplying central configuration while it is repaired.
        cluster = self.base_ready(allow_unhealthy=True)
        self.step("중앙 동기화 " + self.request["action"])
        self.command(["bash", "scripts/central-sync.sh", self.request["action"]],
                     {"AWS_REGION": self.region, "KUBECONFIG": self.kube._config(cluster)})
        self.checked("중앙 동기화", "Job 완료 확인" if self.request["action"] == "sync-now" else "중앙본·수집기 버전 조회")
        self.result["summary"] = "중앙 동기화 완료" if self.request["action"] == "sync-now" else "중앙 동기화 상태 확인 완료"

    def docker_ready(self):
        if not shutil.which("docker"):
            if os.geteuid() != 0 or not shutil.which("dnf"):
                raise ValueError("이 호스트에 Docker가 없습니다. Docker를 설치하거나 미리 빌드한 ECR digest 이미지를 입력하세요.")
            self.command(["dnf", "install", "-y", "docker"])
            self.command(["systemctl", "start", "docker"])
        self.command(["docker", "info", "--format", "{{.OSType}}"])

    def console_repository(self, ecr, name):
        """콘솔이 만든(Project 태그가 같은) ECR 저장소. 없으면 IMMUTABLE·scanOnPush 로 만든다."""
        try:
            repository = ecr.describe_repositories(repositoryNames=[name])["repositories"][0]
        except ecr.exceptions.RepositoryNotFoundException:
            return ecr.create_repository(repositoryName=name, imageTagMutability="IMMUTABLE",
                imageScanningConfiguration={"scanOnPush": True}, tags=[
                    {"Key": "Project", "Value": self.project}, {"Key": "ManagedBy", "Value": "dbmon-console"}])["repository"]
        tags = ecr.list_tags_for_resource(resourceArn=repository["repositoryArn"])["tags"]
        if not any(t["Key"] == "Project" and t["Value"] == self.project for t in tags):
            raise ValueError("기존 이미지 저장소의 소유권을 확인할 수 없어 빌드를 중단했습니다.")
        return repository

    def push_image(self, ecr, folder, ref):
        auth = ecr.get_authorization_token()["authorizationData"][0]
        username, password = base64.b64decode(auth["authorizationToken"]).decode().split(":", 1)
        docker_env = {**os.environ, "DOCKER_CONFIG": str(Path(folder) / "auth")}
        login = subprocess.run(["docker", "login", "--username", username, "--password-stdin",
                                auth["proxyEndpoint"]], input=password.encode(), env=docker_env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if login.returncode:
            raise ValueError("ECR 이미지 업로드 인증에 실패했습니다.")
        self.step("검증한 이미지 업로드")
        self.command(["docker", "push", ref], {"DOCKER_CONFIG": docker_env["DOCKER_CONFIG"]})

    def discovery_image(self):
        self.base_ready()
        self.step("자동 발견 이미지 빌드 도구 확인")
        self.docker_ready()
        ecr = self.session.client("ecr", config=AWS_CONFIG)
        name = self.project + "/discovery-tools"
        repository = self.console_repository(ecr, name)
        uri = repository["repositoryUri"]
        tag = "console-" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        with tempfile.TemporaryDirectory(prefix="discovery-build-", dir=self.data) as directory:
            folder = Path(directory)
            shutil.copy2(self.repo / "auto-discovery" / "Dockerfile", folder / "Dockerfile")
            kubectl = shutil.which("kubectl")
            if not kubectl:
                raise ValueError("설치 호스트에 kubectl이 없습니다.")
            shutil.copy2(kubectl, folder / "kubectl")
            self.step("자동 발견 이미지 빌드 및 도구 실행 검증")
            self.command(["docker", "build", "-t", f"{uri}:{tag}", str(folder)])
            self.command(["docker", "run", "--rm", f"{uri}:{tag}", "-c",
                          'aws --version && kubectl version --client=true && jq --version && python3 -c "import yaml" && command -v envsubst && command -v sha1sum'])
            self.push_image(ecr, folder, f"{uri}:{tag}")
        image = ecr.describe_images(repositoryName=name, imageIds=[{"imageTag": tag}])["imageDetails"][0]
        ref = f"{uri}@{image['imageDigest']}"
        write_json(self.data / "discovery-image.json", {"image": ref, "built_at": stamp()})
        self.checked("UID 1000 도구 실행 및 이미지 digest", ref)
        self.result["resources"].append({"kind": "image", "name": ref, "state": "ready"})
        self.result["summary"] = "자동 발견 이미지 준비 완료. 애드온으로 돌아가 켜기와 이미지 설정을 저장한 뒤 적용하세요."

    def daily_reporting_image(self):
        """일일 보고 수집기 이미지: 빌드 문맥은 저장소 루트 ai-agent/, Dockerfile 은 ai-agent/daily/Dockerfile."""
        self.base_ready()
        context = self.repo.parent / "ai-agent"
        dockerfile = context / "daily" / "Dockerfile"
        if not dockerfile.is_file():
            raise ValueError("ai-agent/daily/Dockerfile 이 없습니다. 설치 폴더 옆에 저장소 루트 ai-agent/ 가 있는 릴리스에서 실행하세요.")
        expected = rds_ca_bundle_sha256(dockerfile)
        self.step("일일 보고 수집기 이미지 빌드 도구 확인")
        self.docker_ready()
        ecr = self.session.client("ecr", config=AWS_CONFIG)
        name = self.project + "/daily-reporting"
        repository = self.console_repository(ecr, name)
        if repository.get("imageTagMutability") != "IMMUTABLE":
            raise ValueError(f"이미지 저장소 {name} 의 태그가 불변(IMMUTABLE)이 아니어서 빌드를 중단했습니다.")
        uri = repository["repositoryUri"]
        tag = "console-" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        self.step("일일 보고 수집기 이미지 빌드 (RDS CA 번들 SHA-256 대조 포함)")
        self.command(["docker", "build", "-f", str(dockerfile), "-t", f"{uri}:{tag}", str(context)])
        self.step("이미지의 RDS CA 번들·실행 사용자·진입점 확인")
        probe = subprocess.run(["docker", "run", "--rm", "--entrypoint", "python3", f"{uri}:{tag}", "-c", DAILY_IMAGE_PROBE],
                               capture_output=True, text=True, check=False)
        if probe.returncode or probe.stdout.split() != [expected, "10001"]:
            raise ValueError("빌드한 이미지의 RDS CA 번들 SHA-256 또는 실행 사용자(10001)가 기대값과 다릅니다. "
                             f"기대 {expected}, 확인 결과 {redact(probe.stdout.strip() or probe.stderr.strip())[:200]}")
        self.command(["docker", "run", "--rm", f"{uri}:{tag}", "--help"])
        with tempfile.TemporaryDirectory(prefix="daily-reporting-build-", dir=self.data) as directory:
            self.push_image(ecr, directory, f"{uri}:{tag}")
        image = ecr.describe_images(repositoryName=name, imageIds=[{"imageTag": tag}])["imageDetails"][0]
        ref = f"{uri}@{image['imageDigest']}"
        write_json(self.data / "daily-reporting-image.json",
                   {"image": ref, "built_at": stamp(), "rds_ca_bundle_sha256": expected})
        self.checked("RDS CA 번들 SHA-256 대조", expected)
        self.checked("비루트(10001) 실행 및 이미지 digest", ref)
        self.result["resources"].append({"kind": "image", "name": ref, "state": "ready"})
        self.result["summary"] = "일일 보고 수집기 이미지 준비 완료. 애드온으로 돌아가 켜기와 이미지 설정을 저장한 뒤 적용하세요."

    def discovery_run(self):
        cluster = self.base_ready()
        self.step("자동 발견 CronJob 확인")
        raw = self.kube.run(cluster, ["-n", "db-monitoring", "get", "cronjob", "db-discovery",
                                      "--ignore-not-found", "-o", "json"])
        if not raw.strip():
            raise ValueError("자동 발견이 아직 설치되지 않았습니다. 켜기와 이미지를 저장하고 '저장된 설정 적용'을 먼저 실행하세요.")
        cron = json.loads(raw)
        if cron["metadata"].get("labels", {}).get("managed-by") != "auto-discovery":
            raise ValueError("이 플랫폼이 설치한 자동 발견 CronJob이 아닙니다.")
        if cron["spec"].get("suspend"):
            raise ValueError("자동 발견이 일시 중지돼 있습니다. 이미지·권한·설치 로그를 확인하고 설정을 적용하세요.")
        name = "console-discovery-" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        self.kube.run(cluster, ["-n", "db-monitoring", "create", "job", name, "--from=cronjob/db-discovery"])
        self.step("자동 발견 실행 및 완료 확인")
        seen = {}
        for attempt in range(120):
            job = json.loads(self.kube.run(cluster, ["-n", "db-monitoring", "get", "job", name, "-o", "json"]))
            conditions = job.get("status", {}).get("conditions", [])
            done = next((c for c in conditions if c.get("status") == "True" and c["type"] in {"Complete", "Failed"}), None)
            if done:
                try:
                    print(self.kube.run(cluster, ["-n", "db-monitoring", "logs", f"job/{name}",
                                                 "--all-containers=true", "--pod-running-timeout=3s"], timeout=10), flush=True)
                except KubeError as error:
                    print(f"[WARN] 실행 로그 조회 실패: {error}", flush=True)
                    print(self.kube.run(cluster, ["-n", "db-monitoring", "get", "events",
                                                 f"--field-selector=involvedObject.name={name}",
                                                 "--sort-by=.lastTimestamp"], timeout=10), flush=True)
                if done["type"] == "Failed":
                    raise ValueError(f"자동 발견 Job 실패: {done.get('reason', '')} {done.get('message', '')}. 위 로그의 계정·DB 오류를 확인하세요.")
                self.checked("자동 발견 Job 완료", name)
                self.step("자동 등록 수집기 준비 확인")
                deployments = json.loads(self.kube.run(cluster, ["-n", "db-monitoring", "get", "deployments",
                    "-l", "managed-by=auto-discovery", "-o", "json"]))["items"]
                for deployment in deployments:
                    exporter = deployment["metadata"]["name"]
                    if not deployment.get("spec", {}).get("replicas", 1):
                        raise ValueError(f"자동 등록 수집기 {exporter}의 복제본이 0개입니다.")
                    self.kube.run(cluster, ["-n", "db-monitoring", "rollout", "status",
                                           f"deployment/{exporter}", "--timeout=240s"], timeout=250)
                    self.checked("자동 등록 수집기 준비", exporter)
                self.result["summary"] = f"자동 발견 완료 · 자동 등록 수집기 {len(deployments)}개 준비 확인. 최신 DB 지표는 Grafana에서 확인하세요."
                self.result["resources"].append({"kind": "discovery-job", "name": name, "state": "ready"})
                return
            self.discovery_progress(cluster, name, seen)
            time.sleep(5)
        raise ValueError(f"자동 발견 완료 확인 시간이 초과됐습니다. Job {name}의 실행 로그를 확인하세요.")

    def discovery_progress(self, cluster, name, seen):
        """Persist live Pod output in the console job log, including retry Pods."""
        try:
            pods = json.loads(self.kube.run(cluster, ["-n", "db-monitoring", "get", "pods",
                "-l", f"job-name={name}", "-o", "json"], timeout=10))["items"]
            for pod in pods:
                pod_name = pod["metadata"]["name"]
                if pod.get("status", {}).get("phase") == "Pending":
                    statuses = pod.get("status", {}).get("containerStatuses", [])
                    reasons = [s.get("state", {}).get("waiting", {}).get("reason", "") for s in statuses]
                    state = ", ".join(filter(None, reasons)) or "스케줄·이미지 준비 중"
                    if seen.get(pod_name) != state:
                        print(f"[WAIT] {pod_name}: {state}", flush=True)
                        seen[pod_name] = state
                    continue
                text = self.kube.run(cluster, ["-n", "db-monitoring", "logs", pod_name,
                    "--all-containers=true", "--pod-running-timeout=3s"], timeout=10)
                before = seen.get(pod_name, "")
                delta = text[len(before):] if text.startswith(before) else text
                if delta:
                    print(f"[POD {pod_name}]\n{delta}", flush=True)
                    seen[pod_name] = text
        except KubeError as error:
            message = str(error)
            if seen.get("read_error") != message:
                print(f"[WARN] 실행 중 로그 조회: {message}", flush=True)
                seen["read_error"] = message

    def ai(self):
        self.result["changes_started"] = False
        self.base_ready()
        self.step("AI 에이전트 사전 조건 확인")
        harness = self.request["harness_id"]
        if f":{self.region}:{self.account}:runtime/" not in harness:
            raise ValueError("이 설치 계정·리전에 배포한 AgentCore Runtime ARN을 입력하세요.")
        runtime = self.clients["bedrock-agentcore-control"].get_agent_runtime(agentRuntimeId=harness.rsplit("/", 1)[1])
        if runtime["status"] != "READY":
            raise ValueError(f"AgentCore Runtime 상태가 {runtime['status']}입니다. READY가 된 뒤 다시 실행하세요.")
        from addons import HARNESS_MANAGED, harness_managed
        if harness_managed(self.clients["bedrock-agentcore-control"], harness):
            raise ValueError(HARNESS_MANAGED)
        self.checked("AgentCore Runtime 준비", harness)
        try:
            self.clients["iam"].get_role(RoleName="aiops-lambda-role")
        except self.clients["iam"].exceptions.NoSuchEntityException as error:
            raise ValueError("aiops-lambda-role IAM 역할이 없습니다. AI 에이전트 설치 안내의 Lambda 실행 역할을 먼저 준비하세요.") from error
        self.checked("Lambda 실행 역할", "aiops-lambda-role")
        mark = self.repo / ".generated" / "console-ai-owner"
        owner = f"{self.account}|{self.region}|{self.project}"
        if mark.exists() and (mark.is_symlink() or mark.read_text().strip() != owner):
            raise ValueError("이 작업 폴더는 다른 프로젝트의 AI 소유권 기록을 가지고 있습니다.")
        from ai_ownership import OwnerGuard
        guard = OwnerGuard(self.session, self.region, self.account, self.project)
        guard.check()
        self.checked("AI 리소스 소유권", "기존 공유·다른 설치 리소스 없음")
        self.step("AI 에이전트 설치")
        env = {"HARNESS_ID": harness, "OPERATION_MODE": self.request["operation_mode"],
               "AI_TRIGGER_POLICY_REQUIRED": "false", "ALLOW_IAM_POLICY_ATTACH": "true",
               "INSTALLER_PROJECT_NAME": self.project}
        declared_model = runtime.get("environmentVariables", {}).get("PRIMARY_MODEL_ID", "").strip()
        if declared_model:
            # The external Runtime chooses its model. Keep report metadata and
            # deployment validation aligned with that declared model.
            env["PRIMARY_MODEL_ID"] = declared_model
            self.checked("Runtime 선언 모델", declared_model)
        topic = self.repo / ".generated" / "sns-topic-arn"
        if topic.exists():
            env["ALERT_SNS_TOPIC_ARN"] = topic.read_text().strip()
        client = self.clients["lambda"]
        mark.parent.mkdir(exist_ok=True)
        self.result["changes_started"] = True
        mark.write_text(owner + "\n")
        self.command(["bash", "ai-agent/setup/deploy.sh", "prod", self.region], env)
        function = client.get_function_configuration(FunctionName="aiops-invoke-harness")
        if function.get("State") != "Active" or function.get("LastUpdateStatus") != "Successful":
            raise ValueError("Lambda가 아직 Active/Successful 상태가 아닙니다.")
        if function.get("Environment", {}).get("Variables", {}).get("HARNESS_ID") != harness:
            raise ValueError("Lambda의 AgentCore 연결 설정이 요청한 ARN과 다릅니다.")
        if function.get("Environment", {}).get("Variables", {}).get("OPERATION_MODE") != self.request["operation_mode"]:
            raise ValueError("Lambda의 실행 모드가 요청한 선택값과 다릅니다.")
        self.checked("Lambda 준비 및 AgentCore 연결 설정", "aiops-invoke-harness")
        self.result["summary"] = "AI 에이전트 설치 완료. 실제 진단 요청의 처리 결과는 별도로 확인하세요."

    def verify_accounts(self):
        self.step("추가 계정 조회 권한 확인")
        accounts = self.config.get("monitoring", {}).get("auto_discovery", {}).get("accounts") or []
        if not accounts:
            raise ValueError("등록된 대상 계정이 없습니다. 멀티 계정 카드에서 계정·역할·리전을 저장하세요.")
        cluster = self.base_ready()
        try:
            service_account = json.loads(self.kube.run(cluster, [
                "-n", "db-monitoring", "get", "serviceaccount", "db-discovery-sa", "-o", "json"]))
        except KubeError as error:
            raise ValueError("자동 발견 실행 역할이 아직 없습니다. 자동 발견을 현재 계정에서 먼저 설치한 뒤 추가 계정을 연결하세요.") from error
        role_arn = service_account["metadata"].get("annotations", {}).get("eks.amazonaws.com/role-arn", "")
        if not role_arn.startswith(f"arn:aws:iam::{self.account}:role/{self.project}-"):
            raise ValueError("현재 설치의 자동 발견 실행 역할을 확인할 수 없습니다.")
        # Use the same IRSA principal as the scheduled discovery job. Neither the
        # short-lived Kubernetes token nor the returned credentials are logged.
        token = self.kube.run(cluster, ["-n", "db-monitoring", "create", "token", "db-discovery-sa",
                                       "--audience=sts.amazonaws.com", "--duration=15m"]).strip()
        credentials = self.clients["sts"].assume_role_with_web_identity(
            RoleArn=role_arn, RoleSessionName="dbmon-discovery-verify", WebIdentityToken=token,
            DurationSeconds=900)["Credentials"]
        discovery_session = boto3.Session(
            aws_access_key_id=credentials["AccessKeyId"], aws_secret_access_key=credentials["SecretAccessKey"],
            aws_session_token=credentials["SessionToken"], region_name=self.region)
        discovery_sts = discovery_session.client("sts", config=AWS_CONFIG)
        self.checked("자동 발견 실행 역할", role_arn)
        for account in accounts:
            role = account.get("role_arn")
            target_session = discovery_session
            if role:
                response = discovery_sts.assume_role(
                    RoleArn=role, RoleSessionName="dbmon-console-verify", DurationSeconds=900,
                    ExternalId=account.get("external_id") or f"db-monitoring-{account['account_id']}")
                credentials = response["Credentials"]
                target_session = boto3.Session(
                    aws_access_key_id=credentials["AccessKeyId"], aws_secret_access_key=credentials["SecretAccessKey"],
                    aws_session_token=credentials["SessionToken"])
            identity = target_session.client("sts", region_name=self.region, config=AWS_CONFIG).get_caller_identity()
            if identity["Account"] != account["account_id"]:
                raise ValueError("대상 역할의 계정이 등록한 계정 ID와 다릅니다.")
            for region in account["regions"]:
                rds = target_session.client("rds", region_name=region, config=AWS_CONFIG)
                cache = target_session.client("elasticache", region_name=region, config=AWS_CONFIG)
                db_count = sum(len(p["DBInstances"]) for p in rds.get_paginator("describe_db_instances").paginate())
                cache_count = sum(len(p["CacheClusters"]) for p in cache.get_paginator("describe_cache_clusters").paginate())
                self.checked("대상 계정 조회", f"{account['account_id']} · {region} · RDS {db_count} · 캐시 {cache_count}")
        write_json(self.data / "verified-accounts.json", {"accounts": accounts, "verified_at": stamp()})
        self.result["summary"] = "자동 발견 실행 역할로 대상 계정·AWS 리소스 조회 확인 완료. DB 통신·자격 증명·자동 발견 적용은 별도로 확인하세요."

    def signals(self):
        self.base_ready()
        clusters = self.request["clusters"]
        for cluster in clusters:
            self.cluster_access(cluster)
        action = self.request["action"]
        env = {"PROJECT_NAME": self.project, "AWS_REGION": self.region, "CONFIG_FILE": self.request["config_file"]}
        self.step("Application Signals 설치 계획" if action == "dry-run" else "Application Signals 설치")
        self.command(["bash", "app-signals/deploy-app-signals.sh"] +
                     (["--dry-run"] if action == "dry-run" else []) + clusters, env)
        if action != "dry-run":
            for cluster in clusters:
                addon = self.addon_ready(cluster)
                self.kube.run(cluster, ["-n", "amazon-cloudwatch", "rollout", "status",
                                       "daemonset/cloudwatch-agent", "--timeout=180s"], timeout=190)
                self.checked("CloudWatch Agent 준비", cluster)
                self.result["resources"].append({"kind": "app-signals", "name": cluster,
                                                 "state": "ready", "version": addon["addonVersion"]})
        self.result["summary"] = "설치 계획 확인 완료" if action == "dry-run" else "애드온 설치 확인 완료. 앱 등록에서 계측할 앱을 선택하세요."

    def instrument(self):
        cluster, workload = self.request["cluster"], self.request["workload"]
        self.cluster_access(cluster)
        self.addon_ready(cluster)
        kind, namespace, name, language = (workload.get(key) for key in ("kind", "namespace", "name", "language"))
        if namespace in SYSTEM_NS:
            raise ValueError("시스템·모니터링 네임스페이스는 앱 계측 대상이 아닙니다.")
        self.step(f"{namespace}/{name}: 계측 설정 적용")
        self.kube.set_language(cluster, kind, namespace, name, language or None)
        self.step("앱 롤아웃과 SDK 주입 확인")
        self.kube.run(cluster, ["-n", namespace, "rollout", "status", f"{kind}/{name}", "--timeout=240s"], timeout=250)
        resource = json.loads(self.kube.run(cluster, ["-n", namespace, "get", kind, name, "-o", "json"]))
        spec = resource["spec"]
        desired = spec.get("replicas", (resource.get("status") or {}).get("desiredNumberScheduled", 0))
        selectors = [f"{key}={value}" for key, value in spec["selector"].get("matchLabels", {}).items()]
        for expression in spec["selector"].get("matchExpressions", []):
            key, op, values = expression["key"], expression["operator"], expression.get("values", [])
            selectors.append(f"{key} {'in' if op == 'In' else 'notin'} ({','.join(values)})"
                             if op in {"In", "NotIn"} else key if op == "Exists" else f"!{key}")
        if not selectors:
            raise ValueError("워크로드의 Pod 선택 조건이 비어 있어 SDK 검증을 중단했습니다.")
        selector = ",".join(selectors)
        pods = json.loads(self.kube.run(cluster, ["-n", namespace, "get", "pods", "-l", selector, "-o", "json"]))["items"]
        pods = [pod for pod in pods if not pod["metadata"].get("deletionTimestamp")]
        verification = []
        for pod in pods:
            names = [container["name"] for container in pod["spec"].get("initContainers", [])]
            injected = [lang for lang in LANG_ANNOTATIONS
                        if any(lang in init and "instrumentation" in init for init in names)]
            ready = any(c.get("type") == "Ready" and c.get("status") == "True"
                        for c in pod.get("status", {}).get("conditions", []))
            if not ready or (language and language not in injected) or (not language and injected):
                raise ValueError(f"{pod['metadata']['name']}: SDK 주입 또는 준비 상태를 확인하지 못했습니다. "
                                 f"Ready={ready}, SDK={','.join(injected) or '없음'}. Pod 이벤트·애드온 상태·앱 이미지의 지원 언어를 확인하세요.")
            verification.append({"name": pod["metadata"]["name"], "ready": ready, "languages": injected})
        if desired and len(pods) < desired:
            raise ValueError(f"검증할 앱 Pod가 부족합니다: {len(pods)}/{desired}")
        self.checked("앱 롤아웃", f"{namespace}/{name}: {len(pods)}/{desired}")
        if pods:
            self.checked("SDK 주입" if language else "SDK 해제", language or "계측 해제")
        state = "ready" if pods else "waiting"
        self.result["resources"].append({"kind": "app", "cluster": cluster, "namespace": namespace,
                                         "name": name, "language": language, "state": state, "pods": verification})
        self.result["summary"] = (f"{namespace}/{name}: 계측 등록 완료. 앱에 요청을 보내면 서비스 보고를 확인할 수 있습니다."
                                  if language and pods else f"{namespace}/{name}: 계측 해제 완료."
                                  if pods else f"{namespace}/{name}: 설정 저장 완료. 앱 복제본이 0개여서 SDK 확인은 실행 후 진행합니다.")

    def execute(self):
        addon, action = self.request["addon"], self.request["action"]
        if addon == "app-signals" and action == "prepare-access":
            for cluster in self.request["clusters"]:
                self.prepare_access(cluster)
        elif addon == "app-signals" and action in {"deploy", "dry-run"}:
            self.signals()
        elif addon == "app-registration":
            self.instrument()
        elif addon == "central-sync":
            self.central_sync()
        elif addon == "auto-discovery" and action == "build-image":
            self.discovery_image()
        elif addon == "auto-discovery" and action == "run-now":
            self.discovery_run()
        elif addon == "daily-reporting" and action == "build-image":
            self.daily_reporting_image()
        elif addon in {"custom-metrics", "network", "auto-discovery", "daily-reporting", "base-config"} and action == "apply":
            self.apply_config()
        elif addon == "ai-agent" and action == "deploy":
            self.ai()
        elif addon == "multi-account" and action == "verify":
            self.verify_accounts()
        else:
            raise ValueError("지원하지 않는 설치 작업입니다.")
        self.result.update(status="succeeded", ended=stamp())
        return self.result
