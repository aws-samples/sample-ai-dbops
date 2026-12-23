#!/usr/bin/env python3
"""중앙 관리 콘솔 + 수동 AI 진단 추가 배포 CLI.

기본 명령은 plan(읽기 전용)이다. apply 는 명시해야 하고, 항상 plan 전문을 먼저 출력한 뒤
운영자 확인(yes)을 받는다(--yes 는 상위에서 이미 동의를 받은 경우에만).

종료코드:
  0 완료 / 10 게이트 off / 20 사전점검·미준비 / 30 설정 무효 / 40 운영자 중단
  50 외부 명령 실패 / 60 배포됐지만 수동 AI 진단 미완료
"""
import argparse
import getpass
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile

HERE = Path(__file__).resolve().parent
if str(HERE.parent) not in sys.path:
    sys.path.insert(0, str(HERE.parent))

from dbops_management import backend as backend_module  # noqa: E402
from dbops_management import bedrock_access  # noqa: E402
from dbops_management import bundle as bundle_module  # noqa: E402
from dbops_management import image as image_module  # noqa: E402
from dbops_management import provision, render, tls  # noqa: E402
from dbops_management.config import DEFERRED, load as load_config  # noqa: E402
from dbops_management.errors import DeployError, OfflineRefused  # noqa: E402
from dbops_management.kube import Kube  # noqa: E402
from dbops_management.preflight import FAIL, Preflight  # noqa: E402
from dbops_management.process import OfflineRunner, Runner  # noqa: E402
from dbops_management.status import INCOMPLETE, NOT_READY, OK, Status  # noqa: E402

EXIT_OK, EXIT_SKIPPED, EXIT_PREFLIGHT, EXIT_CONFIG, EXIT_ABORTED, EXIT_COMMAND, EXIT_INCOMPLETE = 0, 10, 20, 30, 40, 50, 60
PENDING_IMAGE = "PENDING-BUILD"


def _asset_dir(name, marker, env_var):
    """manifests/ 와 image/ 의 위치를 '찾아서' 쓴다.

    루트 훅은 이 도구를 deploy-patch/ 그대로 두거나 저장소의 scripts/ 아래로 복사해 쓴다.
    경로를 한 가지로 가정하면 복사 레이아웃에서 '토큰 미치환' 이 아니라 '파일 없음' 으로
    늦게 실패한다 → 상위 디렉터리를 올라가며 찾고, 환경변수로 명시 지정도 받는다.
    """
    override = os.environ.get(env_var)
    if override:
        candidate = Path(override)
        if (candidate / marker).is_file() if marker else candidate.is_dir():
            return candidate
        raise DeployError(
            "asset_dir_invalid",
            env_var + " 경로에서 " + name + "/" + (marker or "") + " 를 찾을 수 없습니다: " + str(candidate),
            "환경변수를 지우거나 올바른 디렉터리를 지정하세요.",
        )
    for parent in [HERE] + list(HERE.parents):
        candidate = parent / name
        if (candidate / marker).is_file() if marker else candidate.is_dir():
            return candidate
    raise DeployError(
        "asset_dir_missing",
        name + " 디렉터리를 찾을 수 없습니다(기준: " + str(HERE) + ").",
        "deploy-patch 의 " + name + "/ 를 함께 복사하거나 " + env_var + " 로 경로를 지정하세요.",
    )


MANIFEST_PATH = _asset_dir("manifests", "console.yaml", "MANAGEMENT_MANIFEST_DIR") / "console.yaml"
IMAGE_DIR = _asset_dir("image", "Dockerfile", "MANAGEMENT_IMAGE_DIR")
LABELS = {"app": "dbops-console", "app.kubernetes.io/part-of": "db-monitoring"}


def require_yaml():
    try:
        import yaml
    except ImportError:
        raise DeployError("pyyaml_missing", "PyYAML 이 필요합니다.", "python3 -m pip install pyyaml (또는 OS 패키지)를 설치한 뒤 다시 실행하세요.") from None
    return yaml


