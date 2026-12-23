# DB Auto-Discovery (자동 탐색)

## 개요

DB Auto-Discovery는 선택한 계정·리전·엔진을 주기적으로 탐색하고, 자격증명이 준비된 DB의
모니터링 Exporter를 배포합니다. DynamoDB는 테이블 목록을 발견하며, 지표는 기본 배포의
DynamoDB·CloudWatch 옵션으로 수집합니다.

**핵심 특징:**
- ⏰ **설정한 주기로 실행** (`config.yaml` 기본 5분, 원본 CronJob 예시 1시간)
- 🔍 **7가지 엔진 지원**: Aurora MySQL, Aurora PostgreSQL, RDS MySQL, RDS PostgreSQL, RDS SQL Server, ElastiCache Redis/Valkey, DynamoDB
- 🌐 **멀티 계정/멀티 리전** 지원 (AssumeRole 기반 크로스 계정)
- 🏷️ **태그 기반 제외** (`monitoring: disabled` 태그로 특정 DB 스킵)
- 🎛️ **엔진별 수집 on/off** (`ConfigMap db-discovery-config.enabled_engines`, 환경변수 `ENABLED_ENGINES`)
  — 예: `enabled_engines: "mysql"` 이면 이번 탐색 주기부터 PostgreSQL/SQL Server/Redis/DynamoDB 는 새로
  발견해도 Exporter 를 배포하지 않음. 비워두면(기본) 전체 활성 — 기존 동작과 동일(하위호환).
  Oracle 은 이 목록 대상이 아님(원래부터 auto-discovery 미지원, config.yaml/add-manual-target.sh 로만 등록).
  선택 해제한 엔진의 기존 Exporter는 유지하며, 해당 엔진의 발견·설정 갱신을 중지합니다.
- 기본 설치에 이미 등록된 동일 계정·리전·DB의 수집기는 재사용합니다.
  활성 엔진의 자동 수집기는 설정 적용 시 HA·등급·템플릿 변경을 반영합니다.
  HA를 끄면 수집기는 1개이며 PDB를 제거합니다.
- 계정 목록의 `excluded_identifiers`에 수집하지 않을 DB 식별자를 넣을 수 있습니다.
  이 제외 목록은 해당 계정에만 적용되며, 다른 계정의 동명 DB에는 영향을 주지 않습니다.
- 🧹 **고아 Exporter 자동 정리** (선택적)

---

## 작동 방식

```
┌──────────────────────────────────────────────────────────────────┐
│                    Auto-Discovery Flow (설정한 주기)              │
├──────────────────────────────────────────────────────────────────┤
│                                                                   │
│  1. CronJob 시작 (config.yaml 기본 5분)                            │
│         │                                                         │
│  2. 설정에서 계정/리전 목록 로드                                     │
│         │                                                         │
│  3. 각 계정에 대해:                                                │
│     ├── AssumeRole (크로스 계정인 경우)                             │
│     ├── 각 리전에 대해:                                            │
│     │   ├── discover_aurora_mysql()                                │
│     │   ├── discover_aurora_postgresql()                           │
│     │   ├── discover_rds_mysql()                                   │
│     │   ├── discover_rds_postgresql()                              │
│     │   ├── discover_rds_sqlserver()                               │
│     │   ├── discover_elasticache()                                 │
│     │   └── discover_dynamodb()                                    │
│     └── AssumeRole 해제                                           │
│         │                                                         │
│  4. 발견된 각 DB에 대해:                                            │
│     ├── 상태 확인 (available/active 인 경우만)                       │
│     ├── 제외 여부 확인 (태그/설정)                                   │
│     ├── 기본 설치 대상 재사용 / 자동 수집기 설정 변경 확인          │
│     └── 없으면 → deploy_exporter()                                │
│              ├── Secrets Manager에서 자격증명 조회                   │
│              ├── K8s Secret 생성                                   │
│              ├── 템플릿 선택 (엔진별)                                │
│              └── envsubst + kubectl apply                          │
│         │                                                         │
│  5. (선택) 고아 Exporter 정리                                      │
│         │                                                         │
│  6. 결과 요약 출력                                                  │
│                                                                   │
└──────────────────────────────────────────────────────────────────┘
```

