"""테스트 공용 픽스처. 외부 호출(AWS/kubectl/docker/openssl)은 전부 FakeRunner 로 대체한다.

경로는 '마커 파일' 로 찾는다 — 이 테스트들이 deploy-patch/tests 에 있든, 설치 후
저장소의 scripts/tests/dbops_management (또는 scripts/lib/dbops_management/tests) 로
복사됐든 같은 코드가 돌아야 하기 때문이다. 부모 디렉터리 개수(parents[1])에 기대지 않는다.
"""
import copy
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
#: 설치기 트리의 기준점. scripts/lib/dbops_management/config.py 를 가진 조상을 찾는다.
LIB_REL = Path("scripts") / "lib" / "dbops_management" / "config.py"


def _find_install_root(start):
    for candidate in (start, *start.parents):
        if (candidate / LIB_REL).is_file():
            return candidate
    # tests 가 dbops_management 패키지 안/아래로 복사된 경우: 패키지 폴더에서 거꾸로 올라간다
    for candidate in (start, *start.parents):
        if candidate.name == "dbops_management" and (candidate / "config.py").is_file():
            return candidate.parent.parent.parent  # <root>/scripts/lib/dbops_management → <root>
    raise RuntimeError(
        "설치기 트리를 찾을 수 없습니다(scripts/lib/dbops_management/config.py). "
        "테스트를 설치기 트리 안이나 그 하위에 두세요: " + str(start)
    )


INSTALL_ROOT = _find_install_root(HERE)
LIB_ROOT = INSTALL_ROOT / "scripts" / "lib"
IMAGE_DIR = INSTALL_ROOT / "image"
MANIFEST_DIR = INSTALL_ROOT / "manifests"
DOCS_DIR = INSTALL_ROOT / "docs"
WRAPPER = INSTALL_ROOT / "scripts" / "deploy-management.sh"
#: 과거 이름(이 패치의 기존 테스트 호환). 재배치 후에도 같은 값을 가리킨다.
PATCH_ROOT = INSTALL_ROOT

for candidate in (str(LIB_ROOT), str(IMAGE_DIR)):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

#: 콘솔 소스(= 번들 대상 저장소 루트). 설치기가 저장소에 들어간 경우는 저장소 루트 자신이고,
#: 스테이징 레이아웃(dbops-ui-ai-*/deploy-patch) 인 경우는 형제 디렉터리 workshop/production 이다.
CONSOLE_MARKER = Path("central-console") / "console.py"


def _edition_sources():
    found = {}
    for candidate in (INSTALL_ROOT, INSTALL_ROOT.parent / "workshop", INSTALL_ROOT.parent / "production"):
        if not (candidate / CONSOLE_MARKER).is_file():
            continue
        name = "production" if (candidate / "config.yaml").is_file() else "workshop"
        found.setdefault(name, candidate)
    return found


EDITION_SOURCES = _edition_sources()
#: 기본 edition/소스. 설치된 저장소 한쪽만 있으면 그쪽을 쓴다(스테이징에서는 workshop).
if (INSTALL_ROOT / CONSOLE_MARKER).is_file():
    # 설치된 판본 자신을 먼저 검사한다. 형제 Workshop 때문에 Production 시험이 바뀌면 안 된다.
    EDITION = "production" if (INSTALL_ROOT / "config.yaml").is_file() else "workshop"
else:
    EDITION = "workshop" if "workshop" in EDITION_SOURCES else (next(iter(EDITION_SOURCES), "workshop"))
SOURCE = EDITION_SOURCES.get(EDITION, INSTALL_ROOT)
NAMESPACE = {"workshop": "observability", "production": "db-monitoring"}[EDITION]
#: 과거 이름(소스가 없으면 '스테이징되지 않음' 으로 skip 되도록 경로만 유지한다).
WORKSHOP_SOURCE = EDITION_SOURCES.get("workshop", INSTALL_ROOT.parent / "workshop")
PRODUCTION_SOURCE = EDITION_SOURCES.get("production", INSTALL_ROOT.parent / "production")
STAGED_ROOT = INSTALL_ROOT.parent

