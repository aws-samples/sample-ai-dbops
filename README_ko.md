# AWS AI DBOps Samples — 통합 DB 운영 콘솔

[English](README.md) | **한국어**

> ## ⚠️ Non-Production Sample Code — NOT FOR PRODUCTION USE
>
> This is **sample code**, provided for **non-production, educational/demonstration
> purposes only**. It is not intended for production use without further review,
> hardening, and testing. You are responsible for reviewing, securing, and adapting
> this code before any production use. Provided under the **MIT-0** license with no
> warranty. Always run cleanup after testing to avoid ongoing AWS charges.
>
> 본 코드는 **샘플 코드**로, **비프로덕션·교육/데모 목적**으로만 제공됩니다.
> 추가 검토·보안 강화·테스트 없이 프로덕션에 사용하도록 설계되지 않았습니다.
> 프로덕션 사용 전 반드시 직접 검토·보안 적용·수정하시기 바랍니다.
> **MIT-0** 라이선스로 무보증 제공됩니다. 테스트 후에는 비용 방지를 위해 반드시 정리(cleanup)를 실행하세요.

이미 운영 중인 AWS 데이터베이스에 모니터링을 설치하고, AI 장애 조사와 중앙 관리를 한 화면에서 쓰는 샘플 코드입니다.
**이 저장소는 샘플 DB·샘플 인프라를 만들지 않습니다.** 모니터링 대상은 사용자가 가진 기존 DB입니다.

![통합 콘솔의 첫 화면](unified-console/workshop/assets/01-home-1.png)

## 시작하기