---

## 설정 방법

### 1단계: 사전 준비

#### 1.1 모니터링 사용자 생성

각 데이터베이스에 읽기 전용 모니터링 사용자를 생성합니다:

**MySQL/Aurora MySQL:**
```sql
CREATE USER 'monitor'@'%' IDENTIFIED BY '<password>';
GRANT PROCESS, REPLICATION CLIENT, SELECT ON *.* TO 'monitor'@'%';
FLUSH PRIVILEGES;
```

**PostgreSQL/Aurora PostgreSQL:**
```sql
CREATE ROLE monitor WITH LOGIN PASSWORD '<password>';
GRANT pg_monitor TO monitor;
```

**SQL Server:**
```sql
CREATE LOGIN [monitor] WITH PASSWORD = '<password>';
GRANT VIEW SERVER STATE TO [monitor];
GRANT VIEW ANY DEFINITION TO [monitor];
```

#### 1.2 Secrets Manager에 자격증명 저장

규칙: `/db-monitoring/{db-identifier}/credentials`

```bash
# MySQL 예시
aws secretsmanager create-secret \
  --name "/db-monitoring/my-aurora-cluster/credentials" \
  --secret-string '{"username":"monitor","password":"<password>","endpoint":"my-cluster.cluster-xxxxx.ap-northeast-2.rds.amazonaws.com","port":"3306"}'

# PostgreSQL 예시
aws secretsmanager create-secret \
  --name "/db-monitoring/my-pg-cluster/credentials" \
  --secret-string '{"username":"monitor","password":"<password>","endpoint":"my-pg.cluster-xxxxx.ap-northeast-2.rds.amazonaws.com","port":"5432"}'

# Redis 예시 (AUTH 토큰이 있는 경우)
aws secretsmanager create-secret \
  --name "/db-monitoring/my-redis-cluster/credentials" \
  --secret-string '{"endpoint":"master.my-redis.xxxxx.apn2.cache.amazonaws.com","port":"6379","password":"<auth-token>","tls_enabled":"true"}'

# SQL Server 예시
aws secretsmanager create-secret \
  --name "/db-monitoring/my-sqlserver/credentials" \
  --secret-string '{"username":"monitor","password":"<password>","endpoint":"my-sqlserver.xxxxx.ap-northeast-2.rds.amazonaws.com","port":"1433"}'
```

> ⚠️ **DynamoDB는 자격증명 불필요** (CloudWatch API 사용, IAM 인증)

**비밀이 없는 DB.** 탐색은 계정·리전의 해당 엔진 DB를 모두 보지만, 위 이름의 비밀이 있는 DB만 수집합니다. 비밀이 없는 DB는
경고 한 줄을 남기고 건너뛰며 실행은 성공으로 끝납니다(권한 오류·잘못된 JSON처럼 비밀을 읽지 못한 경우는 그대로 오류입니다).
건너뛴 DB는 실행 로그 끝과 ConfigMap `db-discovery-status`(`waiting`: 엔진·식별자·계정·리전을 탭으로 구분한 줄, `checked_at`)에
남고, 설치 콘솔의 자동 디스커버리 카드가 그 목록을 보여 줍니다. 비밀을 만들면 다음 실행에서 수집을 시작합니다.

**자격증명이 바뀐 DB.** 수집기의 Pod는 시작할 때의 계정과 암호만 읽습니다. MySQL · PostgreSQL 수집기는 실행마다 저장된 값을
Secrets Manager의 비밀과 비교해, 다르면(암호를 바꿨거나 같은 이름으로 DB를 다시 만든 경우) 새 값으로 다시 배포하고 Pod를 다시 띄웁니다.
Pod가 어느 버전의 Secret으로 떴는지는 Deployment의 Pod 템플릿 주석 `discovery.db-monitoring/secret-version`에 적어 둡니다
(이 주석이 없는 예전 수집기는 처음 한 번 다시 배포됩니다). 비밀을 읽지 못하면 수집기는 그대로 둡니다.

