# 중앙 관리 콘솔 + 수동 AI 진단 — 배포 가이드

**한국어** | [English](README_en.md)

이 문서는 중앙 관리 콘솔(`central-console/`)을 기존 EKS 클러스터 안에 컨테이너로 따로 올리는 절차입니다. `scripts/deploy-management.sh`가 `image/`(이미지), `manifests/console.yaml`(매니페스트), `config/management.example.yaml`(설정 예시)을 사용합니다. 통합 콘솔 호스트는 이 경로를 쓰지 않고 중앙 서버를 호스트에서 직접 띄웁니다([통합 콘솔에서 중앙 관리 사용](../central-console/docs/unified-console.md)).

Namespace·EKS·AMP·RDS는 만들지 않고, 공개 엔드포인트(Ingress/LoadBalancer/NodePort)도 만들지 않습니다. ECR 저장소, IRSA 역할, StorageClass는 명시한 플래그가 있을 때만 만듭니다.

> 이 도구는 모르는 값을 추측하거나 자동 생성하지 않습니다. 설정이 없거나 틀리면 **AWS를 호출하기 전에**
> exit 20(미준비) 또는 exit 30(설정 무효)으로 멈춥니다. 그 상태는 '완료'가 아닙니다.

---

## 1. 구성 요소

| 경로 | 역할 |
|---|---|
| `scripts/deploy-management.sh` | 래퍼. `MANAGEMENT_*` 환경변수를 인자로 바꿔 배포 도구를 실행합니다. 명령은 `plan`(기본), `apply`, `status`, `render`, `build-image`, `diagnose-now`입니다 |
| `scripts/lib/dbops_management/` | 배포 도구. 설정 검증(`config.py`), 이미지에 넣을 소스 번들(`bundle.py`), 사전 점검(`preflight.py`), 매니페스트 렌더(`render.py`), IRSA 역할·StorageClass 생성(`provision.py`), 상태 판정(`status.py`) |
| `config/management.example.yaml`, `config/management.bootstrap-example.yaml` | 설정 예시(일반, 신규 설치) |
| `image/` | `Dockerfile`, `entrypoint.sh`, `bootstrap.py`, `requirements.txt` |
| `manifests/console.yaml` | ServiceAccount, PVC `dbops-console-state`, Service `dbops-console`(ClusterIP), Deployment `dbops-console`(replicas 1, Recreate), ConfigMap `dbops-console-config` |
| `scripts/lib/management-default.sh` | 상위 배포 스크립트가 불러 쓰는 훅 함수 |

### 소스 트리와 edition

`edition`은 이미지에 넣을 소스 트리의 종류입니다. 콘솔은 `config.yaml`이 있는지로 Production/Workshop 구성을 판정하므로 번들도 같은 기준으로 검사합니다.

- `workshop`: 소스 트리에 `config.yaml`이 없어야 합니다. 있으면 `bundle_variant_conflict`(exit 30)입니다.
- `production`: 소스 트리에 `config.yaml`과 `deploy.sh`가 있어야 합니다. 없으면 `bundle_incomplete`(exit 30)입니다.

이 저장소의 루트에는 `config.yaml`과 `deploy.sh`가 없으므로, 루트를 소스로 쓰면 `edition: workshop`만 통과합니다. 다른 트리를 쓰려면 `MANAGEMENT_SOURCE=<소스 루트>`로 지정합니다. 지정하지 않으면 저장소 루트를 쓰며, 저장소의 형제 디렉터리 `<edition 이름>/`(예: `../workshop`)에 `central-console/`이 있으면 그쪽을 먼저 씁니다.

콘솔이 읽는 필수 파일(`central-console/dbops_console/platform_health.py`, 진단·조치 카탈로그 데이터 등)이 소스 트리에 없어도 `bundle_incomplete`로 멈춥니다. 의도된 차단이며 '완료'가 아닙니다.

### 상위 배포 훅

`scripts/lib/management-default.sh`는 상위 배포 스크립트가 `source`해서 쓰는 함수 두 개를 제공합니다. 이 저장소에는 이 훅을 불러 쓰는 배포 스크립트가 없으므로 래퍼를 직접 실행합니다.