def parse_args(argv):
    parser = argparse.ArgumentParser(prog="deploy-management", description="DBOps 중앙 관리 콘솔 추가 배포(기본: 읽기 전용 plan)")
    parser.add_argument("command", nargs="?", default="plan", choices=["plan", "apply", "status", "render", "build-image", "diagnose-now"])
    parser.add_argument("--config", type=Path, required=True, help="management.yaml 경로")
    parser.add_argument("--source", type=Path, help="스테이징된 소스 트리(기본: deploy-patch/../<edition>)")
    parser.add_argument("--offline", action="store_true", help="AWS/kubectl/docker/openssl 호출 없이 설정·번들·렌더링만 검증")
    parser.add_argument("--yes", action="store_true", help="apply 확인 프롬프트 생략(상위에서 동의를 받은 경우만)")
    parser.add_argument("--image", help="사용할 이미지 digest 참조(<repo>@sha256:...)")
    parser.add_argument("--build-image", action="store_true", help="apply 중 이미지를 빌드·푸시하고 digest 를 사용")
    parser.add_argument("--platform", default=image_module.PLATFORM, help="docker build --platform 값(기본 linux/amd64)")
    parser.add_argument("--kubeconfig", type=Path)
    parser.add_argument("--out-dir", type=Path, help="렌더링/빌드 컨텍스트 출력 경로")
    parser.add_argument("--create-ecr", action="store_true", help="전용 ECR 저장소를 없으면 생성")
    parser.add_argument("--create-iam", action="store_true", help="IRSA 역할 + 최소권한 인라인 정책을 없으면 생성")
    parser.add_argument("--create-storageclass", action="store_true", help="StorageClass 가 없고 CSI 드라이버가 설치돼 있을 때만 생성")
    parser.add_argument("--allow-no-model", action="store_true", help="모델 미선정 상태 배포 허용(완료로 보고하지 않음)")
    parser.add_argument("--json", action="store_true", help="plan/status 결과를 JSON 으로 출력")
    parser.add_argument(
        "--expect-pending", action="store_true",
        help="plan 전용: DEFERRED 값/이미지 미생성처럼 '예상된 미준비' 만 남은 계획을 exit 0 으로 보고"
             "(ready_for_apply=false 로 함께 출력하며, 사전점검 실패·설정 무효·모델 미선정은 그대로 실패)",
    )
    # 신규 설치 경로: config 에 DEFERRED 로 둔 값을 apply 직전에 실제 값으로 결합한다
    parser.add_argument("--eks-cluster-name", help="config 의 DEFERRED 자리표시자를 대체할 실제 클러스터 이름")
    parser.add_argument("--amp-workspace-id", help="config 의 DEFERRED 자리표시자를 대체할 실제 AMP 워크스페이스 ID")
    parser.add_argument("--role-arn", help="config 의 DEFERRED 자리표시자를 대체할 실제 IRSA 역할 ARN")
    # 상위 배포(deploy.sh)가 이미 고른 값. '대조 전용' 이며 config 값을 덮어쓰지 않는다 —
    # 다르면 멈춘다(config.yaml 과 management.yaml 이 갈린 상태로 배포되는 것을 막는다).
    parser.add_argument("--metrics-backend", choices=("managed", "eks"),
                        help="상위 배포가 고른 지표 백엔드(대조 전용). management.yaml 의 metrics_backend 와 달라야 하면 설정을 고치세요")
    parser.add_argument("--expect-eks-cluster-name", help="상위 배포가 배포 중인 EKS 클러스터 이름(대조 전용). 같은 계정·네임스페이스라도 클러스터가 다르면 멈춘다")
    parser.add_argument("--expect-prometheus-namespace", help="상위 배포의 클러스터 내 Prometheus 네임스페이스(대조 전용)")
    parser.add_argument("--expect-amp-workspace-id", help="상위 배포가 쓰는 AMP 워크스페이스 ID(대조 전용)")
    parser.add_argument("--expect-account-id", help="상위 배포의 계정 ID(대조 전용)")
    parser.add_argument("--expect-region", help="상위 배포의 리전(대조 전용)")
    parser.add_argument("--expect-namespace", help="상위 배포의 네임스페이스(대조 전용)")
    parser.add_argument("--target", help="diagnose-now 대상 target id(diagnosis.targets 의 id)")
    parser.add_argument("--question", default="현재 상태에 문제가 있습니까?", help="diagnose-now 질문(고정 카탈로그 지표만 근거로 사용)")
    return parser.parse_args(argv)


#: 명령별로 '실제 값' 이 반드시 필요한 DEFERRED 키.
#: build-image 는 이미지를 만드는 명령이므로 클러스터/AMP/역할을 요구하지 않는다.
DEFERRED_REQUIRED_BY_COMMAND = {
    "apply": ("eks_cluster_name", "amp_workspace_id", "role_arn", "image"),
    "build-image": ("image",),
}


def blocking_deferred(args, config):
    """지금 명령을 막아야 하는 DEFERRED 키. 이미지를 직접 빌드할 때는 image 를 빼준다."""
    required = DEFERRED_REQUIRED_BY_COMMAND.get(args.command, ())
    blocking = [key for key in config.deferred if key in required]
    if args.build_image or args.command == "build-image":
        blocking = [key for key in blocking if key != "image"]
    return blocking


def expect_pending_allowed(args):
    """--expect-pending 는 plan 에서만 의미가 있다(apply 를 조용히 통과시키지 않기 위해)."""
    if args.expect_pending and args.command != "plan":
        raise DeployError(
            "expect_pending_plan_only",
            "--expect-pending 는 plan 에서만 쓸 수 있습니다(요청한 명령: " + str(args.command) + ").",
            "plan 이외의 명령은 실제 값이 모두 들어온 상태를 전제로 합니다"
            "(apply/build-image 는 DEFERRED 를 애초에 거부합니다).",
        )