**설치 콘솔에서 만드는 방법.** 콘솔의 **모니터링 계정 만들기** 는 DB 계정을 만들면서 `/db-monitoring/<DB 식별자>/credentials`
비밀(JSON `username`·`password`)도 함께 저장합니다. 따라서 새 DB는 그 화면에서 계정만 만들면 됩니다.

#### 1.3 네트워크 연결 확인

EKS 클러스터에서 각 DB 엔드포인트로의 네트워크 연결이 가능한지 확인합니다.
자세한 내용은 `../multi-account/network-guide.md`를 참조하세요.

---

### 2단계: IAM Role 설정

#### Hub 계정 (모니터링 플랫폼 계정)

```bash
# Hub 계정 IAM Role 배포 (CloudFormation)
aws cloudformation deploy \
  --stack-name db-monitoring-hub-role \
  --template-file ../multi-account/hub-role-cfn.yaml \
  --parameter-overrides \
    EKSClusterName=db-monitoring-eks \
    Namespace=observability \
    ServiceAccountName=db-discovery-sa \
  --capabilities CAPABILITY_NAMED_IAM
```

#### 대상(Spoke) 계정

각 대상 계정에 Target Role을 배포합니다:

```bash
# 개별 계정 배포
aws cloudformation create-stack \
  --stack-name db-monitoring-target-role \
  --template-body file://../multi-account/target-role-cfn.yaml \
  --parameters ParameterKey=HubAccountId,ParameterValue=111111111111 \
  --capabilities CAPABILITY_NAMED_IAM \
  --profile spoke-account

# 또는 StackSet으로 모든 계정에 일괄 배포
aws cloudformation create-stack-set \
  --stack-set-name db-monitoring-target-role \
  --template-body file://../multi-account/target-role-cfn.yaml \
  --parameters ParameterKey=HubAccountId,ParameterValue=111111111111 \
  --capabilities CAPABILITY_NAMED_IAM \
  --permission-model SERVICE_MANAGED \
  --auto-deployment Enabled=true,RetainStacksOnAccountRemoval=false
```

---

### 3단계: ConfigMap 설정

`discovery-configmap.yaml`을 편집하여 대상 계정과 리전을 설정합니다:

```yaml
accounts:
  - account_id: "111111111111"
    role_arn: ""  # Hub 계정은 비워둠
    regions: ["ap-northeast-2", "us-east-1"]
    description: "Hub Account"
  - account_id: "222222222222"
    role_arn: "arn:aws:iam::222222222222:role/DBMonitoringTargetRole"
    regions: ["ap-northeast-2"]
    description: "Production Account"
```

---

### 4단계: 배포

```bash
# RBAC (ServiceAccount, ClusterRole, ClusterRoleBinding)
kubectl apply -f discovery-rbac.yaml

# ConfigMap (설정 + 스크립트)
kubectl apply -f discovery-configmap.yaml

# Exporter 템플릿 ConfigMap 생성
kubectl create configmap db-discovery-templates \
  -n observability \
  --from-file=templates/ \
  --dry-run=client -o yaml | kubectl apply -f -

# 스크립트 ConfigMap 생성
kubectl create configmap db-discovery-script \
  -n observability \
  --from-file=discovery.sh \
  --dry-run=client -o yaml | kubectl apply -f -

# CronJob 배포
kubectl apply -f discovery-cronjob.yaml
```

---

## 운영 가이드

### 수동 실행 (즉시 탐색)

스케줄을 기다리지 않고 즉시 실행하려면:

```bash
# CronJob에서 즉시 Job 생성
kubectl create job --from=cronjob/db-discovery manual-discovery -n observability

# 실행 상태 확인
kubectl get jobs -n observability -l app=db-discovery

# 로그 확인
kubectl logs -l job-name=manual-discovery -n observability --follow
```

### 로그 확인

```bash
# 최근 CronJob 실행 로그
kubectl logs -l app=db-discovery -n observability --tail=200

# 특정 Job의 로그
kubectl logs job/db-discovery-xxxxx -n observability

# 실시간 모니터링
kubectl logs -f -l app=db-discovery -n observability
```

### 배포된 Exporter 확인

