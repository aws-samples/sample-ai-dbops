# AI DBOps DAILY 서비스 배포 가이드

일일(하루 1회) DB 파라미터·오브젝트 스냅샷 수집과 전날 대비 변경 비교를 수행하는
`ai-daily` 서비스의 배포·운영·복구 절차다. Tier 1 트리거(`ai-trigger`)와 **완전히 독립**이다:
실행 서비스와 상태(PVC)·ServiceAccount·IAM 역할을 공유하지 않는다. 상위 배포 스크립트는 fail-fast이므로 앞선 T1 배포가 실패하면 daily 단계까지 도달하지 않는다. daily만 배포하려면 전용 deploy-daily.sh를 사용한다.

- 배포 스크립트: `ai-agent/setup/deploy-daily.sh` (상위 `setup/deploy.sh` 가 `ENABLE_AI_DAILY=true` 일 때만 호출)
- 매니페스트 템플릿: `ai-agent/daily/deployment.yaml` → 렌더링 결과 `ai-agent/setup/.generated-daily-deployment.yaml`
- IAM 최소권한 템플릿: `ai-agent/daily/iam-policy.json` → 렌더링 결과 `ai-agent/setup/.generated-daily-iam-policy.json`
- 이미지: `ai-agent/daily/Dockerfile`, 의존성 `ai-agent/daily/requirements.txt`
- 설정: `ai-agent/config/ai-daily.yaml` **단 하나** (커밋된 기본값은 `enabled: false`)
- 회귀 테스트: `ai-agent/tests/test_daily_deployment.py` (AWS·클러스터·도커 접근 없이 동작)

## 0. 기본값은 OFF 다

커밋 상태에서는 아무것도 배포되지 않는다.

1. `ENABLE_AI_DAILY` 가 설정되지 않으면 `deploy-daily.sh` 는 즉시 종료코드 0 으로 건너뛴다.
2. `ai-daily.yaml` 의 커밋 기본값은 `enabled: false` / 대상 0건이다.
3. `enabled:false` 상태를 온라인 배포하는 경로는 **없다**(우회 플래그 없음).
   그대로 배포하면 Pod 가 기동 즉시 종료되어 CrashLoopBackOff 가 되기 때문이다.
   설정만 점검하려면 `DAILY_OFFLINE_VALIDATE=true` 로 실행한다(OFF 도 통과, 종료코드 0).

## 1. 선행 조건 (이 스크립트가 만들지 않는 것)

`deploy-daily.sh`는 선행 자원을 읽기 검증한 뒤 Kubernetes 매니페스트를 apply하고 rollout을 확인한다. 아래 AWS 선행 자원은 생성하지 않으므로 운영자가 미리 준비한다.

| 자원 | 요구사항 | 비고 |
|---|---|---|
| 컨테이너 이미지 | `<repo>@sha256:<64hex>` 다이제스트 고정 | 태그 참조는 거부된다 |
| IRSA 역할 | `sts:AssumeRoleWithWebIdentity` 신뢰 + 이 클러스터 OIDC + `sub` 조건 | 역할·정책을 만들지 않는다 |
| 스냅샷 S3 버킷 | 존재 + SSE-KMS 사용 가능 | 버킷/라이프사이클을 만들지 않는다 |
| KMS 키 | `Enabled` 상태, 스냅샷 암호화용 | 키 정책은 운영자 책임 |
| SNS 토픽 | 보고·실패 통지용, 구독 완료 | 토픽을 만들지 않는다 |
| 네임스페이스 | 기본 `db-monitoring` | 없으면 중단 |
| StorageClass | 기본 `gp3`, **KMS 암호화 EBS 권장** | PVC 에 감사 보고서·마스킹된 변경값이 남는다 |
| DB TLS CA 번들 | ConfigMap 또는 이미지에 포함 (§6) | TLS 검증을 끄는 경로는 없다 |
| DB 접속 시크릿 | Secrets Manager, 엔진별 필수 | `DAILY_DB_SECRET_PREFIX` 범위로만 권한 부여 |

