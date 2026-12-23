# 인시던트 워크플로 진입점 (입력 계약)

**한국어** | [English](ENTRYPOINTS_en.md)

상태 머신 `<ENV_NAME>-incident`(Export `<ENV_NAME>-StateMachineArn`. `ENV_NAME`의 기본값은 `dbops-agent`)의 `StartExecution` 입력입니다. 모든 진입점이 같은 상태 머신을 쓰고, Intake가 대상을 정합니다. 대상은 대상 목록에 있는 ID(영문·숫자·하이픈 63자까지)여야 하고, 없으면 `UNKNOWN_TARGET`으로 시작하지 않습니다. 같은 대상에 진행 중인 인시던트가 있으면 새 실행은 `MERGED`로 끝나고 신호는 기존 인시던트 Journal에 추가됩니다(FR-IN-05).

계약 시험: `workflow/tests/test_offline.py` (`test_entry_*`).

## 1. 콘솔 / CLI

```json
{"target_id": "integrated-db-monitoring-postgresql-cluster", "symptom": "배치 이후 응답 지연",
 "source": "console", "requested_by": "<caller arn>", "server_id": "<선택: account/region/id>"}
```
`target_id`는 대상 목록의 ID입니다: Aurora MySQL · PostgreSQL은 클러스터 식별자, 클러스터가 아닌 RDS MySQL · PostgreSQL과 SQL Server는 인스턴스 식별자, Valkey는 복제 그룹 식별자입니다. `source`는 콘솔이 `console`, CLI가 `cli`를 보내고, 없으면 `manual`로 기록합니다. 콘솔은 `server_id`를 보내지 않습니다.

선택 `incident_time` (ISO 8601 UTC 또는 epoch 초): 증상이 보인 시각입니다. 이미 끝난 장애나 지난 배치를 조사할 때 넣습니다.
CLI는 `start_incident.py start <target> "<증상>" --at 2026-11-09T12:00:00Z`, 콘솔은 [증상이 보인 시각 (선택)] 칸입니다.

선택 `language` (`ko` | `en`): 조사 결과(모델이 쓰는 글)의 언어입니다. 콘솔은 조사를 시작한 사람의 화면 언어를 보냅니다.
없거나 다른 값이면 배포 기본값(스택 파라미터 `InvestigationLanguage`, 기본 `ko`. 단계 Lambda의 `DBOPS_LANGUAGE`)을 씁니다. Intake가 `META.language`에 적어 두고,
각 단계가 모델에 보내는 메시지의 `language`로 전달합니다(`workflow/src/common.py`의 `language_fields`). 영어일 때는 메시지에 영어로 쓰라는 지시(`output_language`)를 함께 싣습니다.
워크플로가 직접 쓰는 문구(리포트의 제목, 점검 이름, 워크플로 주석)는 한국어이며 콘솔이 영어 화면에서 사전으로 바꿔 보여 줍니다.

## 조사 시간창 (`META.window`, workflow/src/window.py)

Intake가 한 번 정하고 Health Check·가설·검증·판정이 같은 값을 씁니다.

| 항목 | 값 |
|---|---|
| `anchor` | `incident_time` → 알람 `state.timestamp` → 접수 시각 순 (`anchor_source` = user / alarm / received) |
| `start` ~ `end` | `anchor - 30분` ~ 접수 시각 |
| `baseline_start` ~ `baseline_end` | 창 시작 직전 1시간 (장애 구간이 섞이지 않는 기준선) |

- anchor가 미래면 접수 시각, 7일보다 오래면 7일 전으로 자르고 `note`에 남깁니다. `incident_time`을 읽지 못하면 접수 시각을 쓰고 `note`에 남깁니다.
- Health Check는 창 안의 최악값(`peak`, `peak_label`)으로 판정하고, 기준선은 창 시작 직전 1시간, 전주 기준은 anchor 1주 전입니다.
  조치 후 재점검(`phase=verify`)은 지금 값만 봅니다.
- 조사 단계(hypothesize·verify)의 시간 의존 도구는 hook이 `start_time`을 강제합니다(`harness-project/hook/hook.py` `window_violation`).

## 2. T1 (FR-IN-03)

```json
{"server_id": "<ACCOUNT_ID>/us-east-1/integrated-db-monitoring-postgresql-writer",
 "db_identifier": "integrated-db-monitoring-postgresql-writer",
 "collection_interval": "60", "mode": "report_only", "symptom": "<선택: T1 규칙 결과 요약>",
 "source": "t1", "requested_by": "ai-threshold-trigger", "incident_time": "<선택: 임계치 조건이 마지막으로 관측된 시각>"}
```
- 임계치 트리거(`ai-agent/trigger/workflow_runtime.py`)가 이 형식으로 `StartExecution`을 한 번 보냅니다. 조사가 끝나기를 기다리지 않습니다. 실행 이름이 작업 ID에서 만든 값으로 고정이라, 같은 작업을 다시 보내면 `ExecutionAlreadyExists`가 되고 트리거는 그것을 시작된 것으로 봅니다.
- `db_identifier`가 인스턴스면 소속 클러스터로 바꿉니다(조사·조치 대상은 클러스터 = 현재 writer).
- `server_id`는 실제 account/region과 대조합니다. 다르면 `TARGET_MISMATCH`로 시작하지 않습니다.
- `mode`와 `collection_interval`은 흐름을 바꾸지 않습니다. `symptom`이 없을 때 기본 증상 문장에 들어갈 뿐입니다. 실행 여부는 항상 사람 승인으로 정해집니다(`report_only`여도 계획·승인 단계까지는 갑니다).
- 요청에 `language`가 없으므로 결과의 언어는 배포 기본값(`InvestigationLanguage`)입니다.

