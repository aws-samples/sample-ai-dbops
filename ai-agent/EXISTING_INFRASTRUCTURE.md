# 기존 모니터링 인프라에 AI 연결

**한국어** | [English](EXISTING_INFRASTRUCTURE_en.md)

통합 콘솔의 AI 화면은 `bootstrap → gateway → harness + executor → workflow`의 다섯 CloudFormation 스택을 사용합니다. 이 문서는 워크스테이션에서 다섯 `deploy.sh`를 차례로 실행해 그 스택을 기존 DB·AMP에 연결하는 절차입니다. `setup/deploy.sh`와 `lambda/invoke_harness.py`가 쓰는, AgentCore Runtime ARN만 지정하는 방식과는 연결 계약이 다릅니다. 실제 배포 템플릿과 모델 설정은 각 하위 폴더의 `template.yaml`을 기준으로 합니다.

통합 콘솔에서는 **AI 장애 대응 › AI 스택 배포** 화면이 같은 스크립트를 대신 실행합니다([AI_STACK_DEPLOYER_ko.md](AI_STACK_DEPLOYER_ko.md)). 그 화면은 배포 전용 스택(`<ENV_NAME>-ai-deployer`)을 먼저 만들고, 서비스 조사를 켜면 `<ENV_NAME>-appsignals-mcp`도 만듭니다. 이 문서의 절차로 워크스테이션에서 만든 스택은 그 화면에 "외부에서 배포"로 표시되고, 그 화면에서 바꾸거나 지울 수 없습니다.

먼저 사용할 AWS CLI 프로필, 리전, 기존 인프라 출력과 모델 사용 권한을 확인합니다. `INFRA_PREFIX`의 `VpcId`, `PrivateSubnets`와, 쓰는 엔진의 endpoint(`postgresql-cluster-endpoint`, `mysql-cluster-endpoint`, `sqlserver-endpoint` 가운데 해당하는 것) CloudFormation Export가 필요합니다. 쓰지 않는 엔진의 endpoint Export는 없어도 됩니다. Lambda가 배치될 private subnet에서 DB 포트와 AWS API로 통신할 수 있어야 합니다.

배포 스크립트는 모든 CLI 호출에 프로필·리전을 명시합니다. `EXPECTED_AWS_ACCOUNT`와 `EXPECTED_AWS_ROLE`을 지정하면 변경 요청 전에 STS로 대상 계정과 assumed role을 다시 검사합니다.

```bash
export AWS_PROFILE=<배포용-프로필>
export AWS_REGION=<배포-리전>
export EXPECTED_AWS_ACCOUNT=<12자리-계정-ID>
export EXPECTED_AWS_ROLE=<배포-역할-이름>
export ENV_NAME=<새-AI-스택-접두사>
export INFRA_PREFIX=<기존-모니터링-접두사>
```

지정하지 않았을 때의 기본값은 `ENV_NAME=dbops-agent`, `INFRA_PREFIX=integrated-db-monitoring`입니다. 스택 이름은 `<ENV_NAME>-bootstrap`, `-gateway`, `-harness`, `-executor`, `-workflow`입니다.

일부 엔진만 있는 환경에서는 쓰는 엔진을 `DB_ENGINES`에 쉼표로 적습니다(`postgresql`, `mysql`, `sqlserver` 가운데 하나 이상). 생략하면 세 엔진을 모두 씁니다. 이 값은 `bootstrap/deploy.sh`만 읽어 기반 스택의 `EnablePostgreSQL`·`EnableMySQL`·`EnableSQLServer` 파라미터로 넘기고, 꺼 둔 엔진의 계정 시크릿·DB 계정·Export는 만들지 않습니다. 그 뒤의 `gateway`·`executor`·`workflow`는 기반 스택이 내보낸 시크릿을 보고 같은 엔진만 다루므로 따로 지정하지 않습니다. 꺼 둔 엔진의 DB는 접두사가 같아도 조사 대상에 들어가지 않습니다. 이미 배포한 스택에서 엔진을 빼면 그 엔진의 계정 시크릿이 삭제되므로, 엔진을 바꿀 때는 제거한 뒤 새로 배포합니다.