### 이미지 빌드

```bash
cd <repo-root>
docker build -f ai-agent/daily/Dockerfile -t <ecr-repo>:<tag> ai-agent
# SQL Server 대상이 있으면 ODBC 시스템 드라이버 레이어가 필요하다
docker build -f ai-agent/daily/Dockerfile --build-arg WITH_SQLSERVER=true -t <ecr-repo>:<tag> ai-agent
docker push <ecr-repo>:<tag>
aws ecr describe-images --repository-name <repo> --image-ids imageTag=<tag> \
  --query 'imageDetails[0].imageDigest' --output text   # → DAILY_IMAGE 에 사용
```

이미지에는 `daily/{__init__,config,engine,store,service,runtime,admin,collectors,adapters}.py` 와
런타임 자산 `daily/queries/`(`*.sql`, `valkey.allowlist`, `__init__.py`)가 모두 포함된다.
목록은 `tests/test_daily_deployment.py::PackagingTest` 가 `daily/` 실제 파일과 교차 검증한다 —
새 모듈·새 자산을 추가하고 Dockerfile COPY 에 넣지 않으면 테스트가 실패한다.

> SQL Server ODBC: `pyodbc` 는 기본 이미지에도 wheel 로 들어가지만, 실제 접속에는
> `msodbcsql18`(+`unixodbc`) 시스템 패키지가 필요하고 이것은 `--build-arg WITH_SQLSERVER=true`
> 레이어에만 존재한다. 배포 시점에는 이미지 내부를 확인할 수 없으므로(도커 접근 없음)
> 설정에 SQL Server 대상이 있으면 `DAILY_SQLSERVER_ODBC_ACK` 에 **배포할 이미지 다이제스트와
> 동일한 값**을 넣어 명시적으로 승인해야 한다. 승인 전에 아래로 직접 확인한다:
> `docker run --rm --entrypoint python3 <image@digest> -c "import pyodbc;print(pyodbc.drivers())"`
> → `ODBC Driver 18 for SQL Server` 가 보여야 한다. (이 가이드 작성 시점에 라이브 검증은 하지 않았다.)

## 2. 환경변수 계약

| 변수 | 필수 | 기본값 | 설명 |
|---|---|---|---|
| `ENABLE_AI_DAILY` | ✅ | (미설정) | `true` 가 아니면 배포 건너뜀 |
| `AWS_REGION` | ✅ | — | 설정의 KMS·SNS 리전과 일치해야 한다 |
| `DAILY_IMAGE` | ✅ | — | 다이제스트 고정 참조만 허용 |
| `DAILY_ROLE_ARN` | ✅ | — | IRSA 역할. 계정은 현재 자격증명 계정과 같아야 한다 |
| `DAILY_CLUSTER_NAME` | 온라인 ✅ | — | EKS 클러스터 이름(현재 kubectl 컨텍스트와 일치 확인) |
| `DAILY_CONFIG_DIR` | ❌ | `ai-agent/config` | `ai-daily.yaml` 이 있는 디렉터리 |
| `DAILY_NAMESPACE` | ❌ | `db-monitoring` | DNS-1123 |
| `DAILY_SERVICE_ACCOUNT` | ❌ | `ai-daily-sa` | `ai-trigger-sa` 는 거부 |
| `DAILY_STORAGE_CLASS` | ❌ | `gp3` | 암호화 EBS 권장 |
| `DAILY_STATE_STORAGE` | ❌ | `10Gi` | `^[0-9]+(Mi|Gi|Ti)$` |
| `DAILY_DB_SECRET_PREFIX` | 엔진별 | (없음) | 주면 `secretsmanager:GetSecretValue` 문장이 이 접두사로만 렌더링된다 |
| `DAILY_DYNAMODB_METADATA` | ❌ | 설정에서 자동 판정 | 설정과 어긋나면 중단 |
| `DAILY_VALKEY_SOURCE` | ❌ | 설정에서 자동 판정 | `redis_protocol` \| `elasticache` |
| `DAILY_SQLSERVER_ODBC_ACK` | SQL Server ✅ | — | 값이 `DAILY_IMAGE` 와 같아야 한다 |
| `DAILY_TLS_CA_CONFIGMAP` | TLS 대상 ✅ | (없음) | CA 번들 ConfigMap 이름 (§6) |
| `DAILY_TLS_CA_MOUNT_DIR` | ❌ | `/etc/db-ca` | 예약 경로(`/config`,`/state`,`/app`,`/tmp`)는 거부 |
| `DAILY_OFFLINE_VALIDATE` | ❌ | `false` | `true` 면 AWS·kubectl 호출 0회, 렌더링까지만 |
| `DAILY_DRY_RUN` | ❌ | `false` | 서버 측 드라이런까지만, 적용 안 함 |
| `DAILY_SKIP_IAM_SIMULATION` | ❌ | `false` | 시뮬레이션 불가 환경용(권한 누락이 늦게 드러남) |
| `DAILY_SKIP_OPTIONS_CHECK` | ❌ | `false` | options 교차확인 생략 승인(§4) |

