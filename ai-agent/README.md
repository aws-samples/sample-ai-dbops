# AI 장애 대응 (ai-agent)

**한국어** | [English](README_en.md)

> Amazon Bedrock AgentCore Harness와 AWS Step Functions로 만든 데이터베이스 인시던트 조사·조치 에이전트

통합 콘솔의 세 모듈 가운데 **AI 장애 대응**의 코드입니다. 모니터링하는 DB에 증상이 생기면 지표·로그·DB 조회로 근거를 모아 원인을 판정하고, 완화 계획을 세운 뒤 **사람이 승인한 조치만** 실행하고 결과를 검증합니다. 조사는 콘솔에서 사람이 시작하거나, CloudWatch 알람과 임계치 트리거가 시작합니다.

## 먼저 볼 문서

| 하려는 일 | 문서 |
|---|---|
| 통합 콘솔에서 AI 스택을 배포·확인·제거 | [AI 스택 배포 안내](AI_STACK_DEPLOYER_ko.md) |
| 워크스테이션에서 다섯 스택을 기존 DB·AMP에 연결해 배포 | [기존 모니터링 인프라에 AI 연결](EXISTING_INFRASTRUCTURE.md) |
| 로컬 콘솔로 조사·승인·검증을 시험, 골든셋 | [실행 가이드](RUNBOOK_dbops-agent_ko.md) |
| 애플리케이션 서비스 조사 (Application Signals) | [Application Signals 운영 안내](APPLICATION_SIGNALS_ko.md), [MCP 서버](appsignals-mcp/README.md) |
| 워크플로의 입력 형식 (콘솔, T1, 알람, 서비스) | [진입점](workflow/ENTRYPOINTS.md) |
| 웹 콘솔 단독 배포, Production 준비 | [web/README_ko.md](web/README_ko.md), [production/README_ko.md](production/README_ko.md) |

## 구성

```
 콘솔 (console/)              CloudWatch 알람 (aiops-*)        임계치 트리거 (trigger/)
   │ 조사 시작 · 승인              │ EventBridge 규칙               │
   ▼                              ▼                                ▼
┌──────────── Step Functions 상태 머신 <ENV>-incident (workflow/) ────────────┐
│ Intake → Health Check → Context → 가설 생성 → 가설별 검증 → 판정              │
│   → Plan → 정책 게이트 → 사람 승인 → Execute → 재점검 → Verify → Report       │
└──────┬──────────────────────┬──────────────────────────────┬───────────────┘
       │ 단계 Lambda           │ invokeHarness                 │ 승인된 단계만
       ▼                      ▼                               ▼
 Journal                AgentCore Harness               Executor Lambda (executor/)
 (DynamoDB + S3)        (harness-project/)                    │ 조치 계정
                              │ Gateway 도구만                 ▼
                              ▼                            대상 DB
                        AgentCore Gateway (gateway/)
                          ├─ 대상 diag: 진단 Lambda (읽기 전용 도구 54개)
                          │     → DB 직접 조회, CloudWatch, Performance Insights, 로그, AMP
                          └─ 대상 appsignals (선택): Application Signals MCP 런타임 (appsignals-mcp/)
```

CloudFormation 스택은 다섯 개이고 이 순서로 배포합니다. 이름은 `<ENV_NAME>-…`이며 `ENV_NAME`의 기본값은 `dbops-agent`입니다.

| 순서 | 폴더 | 스택 | 내용 |
|---|---|---|---|
| 1 | `bootstrap/` | `<ENV_NAME>-bootstrap` | 아티팩트 버킷, 에이전트용 보안 그룹, 에이전트 DB 계정 시크릿, DB 계정 부트스트랩 Lambda |
| 2 | `gateway/` | `<ENV_NAME>-gateway` | 읽기 전용 진단 Lambda와 AgentCore Gateway(IAM 인증, MCP) |
| 3 | `harness-project/` | `<ENV_NAME>-harness` | AgentCore Harness, 도구 예산·진행 기록 hook Lambda |
| 4 | `executor/` | `<ENV_NAME>-executor` | 승인 레코드 테이블, 승인된 조치만 실행하는 Lambda |
| 5 | `workflow/` | `<ENV_NAME>-workflow` | 상태 머신, 단계·승인·세션 조회 Lambda, Journal 테이블, 알림 토픽, 알람 규칙 |