## 3. CloudWatch 알람 (FR-IN-02)

EventBridge 규칙 `<ENV_NAME>-alarm-to-incident`: `aiops-` 접두사 알람이 `ALARM`이 되면 다음을 넣어 실행합니다.
```json
{"alarm": <CloudWatch Alarm State Change 의 detail>, "source": "cloudwatch_alarm"}
```
지표 차원(`DBClusterIdentifier`, `DBInstanceIdentifier`, `ReplicationGroupId`, `CacheClusterId`)에서 대상을 찾습니다. 증상은 알람 이름과 사유로 만듭니다. 결과의 언어는 배포 기본값(`InvestigationLanguage`)입니다. 규칙 끄기: workflow를 배포할 때 `ALARM_TRIGGER_STATE=DISABLED`(스택 파라미터 `AlarmTriggerState`). 템플릿의 기본값은 `ENABLED`이고, 통합 콘솔의 AI 스택 배포 마법사는 기본으로 `DISABLED`를 넘깁니다.

## 4. 시험 실행 표시 (`lab`)

1번 형식 + `"lab": {"scenario": "PG07"}` (선택). `lab`은 Journal META에만 저장되고 에이전트 입력에는 들어가지 않습니다(FR-CON-16). 저장하는 키는 `scenario`, `case`, `started_at`, `expires_at`입니다.
콘솔은 이 값을 보내지 않습니다. 평가 러너(`evaluation/run_golden.py investigate`)가 채점할 실행을 표시하는 데 씁니다.

## 5. 애플리케이션 서비스 (`svc-<service>`)

콘솔 [애플리케이션 (Application Signals)] 화면의 [이 서비스 조사 시작]입니다. 1번과 같은 형식이고 대상만 서비스입니다.
```json
{"target_id": "svc-order-api", "symptom": "주문 API(order-api)에서 오류와 응답 지연이 늘었습니다",
 "source": "console", "requested_by": "<caller>", "incident_time": "<선택: 증상이 보인 시각>"}
```
- `target_id`는 `svc-` + 서비스 이름입니다. 서비스 목록은 `workflow/app_services.json`입니다(콘솔도 같은 파일을 읽습니다).
  저장소의 기본값은 빈 목록입니다. 조사할 서비스를 적습니다(위 예시의 `order-api`는 설명용 이름입니다):
  ```json
  {"version": 1, "namespace": "<namespace>", "target_prefix": "svc-",
   "services": [{"name": "<service>", "depends_on": ["<다른 등록 서비스>"], "stores": ["<데이터 저장소 설명>"]}]}
  ```
  `depends_on`·`stores`는 프롬프트에 "선언된 구성"으로만 전달됩니다(측정값이 아닙니다). 비워도 됩니다.
  통합 콘솔의 AI 스택 배포에서 서비스 조사를 켠 환경은 이 파일을 손으로 채우지 않습니다. 배포 작업이 작업 사본의 목록을 마법사에서 고른 서비스로 채워 빌드하고(`depends_on`·`stores`는 비워 둡니다), 콘솔은 상태 디렉터리에 적어 둔 목록을 읽습니다.
- 빌드 변수 `APP_SIGNALS_ENVIRONMENT` (Application Signals 환경 이름, 예: `eks:<cluster>/<namespace>`. 네임스페이스는
  `app_services.json`의 `namespace`와 같아야 합니다. 목록이 비어 있으면 빌드가 멈춥니다):
  `APP_SIGNALS_ENVIRONMENT=eks:<cluster>/<namespace> bash deploy.sh`
  - 주면 `svc-*` 대상이 `config/targets.json`에 들어가고 상태 머신에 애플리케이션 분기(`App*` 상태)가 붙습니다.
  - 주지 않으면 대상 목록과 상태 머신 정의가 이 기능이 없을 때와 같습니다. `svc-*`는 `UNKNOWN_TARGET`으로 시작하지 않습니다.
    **변수 없이 다시 빌드·배포하면 분기가 빠집니다.**
  - 분기를 켜는 빌드는 `harness-project/prompts/application/{hypothesize,verify,judge}.md`를 읽습니다.
    하나라도 없으면 패키지(zip)를 만들기 전에 빌드가 멈춥니다.
- Intake는 대상을 AWS 조회 없이 정합니다(`engine=application`, 빌드가 정한 서비스·환경·선언된 의존 관계).
  `target.tool_args`는 Application Signals 도구에 그대로 넣는 인자입니다.
- 조사 시간창은 `anchor - 10분` ~ 접수 시각, 기준선은 그 직전 1시간입니다(`note`에 `application window: anchor-10m`).
  anchor를 정하는 순서는 위 표와 같습니다. 30분이 아닌 이유: 연달아 일으킨 장애가 같은 창에 들어오지 않게 하려는 것입니다.
  이 창은 Health Check와 시간 인자를 받는 도구에만 적용됩니다. 지표 도구 두 개(`query_service_metrics`,
  `get_endpoint_performance`)는 항상 지금까지의 최근 1시간을 봅니다.
- `lab` 키는 넣지 않습니다. 어떤 시나리오가 실행 중이었는지는 Journal에 남기지 않습니다.
- 경로: `RouteIntake → AppHealthCheck`(점검 `HC-APP-*` 6개, CloudWatch `ApplicationSignals`) `→ … → AppParse → Report`.
  조사 세션은 Gateway의 `appsignals___` 도구만 받습니다. 조치 계획·승인·실행 단계가 없으므로 원인을 찾으면
  최종 상태는 `Recommendation only`입니다.

계약 시험: `workflow/tests/test_app_engine.py`, `test_app_statemachine.py`, `test_app_reasoning.py`. DB 대상 경로가
그대로인지는 `test_app_db_pinned.py`가 봅니다.
