# Application Signals MCP 서버 (AgentCore Runtime)

AWS Labs의 CloudWatch Application Signals MCP 서버(`awslabs.cloudwatch-applicationsignals-mcp-server==0.2.1`)를 AgentCore Runtime에 올려, 기존 AgentCore Gateway 뒤에 MCP 서버 타깃 `appsignals`로 붙이기 위한 구성입니다. 서비스(애플리케이션) 장애를 조사할 때 쓰는 읽기 전용 도구만 노출하고, 모든 도구를 배포할 때 지정한 Application Signals 환경(`eks:<cluster>/<namespace>`)에 묶습니다. DB 진단 도구(`gateway/`의 `diag` 타깃), Gateway 스택, Harness 스택의 템플릿과 코드는 바꾸지 않습니다.

```
Harness ──SigV4──▶ AgentCore Gateway ──┬─ 타깃 diag        (Lambda, 기존)
                                       └─ 타깃 appsignals  (MCP 서버, EnableGatewayTarget=true 일 때만)
                                              │ SigV4 (Gateway 역할, service=bedrock-agentcore)
                                              ▼
                              AgentCore Runtime (MCP, IAM 인증, direct code, Python 3.13 arm64)
                                main.py → 상위 mcp 객체 + 노출 정책 + 환경 결속 + 제어 요청 제외 + find_traces
                                실행 역할: Application Signals / CloudWatch / X-Ray 읽기 전용
```

상위 패키지는 stdio 전용입니다(`main()`이 `transport='stdio'`로 고정). `main.py`가 상위 패키지의 `mcp` 객체를 그대로 가져와 stateless streamable HTTP(`0.0.0.0:8000`, `/mcp`)로 서빙합니다. 도구 구현 코드는 고치지 않습니다.

## 노출 도구

상위 0.2.1의 도구 38개 중 11개의 이름과 보조 도구 1개를 노출합니다. Gateway를 거치면 이름 앞에 `appsignals___`가 붙습니다. 이름의 기준은 `tool_policy.expected_tool_names()`입니다.

| 도구 | 용도 | 호출하는 AWS API |
|---|---|---|
| `list_monitored_services` | 허용 환경의 서비스 목록(이름, 환경, key attributes, ApplicationSignals 지표 유무). 상위 함수 대신 래퍼가 답합니다 | application-signals:ListServices |
| `audit_services` | 서비스 단위 감사(SLO, 지표 이상, 의존성, trace·log 분석은 `auditors`로 선택) | ListAuditFindings, ListServiceDependents, synthetics:GetCanaryRuns(연결된 canary가 있을 때) |
| `audit_service_operations` | 오퍼레이션(엔드포인트) 단위 감사 | ListAuditFindings |
| `audit_slos` | SLO 준수 여부와 위반 원인 | ListAuditFindings |
| `query_service_metrics` | 서비스 지표(Latency/Error/Fault 등) 요약과 최근 값. 최근 N시간(24시간 이하)만 조회됩니다 | ListServices, GetService, cloudwatch:GetMetricStatistics |
| `get_endpoint_performance` | 서비스의 오퍼레이션별 요청 수·fault·error·평균/백분위 지연. `service_name` 필수 | ListServices, ListServiceOperations, cloudwatch:GetMetricStatistics |
| `list_slos`, `get_slo` | SLO 목록과 설정 | ListServiceLevelObjectives, GetServiceLevelObjective |
| `get_group_dependencies` | 허용 환경에 속한 서비스들의 의존성 | ListServices, ListServiceDependencies, GetService |
| `list_change_events` | 서비스 하나의 배포·설정 변경 이벤트 | ListEntityEvents, ListServiceStates |
| `get_xray_trace` | trace ID로 X-Ray trace 상세(세그먼트, 지연, error/fault) | xray:BatchGetTraces |
| `find_traces` (보조) | 서비스·시간 범위와 fault/error/지연 조건으로 trace 요약을 찾아 trace ID를 돌려줍니다(최대 30건). 훑은 trace 전체의 응답 시간 분포와 원인 묶음을 함께 줍니다 | xray:GetTraceSummaries |

환경 결속을 판단하려고 래퍼가 직접 읽는 것도 있습니다. 허용 서비스 목록(`ListServices`), 허용 서비스의 SLO 목록(`ListServiceLevelObjectives`), `get_xray_trace`가 받은 trace(`BatchGetTraces`)입니다. 앞의 두 목록은 60초 동안 캐시합니다.

`find_traces`는 이 폴더에서 추가한 도구입니다. 상위 0.2.1에는 trace ID를 찾는 도구가 없습니다. `get_xray_trace`는 ID를 받아야 하고 `search_transaction_spans`는 Transaction Search가 켜져 있어야 합니다. 계정의 trace destination을 바꾸지 않고 X-Ray에 저장된(샘플링된) trace에서 ID를 찾습니다. 결과의 건수는 요청 수가 아닙니다.

노출하지 않는 27개와 사유는 `tool_policy.py`의 `REMOVED_UPSTREAM_TOOLS`에 이름별로 적혀 있습니다. 요약하면 다음과 같습니다.

- 쓰기 도구 4개(`create_instrumentation`, `delete_instrumentation`, `batch_delete_instrumentations_by_scope`, `batch_delete_instrumentations_by_arns`)와 dynamic instrumentation 조회 6개
- 이 계정에서 동작하지 않는 도구: `search_transaction_spans`(Transaction Search 꺼짐), ServiceEvents 로그를 읽는 7개
- 조사 범위 밖: canary 2개, RUM, 계측 안내, `list_slis`(상위 설명이 legacy로 표시, 서비스마다 API를 반복 호출), 그룹 요약 4개