통합 콘솔의 AI 스택 배포 화면은 이 다섯 스택 앞에 배포 전용 역할 스택(`<ENV_NAME>-ai-deployer`)을 만들고, 서비스 조사를 켜면 `<ENV_NAME>-appsignals-mcp`를 더 만듭니다.

### Harness와 모델

Harness는 코드를 배포하지 않고 선언으로 구성합니다(`harness-project/template.yaml`).

| 항목 | 값 |
|---|---|
| 모델 | `global.anthropic.claude-sonnet-5` (워크스테이션 배포에서는 `MODEL_ID`, `INFERENCE_PROFILE_MODEL_NAME`으로 바꿀 수 있습니다. 통합 콘솔의 배포는 이 기본값을 씁니다) |
| 도구 | AgentCore Gateway의 도구만 허용합니다. 내장 shell·파일 도구는 쓰지 않고, 조치 도구는 Gateway에 없습니다. |
| 메모리 | 끔. 조사는 매번 현재 증거로만 판단하고, 사건 사이의 기록은 Journal이 맡습니다. |
| 프롬프트 | `harness-project/prompts/`에 있습니다. 기본 system prompt는 `investigator`이고, 단계마다 워크플로가 그 단계의 프롬프트(`hypothesize`, `verify`, `judge`, `planner`, `postcheck`, 서비스 조사는 `application/`)를 넘깁니다. 후속 질문의 `ask`는 콘솔이 넘깁니다. |
| 도구 호출 예산 | hook Lambda가 세션마다 셉니다: 가설 생성 6회, 가설 하나의 검증 6회, 후속 질문 10회 |

## 조사 흐름

1. **Intake**: 입력을 대상 ID로 바꾸고, 대상 목록과 실제 리소스를 대조합니다. 같은 대상에 진행 중인 조사가 있으면 새 신호를 그 조사에 합칩니다. 조사 시간창을 정합니다.
2. **Health Check · Context** (LLM 없음): 엔진별 점검을 실행하고 토폴로지·최근 변경·알람·과거 조사를 모읍니다.
3. **가설 생성 → 가설별 검증**: 가설마다 별도 세션이 지지 근거와 반증을 함께 조회합니다. 반증을 확인하지 않은 가설은 워크플로가 지지에서 내립니다.
4. **판정** (도구 없음): 원인·기여 요인·증상을 가립니다. 결과는 원인 확인, 정상, 데이터 부족 가운데 하나입니다.
5. **Plan → 정책 게이트**: 계획 에이전트(도구 없음)가 실행 가능 조치 카탈로그에서 단계를 고르고, 게이트가 단계마다 승인 필요 · 사람 절차 · 차단을 정합니다.
6. **사람 승인**: 승인 대기는 1시간입니다. 승인한 단계만 실행합니다.
7. **Execute → 60초 뒤 재점검 → Verify → Report**: Executor가 실행 직전에 사전 확인을 다시 하고, 승인 레코드를 대상·조치·인자 해시로 검증해 한 번만 소비합니다.

조사의 최종 상태는 `Resolved`, `Recommendation only`(조치 미실행), `Not approved`(승인하지 않았거나 승인 유효 시간이 지나 실행하지 않음), `Healthy`, `Data insufficient`, `Escalate`(사람 확인 필요) 가운데 하나입니다. 입력 형식과 조사 시간창은 [진입점](workflow/ENTRYPOINTS.md)에 있습니다.

## 조사 대상과 조치

