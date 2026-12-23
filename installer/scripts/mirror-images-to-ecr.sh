#!/bin/bash
# =============================================================================
# Docker Hub → ECR 이미지 미러링 스크립트 (CMN-DOCKER-RATELIMIT 대응)
# =============================================================================
# 대규모 핸즈온랩에서 Docker Hub rate limit(무인증 100 pull/6h per IP) 오류를
# 방지하기 위해, 모니터링 이미지를 워크샵 전용 ECR로 미러링한다.
#
# 사용법:
#   export AWS_REGION=ap-northeast-2          # 미설정 시 aws configure 값 사용
#   export ECR_NAMESPACE=db-monitoring        # ECR repo 접두사 (기본값)
#   ./scripts/mirror-images-to-ecr.sh
#
# 배포 시:
#   export IMAGE_REGISTRY="<account>.dkr.ecr.<region>.amazonaws.com/db-monitoring"
#   ./deploy.sh
# =============================================================================
set -euo pipefail

AWS_REGION="${AWS_REGION:-$(aws configure get region)}"
if [ -z "$AWS_REGION" ]; then
  echo "ERROR: AWS_REGION이 설정되지 않았습니다. export AWS_REGION=... 후 재실행하세요." >&2
  exit 1
fi
ACCOUNT_ID="$(aws sts get-caller-identity --query Account --output text)"
ECR_PREFIX="${ACCOUNT_ID}.dkr.ecr.${AWS_REGION}.amazonaws.com"
NAMESPACE="${ECR_NAMESPACE:-db-monitoring}"

# 미러링할 이미지 목록 (source | ECR repo 이름)
IMAGES=(
  "prom/mysqld-exporter:v0.16.0|mysqld-exporter"
  "oliver006/redis_exporter:v1.62.0|redis-exporter"
  "prometheuscommunity/postgres-exporter:v0.16.0|postgres-exporter"
  "awaragi/prometheus-mssql-exporter:v1.3.0|mssql-exporter"
  "burningalchemist/sql_exporter:0.14.3|sql-exporter"
  "container-registry.oracle.com/database/observability-exporter:2.5.0|oracle-exporter"
  "prom/prometheus:v2.53.0|prometheus"
  "jimmidyson/configmap-reload:v0.12.0|configmap-reload"
)

# ECR 로그인
aws ecr get-login-password --region "$AWS_REGION" \
  | docker login --username AWS --password-stdin "$ECR_PREFIX"

for entry in "${IMAGES[@]}"; do
  src="${entry%%|*}"
  repo="${NAMESPACE}/${entry##*|}"
  tag="${src##*:}"
  dst="${ECR_PREFIX}/${repo}:${tag}"

  # ECR 리포지토리 생성 (이미 있으면 무시)
  aws ecr describe-repositories --repository-names "$repo" --region "$AWS_REGION" >/dev/null 2>&1 \
    || aws ecr create-repository --repository-name "$repo" --region "$AWS_REGION" >/dev/null

  echo "미러링: ${src} -> ${dst}"
  docker pull "$src"
  docker tag "$src" "$dst"
  docker push "$dst"
done


# =============================================================================
# [DEP-020] discovery CronJob 전용 이미지 빌드/푸시
# =============================================================================
# auto-discovery/discovery-cronjob.yaml 의 discovery 컨테이너는 runAsUser:1000(비루트)
# 라서 런타임 패키지 설치가 불가능하다. discovery.sh 는 aws-cli + jq + envsubst(gettext)
# + python3 + pyyaml + kubectl 을 요구하므로, 이 도구들을 모두 포함한 전용 이미지를 미리
# 빌드해 ECR 로 올리고 discovery-cronjob.yaml 의 image: 를 그 경로로 교체한다.
DISCOVERY_REPO="${NAMESPACE}/discovery-tools"
DISCOVERY_TAG="2.15.0"
DISCOVERY_DST="${ECR_PREFIX}/${DISCOVERY_REPO}:${DISCOVERY_TAG}"
aws ecr describe-repositories --repository-names "$DISCOVERY_REPO" --region "$AWS_REGION" >/dev/null 2>&1 \
  || aws ecr create-repository --repository-name "$DISCOVERY_REPO" --region "$AWS_REGION" >/dev/null