처음이라면 [워크샵 가이드](https://d31cbprld1nms3.cloudfront.net/)를 처음부터 따라 하는 것이 가장 빠릅니다. 콘솔 스택 만들기부터 모니터링 설치, AI 조사, 중앙 관리, 정리까지 실제 화면과 함께 아홉 장으로 안내합니다(영어판 포함, 기다리는 시간만 2시간 반쯤).

| 상황 | 따라갈 문서 |
|---|---|
| 처음부터 끝까지 화면을 보며 따라 한다 | [워크샵 가이드](https://d31cbprld1nms3.cloudfront.net/) (소스: [`unified-console/workshop/`](unified-console/workshop/README.md)) |
| 처음 쓰는 AWS 계정에 콘솔부터 올린다 | [CloudFormation 하나로 통합 콘솔 설치하기](unified-console/host/QUICK_CREATE_ko.md) |
| 모니터링 인프라와 AI 스택이 이미 있다 | [기존 인프라에 통합 콘솔 배포하기](unified-console/host/DEPLOYMENT_ko.md) |
| 내 PC에서 세 기능을 함께 연다 | [통합 콘솔 실행 안내](unified-console/README_ko.md) |
| 설치기만 쓴다 (웹 콘솔 또는 CLI) | [설치기 안내](installer/README.md), [설치 콘솔 빠른 시작](installer/console/QUICK_START.md) |

## 구조

콘솔 스택 하나가 로그인(Cognito), HTTPS 주소(CloudFront), 콘솔 호스트(EC2)를 만듭니다. 모니터링과 AI 스택은 그 뒤에 콘솔 화면에서 배포합니다.

```mermaid
flowchart LR
  user([운영자 브라우저])

  subgraph console["콘솔 스택 (CloudFormation 하나)"]
    cf["CloudFront<br/>접속 허용 IP 확인"]
    cognito["Cognito<br/>로그인 · 권한 그룹"]
    origin["API Gateway → NLB"]
    subgraph host["콘솔 호스트 (EC2, 프라이빗 서브넷) — unified-console/run.py"]
      ai["AI 콘솔 서버<br/>로그인 확인 · 화면 · 요청 전달"]
      inst["설치 · 배포 모듈<br/>installer/console"]
      central["중앙 관리 모듈<br/>central-console"]
      trigger["임계치 트리거<br/>ai-agent/trigger"]
    end
  end

  subgraph monitoring["설치 · 배포가 만드는 것"]
    eks["EKS<br/>Prometheus · Exporter · Grafana · 경보"]
    amp[("Amazon Managed Service<br/>for Prometheus<br/>AI용 지표 미러")]
  end

  subgraph aistack["AI 스택 배포가 만드는 것"]
    workflow["조사 워크플로<br/>Step Functions"]
    harness["AgentCore Harness · Gateway<br/>진단 도구"]
    executor["조치 실행기<br/>승인된 조치만"]
  end

  db[("기존 DB<br/>Aurora · RDS · ElastiCache")]

  user --> cf --> origin --> ai
  user -. 로그인 .-> cognito
  ai --> inst
  ai --> central
  inst -- "deploy.sh" --> eks
  central -- "운영 반영" --> eks
  eks -- "지표 수집" --> db
  eks -- "remote write" --> amp
  ai -- "조사 요청 · 조치 승인" --> workflow
  trigger -- "임계치 초과" --> workflow
  workflow --> harness
  workflow --> executor
  harness -- "진단" --> db
  harness -. "지표 조회" .-> amp
  executor -- "조치" --> db
```

- 브라우저 요청은 AI 콘솔 서버가 받아 로그인과 권한을 확인한 뒤, 설치 · 배포와 중앙 관리 요청을 같은 호스트의 두 모듈(로컬 포트)로 넘깁니다. 세 모듈을 함께 띄우는 진입점이 `unified-console/run.py`입니다.
- 콘솔 호스트는 프라이빗 서브넷에 있고 공인 IP가 없습니다. 접속은 CloudFront 주소로만 하며, 스택의 `AllowedCidrs`에 적은 주소에서만 열립니다.

## 콘솔의 세 기능

| 메뉴 | 코드 | 하는 일 |
|---|---|---|
| 설치 · 배포 | `installer/` | 기본 배포 마법사가 기존 DB를 골라 EKS · Prometheus · Exporter · Grafana · 경보를 배포합니다(`installer/deploy.sh`). 모니터링 계정 만들기, 애드온 일곱 가지(커스텀 메트릭 등급, 중앙 동기화, 네트워크 연결, 자동 디스커버리, 일일 변경 보고 수집기, 멀티 어카운트, Application Signals), 앱 등록, 작업 기록, 리소스 정리(`installer/cleanup.sh`)도 여기서 합니다 |
| AI 장애 대응 | `ai-agent/` | AI 스택 배포 화면이 스택 여섯 개를 차례로 올립니다(`ai-deployer` → `bootstrap` → `gateway` → `harness` → `executor` → `workflow`. 서비스 조사를 켜면 `workflow` 앞에 `appsignals-mcp`가 더해져 일곱 개). 그 뒤 DB 조사와 조치 승인, 대상 DB 상태, 애플리케이션(Application Signals) 조회와 서비스 조사를 합니다 |
| 중앙 관리 | `central-console/` | 수집 주기, 수집 스크립트, 일일 설정, SNS 알림, 액션별 정책, 감시 대상, AI 분석 임계치를 변경안 → 승인 → 저장 순서로 관리하고, 관리 상태와 구성 변경 · 감사 기록을 보여 줍니다 |

화면은 한국어와 영어로 볼 수 있습니다. 상단 메뉴에서 언어를 고르면 브라우저에 저장되고, 처음에는 한국어로 열립니다. 영어를 고르면 메뉴와 안내뿐 아니라 작업 로그, AI 조사 결과, 그 화면에서 시작한 배포가 설치하는 Grafana 대시보드도 영어로 나옵니다.

### 지원하는 DB 엔진

| 엔진 | 모니터링 | AI 조사 | 승인된 조치 실행 |
|---|---|---|---|
| Aurora MySQL · RDS MySQL | ✅ | ✅ | ✅ |
| Aurora PostgreSQL · RDS PostgreSQL | ✅ | ✅ | ✅ (PostgreSQL 17 이상) |
| RDS SQL Server | ✅ | ✅ (AWS 지표 · 로그 · Performance Insights) | — |
| ElastiCache (Valkey · Redis) | ✅ | ✅ (AWS 지표 · 로그) | — |
| RDS Oracle | ✅ | — | — |
| DynamoDB | ✅ (CloudWatch 지표) | — | — |

AI는 이 콘솔과 같은 계정 · 리전의 DB만 조사합니다. 조치는 AI 스택을 배포할 때 조치 계정을 만든 DB(읽기 전용 복제본 제외)에서만 실행하고, 실행 전에 사람이 승인합니다.

## 세 모듈이 만나는 지점

- **중앙 관리의 대상은 마법사가 배포한 설치입니다.** 호스트는 `installer/`의 배포 소스와 루트의 도구(`scripts/`, `central-console/`, `ai-agent/`)로 관리 작업공간을 조립하고, 마법사의 설치 기록에 연결합니다. 수집 주기와 수집 스크립트 배치는 저장한 뒤 운영 반영으로 클러스터에 게시합니다. 콘솔에서 운영 반영을 실행하는 기능은 기본으로 꺼져 있습니다. 스택 파라미터 `CentralOptionsJson`을 `["--enable-live-writes"]`로 두면 켜지고, 꺼져 있을 때는 화면이 호스트에서 실행할 명령을 보여 줍니다. 자세한 내용은 [중앙 관리 연결](unified-console/host/CENTRAL_BINDING_ko.md)에 있습니다.
- **AI의 조사 대상은 이 콘솔이 모니터링하는 DB입니다.** 설치 마법사에 등록한 DB와 자동 디스커버리로 수집기가 붙은 DB를 조사하고, 모니터링 대상이 바뀌면 AI 스택을 다시 배포하지 않아도 따라갑니다(최대 200개). 다른 계정이나 리전의 DB, Oracle, DynamoDB, Aurora가 아닌 다중 AZ DB 클러스터는 모니터링하고 있어도 조사하지 않습니다. 조치 계정은 MySQL과 PostgreSQL에서 엔진마다 DB 하나에 만들고, 그 밖에 모두 합쳐 4개까지 DB를 더할 수 있습니다(배포한 뒤에도 더하거나 뺄 수 있습니다). 모니터링을 이 콘솔로 설치하지 않은 환경은 이름의 접두사로 조사 대상을 정합니다([AI 스택 배포 안내](ai-agent/AI_STACK_DEPLOYER_ko.md)).
- **AI는 지표를 Amazon Managed Service for Prometheus에서 읽습니다.** 마법사의 "EKS 안에서" 백엔드는 "AI 장애 대응용 지표 미러"로 같은 DB 지표를 AMP 워크스페이스로도 보냅니다(새 설치에서는 켜져 있습니다).
- **AI 분석 임계치**(중앙 관리 메뉴)는 호스트에서 도는 트리거(`ai-agent/trigger`)가 읽고, 임계치를 넘으면 AI 스택의 조사 워크플로를 시작합니다.
- **일일 변경 보고 수집기는 설치 · 배포가 올리고 중앙 관리가 설정합니다.** 설치 콘솔 애드온(또는 `config.yaml`의 `monitoring.daily_reporting`)으로 켜면 `deploy.sh`가 수집기(`ai-agent/daily/`, Deployment `ai-daily-reporting`)와 보고용 S3·KMS·SNS·IRSA 역할을 배포하고, 바인딩 파일 `installer/.generated/daily-reporting-binding.json`을 남깁니다. 중앙 관리는 이 파일로 저장소·토픽·Secret 범위를 확인하고 보고 대상 DB·수신자·시각을 정합니다. 설치 절차는 [설치 콘솔 README](installer/console/README.md)의 "일일 변경 보고 수집기" 절에 있습니다.

## 로그인과 권한

콘솔 스택이 Cognito 사용자 풀과 그룹 다섯 개를 만듭니다. 그룹이 없는 사용자는 조회와 조사 요청만 할 수 있습니다.

| 그룹 | 할 수 있는 일 |
|---|---|
| (없음) | 화면 조회, AI 조사 시작과 질문 |
| `dbops-installers` | 설치 · 배포 메뉴의 변경 작업, AI 스택 배포와 제거 |
| `dbops-approver` | AI가 제안한 조치 승인 |
| `dbops-central-editor` | 중앙 관리 변경안 작성 |
| `dbops-central-approver` | 중앙 관리 변경안 승인 |
| `dbops-central-admin` | 중앙 관리 변경안 작성 · 승인 · 저장 |

스택을 만들 때 생기는 첫 사용자 `admin`은 `dbops-approver`, `dbops-installers`, `dbops-central-admin`에 들어 있습니다.

## 디렉터리

| 경로 | 내용 | 먼저 볼 문서 |
|---|---|---|
| `unified-console/` | 통합 진입점(`run.py`), 중앙 작업공간 조립(`central_workspace.py`), 콘솔 호스트 템플릿과 릴리스 패키징(`host/`), 워크샵 가이드(`workshop/`) | [README](unified-console/README_ko.md), [패키징](unified-console/host/PACKAGING.md), [워크샵](unified-console/workshop/README.md) |
| `installer/` | 모니터링 설치기: `deploy.sh`, `cleanup.sh`, 설치 콘솔(`console/`), 자체 수집 정의·대시보드·애드온. 독립 저장소였던 트리라 문서와 테스트를 따로 갖습니다 | [README](installer/README.md) |
| `ai-agent/` | AI 콘솔(`console/`, 화면 원본은 `console/web/`), AI 스택(`bootstrap/`, `gateway/`, `harness-project/`, `executor/`, `workflow/`), 진단 도구(`tools/`, `diagnostics/`, `promql/`), 임계치 트리거(`trigger/`), 일일 수집·일일 변경 보고 수집기(`daily/`), Application Signals MCP(`appsignals-mcp/`) | [런북](ai-agent/RUNBOOK_dbops-agent_ko.md), [AI 스택 배포](ai-agent/AI_STACK_DEPLOYER_ko.md), [Application Signals](ai-agent/APPLICATION_SIGNALS_ko.md) |
| `central-console/` | 중앙 관리 서버(`dbops_console/`), 화면 원본(`peer-web/` — 통합 콘솔 번들이 가져다 씁니다), 진단·조치 카탈로그(`data/`) | [README](central-console/README_ko.md) |
| `scripts/` | 중앙 관리가 쓰는 도구: 중앙 게시(`central-sync.sh`), 커스텀 지표 생성기, 수집 주기·대상·일일 수집 라이브러리(`lib/`) | — |
| `custom-metrics/`, `alerting/`, `prometheus/`, `dashboards/`, `auto-discovery/`, `multi-account/` | 루트 쪽 수집 정의·경보·기록 규칙·예시 매니페스트. `installer/` 아래에 같은 이름의 디렉터리가 있고, 마법사가 실제로 배포하는 것은 그쪽입니다 | [문서 목차](docs/db-monitoring-document-index_ko.md), [수집기 적용 경계](custom-metrics/COLLECTOR_SYNC_NOTES_ko.md) |
| `dynamodb/`, `ha-config/`, `helm-charts/` | 루트에만 있는 예시: DynamoDB 수집, Exporter 이중화, Exporter 차트 | [Exporter 이중화](ha-config/README.md) |
| `workshop-scenarios/`, `tools/` | 통합 시험용 시나리오 07(잠금 블로킹 체인)과 그 실행 도구 | [시나리오 07 실행](docs/workshop-loadgen-cli_ko.md) |
| `image/`, `manifests/`, `config/` | 중앙 관리 콘솔을 EKS 안에 따로 올리는 배포(`scripts/deploy-management.sh`)의 이미지·매니페스트·설정 예시. 통합 콘솔 호스트는 이 배포를 쓰지 않습니다 | [배포 가이드](docs/README_ko.md) |
| `docs/` | 엔진별 수집 설명, 진단 가이드, 비교 자료 | [문서 목차](docs/db-monitoring-document-index_ko.md) |

## 이 저장소에 없는 것

샘플 인프라를 **만드는** 실습 경로와 그에 딸린 화면은 포함하지 않습니다.

- 루트의 원클릭 배포·정리 스크립트(`deploy-all.sh`, `cleanup.sh`, `Makefile`), 샘플 VPC·DB·EKS 템플릿, 샘플 DB 시드
- 샘플 API의 장애 시나리오, 콘솔의 장애 주입 화면, 예방·재발 분석 화면
- `workshop-scenarios/`의 시나리오 07을 뺀 나머지 실습 시나리오

워크샵 가이드가 쓰는 작은 샘플 서비스(`unified-console/workshop/files/shop-sample.yaml`)는 Application Signals 실습용으로 들어 있습니다. EKS·네트워크 템플릿이 필요하면 설치기가 쓰는 `installer/infrastructure/`를 봅니다.

## 알아둘 구조

- **수집 정의가 두 벌입니다.** 루트(`custom-metrics/` 등)와 `installer/` 아래에 같은 이름의 디렉터리가 있습니다. 마법사는 `installer/` 것을 배포하고, 중앙 관리는 그 소스를 루트의 생성기로 렌더해 게시합니다. 루트 쪽 정의를 한 번에 배포하는 스크립트는 이 저장소에 없습니다.
- **AI 연결 경로가 두 가지입니다.** 통합 콘솔은 AI 스택 배포 화면이 올리는 스택을 씁니다. `ai-agent/lambda/`, `ai-agent/eventbridge/`와 설치기의 AI 애드온(`installer/ai-agent/`)은 AgentCore Runtime ARN을 직접 지정하는 이전 방식이고, 통합 콘솔 메뉴에는 나오지 않습니다. `ai-agent/setup/`에는 이전 방식의 배포 스크립트와 함께 일일 변경 보고 수집기가 쓰는 도구가 있습니다.
- **통합 콘솔 밖에서 중앙 관리 콘솔을 저장소 루트에 대고 단독 실행하면** 루트 트리를 관리 소스로 읽습니다. 이때 루트 배포 스크립트가 반영하던 항목(플랫폼 설정의 환경변수 행, 경보 지속시간, 감시 제외, 자동 발견 범위)은 저장을 막거나 읽기 전용으로 표시합니다.

## 워크샵 가이드

`unified-console/workshop/`은 [공개 워크샵 페이지](https://d31cbprld1nms3.cloudfront.net/)의 소스입니다. 0장(준비)부터 8장(정리)까지 아홉 장이고, 한국어(`pages/`)와 영어(`pages/en/`) 본문에 실제 화면 그림이 119장씩 있습니다. 빌드(`build.py`)와 게시(`publish.py`) 방법, 그림을 찍은 기준은 [워크샵 README](unified-console/workshop/README.md)에 있습니다.

## 시나리오 07 실행 (통합 시험)

콘솔에는 부하를 거는 화면이 없습니다. 저장소 루트에서 터미널로 실행합니다. 대기 상태의 부하 생성기를 한 번 설치한 뒤 MySQL·PostgreSQL 07을 유한 시간(180~1800초) 동안 돌립니다.

```bash
export CTX="$(kubectl config current-context)"
python3 scripts/integration/loadgen_setup.py plan --account "$AWS_ACCOUNT_ID" --region "$AWS_REGION" \
  --cluster "$EKS_CLUSTER_NAME" --context "$CTX" --mysql-cluster "$MYSQL_CLUSTER_ID" --postgresql-cluster "$PG_CLUSTER_ID"
python3 scripts/integration/loadgen_setup.py apply <같은 인자>
python3 tools/loadgen.py plan --account "$AWS_ACCOUNT_ID" --region "$AWS_REGION" --cluster "$EKS_CLUSTER_NAME" \
  --context "$CTX" --engine mysql --cases 07 --seconds 600 --state runs/mysql-07
python3 tools/loadgen.py start   --state runs/mysql-07 --confirm-db "<plan 이 출력한 호스트>"
python3 tools/loadgen.py inspect --state runs/mysql-07
python3 tools/loadgen.py stop    --state runs/mysql-07
```

PostgreSQL은 `--engine postgresql --state runs/pg-07`입니다. 전제와 각 단계의 확인 방법은 [시나리오 07 부하 생성기](docs/workshop-loadgen-cli_ko.md)에 있습니다.

## 테스트

아래 테스트는 AWS 자격 증명 없이 실행하는 오프라인 테스트입니다. `pytest`가 필요하고, `ai-agent/tests`는 `ai-agent/requirements.txt`의 패키지(`numpy` 등)도 필요합니다.

```bash
python3 -m pytest -q unified-console/host/tests unified-console/tests     # 호스트·패키징·진입점
python3 -m pytest -q unified-console/workshop/tests                       # 워크샵 가이드 (두 언어 본문의 구조 대조 포함)
python3 -m pytest -q central-console/tests                                # 중앙 관리
python3 -m pytest -q ai-agent/console/tests ai-agent/workflow/tests       # AI 콘솔·워크플로
(cd ai-agent && python3 -m pytest -q tests)                               # 진단 도구·트리거
(cd ai-agent/appsignals-mcp && python3 -m pytest -q tests)                # Application Signals 조회 도구
python3 -m pytest -q scripts/tests                                        # 루트 스크립트·라이브러리
python3 -m pytest -q installer/scripts/tests                              # 설치기 스크립트
(cd installer/console && python3 -m pytest -q tests)                      # 설치 콘솔
(cd ai-agent/console/web && npm ci && npm test)                           # AI 화면 모델, 화면 문구의 영어 사전
(cd installer/console/web && npm ci && npm test)                          # 설치 화면
```

- `scripts/tests`와 `installer/scripts/tests`는 같은 이름의 파일이 있어 한 번에 실행하지 않고 따로 실행합니다.
- `ai-agent/gateway/test_gateway.py`는 배포된 스택을 호출하는 점검 도구입니다. `ai-agent` 전체를 한꺼번에 `pytest`로 돌리면 이 파일이 AWS를 호출하므로, 위의 경로대로 실행합니다.
- `installer/console/tests`에는 `aws` 명령을 그대로 부르는 테스트가 하나 있습니다. AWS 자격 증명이 없는 환경에서 실행합니다.

## 릴리스와 업데이트

릴리스 패키지는 `ai-agent/console/web`에서 `npm ci && npm run build`를 한 뒤 `python3 unified-console/host/package.py --output <저장소 밖 경로>`로 만듭니다. 이미 만든 콘솔 스택은 CloudFormation에서 템플릿을 새 릴리스의 것으로 바꾸고 `ArtifactUrl`과 `ArtifactSha256` 두 값을 새 릴리스의 값으로 넣어 업데이트합니다. 절차는 [패키징](unified-console/host/PACKAGING.md)과 [통합 콘솔 설치하기](unified-console/host/QUICK_CREATE_ko.md)에 있습니다.

## 운영 참고

- 모니터링 대상이 50개를 넘으면 Prometheus `hashmod` 샤딩을 검토합니다: [`prometheus/target-sharding-guide.yaml`](prometheus/target-sharding-guide.yaml). 설치기가 배포하는 Prometheus는 하나이고, 이 파일은 직접 나눌 때의 참고 자료입니다.
- DB 자격증명은 값이 아니라 참조로 넘깁니다(`installer/config.example.yaml`의 `password_secret_arn`). Secrets Store CSI 예시는 [`installer/infrastructure/secrets-store-csi.yaml`](installer/infrastructure/secrets-store-csi.yaml)에 있습니다(참고용 템플릿이며 `deploy.sh`가 적용하지는 않습니다).
- 수집기 Pod와 AI 스택(Lambda, AgentCore, Step Functions)의 IAM 권한을 분리하고, 변경 작업은 사람 승인(HITL)을 거칩니다.
- 보안 정책과 예시 값 규칙은 [SECURITY.md](SECURITY.md)를, 기여 방법은 [CONTRIBUTING.md](CONTRIBUTING.md)를 봅니다.

## License / 라이선스

MIT-0 (MIT No Attribution). [LICENSE](LICENSE), [THIRD-PARTY-LICENSES.md](THIRD-PARTY-LICENSES.md)

## Contributors / 기여자

- Deokhyun Lee (@deokhyun) - Database Specialist SA, AWS Korea
- Jaeyoung Ha (@jyoungha) - Solutions Architect, AWS Korea
- Hyeonsu Park (@hyeonsup) - Solutions Architect, AWS Korea
