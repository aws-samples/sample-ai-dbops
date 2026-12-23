#!/usr/bin/env python3
"""DB 모니터링 플랫폼 설치 콘솔 (BFF). 화면: web/ (React + Cloudscape, Vite 빌드 결과 web/dist).

CloudFormation으로 만든 CloudFront 주소 또는 SSM 포트 포워딩으로 브라우저에서 엽니다(console/QUICK_START.md).
이 콘솔이 하는 일: 계정 안의 DB·네트워크 고르기 → config 만들기 → deploy.sh(dry-run/배포) · 애드온 · 앱 등록 · 정리.

보안
  - 기본은 127.0.0.1. CloudFront 모드는 프라이빗 호스트에서 origin secret과 Host를 검사
  - 모든 /api는 X-Console-Token + Host/Origin 검사. CloudFront는 viewer IP를 별도로 제한
  - 명령은 정해 둔 인자 배열만 실행(셸 없음). 파괴적 작업은 프로젝트 이름을 다시 입력해야 실행
  - Secrets Manager 값은 읽지 않는다(목록만). 화면에서 받은 DB 관리자 암호는 작업 환경 변수로만 넘기고 저장·기록하지 않는다
  - AWS 호출은 이 호스트의 자격 증명(인스턴스 역할 또는 AWS_PROFILE)

실행: ./console/run.sh [--port 8800] [--open]
"""
import argparse
from contextlib import contextmanager
import fcntl
import ipaddress
import json
import os
import re
import secrets
import signal
import sys
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import boto3
import yaml
from botocore.exceptions import BotoCoreError, ClientError

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE / "lib"))
import addons  # noqa: E402
import configgen  # noqa: E402
import inventory  # noqa: E402
import installations  # noqa: E402
from operations import clear_discovered_collector_warnings, discovered_collector_note, read_json, write_json  # noqa: E402
from storage import ensure_not_shrinking  # noqa: E402
from jobs import Jobs  # noqa: E402
from kube import SYSTEM_NS, Kube, KubeError  # noqa: E402
from edge_access import PublicEntry  # noqa: E402

DATA = Path(os.environ.get("CONSOLE_DATA_DIR") or (REPO / ".console"))
DRAFT = DATA / "draft.json"
CONFIG = DATA / "config.yaml"           # deploy.sh --config 로 넘기는 파일
STATIC_DIR = HERE / "web" / "dist"
TOKEN = os.environ.get("CONSOLE_TOKEN") or secrets.token_urlsafe(24)
# 토큰 파일이 있으면 요청마다 읽는다(open-console.sh가 열 때마다 새 토큰으로 바꾼다). 없으면 시작할 때 만든 TOKEN
TOKEN_FILE = os.environ.get("CONSOLE_TOKEN_FILE")
PUBLIC = PublicEntry.load(os.environ["CONSOLE_PUBLIC_CONFIG"]) if os.environ.get("CONSOLE_PUBLIC_CONFIG") else None
# 바인드 주소. 모든 인터페이스(0.0.0.0)는 공개 진입점 설정(CONSOLE_PUBLIC_CONFIG)이 있을 때만 쓴다 — 기본은 루프백
ALL_INTERFACES = str(ipaddress.IPv4Address(0))
LOOPBACK = "127.0.0.1"
OWNED_EKS = DATA / "eks-created-by-console"     # 콘솔이 '새로 만들기'로 만든 클러스터 (cluster|region|account)
DEPLOYED = DATA / "deployed.json"               # 마지막으로 배포를 시작한 프로젝트·리전·계정
MAX_BODY = 64 * 1024
TOOLS = ["aws", "kubectl", "eksctl", "helm", "python3", "jq", "yq", "dbops-mysql", "psql", "sqlcmd", "redis-cli"]
REQUIRED_TOOLS = {"aws", "kubectl", "eksctl", "helm", "python3", "jq"}
STATIC_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".woff2": "font/woff2",
                ".woff": "font/woff", ".png": "image/png", ".ico": "image/x-icon"}
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                               "img-src 'self' data:; font-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
                               "base-uri 'none'; form-action 'none'",
}
ERRORS = (BotoCoreError, ClientError)
MUTATION_LOCK = threading.RLock()


def session():
    region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
    d = load_draft()
    return boto3.Session(profile_name=os.environ.get("AWS_PROFILE") or None, region_name=d.get("aws_region") or region)


def load_draft():
    try:
        with open(DRAFT, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = configgen.default_draft()
    if not d.get("aws_region"):
        d["aws_region"] = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or ""
    return d


def save_draft(d):
    DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = DRAFT.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, DRAFT)