- `dbops_management_preflight`: 오프라인 plan을 실행합니다(`MANAGEMENT_OFFLINE=true MANAGEMENT_EXPECT_PENDING=true … plan`).
- `dbops_management_apply`: `apply` 뒤에 `status`를 실행합니다.

훅은 `${SCRIPT_DIR}/management.yaml`을 기본 설정 경로로 씁니다. 저장소에는 예시 파일만 있으므로 복사·입력 전에는 아래처럼 멈춥니다.

```
ERROR: 관리 UI/AI 배포 설정 없음: <repo>/management.yaml   → 20 (미준비)
```

훅은 `ENABLE_MANAGEMENT_CONSOLE`이 `true`가 아니면 60을 돌려줍니다. 래퍼를 직접 실행할 때 `ENABLE_MANAGEMENT_CONSOLE=false`이면 exit 10(건너뜀)이고, `MANAGEMENT_CONFIG`가 없거나 파일이 없으면 exit 30입니다.

---

## 2. 반드시 직접 채워야 하는 값 (추측·자동생성 없음)

저장소 루트에서 `cp config/management.example.yaml management.yaml`을 실행한 뒤 아래를 채웁니다. `management.yaml`은 계정·대상 식별자를 담으므로 Git에 커밋하지 마세요. 비밀값은 이 파일에 넣지 않습니다.

예시 파일의 `model_id: ""`와 `db_instance: ""`는 **의도적인 자리표시자**입니다. 그대로 쓰면 설정 검증에서 exit 30으로 멈춥니다.