def load_with_overrides(args, yaml_module):
    """설정 파일을 읽고 CLI 로 들어온 실제 값으로 DEFERRED 자리표시자를 대체한다."""
    try:
        text = args.config.read_text(encoding="utf-8")
    except OSError as exc:
        raise DeployError("config_unreadable", "설정 파일을 읽을 수 없습니다: " + str(args.config), str(exc)) from None
    document = yaml_module.safe_load(text)
    if not isinstance(document, dict):
        raise DeployError("invalid_config", "설정 파일의 최상위는 매핑이어야 합니다.", "config/management.example.yaml 를 복사해 수정하세요.")
    overrides = {
        "eks_cluster_name": args.eks_cluster_name,
        "amp_workspace_id": args.amp_workspace_id,
        "role_arn": args.role_arn,
        "image": args.image,
    }
    for key, value in overrides.items():
        if not value:
            continue
        current = document.get(key)
        # 자리표시자(DEFERRED)나 빈 값만 대체한다. 이미 '실제 값' 이 적혀 있는데 다른 값이 들어오면
        # 조용히 바꾸지 않는다 — 같은 계정·네임스페이스라도 워크스페이스/클러스터가 섞이면
        # 화면의 숫자 출처가 달라진다.
        if current and str(current) != DEFERRED and str(current) != str(value):
            raise DeployError(
                "override_conflicts_config",
                "CLI 로 받은 " + key + " 값이 설정 파일의 값과 다릅니다: 설정=" + str(current) + " / CLI=" + str(value),
                "설정 파일을 고치거나 CLI 인자를 빼세요. 이 도구는 둘 중 하나를 임의로 선택하지 않습니다.",
            )
        document[key] = value
    config = load_config(document)
    assert_upstream_agreement(args, config)
    blocking = blocking_deferred(args, config)
    if blocking:
        raise DeployError(
            "deferred_values_required",
            "apply 전에 실제 값이 필요한 키가 남아 있습니다(DEFERRED): " + ", ".join(blocking),
            "신규 설치 경로에서는 클러스터/AMP/역할/이미지를 먼저 만들고, 그 값을 "
            "--eks-cluster-name / --amp-workspace-id / --role-arn / --image 로 전달해 apply 하세요.\n"
            "plan(오프라인 사전점검)은 DEFERRED 상태에서도 실행할 수 있습니다.",
        )
    return config


#: 상위 배포가 넘긴 '대조 전용' 값 → (설명, config 에서 읽는 함수)
def _upstream_expectations(config):
    prometheus = config.prometheus or {}
    return (
        ("metrics_backend", "metrics_backend", lambda: config.metrics_backend),
        ("expect_eks_cluster_name", "eks_cluster_name", lambda: config.get("eks_cluster_name")),
        ("expect_prometheus_namespace", "prometheus_namespace", lambda: prometheus.get("namespace")),
        ("expect_amp_workspace_id", "amp_workspace_id", lambda: config.get("amp_workspace_id")),
        ("expect_account_id", "account_id", lambda: config["account_id"]),
        ("expect_region", "region", lambda: config["region"]),
        ("expect_namespace", "namespace", lambda: config["namespace"]),
    )


def assert_upstream_agreement(args, config):
    """상위 배포(쉘)가 고른 값과 management.yaml 이 어긋나면 배포를 멈춘다.

    전달값은 주입하지 않는다 — 어느 한쪽을 조용히 이기게 두면 '설치는 성공했는데 화면이
    다른 저장소를 보는' 상태가 된다. 전달값이 없으면(workshop 루트처럼 선택 개념이 없는
    경로) 대조도 하지 않는다(없는 값을 추측해 만들지 않는다).
    """
    mismatches = []
    for arg_name, config_name, getter in _upstream_expectations(config):
        given = getattr(args, arg_name, None)
        if not given:
            continue
        actual = getter()
        # DEFERRED 자리표시자는 '아직 미정' 이라는 선언이다 — 대조 대상이 아니다.
        # 이 값들은 --eks-cluster-name/--amp-workspace-id 로 결합되며, 그 경로에서 이미
        # 실제 값끼리 충돌하면 override_conflicts_config 로 멈춘다.
        if str(actual or "") == DEFERRED:
            continue
        if str(actual or "") != str(given):
            mismatches.append(config_name + ": management.yaml=" + str(actual or "(없음)")
                              + " / 상위 배포=" + str(given))
    if mismatches:
        raise DeployError(
            "upstream_selection_mismatch",
            "상위 배포가 고른 값과 management.yaml 이 다릅니다:\n  - " + "\n  - ".join(mismatches),
            "두 파일을 같게 맞추세요(예: config.yaml 의 backend.type: eks 면 management.yaml 에 "
            "metrics_backend: eks 를 명시). 이 도구는 둘 중 하나를 임의로 선택하지 않습니다.\n"
            "상위 배포 없이 설치기만 단독 실행하려면 --metrics-backend/--expect-* 인자를 빼세요.",
        )