BASE = {
    "edition": EDITION,
    "account_id": "111122223333",
    "region": "ap-northeast-2",
    "namespace": NAMESPACE,
    "eks_cluster_name": "dbops-" + EDITION,
    "amp_workspace_id": "ws-11111111-2222-3333-4444-555555555555",
    "service_account": "dbops-console",
    "role_arn": "arn:aws:iam::111122223333:role/dbops-console-irsa",
    "storage_class": "gp3",
    "state_storage": "5Gi",
    "ecr_repository": "dbops-console",
    "image": "111122223333.dkr.ecr.ap-northeast-2.amazonaws.com/dbops-console@sha256:" + "a" * 64,
    "ownership_tags": {"dbops.aws/component": "management-console", "dbops.aws/environment": EDITION},
    "manual_ai": {"enabled": True, "model_id": "anthropic.claude-3-5-sonnet-20241022-v2:0"},
    "verify_rds_identifiers": [],
    "diagnosis": {"targets": [{"id": "workshop-pg", "engine": "postgresql", "labels": {"db_instance": "workshop-pg"}}]},
}


def document(**overrides):
    value = copy.deepcopy(BASE)
    value.update(copy.deepcopy(overrides))
    return value


def config(**overrides):
    from dbops_management.config import load

    return load(document(**overrides))


CLUSTER_ARN = "arn:aws:eks:ap-northeast-2:111122223333:cluster/" + BASE["eks_cluster_name"]
OIDC_ISSUER = "https://oidc.eks.ap-northeast-2.amazonaws.com/id/ABCDEF"
ENDPOINT = "https://ABCDEF.gr7.ap-northeast-2.eks.amazonaws.com"

CLUSTER_JSON = json.dumps({
    "cluster": {"arn": CLUSTER_ARN, "status": "ACTIVE", "endpoint": ENDPOINT,
                "identity": {"oidc": {"issuer": OIDC_ISSUER}}}
})
KUBE_CONTEXT_JSON = json.dumps({
    "contexts": [{"name": CLUSTER_ARN}],
    "clusters": [{"name": CLUSTER_ARN, "cluster": {"server": ENDPOINT}}],
})
AMP_JSON = json.dumps({
    "workspace": {"arn": "arn:aws:aps:ap-northeast-2:111122223333:workspace/" + BASE["amp_workspace_id"],
                  "status": {"statusCode": "ACTIVE"}}
})
ROLE_JSON = json.dumps({
    "Role": {
        "Arn": BASE["role_arn"],
        "Tags": [{"Key": key, "Value": value} for key, value in BASE["ownership_tags"].items()],
        "AssumeRolePolicyDocument": {"Statement": [{"Condition": {"StringEquals": {
            OIDC_ISSUER.replace("https://", "") + ":sub":
                "system:serviceaccount:" + NAMESPACE + ":" + BASE["service_account"],
        }}}]},
    }
})


def happy_responses():
    """모든 사전 점검이 통과하는 FakeRunner 응답표."""
    not_found = (1, "", 'Error from server (NotFound): deployments.apps "x" not found')
    return {
        "aws sts get-caller-identity": '{"Account":"111122223333","Arn":"arn:aws:iam::111122223333:user/op"}',
        "aws eks describe-cluster": CLUSTER_JSON,
        "kubectl config view": KUBE_CONTEXT_JSON,
        "kubectl get namespace " + NAMESPACE: json.dumps({"metadata": {"name": NAMESPACE}}),
        "kubectl get storageclass gp3": '{"provisioner":"ebs.csi.aws.com"}',
        "kubectl get csidrivers": '{"items":[{"metadata":{"name":"ebs.csi.aws.com"}}]}',
        "aws amp describe-workspace": AMP_JSON,
        "aws iam get-role": ROLE_JSON,
        "aws bedrock get-foundation-model": '{"modelDetails":{"modelId":"anthropic.claude-3-5-sonnet-20241022-v2:0"}}',
        "kubectl get serviceaccount/dbops-console": not_found,
        "kubectl get pvc/dbops-console-state": not_found,
        "kubectl get service/dbops-console": not_found,
        "kubectl get deployment/dbops-console": not_found,
        "kubectl get configmap/dbops-console-config": not_found,
        "kubectl get secret/dbops-console-admin": not_found,
        "kubectl get secret/dbops-console-tls": not_found,
    }

#: platform_health.py 는 Health 담당이 central-console 에 넣는 모듈이다. 번들 필수목록에
#: 이미 선언했으므로 도착 전에는 plan/apply 가 bundle_incomplete(exit 30) 로 의도적으로
#: 막힌다 — 그 구간에서는 plan 결과를 검증하는 테스트를 건너뛰고, 차단 자체만 확인한다.
HEALTH_REL = "central-console/dbops_console/platform_health.py"
HEALTH_STAGED = (SOURCE / HEALTH_REL).is_file()
HEALTH_PENDING_REASON = "platform_health.py 미도착 — plan 이 bundle_incomplete 로 의도적 차단"