def example_config():
    with open(REPO / "config.example.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


def generated(name):
    try:
        return (REPO / ".generated" / name).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def render_config(draft):
    """draft → config dict. 이미 배포한 AMP·AMG가 있으면 그 ID를 넣어 다시 배포해도 새로 만들지 않게 한다."""
    cfg = configgen.build(draft, example_config())
    amp, amg = generated("amp-workspace-id"), generated("amg-workspace-id")
    # .generated 의 ID는 같은 프로젝트·리전·계정으로 배포했을 때만 재사용한다(설정을 바꾼 뒤 남의 워크스페이스를 넘기지 않게)
    try:
        prev = json.loads(DEPLOYED.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        prev = {}
    if any(prev.get(k) != draft.get(k) for k in ("project_name", "aws_region", "aws_account_id")) \
            or (draft.get("backend") or {}).get("type", "eks") != "managed":
        amp = amg = None
    if amp:
        cfg["amp"]["existing_workspace_id"] = amp
    if amg:
        cfg["grafana"]["existing_workspace_id"] = amg
    ad = (draft.get("addons") or {}).get("auto-discovery") or {}
    if ad:
        cfg["monitoring"].setdefault("auto_discovery", {})
        cfg["monitoring"]["auto_discovery"]["enabled"] = bool(ad.get("enabled"))
        cfg["monitoring"]["auto_discovery"]["image"] = ad.get("image") or ""
        if "accounts" in ad:
            cfg["monitoring"]["auto_discovery"]["accounts"] = ad["accounts"]
        if "enabled_engines" in ad:
            cfg["monitoring"]["auto_discovery"]["enabled_engines"] = ad["enabled_engines"]
        # 지워진 DB 의 수집기 정리. 콘솔에서는 기본으로 켠다: 꺼 두면 AWS 에서 지운 DB 의 수집기가 남아 화면과 경보에
        # "연결 실패" 로 계속 나온다 (2026-12-04 실환경). discovery.sh 는 자기가 만든 수집기만, NotFound 를 두 번 연속
        # 확인했을 때만 지운다. 카드의 토글로 끌 수 있다.
        cfg["monitoring"]["auto_discovery"]["auto_cleanup"] = ad.get("auto_cleanup", True) is not False
    daily = (draft.get("addons") or {}).get("daily-reporting") or {}
    if daily:
        # storage_class·state_size 는 config.example.yaml 기본값(gp3, 1Gi)을 그대로 쓴다
        cfg["monitoring"].setdefault("daily_reporting", {})
        cfg["monitoring"]["daily_reporting"]["enabled"] = bool(daily.get("enabled"))
        cfg["monitoring"]["daily_reporting"]["image"] = daily.get("image") or ""
    return cfg


def assert_deployment_target(draft):
    """One console owns one deployment state directory; do not mix targets."""
    try:
        previous = json.loads(DEPLOYED.read_text(encoding="utf-8"))
    except FileNotFoundError:
        previous = {}
    except (OSError, ValueError) as error:
        raise ValueError("기존 배포 기록을 읽을 수 없습니다. 기록을 복구한 뒤 진행하세요.") from error
    if not isinstance(previous, dict):
        raise ValueError("기존 배포 기록 형식이 올바르지 않습니다.")
    if previous:
        # Older releases stored only account/region/project. The last generated
        # config supplies the cluster/backend until the next accepted deployment.
        try:
            old_config = yaml.safe_load(CONFIG.read_text(encoding="utf-8")) or {}
        except FileNotFoundError:
            old_config = {}
        except (OSError, yaml.YAMLError) as error:
            raise ValueError("기존 배포 설정을 읽을 수 없습니다.") from error
        if not isinstance(old_config, dict):
            raise ValueError("기존 배포 설정 형식이 올바르지 않습니다.")
        expected = {k: previous.get(k) for k in ("project_name", "aws_region", "aws_account_id")}
        expected["cluster_name"] = previous.get("cluster_name") or (old_config.get("eks") or {}).get("cluster_name")
        expected["backend"] = previous.get("backend") or (old_config.get("backend") or {}).get("type")
        actual = {k: draft.get(k) for k in ("project_name", "aws_region", "aws_account_id")}
        actual.update(cluster_name=(draft.get("eks") or {}).get("cluster_name"),
                      backend=(draft.get("backend") or {}).get("type", "eks"))
        if any(value is not None and actual.get(key) != value for key, value in expected.items()):
            raise ValueError("설치된 프로젝트·계정·리전·EKS·백엔드는 바로 바꿀 수 없습니다. 기존 설정으로 정리를 완료한 뒤 새로 배포하세요.")
    elif OWNED_EKS.exists() and not owned_eks(draft):
        raise ValueError("이 콘솔이 만든 EKS가 남아 있습니다. 기존 EKS를 정리하거나 별도 설치 콘솔을 사용하세요.")


def write_config(draft):
    errs = configgen.validate(draft)
    if errs:
        raise ValueError("설정 오류: " + "; ".join(f"{e['field']}: {e['message']}" for e in errs[:5]))
    assert_deployment_target(draft)
    DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    CONFIG.write_text(configgen.to_yaml(render_config(draft)), encoding="utf-8")
    os.chmod(CONFIG, 0o600)
    return str(CONFIG)


def which(t):
    return any(os.access(os.path.join(p, t), os.X_OK) for p in os.environ.get("PATH", "").split(os.pathsep))


JOBS = Jobs(str(DATA), str(REPO))
KUBE = None


def kube():
    global KUBE
    if KUBE is None or KUBE.region != session().region_name:
        KUBE = Kube(str(DATA), session().region_name)
    return KUBE


def owned_eks(d):
    """이 콘솔이 '새로 만들기'로 만든 클러스터인가 (표시 파일의 cluster|region|account가 지금 설정과 같을 때만)."""
    try:
        return OWNED_EKS.read_text(encoding="utf-8").strip() == f"{d['eks']['cluster_name']}|{d['aws_region']}|{d['aws_account_id']}"
    except OSError:
        return False


def eks_active(d):
    try:
        status = session().client("eks").describe_cluster(name=d["eks"]["cluster_name"])["cluster"]["status"]
    except ClientError as error:
        if error.response["Error"]["Code"] == "ResourceNotFoundException":
            return False
        raise
    if status != "ACTIVE":
        raise ValueError(f"EKS 클러스터 상태가 {status}입니다. 작업이 끝난 뒤 다시 확인하세요.")
    return True


def base_installed(d, active=None):
    """이 설정의 기본 설치가 끝나 있는가: 마지막으로 검증까지 끝낸 적용 기록이 같은 프로젝트·계정·리전·EKS 의 것이고 그 EKS 가 ACTIVE.

    참이면 마법사 5단계의 버튼은 '배포' 대신 '변경 적용'이 되고, 애드온 카드의 '저장된 설정 적용'과 같은 작업을 실행한다.
    active 는 이미 조회한 EKS 상태(ACTIVE 여부). 넘기지 않으면 여기서 조회한다."""
    applied = (read_json(DATA / "applied-config.json") or {}).get("config") or {}
    if not isinstance(applied, dict) or not applied.get("project_name"):
        return False
    if any(applied.get(k) != d.get(k) for k in ("project_name", "aws_region", "aws_account_id")):
        return False
    if (applied.get("eks") or {}).get("cluster_name") != (d.get("eks") or {}).get("cluster_name"):
        return False
    if active is None:
        try:
            active = eks_active(d)
        except (ValueError, *ERRORS):
            return False
    return bool(active)


def preflight(d):
    """배포 전 확인 — deploy.sh가 중간에 실패할 것을 미리 막는다. [{severity: error|warning, message}]"""
    invalid = configgen.validate(d)
    if invalid:
        return [{"severity": "error", **e} for e in invalid]
    issues = []
    if (d.get("backend") or {}).get("type") == "managed":
        groups = inventory.identity_center_groups(session())
        if groups.get("error"):
            issues.append({"severity": "error", "message": groups["error"]})
        elif not groups["enabled"]:
            issues.append({"severity": "error", "message":
                           "AMP + AMG 배포에는 이 계정의 IAM Identity Center가 필요합니다. "
                           "Identity Center를 구성하고 관리자 그룹을 선택하세요."})
        else:
            known = {group["id"] for group in groups["groups"]}
            selected = {group for role in ("admin_groups", "editor_groups", "viewer_groups")
                        for group in (d.get("grafana") or {}).get(role, [])}
            if selected - known:
                issues.append({"severity": "error", "message":
                               "선택한 Grafana 그룹을 현재 Identity Center에서 찾지 못했습니다. 그룹 목록을 다시 불러오세요."})
        if issues:
            return issues
    active = eks_active(d) if d["eks"].get("mode") == "create" else False
    if d["eks"].get("mode") == "create" and not active:
        try:
            choices = inventory.eks_options(session(), d["eks"].get("subnet_ids") or [], d["eks"].get("vpc_id") or "")
            issues.extend({"severity": "error", **e} for e in inventory.validate_eks_options(d, choices))
        except (*ERRORS, ValueError) as e:
            issues.append({"severity": "error", "message": f"EKS 생성 옵션을 확인하지 못했습니다. 목록을 다시 불러오세요: {e}"})
    if d["eks"].get("mode") == "create" and active and not owned_eks(d):
        issues.append({"severity": "error", "message":
                       f"이름이 같은 EKS 클러스터 {d['eks']['cluster_name']}가 이미 있습니다(이 콘솔이 만든 것이 아님). "
                       "다른 이름을 쓰거나 '기존 클러스터 사용'을 고르세요 — '새로 만들기'로 두면 정리할 때 그 클러스터를 지우게 됩니다."})
    if d["eks"].get("mode") == "create" and active and owned_eks(d):
        try:
            eks = session().client("eks")
            cluster = eks.describe_cluster(name=d["eks"]["cluster_name"])["cluster"]
            nodegroup = eks.describe_nodegroup(clusterName=d["eks"]["cluster_name"],
                                               nodegroupName="monitoring-nodes")["nodegroup"]
            issues.extend({"severity": "error", **e} for e in
                          inventory.validate_existing_eks_options(d, cluster, nodegroup))
        except ERRORS as e:
            issues.append({"severity": "error", "message": f"기존 EKS의 버전·노드 설정을 확인하지 못했습니다: {e}"})
    if d["eks"].get("mode") == "existing" or (active and owned_eks(d)):
        name = d["eks"]["cluster_name"]
        try:
            ns = kube().run(name, ["get", "clusterrole", "prometheus-server", "-o",
                                   "jsonpath={.metadata.annotations.meta\\.helm\\.sh/release-namespace}"], timeout=30).strip()
            if ns and ns != "db-monitoring":
                issues.append({"severity": "error", "message":
                               f"이 클러스터에는 이미 다른 Prometheus(Helm 릴리스 prometheus, namespace {ns})가 있습니다. deploy.sh는 같은 "
                               "릴리스 이름을 쓰므로 클러스터 단위 리소스(ClusterRole prometheus-server)가 충돌합니다. "
                               "새 클러스터를 만들거나 기존 Prometheus를 정리한 뒤 진행하세요."})
            elif ns == "db-monitoring" and not DEPLOYED.exists():
                issues.append({"severity": "error", "message":
                               "이 클러스터의 db-monitoring에는 이미 모니터링이 설치되어 있지만 이 콘솔의 배포 기록은 없습니다. "
                               "기존 설치 콘솔에서 관리하거나 모니터링이 없는 클러스터를 선택하세요."})
            elif ns == "db-monitoring" and (d.get("backend") or {}).get("type") == "eks":
                raw = kube().run(name, ["-n", "db-monitoring", "get", "pvc",
                    "prometheus-server", "--ignore-not-found", "-o", "json"])
                if raw.strip():
                    ensure_not_shrinking(json.loads(raw), d["backend"].get("prometheus_storage", "100Gi"))
        except KubeError as e:
            msg = str(e)
            if "NotFound" not in msg:
                issues.append({"severity": "error", "message": f"클러스터 {name}에 접근할 수 없습니다: {msg[:200]} — "
                               "이 호스트 역할에 EKS access entry(AmazonEKSClusterAdminPolicy)가 필요합니다 (console/README.md)"})
        except ValueError as error:
            issues.append({"severity": "error", "field": "backend.prometheus_storage", "message": str(error)})
    return issues


def confirm(body, draft):
    if (body.get("confirm") or "") != draft.get("project_name"):
        raise ValueError("확인을 위해 프로젝트 이름을 정확히 입력하세요")


def flag(body, key, default=False):
    value = body.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"{key}는 true 또는 false여야 합니다")
    return value


# ---------------------------------------------------------------- 동작 (정해 둔 인자 배열만)
def act_deploy(body):
    d = load_draft()
    dry = flag(body, "dry_run")
    old_markers = {p: p.read_bytes() if p.exists() else None for p in (DEPLOYED, OWNED_EKS)}
    if not dry:
        confirm(body, d)
    assert_deployment_target(d)
    blocking = [i["message"] for i in preflight(d) if i["severity"] == "error"]
    if blocking:
        raise ValueError("배포 전 확인 실패: " + " / ".join(blocking))
    # Grafana 대시보드의 제목·설명은 배포(또는 변경 적용)를 시작한 화면의 언어로 설치한다 (deploy.sh 의 localize_dashboard)
    if not dry and body.get("language") in ("ko", "en"):
        (REPO / ".generated").mkdir(exist_ok=True)
        (REPO / ".generated" / "dashboard-language").write_text(body["language"] + "\n", encoding="utf-8")
    if flag(body, "apply"):
        # 기본 설치가 이미 있을 때 마법사 5단계의 '변경 적용': 애드온 카드의 '저장된 설정 적용'과 같은 작업
        # (기본 설치 확인 → 저장 용량 축소 차단 → deploy.sh --skip-eks → 수집 검증). 배포 전 확인은 위에서 이미 통과했다.
        if dry:
            raise ValueError("변경 적용은 검증(dry-run)과 함께 쓸 수 없습니다.")
        if not base_installed(d):
            raise ValueError("이 설정으로 끝낸 기본 설치가 없습니다. 먼저 '배포'를 실행하세요.")
        return start_operation("base-config", "apply", "기본 배포: 변경 적용")
    cfg = write_config(d)
    argv = ["bash", "deploy.sh", "--config", cfg]
    if dry:
        argv.append("--dry-run")
    creating = d["eks"].get("mode") == "create" and not eks_active(d)
    if not creating:
        argv.append("--skip-eks")      # 이미 있는 클러스터(직접 고른 것이든 앞선 배포가 만든 것이든)는 다시 만들지 않는다
    if not dry:
        record = {k: d.get(k) for k in ("project_name", "aws_region", "aws_account_id")}
        record.update(cluster_name=d["eks"]["cluster_name"], backend=(d.get("backend") or {}).get("type", "eks"))
        DEPLOYED.write_text(json.dumps(record), encoding="utf-8")
        if creating:   # 이 콘솔이 새로 만드는 클러스터 — 정리할 때만 지울 수 있게 표시 (배포가 중간에 실패해도 클러스터는 남으므로 시작 때 기록)
            OWNED_EKS.write_text(f"{d['eks']['cluster_name']}|{d['aws_region']}|{d['aws_account_id']}\n", encoding="utf-8")
    try:
        applied_config = yaml.safe_load(Path(cfg).read_text())
        result_key = secrets.token_hex(16)
        def completed(code):
            if code == 0 and not dry:
                write_json(DATA / "applied-config.json", {
                    "config": applied_config, "verified_at": datetime.now().isoformat()})
                # 자동 발견 수집기가 DB 에 접속하지 못한 것은 배포를 실패로 만들지 않는다 (deploy.sh 의 수집 검증).
                # 로그에만 남지 않게 작업 화면의 실행 결과에 경고로 적는다. 경고가 없으면 아무것도 쓰지 않는다 (화면은 전과 같다)
                note = discovered_collector_note(REPO)
                if note:
                    write_json(DATA / "results" / f"{result_key}.json", {
                        "status": "succeeded", "summary": "기본 배포 및 수집 검증 완료" + note[1], "checks": [note[0]]})
        if not dry:
            clear_discovered_collector_warnings(REPO)
        return JOBS.start("deploy-dry-run" if dry else "deploy", "기본 배포 " + ("검증(dry-run)" if dry else "실행"), argv,
                          meta={"project": d["project_name"], "creates_eks": creating and not dry, "result_name": result_key},
                          on_exit=completed)
    except RuntimeError:
        for path, content in old_markers.items():
            if content is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(content)
        raise


def act_cleanup(body):
    d = load_draft()
    dry = flag(body, "dry_run")
    requested_delete = flag(body, "delete_eks", True)
    keep_data = flag(body, "keep_data")
    if not dry:
        confirm(body, d)
        marks = REPO / ".generated" / "app-signals"
        if marks.exists() and any(marks.glob("*.*")):
            raise ValueError("Application Signals 설치 기록이 있습니다. 애드온 화면에서 먼저 제거한 뒤 기본 파이프라인을 정리하세요.")
    cfg = write_config(d)
    # --force를 쓰지 않는다: cleanup.sh는 --force면 같은 이름의 EKS를 묻지 않고 지운다(기존 클러스터여도).
    # 대신 질문 두 개(계속? / EKS 삭제?)에 콘솔이 답한다. EKS는 콘솔이 '새로 만들기'로 만든 경우에만 지운다
    delete_eks = owned_eks(d) and requested_delete
    argv = ["bash", "cleanup.sh", "--config", cfg]
    if dry:
        argv.append("--dry-run")
    if keep_data:
        argv.append("--keep-data")
    def completed(code):
        if code == 0:
            if delete_eks:
                OWNED_EKS.unlink(missing_ok=True)
            DEPLOYED.unlink(missing_ok=True)
            (DATA / "applied-config.json").unlink(missing_ok=True)
    return JOBS.start("cleanup-dry-run" if dry else "cleanup", "기본 파이프라인 정리 " + ("계획(dry-run)" if dry else "실행"),
                      argv, meta={"project": d["project_name"], "delete_eks": delete_eks},
                      # dry-run은 첫 질문(계속?)을 건너뛰므로 EKS 질문 하나만 받는다
                      stdin_text=("y\n" if delete_eks else "n\n") if dry else "y\n" + ("y\n" if delete_eks else "n\n"),
                      on_exit=completed if not dry else None)


def act_addon(addon_id, action, body):
    d = load_draft()
    region = d.get("aws_region")
    if addon_id == "central-sync" and action in ("status", "sync-now"):
        return start_operation(addon_id, action, f"중앙 동기화: {action}")
    if addon_id == "multi-account" and action == "verify":
        return start_operation(addon_id, action, "멀티 계정 조회 권한 확인")
    if addon_id == "auto-discovery" and action in {"build-image", "run-now"}:
        return start_operation(addon_id, action, "자동 발견 " + ("이미지 준비" if action == "build-image" else "지금 실행"))
    if addon_id == "daily-reporting" and action == "build-image":
        return start_operation(addon_id, action, "일일 보고 수집기 이미지 준비")
    if addon_id in {"custom-metrics", "network", "auto-discovery", "daily-reporting"} and action == "apply":
        confirm(body, d)
        assert_deployment_target(d)
        return start_operation(addon_id, action, f"{addons.BY_ID[addon_id]['name']}: 설정 적용")
    if addon_id == "app-signals" and action in ("deploy", "dry-run", "cleanup", "prepare-access"):
        clusters = body.get("clusters") or []
        if not isinstance(clusters, list) or any(not isinstance(c, str) or
                not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", c) for c in clusters):
            raise ValueError("클러스터 목록 형식이 올바르지 않습니다.")
        clusters = list(dict.fromkeys(clusters))
        env = {"PROJECT_NAME": d["project_name"], "AWS_REGION": region, "CONFIG_FILE": write_config(d)}
        if action == "cleanup":
            confirm(body, d)
            recorded_clusters = sorted({
                path.stem for path in (REPO / ".generated" / "app-signals").glob("*")
                if path.suffix in {".addon", ".role"} and
                re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", path.stem)
            })
            return JOBS.start("addon", "Application Signals 제거", ["bash", "app-signals/cleanup-app-signals.sh"], env=env,
                              meta={"addon": addon_id, "action": action, "project": d["project_name"],
                                    "clusters": recorded_clusters})
        if not clusters:
            raise ValueError("설치할 클러스터를 고르세요")
        title = {"prepare-access": "클러스터 접근 준비", "dry-run": "Application Signals 계획",
                 "deploy": "Application Signals 설치"}[action]
        return start_operation(addon_id, action, f"{title}: {', '.join(clusters)}", {"clusters": clusters})
    if addon_id == "ai-agent" and action in ("deploy", "cleanup"):
        mark = REPO / ".generated" / "console-ai-owner"
        owner = f"{d['aws_account_id']}|{region}|{d['project_name']}"
        owns_ai = mark.exists() and mark.read_text().strip() == owner
        if action == "cleanup":
            confirm(body, d)
            if not owns_ai:
                raise ValueError("이 콘솔이 설치한 AI 에이전트 기록이 없습니다. 기존 에이전트는 보존합니다.")
            return JOBS.start("addon", "AI 에이전트 제거", ["bash", "ai-agent/setup/cleanup.sh", "prod", region],
                              meta={"addon": addon_id, "action": action, "project": d["project_name"]},
                              on_exit=lambda code: mark.unlink(missing_ok=True) if code == 0 else None)
        harness = body.get("harness_id") or ""
        if not re.fullmatch(r"arn:aws[a-z-]*:bedrock-agentcore:[a-z0-9-]+:\d{12}:runtime/[A-Za-z0-9_-]+", harness):
            raise ValueError("HARNESS_ID는 AgentCore Runtime 전체 ARN이어야 합니다")
        mode = body.get("operation_mode") or "report_only"
        if mode not in ("report_only", "auto_execute"):
            raise ValueError("operation_mode")
        try:
            session().client("lambda").get_function(FunctionName="aiops-invoke-harness")
        except ClientError as error:
            if error.response["Error"]["Code"] != "ResourceNotFoundException":
                raise
        else:
            if not owns_ai:
                raise ValueError("이 계정에 다른 AI 에이전트가 이미 있습니다. 기존 에이전트를 덮어쓰지 않습니다.")
        return start_operation(addon_id, action, "AI 에이전트 배포", {"harness_id": harness, "operation_mode": mode})
    raise ValueError("지원하지 않는 동작")


def start_operation(addon_id, action, title, options=None):
    """Write an immutable input and let the job retain preflight and verification results."""
    draft = load_draft()
    config_file = write_config(draft)
    key = secrets.token_hex(16)
    request_path = DATA / "requests" / f"{key}.json"
    result_path = DATA / "results" / f"{key}.json"
    snapshot_path = DATA / "requests" / f"{key}.yaml"
    snapshot_path.parent.mkdir(exist_ok=True, mode=0o700)
    snapshot_path.write_text(Path(config_file).read_text())
    snapshot_path.chmod(0o600)
    request = {"addon": addon_id, "action": action, "config": yaml.safe_load(Path(config_file).read_text()),
               "config_file": str(snapshot_path), "data_dir": str(DATA), "result_file": str(result_path), **(options or {})}
    write_json(request_path, request)
    try:
        return JOBS.start("addon" if addon_id != "app-registration" else "app-registration", title,
                          [sys.executable, "console/operation.py", "--request", str(request_path)],
                          meta={"addon": addon_id, "action": action, "project": draft["project_name"],
                                "clusters": request.get("clusters") or ([request["cluster"]] if request.get("cluster") else []),
                                "workload": request.get("workload"), "result_name": key})
    except RuntimeError:
        request_path.unlink(missing_ok=True)
        snapshot_path.unlink(missing_ok=True)
        raise


def job_view(job):
    if not job:
        return job
    key = (job.get("meta") or {}).get("result_name", "")
    if re.fullmatch(r"[a-f0-9]{32}", key):
        result = read_json(DATA / "results" / f"{key}.json")
        if result:
            return {**job, "result": result}
    return job


def act_monitoring_user(body):
    d = load_draft()
    eng = body.get("engine")
    if eng not in ("aurora-mysql", "aurora-postgresql", "sqlserver"):
        raise ValueError("모니터링 계정은 MySQL·PostgreSQL·SQL Server만 만들 수 있습니다")
    host = body.get("host") or ""
    if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host):
        raise ValueError("host")
    port = int(body.get("port") or configgen.DEFAULT_PORTS[eng])
    if not 1 <= port <= 65535:
        raise ValueError("포트는 1~65535 범위여야 합니다")
    admin_user, monitor_user = body.get("admin_user") or "", body.get("monitor_user") or "monitor"
    secret_name = body.get("secret_name") or f"db-monitoring/{eng}/{monitor_user}"
    for v, rx in ((admin_user, r"[A-Za-z0-9_]{1,63}"), (monitor_user, r"[A-Za-z0-9_]{1,63}"),
                  (secret_name, r"[A-Za-z0-9/_+=.@-]{1,256}")):
        if not re.fullmatch(rx, v):
            raise ValueError("계정·비밀 이름 형식")
    # 통합 콘솔 호스트의 역할은 "<환경 이름>/" 으로 시작하는 비밀(AI 에이전트 DB 계정 자리)을 읽지 못하게 막혀 있다.
    # 그 이름으로 만들면 계정과 비밀은 생기지만 설치가 암호를 읽지 못한다: 만들기 전에 알려 준다.
    env_name = os.environ.get("ENV_NAME") or ""
    if env_name and secret_name.startswith(env_name + "/"):
        raise ValueError(f"암호 비밀 이름은 '{env_name}/' 로 시작할 수 없습니다 (이 콘솔의 AI 에이전트 계정이 쓰는 자리라 "
                         "설치가 읽지 못합니다). 다른 이름을 쓰세요")
    admin_pw = body.get("admin_password") or ""
    if not admin_pw:
        raise ValueError("관리자 암호가 필요합니다 (저장하지 않음)")
    monitor_pw = secrets.token_urlsafe(24).replace("-", "a").replace("_", "b")
    argv = ["python3", str(HERE / "lib" / "mkuser.py"), eng, host, str(port), admin_user, monitor_user, secret_name,
            d.get("aws_region")]
    env = {"ADMIN_PASSWORD": admin_pw, "MONITOR_PASSWORD": monitor_pw}
    # 자동 디스커버리는 /db-monitoring/<DB 식별자>/credentials (JSON) 만 읽는다. 화면에서 DB 를 골랐으면 그 비밀도 함께 만든다:
    # 없으면 여기서 계정을 만든 새 DB 를 자동 디스커버리가 "비밀 없음" 으로 건너뛴다 (2026-12-04 실환경)
    identifier = body.get("identifier") or ""
    if identifier:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,62}", identifier):
            raise ValueError("DB 식별자 형식")
        env["DISCOVERY_SECRET_NAME"] = f"/db-monitoring/{identifier}/credentials"
    return JOBS.start("monitoring-user", f"모니터링 계정: {monitor_user}@{host.split('.')[0]}", argv,
                      env=env,
                      secret_values=(admin_pw, monitor_pw), meta={"secret_name": secret_name})


