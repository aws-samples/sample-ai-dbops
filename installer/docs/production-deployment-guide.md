# Production Deployment Guide / 프로덕션 배포 가이드

## 최종 collector 배포 전후 확인 (2026-10-15)

**수집기 소스 기준: PRODUCTION `04e1021` / WORKSHOP `edca4dd`.** 정적 코드 대조이며 실제 DB·Exporter 실행, 배포, 부하·비용 검증 완료를 의미하지 않는다.

PRODUCTION은 실제 서비스 DB 이식용이며 샘플 DB·부하 생성기는 배포 구성에서 제외한다. 현재 `deploy.sh`에서 MySQL은 기본 Exporter와 sql_exporter를 같은 Pod로 배선하고, custom Service는 `mysql-sqlexporter-<name>:9399`다. SQL Server도 같은 Pod의 사이드카이며 `mssql-sqlexporter-<name>:9399`를 사용한다. Oracle은 `config.yaml`에 타깃을 등록한 경우의 경로다.

| 확인 대상 | 현재 기준 |
|---|---|
| MySQL custom | 공식 mysqld_exporter는 임의 SQL 미지원. `mysql/{tier}.yaml` 원본 → `scripts/convert-mysql-collectors.py` → `mysql/sql-exporter/{tier}.yaml`의 sql_exporter 경로 확인. standard의 Buffer Pool 수치·full-scan digest 라벨/값이 생성물에 있는지 확인 |
| PostgreSQL | `scripts/build-pg-queries.py`가 legacy + grade tier를 단일 파일로 병합. gold/silver/bronze/none=56/42/23/17쿼리. `none`도 legacy를 포함하며 PG16+ legacy I/O와 기존 확장 조건이 남음 |
| SQL Server | awaragi 기본 4000과 sql_exporter custom 9399를 각각 확인. 최상위 queries/metrics, query_ref 연결, 값 컬럼별 이름 사용. Version Store 누적 KB는 `rate()`로, conflict ratio는 base로 나눈 값으로 해석 |
| Oracle | 공식 `oracle/official/`과 community 형식을 혼용하지 않음. community `scrapeinterval` 미지원, Prometheus `scrape_interval`로 설정. plan 단계는 추정 숫자이며 SQL/XML 원문 아님. autoextend headroom은 실제 디스크 여유 보증 아님 |
| Redis/Valkey | `redis_script_values`의 `cluster_nodes_fail_flagged` / `cluster_nodes_pfail_flagged` / `cluster_nodes_handshake_flagged`를 구분. FAIL/PFAIL은 각각 `fail`/`fail?` 정확 토큰. 상태별 집계이며 개별 노드/슬롯 매핑 아님. 비클러스터/거부/상한에서는 부재를 정상 0으로 간주하지 않음 |

**기본 배포 제외**: MySQL `mysql/sql-exporter/nonaws.yaml`, Oracle nonaws 두 형식, SQL Server nonaws/AG, Oracle Diagnostics Pack opt-in, PG `optional-pg16-io-fsync.yaml`/`optional-pgstattuple-bloat.yaml`은 별도 조건·연결을 확인한다. PG nonaws **legacy 파일은 예외적으로 기본 병합 포함**이다. PG `ondemand-sql/`, MySQL `optional-session-diagnostics.sql`, SQL Server `optional-*-ondemand.sql`은 수동 자료이며 배포 시 자동 실행하지 않는다.

운영 승인을 거친 배포 후 실제 Custom endpoint의 지표·타입·라벨, Prometheus target, 수집 오류와 쿼리 비용을 확인한다. 기본 Exporter의 `up=1` 또는 30초 경과만으로 전체 커스텀 성공을 판정하지 않는다. 아래 기존 배포 절차/기대값은 실행 결과가 아니다.

[최종 적용 경계](../custom-metrics/COLLECTOR_SYNC_NOTES_ko.md) · [현재 수집 주기](custom-metrics-3tier-interval-implementation_ko.md) · [문서 목차](db-monitoring-document-index_ko.md)

---

A detailed guide for deploying the AWS Database Monitoring Platform to a production environment.

AWS 데이터베이스 모니터링 플랫폼을 프로덕션 환경에 배포하기 위한 상세 가이드입니다.

---

## Table of Contents / 목차

