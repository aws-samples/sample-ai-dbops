# ─────────────────────────────────────────────────────────────────────
# AI DBOps — Tier 1 트리거 서비스 이미지 (python -m trigger.service)
# ─────────────────────────────────────────────────────────────────────
# 빌드 컨텍스트는 반드시 ai-agent/ (trigger/ 와 lambda/ 를 함께 담아야 한다):
#   docker build -f ai-agent/trigger/Dockerfile -t <repo>:<tag> ai-agent
#
# 배포 스크립트(setup/deploy-trigger.sh)는 이미지를 빌드·푸시하지 않는다.
# 이미 푸시된 불변 참조(<repo>@sha256:...)를 TRIGGER_IMAGE 로 받기만 한다.
#
# 보안 전제:
#   - 비루트(10001) 실행, 쓰기 가능한 경로는 마운트된 /state 와 /tmp 뿐
#   - 루트 파일시스템은 readOnlyRootFilesystem:true 로 마운트된다(deployment.yaml)
#   - /state 는 EBS(RWO) PVC. fsGroup 으로 그룹 쓰기 권한을 받는다 → 그룹 쓰기 비트 부여
#   - DB 접속 없음(report_only). DB 드라이버/클라이언트를 설치하지 않는다
#   - db_logs 는 CloudWatch Logs 를 읽기만 한다(FilterLogEvents/DescribeLogStreams).
#     로그 생산 설정(로그 내보내기·파라미터 그룹·ElastiCache 로그 전송)은 바꾸지 않는다
# ─────────────────────────────────────────────────────────────────────
FROM public.ecr.aws/docker/library/python:3.12-slim-bookworm

# PYTHONDONTWRITEBYTECODE: readOnlyRootFilesystem 에서 .pyc 쓰기 시도를 없앤다
# PYTHONUNBUFFERED: 컨테이너 로그(stdout)를 지연 없이 내보낸다
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app:/app/lambda \
    TRIGGER_STATE_DIR=/state \
    OPERATION_MODE=report_only

WORKDIR /app

# 의존성만 먼저 복사해 레이어 캐시를 유지한다. 순수 Python wheel 뿐이라 빌드 툴체인이 필요 없다.
COPY trigger/requirements.txt /app/trigger/requirements.txt
RUN python3 -m pip install --no-cache-dir --upgrade pip \
 && python3 -m pip install --no-cache-dir -r /app/trigger/requirements.txt \
 && python3 -m pip check

# 애플리케이션 코드. 디렉터리 전체 COPY 를 피해 __pycache__/테스트 산출물이 이미지에 섞이지 않게 한다.
# amp.py(AMP SigV4 질의) 와 admin.py(오프라인 reconcile CLI) 는 필수다.
#   amp.py 누락 → service.main 의 `from .amp import AmpSource` 가 기동 즉시 실패
#   admin.py 누락 → 블록된 서버를 해제할 수단이 없어진다.
#     주의: 실행 중 Pod 에 kubectl exec 로는 쓸 수 없다. admin 도 /state/process.lock 을
#     flock 으로 단독 점유해야 하므로 서비스가 떠 있으면 실패한다.
#     절차: deployment/ai-trigger 를 replicas=0 으로 내린 뒤, 같은 PVC(ai-trigger-state)를
#           마운트한 일회성 유지보수 Pod 를 이 이미지로 띄워 실행한다
#           (python3 -m trigger.admin --state /state --server <id> ...), 작업 후 replicas=1 복귀.
COPY trigger/__init__.py trigger/admin.py trigger/amp.py trigger/config.py \
     trigger/engine.py trigger/rules.py trigger/runtime.py trigger/service.py \
     trigger/store.py /app/trigger/
# runtime.py 가 sys.path 에 추가해 import 하는 공용 모듈(모델 설정·대상 컨텍스트·교차판별).
COPY lambda/aiops_common.py lambda/invoke_harness.py /app/lambda/

# DB 로그 수집 패키지(db_logs). 디렉터리 전체를 복사한다 — 모듈이 추가되어도
# Dockerfile 수정 없이 패키지 형태(디렉터리+__init__.py)가 그대로 보존되어야 하고,
# 평탄화하면 `python3 -m db_logs` 와 상대 import 가 깨진다.
#   복사 후 __pycache__/테스트 산출물은 제거한다(이미지 위생 + readOnlyRootFilesystem).
#   필수 모듈(__init__.py, __main__.py, config.py)이 없으면 빌드를 실패시킨다:
#   누락된 채 배포되면 로그 증거가 "조용히 없음" 이 된다.
COPY db_logs/ /app/db_logs/
RUN find /app/db_logs -name '__pycache__' -type d -prune -exec rm -rf {} + \
 && find /app/db_logs -name '*.pyc' -delete \
 && for f in __init__.py __main__.py config.py; do \
        [ -f "/app/db_logs/$f" ] || { echo "ERROR: db_logs/$f missing" >&2; exit 1; }; \
    done \
 && python3 -c "import sys; sys.path.insert(0, '/app'); import db_logs"

# 운영 설정의 유일한 출처는 ConfigMap 이며, 경로는 DB_LOG_CONFIG 가 명시한다
# (deployment.yaml: DB_LOG_CONFIG=/config/ai-db-logs.yaml).
# 이미지에 들어가는 아래 사본은 '오프라인 이미지 점검용 기준 파일'이다.
#   - ConfigMap 항목이 빠졌는데 이 사본으로 조용히 대체하면 운영자가 의도한
#     제외 범위·한도·enabled:false 가 무시된 채 수집이 돌 수 있다. 그래서
#     배포 렌더러(setup/deploy-trigger.sh)가 DB_LOG_CONFIG 가 가리키는 파일이
#     ConfigMap 에 실제로 실려 있는지 확인하고, 아니면 배포를 중단한다.
#   - 런타임에서 DB_LOG_CONFIG 경로를 읽지 못하면 그것은 "기본값으로 진행"이 아니라
#     수집 비활성 + 사유 보고 대상이다(수집 오류가 다른 진단·메트릭 수집을 중단시키지는 않는다).
COPY config/ai-db-logs.yaml /app/config/ai-db-logs.yaml

# 오프라인 이미지 점검: 설정 스키마와 패키지 버전이 서로 맞는지 빌드 시점에 확인한다.
# 클라우드 호출이 없고(검증만) 네트워크도 쓰지 않는다. 불일치면 이미지를 만들지 않는다.
RUN PYTHONPATH=/app python3 -m db_logs --validate --config /app/config/ai-db-logs.yaml

# /config 는 ConfigMap(읽기전용), /state 는 PVC 마운트 지점.
# fsGroup 이 볼륨 소유 그룹을 바꾸므로 그룹 쓰기 비트와 그룹 0 을 미리 맞춘다.
RUN groupadd --system --gid 10001 aitrigger \
 && useradd --system --uid 10001 --gid 10001 --home-dir /app --shell /usr/sbin/nologin aitrigger \
 && mkdir -p /config /state \
 && chown -R 10001:0 /app /state \
 && chmod -R g+rX /app \
 && chmod 0775 /state \
 && chmod 0555 /config

USER 10001:10001

# 설정 검증만 수행(클라우드 호출 없음). 배포 스크립트·이미지 점검에서 사용한다.
#   docker run --rm -v "$PWD/config:/config:ro" <image> --config /config --validate
ENTRYPOINT ["python3", "-m", "trigger.service"]
CMD ["--config", "/config"]