def default_source(config):
    """--source(MANAGEMENT_SOURCE) 가 없을 때의 추정 경로.

    스테이징 레이아웃(dbops-ui-ai-.../<edition>/) 을 먼저 보고, 없으면 저장소에 직접
    설치된 레이아웃(이 도구가 저장소 scripts/ 아래)에서 저장소 루트를 쓴다.
    """
    staged = MANIFEST_PATH.parents[1].parent / config.source_dir_name
    if (staged / bundle_module.DIAGNOSIS_REL).is_file() or (staged / "central-console").is_dir():
        return staged
    return MANIFEST_PATH.parents[1]


def out_directory(args):
    if args.out_dir:
        args.out_dir.mkdir(parents=True, exist_ok=True)
        return args.out_dir
    base = Path(os.environ.get("MANAGEMENT_WORK_DIR") or (Path.home() / ".dbops-console-deploy"))
    base.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="plan-", dir=str(base)))


def render_all(config, bundle, image, yaml_module):
    """plan·render·apply 가 공유하는 단일 렌더링 경로(산출물이 갈리지 않게)."""
    diagnosis_json = render.diagnosis_json(config) if config.manual_ai_enabled else ""
    metadata_json = render.deploy_metadata_json(config, bundle, image)
    documents = [item for item in yaml_module.safe_load_all(MANIFEST_PATH.read_text(encoding="utf-8")) if item]
    mapping = render.tokens(config, image, bundle.hash, _hash_text(diagnosis_json or metadata_json), diagnosis_json, metadata_json)
    rendered = render.render_documents(documents, mapping, str(MANIFEST_PATH))
    if not config.manual_ai_enabled:
        # 백엔드 계약상 model_id 없는 diagnosis.json 은 거부된다 → 키 자체를 넣지 않는다.
        # 컨테이너는 DBOPS_MANUAL_AI_ENABLED=false 를 보고 이 누락을 정상으로 처리한다
        for document in rendered:
            if document.get("kind") == "ConfigMap":
                document.get("data", {}).pop("diagnosis.json", None)
    return rendered, diagnosis_json, metadata_json


def _hash_text(text):
    import hashlib

    return hashlib.sha256(text.encode()).hexdigest()[:16]


def plan_text(config, bundle, image, rendered, report, source_root):
    lines = [
        "═══════════════════════════════════════════════════════════",
        " DBOps 중앙 관리 콘솔 + 수동 AI 진단 — 추가 배포 계획",
        "═══════════════════════════════════════════════════════════",
        " edition      : " + config["edition"],
        " account/region: " + config["account_id"] + " / " + config["region"],
        " EKS          : " + config["eks_cluster_name"] + " (" + config.cluster_arn + ")",
        " namespace    : " + config["namespace"] + " (기존 네임스페이스를 사용, 생성하지 않음)",
        (" AMP          : " + config["amp_workspace_id"] + " → " + config.amp_query_url
         if config.metrics_backend == "managed" else
         " AMP          : 사용하지 않음(metrics_backend: eks — 클러스터 안 Prometheus)"),
        " 진단 읽기     : " + config.metrics_backend + " → " + config.diagnosis_query_endpoint,
        " model        : " + (str(config["manual_ai"].get("model_id")) if config.manual_ai_enabled else "미지정(manual_ai.enabled=false)"),
        " image        : " + image,
        " source       : " + str(source_root),
        " bundle       : " + str(len(bundle.entries)) + " files, sha256=" + bundle.hash[:16] + "… , diagnosis 백엔드=" + ("포함" if bundle.has(bundle_module.DIAGNOSIS_REL) else "없음"),
        "",
        " 적용될 리소스(네임스페이스 " + config["namespace"] + "):",
    ]
    for document in rendered:
        name = (document.get("metadata") or {}).get("name")
        lines.append("   - " + document["kind"] + "/" + str(name))
    lines += [
        "   - Secret/dbops-console-admin (초기 관리자 비밀번호, 표준입력으로만 전달)",
        "   - Secret/dbops-console-tls   (self-signed, SAN=localhost/127.0.0.1)",
        "",
        " 실행 이력    : " + (
            "구성됨 — " + config.execution_region + " / 승인테이블 " + config.approval_table
            + " / 저널 " + config.journal_log_group
            if config.execution_history_enabled else
            "미구성 — UI 에 '확인 불가' 로 표시됩니다(0건 성공이 아닙니다). "
            "automatic_analysis.console_execution_region 과 aiops_approval_table 을 함께 지정하세요."),
        "",
        " 만들지 않는 것: Namespace, EKS, AMP, RDS, 공용 IAM 정책, Ingress/LoadBalancer/NodePort",
        " 접속 경로: kubectl port-forward svc/dbops-console 8765:8765 → https://127.0.0.1:8765 (외부 공개 없음)",
        " 런타임 권한: "
        + ("AMP QueryMetrics(해당 워크스페이스) + " if config.metrics_backend == "managed" else "")
        + "Bedrock InvokeModel(지정 모델) + sts:GetCallerIdentity",
        "              DB 쓰기·Secrets 읽기·쿠버네티스 관리 권한 없음, 자격증명 이미지 내장 없음",
    ]
    if config.execution_history_enabled:
        lines += [
            "              + logs:FilterLogEvents(" + config.journal_log_group + " 로그그룹만)",
            "              + dynamodb GetItem/Scan/UpdateItem(" + config.approval_table + " 테이블만 — 승인/반려 기록용)",
        ]
    lines += [
        "",
        " 사전 점검:",
        report.text() if report.checks else "   (오프라인: 클라우드 점검 생략)",
    ]
    return "\n".join(lines)


