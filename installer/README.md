# AWS 데이터베이스 모니터링 설치기

**한국어** | [English](README_en.md)

이미 운영 중인 AWS 데이터베이스에 엔진 수준 모니터링을 붙이는 설치기입니다. `deploy.sh`가 EKS 위에 Prometheus·Exporter·경보·대시보드를 배포하고, `cleanup.sh`가 이 설치가 만든 것만 정리합니다. 샘플 DB나 부하 생성기는 만들지 않습니다.

이 디렉터리는 독립 저장소였던 트리를 `installer/`로 옮긴 것입니다([출처와 경계](INTEGRATION_SOURCE.md)). 이 문서의 명령과 경로는 모두 `installer/`를 기준으로 하므로, 저장소 루트에서 `cd installer` 한 뒤 실행합니다.

[설치 콘솔 (웹 UI)](console/README.md) · [CloudFront 설치 콘솔 빠른 시작](console/QUICK_START.md) · [단계별 워크샵 원본](workshop/installer/README.md) · [Application Signals 애드온](app-signals/README.md) · [자동 디스커버리](auto-discovery/README.md) · [수집기 적용 경계](custom-metrics/COLLECTOR_SYNC_NOTES_ko.md) · [수집 주기](docs/custom-metrics-3tier-interval-implementation_ko.md) · [문서 목차](docs/db-monitoring-document-index_ko.md)

---

> ## ⚠️ Sample Code Disclaimer
>
> This is **sample code**, provided for **non-production, educational/demonstration
> purposes only**. It is not intended for production use without further review,
> hardening, and testing. You are responsible for reviewing, securing, and adapting
> this code before any production use. Provided under the **MIT-0** license with no
> warranty. Always run `cleanup` after testing to avoid ongoing AWS charges.
>
> 본 코드는 **샘플 코드**로, **비프로덕션·교육/데모 목적**으로만 제공됩니다.
> 추가 검토·보안 강화·테스트 없이 프로덕션에 사용하도록 설계되지 않았습니다.
> 프로덕션 사용 전 반드시 직접 검토·보안 적용·수정하시기 바랍니다.
> **MIT-0** 라이선스로 무보증 제공됩니다. 테스트 후에는 비용 방지를 위해 반드시 정리(cleanup)를 실행하세요.