| 키 | 형식/예시 | 어디서 확인 | 비고 |
|---|---|---|---|
| `edition` | `workshop` \| `production` | 이미지에 넣을 소스 트리 | 위 [소스 트리와 edition](#소스-트리와-edition) |
| `account_id` | 12자리 숫자 `"111122223333"` | `aws sts get-caller-identity` | 현재 자격증명의 계정과 다르면 사전 점검 실패 |
| `region` | `ap-northeast-2` | 대상 리전 | |
| `namespace` | workshop=`observability`, production=`db-monitoring` | `kubectl get ns` | 다른 값은 `allow_foreign_namespace: true` 필요. 네임스페이스는 만들지 않습니다 |
| `metrics_backend` | `managed`(기본) \| `eks` | 지표 저장소 | [6절](#6-지표-백엔드-선택과-상위-배포-대조) |
| `eks_cluster_name` | `dbops-workshop` | `aws eks list-clusters` | |
| `amp_workspace_id` | `ws-<uuid>` | `aws amp list-workspaces` | `managed`에서 필수. `eks`에서는 키를 적으면 실패합니다 |
| `prometheus_namespace` | `db-monitoring` | `kubectl get svc -A` | `eks`에서 필수. `prometheus_service`(기본 `prometheus-server`), `prometheus_port`(기본 80)는 선택. `managed`에서는 적으면 실패합니다 |
| `service_account` | `dbops-console` | 없으면 만들고, 있으면 소유 레이블 확인 | |
| `role_arn` | `arn:aws:iam::111122223333:role/dbops-console-irsa` | 미리 생성 또는 `--create-iam` | `account_id`와 같은 계정이어야 합니다 |
| `storage_class` | `gp3` | `kubectl get sc` | 없으면 `--create-storageclass` |
| `state_storage` | `5Gi` | — | |
| `ecr_repository` 또는 `image` | `dbops-console` / `<repo>@sha256:<64hex>` | 둘 중 하나 필수 | `image`는 digest 참조만 받습니다(태그 금지) |
| `ownership_tags` | `dbops.aws/component`, `dbops.aws/environment` | 기존 리소스의 소유 판정용 | |
| `manual_ai.enabled`, `manual_ai.model_id` | Bedrock 모델 ID 또는 추론 프로파일 ARN | `aws bedrock list-foundation-models` | 끄려면 `enabled: false` + `disabled_reason` + `--allow-no-model`. 결과는 exit 60입니다 |
| `diagnosis.targets[]` | `id` / `engine` / `labels.db_instance` | 지표의 **실제 레이블 값** | `manual_ai.enabled: true`면 1개 이상 필요 |

필수 값이 비었거나 형식이 틀리면 모두 exit 30입니다.

### diagnosis.targets 규칙 (진단 백엔드 `DiagnosisConfig`가 강제)

- `target`의 허용 키는 필수 `id`, `engine`, `labels`와 선택 `cloudwatch_db_instance_identifier` 네 개뿐이며 그 밖의 키는 거부됩니다. `id`는 중복 없는 필수 값입니다(화면과 CLI가 id로 대상을 지목합니다).
- 엔진: `mysql | postgresql | redis | sqlserver | oracle | dynamodb`
- DB 축 레이블은 **`db_instance`**입니다. `db_identifier`는 메트릭 레이블이 아니므로 거부됩니다.
- DynamoDB 대상만 `table_name`을 쓰고, 다른 엔진에서 쓰면 거부됩니다.
- 허용 레이블: `account_id, region, namespace, job, instance, db_instance, db_engine, table_name`
  (`pod/node/container` 등 레플리카 축은 중복 집계를 되살리므로 거부)
- `label_allowlist`는 **비워 두세요**. targets에서 자동 생성합니다.
- 설치기는 기본값을 **명시적으로** 기록합니다: `schema_version: 1`, `freshness_seconds: 120`, `verify_account: true`.
- `account_id`, `region`, `amp_workspace_id`, `model_id`는 위 설정에서 주입합니다. `diagnosis` 블록에 다른 값으로 적으면 거부됩니다.
- 레이블 값이 실제로 *존재*하는지는 지표 질의의 영역입니다. 이 도구는 형식만 검사하므로, 값이 실제와 다르면 설치는 되지만 화면이 지표를 찾지 못합니다.
- 설치기는 렌더링한 진단 설정을 실제 `DiagnosisConfig`로 검증합니다. 백엔드가 거부하면 plan이 `diagnosis_backend_rejected`(exit 30)로 멈춥니다. 파드만 뜨고 콘솔이 기동하지 못하는 상태를 막기 위한 차단입니다.

### fleet 비교(선택) — CloudWatch RDS 매핑과 모집단

`fleet` 범위 진단(여러 DB의 같은 지표 비교)은 두 가지를 **운영자가 명시**해야 합니다. 설치기는 값을 만들거나 유추하지 않습니다.

```yaml
diagnosis:
  targets:
    - id: mysql-prod-1
      engine: mysql
      labels:
        db_instance: <AMP 레이블 값>              # AMP 지표 축
      cloudwatch_db_instance_identifier: <RDS 식별자>   # CloudWatch AWS/RDS 차원(선택)
  fleet:
    inventory:                                    # 비교 모집단 선언(선택)
      - {id: mysql-prod-1, engine: mysql}
      - {id: pg-prod-2, engine: postgresql}
```

- **AMP 레이블 `db_instance`와 RDS `DBInstanceIdentifier`가 같다고 가정하지 않습니다.** 매핑을 적지 않은 대상은 전달하지 않고, 백엔드가 `identifier_unmapped`로 제외합니다.
- 식별자 형식: 영문자 시작, 영숫자·하이픈, 연속/끝 하이픈 금지, 1~63자(`diagnosis_target_cloudwatch_identifier`). `engine: dynamodb` 대상에는 쓸 수 없습니다(`diagnosis_target_cloudwatch_engine`).
- `fleet.inventory`는 검증 후 **그대로 전달**합니다(항목은 `id`, `engine` 두 키만). 선언하지 않으면 설치기가 targets로 모집단을 대신 만들지 않습니다.
- 선택 노브 `fleet_max_targets` / `fleet_max_queries` / `fleet_rate_weight` / `fleet_max_evidence_chars` / `fleet_deadline_seconds`는 적은 값만 전달합니다(0보다 큰 정수, 기본값은 진단 백엔드가 가짐).
- 권한: `cloudwatch_db_instance_identifier`가 **명시된 대상이 1개 이상일 때만** `cloudwatch:GetMetricData`를 추가합니다(4절). `fleet.inventory` 선언만으로는 권한을 넓히지 않습니다.

### 실행 이력·승인(선택, `automatic_analysis`)

`console_execution_region`(없으면 `aws_region`)과 `aiops_approval_table`이 **함께** 있을 때만 콘솔이 `--execution-region`/`--approval-table`로 기동하고 승인 테이블의 요청을 조회합니다.

- 승인 테이블 이름에는 기본값이 없습니다. 틀린 테이블의 빈 응답이 '승인 요청 없음'으로 오독되기 때문입니다.
- 저널 로그그룹 기본값: `/aiops/action-executions`(`ai-agent/tools/execution_journal.py`의 `DEFAULT_LOG_GROUP`)
- 블록을 비우면 승인 기록은 연결 전(`unavailable`)으로 표시됩니다. 0건이라는 뜻이 아닙니다.
- 한쪽만 지정하면 설정 검증에서 멈춥니다(exit 30).

허용 키는 아래 13개이며 그 밖의 키는 거부합니다(`automatic_analysis_unknown_keys`).

| 키 | 설치기 사용 | 형식 |
|---|---|---|
| `console_execution_region` / `aws_region` | 사용: 실행 이력 리전 | 리전 형식 |
| `aiops_approval_table` | 사용: 승인 테이블 | DynamoDB 이름 규칙(3~255자) |
| `aiops_execution_journal_log_group` | 사용: 저널 로그그룹 | `/`로 시작(기본 `/aiops/action-executions`) |
| `harness_id` | 미사용: 보관만 | AgentCore **Runtime ARN 전체** |
| `trigger_remote_readonly_ack` | 미사용: 보관만 | AgentCore **Runtime ARN 전체**(비어 있으면 거부) |
| `trigger_image` / `trigger_role_arn` / `amp_endpoint` / `report_topic_arn` / `trigger_cluster_name` / `trigger_namespace` / `trigger_config_dir` | 미사용: 보관만 | 문자열 |

- `trigger_remote_readonly_ack`는 `true/false`가 아니라 대상 Runtime ARN 전체를 적습니다. `ai-agent/setup/deploy-trigger.sh`가 같은 이름의 환경변수(`TRIGGER_REMOTE_READONLY_ACK`)를 `HARNESS_ID`와 글자 그대로 비교합니다. `harness_id`를 함께 적었다면 두 값이 같아야 하고(`readonly_ack_mismatch`), 설치기가 대신 만들어 넣지 않습니다.

### 관리 상태 화면(EKS/Prometheus) 연결

관리 상태 화면은 별도 설정 키 없이 이미 검증된 `region`, `eks_cluster_name`과 지표 출처를 매니페스트 env로 넘깁니다.

| env | 출처(management.yaml) |
|---|---|
| `DBOPS_HEALTH_REGION` | `region` |
| `DBOPS_HEALTH_CLUSTER_NAME` | `eks_cluster_name` |
| `DBOPS_HEALTH_WORKSPACE_ID` | `amp_workspace_id`(`managed`일 때만) |
| `DBOPS_HEALTH_PROMETHEUS_NAMESPACE` / `_SERVICE` / `_PORT` | `prometheus_namespace` / `prometheus_service` / `prometheus_port`(`eks`일 때만) |

- 리전, 클러스터 이름, 출처 하나가 **모두 있을 때만** 콘솔이 `--health-*`와 `--enable-live`로 기동합니다.
- **부분 설정은 거부**합니다. 하나라도 비면 기동을 멈추고 어떤 값이 비었는지 알려 줍니다.
- 셋이 **모두 비면** 콘솔은 정상 기동하고 화면이 상태를 `unavailable`로 표시합니다. `eks_cluster_name: DEFERRED` 같은 자리표시자는 이 env에서 빈 문자열로 내려갑니다.
- 상태 조회는 고정 읽기 질의이며, `managed`에서는 아래 4절의 AMP 조회 권한(`AmpQueryOnly`)을 씁니다.

---

## 3. 실행 순서

```bash
# 0) 설정 복사·입력
cp config/management.example.yaml management.yaml

# 1) 오프라인 검증(AWS/kubectl/docker 호출 0회) — 설정·번들·렌더링·백엔드 계약만 확인
MANAGEMENT_CONFIG=<repo>/management.yaml MANAGEMENT_OFFLINE=true \
  bash scripts/deploy-management.sh plan

# 2) 클라우드 사전 점검(읽기 전용) — 계정/클러스터/네임스페이스/StorageClass/AMP/IRSA/소유권/모델 확인
MANAGEMENT_CONFIG=<repo>/management.yaml bash scripts/deploy-management.sh plan

# 3) 적용(여기서만 변경이 생깁니다. 초기 관리자 비밀번호는 화면 입력, 14~256자)
MANAGEMENT_CONFIG=<repo>/management.yaml bash scripts/deploy-management.sh apply

# 4) 상태 확인 — 롤아웃 성공과 '수동 AI 구성됨'을 구분해 보고합니다
MANAGEMENT_CONFIG=<repo>/management.yaml bash scripts/deploy-management.sh status

# 5) 접속(공개 엔드포인트 없음)
kubectl -n <namespace> port-forward svc/dbops-console 8765:8765
#   → https://127.0.0.1:8765  (self-signed 인증서, 지문은 apply 로그에 출력)
```

접속하면 `/peer/` 화면으로 이동하고, 사용자 이름 `admin`과 apply 때 입력한 비밀번호로 로그인합니다. 화면과 역할은 [중앙 관리 콘솔 README](../central-console/README_ko.md)를 확인하세요.

`apply`는 계획 전문을 출력한 뒤 `yes` 입력을 받습니다(`MANAGEMENT_ASSUME_YES=true`로 생략). TLS Secret(`dbops-console-tls`)과 관리자 Secret(`dbops-console-admin`)은 없을 때만 만듭니다. 관리자 계정이 이미 PVC에 있으면 Secret을 지워도 비밀번호가 바뀌지 않으며, 이 도구는 비밀번호 변경·초기화를 제공하지 않습니다.

그 밖의 명령:

- `render`: 렌더링한 매니페스트와 이미지 빌드 컨텍스트를 `MANAGEMENT_OUT_DIR`에 씁니다.
- `build-image`: 이미지를 빌드·푸시하고 digest 참조를 출력합니다.
- `diagnose-now --target <id> --question "<질문>"`: 콘솔 없이 같은 진단 백엔드로 한 번 진단합니다.

종료코드: `0` 완료 / `10` 게이트 off / `20` 사전점검·미준비 / `30` 설정 무효 / `40` 운영자 중단 /
`50` 외부 명령 실패 / `60` 배포됐지만 수동 AI 진단 미구성.
**20/30/60은 완료로 집계하지 마세요.** `status`의 `0`은 리소스·이미지·진단 설정이 의도대로 배포됐다는 뜻이며, 화면 로그인이나 AI 진단의 실제 동작은 포트 포워드로 직접 확인합니다.

### 신규 설치(클러스터/AMP/역할/이미지가 아직 없을 때)

`bootstrap: true`로 두고 해당 키에 `DEFERRED`를 쓰면 **plan(오프라인)까지** 진행할 수 있습니다(`config/management.bootstrap-example.yaml`).
`apply`는 `MANAGEMENT_EKS_CLUSTER_NAME` / `MANAGEMENT_AMP_WORKSPACE_ID` / `MANAGEMENT_ROLE_ARN` / `MANAGEMENT_IMAGE` 환경변수(배포 도구 인자로는 `--eks-cluster-name` / `--amp-workspace-id` / `--role-arn` / `--image`)로 실제 값을 받아야만 실행되고, 그 시점에 검증합니다.
`DEFERRED`가 남아 있는 plan에서는 진단 백엔드 계약 검사가 `SKIP`으로 남습니다.

이미지 빌드 경로:

- 이미지를 **직접 빌드**할 거라면 `image: ""` + `ecr_repository: <저장소 이름>`을 씁니다. 필요하면 `MANAGEMENT_CREATE_ECR=true`로 저장소를 없을 때만 만듭니다.
- `MANAGEMENT_BUILD_IMAGE=true`를 준 plan은 이미지를 `pending`으로 세지 않고 apply 중 빌드·푸시할 예정이라고 보고합니다. 없으면 `pending: ["image"]`이고 exit 20입니다.
- `build-image` 명령은 설정 검증에서 클러스터/AMP/역할의 `DEFERRED`를 이유로 멈추지 않습니다. 이미지를 만들기 전에 plan과 같은 사전 점검을 실행합니다.
- `role_arn: DEFERRED` + `MANAGEMENT_CREATE_IAM=true`는 막힙니다. 만들 역할의 ARN을 운영자가 지정해야 합니다(`MANAGEMENT_ROLE_ARN=arn:aws:iam::111122223333:role/<이름>`). 이름을 추측해 만들지 않습니다.
- `MANAGEMENT_CREATE_IAM=true` / `MANAGEMENT_CREATE_STORAGECLASS=true`를 준 경우, 역할·StorageClass가 **없다는 응답**만 `생성 예정`으로 낮춰 apply의 생성 단계까지 진행합니다. 플래그가 없으면 `없음`은 `FAIL`(exit 20)이고, **권한 거부·시간 초과·형식 오류는 플래그가 있어도 FAIL**입니다. StorageClass를 만들 때는 EBS CSI 드라이버가 설치돼 있어야 합니다.

### 예상된 미준비를 성공과 구분하기

신규 설치 1회차는 `DEFERRED`나 이미지 미생성 때문에 plan이 20으로 끝납니다. 이 상태만 `0`으로 받으려면 **plan 전용** 플래그를 씁니다.

```bash
MANAGEMENT_CONFIG=<repo>/management.yaml MANAGEMENT_OFFLINE=true \
  MANAGEMENT_EXPECT_PENDING=true MANAGEMENT_JSON=true \
  bash scripts/deploy-management.sh plan
```

- 출력에 `pending: [...]`과 `ready_for_apply: false`(JSON에도 같은 키)가 함께 나오고, 래퍼는 `RESULT: 미준비 항목만 남음 … '완료' 가 아닙니다`로 표시합니다.
- 사전점검 실패(20)·설정 무효(30)·수동 AI 미구성(60)은 이 플래그로도 **0이 되지 않습니다**.
- `plan`이 아닌 명령에 주면 거부합니다(exit 30).

---

## 4. 런타임 권한(최소권한)

`MANAGEMENT_CREATE_IAM=true`로 만드는 IRSA 역할의 인라인 정책(`dbops-console-minimal`)입니다.

| 조건 | 권한 | 범위 |
|---|---|---|
| `metrics_backend: managed` | `aps:QueryMetrics/GetLabels/GetSeries/GetMetricMetadata` | 해당 AMP 워크스페이스 ARN |
| 항상 | `sts:GetCallerIdentity` | — |
| `manual_ai.enabled: true` | `bedrock:InvokeModel`, `bedrock:InvokeModelWithResponseStream` | 지정 모델/추론 프로파일 ARN |
| DynamoDB 대상 존재 | `cloudwatch:GetMetricData/ListMetrics` | (CloudWatch 지표는 리소스 한정 불가) |
| `cloudwatch_db_instance_identifier`가 명시된 대상 존재 | `cloudwatch:GetMetricData`만 | (동일) |
| 실행 이력 구성 | `logs:FilterLogEvents` | 해당 저널 로그그룹 ARN |
| 실행 이력 구성 | `dynamodb:GetItem/Scan` + `UpdateItem` | 해당 승인 테이블 ARN(승인/반려 기록용) |

DB 쓰기·Secrets 읽기·쿠버네티스 관리 권한은 넣지 않습니다. 이미 있는 역할의 정책은 `MANAGEMENT_CREATE_IAM=true`를 줄 때만 갱신하고, 주지 않으면 그 역할에 붙은 정책 내용을 확인하지 않습니다.

---

## 5. 컨테이너 기동 순서

1. `/tls/tls.crt`, `/tls/tls.key` 읽기 확인(없으면 실패)
2. `bootstrap.py sync-repo` — 이미지의 소스 사본을 상태 볼륨 `/state/repo`로 해시 기반 동기화(상태 볼륨에서 직접 고친 파일은 덮지 않고 실패)
3. `bootstrap.py sync-config` — ConfigMap의 `diagnosis.json` → **`/state/diagnosis.json`**(직접 고친 내용과 충돌하면 덮지 않고 실패)
4. `bootstrap.py init-admin` — 관리자 계정이 없을 때만 `console.py init-user`
5. `bootstrap.py serve` — serve 인자를 값 단위로 조립해 `exec`
   - 수동 AI 켜짐: `--diagnosis-config /state/diagnosis.json` + `--enable-live`
   - 실행 이력 구성: `--execution-region`, `--approval-table`, `--journal-log-group` + `--enable-live`
   - 관리 상태 값 구성: `--health-*` + `--enable-live`
   - `DBOPS_REQUIRE_INDEPENDENT_APPROVAL=true`: `--require-independent-approval`(매니페스트에는 이 변수가 없어 기본 `false`)
   - `DBOPS_PEER_INCIDENTS=true`이고 `--enable-live`가 붙은 경우: `--peer-incidents`
   - `DBOPS_LIVE_WRITES=true`이고 `--peer-incidents`가 붙은 경우: `--enable-live-writes`

`manifests/console.yaml`은 `DBOPS_PEER_INCIDENTS`와 `DBOPS_LIVE_WRITES`를 `"true"`로 둡니다. 배포 도구로 apply한 구성은 관리 상태 값이 모두 채워지므로, 이 매니페스트로 띄운 콘솔은 `--enable-live --peer-incidents --enable-live-writes`로 기동합니다. `--enable-live-writes`가 켜지면 서버는 구성 변경의 운영 반영 요청, 실행 요청의 승인·거부(승인 테이블 기록), 인시던트 조사의 시작·질문·승인을 받습니다. 두 값이 `"true"`가 아니면 해당 인자는 붙지 않습니다(`image/bootstrap.py`).

- 4절의 정책에는 인시던트 조사 백엔드(`ai-agent/console/server.py`)가 쓰는 CloudFormation·Step Functions·Lambda·S3·RDS·ElastiCache 권한이 없습니다. 조사 백엔드를 초기화하지 못하면 조사 요청은 503으로 응답합니다.
- 이미지에는 `kubectl`이 들어 있지 않습니다(`image/Dockerfile`).
- 컨테이너는 비루트(10001)로 실행되고 쓰기 가능한 경로는 `/state`와 `/tmp`뿐입니다. 서비스는 ClusterIP이고 프로브는 TCP입니다.

---

## 6. 지표 백엔드 선택과 상위 배포 대조

`management.yaml`의 `metrics_backend`는 관리 상태 화면과 수동 진단이 **함께** 따르는 선택입니다.

| 값 | 질의 대상 | 필요한 키 |
|---|---|---|
| `managed`(기본) | Amazon Managed Service for Prometheus | `amp_workspace_id` |
| `eks` | 클러스터 안 Prometheus | `prometheus_namespace`(+ 선택 `prometheus_service`/`prometheus_port`) |

상위 배포가 백엔드를 이미 골랐다면, 그 선택과 식별자를 **대조 전용** 값으로 넘깁니다. 래퍼 환경변수는 `MANAGEMENT_METRICS_BACKEND`, `MANAGEMENT_EXPECT_EKS_CLUSTER_NAME`, `MANAGEMENT_EXPECT_PROMETHEUS_NAMESPACE`, `MANAGEMENT_EXPECT_AMP_WORKSPACE_ID`, `MANAGEMENT_EXPECT_ACCOUNT_ID`, `MANAGEMENT_EXPECT_REGION`, `MANAGEMENT_EXPECT_NAMESPACE`이고, 배포 도구 인자는 `--metrics-backend`와 `--expect-*`입니다.

- 전달값은 `management.yaml`을 덮어쓰지 않습니다. 다르면 `upstream_selection_mismatch`(exit 30)로 멈추므로 두 설정을 같게 맞추세요.
- `DEFERRED` 자리표시자는 대조하지 않습니다. 실제 값은 `MANAGEMENT_EKS_CLUSTER_NAME` / `MANAGEMENT_AMP_WORKSPACE_ID` / `MANAGEMENT_ROLE_ARN`으로 결합하며, 설정에 이미 다른 실제 값이 있으면 `override_conflicts_config`(exit 30)로 멈춥니다.
- 대조 값을 주지 않으면 대조를 건너뜁니다.

콘솔을 직접 기동할 때도 상태 조회(`--health-*`)와 수동 진단(`--diagnosis-config`)이 같은 출처를 보는지 검사합니다. 다르면 `health_backend_mismatch`로 기동하지 않고, `--health-prometheus-service` / `--health-prometheus-port`만 주면 `invalid_health_config`로 거부합니다(네임스페이스와 함께만 유효).