```bash
# Auto-Discovery로 관리되는 모든 Exporter 조회
kubectl get deployments -n observability -l managed-by=auto-discovery

# 특정 엔진별 조회
kubectl get deployments -n observability -l managed-by=auto-discovery,db-engine=aurora-mysql

# 특정 계정별 조회
kubectl get deployments -n observability -l managed-by=auto-discovery,account-id=222222222222

# 특정 리전별 조회
kubectl get deployments -n observability -l managed-by=auto-discovery,region=ap-northeast-2
```

---

## SQL Server: 모든 사용자 데이터베이스의 지표

SQL Server도 서버 하나에 데이터베이스가 여럿 있고, 인덱스 사용 · Query Store · 파일 크기 · 조각화 지표는 데이터베이스 안의
뷰에서 나옵니다. 수집기는 접근할 수 있는 사용자 데이터베이스(시스템 데이터베이스와 `rdsadmin` 제외, 이름 순으로 50개까지)를
돌며 이 지표를 모으고 `database_name` 라벨을 붙입니다(인덱스 사용, 미사용 인덱스, Query Store 상태 · 상위 CPU · 계획 회귀,
로그 사용률, 파일 크기, 조각화). 누락 인덱스 지표는 서버 전체에서 한 번에 읽습니다.

**모니터링 로그인이 그 데이터베이스에 들어갈 수 있어야 합니다.** RDS에서는 마스터 사용자가 `CONNECT ANY DATABASE`를 줄 수 없어서
(`Grantor does not have GRANT permission`), 데이터베이스마다 로그인을 사용자로 등록해야 합니다.

- 콘솔의 **모니터링 계정 만들기**(`scripts/create-monitoring-user.sh sqlserver …`)는 계정을 만들 때 있는 사용자 데이터베이스
  모두에 사용자를 등록하고 `VIEW DATABASE STATE`를 줍니다. 작업 로그에 "데이터베이스 등록: <이름>" 줄이 나옵니다.
- **나중에 만든 데이터베이스에는 자동으로 등록되지 않습니다**(RDS는 `model` 데이터베이스를 열 수 없습니다).
  콘솔의 **모니터링 계정 만들기** 를 같은 DB · 같은 계정 이름 · 같은 Secrets Manager 이름으로 다시 실행하면, 비밀이 이미 있으므로
  계정과 비밀은 그대로 두고 등록만 다시 합니다(작업 로그에 "데이터베이스 등록: <이름>"). 다시 배포하지 않아도 다음 수집부터 지표가 나옵니다.
  콘솔 없이 하려면 `ADMIN_PASSWORD=… bash scripts/create-monitoring-user.sh sqlserver -h <주소> -u <관리자> -m <모니터링 계정> --databases-only`
  를 실행합니다.
- 들어갈 수 없는 데이터베이스는 지표 `sqlserver_std_database_access_accessible{database_name="…"}`가 0입니다.
- 이 변경 전에 만든 모니터링 계정은 `master`만 볼 수 있습니다. 위의 다시 실행(또는 `--databases-only` 명령)을 한 번 하세요.

## SQL Server 수집 연결의 기본 DB 지정 (선택)

