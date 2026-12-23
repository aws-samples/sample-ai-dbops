# ─────────────────────────────────────────────────────────────────────
# AI DBOps DAILY 이미지: 묶음 일일 보고 수집기(python -m daily.reporting_service, 기본)와
#            레거시 대상별 서비스(python -m daily.service, deployment.yaml 이 command 로 지정)
# ─────────────────────────────────────────────────────────────────────
# 빌드 컨텍스트는 ai-agent/ 다 (트리거 이미지와 동일 규칙):
#   docker build -f ai-agent/daily/Dockerfile -t <repo>:<tag> ai-agent
#   SQL Server 대상을 수집하려면: --build-arg WITH_SQLSERVER=true (아래 2단계 참고)
#
# 설치 콘솔의 '일일 보고 수집기 이미지 준비'(installer/console/lib/operations.py)가 이 파일로
# 빌드·푸시하고 digest 를 기록한다. 레거시 배포 스크립트(setup/deploy-daily.sh)는 빌드·푸시하지
# 않고 이미 푸시된 불변 참조(<repo>@sha256:...)를 DAILY_IMAGE 로 받기만 한다.
#
# ⚠️ 본 작업에서는 docker build 를 실행하지 않았다(오프라인 산출물).
#    최초 빌드 시 1회 실제 검증이 필요하다 — 특히 WITH_SQLSERVER=true 레이어.
#
# 보안 전제:
#   - 비루트(10001) 실행, 쓰기 가능한 경로는 마운트된 /state 와 /tmp 뿐
#   - 루트 파일시스템은 readOnlyRootFilesystem:true 로 마운트된다(deployment.yaml)
#   - /state 는 EBS(RWO) PVC. fsGroup 으로 그룹 쓰기 권한을 받는다 → 그룹 쓰기 비트 부여
#   - 트리거 이미지와 달리 이 서비스는 DB 에 접속한다(파라미터·오브젝트 조회).
#     조회 전용이며 DDL/DML 을 실행하지 않는다. LLM(Bedrock/AgentCore) 호출은 전혀 없다
# ─────────────────────────────────────────────────────────────────────
FROM public.ecr.aws/docker/library/python:3.12-slim-bookworm

# PYTHONDONTWRITEBYTECODE: readOnlyRootFilesystem 에서 .pyc 쓰기 시도를 없앤다
# PYTHONUNBUFFERED: 컨테이너 로그(stdout)를 지연 없이 내보낸다
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    DAILY_STATE_DIR=/state \
    OPERATION_MODE=report_only

WORKDIR /app

# ── 1단계: Python 의존성 (전부 순수 Python 또는 manylinux wheel) ─────
# daily/requirements.txt 의 모든 항목은 wheel 로 설치되므로 빌드 툴체인이 필요 없다.
#   pymysql / oracledb(thin) / redis : 순수 Python
#   psycopg2-binary                  : manylinux wheel (libpq 포함)
#   pyodbc                           : cp312 manylinux wheel 존재 → pip 설치는 성공한다.
#                                      단, 실제 접속에는 아래 2단계의 ODBC 시스템 드라이버가 필요하다
COPY daily/requirements.txt /app/daily/requirements.txt
RUN python3 -m pip install --no-cache-dir --upgrade pip \
 && python3 -m pip install --no-cache-dir -r /app/daily/requirements.txt \
 && python3 -m pip check