```bash
export DB_ENGINES=postgresql,mysql      # 예: SQL Server 가 없는 환경
```

조사 대상은 기본으로 `INFRA_PREFIX`로 시작하는 DB에서 찾습니다(빌드할 때 꾸러미에 넣으므로, 대상이 늘거나 줄면 다시 빌드·배포해야 반영됩니다). Aurora MySQL·PostgreSQL 클러스터, 클러스터가 아닌 RDS MySQL·PostgreSQL 인스턴스, RDS SQL Server 인스턴스, ElastiCache 복제 그룹이 대상이 됩니다.

통합 콘솔의 **AI 스택 배포** 마법사는 조사 대상을 "이 콘솔이 모니터링하는 DB"로 정하는 방식을 따로 제공합니다([AI_STACK_DEPLOYER_ko.md](AI_STACK_DEPLOYER_ko.md)의 4-1절). 그때 콘솔이 스크립트에 아래 변수를 넘깁니다. 이 방식은 콘솔이 대상 목록 파일(아티팩트 버킷의 `config/targets.json`)을 올리고 계속 갱신해야 동작하므로, 워크스테이션에서 직접 지정하는 용도가 아닙니다. 지정하지 않으면 위의 접두사 방식으로 동작합니다.

| 변수 | 받는 스크립트 | 뜻 |
|---|---|---|
| `TARGET_SOURCE=monitoring` | bootstrap, gateway, executor, workflow | Lambda가 대상 목록 파일을 실행 중에 읽습니다. 접두사로 찾은 DB를 꾸러미에 넣지 않습니다. |
| `ACTION_TARGETS` | gateway, executor, workflow | 에이전트 계정을 만든 DB. `<엔진>:<종류>:<식별자>`를 쉼표로 잇습니다(종류는 `aurora_cluster` 또는 `rds_instance`). 조치는 이 DB에서만 실행합니다. 같은 엔진이 여러 번 나오면 처음 것이 엔진마다 고른 DB(계정 시크릿을 기반 스택이 만듭니다)이고, 뒤의 것은 더 고른 DB(계정 시크릿 `<환경 이름>/db/<식별자>/readonly`, `…/action`을 부트스트랩 Lambda가 만듭니다)입니다. |
| `EXTRA_ACTION_TARGETS` | bootstrap | 같은 엔진에 더 고른 DB. `<엔진>!<종류>!<식별자>!<주소>!<포트>`를 쉼표로 잇습니다. 엔진은 `postgresql` 또는 `mysql`입니다. 부트스트랩 Lambda가 이 DB마다 계정과 계정 시크릿을 만듭니다. |
| `EXTRA_RETIRED_TARGETS` | bootstrap | 전에 `EXTRA_ACTION_TARGETS`에 있다가 빠진 DB의 식별자(쉼표로 구분). 그 DB의 계정 시크릿은 남겨 두고, 스택을 지울 때 부트스트랩 Lambda가 지웁니다. 콘솔이 배포 기록에서 채웁니다. |
| `EXTRA_MASTER_SECRET_ARNS` | bootstrap | 위 DB들의 마스터 시크릿 ARN. 같은 순서로 쉼표로 잇습니다. 부트스트랩 Lambda 역할이 이 시크릿들을 읽습니다. |
| `MONITORING_SECRET_ARNS` | gateway | 이름이 `db-monitoring/…`, `/db-monitoring/…`으로 시작하지 않는 모니터링 계정 시크릿의 ARN (쉼표로 구분) |
| `DB_ENGINES=none` | bootstrap | 에이전트 계정을 만들 엔진이 없습니다(진단만). `TARGET_SOURCE=monitoring`일 때만 받습니다. |