| 대상 | 조사에 쓰는 것 | 조치 |
|---|---|---|
| PostgreSQL (Aurora 클러스터, RDS 인스턴스) | DB 직접 조회, CloudWatch, Performance Insights, 로그, AMP | `ANALYZE`, `VACUUM (ANALYZE)`, `REINDEX INDEX CONCURRENTLY`, 세션 종료. 인덱스 추가는 사람 절차로만 나옵니다. |
| MySQL (Aurora 클러스터, RDS 인스턴스) | DB 직접 조회, CloudWatch, Performance Insights, 로그, AMP | `ANALYZE TABLE`, `OPTIMIZE TABLE`, 온라인 인덱스 추가, 차단 세션 `KILL` |
| RDS SQL Server | CloudWatch, Performance Insights, 로그, AMP (DB 직접 조회 도구 없음) | 없음 (진단만) |
| ElastiCache Valkey 복제 그룹 | CloudWatch, ElastiCache API, 로그, AMP | 없음 (진단만) |
| 애플리케이션 서비스 (`svc-<서비스>`) | Application Signals 도구 | 없음 (원인과 권고까지) |

- 조사 대상은 두 가지 방법으로 정합니다. 통합 콘솔에서는 이 콘솔이 모니터링하는 DB가 대상이고, 모니터링 대상이 바뀌면 다시 배포하지 않아도 따라갑니다. 그 밖에는 이름이 `INFRA_PREFIX`로 시작하는 DB를 빌드할 때 대상 목록에 넣습니다([AI 스택 배포 안내](AI_STACK_DEPLOYER_ko.md) 4-1절).
- 조치는 조치 계정을 만든 DB의 writer(또는 단일 인스턴스)에서만 실행합니다. 읽기 복제본과 조치 계정이 없는 대상은 진단만 합니다. PostgreSQL은 조치 계정에 `pg_maintain`을 주므로 17 이상이어야 합니다.
- 수집기(exporter)의 지표는 Amazon Managed Service for Prometheus(AMP)에서 읽습니다. EKS 안의 Prometheus는 직접 읽지 않습니다. AMP를 연결하지 않으면 PromQL 점검과 AMP 도구가 데이터를 돌려주지 않습니다.

## 보안 설계

### DB 계정 분리

부트스트랩 Lambda가 마스터 계정으로 접속해 에이전트 전용 계정을 만듭니다. 계정 이름의 기본값은 `dbagent_readonly`, `dbagent_action`이고 배포할 때 정할 수 있습니다(통합 콘솔의 기본값은 `<환경 이름>_ro`, `<환경 이름>_act`).

| 용도 | 엔진 | 권한 |
|---|---|---|
| 진단 (읽기 전용 계정) | PostgreSQL | `pg_monitor`, `pg_read_all_data`, 기본 읽기 전용 트랜잭션, 제한 시간, 연결 수 제한 |
| 진단 (읽기 전용 계정) | MySQL | `PROCESS`, `REPLICATION CLIENT`, `performance_schema`·`sys`·InnoDB 통계 테이블 조회, 사용자 스키마마다 `SELECT`·`SHOW VIEW` |
| 진단 (읽기 전용 계정) | SQL Server | `VIEW SERVER STATE`, `VIEW ANY DEFINITION` |
| 조치 (조치 계정) | PostgreSQL | `pg_monitor`, `pg_maintain`, `pg_signal_backend`, `pg_read_all_data` |
| 조치 (조치 계정) | MySQL | `PROCESS`, `performance_schema` 조회, 사용자 스키마마다 `SELECT`·`INSERT`·`ALTER`·`INDEX`, `CONNECTION_ADMIN` |

SQL Server에는 조치 계정을 만들지 않고, Valkey에는 계정을 만들지 않습니다. 모니터링하는 DB를 조사하는 방식에서는 조치 계정을 만들지 않은 DB를 모니터링 계정으로 조회합니다.

### 조치와 승인