def missing_summary(report):
    return [check.name + ": " + check.detail for check in report.checks if check.status == FAIL]


def confirm(question):
    try:
        answer = input(question + " [yes/NO]: ").strip().lower()
    except EOFError:
        return False
    return answer == "yes"


def read_initial_password():
    """초기 관리자 비밀번호 입력(에코 없음). 명령행·환경·로그에 남기지 않는다."""
    first = getpass.getpass("초기 관리자(admin) 비밀번호(14자 이상, 화면에 표시되지 않음): ")
    second = getpass.getpass("같은 비밀번호를 다시 입력: ")
    if first != second:
        raise DeployError("password_mismatch", "두 입력이 일치하지 않습니다.", "다시 실행해 같은 값을 두 번 입력하세요.")
    if not 14 <= len(first) <= 256:
        raise DeployError("password_policy", "비밀번호는 14~256자여야 합니다(콘솔 정책과 동일).", "길이를 맞춰 다시 실행하세요.")
    return first


IMAGE_ASSETS = ("Dockerfile", "entrypoint.sh", "requirements.txt", ".dockerignore", "bootstrap.py")


def image_input_tag(bundle, context, platform):
    """실제로 복사한 빌드 입력을 식별한다. 완성 이미지 digest 는 push 후 별도로 확인한다."""
    import hashlib

    inputs = {
        "schema": 1,
        "bundle_sha256": bundle.hash,
        "platform": platform,
        "assets": [[name, hashlib.sha256((context / name).read_bytes()).hexdigest()]
                   for name in IMAGE_ASSETS],
    }
    encoded = json.dumps(inputs, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "inputs-" + hashlib.sha256(encoded).hexdigest()


def do_build_image(runner, config, bundle, out_dir, platform):
    # 빠진 자산을 건너뛰면 Docker COPY 단계에서 실패한다. ECR 생성 등 외부 작업 전에 확인한다.
    missing = [name for name in IMAGE_ASSETS if not (IMAGE_DIR / name).is_file()]
    if missing:
        raise DeployError(
            "image_asset_missing",
            "이미지 빌드 필수 파일이 없습니다: " + ", ".join(missing),
            "설치 소스의 image/ 디렉터리를 함께 받았는지 확인하세요. 빌드·푸시는 실행하지 않았습니다.",
        )
    image_module.preflight(runner)
    context = out_dir / "build-context"
    context.mkdir(parents=True, exist_ok=True)
    bundle_module.materialize(bundle, context)
    for name in IMAGE_ASSETS:
        shutil.copyfile(IMAGE_DIR / name, context / name)
    repository_uri, created = image_module.ensure_repository(runner, config, create=True if config.get("_create_ecr") else False)
    tag = image_input_tag(bundle, context, platform)
    local = "dbops-console:" + tag
    image_module.build(runner, context, local, platform=platform)
    image_module.login(runner, config)
    digest_reference = image_module.push(runner, config, local, repository_uri + ":" + tag)
    return digest_reference, created


def do_apply(args, config, bundle, runner, yaml_module, out_dir, report, cluster_oidc, verified_model_arns=None):
    # 권한은 이미지 빌드·ECR 생성보다 먼저 확정한다 — 해석 실패 시 외부 쓰기 0회로 멈춘다
    # (정상 CLI 경로는 preflight 실패가 먼저 막지만, do_apply 를 직접 쓰는 경로도 막는다).
    model_access = bedrock_access.resolve(config, verified_model_arns) if args.create_iam else None
    image = args.image or config["image"]
    if image == DEFERRED:
        image = ""  # --build-image 로 여기서 만든다(아니면 아래에서 image_required 로 멈춘다)
    if args.build_image:
        config.values["_create_ecr"] = args.create_ecr
        image, _ = do_build_image(runner, config, bundle, out_dir, args.platform)
        print("   ✅ 이미지 푸시 완료: " + image)
    if not image or image == PENDING_IMAGE:
        raise DeployError(
            "image_required",
            "적용할 이미지가 없습니다.",
            "--build-image 로 빌드·푸시하거나, 이미 푸시된 digest 를 --image/config.image 로 지정하세요(태그 참조는 허용하지 않습니다).",
        )

    if args.create_iam:
        arn, created = provision.ensure_role(runner, config, cluster_oidc, create=True, model_access=model_access)
        print("   ✅ IRSA 역할 " + ("생성" if created else "정책 갱신") + ": " + arn)
    if args.create_storageclass:
        kube_probe = Kube(runner, config["namespace"], args.kubeconfig, dumper=yaml_module.safe_dump_all)
        if kube_probe.get_json("storageclass/" + config["storage_class"], namespaced=False, check=False) is None:
            kube_probe.apply([provision.storage_class_manifest(config)])
            print("   ✅ StorageClass 생성: " + config["storage_class"])

    rendered, diagnosis_json, metadata_json = render_all(config, bundle, image, yaml_module)
    kube = Kube(runner, config["namespace"], args.kubeconfig, dumper=yaml_module.safe_dump_all)

    # TLS Secret: 없을 때만 새로 만든다(재실행 시 기존 인증서/지문 유지)
    if kube.secret_exists("dbops-console-tls"):
        print("   ℹ️  기존 TLS Secret 재사용(dbops-console-tls) — 지문이 필요하면 삭제 후 재생성하세요.")
    else:
        workdir = Path(tempfile.mkdtemp(prefix="tls-", dir=str(out_dir)))
        try:
            os.chmod(workdir, 0o700)
            certificate, key, fingerprint = tls.generate(runner, workdir)
            kube.apply_secret("dbops-console-tls", {"tls.crt": certificate, "tls.key": key}, {**LABELS, **config.ownership_tags})
            print("   ✅ TLS Secret 생성 완료")
            print(tls.trust_notice(fingerprint))
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    # 관리자 비밀번호 Secret: 없을 때만 입력받는다
    if kube.secret_exists("dbops-console-admin"):
        print("   ℹ️  기존 관리자 Secret 재사용(dbops-console-admin) — 최초 계정 생성에만 쓰입니다. 관리자 계정이 PVC(console.sqlite3)에 있으면 Secret 을 지워도 비밀번호가 바뀌지 않습니다(이 도구는 비밀번호 변경·초기화를 제공하지 않습니다).")
    else:
        password = read_initial_password()
        kube.apply_secret("dbops-console-admin", {"initial-password": password}, {**LABELS, **config.ownership_tags})
        del password
        print("   ✅ 관리자 Secret 생성 완료(값은 로그에 남지 않습니다)")

    kube.apply(rendered, dry_run="server")
    print("   ✅ 서버 측 드라이런 통과")
    print(kube.apply(rendered))
    ready, detail = kube.rollout_status()
    print(detail)
    if not ready:
        raise DeployError("rollout_failed", "롤아웃이 완료되지 않았습니다.", "kubectl -n " + config["namespace"] + " describe deployment/dbops-console 과 Pod 로그를 확인하세요. PVC Pending 여부도 함께 보세요.")
    (out_dir / "applied-manifests.yaml").write_text(yaml_module.safe_dump_all(rendered), encoding="utf-8")
    (out_dir / "diagnosis.json").write_text(diagnosis_json, encoding="utf-8")
    (out_dir / "deploy-metadata.json").write_text(metadata_json, encoding="utf-8")
    code, summary = Status(kube).verdict(Status(kube).collect())
    print("\n" + summary)
    return code


def run(argv=None):
    args = parse_args(argv if argv is not None else sys.argv[1:])
    expect_pending_allowed(args)
    yaml_module = require_yaml()
    config = load_with_overrides(args, yaml_module)
    if args.allow_no_model:
        config.values["allow_no_model"] = True
    if config.manual_ai_enabled is False and not config.get("allow_no_model") and args.command in {"apply", "build-image"}:
        raise DeployError(
            "model_required",
            "manual_ai.enabled=false 상태로 배포하려면 --allow-no-model 을 명시해야 합니다.",
            "모델 미선정은 기본적으로 배포를 멈춥니다. 의도한 비활성이면 --allow-no-model 을 주고, 결과는 '미완료(exit 60)' 로 보고됩니다.",
        )

    source_root = (args.source or default_source(config)).resolve()
    runner = OfflineRunner() if args.offline else Runner(echo=lambda line: print("   " + line))
    out_dir = out_directory(args)

    if args.command == "status":
        kube = Kube(runner, config["namespace"], args.kubeconfig, dumper=yaml_module.safe_dump_all)
        status = Status(kube)
        report = status.collect()
        code, summary = status.verdict(report)
        print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else summary)
        return code

    if args.command == "diagnose-now":
        return diagnose_now(config, source_root, args)

    bundle = bundle_module.collect(source_root, config["edition"], require_diagnosis=config.manual_ai_enabled)
    image = args.image or config["image"] or PENDING_IMAGE
    rendered, diagnosis_json, metadata_json = render_all(config, bundle, image, yaml_module)

    # 렌더링한 설정을 '실제' 백엔드 DiagnosisConfig 로 검증한다 — 여기서 막지 않으면
    # 파드는 뜨지만 콘솔이 기동하지 못하고, 그 상태가 '배포 성공' 으로 보일 수 있다.
    # 단, DEFERRED 자리표시자가 남은 신규 설치 plan 에서는 자리표시자 자체가 계약 위반이므로
    # 검증을 건너뛴다(apply 는 DEFERRED 를 애초에 거부하므로 계약은 apply 전에 반드시 걸린다).
    backend_config = None
    backend_skipped = ""
    diagnosis_deferred = [key for key in config.deferred if key != "image"]  # image 는 진단 문서에 들어가지 않는다
    if config.manual_ai_enabled and diagnosis_deferred:
        backend_skipped = "DEFERRED 값(" + ", ".join(diagnosis_deferred) + ") 이 남아 실제 계약 검증은 apply 전에 수행합니다"
    elif config.manual_ai_enabled:
        _, backend_config = backend_module.validate_document(json.loads(diagnosis_json), source_root)

    preflight = Preflight(
        config, runner, offline=args.offline,
        create_iam=args.create_iam, create_storageclass=args.create_storageclass,
    )
    cluster = None
    verified_model_arns = None
    if args.offline:
        preflight.report.add("클라우드 점검", "SKIP", "오프라인 검증 모드 — aws/kubectl/docker 호출 0회")
        # 오프라인에서도 모델 점검을 보고서에 남긴다 — manual_ai 사용 시 _json 이
        # SKIP(미확인)으로 기록하고 verified_model_arns 는 None 으로 남아 apply 가 막힌다.
        preflight.model()
    else:
        preflight.tools(need_docker=args.build_image)
        preflight.identity()
        cluster = preflight.cluster()
        preflight.kube_context(cluster)
        preflight.namespace()
        preflight.storage()
        preflight.amp()
        preflight.rds()
        preflight.irsa(cluster)
        preflight.ownership()
        verified_model_arns = preflight.model()
    report = preflight.report
    if backend_skipped:
        report.add("진단 백엔드 계약", "SKIP", backend_skipped)
    if backend_config is not None:
        report.add(
            "진단 백엔드 계약", "PASS",
            "DiagnosisConfig 검증 통과 — targets " + str(len(backend_config.targets)) + "개, 엔진 "
            + ", ".join(sorted({item["engine"] for item in backend_config.targets.values()})),
        )
    cluster_oidc = (((cluster or {}).get("identity") or {}).get("oidc") or {}).get("issuer", "").replace("https://", "")

    text = plan_text(config, bundle, image, rendered, report, source_root)
    if args.command in {"plan", "apply"}:
        print(text)

    if args.command == "render":
        (out_dir / "console-rendered.yaml").write_text(yaml_module.safe_dump_all(rendered), encoding="utf-8")
        (out_dir / "diagnosis.json").write_text(diagnosis_json, encoding="utf-8")
        (out_dir / "deploy-metadata.json").write_text(metadata_json, encoding="utf-8")
        context = out_dir / "build-context"
        context.mkdir(parents=True, exist_ok=True)
        bundle_module.materialize(bundle, context)
        print("렌더링 산출물: " + str(out_dir))
        return EXIT_OK

    if args.command == "plan":
        pending = ["config:" + key for key in config.deferred if key != "image" or not args.build_image]
        image_absent = image == PENDING_IMAGE or image == DEFERRED
        if image_absent and not args.build_image:
            pending.append("image")
        manual_ai_ready = config.manual_ai_enabled and bundle.has(bundle_module.DIAGNOSIS_REL)
        ready_for_apply = not report.failures and not pending and manual_ai_ready
        if args.json:
            print(json.dumps(
                {
                    "command": "plan",
                    "image": image,
                    "pending": pending,
                    "ready_for_apply": ready_for_apply,
                    "expect_pending": bool(args.expect_pending),
                    "bundle_hash": bundle.hash,
                    "bundle_files": len(bundle.entries),
                    "diagnosis_backend_present": bundle.has(bundle_module.DIAGNOSIS_REL),
                    "manual_ai_enabled": config.manual_ai_enabled,
                    "resources": [item["kind"] + "/" + (item.get("metadata") or {}).get("name", "") for item in rendered],
                    "preflight": [{"name": check.name, "status": check.status, "detail": check.detail} for check in report.checks],
                    "missing": missing_summary(report),
                },
                ensure_ascii=False, indent=2))
        if report.failures:
            print("\n❌ 사전 점검 실패 " + str(len(report.failures)) + "건 — apply 할 수 없습니다:")
            for item in missing_summary(report):
                print("   - " + item)
            return EXIT_PREFLIGHT
        if pending:
            print("\n⚠️  신규 설치 경로입니다 — 아직 준비되지 않은 값: " + ", ".join(pending))
            print("   클러스터/AMP/역할/이미지를 만든 뒤 해당 값을 CLI 로 전달해 apply 하세요(그때 강검증합니다).")
            if not args.expect_pending:
                return EXIT_PREFLIGHT
        if image_absent and args.build_image:
            print("\n➖ 이미지는 apply 중 --build-image 로 빌드·푸시할 예정입니다(digest 는 그때 결정됩니다).")
        elif image_absent:
            print("\n⚠️  이미지가 아직 없습니다 — apply 시 --build-image 또는 --image <digest> 가 필요합니다.")
            if not args.expect_pending:
                return EXIT_PREFLIGHT
        if not manual_ai_ready:
            print("\n⚠️  수동 AI 진단이 구성되지 않은 계획입니다(UI 만 배포). 완료로 집계하지 마세요.")
            return EXIT_INCOMPLETE
        if pending:
            # --expect-pending: '예상된 미준비' 만 남은 상태를 기계가 구분할 수 있게 0 으로 끝낸다.
            # 배포 완료가 아니다 — apply 는 아직 할 수 없다.
            print("\n⏸  사전점검은 통과했지만 아직 적용할 수 없습니다(--expect-pending).")
            print("   pending: " + ", ".join(pending))
            print("   ready_for_apply: false")
            print("   이 결과는 '배포 완료' 가 아닙니다 — 위 값을 만든 뒤 같은 설정으로 다시 plan/apply 하세요.")
            return EXIT_OK
        print("\n✅ plan 정상 — 적용하려면 같은 설정으로 apply 를 실행하세요(읽기 전용 단계는 여기서 끝).")
        return EXIT_OK

    if args.command == "build-image":
        if args.offline:
            raise DeployError("offline_build", "오프라인 모드에서는 이미지를 빌드·푸시할 수 없습니다.", "--offline 없이 실행하세요.")
        report.raise_if_failed()
        config.values["_create_ecr"] = args.create_ecr
        digest_reference, created = do_build_image(runner, config, bundle, out_dir, args.platform)
        print("이미지: " + digest_reference + ("  (ECR 저장소 신규 생성)" if created else ""))
        print("이 값을 config 의 image 또는 --image 로 지정해 apply 하세요.")
        return EXIT_OK

    # apply
    if args.offline:
        raise DeployError("offline_apply", "오프라인 모드에서는 apply 할 수 없습니다.", "--offline 없이 실행하세요(plan/render 는 오프라인에서 가능합니다).")
    report.raise_if_failed()
    if not args.yes and not confirm("\n위 계획을 적용하시겠습니까?"):
        print("적용을 중단했습니다(변경 없음).")
        return EXIT_ABORTED
    return do_apply(args, config, bundle, runner, yaml_module, out_dir, report, cluster_oidc, verified_model_arns)