분류에 없는 도구 이름이 상위 서버에 하나라도 있으면 `main.py`는 시작하지 않습니다(fail-closed). 상위 패키지를 올렸을 때 새 도구가 조용히 노출되지 않습니다. 실행 역할에도 쓰기 권한이 없습니다.

## 환경 결속

실행 역할의 읽기 권한은 리소스 단위로 좁힐 수 없습니다(`Resource: "*"`). 그대로 두면 이 도구로 계정의 모든 서비스와 trace를 읽을 수 있으므로, 서버가 스택 파라미터 `AllowedEnvironments`(런타임 환경변수 `APPSIGNALS_ALLOWED_ENVIRONMENTS`)에 적힌 환경으로 모든 호출을 묶습니다. 값이 없으면 서버는 시작하지 않습니다. Gateway를 거치지 않고 런타임을 직접 호출해도 같은 제한을 받습니다.

허용 서비스는 `ListServices`(최근 24시간)의 `Type=Service` 행 가운데 `Environment`가 허용 목록에 있는 것입니다. 위반한 호출은 상위 도구와 AWS 데이터 호출 전에 실패로 돌려줍니다.

| 도구 | 규칙 |
|---|---|
| `find_traces` | `environment`는 허용 환경이어야 합니다. 허용 환경이 하나면 비워도 채워집니다. 필터식에 항상 `annotation[aws.local.environment] = "<환경>"`이 들어갑니다 |
| `get_xray_trace` | 래퍼가 먼저 trace를 읽어, 세그먼트(하위 세그먼트 포함) 가운데 하나라도 `aws.local.environment` annotation이 허용 환경인 trace만 상위 도구에 넘깁니다. 나머지 ID는 `not_in_allowed_environment`에 적고, 하나도 남지 않으면 실패입니다. 찾지 못한 ID는 상위 도구에 넘기지 않습니다 |
| `query_service_metrics` | `service_name`이 허용 서비스여야 합니다. 상위 도구가 이름만으로 서비스를 찾으므로, 같은 이름이 허용 환경 밖에도 있으면 거부합니다 |
| `get_endpoint_performance` | `service_name`이 허용 서비스여야 하고 `environment`는 그 서비스의 환경으로 채워집니다 |
| `list_change_events` | `service_key_attributes`가 필수이고 허용 서비스를 가리켜야 합니다. 허용 서비스의 `{Type, Name, Environment}`로 바꿔 넘깁니다 |
| `audit_services`, `audit_service_operations` | 모든 대상이 허용 서비스여야 합니다. 대상은 `{Type, Name, Environment}`를 갖춘 모양으로 바꿔 넘깁니다. 한 번에 10개까지 |
| `audit_slos`, `get_slo` | SLO가 허용 서비스의 것이어야 합니다(이름 또는 ARN) |
| `list_slos` | `key_attributes`가 필수이고 허용 서비스를 가리켜야 합니다. `include_linked_accounts`는 항상 `false`로 넘깁니다 |
| `get_group_dependencies` | `group_name`이 허용 환경 값과 정확히 같아야 합니다. 그룹에 서비스가 없을 때 상위 도구가 붙이는 계정 전체의 그룹 목록은 내보내지 않습니다 |
| `list_monitored_services` | 허용 서비스만 돌려줍니다 |

와일드카드(`*`)는 어느 인자에서도 받지 않습니다. `AwsAccountId`가 든 대상도 받지 않습니다. 서비스가 최근 24시간 동안 Application Signals에 보고하지 않았으면 허용 서비스 목록에 없으므로 지표·감사·변경 이벤트 도구는 그 서비스를 거부합니다(`find_traces`와 `get_xray_trace`는 서비스 목록을 쓰지 않아 지난 구간도 조회됩니다).

## 제어 요청 제외

예제 서비스는 장애 주입을 켜고 끄는 제어 API를 업무 API와 같은 프로세스에 둡니다(`GET /chaos`, `POST /chaos/<name>`, `DELETE /chaos/<name>`). 이 요청도 계측되므로 그대로 두면 오퍼레이션 목록과 trace에 나타나고, 조사하는 모델이 "주입 엔드포인트가 호출됐다"는 것을 원인의 근거로 삼을 수 있습니다. 실제 장애에는 그런 근거가 없습니다. 그래서 서버는 제어 API로 간 요청을 어느 도구 결과에도 내보내지 않습니다(`operation_filter.py`).

설정은 스택 파라미터 `ExcludedOperationPaths`(런타임 환경변수 `APPSIGNALS_EXCLUDED_OPERATION_PATHS`, `deploy.sh`의 `APP_SIGNALS_EXCLUDED_PATHS`)입니다. URL 경로 접두사를 쉼표로 구분해 적습니다. 기본값은 `/chaos` 하나이고, `none`이면 아무것도 빼지 않습니다. 값의 형식이 틀리면 서버는 시작하지 않습니다. 환경변수가 없어도 서버의 기본값은 `/chaos`이고, 템플릿은 값을 항상 넘깁니다.

글에서 경로를 찾아(URL의 호스트 뒤, `host:port` 뒤, 낱말 맨 앞의 `/…`) 접두사와 같거나 `접두사/`로 시작하면 제어 요청으로 봅니다. 경로 맨 앞에서만 맞추므로 `/api/chaos`, `/chaos-monkey`는 대상이 아닙니다. 대소문자는 가리지 않고 퍼센트 인코딩은 풀어서 봅니다. `GET /chaos`, `POST /chaos/:name`, `DELETE /chaos/<name>`, 구간 이름 `request handler - /chaos/:name`, `http://<pod>:8080/chaos/<name>?duration=600`이 모두 걸립니다.