스냅샷 위치(`storage.bucket/prefix/kms_key_arn`)와 통지 토픽(`notifications.topic_arn`)은
**`ai-daily.yaml` 이 유일한 출처**다. `DAILY_SNAPSHOT_BUCKET`/`DAILY_SNAPSHOT_PREFIX`/
`DAILY_SNAPSHOT_KMS_KEY_ARN`/`REPORT_TOPIC_ARN` 환경변수를 설정했다면 **값이 같아야** 하고,
다르면 배포가 드리프트로 중단된다(런타임 `daily.service` 도 같은 불일치로 종료한다).
환경변수는 설정값의 대체가 아니라 교차확인 수단이다.

## 3. 배포 절차

```bash
# (1) 오프라인 검증 — AWS·클러스터 접근 없이 설정과 렌더링만 확인한다
ENABLE_AI_DAILY=true DAILY_OFFLINE_VALIDATE=true ./ai-agent/setup/deploy-daily.sh

# (2) 드라이런 — 읽기 검증 + 서버 측 드라이런까지. 클러스터를 변경하지 않는다
ENABLE_AI_DAILY=true DAILY_DRY_RUN=true \
AWS_REGION=ap-northeast-2 \
DAILY_IMAGE=<acct>.dkr.ecr.ap-northeast-2.amazonaws.com/aiops-daily@sha256:<digest> \
DAILY_ROLE_ARN=arn:aws:iam::<acct>:role/aiops-daily-irsa \
DAILY_CLUSTER_NAME=<cluster> \
DAILY_DB_SECRET_PREFIX=dbops/daily/ \
DAILY_TLS_CA_CONFIGMAP=db-ca-bundle \
./ai-agent/setup/deploy-daily.sh

# (3) 실제 배포 — 위에서 DAILY_DRY_RUN 만 제거
```

스크립트 순서:

1. `ENABLE_AI_DAILY` 게이트 → 아니면 종료코드 0
2. 로컬 설정 검증: `python3 -m daily.service --config <dir> --validate` (서비스 자신의 검증기, 오프라인)
3. OFF 처리 / 서버별 `run_at`·`timezone` 명시 확인 / options 교차확인(§4)
4. 입력값 검증: 다이제스트 이미지, 역할·리전·계정 일관성, prefix 형태, DNS-1123 이름, 플레이스홀더 거부
5. 엔진 구성에 따른 권한 범위 결정(`engines`/`valkey_sources` 기준) 및 SQL Server ODBC 승인 확인
6. AWS **읽기** 검증: `sts get-caller-identity`, `s3api head-bucket`, `kms describe-key`,
   `sns get-topic-attributes`, `eks describe-cluster`, `iam get-role`(IRSA 신뢰관계 해석),
   `iam simulate-principal-policy`(핵심 액션 + 금지 액션)