기존 DB들이 서로 다른 마스터 시크릿을 쓰면 아래 변수 가운데 쓰는 엔진의 것을 각 Secrets Manager ARN으로 설정합니다. 비밀번호 값을 복사하지 않습니다. JSON 시크릿의 `username`과 `password`가 해당 엔진의 접속에 사용됩니다. 변수를 생략한 기존 환경에서는 `MASTER_PASSWORD_SECRET_NAME`과 `MASTER_USERNAME`을 사용합니다.

```bash
export POSTGRESQL_MASTER_SECRET_ARN=<PostgreSQL-master-secret-ARN>
export MYSQL_MASTER_SECRET_ARN=<MySQL-master-secret-ARN>
export SQLSERVER_MASTER_SECRET_ARN=<SQL-Server-master-secret-ARN>
export READONLY_USERNAME=<이번-설치의-진단-DB-사용자명>
export ACTION_USERNAME=<이번-설치의-조치-DB-사용자명>
```

DB 사용자 이름은 영문 소문자로 시작하는 2~32자의 소문자·숫자·밑줄 조합입니다(지정하지 않으면 `dbagent_readonly`, `dbagent_action`). 기존 설치와 다른 이름을 선택합니다. PostgreSQL과 MySQL에는 읽기 전용 계정과 조치 계정을, SQL Server에는 읽기 전용 계정(로그인)만 만듭니다. PostgreSQL은 조치 계정에 `pg_maintain`을 주므로 17 이상이어야 합니다. 이미 있는 사용자는 이 스택의 시크릿으로 로그인할 수 있을 때만 재사용하며, 다른 설치의 비밀번호를 덮어쓰지 않습니다. 기존 마스터 계정·비밀번호·DB 보안 그룹은 변경하지 않습니다.

```bash
bash ai-agent/bootstrap/deploy.sh
export AMP_WORKSPACE_ID=<기존-AMP-workspace-ID>
bash ai-agent/gateway/deploy.sh
export HARNESS_NAME=<영문자로-시작하는-영문숫자밑줄-이름>
bash ai-agent/harness-project/deploy.sh
bash ai-agent/executor/deploy.sh
export ALARM_TRIGGER_STATE=DISABLED
export ALLOWED_APPROVER_PREFIXES=arn:aws:sts::<계정-ID>:assumed-role/<승인자-역할>/
bash ai-agent/workflow/deploy.sh
```

기존 exporter가 각 DB 인스턴스에 따로 접속한다면 workflow 배포 전에 `AMP_LABEL_MODE=per_instance`를 설정합니다. 이 모드는 failover 후 이름이 `reader`인 인스턴스가 writer가 되어도 실제 writer의 라벨을 사용합니다. 클러스터 endpoint에 연결하면서 고정 `*-writer` 라벨을 붙이는 방식은 기본값 `cluster_endpoint`를 유지합니다. 통합 콘솔의 설치 마법사로 수집기를 배포했다면 `AMP_LABEL_MODE=target_id`를 설정합니다(`db_instance` 라벨이 등록한 식별자에서 만든 이름입니다). `REDIS_JOB`은 AMP에서 확인한 실제 Valkey exporter job 이름으로 설정합니다. 통합 콘솔은 이 설정을 workflow Export에서 읽습니다.

애플리케이션 서비스 조사(Application Signals)를 연결한 환경에서는 workflow를 배포할 때마다 `APP_SIGNALS_ENVIRONMENT`를 설정합니다. 값은 `eks:<클러스터-이름>/<네임스페이스>` 형식이며 MCP 서버와 콘솔이 쓰는 환경 이름과 같아야 합니다.

```bash
export APP_SIGNALS_ENVIRONMENT=eks:<클러스터-이름>/<네임스페이스>
bash ai-agent/workflow/deploy.sh
```