def overview():
    d = load_draft()
    s = session()
    out = {"tools": {t: which(t) for t in TOOLS}, "required_tools": sorted(REQUIRED_TOOLS), "draft_ready": not configgen.validate(d),
           "project": d.get("project_name"), "region": s.region_name, "running_job": JOBS.running(),
           "generated": {k: generated(k) for k in ("amp-workspace-id", "amg-workspace-id", "sns-topic-arn", "grafana-eks",
                                                   "amp-mirror")},
           "backend": (d.get("backend") or {}).get("type", "eks")}
    try:
        out["identity"] = inventory.identity(s)
    except ERRORS as e:
        out["identity_error"] = str(e)[:200]
    out["identity_center"] = inventory.identity_center_groups(s)["enabled"]
    name = d["eks"].get("cluster_name")
    try:
        c = s.client("eks").describe_cluster(name=name)["cluster"]
        out["eks"] = {"name": name, "status": c["status"], "version": c.get("version")}
    except ClientError as e:
        out["eks"] = {"name": name, "status": "NOT_FOUND" if "ResourceNotFound" in str(e) else "UNKNOWN"}
    except BotoCoreError:
        out["eks"] = {"name": name, "status": "UNKNOWN"}
    exporters = []
    if out["eks"].get("status") == "ACTIVE":
        try:
            for p in kube().pods_by_label(name, "db-monitoring"):
                exporters.append({"name": p["name"], "phase": p["phase"], "ready": p["ready"],
                                  "db": p["labels"].get("db-instance") or p["labels"].get("app.kubernetes.io/instance") or ""})
        except (KubeError, ValueError, OSError) as e:
            out["pods_error"] = str(e)[:200]
    out["pods"] = exporters
    out["eks_exists"] = out["eks"].get("status") == "ACTIVE"
    out["eks_owned"] = owned_eks(d)
    out["base_installed"] = base_installed(d, out["eks_exists"])
    return out


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "dbmon-console"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 경로만 (토큰·쿼리 문자열은 남기지 않음)
        status = next((str(arg) for arg in args if re.fullmatch(r"[1-5]\d\d", str(arg))), "-")
        print(f"[{datetime.now():%H:%M:%S}] {self.command} {urlparse(self.path).path} -> {status}")

    def _host_ok(self):
        if PUBLIC:
            return PUBLIC.trusted(self.headers)
        return (self.headers.get("Host") or "").split(":")[0] in ("127.0.0.1", "localhost")

    def _origin_ok(self):
        if PUBLIC:
            return PUBLIC.origin_allowed(self.headers, self.command)
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        o = urlparse(origin)
        return o.hostname in ("127.0.0.1", "localhost")

    def _token_ok(self):
        want = self._current_token()
        got = (self.headers.get("X-Console-Token") or "").encode("utf-8", "replace")
        return bool(want) and secrets.compare_digest(got, want.encode())

    def _current_token(self):
        if TOKEN_FILE:
            try:
                return Path(TOKEN_FILE).read_text(encoding="utf-8").strip()
            except OSError:
                return ""
        return TOKEN

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        self.send_response(code)
        if code >= 400:
            self.close_connection = True
            self.send_header("Connection", "close")
        for k, v in SECURITY_HEADERS.items():
            self.send_header(k, v)
        if PUBLIC:
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8"))

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n < 0 or n > MAX_BODY:
            raise ValueError("body too large")
        if n == 0:
            return {}
        if "application/json" not in (self.headers.get("Content-Type") or ""):
            raise ValueError("Content-Type must be application/json")
        data = json.loads(self.rfile.read(n))
        if not isinstance(data, dict):
            raise ValueError("JSON object required")
        return data

    def _guard(self, api):
        if not self._host_ok():
            self._json(403, {"error": "invalid host"})
            return False
        if api and not (self._origin_ok() and self._token_ok()):
            self._json(401, {"error": "unauthorized"})
            return False
        return True

    def _handle(self, method):
        u = urlparse(self.path)
        path, q = u.path, parse_qs(u.query)
        if path == "/console-session":
            if not self._host_ok() or not self._origin_ok():
                return self._json(403, {"error": "invalid entry point"})
            if method != "GET":
                return self._json(405, {"error": "method not allowed"})
            if not PUBLIC:
                return self._json(200, {"mode": "ssm"})
            token = self._current_token()
            return self._json(200, {"mode": "cloudfront", "token": token}) if token else self._json(
                503, {"error": "console is starting"})
        if not path.startswith("/api/"):
            if not self._guard(False):
                return
            if method != "GET":
                return self._json(405, {"error": "method not allowed"})
            return self._static(path)
        if not self._guard(True):
            return
        try:
            body = self._body() if method == "POST" else {}
            code, obj = 200, self._route(method, path, q, body)
            if isinstance(obj, tuple):
                code, obj = obj
            self._json(code, obj)
        except (ValueError, json.JSONDecodeError) as e:
            self._json(400, {"error": str(e)[:300]})
        except RuntimeError as e:      # 작업 충돌 등
            self._json(409, {"error": str(e)[:300]})
        except ERRORS as e:
            self._json(502, {"error": f"AWS: {str(e)[:280]}"})
        except Exception as e:  # noqa: BLE001
            self._json(500, {"error": f"{type(e).__name__}: {str(e)[:250]}"})

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def _route(self, method, path, q, body):
        if method == "POST" and not re.fullmatch(r"/api/jobs/([0-9TZ]+-[0-9a-f]{6})/cancel", path):
            # Guard the entire preparation phase, including config/ownership
            # writes. Jobs.start alone is too late to prevent state corruption.
            with MUTATION_LOCK:
                running = JOBS.running()
                if running:
                    raise RuntimeError(f"다른 작업이 실행 중입니다: {running}. 완료 또는 취소 후 변경하세요.")
                return self._route_impl(method, path, q, body)
        return self._route_impl(method, path, q, body)

    def _route_impl(self, method, path, q, body):
        s = session
        if method == "GET":
            if path == "/api/overview":
                return {**overview(), "public_entry": bool(PUBLIC)}
            if path == "/api/installations":
                return installations.Installations(s(), REPO, DATA, JOBS, kube()).list()
            m = re.fullmatch(r"/api/installations/(installation|eks|app-signals|monitoring|amp|amg)/([A-Za-z0-9_-]+)", path)
            if m:
                return installations.Installations(s(), REPO, DATA, JOBS, kube()).detail(*m.groups())
            if path == "/api/draft":
                d = load_draft()
                return {"draft": d, "errors": configgen.validate(d)}
            if path == "/api/inventory/network":
                return inventory.network(s())
            if path == "/api/inventory/eks":
                return {"clusters": inventory.eks_clusters(s())}
            if path == "/api/inventory/eks-options":
                return inventory.eks_options(s(), q.get("subnet_id") or [], (q.get("vpc_id") or [""])[0])
            if path == "/api/inventory/databases":
                return inventory.databases(s())
            if path == "/api/inventory/secrets":
                return {"secrets": inventory.secrets(s())}
            if path == "/api/inventory/groups":
                return inventory.identity_center_groups(s())
            if path == "/api/addons/multi-account/template":
                d = load_draft()
                if configgen.validate(d):
                    raise ValueError("기본 설치 설정을 먼저 완료하세요.")
                role = f"{d['project_name']}-{d['eks']['cluster_name']}-db-discovery-role"
                template = (REPO / "multi-account/target-role-cfn.yaml").read_text()
                template = template.replace("HubAccountId:\n    Type: String",
                    "HubAccountId:\n    Type: String\n    Default: " + json.dumps(d["aws_account_id"]))
                template = template.replace('Default: "db-discovery-role"', "Default: " + json.dumps(role))
                return {"template": template, "hub_account": d["aws_account_id"], "hub_role": role}
            if path == "/api/addons":
                d = load_draft()
                try:
                    cfg = render_config(d)
                except (KeyError, TypeError, ValueError):   # 마법사를 아직 다 채우지 않음
                    cfg = {}
                app_cluster = (q.get("cluster") or [(d.get("eks") or {}).get("cluster_name")])[0]
                if app_cluster and not installations.CLUSTER_RE.fullmatch(app_cluster):
                    raise ValueError("클러스터 이름이 올바르지 않습니다.")
                return {"catalog": addons.CATALOG, "status": addons.status(s(), str(REPO), cfg, kube(), DATA,
                        [job_view(j) for j in JOBS.list(limit=None)], app_cluster=app_cluster),
                        "settings": d.get("addons") or {}, "discovery_image": read_json(DATA / "discovery-image.json").get("image"),
                        "daily_reporting_image": read_json(DATA / "daily-reporting-image.json").get("image"),
                        "installation": {"project": d.get("project_name"), "cluster": (d.get("eks") or {}).get("cluster_name")}}
            if path == "/api/apps/clusters":
                d = load_draft()
                clusters = inventory.eks_clusters(s())
                wanted = (d.get("eks") or {}).get("cluster_name")
                # 기본 배포 전에는 마법사의 클러스터 이름이 아직 없는 클러스터다. 그 이름으로 조회하면
                # 화면에 AWS 원문 오류(No cluster found)가 나오므로, 실제로 있는 클러스터일 때만 기본값으로 준다.
                default = wanted if any(c.get("name") == wanted for c in clusters) else None
                return {"clusters": clusters, "default_cluster": default, "project": d.get("project_name")}
            m = re.fullmatch(r"/api/apps/([A-Za-z0-9_-]+)/workloads", path)
            if m:
                return {"workloads": kube().workloads(m.group(1), timeout=12),
                        "jobs": [job_view(j) for j in JOBS.list(limit=None)
                                 if (j.get("meta") or {}).get("addon") == "app-registration"
                                 and m.group(1) in (j.get("meta") or {}).get("clusters", [])][:20]}
            m = re.fullmatch(r"/api/apps/([A-Za-z0-9_-]+)/state", path)
            if m:
                row = installations.Installations(s(), REPO, DATA, JOBS, kube()).signals_row(m.group(1))
                return row or {"state": "missing", "status": "설치된 애드온 없음", "issues": []}
            if path == "/api/appsignals/services":
                import datetime as dt
                now = dt.datetime.now(dt.timezone.utc)
                pages = s().client("application-signals").get_paginator("list_services").paginate(
                    StartTime=now - dt.timedelta(hours=3), EndTime=now)
                # 시스템·이 플랫폼 네임스페이스의 서비스(add-on이 스스로 보고하는 것 포함)는 앱 목록에서 뺀다
                system = tuple(f"/{ns}" for ns in sorted(SYSTEM_NS))
                return {"services": [{"name": x["KeyAttributes"].get("Name"), "environment": x["KeyAttributes"].get("Environment"),
                                      "type": x["KeyAttributes"].get("Type")} for page in pages for x in page.get("ServiceSummaries") or []
                                     if (x["KeyAttributes"].get("Environment") or "").startswith("eks:")
                                     and not (x["KeyAttributes"].get("Environment") or "").endswith(system)]}
            if path == "/api/jobs":
                return {"jobs": [job_view(j) for j in JOBS.list()], "running": JOBS.running()}
            m = re.fullmatch(r"/api/jobs/([0-9TZ]+-[0-9a-f]{6})", path)
            if m:
                j = JOBS.get(m.group(1))
                return job_view(j) if j else (404, {"error": "not found"})
            m = re.fullmatch(r"/api/jobs/([0-9TZ]+-[0-9a-f]{6})/log", path)
            if m:
                return JOBS.log(m.group(1), int((q.get("offset") or ["0"])[0]))
            if path == "/api/preflight":
                return {"issues": preflight(load_draft())}
            if path == "/api/config.yaml":
                d = load_draft()
                errs = configgen.validate(d)
                return {"errors": errs, "yaml": "" if errs else configgen.to_yaml(render_config(d))}
        if method == "POST":
            if path == "/api/draft":
                d = body.get("draft")
                if not isinstance(d, dict):
                    raise ValueError("draft required")
                if PUBLIC and (d.get("aws_account_id") != PUBLIC.account_id or d.get("aws_region") != PUBLIC.region):
                    raise ValueError("설치 콘솔을 배포한 계정과 리전을 사용하세요.")
                base = configgen.default_draft()
                for k, v in d.items():
                    if k in base and isinstance(base[k], dict) and not isinstance(v, dict):
                        raise ValueError(f"{k}: 객체여야 합니다")
                    if k in base or k == "addons":
                        base[k] = {**base[k], **v} if isinstance(base.get(k), dict) else v
                try:
                    malformed = configgen.shape_errors(base)
                    if malformed:
                        raise ValueError("; ".join(f"{e['field']}: {e['message']}" for e in malformed))
                    errs = configgen.validate(base)
                except (TypeError, ValueError, AttributeError, KeyError) as e:   # 형식이 깨진 값은 저장하지 않는다
                    raise ValueError(f"설정 형식 오류: {e}")
                assert_deployment_target(base)
                save_draft(base)
                return {"draft": base, "errors": errs}
            if path == "/api/deploy":
                return 202, act_deploy(body)
            if path == "/api/cleanup":
                return 202, act_cleanup(body)
            if path == "/api/monitoring-user":
                return 202, act_monitoring_user(body)
            m = re.fullmatch(r"/api/addons/([a-z-]+)/([a-z-]+)", path)
            if m:
                if m.group(2) == "settings":
                    if m.group(1) not in {"auto-discovery", "daily-reporting"}:
                        raise ValueError("지원하지 않는 애드온 설정입니다")
                    if not isinstance(body.get("enabled"), bool) or not isinstance(body.get("image", ""), str):
                        raise ValueError("enabled는 true/false, image는 문자열이어야 합니다")
                    d = load_draft()
                    existing = d.setdefault("addons", {}).get(m.group(1), {})
                    keys = ("enabled", "image") if m.group(1) == "daily-reporting" else (
                        "enabled", "image", "accounts", "enabled_engines", "auto_cleanup")
                    d["addons"][m.group(1)] = {**existing, **{k: v for k, v in body.items() if k in keys}}
                    image_errors = [e for e in configgen.validate(d) if e["field"].startswith("addons.")]
                    if image_errors:
                        raise ValueError(image_errors[0]["message"])
                    save_draft(d)
                    return {"ok": True}
                return 202, act_addon(m.group(1), m.group(2), body)
            m = re.fullmatch(r"/api/apps/([A-Za-z0-9_-]+)/instrument", path)
            if m:
                lang = body.get("language")
                workload = {key: body.get(key) for key in ("kind", "namespace", "name")}
                workload["language"] = lang or None
                from kube import KINDS, LANG_ANNOTATIONS, NAME_RE
                if not isinstance(workload["kind"], str) or workload["kind"] not in KINDS or any(not isinstance(workload[key], str) or
                        not NAME_RE.fullmatch(workload[key]) for key in ("namespace", "name")):
                    raise ValueError("워크로드 종류·이름·네임스페이스가 올바르지 않습니다.")
                if workload["namespace"] in SYSTEM_NS or (lang is not None and not isinstance(lang, str)) or (lang and lang not in LANG_ANNOTATIONS):
                    raise ValueError("지원하는 앱 네임스페이스와 계측 언어를 선택하세요.")
                return 202, start_operation("app-registration", "instrument",
                                            f"앱 {'등록' if lang else '계측 해제'}: {workload['namespace']}/{workload['name']}",
                                            {"cluster": m.group(1), "workload": workload})
            m = re.fullmatch(r"/api/jobs/([0-9TZ]+-[0-9a-f]{6})/cancel", path)
            if m:
                return JOBS.cancel(m.group(1))
        return 404, {"error": "not found"}

    def _static(self, path):
        if not (STATIC_DIR / "index.html").exists():
            return self._json(503, {"error": "화면이 빌드되지 않았습니다: cd console/web && npm ci && npm run build"})
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        f = (STATIC_DIR / rel).resolve()
        if not f.is_relative_to(STATIC_DIR.resolve()) or not f.is_file() or f.suffix not in STATIC_TYPES:
            f = STATIC_DIR / "index.html"
        self._send(200, f.read_bytes(), STATIC_TYPES.get(f.suffix, "text/html; charset=utf-8"))