| 도구 | 제외 방식 |
|---|---|
| `get_endpoint_performance` | 제어 오퍼레이션의 행을 빼고 `total_endpoints`·`returned`를 다시 셉니다. 상위 도구는 `limit`개를 채우면 멈추므로 10개를 더 받아 온 뒤 요청한 수로 자릅니다. `operation` 필터에 업무 오퍼레이션 하나만 남으면 상위 도구와 같이 그 한 건을, 제어 오퍼레이션만 맞으면 "맞는 것 없음"과 같은 모양을 돌려줍니다. `operation` 인자가 제어 경로를 이름으로 가리키면 AWS를 부르기 전에 거부합니다 |
| `find_traces` | X-Ray로 보내는 필터식에 `annotation[aws.local.operation] != "<메서드> <접두사>"` 조건을 메서드 7개만큼 덧붙이고, 돌아온 요약을 한 건씩 다시 검사해(진입 URL, 오퍼레이션 annotation, 원인 경로의 구간 이름) 뺍니다. `matched_traces_scanned`, `matched_counts`, `response_time_s`, `root_cause_summary`, `traces`는 남은 것만으로 계산합니다. 결과의 `filter_expression`에는 덧붙인 조건을 적지 않습니다(제외 경로의 이름이 결과를 읽는 모델에게 가지 않게 합니다) |
| `get_xray_trace` | 환경 결속과 같은 조회에서, 세그먼트 문서(하위 세그먼트 포함) 어디에든 제어 경로가 있는 trace를 가려냅니다. 그 ID는 상위 도구에 넘기지 않고 `excluded_management_requests`에 적으며, 돌려줄 trace가 하나도 남지 않으면 실패입니다. 허용 환경 밖의 trace는 제어 요청인지 따지지 않고 `not_in_allowed_environment`로만 답합니다. 상위 도구가 읽어 온 결과도 한 번 더 검사합니다 |
| `audit_service_operations` | 대상의 `Operation`이 제어 경로이면 AWS를 부르기 전에 거부합니다 |
| `audit_services`, `audit_service_operations`, `audit_slos` | 결과의 `AuditFindings` 가운데 `Operation`이나 `MetricGraph`가 제어 오퍼레이션의 것인 finding을 뺍니다 |
| 모든 도구 | 위의 처리가 놓친 언급은 결과와 실패 문구를 내보내기 직전에 `<excluded-operation>`으로 가립니다(경로와 그 뒤의 쿼리 문자열까지). 가린 수는 런타임 로그에 `masked … reference(s)` 경고로 남습니다. 이 자국이 결과에 보이면 도구별 처리에 빠진 곳이 있다는 뜻입니다 |

뺀 건수는 결과에 남기지 않습니다. "제어 요청 N건 제외"라는 문장만으로도 주입이 있었다는 것이 드러나기 때문입니다. 제어 요청만 있던 구간의 `find_traces` 결과는 trace가 없는 구간의 결과와 글자까지 같습니다. 도구 정의에도 제외 경로의 이름은 없습니다. `list_monitored_services`의 설명에 "서비스의 관리(제어) 엔드포인트는 모든 도구에서 제외된다"는 문장 하나만 있습니다.