`ai-agent/workflow/deploy.sh`는 실행할 때마다 다시 빌드하고, 빌드는 이 변수가 있을 때만 `svc-<서비스>` 대상과 상태 머신의 애플리케이션 분기를 넣습니다. **이 변수 없이 workflow를 다시 배포하면 애플리케이션 분기가 경고 없이 빠집니다.** 그 상태에서는 콘솔의 서비스 조사가 `workflow_not_ready`로 답합니다. DB 조사 경로는 변수 유무와 관계없이 같습니다. 이 기능을 쓰지 않는 환경에서는 변수를 설정하지 않습니다.

조사 대상 서비스는 `ai-agent/workflow/app_services.json`에 적습니다. 저장소의 기본값은 빈 목록이고, 목록이 빈 채로 이 변수를 주면 빌드가 멈춥니다. workflow를 다시 배포한 뒤의 확인 방법은 [Application Signals 운영 안내](APPLICATION_SIGNALS_ko.md)에 있습니다.

`MODEL_ID`와 `INFERENCE_PROFILE_MODEL_NAME`으로 Harness 모델을 명시할 수 있습니다. 기본값은 템플릿(`harness-project/template.yaml`)의 `global.anthropic.claude-sonnet-5`와 `anthropic.claude-sonnet-5`이며, 선택한 리전에서 모델 프로필과 계정 사용 권한을 먼저 확인합니다. 자동 알람 시작은 수동 조사 검증이 끝난 뒤 필요할 때 켭니다(`ALARM_TRIGGER_STATE=ENABLED`. 템플릿의 기본값은 `ENABLED`이므로 끄려면 위처럼 `DISABLED`를 명시합니다).

조사 결과(모델이 쓰는 글)의 언어는 조사를 시작한 요청의 `language`를 따릅니다. 콘솔은 조사를 시작한 사람의 화면 언어(`ko` 또는 `en`)를 보냅니다. 알람이나 임계치 트리거가 시작한 조사처럼 요청에 언어가 없으면 workflow 스택 파라미터 `InvestigationLanguage`(기본 `ko`)를 씁니다. 바꾸려면 workflow를 배포할 때 `INVESTIGATION_LANGUAGE=en`을 설정합니다.

`NOTIFY_EMAIL`을 설정하면 알림 토픽(`<ENV_NAME>-notify`)에 이메일 구독을 만듭니다. `workflow/deploy.sh`는 지정하지 않은 선택 변수를 파라미터로 넘기지 않으므로, 이미 있는 스택은 기존 값을 유지하고 새 스택은 템플릿의 기본값을 씁니다.

웹 Cognito를 만든 뒤 동일한 풀·클라이언트 ID를 `COGNITO_USER_POOL_ID`, `COGNITO_CLIENT_ID`에 지정하고 workflow 배포를 다시 실행합니다. `COGNITO_APPROVER_GROUP` 기본값은 `dbops-approver`입니다. 이 그룹의 사용자만 조치를 승인할 수 있고, 승인 Lambda가 사용자의 ID 토큰을 직접 검증합니다. 웹 호스트의 IAM 역할(`<ENV_NAME>-console-web`)은 서버 자체가 로컬 승인 증명을 만들지 못하도록 승인 Lambda의 거부 접두사(`DENIED_APPROVER_PREFIXES`)에 템플릿이 넣어 둡니다.

승인 화면의 MySQL 차단 세션 재조회는 `SessionReadFunctionName` Export를 사용합니다. 이 함수는 사건·단계 ID만 받고 Journal의 저장된 계획에서 대상 DB·thread ID를 결정합니다. 웹 역할에는 이 함수의 `lambda:InvokeFunction`만 추가하고, 범용 진단·워크플로 단계·Executor 직접 호출 거부는 유지합니다.

