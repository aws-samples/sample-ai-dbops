"""ECR 이미지 빌드/푸시. apply 경로에서 명시 요청(--build-image)일 때만 실행된다.

원칙:
  - buildx·멀티아키 빌더를 가정하지 않는다. 기본 `docker build --platform linux/amd64` 만 쓴다
    (CloudShell·일반 Docker 어디서나 동작. 노드가 arm64 라면 --platform 을 바꿔 전달해야 한다)
  - 푸시 후 ECR 이 보고한 digest 만 매니페스트에 넣는다(태그 참조 금지)
  - 저장소가 이미 있으면 소유 태그를 확인하고, 남의 저장소에는 푸시하지 않는다
  - 런타임에 pip install 을 하지 않는다(의존성은 이미지 빌드 시 고정)
"""
import json

from .errors import DeployError

PLATFORM = "linux/amd64"


def preflight(runner):
    runner.require("docker", "docker 를 설치하거나 AWS CloudShell 에서 실행하세요(CloudShell 은 docker 를 제공합니다).")
    result = runner.run(["docker", "version", "--format", "{{.Server.Version}}"], check=False)
    if result.code != 0 or not result.out.strip():
        raise DeployError(
            "docker_unavailable",
            "docker 데몬에 접속할 수 없습니다.",
            "CloudShell 에서는 `docker version` 이 동작하는지 먼저 확인하세요. 원격 빌드가 불가하면 "
            "다른 환경에서 빌드·푸시한 뒤 image: <repo>@sha256:... 로 digest 를 직접 지정하세요.",
        )
    return result.out.strip()


def repository_uri(config):
    return config.ecr_registry + "/" + config["ecr_repository"]


def ensure_repository(runner, config, create=False):
    """저장소 존재/소유 확인. create=True 일 때만 '우리 저장소' 를 만든다."""
    name, region = config["ecr_repository"], config["region"]
    described = runner.run(
        ["aws", "ecr", "describe-repositories", "--repository-names", name, "--region", region, "--output", "json"],
        check=False,
    )
    if described.code == 0:
        payload = json.loads(described.out)
        repository = payload["repositories"][0]
        tags = runner.run(["aws", "ecr", "list-tags-for-resource", "--resource-arn", repository["repositoryArn"], "--region", region, "--output", "json"], check=False)
        existing = {}
        if tags.code == 0 and tags.out.strip():
            existing = {item["Key"]: item["Value"] for item in json.loads(tags.out).get("tags", [])}
        expected = config.ownership_tags
        conflict = {key: existing[key] for key in expected if key in existing and existing[key] != expected[key]}
        if conflict:
            raise DeployError(
                "ecr_not_ours",
                "ECR 저장소 " + name + " 는 다른 환경 소유로 태깅돼 있습니다: " + json.dumps(conflict, ensure_ascii=False),
                "남의 저장소에 푸시하지 않습니다. ecr_repository 이름을 바꾸거나 소유자와 확인하세요.",
            )
        return repository["repositoryUri"], False
    if "RepositoryNotFoundException" not in described.err:
        raise DeployError("ecr_describe_failed", "ECR 저장소 조회에 실패했습니다: " + name, (described.err.strip() or "")[:600])
    if not create:
        raise DeployError(
            "ecr_missing",
            "ECR 저장소가 없습니다: " + name,
            "저장소를 이 도구가 만들려면 --create-ecr(MANAGEMENT_CREATE_ECR=true)을 지정하세요.\n"
            "직접 만들려면: aws ecr create-repository --repository-name " + name + " --region " + region
            + " --image-scanning-configuration scanOnPush=true --image-tag-mutability IMMUTABLE",
        )
    tag_args = []
    for key, value in config.ownership_tags.items():
        tag_args += ["Key=" + key + ",Value=" + value]
    created = runner.run(
        [
            "aws", "ecr", "create-repository", "--repository-name", name, "--region", region,
            "--image-tag-mutability", "IMMUTABLE",
            "--image-scanning-configuration", "scanOnPush=true",
            "--encryption-configuration", "encryptionType=AES256",
            "--tags",
        ] + tag_args + ["--output", "json"]
    )
    return json.loads(created.out)["repository"]["repositoryUri"], True


def login(runner, config):
    password = runner.run(["aws", "ecr", "get-login-password", "--region", config["region"]])
    runner.run(
        ["docker", "login", "--username", "AWS", "--password-stdin", config.ecr_registry],
        stdin=password.out.strip(),
        secret_stdin=True,
    )


def build(runner, context_dir, local_tag, platform=PLATFORM):
    runner.run(
        [
            "docker", "build",
            "--platform", platform,
            "--file", str(context_dir / "Dockerfile"),
            "--tag", local_tag,
            str(context_dir),
        ]
    )


def push(runner, config, local_tag, remote_tag):
    runner.run(["docker", "tag", local_tag, remote_tag])
    runner.run(["docker", "push", remote_tag])
    tag = remote_tag.rsplit(":", 1)[1]
    described = runner.run(
        [
            "aws", "ecr", "describe-images", "--repository-name", config["ecr_repository"],
            "--image-ids", "imageTag=" + tag, "--region", config["region"], "--output", "json",
        ]
    )
    details = json.loads(described.out).get("imageDetails") or []
    digest = details[0].get("imageDigest") if details else None
    if not digest or not digest.startswith("sha256:"):
        raise DeployError("digest_missing", "푸시한 이미지의 digest 를 ECR 에서 확인하지 못했습니다.", "ECR 콘솔에서 이미지 상태를 확인한 뒤 image: <repo>@sha256:... 로 직접 지정하세요.")
    return repository_uri(config) + "@" + digest