# ── 2단계(선택): SQL Server ODBC 시스템 드라이버 ────────────────────
# pyodbc 는 1단계에서 이미 설치된다(import 가능). 그러나 pyodbc 는 드라이버 매니저일 뿐이고,
# 실제 접속에는 벤더 ODBC 드라이버가 OS 에 있어야 한다:
#   msodbcsql18 (Microsoft 저장소 packages.microsoft.com, ACCEPT_EULA=Y 동의 필요) + unixodbc
# 이 부분만 pip 로 해결되지 않으므로 선택 레이어로 분리했다. 기본값은 비활성이다.
#   켤 때 비용: 이미지 약 +200MB, 빌드 시 Microsoft 저장소에 대한 외부 의존성
#   끌 때 결과: pyodbc.drivers() 가 빈 목록 → SQL Server 접속 불가
# 운영 규칙(조용한 누락 금지): 설정에 SQL Server 대상이 있는데 드라이버가 없으면
#   adapters/collectors 의 검증이 실패해야 한다. "6개 엔진 지원 완료" 를 드라이버 없이
#   주장하지 않는다. 이미지 자체 점검은 아래 ODBC_DRIVER_PROBE 로 남긴다.
ARG WITH_SQLSERVER=false
RUN if [ "${WITH_SQLSERVER}" = "true" ]; then \
        set -eux; \
        apt-get update; \
        apt-get install -y --no-install-recommends ca-certificates curl gnupg; \
        curl -fsSL https://packages.microsoft.com/keys/microsoft.asc \
            | gpg --dearmor -o /usr/share/keyrings/microsoft-prod.gpg; \
        echo "deb [arch=amd64,arm64 signed-by=/usr/share/keyrings/microsoft-prod.gpg] https://packages.microsoft.com/debian/12/prod bookworm main" \
            > /etc/apt/sources.list.d/mssql-release.list; \
        apt-get update; \
        ACCEPT_EULA=Y apt-get install -y --no-install-recommends msodbcsql18 unixodbc; \
        apt-get purge -y --auto-remove curl gnupg; \
        rm -rf /var/lib/apt/lists/*; \
        python3 -c "import pyodbc,sys;d=pyodbc.drivers();print('ODBC drivers:',d);sys.exit(0 if any('SQL Server' in x for x in d) else 1)"; \
    else \
        echo "WITH_SQLSERVER=false — msodbcsql18 미설치. pyodbc 는 import 되지만 SQL Server 접속은 불가합니다."; \
    fi

# ── 2.5단계(선택): 사설 CA 를 OS 신뢰 저장소에 등록 ───────────────────
# [FullScan3x F4] adapters.py 는 SQL Server TLS 를 Encrypt=yes;TrustServerCertificate=no(체인·호스트명 검증)로
#   연결하고 CA 번들을 ServerCertificate 로 넣지 않는다(그 옵션은 인증서 파일 '정확 일치'이지 CA 체인 검증이 아님).
#   따라서 사설 CA 로 서명된 RDS/자체 SQL Server 인증서를 검증하려면, CA 가 '이미지의 OS 신뢰 저장소'에
#   설치돼 있어야 한다. config 로 마운트되는 tls_ca_bundle 경로(런타임, 읽기전용·비루트)는 신뢰 등록이 아니다
#   (경로 존재가 검증 가능성을 보장하지 않음). 운영자 승인 CA 를 '빌드 시점'에 불변 이미지로 등록한다.
#   사용법: --build-arg TLS_CA_FILE=certs/private-ca.pem (빌드 컨텍스트 ai-agent/ 기준 상대경로, PEM).
#   미지정(기본)이면 이 레이어는 아무 것도 하지 않는다(공개 CA 나 아래 2.6단계의 RDS 번들로 충분한 경우).
ARG TLS_CA_FILE=
COPY daily/ca-trust/ /tmp/ca-trust/
RUN set -eux; \
    if [ -n "${TLS_CA_FILE}" ]; then \
        test -f "/tmp/ca-trust/$(basename "${TLS_CA_FILE}")" \
            || { echo "ERROR: TLS_CA_FILE 지정됐으나 daily/ca-trust/ 에 해당 PEM 이 없습니다: ${TLS_CA_FILE}"; exit 1; }; \
        apt-get update; \
        apt-get install -y --no-install-recommends ca-certificates; \
        install -m 0644 "/tmp/ca-trust/$(basename "${TLS_CA_FILE}")" \
            "/usr/local/share/ca-certificates/dbops-private-ca.crt"; \
        update-ca-certificates; \
        rm -rf /var/lib/apt/lists/*; \
        echo "사설 CA 를 OS 신뢰 저장소에 등록: ${TLS_CA_FILE}"; \
    else \
        echo "TLS_CA_FILE 미지정 — 사설 CA 미등록(공개 CA 로 검증되는 대상만 TLS 접속 가능)."; \
    fi; \
    rm -rf /tmp/ca-trust

# ── 2.6단계: Amazon RDS 전역 CA 번들 ─────────────────────────────────
# adapters._tls 는 options.tls_ca_bundle 이 비어 있으면 *.rds.amazonaws.com 에 이 번들을,
# *.cache.amazonaws.com 에 OS 번들을 쓴다. 번들은 저장소에 넣지 않고 빌드 때 공식 URL 에서 받아
# SHA-256 고정값과 대조한다(다르면 빌드 실패). SQL Server ODBC 와 Oracle thin 은 OS 신뢰 저장소를
# 쓰므로 같은 인증서를 하나씩 나눠 /usr/local/share/ca-certificates 에도 등록한다.
# 번들이 바뀌면: 새 번들의 sha256 을 직접 확인한 뒤 아래 기본값을 바꾸는 커밋을 만든다
# (installer/console/lib/operations.py 는 이 기본값을 읽어 이미지 안의 파일과 대조·기록한다).
ARG RDS_CA_BUNDLE_URL=https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem
ARG RDS_CA_BUNDLE_SHA256=90a6f1a7978a1b1b096dca6c57511ca48d3b8cf052f8e704baf358f34ea2f21b
COPY daily/tls/install_rds_ca.py /tmp/install_rds_ca.py
RUN set -eu; \
    if ! command -v update-ca-certificates >/dev/null 2>&1; then \
        apt-get update; \
        apt-get install -y --no-install-recommends ca-certificates; \
        rm -rf /var/lib/apt/lists/*; \
    fi; \
    python3 /tmp/install_rds_ca.py --url "${RDS_CA_BUNDLE_URL}" --sha256 "${RDS_CA_BUNDLE_SHA256}" \
        --bundle /etc/dbops/tls/rds-global-bundle.pem --trust-dir /usr/local/share/ca-certificates; \
    update-ca-certificates; \
    rm -f /tmp/install_rds_ca.py

# ── 애플리케이션 코드 ────────────────────────────────────────────────
# 디렉터리 전체 COPY 를 피해 __pycache__/테스트 산출물이 이미지에 섞이지 않게 한다.
# 이 목록은 daily 코어(config/engine/store/service/runtime/admin)와
# 수집기(collectors/adapters) 소유 스레드가 확정한 계약이다. 임의로 줄이지 말 것:
#   admin.py 누락 → 중단된 실행·블록 상태를 오프라인으로 정리할 수단이 없어진다
#   collectors.py/adapters.py 누락 → service 기동 시 import 실패
# tests/test_daily_deployment.py 가 daily/ 의 실제 파일 목록과 이 COPY 목록을 교차 검증한다
# (새 모듈·새 데이터 자산을 추가하고 여기에 넣지 않으면 테스트가 실패한다).
COPY daily/__init__.py daily/config.py daily/engine.py daily/store.py \
     daily/service.py daily/runtime.py daily/admin.py \
     daily/collectors.py daily/adapters.py \
     daily/reporting_config.py \
     daily/reporting_mail.py \
     daily/reporting_schema.py \
     daily/reporting_service.py \
     daily/reporting_sns.py \
     daily/reporting_store.py \
     daily/scoped_capture.py /app/daily/

# 수집 쿼리·허용목록 등 런타임 데이터 자산(.sql, valkey.allowlist, __init__.py).
# 코드가 아니라 자산이므로 패키지 디렉터리 단위로 복사한다. ai-agent/ 에 .dockerignore 가 없어 개발 체크아웃의
# __pycache__ 도 함께 복사될 수 있으나 동작에는 영향이 없다. 릴리스 묶음(unified-console/host/package.py)은 __pycache__ 를 싣지 않는다.
COPY daily/queries/ /app/daily/queries/

# /config 는 ConfigMap(읽기전용), /state 는 PVC 마운트 지점.
# fsGroup 이 볼륨 소유 그룹을 바꾸므로 그룹 쓰기 비트와 그룹 0 을 미리 맞춘다.
RUN groupadd --system --gid 10001 aidaily \
 && useradd --system --uid 10001 --gid 10001 --home-dir /app --shell /usr/sbin/nologin aidaily \
 && mkdir -p /config /state \
 && chown -R 10001:0 /app /state \
 && chmod -R g+rX /app \
 && chmod 0775 /state \
 && chmod 0555 /config

USER 10001:10001

# 기본 실행은 묶음 일일 보고 수집기다. /config 에 daily-reporting.yaml 과 ai-daily.yaml(enabled: false)을
# 함께 마운트한다. 꺼져 있거나 레거시와 충돌하면 종료하지 않고 대기한다(AWS 클라이언트 없음).
#   설정 검증만(클라우드·DB 호출 없음):
#   docker run --rm -v "$PWD/config:/config:ro" <image> validate --config /config
# 레거시 daily.service 는 기본 실행이 아니다. deployment.yaml 이 command 로 명시하며, 점검은
#   docker run --rm --entrypoint python3 -v "$PWD/config:/config:ro" <image> -m daily.service --config /config --validate
ENTRYPOINT ["python3", "-m", "daily.reporting_service"]
CMD ["run", "--config", "/config", "--state", "/state"]