- 에이전트가 쓰는 도구는 읽기 전용 진단 도구뿐입니다. 조치는 워크플로의 승인 뒤 단계에서 Executor Lambda만 실행하고, 모델은 Executor를 호출할 수 없습니다.
- 실행할 수 있는 조치는 카탈로그(`workflow/src/actions.py`)에 있는 것뿐이고, **모든 조치는 사람 승인 뒤에만 실행합니다.** 카탈로그에 없는 조치는 계획에 "사람 절차"로만 남습니다. `DROP`, `TRUNCATE`, `DELETE`, `VACUUM FULL`, `FAILOVER` 같은 조치는 계획에서 뺍니다.
- 승인자는 로컬 콘솔에서는 콘솔 자격 증명으로 서명한 `sts:GetCallerIdentity` 요청을 승인 Lambda가 확인한 IAM 주체이고(`ALLOWED_APPROVER_PREFIXES`로 제한), 웹·통합 콘솔에서는 승인 Lambda가 ID 토큰을 직접 검증한 Cognito 승인자 그룹(기본 `dbops-approver`)의 사용자입니다. 콘솔 호스트 역할은 스스로 승인할 수 없습니다.
- 통합 콘솔에서 중앙 관리의 액션별 정책을 저장했다면, AI 스택을 배포할 때 그 사본이 Executor에 들어가 조치를 더 제한합니다(완화하지는 않습니다).

### SQL 안전성

- 식별자는 `^[A-Za-z_][A-Za-z0-9_$]*$` 패턴만 받습니다(`security/sql_validator.py`, `workflow/src/actions.py`).
- 조치는 고정 템플릿으로 실행하고, 인자는 승인 레코드의 해시로 묶습니다. 승인한 뒤 인자를 바꿔 실행할 수 없습니다.

## 조사 결과의 언어

콘솔 상단의 언어 메뉴(한국어 · English)로 화면 언어를 바꿉니다. 콘솔에서 시작한 조사는 그 사람의 화면 언어를 요청의 `language`로 보내고, 모델이 쓰는 글(가설, 근거 요약, 계획, 권고)이 그 언어로 나옵니다. 알람이나 임계치 트리거가 시작한 조사는 workflow 스택 파라미터 `InvestigationLanguage`(기본 `ko`)를 따릅니다. 워크플로가 직접 쓰는 문구(리포트의 제목, 점검 이름)는 한국어이고, 영어 화면이 사전으로 바꿔 보여 줍니다.

## 폴더 구조

```
ai-agent/
├── bootstrap/            # 기반 스택: 템플릿, deploy.sh, 계정 부트스트랩 Lambda (src/bootstrap.py)
├── gateway/              # 진단 Lambda와 Gateway: 템플릿, build.py, 도구 등록표 (src/tool_registry.py), test_gateway.py
├── harness-project/      # Harness 템플릿, prompts/, catalog/ (엔진별 케이스), hook/hook.py
├── executor/             # 조치 실행 Lambda와 승인 테이블
├── workflow/             # 상태 머신 (statemachine.py), 단계 Lambda (src/), build.py, start_incident.py, tests/
├── appsignals-mcp/       # Application Signals MCP 서버 (AgentCore Runtime)
├── console/              # 콘솔 서버 (server.py), 화면 (web/), AI 스택 배포 화면 (aideploy/), tests/
├── web/                  # 웹 콘솔 단독 배포 (CloudFront → 프라이빗 EC2)
├── tools/                # 진단·조치 도구 구현 (엔진별)
├── security/             # 대상 결속·조치 게이트 (action_guard.py), 대상 목록 읽기 (target_registry.py), SQL 검증
├── policy/, config/      # 조치 정책과 설정 (action_policy.yaml, db_config.yaml, thresholds.yaml 등)
├── promql/               # 엔진별 PromQL 정의
├── diagnostics/          # 읽기 전용 진단 도구 레지스트리 (허용 목록)
├── trigger/              # 임계치 트리거 (T1): 지표가 임계치를 넘으면 조사를 시작
├── daily/                # 일일 수집·일일 변경 보고 수집기
├── db_logs/              # DB 로그 수집
├── evaluation/           # 골든셋 러너 (golden.yaml, run_golden.py)
├── production/           # Production 준비: 운영자 역할, SCP
├── setup/                # AgentCore Runtime을 직접 부르는 구성의 배포 스크립트 (deploy.sh)와 트리거·일일 수집 배포 스크립트
├── lambda/, eventbridge/ # 그 구성의 Lambda (invoke_harness.py)와 EventBridge 규칙 정의
├── mcp-gateway/          # 진단 도구를 MCP로 노출하는 Gateway 설정
├── scenarios/, docs/     # 시나리오 설명, 트리거·일일 수집·DB 로그 문서
├── tests/                # 도구·부트스트랩·일일 수집 등의 테스트
├── console.sh            # 로컬 콘솔 실행
└── deploy-common.sh      # 배포 스크립트가 함께 쓰는 프로필·계정 확인
```