1. [Pre-Deployment Checklist / 사전 준비 체크리스트](#사전-준비-체크리스트)
2. [config.yaml Authoring Guide / config.yaml 작성 가이드](#configyaml-작성-가이드)
3. [Creating a Monitoring-Only DB Account / 모니터링 전용 DB 계정 생성](#모니터링-전용-db-계정-생성)
4. [Verifying Network Connectivity / 네트워크 연결 확인](#네트워크-연결-확인)
5. [Running the Deployment / 배포 실행](#배포-실행)
6. [Post-Deployment Verification / 배포 후 검증](#배포-후-검증)
7. [How to Add Custom Metrics / 커스텀 메트릭 추가 방법](#커스텀-메트릭-추가-방법)
8. [Troubleshooting / 트러블슈팅](#트러블슈팅)

---

## Clone the Repository / 레포지토리 클론

```bash
git clone https://github.com/Deokhyun-Lee/AWS_AI_DBOPS_PRODUCTION.git
cd AWS_AI_DBOPS_PRODUCTION
```

## Pre-Deployment Checklist / 사전 준비 체크리스트

Before starting the deployment, confirm all of the following items:

배포를 시작하기 전에 아래 항목을 모두 확인하세요:

### AWS Environment / AWS 환경

- [ ] Install AWS CLI v2 and configure the profile (verify with `aws sts get-caller-identity`) / AWS CLI v2 설치 및 프로필 설정 (`aws sts get-caller-identity` 확인)
- [ ] Verify AMP service availability in the target region / 대상 리전에서 AMP 서비스 사용 가능 여부 확인
- [ ] IAM permissions: EKS creation, CloudFormation, IAM role creation, Secrets Manager / IAM 권한: EKS 생성, CloudFormation, IAM 역할 생성, Secrets Manager
- [ ] Identify the target VPC and subnet IDs / 대상 VPC 및 서브넷 ID 파악
- [ ] Identify the DB security group IDs / DB 보안 그룹 ID 파악

### Tool Installation / 도구 설치

```bash
# Verify required tool versions
# 필수 도구 버전 확인
aws --version           # >= 2.x
eksctl version          # >= 0.170
kubectl version --client # >= 1.28
helm version            # >= 3.12
yq --version            # >= 4.x
```

### DB Access Info / DB 접근 정보

- [ ] Confirm each DB's endpoint (host:port) / 각 DB의 엔드포인트 (호스트:포트) 확인
- [ ] DB administrator account credentials (for creating the monitoring user) / DB 관리자 계정 정보 (모니터링 사용자 생성용)
- [ ] Password stored in AWS Secrets Manager (or planned) / AWS Secrets Manager에 비밀번호 저장 완료 (또는 저장 계획)

### Network / 네트워크

- [ ] Identify the VPC relationship between EKS and the DBs (same VPC / different VPC / different account) / EKS와 DB의 VPC 관계 파악 (동일 VPC / 다른 VPC / 다른 계정)
- [ ] If needed, complete VPC Peering or Transit Gateway setup / 필요시 VPC Peering 또는 Transit Gateway 설정 완료
- [ ] Confirm that NACLs do not block the DB ports / NACL이 DB 포트를 차단하지 않는지 확인

---

## config.yaml Authoring Guide / config.yaml 작성 가이드

### Basic Structure / 기본 구조

```yaml
# =============================================================================
# config.yaml - DB 모니터링 플랫폼 설정
# =============================================================================

project:
  name: my-company-db-monitoring
  environment: production     # production | staging | development

# AWS 기본 설정
aws:
  region: ap-northeast-2
  account_id: "123456789012"

# EKS 클러스터 설정
eks:
  cluster_name: db-monitoring-prod
  vpc_id: vpc-0123456789abcdef0
  subnet_ids:
    - subnet-aaaaaaaaaaaaa
    - subnet-bbbbbbbbbbbbb
    - subnet-ccccccccccccc
  node_security_group_id: sg-0123456789abcdef0

# AMP 설정
amp:
  workspace_id: ws-xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
  # workspace_id는 amp-workspace.yaml 배포 후 확인

# 모니터링 대상 데이터베이스
databases: []  # 아래 엔진별 예시 참조
```

### Per-Engine Configuration Examples / 엔진별 설정 예시

#### MySQL / Aurora MySQL

```yaml
databases:
  - name: production-mysql          # 식별용 이름 (고유해야 함)
    engine: mysql                    # mysql | postgresql | sqlserver | redis
    host: mydb.cluster-xxxx.ap-northeast-2.rds.amazonaws.com
    port: 3306
    # Secrets Manager ARN (monitor 사용자 인증 정보)
    secret_arn: arn:aws:secretsmanager:ap-northeast-2:123456789012:secret:*    # 보안 그룹 ID (인바운드 규칙 추가용)
    security_group_id: sg-mysql12345

    # 수집할 메트릭 그룹 (선택 사항, 기본값: 모두 수집)
    metrics:
      - global_status         # SHOW GLOBAL STATUS
      - global_variables      # SHOW GLOBAL VARIABLES
      - slave_status          # 복제 상태
      - innodb_metrics        # InnoDB 엔진 메트릭
      - info_schema.tables    # 테이블 크기/행 수
      - perf_schema.events_statements  # 쿼리 통계

    # 스크랩 간격 (기본 30초)
    scrape_interval: 30s

    # 커스텀 SQL은 config.yaml 대신 엔진별 tier 원본에서 편집한다(방법 2 참조).
```

#### PostgreSQL / Aurora PostgreSQL

```yaml
databases:
  - name: production-postgres
    engine: postgresql
    host: pgdb.cluster-xxxx.ap-northeast-2.rds.amazonaws.com
    port: 5432
    secret_arn: arn:aws:secretsmanager:ap-northeast-2:123456789012:secret:*    security_group_id: sg-pg12345

    metrics:
      - pg_stat_activity      # 활성 세션, 대기 이벤트
      - pg_stat_replication   # 복제 지연
      - pg_statio_user_tables # 테이블 I/O 통계
      - pg_stat_bgwriter      # Background Writer 통계
      - pg_stat_database      # 데이터베이스 수준 통계
      - pg_locks              # 락 정보

    # 자동 검색할 데이터베이스 (기본: postgres)
    auto_discover_databases: true
    exclude_databases:
      - template0
      - template1
      - rdsadmin
```

#### SQL Server (RDS)

```yaml
databases:
  - name: production-sqlserver
    engine: sqlserver
    host: mssql.xxxx.ap-northeast-2.rds.amazonaws.com
    port: 1433
    secret_arn: arn:aws:secretsmanager:ap-northeast-2:123456789012:secret:*    security_group_id: sg-mssql12345

    metrics:
      - mssql_instance        # 인스턴스 수준 메트릭
      - mssql_database        # 데이터베이스 크기, 상태
      - mssql_wait_stats      # 대기 통계 (성능 병목 분석)
      - mssql_os_memory       # OS 메모리 사용량
      - mssql_batch_requests  # 초당 배치 요청 수
      - mssql_connections     # 연결 수
```

#### Redis (ElastiCache)

```yaml
databases:
  - name: production-redis
    engine: redis
    host: redis-cluster.xxxx.apne2.cache.amazonaws.com
    port: 6379
    # Redis 6+ ACL 사용 시에만 필요
    secret_arn: arn:aws:secretsmanager:ap-northeast-2:123456789012:secret:*    security_group_id: sg-redis12345

    # ElastiCache 클러스터 모드 설정
    cluster_mode: enabled     # enabled | disabled
    # 클러스터 모드 시 각 노드를 개별 모니터링
    discover_nodes: true

    metrics:
      - memory              # 메모리 사용량, 조각화율
      - clients             # 연결된 클라이언트 수
      - commands            # 커맨드 처리 통계
      - replication         # 복제 상태, 오프셋
      - keyspace            # 키 수, TTL 분포
      - latency             # 커맨드별 지연 시간
```

---

## Creating a Monitoring-Only DB Account / 모니터링 전용 DB 계정 생성

Create a least-privilege dedicated monitoring account on each database.

각 데이터베이스에 최소 권한의 전용 모니터링 계정을 생성합니다.

### Automatic Creation (Using the Script) / 자동 생성 (스크립트 사용)

```bash
# MySQL
./scripts/create-monitoring-user.sh mysql \
  -h mydb.cluster-xxxx.rds.amazonaws.com \
  -u admin \
  -p 'AdminPassword123'

# PostgreSQL
./scripts/create-monitoring-user.sh postgresql \
  -h pgdb.cluster-xxxx.rds.amazonaws.com \
  -u postgres \
  -p 'AdminPassword123'

# SQL Server
./scripts/create-monitoring-user.sh sqlserver \
  -h mssql.xxxx.rds.amazonaws.com \
  -u admin \
  -p 'AdminPassword123'

# Redis (6+ ACL)
./scripts/create-monitoring-user.sh redis \
  -h redis-cluster.xxxx.cache.amazonaws.com \
  -p 'AuthToken123'
```

### SQL Preview (Dry Run) / SQL 확인 (Dry Run)

You can review the SQL that will be generated before actually executing it:

실제 실행 전에 생성될 SQL을 확인할 수 있습니다:

```bash
./scripts/create-monitoring-user.sh mysql \
  -h mydb.cluster-xxxx.rds.amazonaws.com \
  --dry-run
```

### Store in Secrets Manager / Secrets Manager에 저장

Store the generated password in AWS Secrets Manager:

생성된 비밀번호를 AWS Secrets Manager에 저장합니다:

```bash
aws secretsmanager create-secret \
  --name "db-monitoring/mysql/monitor" \
  --description "MySQL monitoring user credentials" \
  --secret-string '{"username":"monitor","password":"GeneratedPassword123"}' \
  --tags Key=project,Value=db-monitoring

# ARN 확인
aws secretsmanager describe-secret \
  --secret-id "db-monitoring/mysql/monitor" \
  --query 'ARN' --output text
```

---

## Verifying Network Connectivity / 네트워크 연결 확인

### Scenario Detection / 시나리오 판별

```bash
# EKS VPC와 DB VPC 비교
EKS_VPC=$(aws eks describe-cluster --name <클러스터명> --query 'cluster.resourcesVpcConfig.vpcId' --output text)
DB_VPC=$(aws rds describe-db-instances --db-instance-identifier <DB명> --query 'DBInstances[0].DBSubnetGroup.VpcId' --output text)

if [ "$EKS_VPC" == "$DB_VPC" ]; then
    echo "✅ 동일 VPC - 보안 그룹 규칙만 추가하면 됩니다"
else
    echo "⚠️  다른 VPC - VPC Peering 또는 Transit Gateway가 필요합니다"
fi
```

### Security Group Setup / 보안 그룹 설정

```bash
# 방법 1: CloudFormation으로 자동 설정
aws cloudformation deploy \
  --template-file network/security-group-rules.yaml \
  --stack-name db-monitoring-sg-rules \
  --parameter-overrides \
    EksNodeSecurityGroupId=sg-eks-nodes \
    MySQLSecurityGroupId=sg-mysql-db \
    PostgreSQLSecurityGroupId=sg-pg-db

# 방법 2: AWS CLI로 수동 설정
aws ec2 authorize-security-group-ingress \
  --group-id sg-mysql-db \
  --protocol tcp \
  --port 3306 \
  --source-group sg-eks-nodes \
  --description "Allow monitoring from EKS"
```

### Connectivity Test / 연결 테스트

```bash
# EKS 노드에서 DB 포트 연결 테스트
kubectl run net-test --rm -it --image=nicolaka/netshoot --restart=Never -- \
  bash -c "nc -zv mydb.cluster-xxxx.rds.amazonaws.com 3306 -w 5"
```

For details, refer to the [Network Connectivity Guide](../network/connectivity-guide.md).

자세한 내용은 [네트워크 연결 가이드](../network/connectivity-guide.md)를 참조하세요.

---

## Running the Deployment / 배포 실행

### Step 1: Create the EKS cluster / Step 1: EKS 클러스터 생성

```bash
# 플레이스홀더를 실제 값으로 교체
sed -i "s/\${CLUSTER_NAME}/db-monitoring-prod/g" infrastructure/eks-cluster.yaml
sed -i "s/\${REGION}/ap-northeast-2/g" infrastructure/eks-cluster.yaml
sed -i "s/\${VPC_ID}/vpc-0123456789/g" infrastructure/eks-cluster.yaml

# 클러스터 생성 (약 15-20분 소요)
eksctl create cluster -f infrastructure/eks-cluster.yaml

# kubeconfig 업데이트
aws eks update-kubeconfig --name db-monitoring-prod --region ap-northeast-2
```

### Step 2: Create the AMP workspace / Step 2: AMP 워크스페이스 생성

```bash
aws cloudformation deploy \
  --template-file infrastructure/amp-workspace.yaml \
  --stack-name db-monitoring-amp \
  --parameter-overrides \
    WorkspaceAlias=db-monitoring-production

# 워크스페이스 ID와 엔드포인트 확인
aws cloudformation describe-stacks \
  --stack-name db-monitoring-amp \
  --query 'Stacks[0].Outputs'
```

### Step 3: Create IAM roles / Step 3: IAM 역할 생성

```bash
# OIDC Provider 정보 확인
OIDC_URL=$(aws eks describe-cluster --name db-monitoring-prod \
  --query 'cluster.identity.oidc.issuer' --output text | sed 's|https://||')
OIDC_ARN="arn:aws:iam::$(aws sts get-caller-identity --query Account --output text):oidc-provider/${OIDC_URL}"
AMP_ARN=$(aws cloudformation describe-stacks --stack-name db-monitoring-amp \
  --query 'Stacks[0].Outputs[?OutputKey==`WorkspaceArn`].OutputValue' --output text)

aws cloudformation deploy \
  --template-file infrastructure/iam-roles.yaml \
  --stack-name db-monitoring-iam \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides \
    EksClusterName=db-monitoring-prod \
    EksOidcProviderArn="$OIDC_ARN" \
    EksOidcProviderUrl="$OIDC_URL" \
    AMPWorkspaceArn="$AMP_ARN"
```

### Step 4: Configure namespace and Secrets / Step 4: 네임스페이스 및 Secrets 설정

```bash
# 네임스페이스 생성
kubectl create namespace db-monitoring

# External Secrets Operator 설치 (Secrets Manager 동기화)
helm repo add external-secrets https://charts.external-secrets.io
helm install external-secrets external-secrets/external-secrets \
  -n db-monitoring \
  --set serviceAccount.annotations."eks\.amazonaws\.com/role-arn"="<ExternalSecretsRoleArn>"
```

### Step 5: Deploy the monitoring stack / Step 5: 모니터링 스택 배포

> **참고**: 이 저장소에는 `helm/monitoring` 차트가 없습니다. 저장소가 제공하는 배포는 `config.yaml`을 읽는 `./deploy.sh`입니다([설치기 README](../README.md)). 아래 `helm/monitoring` 예시는 직접 만든 차트로 배포할 때의 모양입니다.
>
> **Note**: this repository does not contain a `helm/monitoring` chart. The deployment it provides is `./deploy.sh`, which reads `config.yaml` (see the [installer README](../README.md)). The `helm/monitoring` examples below show the shape of a deployment with a chart of your own.

```bash
# Prometheus + Exporter 배포
helm upgrade --install monitoring ./helm/monitoring \
  -n db-monitoring \
  -f config.yaml \
  --set prometheus.serviceAccount.annotations."eks\.amazonaws\.com/role-arn"="<PrometheusRoleArn>" \
  --set amp.remoteWriteUrl="<AMP RemoteWrite URL>"

# 배포 상태 확인
kubectl rollout status deployment -n db-monitoring --timeout=300s
```

---

## Post-Deployment Verification / 배포 후 검증

### Overall Status Check / 종합 상태 확인

```bash
./scripts/check-status.sh
```

### Individual Verification Items / 개별 검증 항목

#### 1. Verify Pods are running / 1. Pod 정상 동작 확인

```bash
kubectl get pods -n db-monitoring
# 모든 Pod이 Running 상태여야 합니다

# Exporter 로그 확인 (에러 없는지)
kubectl logs -n db-monitoring -l app=mysqld-exporter --tail=20
kubectl logs -n db-monitoring -l app=postgres-exporter --tail=20
```

#### 2. Check Prometheus targets / 2. Prometheus 타겟 확인

```bash
# Prometheus UI 접근 (포트 포워딩)
kubectl port-forward -n db-monitoring svc/prometheus 9090:9090

# 브라우저에서 http://localhost:9090/targets 확인
# 모든 타겟이 "UP" 상태여야 합니다
```

#### 3. Verify data ingestion into AMP / 3. AMP 데이터 수신 확인

```bash
# AMP에서 쿼리 실행
AMP_ENDPOINT=$(aws amp describe-workspace \
  --workspace-id <workspace-id> \
  --query 'workspace.prometheusEndpoint' --output text)

# up 메트릭 확인 (1이면 정상)
awscurl --service aps --region ap-northeast-2 \
  "${AMP_ENDPOINT}api/v1/query?query=up"
```

#### 4. Verify alerting (optional) / 4. 알림 동작 확인 (선택)

```bash
# 테스트 알림 발생 (Alertmanager)
kubectl port-forward -n db-monitoring svc/alertmanager 9093:9093
curl -X POST http://localhost:9093/api/v2/alerts \
  -H "Content-Type: application/json" \
  -d '[{"labels":{"alertname":"TestAlert","severity":"info"},"annotations":{"summary":"This is a test"}}]'
```

---

## How to Add Custom Metrics / 커스텀 메트릭 추가 방법

> **참고**: 이 저장소에는 `helm/monitoring` 차트가 없습니다. 저장소가 제공하는 배포는 `config.yaml`을 읽는 `./deploy.sh`입니다([설치기 README](../README.md)). 방법 1과 방법 3의 `helm/monitoring` 예시는 직접 만든 차트로 배포할 때의 모양입니다.
>
> **Note**: this repository does not contain a `helm/monitoring` chart. The deployment it provides is `./deploy.sh`, which reads `config.yaml` (see the [installer README](../README.md)). The `helm/monitoring` examples in methods 1 and 3 show the shape of a deployment with a chart of your own.

### Method 1: Enable built-in Exporter metrics / 방법 1: Exporter 내장 메트릭 활성화

Each Exporter can control which metrics to collect via flags:

각 Exporter는 플래그로 수집할 메트릭을 제어할 수 있습니다:

```yaml
# helm/monitoring/values.yaml 내 Exporter 설정
mysqld_exporter:
  extraArgs:
    - --collect.info_schema.innodb_tablespaces
    - --collect.perf_schema.eventsstatements
    - --collect.perf_schema.file_events
```

### Method 2: Add custom queries / 방법 2: 실제 수집 원본 수정

`config.yaml`에 임의 `custom_queries` SQL을 추가하는 과거 예시 대신, 실제 배포가 읽는 엔진별 원본을 수정한다. 공식 mysqld_exporter는 사용자 SQL YAML을 읽지 않는다.

| 엔진 | 수정/생성 경로 |
|---|---|
| MySQL | `custom-metrics/mysql/{tier}.yaml` → `scripts/convert-mysql-collectors.py` → `custom-metrics/mysql/sql-exporter/{tier}.yaml` |
| PostgreSQL | legacy + `custom-metrics/postgresql/{tier}.yaml` → `scripts/build-pg-queries.py`의 단일 grade별 병합본 |
| SQL Server | `custom-metrics/sqlserver/{tier}.yaml`의 최상위 queries/metrics |
| Oracle | 현재 공식 Exporter 배포는 `custom-metrics/oracle/official/{tier}.yaml`; community와 형식·주기 필드를 혼용하지 않음 |
| Redis/Valkey | `custom-metrics/redis/redis-custom-metrics.lua`; tier YAML은 카탈로그 |

변경 승인 후 대상 엔진의 `scripts/central-sync.sh publish <engine>`로 게시하고 실제 custom endpoint를 검증한다. MySQL 생성된 nonaws, PG optional, Oracle nonaws/ASH 및 수동 SQL은 기본 tier 게시에 자동 추가되지 않는다. 상세 절차는 [확장 워크플로](../custom-metrics/README-extension-workflow.md)와 [self-managed 적용](../custom-metrics/README-nonaws-custom-metrics.md)을 따른다.

### Method 3: Add a new Exporter / 방법 3: 새로운 Exporter 추가

Add a new Deployment under `helm/monitoring/templates/`:

`helm/monitoring/templates/`에 새 Deployment를 추가합니다:

```yaml
# helm/monitoring/templates/custom-exporter.yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: custom-exporter
  namespace: {{ .Release.Namespace }}
spec:
  replicas: 1
  selector:
    matchLabels:
      app: custom-exporter
  template:
    spec:
      containers:
        - name: exporter
          image: your-custom-exporter:latest
          ports:
            - containerPort: 9999
              name: metrics
---
apiVersion: v1
kind: Service
metadata:
  name: custom-exporter
  labels:
    app: custom-exporter
  annotations:
    prometheus.io/scrape: "true"
    prometheus.io/port: "9999"
spec:
  ports:
    - port: 9999
      targetPort: metrics
  selector:
    app: custom-exporter
```

---

## Troubleshooting / 트러블슈팅

### When the Exporter cannot connect to the DB / Exporter가 DB에 연결하지 못하는 경우

```
Error: dial tcp 10.1.2.3:3306: i/o timeout
```

**Cause and Resolution: / 원인 및 해결:**

1. **Check the security group / 보안 그룹 확인**
   ```bash
   # DB 보안 그룹에 EKS 노드 SG가 허용되어 있는지 확인
   aws ec2 describe-security-groups --group-ids sg-db-xxx \
     --query "SecurityGroups[].IpPermissions[?FromPort==\`3306\`]"
   ```

2. **Check routing (if a different VPC) / 라우팅 확인 (다른 VPC인 경우)**
   ```bash
   # 라우트 테이블에 대상 VPC CIDR로의 라우트가 있는지
   aws ec2 describe-route-tables --route-table-ids rtb-xxx
   ```

3. **Check DNS resolution / DNS 해석 확인**
   ```bash
   kubectl run dns-test --rm -it --image=busybox --restart=Never -- \
     nslookup mydb.cluster-xxxx.rds.amazonaws.com
   ```

### Prometheus RemoteWrite failure / Prometheus RemoteWrite 실패

```
level=warn msg="Error sending batch" err="server returned HTTP status 403 Forbidden"
```

**Cause and Resolution: / 원인 및 해결:**

1. **Check the IRSA configuration / IRSA 설정 확인**
   ```bash
   # ServiceAccount 어노테이션 확인
   kubectl get sa prometheus -n db-monitoring -o yaml | grep role-arn

   # Pod이 올바른 역할을 사용하는지 확인
   kubectl exec -n db-monitoring <prometheus-pod> -- \
     aws sts get-caller-identity
   ```

2. **Check the IAM policy / IAM 정책 확인**
   ```bash
   # 역할에 AMP RemoteWrite 권한이 있는지
   aws iam get-role-policy --role-name <role-name> --policy-name AMPRemoteWritePolicy
   ```

### When a Pod is in CrashLoopBackOff / Pod이 CrashLoopBackOff인 경우

```bash
# 이전 컨테이너 로그 확인
kubectl logs -n db-monitoring <pod-name> --previous

# 이벤트 확인
kubectl describe pod -n db-monitoring <pod-name>

# 리소스 부족 확인
kubectl top nodes
kubectl top pods -n db-monitoring
```

### When metrics are not stored in AMP / 메트릭이 AMP에 저장되지 않는 경우

```bash
# 1. Prometheus 로컬에서 메트릭 확인
kubectl port-forward -n db-monitoring svc/prometheus 9090:9090
# http://localhost:9090 에서 쿼리 실행

# 2. RemoteWrite 큐 상태 확인
curl -s http://localhost:9090/api/v1/status/runtimeinfo | jq '.data.storageRetention'

# 3. RemoteWrite 에러 메트릭
curl -s http://localhost:9090/api/v1/query?query=prometheus_remote_storage_failed_samples_total
```

### Secrets Manager access failure / Secrets Manager 접근 실패

```
error: failed to get secret:*
```

```bash
# External Secrets Operator 역할 확인
kubectl get sa external-secrets -n db-monitoring -o yaml

# SecretStore 상태 확인
kubectl get secretstore -n db-monitoring
kubectl describe secretstore -n db-monitoring <name>

# ExternalSecret 동기화 상태
kubectl get externalsecret -n db-monitoring
```

### Node resource shortage / 노드 리소스 부족

```bash
# 노드 사용량 확인
kubectl top nodes

# Pod별 리소스 요청/제한 확인
kubectl get pods -n db-monitoring -o custom-columns=\
  NAME:.metadata.name,\
  CPU_REQ:.spec.containers[0].resources.requests.cpu,\
  MEM_REQ:.spec.containers[0].resources.requests.memory

# 노드 그룹 스케일 업
eksctl scale nodegroup \
  --cluster db-monitoring-prod \
  --name monitoring-nodes \
  --nodes 4 --nodes-max 6
```

---

## Maintenance / 유지보수

### Regular Tasks / 정기 작업

| Frequency / 주기 | Task / 작업 | Command / 명령어 |
|------|------|--------|
| Daily / 매일 | Status check / 상태 확인 | `./scripts/check-status.sh` |
| Weekly / 주간 | Clean up unused metrics / 미사용 메트릭 정리 | Review Prometheus Recording Rules / Prometheus Recording Rules 검토 |
| Monthly / 월간 | Update Exporter versions / Exporter 버전 업데이트 | `helm upgrade monitoring ./helm/monitoring` |
| Quarterly / 분기 | Upgrade EKS version / EKS 버전 업그레이드 | `eksctl upgrade cluster` |

### Backup and Restore / 백업 및 복원

AMP is AWS-managed and backed up automatically. Grafana dashboards and alert rules are managed in Git:

AMP는 AWS 관리형으로 자동 백업됩니다. Grafana 대시보드와 알림 규칙은 Git으로 관리합니다:

```bash
# 대시보드 내보내기
curl -s http://localhost:3000/api/dashboards/uid/<uid> | jq '.dashboard' > dashboards/exported.json

# 알림 규칙 내보내기
kubectl get prometheusrule -n db-monitoring -o yaml > alerts/backup.yaml
```

---

## Reference Links / 참고 링크

- [Amazon Managed Service for Prometheus documentation / Amazon Managed Service for Prometheus 문서](https://docs.aws.amazon.com/prometheus/)
- [Amazon Managed Grafana documentation / Amazon Managed Grafana 문서](https://docs.aws.amazon.com/grafana/)
- [EKS Best Practices Guide](https://aws.github.io/aws-eks-best-practices/)
- [mysqld_exporter GitHub](https://github.com/prometheus/mysqld_exporter)
- [postgres_exporter GitHub](https://github.com/prometheus-community/postgres_exporter)
- [Network Connectivity Guide / 네트워크 연결 가이드](../network/connectivity-guide.md)


---

## Scaling for Large Environments / 대규모 환경 확장

In large environments with 50 or more monitored DB instances, a single Prometheus struggles to handle the collection load. Refer to the guide below to scale out.

모니터링 대상 DB 인스턴스가 50개 이상인 대규모 환경에서는 단일 Prometheus로 수집 부하를 감당하기 어렵습니다. 아래 가이드를 참고하여 확장하세요.

### Prometheus Target Sharding (hashmod)

```
┌─────────────────────────────────────────────────────────┐
│  50+ DB Instances (Exporters)                            │
│  ┌─────┐ ┌─────┐ ┌─────┐ ┌─────┐ ┌─────┐ ... ┌─────┐  │
│  │DB-01│ │DB-02│ │DB-03│ │DB-04│ │DB-05│     │DB-N │  │
│  └──┬──┘ └──┬──┘ └──┬──┘ └──┬──┘ └──┬──┘     └──┬──┘  │
└─────┼───────┼───────┼───────┼───────┼───────────┼──────┘
      │       │       │       │       │           │
      ▼       ▼       ▼       ▼       ▼           ▼
┌─────────────────────────────────────────────────────────┐
│  hashmod(address) % SHARD_COUNT                          │
│                                                          │
│  ┌─────────────┐ ┌─────────────┐ ┌─────────────┐       │
│  │ Prometheus-0│ │ Prometheus-1│ │ Prometheus-2│ ...    │
│  │ (shard=0)   │ │ (shard=1)   │ │ (shard=2)   │       │
│  │ DB-01,04,...│ │ DB-02,05,...│ │ DB-03,06,...│       │
│  └──────┬──────┘ └──────┬──────┘ └──────┬──────┘       │
└─────────┼───────────────┼───────────────┼───────────────┘
          │               │               │
          ▼               ▼               ▼
┌─────────────────────────────────────────────────────────┐
│          Amazon Managed Prometheus (AMP)                  │
│          모든 샤드의 데이터가 통합 저장                      │
└─────────────────────────────────────────────────────────┘
```

#### Configuration Steps / 설정 방법

1. **Edit config.yaml / config.yaml 수정**:
```yaml
monitoring:
  shard_count: 4  # 50~100 DB → 4, 100~200 DB → 8 권장
```

2. **Deploy the StatefulSet / StatefulSet 배포**:
```bash
# 환경변수 치환 후 적용
export SHARD_COUNT=4
export NAMESPACE=db-monitoring
envsubst < prometheus/target-sharding.yaml | kubectl apply -f -
```

3. **Verify / 검증**:
```bash
# 모든 샤드 Pod이 Running인지 확인
kubectl get pods -l component=sharded-collector -n db-monitoring

# 각 샤드가 수집하는 타겟 수 확인 (균등 분배 검증)
for i in 0 1 2 3; do
  echo "=== Shard $i ==="
  kubectl exec prometheus-sharded-$i -n db-monitoring -- \
    wget -qO- http://localhost:9090/api/v1/targets | jq '.data.activeTargets | length'
done
```

#### Shard Count Selection Guide / 샤드 수 결정 가이드

| DB Instance Count / DB 인스턴스 수 | Recommended Shards / 권장 샤드 수 | Targets per Shard / 샤드당 타겟 | Memory (per shard) / 메모리(샤드당) |
|--------------|------------|-----------|------------|
| 1~50         | 1 (sharding not needed) / 1 (샤딩 불필요) | All / 전체 | 2~4 GiB |
| 50~100       | 4          | ~25       | 2 GiB    |
| 100~200      | 8          | ~25       | 2 GiB    |
| 200+         | 16         | ~15       | 2 GiB    |

### Security: IAM Permission Separation / Security: IAM 권한 분리

In large environments, security boundaries also matter:

대규모 환경에서는 보안 경계도 중요합니다:

| Pod Type / Pod 유형 | ServiceAccount | IAM Permissions / IAM 권한 |
|---------|---------------|---------|
| Prometheus (collection) / Prometheus (수집) | `prometheus-server` | `aps:RemoteWrite`, `rds:Describe*`, `secretsmanager:GetSecretValue` |
| AI Agent (analysis/control) / AI Agent (분석/제어) | `bedrock-agent-harness` | `bedrock:InvokeModel`, `aps:QueryMetrics`, `pi:GetResourceMetrics`, `sns:Publish` |

Separation config: the agent ServiceAccount (IRSA) is created inline by `ai-agent/setup/deploy.sh` (no separate manifest file).

분리 설정: 에이전트 ServiceAccount(IRSA)는 `ai-agent/setup/deploy.sh`가 인라인으로 생성합니다(별도 매니페스트 파일 없음).

### Secret Management: CSI Driver / Secret 관리: CSI Driver

In environments that require password rotation, use the Secrets Store CSI Driver:

패스워드 로테이션이 필요한 환경에서는 Secrets Store CSI Driver를 활용하세요:

```bash
# config.yaml에서 CSI 모드 활성화
monitoring:
  secret_provider: "csi"

# deploy.sh 실행 시 자동으로 CSI Driver 설치
./deploy.sh
```

Detailed config: [`infrastructure/secrets-store-csi.yaml`](../infrastructure/secrets-store-csi.yaml)

상세 설정: [`infrastructure/secrets-store-csi.yaml`](../infrastructure/secrets-store-csi.yaml)