7. 매니페스트·IAM 정책 렌더링(`RENDER_*` 토큰 구조적 치환, 남은 토큰·미기입 값은 실패)
8. 네임스페이스·StorageClass·CA ConfigMap 확인 → `kubectl apply --dry-run=server`
9. **배포 흔적(marker) 기록 → `kubectl apply` → `rollout status`**

`apply` 는 원자적이지 않기 때문에 marker(`ai-agent/setup/.daily-deployed`)는 **apply 전에**
`rollout=unknown` 으로 기록되고, 롤아웃 결과에 따라 `rollout=ok|failed` 로 갱신된다.
롤아웃 실패는 **배포 실패(종료코드 ≠ 0)** 로 처리한다 — 상위 `deploy.sh` 가 성공으로 오인하면
일일 수집 공백이 드러나지 않는다. marker 에는 비밀값이 없고, cleanup 보호용이므로 수동 삭제하지 않는다.

## 4. 설정 검증과 options 교차확인

`--validate` 는 완전 오프라인(네트워크·DB 접근 없음)이며 한 줄 JSON 을 출력한다.
`valid:true` 면 종료코드 0, `valid:false`(예: options 오타)면 **종료코드 2** 이고 배포는 중단된다.

| 키 | 용도 |
|---|---|
| `valid`, `enabled`, `targets` | 배포 가능 여부 판정 |
| `servers[]`(`server_id`,`run_at`,`timezone`) | 서버별 시각 명시 확인 |
| `snapshot_bucket`,`snapshot_prefix`,`snapshot_kms_key_arn`,`report_topic_arn` | 환경변수 드리프트 확인·렌더링 입력 |
| `engines`,`valkey_sources` | IAM 범위(DynamoDB/ElastiCache)와 SQL Server 승인 요구 판정 |
| `options_checked`,`option_errors`,`options_skip_reason` | 서버별 `options` 를 수집기 계약으로 교차확인한 결과 |

- `option_errors` 가 비어 있지 않으면 배포를 중단한다.
- `options_checked:false` 는 "검사를 하지 못했다"는 뜻이다(수집기 모듈 import 불가).
  오프라인 검증에서는 경고로 끝나지만, **온라인 배포에서는 중단**된다.
  해결: 검증을 수행하는 호스트에 `pip install -r ai-agent/daily/requirements.txt` 하거나,
  배포할 이미지 안에서 `python3 -m daily.service --config /config --validate` 를 실행해 확인한다.
  승인 후 넘기려면 `DAILY_SKIP_OPTIONS_CHECK=true` — 이 경우 options 오타는 배포가 아니라
  예정 시각의 수집 실패로만 드러난다.

### 설정 예시 (발췌)

```yaml
version: 1
enabled: true
storage:
  bucket: dbops-daily-snapshots
  prefix: daily/snapshots
  kms_key_arn: arn:aws:kms:ap-northeast-2:<acct>:key/<key-id>
notifications:
  topic_arn: arn:aws:sns:ap-northeast-2:<acct>:aiops-reports
servers:
  - server_id: <acct>/ap-northeast-2/orders-mysql-1
    db_identifier: orders-mysql-1
    engine: mysql
    enabled: true
    region: ap-northeast-2
    timezone: Asia/Seoul
    run_at: "03:30"
    secret_id: dbops/daily/orders-mysql-1
    options:
      databases: [appdb]              # 오브젝트 비교 대상 스키마 목록
      tls_ca_bundle: /etc/db-ca/rds-ca.pem
```