[![License: MIT-0](https://img.shields.io/badge/License-MIT--0-yellow.svg)](LICENSE)

---

## 설치하는 세 가지 방법

같은 `deploy.sh`·`cleanup.sh`를 세 경로로 실행할 수 있습니다.

| 방법 | 여는 곳 | 안내 |
|---|---|---|
| 통합 콘솔 | 통합 콘솔의 **설치 · 배포** 메뉴. AI 장애 대응·중앙 관리와 같은 로그인을 씁니다 | [워크샵 가이드](https://d31cbprld1nms3.cloudfront.net/)(화면을 보며 처음부터 따라 하기), [CloudFormation 하나로 통합 콘솔 설치하기](../unified-console/host/QUICK_CREATE_ko.md), [통합 콘솔 실행 안내](../unified-console/README_ko.md) |
| 단독 설치 콘솔 | 설치 화면만 있는 웹 콘솔. CloudFront 주소, SSM 포트 포워딩, 로컬 실행 중 하나로 엽니다 | [CloudFront 빠른 시작](console/QUICK_START.md), [설치 콘솔 README](console/README.md) |
| CLI | `config.yaml`을 직접 쓰고 `./deploy.sh`를 실행합니다 | 이 문서 |

콘솔은 마법사 입력으로 `config.yaml`을 만들어 `deploy.sh --config`에 넘깁니다. 화면 구성과 메뉴 이름은 [설치 콘솔 README](console/README.md)에 있습니다.

## 아키텍처

```
┌──────────────────────────────── EKS 클러스터 ────────────────────────────────┐
│ namespace: db-monitoring                                                     │
│                                                                              │
│  Prometheus ──(규칙)──▶ Alertmanager ──▶ SNS 토픽 ──▶ 이메일 구독            │
│      ▲    └─ PV(gp3)에 보관                                                  │
│      │                                   Grafana (ClusterIP, 대시보드 9개)   │
│      │ scrape                                                                │
│  ┌───┴──────────────────────────────────────────────────────────────────┐    │
│  │ DB마다 Exporter Deployment (기본 2개, 서로 다른 노드)                │    │
│  │  mysqld_exporter + sql_exporter   postgres_exporter                  │    │
│  │  mssql exporter + sql_exporter    oracle exporter    redis_exporter  │    │
│  └───┬──────────────────────────────────────────────────────────────────┘    │
│      │        YACE (CloudWatch 지표, 선택)     CronJob: 중앙 동기화          │
│      │                                         CronJob: 자동 디스커버리(선택)│
└──────┼───────────────────────────────────────────────────────────────────────┘
       ▼ DB 포트 (보안 그룹 규칙·VPC 피어링은 설치가 추가)
  Aurora / RDS MySQL · PostgreSQL · SQL Server · Oracle, ElastiCache
```

위 그림은 기본 백엔드(`backend.type: eks`)입니다. `managed`를 고르면 Prometheus가 Amazon Managed Service for Prometheus(AMP)로 remote_write 하고, 규칙·Alertmanager는 AMP에, 대시보드는 Amazon Managed Grafana(AMG)에 둡니다. 자세한 차이는 [지표 백엔드](#지표-백엔드)에 있습니다.

## 지원 엔진

| 엔진 | `config.yaml` 키 | 수집기 (이미지 버전) | 포트 |
|---|---|---|---|
| MySQL / Aurora MySQL | `databases.aurora_mysql` | mysqld_exporter v0.16.0 + sql_exporter 0.14.3 사이드카(커스텀 SQL) | 9104 / 9399 |
| PostgreSQL / Aurora PostgreSQL | `databases.aurora_postgresql` | postgres_exporter v0.16.0 | 9187 |
| SQL Server (RDS) | `databases.rds_sqlserver` | awaragi prometheus-mssql-exporter v1.3.0 + sql_exporter 0.14.3 사이드카 | 4000 / 9399 |
| Oracle (RDS) | `databases.rds_oracle` | Oracle observability-exporter 2.5.0 (`ORACLE_EXPORTER_IMAGE`로 변경) | 9161 |
| ElastiCache (Redis / Valkey) | `databases.elasticache_redis` | redis_exporter v1.62.0 | 9121 |
| DynamoDB | `databases.dynamodb` | YACE v0.55.0 (CloudWatch 지표) | 5000 |

- 설치 콘솔은 일반 RDS MySQL·PostgreSQL도 `aurora_mysql`·`aurora_postgresql` 키에 넣습니다. Aurora 클러스터는 writer 엔드포인트 한 줄로 등록합니다.
- DynamoDB에는 접속 정보가 없습니다. `monitoring.cloudwatch.mode`가 `off`가 아니어야 수집됩니다.
- 자동 디스커버리가 찾는 엔진은 mysql·postgresql·sqlserver·redis·dynamodb입니다. Oracle은 `config.yaml`에 직접 등록합니다.

## 사전 요구사항

`deploy.sh`는 시작할 때 다음을 확인하고, 없으면 배포를 시작하지 않습니다.

| 항목 | 확인 내용 |
|---|---|
| CLI | `aws`, `kubectl`, `eksctl`, `helm`, `python3`, `jq` |
| Python 모듈 | PyYAML (`python3 -c 'import yaml'`) |
| `yq` | 없으면 `~/.local/bin`에 내려받아 설치합니다(`wget` 필요). `cleanup.sh`는 자동 설치하지 않으므로 `yq`가 있어야 합니다 |
| AWS 자격 증명 | `aws sts get-caller-identity`가 성공해야 합니다 |
| IAM Identity Center | `backend.type: managed`(AMG)일 때만 필요합니다. `eks` 백엔드는 필요 없습니다 |

그 밖에 준비할 것:

- EKS를 둘 **기존 VPC**와 서로 다른 가용 영역의 프라이빗 서브넷 2개 이상. `deploy.sh`는 VPC를 만들지 않습니다. 서브넷에는 이미지와 Helm 차트를 받을 외부 경로가 필요합니다.
- DB마다 읽기 전용 **모니터링 계정**과, 그 암호를 담은 Secrets Manager 비밀. 비밀 값은 암호 문자열 그대로이거나 `password` 필드가 있는 JSON입니다.
- EKS 노드에서 DB 포트까지의 네트워크 경로. DB 보안 그룹 인바운드와 같은 계정 안의 VPC 피어링은 `network` 설정으로 설치가 추가할 수 있습니다.

## 빠른 시작 (CLI)

```bash
cd installer
cp config.example.yaml config.yaml
vi config.yaml                      # 계정·리전·VPC·서브넷·DB를 채웁니다

./deploy.sh --dry-run               # 도구·자격 증명·설정만 확인하고 끝냅니다
./deploy.sh                         # EKS 생성부터 수집 검증까지
```

| 옵션 | 동작 |
|---|---|
| `--dry-run` | 사전 요구사항 확인, 설정 로드·검증까지만 하고 종료합니다. EKS·IAM 같은 리소스를 만들지 않습니다(자격 증명 확인을 위한 STS 호출은 합니다) |
| `--skip-eks` | EKS를 만들지 않고 `eks.cluster_name`의 기존 클러스터를 씁니다. 그 클러스터가 없으면 중단합니다. 다시 배포할 때도 이 옵션을 씁니다 |
| `--config FILE` | `config.yaml` 대신 다른 설정 파일을 씁니다 |
| `--help` | 옵션 목록을 출력합니다 |

모니터링 계정은 `scripts/create-monitoring-user.sh`로 만들 수 있습니다(`mysql`·`postgresql`·`sqlserver`·`redis`). 관리자 암호는 환경 변수로 넘기고, 특수문자가 있으면 작은따옴표로 감쌉니다.

```bash
ADMIN_PASSWORD='<관리자 암호>' ./scripts/create-monitoring-user.sh mysql -h <DB 엔드포인트> -u admin
./scripts/create-monitoring-user.sh postgresql -h <DB 엔드포인트> --dry-run   # 실행할 SQL만 출력
```

이 스크립트는 계정만 만듭니다. 암호를 Secrets Manager에 넣는 일은 따로 해야 하며, 설치 콘솔의 **모니터링 계정 만들기** 화면은 두 가지를 함께 합니다.

배포가 끝나면 로그 마지막의 "수집 경로 검증" 결과를 확인합니다. `./scripts/check-status.sh [config.yaml]`은 EKS·Pod·Prometheus 타깃·AMP·최근 알림을 한 번에 보여 줍니다.

## config.yaml

`config.example.yaml`이 전체 키와 설명을 담고 있습니다. 자주 바꾸는 키는 다음과 같습니다.

| 키 | 기본값 | 뜻 |
|---|---|---|
| `project_name` | `my-db-monitoring` | IAM 역할·SNS 토픽 등 리소스 이름의 앞부분 |
| `aws_region`, `aws_account_id` | 없음 (필수) | 배포할 리전과 12자리 계정 ID |
| `eks.cluster_name` | `db-monitoring-eks` | 만들거나(`--skip-eks` 없이) 재사용할 클러스터 |
| `eks.version`, `eks.node_instance_type` | `1.32`, `m5.large` | 새 클러스터의 버전과 노드 타입 |
| `eks.node_count` / `node_min` / `node_max` | 3 / 2 / 5 | 관리형 노드 그룹 `monitoring-nodes`의 크기 |
| `eks.vpc_id`, `eks.subnet_ids` | 없음 (필수) | 기존 VPC와 프라이빗 서브넷 |
| `backend.type` | `eks` | `eks` 또는 `managed` |
| `backend.eks.retention` / `prometheus_storage` | `15d` / `100Gi` | EKS 백엔드의 보관 기간과 Prometheus PV 크기 |
| `backend.eks.grafana_storage` / `alertmanager_storage` | `10Gi` / `2Gi` | Grafana·Alertmanager PV 크기 |
| `backend.eks.amp_mirror.enabled` | `false` | EKS 백엔드의 지표를 AMP로도 보냅니다 |
| `monitoring.exporter_ha`, `monitoring.default_replicas` | `true`, 2 | DB마다 Exporter 2개를 서로 다른 노드에 둡니다 |
| `monitoring.default_grade` | `gold` | 커스텀 지표 범위. DB별 `grade`로 덮어씁니다 |
| `monitoring.cloudwatch.mode` | `off` | `off` / `exclusive` / `essential` / `full` |
| `monitoring.cloudwatch.scope` | `declared` | `declared` 또는 `account` |
| `monitoring.auto_discovery.enabled` | `false` | 자동 디스커버리 |
| `monitoring.daily_reporting.enabled` | `false` | 일일 변경 보고 수집기 |
| `alerting.enabled`, `alerting.email_endpoints` | `true`, `[]` | SNS 토픽과 이메일 구독 |
| `network.db_security_group_ids`, `network.create_vpc_peering`, `network.db_vpc_ids` | `[]`, `false`, `[]` | DB 접근 경로 |

DB 항목의 형식:

```yaml
databases:
  aurora_mysql:
    - name: "orders-mysql"                 # 대시보드·지표의 db_instance, 쿠버네티스 이름으로도 쓰입니다
      endpoint: "orders.cluster-xxxx.ap-northeast-2.rds.amazonaws.com"
      port: 3306
      username: "monitor"
      password_secret_arn: "arn:aws:secretsmanager:ap-northeast-2:111122223333:secret:orders-monitor"
      grade: "silver"                      # 선택. 없으면 monitoring.default_grade
  aurora_postgresql:
    - name: "billing-pg"
      endpoint: "billing.cluster-xxxx.ap-northeast-2.rds.amazonaws.com"
      port: 5432
      username: "monitor"
      password_secret_arn: "arn:aws:secretsmanager:ap-northeast-2:111122223333:secret:billing-monitor"
  rds_sqlserver:
    - name: "game-mssql"
      endpoint: "game.xxxx.ap-northeast-2.rds.amazonaws.com"
      port: 1433
      username: "monitor"
      password_secret_arn: "arn:aws:secretsmanager:ap-northeast-2:111122223333:secret:game-monitor"
      database: "payments"                 # 선택. 수집 연결의 기본 DB (비우면 로그인 기본 DB)
  rds_oracle:
    - name: "erp-oracle"
      endpoint: "erp.xxxx.ap-northeast-2.rds.amazonaws.com"
      port: 1521
      service_name: "ORCL"
      username: "monitor"
      password_secret_arn: "arn:aws:secretsmanager:ap-northeast-2:111122223333:secret:erp-monitor"
  elasticache_redis:
    - name: "session-cache"
      endpoint: "master.session.xxxx.apn2.cache.amazonaws.com"
      port: 6379
      tls_enabled: true
      auth_token_secret_arn: ""            # AUTH를 쓰지 않으면 비워 둡니다
  dynamodb:
    - table_name: "UserSessions"           # "*" 는 리전의 모든 테이블
```

암호를 이 파일에 직접 쓰지 않습니다. 설치 콘솔로 배포하면 콘솔이 이 파일을 다시 만들기 때문에, 콘솔 배포에서는 화면에서 값을 바꿉니다.

## 지표 백엔드

| | `eks` (기본) | `managed` |
|---|---|---|
| 저장 | EKS 안의 Prometheus, gp3 PV에 `backend.eks.retention`만큼 보관 | Prometheus가 AMP로 remote_write (SigV4) |
| 규칙·알림 | Prometheus 규칙 + EKS 안의 Alertmanager → SNS | AMP 규칙 네임스페이스 + AMP Alertmanager → SNS |
| 대시보드 | EKS 안의 Grafana (ClusterIP, 외부 노출 없음) | AMG |
| 필요한 것 | IAM Identity Center 없이 동작 | IAM Identity Center와 Grafana 관리자 그룹 |

- `backend.type` 키가 없는 설정 파일은 AMP 배포 흔적(`.generated/amp-workspace-id` 또는 `amp.existing_workspace_id`)이 있으면 `managed`로, 없으면 `eks`로 읽습니다.
- EKS 백엔드의 Grafana는 포트 포워딩으로 엽니다. 배포 로그가 `kubectl port-forward` 명령과 관리자 암호를 꺼내는 명령을 출력합니다. 콘솔 호스트를 쓰는 경우 PC에서 `console/host/open-grafana.sh <호스트 인스턴스 ID> [리전] [로컬 포트] --password`를 실행합니다(AWS CLI v2와 Session Manager 플러그인 필요).
- 대시보드는 `grafana/dashboards/` 6개와 `dashboards/` 3개입니다. `DASHBOARD_LANGUAGE=en`으로 배포하면 각 폴더의 `i18n/en.json`으로 패널 제목과 설명을 영어로 바꿔 설치합니다. 설치 콘솔은 배포를 시작한 화면의 언어를 씁니다.

### AI 장애 대응용 지표 미러 (`backend.eks.amp_mirror`)

통합 콘솔의 AI 장애 대응은 Prometheus 근거를 AMP에서 읽습니다. `eks` 백엔드에서 `amp_mirror.enabled: true`로 두면 EKS 안의 Prometheus가 같은 지표를 AMP 워크스페이스로도 보냅니다. 보관·Alertmanager·Grafana는 EKS 그대로이고, AMP에는 규칙과 Alertmanager 정의를 싣지 않습니다.

- `scope: database`(기본)는 `db_engine` 라벨이 있는 계열, 기록 규칙 결과(`dbha:*` 등), `aws_*` 계열, `ALERTS`만 보냅니다. `scope: all`은 노드·쿠버네티스 계열까지 보냅니다.
- 워크스페이스 별칭 기본값은 `<eks.cluster_name>-metrics`입니다. `existing_workspace_id`로 기존 워크스페이스를 지정할 수 있고, 지정한 워크스페이스는 정리할 때 지우지 않습니다.
- AMP 수집·저장·조회 요금이 추가됩니다.
- 워크스페이스에는 `MetricsMirrorOf=<EKS 이름>` 태그가 붙습니다. 통합 콘솔의 **AI 스택 배포** 화면은 이 태그로 워크스페이스를 고르고, 지표 라벨 방식을 "설치 마법사 수집기 (식별자 그대로)"로 맞춥니다.
- 설치 콘솔의 마법사는 새 설치에서 이 옵션을 켜 둡니다. CLI의 기본값은 꺼짐입니다.

## CloudWatch 지표 수집과 저장 범위

`monitoring.cloudwatch.mode`가 `off`(기본)이면 YACE를 배포하지 않습니다. `exclusive`는 Exporter가 줄 수 없는 CloudWatch 고유 지표만, `essential`은 엔진별 핵심 지표만, `full`은 전체를 수집합니다. CPU 사용률 경보처럼 CloudWatch 지표를 쓰는 규칙은 `off`에서 평가되지 않습니다.

`monitoring.cloudwatch.scope`는 수집한 계열 가운데 **저장할 범위**를 정합니다.

- `declared`(기본, 키가 없을 때도 같음): `config.yaml`에 선언한 RDS·ElastiCache 리소스와 이름을 지정한 DynamoDB 테이블의 계열만 저장합니다. 클러스터 엔드포인트는 배포 시점의 멤버 인스턴스를 포함합니다. 새 Aurora reader나 캐시 노드를 넣으려면 다시 배포합니다.
- `account`: 계정 전체 계열을 저장합니다.
- `declared`를 적용할 때 엔드포인트를 확인하려고 STS `GetCallerIdentity`와 RDS·ElastiCache Describe 조회를 합니다. Describe 권한 오류는 배포를 중단합니다. 설치가 이 조회 권한을 추가하지는 않습니다.
- 엔드포인트를 확인하지 못했거나 찾지 못한 대상(사용자 지정 CNAME, RDS Proxy 등)은 경고를 남기고 저장 대상에서 뺍니다.
- 자동 디스커버리를 켜면 RDS·ElastiCache 필터는 적용하지 않고, DynamoDB 테이블 선택은 유지합니다. `table_name: "*"`는 모든 테이블을 저장합니다.
- 이 필터는 저장 전 단계에서 걸러 내는 것이라, YACE가 계정 전체를 발견하고 조회하는 API 호출과 그 비용은 줄지 않습니다.

설치 콘솔 화면에는 scope 선택지가 없습니다. 콘솔은 저장된 초안에서 YAML을 다시 만들므로, 콘솔 배포에서 `account`를 쓰려면 콘솔 데이터 폴더의 `draft.json`에 `monitoring.cloudwatch_scope`를 `account`로 적습니다(`declared`·`account`만 받습니다). 만들어진 YAML만 고치면 다음 배포에서 덮어씁니다.

## 엔진별 수집 경로와 등급

커스텀 지표는 세 tier로 나뉘고, 등급이 포함할 tier를 정합니다.

| 등급 | 포함하는 tier |
|---|---|
| `gold` | realtime + standard + deep |
| `silver` | realtime + standard |
| `bronze` | realtime |
| `none` | tier 커스텀 없음. Exporter 기본 지표는 계속 수집합니다 |

| 엔진 | 커스텀 지표가 수집되는 경로 |
|---|---|
| MySQL | mysqld_exporter는 임의 SQL을 읽지 않으므로 같은 Pod의 sql_exporter가 수집합니다. 원본 `custom-metrics/mysql/{tier}.yaml`을 `scripts/convert-mysql-collectors.py`가 `custom-metrics/mysql/sql-exporter/{tier}.yaml`로 바꾸고, 배포는 이 생성물을 ConfigMap `mysql-collectors`에 싣습니다. 전용 Service는 `mysql-sqlexporter-<이름>:9399`입니다. `none` 등급도 realtime collector는 유지합니다 |
| PostgreSQL | `scripts/build-pg-queries.py`가 기본 쿼리 2개 파일(`custom-metrics/postgresql-custom-queries.yaml`, `postgresql-nonaws-custom-queries.yaml`)과 등급의 tier 파일을 한 파일로 합쳐 ConfigMap `postgresql-custom-queries-{gold,silver,bronze,none}`을 만듭니다. 합친 쿼리 수는 gold 62 · silver 46 · bronze 20 · none 18개입니다. `none`에도 기본 쿼리는 들어갑니다 |
| SQL Server | 기본 지표는 awaragi exporter(4000), 커스텀은 같은 Pod의 sql_exporter가 `custom-metrics/sqlserver/{tier}.yaml`로 수집합니다. 전용 Service는 `mssql-sqlexporter-<이름>:9399`입니다 |
| Oracle | `custom-metrics/oracle/official/{tier}.yaml`을 씁니다. `none` 등급은 커스텀 목록이 비어 있습니다 |
| Redis / Valkey | redis_exporter가 `custom-metrics/redis/redis-custom-metrics.lua` 스크립트(ConfigMap `redis-custom-lua`)를 실행해 `redis_script_values{key=...}`로 내보냅니다 |

- tier 실행 주기의 기본값은 realtime 10초, standard 60초, deep 3600초이고 `custom-metrics/monitoring-config.yaml`에서 바꿉니다. MySQL·SQL Server는 sql_exporter의 `min_interval`, Oracle은 `scrapeinterval`로 들어갑니다. PostgreSQL은 realtime을 매 scrape마다 실행하고 standard·deep은 60초·3600초를 캐시 시간으로 씁니다.
- `custom-metrics/` 아래의 `optional-*`, `*nonaws*`(위 PostgreSQL 기본 쿼리 파일 제외), `ondemand-sql/`, `*.sql` 파일은 기본 배포가 싣지 않습니다. 켜는 조건은 [확장 워크플로](custom-metrics/README-extension-workflow.md)와 각 파일의 주석에 있습니다.
- Exporter 내장 수집기 가운데 부하가 큰 것은 꺼 두고 환경 변수로만 켭니다([환경 변수](#환경-변수)).

## 애드온

기본 배포 위에 골라서 켜는 기능입니다. 콘솔에서는 애드온마다 화면이 하나씩 있고, CLI에서는 아래 설정이나 스크립트를 씁니다.

| 애드온 | CLI에서 켜는 방법 | 하는 일 |
|---|---|---|
| 커스텀 메트릭 등급 | `monitoring.default_grade`, DB별 `grade` → 다시 배포 | 위 표의 등급을 DB마다 적용합니다 |
| 중앙 동기화 | 기본 배포에 포함. `CENTRAL_SYNC_ENABLED=false`로 뺍니다 | CronJob `custom-metrics-propagate`가 10분마다 엔진별 공통 설정을 Exporter에 반영합니다. `scripts/central-sync.sh status`·`sync-now`·`publish` 등으로 다룹니다 |
| 네트워크 연결 | `network.*` → 다시 배포 | DB 보안 그룹에 EKS 인바운드 규칙을 추가하고, 같은 계정의 다른 VPC와는 피어링·경로를 만듭니다. 추가한 규칙·경로·피어링 ID를 `.generated/`에 기록해 정리 때 그것만 지웁니다 |
| 자동 디스커버리 | `monitoring.auto_discovery.{enabled,image,...}` → 다시 배포 | CronJob `db-discovery`가 AWS API로 DB를 찾아 Exporter를 붙입니다. Secrets Manager에 `/db-monitoring/<DB 식별자>/credentials` 비밀(JSON `username`·`password`)이 있는 DB만 수집합니다. `image`는 `registry/repo@sha256:<64자리>` 형식이어야 하고, `deploy.sh`가 이미지를 빌드하지는 않습니다. 기본 주기는 `*/5 * * * *`입니다 |
| 멀티 어카운트 | `monitoring.auto_discovery.accounts` | 자동 디스커버리가 다른 계정의 읽기 전용 역할을 맡아 그 계정·리전의 DB를 찾습니다. 대상 계정에는 `multi-account/target-role-cfn.yaml`로 역할을 만듭니다. ExternalId 기본값은 `db-monitoring-<대상 계정 ID>`입니다. 네트워크 경로는 [별도 안내](multi-account/network-guide.md)를 봅니다 |
| 일일 변경 보고 수집기 | `monitoring.daily_reporting.{enabled,image}` → 다시 배포 | DB 파라미터·스키마 변경을 하루 한 번 비교해 SNS로 보고합니다. 저장소 루트 `ai-agent/`가 함께 있는 통합 릴리스에서만 켤 수 있습니다. 절차는 [설치 콘솔 README](console/README.md)의 "일일 변경 보고 수집기" 절에 있습니다 |
| Application Signals | `./app-signals/deploy-app-signals.sh [--dry-run] [클러스터 ...]` | 앱 클러스터에 CloudWatch Observability add-on을 설치합니다. `deploy.sh`·`cleanup.sh`는 이 모듈을 부르지 않으며 `./app-signals/cleanup-app-signals.sh`로 따로 지웁니다 |
| AI 에이전트 (이전 방식) | `ai-agent/setup/deploy.sh` | 미리 준비한 AgentCore Runtime ARN에 알림 처리 Lambda를 연결합니다. 통합 콘솔의 AI 스택과는 별개이며, 통합 콘솔 메뉴에는 나오지 않습니다 |

## 배포가 하는 일

`deploy.sh`는 다음 순서로 진행하고, 단계마다 `[STEP]` 로그를 남깁니다.

1. **준비**: 도구·자격 증명 확인, 설정 로드와 검증. `--dry-run`은 여기서 끝납니다.
2. **인프라**: `eksctl`로 EKS 클러스터를 만듭니다(관리형 노드 그룹 `monitoring-nodes`, OIDC, vpc-cni·coredns·kube-proxy·aws-ebs-csi-driver 애드온). `--skip-eks`면 건너뜁니다. 이어서 네임스페이스 `db-monitoring`, 백엔드에 따라 AMP·AMG 또는 지표 미러 워크스페이스, IRSA 역할을 만듭니다.
3. **Prometheus**: Helm 릴리스 `prometheus`(prometheus-community/prometheus 차트).
4. **Exporter**: 설정에 있는 엔진만 MySQL → PostgreSQL → SQL Server → Oracle → Redis → CloudWatch 순서로 배포합니다.
5. **연결**: 네트워크 규칙, scrape 설정, 중앙 동기화, 기록 규칙. 그 뒤 자동 디스커버리(꺼져 있으면 이 설치가 만든 CronJob을 일시 중지).
6. **알림과 대시보드**: SNS 토픽과 이메일 구독, 경보 규칙, 일일 변경 보고 수집기(꺼져 있으면 복제본 0개), Grafana 또는 AMG 대시보드.
7. **수집 경로 검증**과 결과 요약.

### 수집 경로 검증

리소스를 만든 것과 지표가 들어오는 것은 다르므로, 배포 마지막에 실제 수집을 확인합니다.

- 수집기 Deployment를 모두 다시 시작하고 준비될 때까지 기다립니다. 준비되지 않으면 해당 컨테이너의 마지막 오류 줄과 추정 원인(접속 한도, 인증 실패, 네트워크)을 결과에 붙입니다.
- Prometheus의 현재 scrape 타깃과 DB 연결 상태를 확인합니다.
- Exporter Pod마다 `mysql_up`·`pg_up`·`mssql_up`·`oracledb_up`·`redis_up`이 1이고 최근 5분 안에 갱신됐는지 봅니다.
- 엔진별 대표 지표가 있고 최근 5분 안에 갱신됐는지 봅니다. 커스텀 지표가 없는 것은 경고로만 남깁니다.
- `managed` 백엔드와 지표 미러는 remote_write 실패가 없어야 합니다. `managed`는 AMP와 AMG 데이터 소스에서 최신 지표가 조회되는지도 확인합니다.

필수 항목이 하나라도 실패하면 스크립트는 종료 코드 1로 끝나고 "리소스는 배포했지만 수집 검증에 실패했습니다"를 출력합니다. 자동 디스커버리가 붙인 수집기가 DB에 닿지 못한 경우는 `⚠️` 경고로만 남기고 실패로 세지 않습니다.

### 배포가 남기는 파일

- `deploy-<날짜-시각>.log`, `cleanup-<날짜-시각>.log`: 실행 로그.
- `.generated/`: 만든 리소스의 ID와 소유 기록(AMP·AMG 워크스페이스, SNS 토픽, 추가한 보안 그룹 규칙·경로·피어링, 배포 식별자 `deploy-fingerprint` 등). `cleanup.sh`가 이 기록으로 지울 대상을 정하므로 지우지 않습니다.

## 정리

```bash
./cleanup.sh --dry-run        # 지울 대상만 보여 줍니다
./cleanup.sh                  # 단계마다 확인을 받으며 지웁니다
```

| 옵션 | 동작 |
|---|---|
| `--dry-run` | 실행할 삭제 명령을 로그로만 남깁니다 |
| `--keep-data` | AMP 워크스페이스를 남깁니다 |
| `--force`, `-f` | 확인 질문을 모두 건너뜁니다. 같은 이름의 EKS 클러스터도 묻지 않고 지우므로, 이 설치가 만들지 않은 클러스터에 설치했다면 쓰지 않습니다 |
| `--delete-reused` | `existing_workspace_id`로 지정해 재사용한 AMP·AMG도 지웁니다 |
| `--skip-fingerprint-check` | `.generated/deploy-fingerprint`가 없어도 계속합니다 |
| `--config FILE` | 다른 설정 파일을 씁니다 |

- 순서는 배포의 역순입니다: 이전 방식 AI 에이전트(이 설치의 소유 기록이 있을 때만) → 알림 → Exporter → 일일 변경 보고 수집기 → Prometheus·Grafana·PVC·네임스페이스 → 네트워크 → IAM 역할과 이미지 저장소 → AMG → AMP → EKS → `.generated/`.
- 설정의 계정·리전·프로젝트·클러스터가 `deploy-fingerprint`와 다르면 중단합니다. 다른 배포의 리소스를 지우지 않기 위해서입니다.
- 보안 그룹 규칙·경로·피어링은 기록된 ID만 지웁니다. 배포 전부터 있던 규칙은 남습니다.
- 앞 단계의 삭제 명령이 하나라도 실패하면 EKS와 배포 기록을 남기고 종료 코드 1로 끝납니다. 원인을 고친 뒤 다시 실행합니다.
- 일일 변경 보고의 S3 버킷·KMS 키·보고 토픽은 지우지 않고 직접 지우는 명령을 안내합니다. 상태 PVC(`app=ai-daily-reporting`)가 남아 있으면 정리 전체를 멈춥니다.
- 업무용 DB와 Application Signals는 지우지 않습니다.

## 환경 변수

| 변수 | 기본값 | 뜻 |
|---|---|---|
| `PG_ENABLE_WAL_RECEIVER` | `false` | postgres_exporter의 `stat_wal_receiver` 수집기 |
| `MYSQL_ENABLE_EVENTS_STATEMENTS` | `false` | mysqld_exporter의 statement digest 수집기(상위 20개, 최근 1시간, SQL 문구 제외로 제한) |
| `MYSQL_ENABLE_TABLE_LOCKS` | `false` | mysqld_exporter의 table lock 수집기 |
| `ORACLE_EXPORTER_IMAGE` | Oracle observability-exporter 2.5.0 | Oracle 수집기 이미지 |
| `PROMETHEUS_CHART_VERSION` | `25.27.0` | Prometheus Helm 차트 버전 |
| `GRAFANA_CHART_VERSION` | `10.5.15` | Grafana Helm 차트 버전 (EKS 백엔드) |
| `DASHBOARD_LANGUAGE` | 한국어 | `en`이면 영어 대시보드 |
| `CENTRAL_SYNC_ENABLED` | `true` | `false`면 중앙 동기화를 설치하지 않습니다 |

앞의 세 변수는 `true`·`false`만 받고, 다른 값이면 배포를 중단합니다.

## 디렉터리 구조

| 경로 | 내용 |
|---|---|
| `deploy.sh`, `cleanup.sh`, `config.example.yaml` | 배포·정리 스크립트와 설정 템플릿 |
| `console/` | 설치 콘솔: 서버(`server.py`, `lib/`), 화면(`web/`), 호스트 템플릿과 릴리스 도구(`host/`), 테스트(`tests/`) |
| `scripts/` | 배포가 부르는 도우미(CloudWatch 범위, PostgreSQL 쿼리 병합, 네트워크 구성, 수집 검증 등)와 운영 스크립트(`create-monitoring-user.sh`, `central-sync.sh`, `check-status.sh`) |
| `custom-metrics/` | 엔진별 tier 쿼리와 생성물, 중앙 동기화 CronJob |
| `prometheus/` | 기록 규칙(HA 정규 계열 포함) |
| `alerting/alert-rules/` | 엔진별 경보 규칙 |
| `grafana/dashboards/`, `dashboards/` | Grafana 대시보드 JSON과 영어 사전(`i18n/en.json`) |
| `auto-discovery/` | 발견 스크립트, CronJob·RBAC 매니페스트, Exporter 템플릿, 발견 이미지 Dockerfile |
| `multi-account/` | 대상 계정 역할 템플릿과 네트워크 안내 |
| `app-signals/` | Application Signals 애드온 스크립트와 대시보드·SLO 예시 |
| `ai-agent/` | 이전 방식의 AI 에이전트. 통합 콘솔의 AI 스택은 저장소 루트 `../ai-agent/`를 씁니다 |
| `infrastructure/`, `network/`, `exporters/` | 수동 구성용 참고 템플릿과 매니페스트. `deploy.sh`는 이 파일들을 부르지 않고 같은 리소스를 직접 만듭니다 |
| `workshop/installer/` | 단독 설치 콘솔 워크샵의 원본과 캡처 |
| `docs/` | 엔진별 수집 설명과 가이드 |

## 비용이 생기는 구성 요소

금액은 리전과 사용량에 따라 달라지므로 적지 않습니다. 요금이 붙는 항목은 다음과 같습니다.

- EKS 클러스터와 노드 그룹 인스턴스(`eks.node_count`대), 노드마다 gp3 50GiB 볼륨.
- `eks` 백엔드: Prometheus·Grafana·Alertmanager의 gp3 PV. 지표 미러를 켜면 AMP 요금이 더해집니다.
- `managed` 백엔드: AMP와 AMG.
- `monitoring.cloudwatch.mode`가 `off`가 아니면 YACE의 CloudWatch API 호출.
- SNS 알림, Secrets Manager 비밀, 서브넷의 NAT 등 기존 네트워크 요금.
- 애드온이 만드는 것: 자동 디스커버리·일일 보고의 ECR 저장소, 일일 보고의 S3·KMS·SNS, Application Signals.

콘솔의 노드 타입 목록은 x86_64만 보여 줍니다. Exporter 이미지가 amd64 기준이기 때문입니다.

## FAQ

### CloudWatch와 무엇이 다른가요?

CloudWatch 서비스 지표는 인스턴스 수준 관측을 줍니다. 이 설치기는 Exporter와 커스텀 SQL로 엔진 내부 지표를 수집하고, CloudWatch 지표는 `monitoring.cloudwatch.mode`로 필요한 만큼만 함께 가져옵니다. 권장값 `exclusive`는 Exporter가 줄 수 없는 지표만 가져옵니다.

### 기존 DB 성능에 영향이 있나요?

부하는 켠 수집기, 조회 범위, 주기에 따라 달라집니다. 등급을 낮추면 실행하는 쿼리가 줄어듭니다. 부하가 큰 내장 수집기와 opt-in 쿼리는 기본으로 꺼져 있습니다. 이 문서는 실제 부하 측정값을 담고 있지 않습니다.

### 여러 리전·계정을 한 번에 볼 수 있나요?

기본 배포의 설정은 리전 하나(`aws_region`)입니다. 자동 디스커버리는 `accounts[].regions`에 적은 리전을 계정마다 차례로 조회하므로, 다른 리전·계정의 DB는 자동 디스커버리와 멀티 어카운트로 붙입니다. 그 DB까지의 네트워크 경로는 따로 준비해야 합니다.

### 커스텀 쿼리를 추가하려면?

[확장 워크플로](custom-metrics/README-extension-workflow.md)의 엔진별 원본·변환 경로를 따릅니다. scrape 대상만 추가해서는 SQL이 실행되지 않습니다.

## 알려진 제약

- 설정을 미리 확인할 때는 `./deploy.sh --dry-run`을 씁니다. `scripts/validate-config.sh`는 DB 항목에서 `secret_arn` 키를 찾기 때문에, 이 문서의 형식(`password_secret_arn`)으로 쓴 설정을 실패로 보고합니다.
- `monitoring.shard_count`가 1이 아니어도 Prometheus는 하나로 배포되고, `monitoring.secret_provider: csi`도 Kubernetes Secret으로 배포됩니다. 둘 다 경고만 출력합니다.
- 알림 설정 가운데 `deploy.sh`가 쓰는 것은 `enabled`, `sns_topic_name`, `email_endpoints`, `thresholds`입니다. `slack_webhook_url`은 자동으로 연결하지 않고 경고를 출력합니다.
- Exporter HA는 같은 DB의 Exporter 2개를 반드시 서로 다른 노드에 둡니다. 노드가 1대면 두 번째 Exporter가 Pending으로 남습니다.
- 일일 변경 보고 수집기는 네임스페이스 `db-monitoring`과 통합 릴리스에서만 켤 수 있습니다.

## 테스트

설치 콘솔의 테스트는 `console/tests/`에, 화면 테스트는 `console/web/tests/`에 있습니다. 실행 방법은 [설치 콘솔 README](console/README.md)의 "테스트" 절을 봅니다. 수집 정의와 배선을 검사하는 테스트는 `scripts/tests/`에 있습니다.

## License

MIT-0 (MIT No Attribution). 자유롭게 사용·수정·배포할 수 있습니다. [LICENSE](LICENSE)