배포 후 `gateway/test_gateway.py`(`list`, `smoke`)로 실제 조회와 거부 동작을 확인하고, 이어서 Harness의 READY 상태와 실제 도구 호출, 수동 조사 완료를 차례대로 확인합니다. 지표가 없거나 Performance Insights·MySQL `performance_schema`가 꺼져 있으면 해당 근거를 수집하지 못한 상태로 표시합니다. Smoke의 `SKIP`은 조회 검증을 마쳤다는 뜻이 아닙니다. 모델 응답 자체만으로 DB 조치 성공을 판단하지 않습니다.

Aurora WAL 도구가 일부 함수를 지원하지 않는다는 오류를 반환해도, 그 오류만으로 reader에 접속했다고 판단하지 않습니다. 도구의 `role_evidence.in_recovery`와 RDS의 현재 writer를 함께 확인합니다. 측정하지 못한 WAL 값은 `None`과 호환성 설명으로 남깁니다.

콘솔에는 장애 주입 화면이 없습니다. 통합 시험용 잠금 시나리오(MY07, PG07)는 터미널에서 실행하며 절차는 [부하 생성기 안내](../docs/workshop-loadgen-cli_ko.md)에 있습니다.

아티팩트 버킷은 비공개·암호화·버전 관리를 사용합니다. `journal/` 기록만 30일 후 만료하며 Lambda·워크플로·웹 재배포에 필요한 코드 아티팩트는 보존합니다.

## 스택 삭제 순서

스택은 앞서 배포한 스택의 CloudFormation Export를 참조하므로 배포의 역순으로 삭제합니다. 각 폴더의 `deploy.sh cleanup`을 사용합니다.

| 순서 | 스택 | 명령 | 먼저 지워야 하는 이유 |
|---|---|---|---|
| 0 | 웹 콘솔 (배포한 경우) | `bash ai-agent/web/deploy.sh cleanup` | `ai-agent/web`의 콘솔 스택은 workflow·harness·executor·bootstrap의 Export를 참조합니다. 남아 있으면 workflow 스택부터 삭제가 막힙니다. 통합 콘솔 호스트 스택(`unified-console/host/console-host.json`)은 bootstrap의 `ArtifactsBucket` Export를 참조하므로 bootstrap보다 먼저 지웁니다. |
| 1 | workflow | `bash ai-agent/workflow/deploy.sh cleanup` | executor와 harness의 Export를 참조합니다. |
| 2 | executor, harness | `bash ai-agent/executor/deploy.sh cleanup`, `bash ai-agent/harness-project/deploy.sh cleanup` | harness는 gateway의 Export를 참조합니다. |
| 3 | Application Signals MCP (배포한 경우) | `bash ai-agent/appsignals-mcp/deploy.sh cleanup` | `<ENV_NAME>-appsignals-mcp` 스택은 gateway의 `GatewayId`와 bootstrap의 `ArtifactsBucket` Export를 참조합니다. **gateway와 bootstrap보다 먼저** 지우지 않으면 두 스택의 삭제가 막힙니다. |
| 4 | gateway | `bash ai-agent/gateway/deploy.sh cleanup` | bootstrap의 Export를 참조합니다. |
| 5 | bootstrap | `bash ai-agent/bootstrap/deploy.sh cleanup` | 마지막에 지웁니다. 아티팩트 버킷은 템플릿이 보존하도록 돼 있어 스택을 지워도 남습니다. 필요 없으면 모든 버전을 비운 뒤 직접 지웁니다. DB 계정도 남습니다. |

workflow 스택을 남긴 채 Application Signals MCP만 지울 때는 순서가 하나 더 있습니다. 먼저 `APP_SIGNALS_ENVIRONMENT` 없이 workflow를 다시 배포해 애플리케이션 분기를 빼고, 그다음 MCP의 Gateway 대상과 스택을 지웁니다. 순서가 바뀌면 `svc-*` 대상의 조사가 없어진 도구를 호출해 실패합니다. 전체 정리 순서는 [Application Signals 운영 안내](APPLICATION_SIGNALS_ko.md)의 정리 절을 따릅니다.