`run_at`·`timezone` 은 **서버별로 명시**해야 한다(암묵적 기본값을 쓰지 않는다).
`options` 의 허용 키는 엔진별로 다르다(예: DynamoDB `tables`, Valkey `valkey_source`) —
오타는 `--validate` 의 `option_errors` 로 배포 단계에서 잡힌다(§4).

## 5. IAM 최소권한

렌더링된 `ai-agent/setup/.generated-daily-iam-policy.json` 을 운영자가 역할에 연결한다
(스크립트는 IAM 을 **변경하지 않는다**).

필요 권한:

- `s3:PutObject`(SSE-KMS 조건 강제), `s3:GetObject`, `s3:DeleteObject` — `<bucket>/<prefix>/*`
  `GetObject` 는 전날 기준 스냅샷 본문을 S3 에서 다시 읽어 비교하기 때문에 필수다(PVC 에는 키·해시만 보관).
- `kms:Encrypt`,`kms:Decrypt`,`kms:GenerateDataKey` — 스냅샷 KMS 키, `kms:ViaService=s3.<region>.amazonaws.com`
- `sns:Publish` — 보고 토픽
- (선택) `secretsmanager:GetSecretValue` — `DAILY_DB_SECRET_PREFIX*` 범위만. `DescribeSecret` 은 필요 없다.
- (선택) `dynamodb:DescribeTable|DescribeTimeToLive|DescribeContinuousBackups|ListTagsOfResource`(table/*),
  `dynamodb:DescribeLimits|ListTables`(계정 단위 읽기이므로 `Resource:*`)
- (선택) `elasticache:DescribeCacheClusters|DescribeReplicationGroups|DescribeCacheParameters|DescribeUsers|DescribeUserGroups`

의도적으로 **없는** 권한: `rds:*`(모든 수집은 DB 프로토콜·컨트롤플레인 읽기로 수행),
`bedrock:*`(이 서비스는 LLM 을 호출하지 않는다), `s3:PutBucketLifecycleConfiguration`,
`s3:ListBucket`, `aps:*`, KMS 관리 액션. 배포 시 `rds:ModifyDBInstance`·`bedrock:InvokeModel` 가
역할에 **허용되어 있으면 중단**한다(역할 공용 사용 금지).

> ⚠️ 배포 전 IAM 시뮬레이션은 **핵심 액션의 부분집합만** 검사한다
> (s3 Put/Get/Delete, kms:GenerateDataKey, sns:Publish, 지정 시 secrets/dynamodb/elasticache 일부).
> 모든 선택 액션을 망라하지 않으므로 통과했다는 것이 "모든 수집 권한이 충족됐다"는 보장은 아니다.
> 누락은 첫 수집에서 `permission_denied` 통지로 드러난다.

## 6. DB TLS CA 번들 (TLS 검증 대상에는 사실상 필수)

수집기(`daily/adapters.py`)는 MySQL/PostgreSQL/SQL Server/Oracle/Valkey(redis protocol) 대상에서
`options.tls_ca_bundle` 경로의 CA 번들로 서버 인증서를 검증한다. **검증을 끄는 경로는 없다**
(`tls_required=false` 로 조용히 우회하지 않는다). 번들은 이미지에도, 설정 ConfigMap(`ai-daily.yaml` 한 개)에도
들어 있지 않으므로 운영자가 공급해야 한다. 지원 경로는 두 가지다.

**(A) 운영자 ConfigMap 마운트 — 권장·스크립트 지원**

```bash
kubectl create configmap db-ca-bundle -n db-monitoring --from-file=rds-ca.pem=./rds-ca-global.pem
# 배포 시
DAILY_TLS_CA_CONFIGMAP=db-ca-bundle ./ai-agent/setup/deploy-daily.sh
```

- 읽기전용으로 `/etc/db-ca` 에 마운트된다(`DAILY_TLS_CA_MOUNT_DIR` 로 변경 가능, 예약 경로는 거부).
- `ai-daily.yaml` 의 `options.tls_ca_bundle` 는 이 디렉터리 아래 파일을 가리켜야 한다
  (예: `/etc/db-ca/rds-ca.pem`).
- ConfigMap 이 네임스페이스에 없으면 배포가 중단된다(없으면 Pod 가 `ContainerCreating` 에서 멈춘다).
- `DAILY_TLS_CA_CONFIGMAP` 를 주지 않으면 CA 볼륨·마운트는 렌더링에서 함께 제거된다(빈 경로를 마운트하지 않는다).

**(B) 번들을 포함해 이미지 재빌드**

사내 CA 를 이미지에 넣어야 하는 조직은 `ai-agent/daily/Dockerfile` 에 CA 복사 레이어를 추가해
빌드하고, `options.tls_ca_bundle` 를 그 경로로 지정한다. 이 경우 `DAILY_TLS_CA_CONFIGMAP` 는 필요 없다.

> 두 경로 중 어느 것도 준비되지 않았다면, TLS 로 접속하는 엔진의 일일 수집은 **배포해도 동작하지 않는다**
> (첫 접속이 TLS 오류로 실패한다). 운영자 CA 공급 전에는 해당 대상을 `enabled: false` 로 두는 것이 안전하다.

## 7. 상태(PVC)·저널·스냅샷

- 상태 PVC `ai-daily-state`(RWO, 기본 10Gi)는 `/state` 에 마운트되고 저널 `/state/daily.db`,
  락 `/state/process.lock`, `/state/heartbeat` 를 담는다.
- PVC 에는 **마스킹된 변경값과 감사 보고서**가 남는다 → StorageClass 는 KMS 암호화 EBS 를 쓴다.
- **저널은 자동 정리되지 않는다.** 30일 보존(bounded retention)은 S3 스냅샷 객체에만 적용된다.
- PVC 는 삭제·재생성하지 않는다(전날 비교 기준점과 실행 이력이 사라진다).
  스크립트는 기존 PVC 를 그대로 재사용하며, 매니페스트에 보존 애노테이션을 둔다.
- `replicas=1` + `Recreate` + RWO PVC + `flock` 조합이 중복 실행을 막는다.
  **HPA·수평 확장을 붙이지 않는다.**

### 준비성(readiness) 프로브의 의미

`readinessProbe` 는 `/state/heartbeat` 의 경과시간이 600초 미만인지만 본다.
heartbeat 는 **스케줄러 tick 이 1회 끝날 때 갱신되는 신호**이며 수집 단위 liveness 가 아니다.
`livenessProbe` 는 의도적으로 두지 않는다(수집 중 재시작은 부분 스냅샷을 남긴다).
따라서 **"프로브가 수집 지연을 감지해 재시작한다"는 기대는 성립하지 않는다** — 준비성 실패는
엔드포인트에서 빠지는 것과 운영 통지로만 드러난다.

스케줄러는 직렬이므로 한 인스턴스가 담당하는 대상 수는
`(600초 − 여유) ÷ 대상 최대 timeout_seconds` 이하로 유지하고, 초과하면 인스턴스를 분리한다.
이는 코드가 강제하는 상한이 아니라 **운영 규칙**이다(`docs/ai-daily-policy_ko.md` §5 와 동일 기준).

## 8. 운영 작업

### 설정 변경
`ai-daily.yaml` 수정 후 `deploy-daily.sh` 재실행 = 통제된 재시작(config-hash 변경 → Pod 교체).

### 일회성 1회 실행(--once)
스케줄 외에 즉시 1회 수집·비교가 필요할 때. **같은 flock·같은 저널을 쓰므로 반드시 먼저 스케일 0 으로 내린다.**

```bash
kubectl scale deployment/ai-daily -n db-monitoring --replicas=0
kubectl wait --for=delete pod -l app=ai-daily -n db-monitoring --timeout=1020s
# 동일 이미지·동일 PVC 를 마운트한 일회성 Pod 에서
python3 -m daily.service --config /config --once
kubectl scale deployment/ai-daily -n db-monitoring --replicas=1
```

`--once` 는 열린 실행 재개 → 당일 예정 대상 수집 → 비교 → 통지 적재 → outbox 소진 →
보존 정리까지 **직렬 1회**를 수행하고 heartbeat 를 1회 쓰고 종료한다.
개별 서버 실패는 종료코드가 아니라 SNS 통지(`daily_capture_failed`, `daily_storage_failed`,
`daily_compare_failed`, `daily_capture_incomplete`)와 저널 보고서로 드러난다(종료코드 0).
종료코드 ≠ 0 은 기동 자체의 문제뿐이다: 설정 무효, 비활성/대상 0, 환경변수 드리프트, flock 점유.

### 수집이 누락된 날 복구
수집 **전에** 중단된 날은 늦게 자동 수집되지 않는다(다음 패스가 `daily_run_missed` 로 표시).
운영자가 명시적으로 재개한다:

```bash
python3 -m daily.admin --state /state --server <server_id> \
  --target-date YYYY-MM-DD --reopen-recapture --ack-service-stopped
```

(서비스가 정지된 상태에서만 실행한다 — `--ack-service-stopped` 가 그 승인이다.)

### 롤백
```bash
kubectl scale deployment/ai-daily -n db-monitoring --replicas=0   # 수집 중단(상태 보존)
# 또는 이전 이미지 다이제스트로 deploy-daily.sh 재실행
```
PVC·S3 스냅샷은 지우지 않는다. 완전 중단은 §9 를 따른다.

## 9. 폐기(decommission)와 cleanup 가드

`ai-agent/setup/daily-cleanup-guard.sh` 는 cleanup 스크립트가 **변경 전에 source** 하는 가드다.
다음 중 하나라도 해당하면 cleanup 을 중단한다.

1. `ai-agent/setup/.daily-deployed` marker 가 있다.
2. `ai-agent/config/ai-daily.yaml` 이 `enabled: false` 임을 증명할 수 없다.

트리거 가드(`trigger-cleanup-guard.sh`)와 독립이므로 **둘 다** source 해야 한다.

폐기 순서:
1. `kubectl scale deployment/ai-daily --replicas=0` 후 진행 중 수집 종료 대기
2. 저널(`/state/daily.db`)과 S3 스냅샷 프리픽스 보관(감사 자료)
3. `ai-daily.yaml` 을 `enabled: false` 로 변경
4. marker 삭제는 위 2단계 보관을 마친 뒤 수동으로 수행
5. 그 다음에야 cleanup 실행

## 10. 알려진 한계

- 배포 전 IAM 시뮬레이션은 **부분집합 검사**다(§5 경고).
- SQL Server ODBC 드라이버 포함 여부는 배포 시점에 확인할 수 없고 운영자 승인(ack)으로 대체한다.
  이 가이드 작성 시점에 ODBC 레이어의 라이브 빌드 검증은 수행하지 않았다.
- `options_checked:false` 인 환경에서 `DAILY_SKIP_OPTIONS_CHECK=true` 로 넘기면
  `options` 오타는 예정 시각의 수집 실패로만 드러난다.
- readiness 프로브는 재시작을 유발하지 않으며 tick 용량 상한을 강제하지 않는다(§7).
- 회귀 테스트(`tests/test_daily_deployment.py`)는 스텁 `aws`/`kubectl` 로 동작하는 오프라인 검증이며,
  실제 클러스터·실제 IAM 평가·도커 빌드를 대체하지 않는다.

상위 setup/deploy.sh가 전달하는 기본 네임스페이스는 PRODUCTION의 db-monitoring, WORKSHOP의 observability다. 전용 deploy-daily.sh 단독 실행 기본값은 두 저장소 모두 db-monitoring이므로 Workshop에서는 DAILY_NAMESPACE를 명시한다.