@contextmanager
def repository_lock(repo):
    """The generated workspace is shared even when CONSOLE_DATA_DIR differs."""
    directory = Path(repo) / ".console"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(directory / "server.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "r+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("이 설치 작업 폴더를 다른 콘솔이 사용 중입니다. 기존 콘솔을 종료한 뒤 실행하세요.") from error
        lock.seek(0)
        lock.truncate()
        lock.write(str(os.getpid()) + "\n")
        lock.flush()
        # Do not unlink: another process must always lock the same inode.
        yield


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=int(os.environ.get("CONSOLE_PORT", "8800")))
    ap.add_argument("--open", action="store_true")
    a = ap.parse_args()
    try:
        with repository_lock(REPO):
            DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
            srv = None
            previous_interrupt = signal.getsignal(signal.SIGINT)
            previous_signal = signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
            try:
                srv = ThreadingHTTPServer((ALL_INTERFACES if PUBLIC else LOOPBACK, a.port), Handler)
                srv.daemon_threads = True
                url = PUBLIC.public_origin if PUBLIC else f"http://127.0.0.1:{a.port}/#token={TOKEN}"
                if os.environ.get("CONSOLE_INTERNAL") == "1":
                    print(f"Installer module listening on 127.0.0.1:{a.port}", flush=True)
                else:
                    print(f"DB 모니터링 설치 콘솔: {url}\n(이 주소는 이 실행에서만 유효합니다. 다른 사람과 공유하지 마세요)", flush=True)
                if a.open:
                    import webbrowser
                    webbrowser.open(url)
                srv.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                # Repeated signals must not interrupt job/state cleanup.
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                signal.signal(signal.SIGINT, signal.SIG_IGN)
                try:
                    if srv:
                        srv.server_close()
                    JOBS.shutdown()
                finally:
                    signal.signal(signal.SIGTERM, previous_signal)
                    signal.signal(signal.SIGINT, previous_interrupt)
    except RuntimeError as error:
        ap.exit(2, str(error) + "\n")


if __name__ == "__main__":
    main()