SQL Server 수집 계정은 기본적으로 로그인 기본 DB(보통 `master`)에 접속합니다. 위의 데이터베이스 단위 지표는 연결의 기본 DB와 무관하게
모든 사용자 데이터베이스에서 모으므로, 이 설정은 대부분 필요 없습니다. 그 밖의 쿼리가 특정 DB에서 실행되게 하려면 RDS SQL Server 인스턴스에 `monitoring:sqlserver-database` 태그를 붙입니다.
값은 영문·숫자·`_` `.` `-`만(첫 글자는 영문·숫자·`_`, 128자 이내) 허용하며, 형식이 틀리면 그 인스턴스는 배포하지 않고 오류로 남깁니다.
`VIEW SERVER STATE`에서 상속되는 `VIEW DATABASE STATE`는 로그인에 사용자 계정이 있는 DB에만 적용되고([Microsoft 서버 수준 역할 문서](https://learn.microsoft.com/sql/relational-databases/security/authentication-access/server-level-roles)), `create-monitoring-user.sh`는 master에만 사용자를 만듭니다. 그 DB에도 수집 계정 사용자를 만든 뒤(`USE [payments]; CREATE USER [monitor] FOR LOGIN [monitor];`) Query Store를 읽을 수 있는지 한 번 확인하세요. 인스턴스당 DSN이 하나라 DB 하나만 지정할 수 있습니다. 이미 만들어진 Exporter에는 자동 반영하지 않으니, 태그를 바꾼 뒤에는 해당 Deployment를 다시 만들어야 합니다.

```bash
aws rds add-tags-to-resource \
  --resource-name arn:aws:rds:ap-northeast-2:111111111111:db:my-sqlserver \
  --tags Key=monitoring:sqlserver-database,Value=payments
```

같은 규칙이 세 경로에 적용됩니다.

| 경로 | 설정 위치 | 형식이 틀리면 |
|---|---|---|
| 자동 탐색(`auto-discovery/discovery.sh`) | RDS 태그 `monitoring:sqlserver-database` | 그 인스턴스만 건너뛰고 오류 기록 |
| 정적 설치(`deploy.sh`) | `config.yaml`의 `databases.rds_sqlserver[].database` | 설정 검증(`validate_config`)에서 자원을 만들기 전에 중단 |
| Workshop 자동 탐색(`scripts/db-discovery.sh`) | 환경변수 `WORKSHOP_SQLSERVER_DATABASE`(모든 SQL Server 인스턴스에 같은 값) | 그 인스턴스만 건너뜀 |

설치 콘솔 화면에는 아직 이 항목의 입력 칸이 없습니다. 콘솔로 만든 `config.yaml`에 직접 추가하면 콘솔에서 다시 생성할 때 빠질 수 있습니다.

## 특정 DB 제외 방법

### 방법 1: AWS 태그 사용 (권장)

DB 인스턴스/클러스터에 `monitoring: disabled` 태그를 추가합니다:

```bash
# RDS/Aurora
aws rds add-tags-to-resource \
  --resource-name arn:aws:rds:ap-northeast-2:111111111111:cluster:my-test-cluster \
  --tags Key=monitoring,Value=disabled

# ElastiCache
aws elasticache add-tags-to-resource \
  --resource-name arn:aws:elasticache:ap-northeast-2:111111111111:replicationgroup:my-test-redis \
  --tags Key=monitoring,Value=disabled

# DynamoDB
aws dynamodb tag-resource \
  --resource-arn arn:aws:dynamodb:ap-northeast-2:111111111111:table/TestTable \
  --tags Key=monitoring,Value=disabled
```

### 방법 2: ConfigMap 제외 목록

`discovery-configmap.yaml`의 `excluded_identifiers`에 DB 식별자를 추가합니다:

```yaml
excluded_identifiers: |
  test-db-instance
  dev-temporary-cluster
  staging-redis-cache
```

---

## 고아 Exporter 정리

삭제된 DB에 대응하는 Exporter를 자동으로 정리하려면:

### 자동 정리 활성화

설치 콘솔로 적용하면 기본으로 켜집니다(카드의 **지워진 DB의 수집기 자동 정리** 로 끌 수 있습니다). `config.yaml`을 직접 쓰는
설치의 기본값은 `false` 그대로입니다. DB가 삭제된 것(NotFound)을 두 번 연속 확인했을 때만, 자동 탐색이 만든 수집기만 지웁니다.

ConfigMap에서 `auto_cleanup`을 `"true"`로 설정:

```yaml
auto_cleanup: "true"
```

### 수동 정리

```bash
# 고아 Exporter 목록 확인
kubectl get deployments -n observability -l managed-by=auto-discovery \
  -o custom-columns='NAME:.metadata.name,DB:.metadata.labels.db-instance,ENGINE:.metadata.labels.db-engine'

# 특정 Exporter 수동 삭제
kubectl delete deployment exporter-old-db -n observability
kubectl delete service exporter-old-db -n observability
kubectl delete secret exporter-old-db-secret -n observability
```

---

## 멀티 계정 설정 상세

멀티 계정 환경의 전체 설정 과정은 `../multi-account/` 디렉토리를 참조하세요:

| 파일 | 설명 |
|------|------|
| `config-multi-account.yaml` | 계정/리전 설정 예제 |
| `target-role-cfn.yaml` | Spoke 계정 IAM Role (CloudFormation) |
| `hub-role-cfn.yaml` | Hub 계정 IAM Role (CloudFormation) |
| `network-guide.md` | 네트워크 연결 시나리오별 가이드 |

---

## 파일 구조

```
auto-discovery/
├── README.md                              # 이 문서
├── discovery-cronjob.yaml                 # CronJob 매니페스트
├── discovery.sh                           # 메인 탐색 스크립트
├── discovery-configmap.yaml               # 설정 (계정/리전/제외 목록)
├── discovery-rbac.yaml                    # RBAC (ServiceAccount/Role/Binding)
├── iam-policy.json                        # IAM 정책 문서
└── templates/                             # 엔진별 Exporter 템플릿
    ├── mysql-exporter-template.yaml       # MySQL (Aurora/RDS)
    ├── postgresql-exporter-template.yaml  # PostgreSQL (Aurora/RDS)
    ├── sqlserver-exporter-template.yaml   # SQL Server (RDS)
    ├── redis-exporter-template.yaml       # Redis (ElastiCache)
    └── dynamodb-receiver-template.yaml    # DynamoDB (CloudWatch)
```

---

## 문제 해결 (Troubleshooting)

### CronJob이 실행되지 않음

```bash
# CronJob 상태 확인
kubectl get cronjob db-discovery -n observability

# 이벤트 확인
kubectl describe cronjob db-discovery -n observability
```

### AssumeRole 실패

```bash
# IRSA 설정 확인
kubectl describe serviceaccount db-discovery-sa -n observability

# Pod에서 AWS 자격증명 확인
kubectl run test --image=amazon/aws-cli --rm -it --restart=Never \
  --serviceaccount=db-discovery-sa -n observability -- \
  sts get-caller-identity
```

### Exporter 배포 후 메트릭 수집 안됨

1. Exporter Pod 상태 확인:
   ```bash
   kubectl get pods -l managed-by=auto-discovery -n observability
   kubectl logs -l db-instance=<identifier> -n observability
   ```

2. 네트워크 연결 확인:
   ```bash
   kubectl exec -it <pod-name> -n observability -- nc -zv <endpoint> <port>
   ```

3. Secret 값 확인:
   ```bash
   kubectl get secret <exporter-name>-secret -n observability -o jsonpath='{.data}' | base64 -d
   ```

---

## 주의사항

1. **자격증명 사전 등록 필수**: Auto-Discovery가 새 DB를 발견해도, Secrets Manager에 해당 DB의 모니터링 자격증명이 없으면 배포에 실패합니다.

2. **네트워크 사전 구성 필수**: Exporter가 배포되어도 네트워크 연결이 없으면 메트릭 수집이 불가합니다.
   기본 배포(`deploy.sh`)의 수집 검증은 **Auto-Discovery가 만든 수집기**(`managed-by=auto-discovery`)의 접속 실패를 배포 실패로
   세지 않고 `⚠️` 경고 줄로 남깁니다(어느 DB인지 적습니다). 다른 팀이 만든 DB 하나 때문에 재배포 전체가 실패하지 않게 하기
   위해서입니다. 콘솔에서는 그 작업의 실행 결과에 "경고"로 표시됩니다. `config.yaml`에 직접 등록한 DB의 수집기가 실패하면
   전과 같이 배포가 실패합니다.

3. **DynamoDB 예외**: DynamoDB는 자격증명과 네트워크 연결이 불필요합니다 (CloudWatch API 사용).

4. **리소스 사용량**: 각 Exporter는 100m CPU / 128Mi 메모리를 사용합니다. 대량의 DB가 있는 환경에서는 노드 리소스를 확인하세요.

5. **Prometheus 타겟 자동 등록**: `prometheus.io/scrape: "true"` 어노테이션으로 Prometheus가 자동으로 스크래핑 대상에 추가합니다.