`setup/deploy.sh`는 Harness를 만들지 않습니다. Harness와 나머지 스택은 위 다섯 폴더의 `deploy.sh` 또는 통합 콘솔의 AI 스택 배포 화면으로 배포합니다.

## 시험

오프라인 시험(AWS 불필요)과 콘솔·골든셋 시험 순서는 [실행 가이드](RUNBOOK_dbops-agent_ko.md)에 있습니다.

```bash
(cd workflow && ../gateway/.venv/bin/python -m pytest -q tests)
(cd console && ../gateway/.venv/bin/python -m pytest -q tests)
(cd appsignals-mcp && python -m pytest -q tests)
```

## 부록: AMP 조회 실패 결과

- `get_window_top_sql`은 AMP instant 조회 4건 중 하나라도 실패하면 `{"error": ..., "error_code": "AMP_QUERY_FAILED", "query": ...}`를 돌려주며, 실패한 부분을 빈 값으로 채우지 않습니다.
- AMP 도구(`query_prometheus`, `get_window_top_sql`, `get_prometheus_engine_metrics`)의 결과 루트에 `error`, `error_code`, 또는 `success`/`UNKNOWN`이 아닌 `status`가 있으면 workflow는 그 호출을 성공 근거로 세지 않습니다. `status: UNKNOWN`(no_data, coverage_gap)은 실패가 아니라 "자료 부족" 결과입니다.

## 부록: Gateway 빌드 Python 호환성

Gateway의 새 빌드 가상환경은 `pip==26.3`을 먼저 설치하며, numpy는 Python 3.12 미만에서 `2.4.6`, Python 3.12 이상에서 `2.5.4`를 선택합니다(`gateway/requirements-build.txt`). 이미 있는 `.venv`는 자동 갱신하지 않으며, `BUILD_PYTHON`을 지정하면 해당 Python 환경의 의존성을 운영자가 먼저 맞춰야 합니다.

## 부록: 진단 도구 결과 필드

- `get_mysql_slow_query_log`는 행마다 `timestamp`, `message`, `query_time` 등과 함께 `ended_at`, `started_at`을 돌려줍니다. `started_at`은 로그 본문의 종료 시각(없으면 CloudWatch 이벤트 시각)에서 `Query_time`을 뺀 값입니다. 두 근거가 없으면 시작 시각을 임의로 채우지 않습니다. `min_query_time_sec`는 DB 파라미터 `long_query_time`을 바꾸지 않으며 조회된 행에서 미만 값을 거릅니다. `dropped_below_min_query_time`은 조회된 상위 30건에서 제외된 행 수이고, `result_limited_before_min_filter`는 상위 30건으로 먼저 제한되어 전체 결과의 조건 일치를 보장할 수 없는 경우를 표시합니다.
- PostgreSQL의 `db_diagnostic_tools.get_unused_indexes`(Gateway 도구 `get_pg_unused_indexes`)는 각 인덱스에 `protected`, `protection_reasons`, `drop_candidate`를, 합계에 `protected_size`, `protected_indexes_found`를 돌려줍니다. installer 사본의 `db_diagnostic_tools.get_unused_indexes`도 같은 보호 로직을 씁니다. `total_wasted_size`는 보호 인덱스(PK, UNIQUE, REPLICA IDENTITY)를 제외한 검토 대상 크기일 뿐 DROP 승인이나 전체 회수 가능 공간이 아닙니다.
- MySQL의 `mysql_diagnostic_tools.get_unused_indexes`는 각 행에 `is_unique`, `fk_related_table`, `drop_candidate`, `protection_reasons`를 돌려줍니다. `drop_candidate`는 `False`(보호 확인) 또는 `None`(미확정)뿐이고, 어느 값도 삭제 승인을 뜻하지 않습니다.

## 라이선스

저장소 루트의 `LICENSE`(MIT No Attribution)를 따릅니다.