echo "빌드: discovery-tools 전용 이미지 -> ${DISCOVERY_DST}"
DISCOVERY_BUILD_DIR="$(mktemp -d)"
# kubectl 은 이 전용 이미지에 포함된다(CronJob 은 initContainer 없이 이 kubectl 을 직접 사용). EKS 1.32 계열.
cat > "${DISCOVERY_BUILD_DIR}/Dockerfile" <<'DOCKERFILE'
FROM public.ecr.aws/aws-cli/aws-cli:2.15.0
# aws-cli 공식 이미지는 Amazon Linux 기반 → yum 사용 가능(빌드 타임에만, 런타임 설치 아님)
RUN yum install -y jq gettext python3 python3-pip tar gzip coreutils \
    && pip3 install --no-cache-dir pyyaml \
    && KVER="v1.32.0" \
    && curl -fsSL "https://dl.k8s.io/release/${KVER}/bin/linux/amd64/kubectl" -o /usr/local/bin/kubectl \
    && chmod +x /usr/local/bin/kubectl \
    && yum clean all && rm -rf /var/cache/yum
# discovery.sh 가 비루트(UID 1000)로 실행되므로 전용 유저 생성
RUN useradd -u 1000 -m discovery || true
USER 1000
ENTRYPOINT []
DOCKERFILE
docker build -t "$DISCOVERY_DST" "$DISCOVERY_BUILD_DIR"

# [자동발견 선행조건1] UID 1000(비루트)로 필수 도구가 실제 실행 가능한지 빌드 직후 검증한다.
#   discovery.sh 는 runAsUser:1000 으로 돌고 런타임 패키지 설치가 불가하므로, 도구 누락은
#   반드시 '빌드 단계'에서 잡아야 한다(런타임 ImagePullBackOff/CrashLoop 전에).
echo "검증: UID 1000 으로 aws/jq/kubectl/python3-yaml/envsubst/sha1sum/md5sum 실행 가능 여부"
if ! docker run --rm --user 1000 --entrypoint sh "$DISCOVERY_DST" -c \
     'aws --version && jq --version && kubectl version --client=true && python3 -c "import yaml" && command -v envsubst && command -v sha1sum && command -v md5sum'; then
  echo "ERROR: discovery-tools 이미지가 UID 1000 에서 필수 도구(aws/jq/kubectl/python3-yaml/envsubst/sha1sum/md5sum) 실행에 실패했습니다. Dockerfile 을 수정하세요." >&2
  rm -rf "$DISCOVERY_BUILD_DIR"
  exit 1
fi

docker push "$DISCOVERY_DST"
rm -rf "$DISCOVERY_BUILD_DIR"

# [자동발견 선행조건1] 설계 정본 요구: config/매니페스트의 image: 는 tag 가 아니라
#   변경 불가능한 digest(URI@sha256:...)로 고정한다. push 직후 ECR 에서 digest 를 조회한다.
#   digest 고정이 계약이므로, 조회 실패 시 tag 로 폴백하지 않고 '비영 종료'한다(가변 tag 배포 방지).
DISCOVERY_DIGEST=$(aws ecr describe-images \
  --repository-name "$DISCOVERY_REPO" --region "$AWS_REGION" \
  --image-ids imageTag="$DISCOVERY_TAG" \
  --query 'imageDetails[0].imageDigest' --output text 2>/dev/null)
if [ -z "${DISCOVERY_DIGEST}" ] || [ "${DISCOVERY_DIGEST}" = "None" ]; then
  echo "ERROR: discovery-tools digest 조회 실패 — digest 고정 계약상 tag 폴백을 허용하지 않습니다." >&2
  echo "  수동 확인: aws ecr describe-images --repository-name ${DISCOVERY_REPO} --region ${AWS_REGION} --image-ids imageTag=${DISCOVERY_TAG}" >&2
  exit 1
fi
# digest 형식 검증: sha256:<64 hex>. 비정상 응답(잘못된 digest)이 참조로 흘러가지 않도록 차단.
if ! printf '%s' "${DISCOVERY_DIGEST}" | grep -qE '^sha256:[0-9a-f]{64}$'; then
  echo "ERROR: digest 형식이 올바르지 않습니다: '${DISCOVERY_DIGEST}' (기대: sha256:<64 hex>)" >&2
  exit 1
fi
DISCOVERY_IMAGE_REF="${ECR_PREFIX}/${DISCOVERY_REPO}@${DISCOVERY_DIGEST}"
echo "  discovery-tools 이미지(digest 고정): ${DISCOVERY_IMAGE_REF}"

echo ""
echo "완료. 자동 발견을 활성화하려면 아래 digest 참조(tag 아님)를 설정하세요:"
echo "  config.yaml 의 monitoring.auto_discovery.image 에 지정:"
echo "    image: \"${DISCOVERY_IMAGE_REF}\""
echo "  (deploy.sh 가 이 값을 CronJob image 로 주입합니다 — discovery-cronjob.yaml 을 직접 편집하지 마세요.)"