빼지 못하는 것은 [알려진 제약](#알려진-제약)에 적었습니다.

## 래퍼가 바꾸는 동작

- 도구 설명: 상위 설명 대신 `tool_policy.DESCRIPTIONS`의 설명(도구마다 800자 이하, 영어)을 등록합니다. 상위 설명은 여기서 노출하지 않는 도구를 먼저 호출하라고 하거나 와일드카드를 권합니다. 입력 스키마는 상위와 같습니다. 도구 정의 12개의 합계는 22,821바이트(`{"tools": [...]}` 기준, 리전이 us-east-1일 때의 오프라인 측정. `list_change_events` 스키마의 기본값에 리전 이름이 들어가 리전에 따라 몇 바이트 달라집니다)이고 상한은 24,000바이트입니다. 상위 설명을 쓸 때는 59,006바이트였습니다.
- 시간 범위: `audit_services`, `audit_service_operations`, `audit_slos`는 `start_time`과 `end_time`이 모두 있어야 합니다. 상위 코드는 값이 없거나 해석하지 못하면 조용히 최근 24시간으로 바꿉니다. 이 세 도구와 `list_change_events`, `get_group_dependencies`의 시간 값은 ISO-8601, `YYYY-MM-DD HH:MM:SS`(UTC), unix 초로 받아 UTC `YYYY-MM-DD HH:MM:SS`로 바꿔 넘기고, 해석하지 못하면 실패입니다.
- 필수 인자: `get_endpoint_performance`는 `service_name` 없이 호출하면 거부합니다. 상위 코드는 이 경우 로그 경로를 읽는데, 권한이 없어도 오류 대신 "엔드포인트 0개"를 돌려주기 때문입니다. `query_service_metrics`와 `get_endpoint_performance`의 `hours`는 1~24만 받습니다(`ListServices`가 24시간을 넘는 구간을 받지 않습니다).
- 시간대: 프로세스 시간대를 UTC로 고정합니다. 상위 `query_service_metrics`는 데이터포인트 시각을 프로세스의 지역 시간대로 출력합니다.
- 결과 크기: 도구 결과는 텍스트 한 블록으로 돌려주고 12,000자(`MAX_RESULT_CHARS`)를 넘으면 앞부분만 남긴 뒤 `[TRUNCATED by appsignals-mcp: ...]` 표시를 붙입니다. `find_traces`는 JSON이 깨지지 않도록 요약 건수를 줄여 상한에 맞춥니다.
- 식별자 가리기: 결과와 실패 문구에서 이 계정의 ID(`APPSIGNALS_ACCOUNT_ID`), `account_id`·`AccountId`·`AwsAccountId` 키의 값, ARN의 계정 자리를 `<account>`로, `user_name`의 값을 `<principal>`로, RDS·ElastiCache 엔드포인트를 앞 레이블과 `.rds`/`.cache`로, 사설 IPv4 주소를 `<ip>`로 바꿉니다. 다른 계정의 ID가 키나 ARN 밖에 맨 숫자로 나오는 경우는 가리지 못합니다.
- 실패 표시: 상위 도구는 실패를 `Error: ...` 같은 문자열로 돌려줍니다(`list_change_events`는 `{"error": ...}` JSON 문자열, `get_endpoint_performance`와 `get_xray_trace`는 `error` 키가 든 dict). 이 반환값과 예외, 시간 초과(`TOOL_TIMEOUT_SECONDS`, 기본 120초), 인자·범위 거부를 MCP 결과의 `isError: true`로 바꾸고 문구를 `APPSIGNALS_TOOL_ERROR: `로 시작합니다. MCP SDK가 래퍼보다 먼저 만드는 실패(입력 스키마에 맞지 않는 인자, 없는 도구)에도 같은 표식을 붙입니다. SDK가 앞에 `Error executing tool <이름>: `을 붙이므로 최종 글은 표식으로 "시작"하지 않을 수 있고, 표식을 "포함"합니다. "서비스를 찾지 못함" 같은 응답은 정상 결과로 둡니다.
- `outputSchema`와 `structuredContent`는 내보내지 않습니다(같은 텍스트가 두 번 실리지 않게 함). 모든 도구에 `readOnlyHint: true`를 붙입니다.
- 도구 함수는 작업 스레드에서 실행합니다. 상위 도구가 이벤트 루프 안에서 boto3를 동기로 호출하므로, 그대로 두면 실행 중에 `/ping`이 응답하지 못합니다.

### `find_traces` 결과

키 순서는 계약입니다(`trace_finder.RESULT_KEY_ORDER`): `service_name`, `environment`, `window_utc`, `matched_traces_scanned`, `scan_complete`, `matched_counts`, `response_time_s`, `root_cause_summary`, `returned`, `traces`, `omitted_for_size`(있을 때), `order`, `note`, `filter_expression`. `filter_expression`은 호출 인자에서 만든 식입니다. 서버가 X-Ray로 보낼 때 덧붙이는 제어 요청 제외 조건은 여기에 없습니다([제어 요청 제외](#제어-요청-제외)).

- `response_time_s {p50, p95, max}`와 `root_cause_summary`는 돌려주는 요약이 아니라 훑은 trace 전체(최대 500건)에서 계산합니다.
- `root_cause_summary`는 `{kind, service, path, exception, traces}` 묶음을 trace 수가 많은 순으로 3개까지 담습니다. `kind`는 `fault`(5xx), `error`(4xx), `slow`(응답 시간)입니다. `path`와 `exception`은 식별자를 가린 뒤 80자로 자릅니다(`path`는 뒤쪽, `exception`은 앞쪽을 남깁니다).
- 워크플로의 검증 세션은 이 결과를 감싼 글의 앞 1,200자만 넘겨받습니다. `root_cause_summary`의 닫는 대괄호가 그 글의 1,100번째 문자 안에 오도록, 넘치면 가장 긴 `path`/`exception`부터 24자까지 더 줄입니다. 80자짜리 `path`와 `exception`을 가진 묶음 3개는 이 한도에 들어가지 않습니다.
- 원인에 서비스가 여러 개인 trace는 나열된 순서로 경로를 잇고 마지막 서비스를 `service`로 씁니다. 이 순서가 "호출한 쪽 → 호출받은 쪽"이라는 것은 fault가 있는 실제 trace로 확인하지 못했습니다.

### `error` 키 바꾸기 (꺼 둔 전환)

Harness hook은 저장한 도구 결과 글에 `"error"`가 이스케이프되지 않은 채 있으면 그 호출을 오류로 표시하고, 워크플로는 그런 호출을 근거에서 뺍니다. `find_traces`와 `get_xray_trace`의 정상 결과에는 `error` 키가 항상 있습니다. Gateway의 MCP 서버 타깃 결과가 hook에 어떤 모양으로 도착하는지는 타깃을 만든 뒤에야 알 수 있습니다. 정상 호출이 오류로 표시되는 것으로 확인되면 `tool_policy.RENAME_ERROR_KEYS`를 `True`로 바꿔 다시 배포합니다. 이 두 도구의 결과에서 키 `error`와 값 전체가 `error`인 문자열(`root_cause_summary`의 `kind`)이 `client_error`로 바뀝니다. 프롬프트와 화면이 읽는 키 이름도 같은 커밋에서 함께 바꿔야 합니다. 지금 값은 `False`입니다.

## 파일

| 파일 | 내용 |
|---|---|
| `main.py` | 런타임 진입점. 리전·시간대·허용 환경 확정 → 상위 `mcp` 객체에 정책 적용 → `/ping` → 서빙 |
| `tool_policy.py` | 노출/제거 분류, 도구 설명, 환경 결속(`Scope`), 시간·필수 인자 규칙, 식별자 가리기, 실패 판정, 도구 감싸기 (표준 라이브러리만 사용) |
| `trace_finder.py` | `find_traces` 본체: 인자 검증, X-Ray 필터식, 페이지 처리, 요약과 결과 키 순서 (표준 라이브러리만 사용) |
| `operation_filter.py` | 제어 요청 제외 규칙: 설정 해석, 경로 판정, 필터식 조건, 남은 언급 가리기 (표준 라이브러리만 사용) |
| `requirements.txt` | 런타임 패키지에 들어가는 의존성 48개. 전부 버전 고정 |
| `build.py` | linux aarch64 / Python 3.13 휠로 `build/appsignals-mcp.zip` 생성, 크기와 sha256 출력 |
| `template.yaml` | 실행 역할, 런타임, 로그 그룹, (선택) Gateway 역할 정책과 Gateway 타깃 |
| `deploy.sh` | 빌드 → 아티팩트 버킷 업로드 → change set 생성·실행 |
| `smoke.py` | 로컬 서버 또는 런타임을 JSON-RPC로 점검하는 클라이언트 |
| `calls-sample.json` | `smoke.py`에 넘기는 호출 목록: 예제 서비스 3개에 대한 허용 호출과, 범위 규칙마다 거부되어야 하는 호출 |
| `tests/` | AWS·네트워크 없이 도는 pytest. 입력은 `tests/shapes.py`와 `tests/fixtures/`의 합성 데이터 |

## 빌드와 배포

사전 조건은 `<ENV_NAME>-bootstrap`(아티팩트 버킷)과 `<ENV_NAME>-gateway`(Gateway) 스택입니다. 스택 이름은 `<ENV_NAME>-appsignals-mcp`입니다. 다른 배포 스크립트와 같이 프로필·리전을 명시하고, `EXPECTED_AWS_ACCOUNT`와 `EXPECTED_AWS_ROLE`을 지정하면 변경 전에 대상 계정과 역할을 다시 검사합니다.

```bash
export AWS_PROFILE=<배포용-프로필>
export AWS_REGION=<배포-리전>
export EXPECTED_AWS_ACCOUNT=<12자리-계정-ID>
export EXPECTED_AWS_ROLE=<배포-역할-이름>
export ENV_NAME=<AI-스택-접두사>
export APP_SIGNALS_ENVIRONMENT=eks:<cluster>/<namespace>   # 도구가 다룰 수 있는 환경 (여러 개는 쉼표로 구분)

bash ai-agent/appsignals-mcp/deploy.sh plan   # change set 내용만 출력하고 버립니다
bash ai-agent/appsignals-mcp/deploy.sh        # 런타임 + 실행 역할 + 로그 그룹
```

`APP_SIGNALS_EXCLUDED_PATHS`(선택)는 스택 파라미터 `ExcludedOperationPaths`로 넘어갑니다. 변수를 주지 않으면 스택의 현재 값을 유지하고, 스택에 값이 없으면(새 스택, 이 파라미터가 생기기 전에 만든 스택) 기본값 `/chaos`를 넘깁니다. 제외를 끄려면 `none`을 명시합니다.

`APP_SIGNALS_ENVIRONMENT`는 스택 파라미터 `AllowedEnvironments`로 넘어갑니다. 새 스택에서는 반드시 지정해야 합니다. 이미 있는 스택에서 변수를 주지 않으면 스택의 현재 값을 유지하고, 스택에 값이 없으면(이 파라미터가 생기기 전에 만든 스택) 빌드 전에 멈춥니다. 워크플로 빌드의 `APP_SIGNALS_ENVIRONMENT`와 같은 값을 씁니다.

스택을 처음 만들 때의 기본값(`ENABLE_GATEWAY_TARGET=false`)은 런타임, 실행 역할, 로그 그룹만 만듭니다. Gateway와 Harness에는 영향이 없습니다. 이미 있는 스택에서 변수를 주지 않으면 스택의 현재 값을 유지합니다. 타깃을 켠 뒤 변수 없이 다시 배포해도 타깃이 지워지지 않으며, 타깃을 없애려면 `ENABLE_GATEWAY_TARGET=false`를 명시합니다. `plan`도 패키지를 빌드해 아티팩트 버킷에 올리고(같은 키가 없을 때) change set을 만들었다가 지웁니다. Gateway에 연결할 때는 같은 스크립트에 변수 하나를 더합니다.

```bash
ENABLE_GATEWAY_TARGET=true bash ai-agent/appsignals-mcp/deploy.sh plan   # 추가될 리소스 확인
ENABLE_GATEWAY_TARGET=true bash ai-agent/appsignals-mcp/deploy.sh
```

이때 추가되는 리소스는 두 개입니다. 기존 Gateway 역할에 붙는 인라인 정책 `invoke-appsignals-mcp-runtime`(이 런타임에 대한 `bedrock-agentcore:InvokeAgentRuntime`)과 Gateway 타깃 `appsignals`입니다. 인라인 정책은 Gateway 스택 밖에서 붙이므로 Gateway 스택의 drift 검사에 표시됩니다. 타깃이 만들어지면 Harness의 `@dbops` 허용 목록을 쓰는 호출(콘솔 후속 질문 등)에 새 도구 정의가 함께 실립니다. 켜기 전에 허용 목록을 어떻게 둘지 정해야 합니다.

`deploy.sh`는 zip의 sha256 앞 12자를 S3 키(`appsignals-mcp/code/appsignals-mcp-<sha12>.zip`)에 넣습니다. 코드나 의존성이 바뀌면 키가 바뀌고 런타임 버전이 올라갑니다. `DEFAULT` 엔드포인트는 항상 최신 버전을 가리킵니다. 타깃이 이미 있을 때 패키지만 바뀌면 타깃 속성은 그대로이므로, 스크립트가 `synchronize-gateway-targets`를 호출해 도구 목록을 다시 읽게 합니다.

빌드만 하려면 pip이 있는 Python 3.13으로 `python build.py`를 실행합니다. AWS 접근은 없고 PyPI에서 대상 플랫폼 휠을 내려받습니다. 같은 머신에서 두 번 빌드해 같은 sha256이 나오는 것을 확인했습니다. 다른 머신 사이의 동일성은 확인하지 않았습니다.

## 점검과 시험

```bash
# 오프라인 시험. requirements.txt 의 패키지가 없는 환경에서는 서버를 띄우는 시험이 SKIP 으로 표시됩니다
cd ai-agent/appsignals-mcp && <python> -m pytest -q tests

# 로컬 실행 (조회 호출만 발생). 워크스테이션에서는 반드시 127.0.0.1 로 띄웁니다
AWS_PROFILE=<profile> APPSIGNALS_REGION=<region> APPSIGNALS_ALLOWED_ENVIRONMENTS=eks:<cluster>/<namespace> \
  APPSIGNALS_ACCOUNT_ID=<12자리-계정-ID> MCP_HOST=127.0.0.1 <python> main.py
APP_SIGNALS_ENVIRONMENT=eks:<cluster>/<namespace> <python> smoke.py --url http://127.0.0.1:8000/mcp --calls calls-sample.json

# 배포된 런타임 직접 호출 (SigV4, Gateway 를 거치지 않음)
AWS_PROFILE=<profile> AWS_REGION=<region> ENV_NAME=<env> APP_SIGNALS_ENVIRONMENT=eks:<cluster>/<namespace> \
  <python> smoke.py --stack --calls calls-sample.json --out <증적-디렉터리>
```

`smoke.py`는 `initialize`(2025-03-26, 2025-06-18), `tools/list`, `tools/call`을 차례로 보내고 다음을 확인합니다. 하나라도 어긋나면 종료 코드가 1입니다.

- 도구 목록이 `tool_policy.py`와 같고 정의가 24,000바이트 이하인지
- 호출마다 `isError`가 기대와 같은지, 실패 결과에 `APPSIGNALS_TOOL_ERROR`가 있는지, `expect_text`가 들어 있는지
- 결과에 12자리 계정 ID, 사설 IPv4 주소, RDS·ElastiCache 엔드포인트가 남아 있지 않은지
- 결과(성공·실패 모두)와 도구 정의에 제어 요청(제외 오퍼레이션)이 보이지 않는지. 제외 경로는 서버와 같은 환경변수 `APPSIGNALS_EXCLUDED_OPERATION_PATHS`로 정하고 없으면 `/chaos`입니다. 서버가 마지막에 가린 자국(`<excluded-operation>`)이 있으면 종료 코드는 바꾸지 않고 `warnings`에 남깁니다
- `find_traces` 결과의 키 순서와 `root_cause_summary`가 끝나는 위치(1,100 이하)
- `query_service_metrics`의 "Recent Values" 마지막 시각을 UTC로 읽었을 때 조회 구간(최근 `hours`시간) 안인지

`calls-sample.json`의 인자에는 자리표시자를 쓸 수 있습니다. `{{now}}`·`{{now-30m}}`·`{{now-3h}}`(UTC 시각), `{{environment}}`(환경변수 `APP_SIGNALS_ENVIRONMENT`), `{{trace_ids}}`(앞선 `find_traces`가 돌려준 ID 2개까지), `{"$json": ...}`(JSON 문자열 인자)입니다. 허용 환경 밖의 trace를 거부하는지는 그런 trace의 ID가 있어야 볼 수 있고, 이 서버로는 그 ID를 찾을 수 없습니다. 다른 방법으로 얻은 ID를 `SMOKE_FOREIGN_TRACE_ID`에 넣으면 그 호출이 실행되고, 없으면 건너뜁니다. `audit_services`와 `audit_service_operations`는 계측된 서비스에서 검증되지 않아 결과가 기대와 달라도 `warnings`에만 남깁니다(`"blocking": false`). `get_slo`와 `audit_slos`는 거부되는 호출만 들어 있습니다(예제 SLO는 이 점검 뒤에 만듭니다). 제어 오퍼레이션을 이름으로 가리키는 호출 두 건(`get_endpoint_performance`의 `operation`, `audit_service_operations`의 대상)은 거부되어야 하는 호출입니다. `get_endpoint_performance`를 `hours: 24`로 부르는 두 건은 이 확인을 위한 것입니다. 제어 요청은 시나리오를 돌릴 때만 생기므로(시나리오 전의 점검 결과에는 제어 오퍼레이션이 하나도 없었습니다), 제외가 실제로 동작하는지는 최근 24시간 안에 시나리오를 돌린 환경에서 점검해야 드러납니다. 그때 같은 구간의 `ListServiceOperations` 원본이나 콘솔 릴리스 전의 오퍼레이션 표에는 `/chaos` 오퍼레이션이 있고 점검 결과에는 없어야 합니다.

`summary.json`의 `calls`에는 실제로 보낸 호출만 들어갑니다. `label`은 `call-<도구>-<그 도구의 몇 번째 호출인지>`라서 호출마다 다르고, `requests`의 같은 `label`(소요 시간)과 짝이 맞습니다. 건너뛴 호출은 `skipped`에 `label`과 사유로 따로 남습니다. 호출 목록이 `{{environment}}`를 쓰는데 `APP_SIGNALS_ENVIRONMENT`가 없으면 요청을 보내기 전에 종료 코드 2로 멈춥니다.

## 세션과 지연

AgentCore Runtime은 응답마다 `Mcp-Session-Id`를 돌려줍니다. 클라이언트가 그 값을 다음 요청에 다시 보내면 같은 microVM이 처리하고, 보내지 않으면 요청마다 새 microVM이 뜹니다. `X-Amzn-Bedrock-AgentCore-Runtime-Session-Id`만 보내는 것으로는 재사용되지 않았습니다.

2026-11-17에 한 환경(ap-northeast-2)에서 런타임을 직접 호출해 잰 값입니다. Gateway를 거친 값이 아니고, 환경 결속을 넣기 전의 패키지로 잰 값입니다(환경 결속은 허용 서비스 목록을 60초에 한 번, `get_xray_trace`마다 `BatchGetTraces`를 한 번 더 읽습니다).

| 경우 | 요청 수 | 소요 시간 |
|---|---|---|
| 새 세션(`Mcp-Session-Id` 없음) | 10 | 3.9 ~ 4.7초 |
| 세션 재사용, `initialize`·`tools/list` | 2 | 0.17초 |
| 세션 재사용, 도구 호출 (`audit_service_operations` 제외) | 60 | 0.07 ~ 0.88초 |
| 세션 재사용, `audit_service_operations` (서비스 91개를 훑은 뒤 대상 없음으로 실패) | 3 | 6.37 ~ 6.63초 |

Gateway가 타깃을 호출할 때 `Mcp-Session-Id`를 유지하는지는 확인하지 않았습니다. 유지하지 않으면 도구 호출마다 약 4초가 더해지고 호출 수만큼 microVM 세션이 생깁니다(유휴 5분 뒤 정리).

## 실행 역할

`template.yaml`의 `McpRole`은 위 표의 API와 런타임 자체 로그 쓰기만 허용합니다. 쓰기 액션과 S3·Logs 조회 권한은 없습니다. 액션 목록은 `tool_policy.role_actions()`(노출 도구 + `find_traces` + `AUDIT_SUPPORTING_ACTIONS` + 자기 로그 쓰기, 20개)와 정확히 같아야 하고 `tests/test_template.py`가 대조합니다. 이 읽기 API들은 리소스 단위로 좁힐 수 없어 `Resource`는 `"*"`입니다. 조회 범위는 위의 환경 결속이 묶습니다.

- 런타임 패키지를 읽는 `s3:GetObject`는 실행 역할에 필요하지 않았습니다(생성과 버전 갱신 모두 권한 없이 성공).
- 로그 그룹은 스택이 만듭니다(보존 30일). 실행 역할에 `logs:CreateLogGroup`을 주지 않으면 서비스가 로그 그룹을 만들지 않고, 로그 권한이 전혀 없어도 런타임은 동작하지만 로그가 남지 않습니다.
- `AuditSupportingRead` 문(`tool_policy.AUDIT_SUPPORTING_ACTIONS`: `BatchGetServiceLevelObjectiveBudgetReport`, `cloudwatch:GetMetricData`, `cloudwatch:ListMetrics`)은 현재 노출 도구가 직접 호출하지 않습니다. `ListAuditFindings`가 호출자 권한으로 읽을 가능성에 대비한 것이며 필요 여부는 확인하지 않았습니다.
- `audit_*`의 `trace`, `log`, `top_contributor` 감사가 실행 역할에 추가 권한(X-Ray, Logs)을 요구하는지는 계측된 서비스가 없어 확인하지 못했습니다. 계측된 서비스가 생기면 관리자 권한의 결과와 비교해야 합니다.

## 삭제 순서

이 스택은 `<ENV_NAME>-GatewayId`(타깃을 켠 경우)와 `<ENV_NAME>-ArtifactsBucket` Export를 참조합니다. Gateway 스택과 기반 스택보다 먼저 지웁니다.

1. `bash ai-agent/appsignals-mcp/deploy.sh cleanup` — 타깃, Gateway 역할의 인라인 정책, 런타임, 실행 역할, 로그 그룹이 함께 지워집니다.
2. 아티팩트 버킷의 `appsignals-mcp/` 객체는 남습니다. 필요하면 따로 지웁니다(버전 관리 버킷).
3. 그 다음에 `workflow` → `executor`·`harness` → `gateway` → `bootstrap` 순으로 기존 절차를 따릅니다.

## 상위 패키지를 올릴 때

도구 이름·설명·스키마가 버전마다 달라집니다(0.1.x의 `get_service_detail`, `query_sampled_traces` 등은 0.2.1에 없습니다).

1. `requirements.txt`의 고정 버전을 바꾸고 `python build.py`로 설치 결과와 목록이 맞는지 확인합니다.
2. `tests/`를 돌립니다. 도구 목록이 달라졌으면 `tool_policy.py`에 새 이름을 노출 또는 제거로 분류하고, 실제 호출 API를 실행 역할과 맞춥니다. 노출하는 도구에는 설명(`DESCRIPTIONS`)과 환경 결속 규칙(`Scope`)을 함께 추가해야 합니다. 둘 중 하나라도 없으면 서버가 시작하지 않습니다. 상위 함수의 인자 이름이나 서비스를 찾는 방식이 바뀌었는지도 확인합니다(규칙은 인자 이름에 의존합니다).
3. 배포 후 `smoke.py`로 런타임을 확인합니다. 타깃이 켜져 있으면 `deploy.sh`가 타깃을 다시 동기화합니다.

## 알려진 제약

- 제어 요청 제외가 닿지 않는 곳이 있습니다.
  - `query_service_metrics`의 서비스 단위 지표(Latency, Fault, Error)는 Application Signals가 서비스의 모든 요청을 합쳐 만든 값이라 제어 요청을 빼낼 수 없습니다. 오퍼레이션 이름은 나오지 않지만 요청 수(`SampleCount`)와 평균에는 제어 요청이 들어 있습니다. 크기는 한 번 읽은 값으로만 압니다. 2026-11-18 00:25~01:25Z(첫 시나리오의 뒤쪽 약 7분과 두 번째 시나리오 전체가 든 한 시간)에 콘솔의 오퍼레이션 표에서 `order-api`는 요청 19,704건 가운데 제어 요청이 244건(1.2%), `payment-service`는 6,759건 가운데 209건(3.1%), `inventory-service`는 9,090건 가운데 6건이었습니다. 제어 요청의 p99는 4.8 ms 이하였고 fault는 0건이었습니다. 그만큼 서비스 단위의 평균 지연과 fault 비율(`Average`)이 낮게 나옵니다.
  - 주입 스위치가 서비스 안에서 돌리는 작업(잠금을 쥐는 문장 등)은 제어 "요청"이 아니라 `InternalOperation`이나 별도 trace로 계측됩니다. 이름과 URL에 제어 경로가 없어 이 규칙으로는 가려지지 않습니다. 실제로 그렇게 보이는지는 확인하지 않았습니다.
  - X-Ray 필터식에는 "포함하지 않음"(`CONTAINS`·`BEGINSWITH`의 부정)이 문서에 없습니다. 그래서 필터식으로는 오퍼레이션 이름이 정확히 `<메서드> <접두사>`인 trace(`GET /chaos` 등)만 빼고, 라우트 변수가 붙은 이름(`POST /chaos/:name`, `DELETE /chaos/<name>`)의 trace는 받아 온 뒤에 뺍니다. 결과는 같고, 그런 trace가 한 번에 수백 건이면 훑는 시간과 쪽수 한도를 먼저 씁니다(건수 한도 500은 쓰지 않습니다).
  - 덧붙이는 조건 `annotation[aws.local.operation] != "…"`은 문서에 있는 연산자지만, 이 계정의 X-Ray에 실제로 보내 본 적은 없습니다. 런타임을 다시 배포한 뒤 `smoke.py`의 `find_traces` 호출이 성공하는지로 확인합니다. 값이 여러 개인 annotation에 `!=`가 어떻게 적용되든 결과는 받아 온 뒤의 검사가 정합니다.
  - 경로가 아닌 모양으로 적힌 언급(예: 예외 문장 속의 낱말 "chaos")은 가리지 않습니다. 접두사는 URL 경로로만 맞춥니다.
  - `list_slos`·`get_slo`는 제어 오퍼레이션에 건 SLO를 목록에서 빼지 않습니다(오퍼레이션 이름만 가립니다). 예제에는 그런 SLO가 없습니다.
- 이 폴더의 최종 코드는 오프라인 시험과, 워크스테이션에서 띄운 로컬 서버의 읽기 전용 호출로만 확인했습니다. 런타임에 배포한 상태, Gateway 타깃, 계측된 예제 서비스에 대한 지표·감사·SLO 도구의 정상 경로는 확인하지 않았습니다.
- 상위 스키마의 선택 인자 18개는 `anyOf: [..., null]`과 `default: null` 형태입니다. Gateway가 이 스키마를 그대로 받아들이는지는 타깃을 만들어 봐야 압니다.
- 스키마의 인자 설명은 상위 그대로라서 와일드카드를 쓸 수 있다고 적힌 곳이 있습니다(`audit_*`의 대상 인자, `get_group_dependencies.group_name`). 도구 설명에는 거부된다고 적었습니다.
- `query_service_metrics`와 `get_endpoint_performance`는 "최근 N시간"만 받습니다. 지난 장애 구간을 지정할 수 없습니다. `query_service_metrics`는 `extended_statistic`을 받지만 백분위 값을 출력하지 않습니다(상위 코드의 동작).
- `query_service_metrics`는 같은 이름의 서비스가 허용 환경 밖에도 있으면(최근 24시간) 거부합니다. 같은 계정·리전의 다른 클러스터에 이름이 같은 예제 서비스(`order-api` 등)가 떠 있으면 이 도구는 세 서비스 모두에서 실패하고, 지표 근거는 `get_endpoint_performance`로만 얻을 수 있습니다. 2026-11-18에 이 계정의 서비스 91개 가운데 세 이름과 겹치는 것은 없었습니다. 예제를 올리기 전에 다시 확인합니다.
- `get_xray_trace`의 범위 판단은 세그먼트 문서의 `aws.local.environment` annotation에 의존합니다. 이 계정의 다른 클러스터가 2026-11-13에 남긴 trace에서는 annotation이 세그먼트에 있는 것을 확인했고, 허용 환경을 다른 값으로 둔 로컬 서버가 그 trace를 거부하는 것도 확인했습니다(2026-11-18, 1건). 예제 서비스가 올라갈 클러스터의 trace는 확인하지 않았습니다. annotation이 없으면 모든 trace가 거부됩니다.
- `get_group_dependencies`는 그룹 이름·값·식별자가 허용 환경 값과 같은(대소문자 무시) 서비스를 모읍니다. 다른 환경의 서비스가 태그로 같은 값을 그룹에 달았다면 함께 나옵니다.
- 결과에 다른 계정의 ID가 키나 ARN 밖에 맨 숫자로 들어 있으면 가리지 못합니다. 화면이나 문서에 옮길 때 다시 확인합니다.
- X-Ray trace는 샘플링됩니다. 장애 요청이 모두 저장되지는 않습니다.