def diagnose_now(config, source_root, args):
    """CloudShell 등에서 UI 없이 즉시 진단. AMP·Bedrock 자격증명은 기본 체인을 쓴다.

    실제 진단 로직은 진단 백엔드(central-console/dbops_console/diagnosis.py)의
    DiagnosisService 가 소유한다. 이 함수는 설정을 검증해 넘기고 결과를 그대로 출력한다.
    """
    if not config.manual_ai_enabled:
        raise DeployError(
            "manual_ai_disabled",
            "manual_ai.enabled=false 이므로 진단을 실행할 수 없습니다.",
            "모델과 diagnosis.targets 를 지정한 설정으로 다시 실행하세요.",
        )
    document = render.diagnosis_document(config)
    module, diagnosis_config = backend_module.validate_document(document, source_root)
    target_id = args.target
    available = list(diagnosis_config.targets)
    if not target_id:
        if len(available) != 1:
            raise DeployError(
                "target_required",
                "진단 대상을 --target 으로 지정하세요. 설정된 대상: " + ", ".join(available),
                "대상이 2개 이상이면 자동 선택하지 않습니다(의도하지 않은 DB 를 진단하지 않기 위해).",
            )
        target_id = available[0]
    if target_id not in diagnosis_config.targets:
        raise DeployError(
            "target_unknown",
            "--target " + target_id + " 는 설정에 없습니다. 설정된 대상: " + ", ".join(available),
            "diagnosis.targets[].id 중 하나를 쓰세요.",
        )
    try:
        service = module.DiagnosisService(diagnosis_config)
        result = service.diagnose(target_id, args.question)
    except module.DiagnosisError as exc:
        raise DeployError(
            "diagnosis_failed",
            "진단이 실패했습니다: " + type(exc).__name__ + ": " + str(exc),
            "증거(AMP 정규 계열) 가 없거나 자격증명/네트워크가 없으면 백엔드는 추정하지 않고 실패를 보고합니다. "
            "status 와 AMP 수집 상태를 먼저 확인하세요.",
        ) from None
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return EXIT_OK


def main(argv=None):
    try:
        return run(argv)
    except OfflineRefused as exc:
        print(exc.render(), file=sys.stderr)
        return EXIT_PREFLIGHT
    except DeployError as exc:
        print(exc.render(), file=sys.stderr)
        if exc.code.startswith("command_") or exc.code in {"tool_missing", "docker_unavailable"}:
            return EXIT_COMMAND
        if exc.code == "preflight_failed" or exc.code == "rollout_failed":
            return EXIT_PREFLIGHT
        return EXIT_CONFIG
    except KeyboardInterrupt:
        print("중단했습니다.", file=sys.stderr)
        return EXIT_ABORTED


if __name__ == "__main__":
    sys.exit(main())
