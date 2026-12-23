# Application Signals 운영 안내 (AI 장애 대응)

**한국어** | [English](APPLICATION_SIGNALS_en.md)

통합 콘솔의 "AI 장애 대응"에서 Application Signals 화면을 쓰고, 계측된 애플리케이션 서비스를 대상으로 AI 조사를 시작하기 위한 배포·확인·정리 절차입니다.

이 저장소에는 예제 서비스와 장애 시나리오가 없습니다. 조회 화면은 클러스터가 보고하는 서비스를 그대로 보여 주고, AI 조사는 조사 대상으로 등록한 서비스에만 시작할 수 있습니다.

**통합 콘솔에서는 화면에서 켭니다.** "AI 장애 대응 › AI 스택 배포" 마법사 3단계의 **서비스 조사 (선택)** 를 켜고 네임스페이스와 서비스를 고른 뒤 배포하면, 배포 작업이 아래 4절(MCP 런타임, 점검, Gateway 대상)과 5절(워크플로의 애플리케이션 분기), 3절(조사 대상 서비스 목록)을 한 번에 합니다. 워크스테이션에서 실행할 것은 없습니다. 순서와 조건은 [AI 스택 배포 안내 9절](AI_STACK_DEPLOYER_ko.md#9-서비스-조사-application-signals-mcp-스택)에 있습니다. 애드온 설치와 앱 등록은 그 전에 [설치 · 배포] 메뉴에서 합니다.

아래 3~5절은 **워크스테이션에서 손으로 하는 절차**입니다. 통합 콘솔 없이 AI 스택을 배포한 환경이거나, 단계마다 직접 확인하며 진행하려는 경우에 씁니다. 두 방법을 섞지 않습니다: 워크스테이션에서 만든 `<ENV>-appsignals-mcp` 스택이 있으면 콘솔의 서비스 조사 스위치는 켜지지 않습니다. 콘솔이 만든 스택은 콘솔의 배포로만 바꾸고, 워크스테이션의 `deploy.sh`를 실행하지 않습니다(콘솔은 CloudFormation 전용 역할과 자기 배포 기록으로 그 스택이 자기 것인지 가립니다).

> **이 문서의 상태.** 3~5절의 워크스테이션 명령은 오프라인 테스트([9. 오프라인 테스트](#9-오프라인-테스트))로 확인한 것입니다. 이 순서 그대로 실제 환경에서 처음부터 끝까지 실행해 확인하지는 않았습니다.

## 1. 구성 요소

| 구성 요소 | 하는 일 | 위치 | 필요한 때 |
|---|---|---|---|
| 콘솔 화면 | "애플리케이션 (Application Signals)": 서비스 · 의존성 · SLO · 트레이스, 서비스 조사 시작 | `ai-agent/console/` | 항상 (조회는 AI 스택 없이 동작) |
| 애드온 · 앱 등록 | 클러스터에 CloudWatch Observability add-on 설치, 워크로드에 계측 주석 지정 | 콘솔 [설치 · 배포] → [애드온 설치], [앱 등록 (Application Signals)] (`installer/app-signals/`) | 서비스가 지표를 보고하게 하려면 |
| MCP 서버 | AgentCore Runtime 위의 Application Signals 조회 도구 12개. Gateway 대상 이름 `appsignals`. 통합 콘솔에서는 AI 스택 배포의 "서비스 조사"가 만듭니다 | `ai-agent/appsignals-mcp/` | AI 조사 |
| 워크플로 | 같은 상태 머신에 애플리케이션 분기(`App*` 상태). 대상 ID는 `svc-<서비스>` | `ai-agent/workflow/` | AI 조사 |

그대로 두는 것:

- DB 인시던트의 상태·프롬프트·허용 도구. 애플리케이션 분기는 `RouteIntake`에 규칙 하나를 더해 갈라지고, 계획·승인·실행 단계에는 도달하지 않습니다. 원인을 찾으면 결과는 권고(`Recommendation only`)이고, 그 밖에는 `Healthy`, `Data insufficient`, `Escalate` 가운데 하나입니다.
- Gateway 스택과 기존 대상 `diag`, Harness, Executor, Bootstrap 스택.

같이 알아 둘 점:

- 워크플로의 단계·승인·세션 조회 Lambda 세 개는 코드 묶음 하나를 같이 씁니다. 워크플로를 배포하면 셋 다 새 묶음으로 바뀝니다.
- Application Signals가 알려 주는 것은 호출이 **어디서** 실패했는지까지입니다. DB 내부 원인은 보고서가 가리키는 DB 조사에서 확인합니다.
- 조사 결과의 언어는 조사를 시작한 사람의 화면 언어(한국어 또는 영어)를 따릅니다.

## 2. 조회 화면

콘솔에 EKS 클러스터 이름이 설정되어 있으면 동작합니다 (통합 콘솔: 스택 파라미터 `EksClusterName`, 로컬 실행: `DBOPS_EKS_CLUSTER`). 통합 콘솔에서 이 값이 비어 있으면 이 콘솔의 설치 마법사가 배포한 EKS를 씁니다. 그 클러스터에서 Application Signals 지표를 보고하는 서비스가 네임스페이스와 관계없이 모두 목록에 나옵니다.

서비스가 보이지 않으면 콘솔 [설치 · 배포] → [애드온 설치]에서 Application Signals를 설치하고, [앱 등록 (Application Signals)]에서 계측할 워크로드에 언어를 지정합니다. 요청이 들어오기 시작하고 5~10분 뒤에 보입니다.

값이 수집되지 않은 항목은 0이 아니라 "수집 없음"으로 표시됩니다.

## 3. 조사 대상 서비스 등록

AI 조사는 `ai-agent/workflow/app_services.json`에 적은 서비스에만 시작할 수 있습니다. 콘솔과 워크플로 빌드가 같은 파일을 읽습니다. 저장소의 기본값은 빈 목록입니다. 통합 콘솔에서 서비스 조사를 켜고 배포한 환경은 이 파일을 손으로 고치지 않습니다. 배포 작업이 작업 사본의 목록을 채워 빌드하고, 콘솔은 상태 디렉터리에 적어 둔 목록을 읽습니다.

```json
{"version": 1, "namespace": "<네임스페이스>", "target_prefix": "svc-",
 "services": [
  {"name": "<서비스 이름>", "depends_on": ["<이 서비스가 부르는 다른 등록 서비스>"], "stores": ["<쓰는 데이터 저장소 설명>"]}
 ]}
```

- `namespace`: 서비스가 있는 Kubernetes 네임스페이스 하나. `APP_SIGNALS_ENVIRONMENT`(`eks:<클러스터>/<네임스페이스>`)의 네임스페이스와 같아야 합니다.
- `name`: Application Signals에 보이는 서비스 이름. `svc-`를 붙인 대상 ID가 영문·숫자·하이픈 63자 이내여야 합니다.
- `depends_on`, `stores`: 조사 프롬프트에 "선언된 구성"으로 전달되는 참고 정보입니다. 측정값이 아니며, 에이전트는 도구로 확인한 뒤에만 인용합니다. 비워 둘 수 있습니다.

목록을 바꾼 뒤에는 워크플로를 다시 빌드·배포하고([5. 워크플로](#5-워크플로)), 콘솔 릴리스를 다시 만들어 올립니다. 목록이 비어 있는 동안:

- 조회 화면은 그대로 동작합니다. 서비스 상세의 [이 서비스 조사 시작]은 "이 서비스는 조사 대상으로 등록되어 있지 않습니다"라는 사유와 함께 비활성입니다.
- `APP_SIGNALS_ENVIRONMENT`를 준 워크플로 빌드는 멈춥니다. 빈 목록으로 빌드하면 애플리케이션 분기가 조용히 빠지기 때문입니다.

## 4. MCP 런타임과 Gateway 대상

런타임을 먼저 배포하고 대상은 나중에 켭니다.

```bash
export APP_SIGNALS_ENVIRONMENT=eks:<클러스터>/<네임스페이스>
ENABLE_GATEWAY_TARGET=false bash ai-agent/appsignals-mcp/deploy.sh
python ai-agent/appsignals-mcp/smoke.py --stack --calls <호출 목록 파일> --out <저장소 밖의 디렉터리>
```

`APP_SIGNALS_ENVIRONMENT`는 도구가 다룰 수 있는 환경이고(여러 개는 쉼표로 구분), 새 스택에는 반드시 줘야 합니다. `calls-sample.json`은 호출 목록의 형식을 보여 주는 예시입니다. 서비스 이름을 등록한 서비스로 바꾼 사본을 만들어 씁니다. 확인할 것: 도구 12개, 허용한 호출은 성공하고 허용 환경 밖을 가리키는 호출은 `APPSIGNALS_TOOL_ERROR`로 거부, 결과에 계정 ID·사설 주소·DB 호스트 이름이 없음.

```bash
ENABLE_GATEWAY_TARGET=true bash ai-agent/appsignals-mcp/deploy.sh plan
ENABLE_GATEWAY_TARGET=true bash ai-agent/appsignals-mcp/deploy.sh
python ai-agent/gateway/test_gateway.py list
```

`plan`은 추가되는 리소스가 대상과 역할 정책 두 개뿐인지 보여 줍니다. `ENABLE_GATEWAY_TARGET`를 주지 않고 다시 배포하면 스택의 현재 값을 유지합니다. 대상을 없애려면 `false`를 명시합니다. 나머지 옵션은 [appsignals-mcp/README.md](appsignals-mcp/README.md)에 있습니다.

런타임을 고치는 변경 집합에는 `Modify McpLogGroup`이 `Replacement=Conditional`로 함께 나옵니다. 로그 그룹 이름이 런타임 ID로 만들어지기 때문입니다. 런타임이 교체되지 않으면(`McpRuntime`이 `Modify`, `Replacement=False`) 로그 그룹도 그대로 남습니다. 런타임이 교체되는 변경 집합은 실행하지 않습니다.

## 5. 워크플로

```bash
export APP_SIGNALS_ENVIRONMENT=eks:<클러스터>/<네임스페이스>
bash ai-agent/workflow/deploy.sh
```

`build.py`는 `APP_SIGNALS_ENVIRONMENT`가 있을 때만 `svc-*` 대상과 애플리케이션 분기를 넣습니다. **이 변수 없이 워크플로를 다시 배포하면 분기가 조용히 빠집니다**(`deploy.sh`가 항상 다시 빌드합니다). 빠진 상태에서는 콘솔의 서비스 조사가 `workflow_not_ready`로 답합니다.

배포 뒤 두 건으로 확인합니다.

1. 콘솔에서 DB 조사 한 건을 시작합니다. 실행 이력이 `RouteIntake → HealthCheck`로 가고 `App*` 상태에 들어가지 않아야 합니다.
2. 등록한 서비스의 상세 화면에서 [이 서비스 조사 시작]을 누릅니다. `appsignals___` 도구만 쓰고, 이상이 없는 서비스라면 `Healthy` 또는 `Data insufficient`로 끝나야 합니다.

## 6. 스위치

| 스위치 | 위치 | 바꾸는 방법 |
|---|---|---|
| 조회 화면의 클러스터 | 콘솔 스택 파라미터 `EksClusterName` (로컬: `DBOPS_EKS_CLUSTER`). 비어 있으면 설치 마법사가 배포한 EKS | 콘솔 스택 갱신 |
| 조사 대상 서비스 | `ai-agent/workflow/app_services.json` (통합 콘솔의 서비스 조사: 마법사에서 고른 서비스) | 파일 수정 → 워크플로 배포, 콘솔 릴리스 (통합 콘솔: 마법사에서 바꿔 다시 배포) |
| Gateway 대상 `appsignals` | MCP 스택 파라미터 `EnableGatewayTarget` | `ENABLE_GATEWAY_TARGET=true\|false bash ai-agent/appsignals-mcp/deploy.sh` |
| 애플리케이션 분기 | 워크플로 빌드 변수 `APP_SIGNALS_ENVIRONMENT` | 변수를 준 채 `bash ai-agent/workflow/deploy.sh` |
| 조사 근거에서 뺄 제어 경로 | MCP 스택 파라미터 `ExcludedOperationPaths` (런타임 환경 변수 `APPSIGNALS_EXCLUDED_OPERATION_PATHS`) | `APP_SIGNALS_EXCLUDED_PATHS=<경로> bash ai-agent/appsignals-mcp/deploy.sh`. 기본값은 `/chaos`. 빼지 않으려면 `none`. 통합 콘솔의 배포는 이 값을 넘기지 않습니다(새 스택은 기본값, 있는 스택은 현재 값) |

## 7. 화면이 비어 있거나 조사가 시작되지 않을 때

| 보이는 것 | 뜻 | 확인할 곳 |
|---|---|---|
| 모니터링 클러스터가 선택되지 않았습니다 | 콘솔에 EKS 클러스터 이름이 없음 | 콘솔 스택 파라미터 `EksClusterName` |
| 아직 보고된 서비스가 없습니다 | 그 클러스터에서 지표를 보고하는 서비스가 없음 | 애드온 설치, 앱 등록, 서비스에 요청이 있는지 |
| [이 서비스 조사 시작] 비활성: 이 서비스는 조사 대상으로 등록되어 있지 않습니다 | 조사 대상 목록에 없는 서비스이거나 네임스페이스가 다름 | 통합 콘솔: [AI 스택 배포] 마법사의 서비스 조사. 워크스테이션: [3. 조사 대상 서비스 등록](#3-조사-대상-서비스-등록) |
| [이 서비스 조사 시작] 비활성: AI 에이전트가 아직 구성되지 않았습니다 | AI 스택이 없음 | 콘솔 [AI 스택 배포] |
| 서비스 조사: `workflow_not_ready` | 워크플로에 애플리케이션 분기가 없음 | [5. 워크플로](#5-워크플로) |
| 조사 결과에 `APPSIGNALS_TOOL_ERROR` | 도구 호출이 거부되거나 실패 (허용 환경 밖, 시간 범위 초과 등) | 인시던트의 도구 호출 내용, 런타임 로그 |

## 8. 정리

순서에 주의합니다. **Gateway 대상을 없애거나 MCP 스택을 지우기 전에 워크플로에서 애플리케이션 분기를 먼저 뺍니다.** 그렇지 않으면 `App*` 상태가 없어진 도구를 부릅니다. 통합 콘솔의 서비스 조사로 만든 환경에서는 마법사에서 서비스 조사를 끄고 다시 배포하면 콘솔이 1~2번을 이 순서로 합니다(AI 스택을 제거할 때는 MCP 스택을 맨 먼저 지웁니다). 아래 표는 워크스테이션에서 만든 환경의 절차입니다.

| # | 하는 일 | 방법 |
|---|---|---|
| 1 | 워크플로에서 애플리케이션 분기 빼기 | `APP_SIGNALS_ENVIRONMENT` 없이 `bash ai-agent/workflow/deploy.sh`. 이후 콘솔의 서비스 조사는 `workflow_not_ready`로 답합니다 |
| 2 | MCP 대상과 스택 삭제 — **Gateway·Bootstrap 스택보다 먼저** | `ENABLE_GATEWAY_TARGET=false bash ai-agent/appsignals-mcp/deploy.sh`, 이어서 `bash ai-agent/appsignals-mcp/deploy.sh cleanup` |
| 3 | 아티팩트 버킷의 `appsignals-mcp/` 아래 객체 삭제 | 아래 명령 |
| 4 | (선택) 애드온 제거 | 콘솔 [설치 · 배포] → [애드온 설치] |

2번을 건너뛰고 Gateway나 Bootstrap 스택을 지우면 MCP 스택이 그 스택의 Export를 참조하고 있어 삭제가 막힙니다.

아티팩트 버킷은 버전 관리가 켜져 있으므로 접두사 아래의 **모든 버전과 삭제 마커**를 지워야 실제로 비워집니다. 버킷 이름은 `<ENV_NAME>-ArtifactsBucket` Export에서 읽습니다.

```bash
BUCKET=$(aws cloudformation list-exports --query "Exports[?Name=='$ENV_NAME-ArtifactsBucket'].Value" --output text)
aws s3api list-object-versions --bucket "$BUCKET" --prefix appsignals-mcp/ --query '{Objects: [Versions, DeleteMarkers][][].{Key: Key, VersionId: VersionId}}' --output json > <저장소 밖>/appsignals-mcp-versions.json
aws s3api delete-objects --bucket "$BUCKET" --delete "file://<저장소 밖>/appsignals-mcp-versions.json"
```

목록 파일을 먼저 열어 키가 모두 `appsignals-mcp/`로 시작하는지 확인한 뒤 삭제합니다. `Objects`가 빈 목록이면 삭제 명령을 실행하지 않습니다. 한 번에 지울 수 있는 객체는 1,000개까지이므로 넘으면 나누어 반복합니다.

남는 것: Application Signals가 이미 모은 지표와 X-Ray 트레이스(30일), 애플리케이션 인시던트의 Journal 기록, 콘솔 화면(서비스가 없으면 빈 상태를 보여 줍니다).

## 9. 오프라인 테스트

모듈 이름이 제품끼리 겹치므로 묶음마다 **별도 프로세스**로 실행합니다.

| 묶음 | 명령 (저장소 루트에서) |
|---|---|
| 워크플로 | `cd ai-agent/workflow && python -m pytest tests -q` |
| 콘솔 | `cd ai-agent/console && python -m pytest tests -q` |
| 프런트엔드 | `cd ai-agent/console/web && npm ci && npm test && npm run build` |
| 콘솔 호스트 | `python -m pytest unified-console/host/tests -q` (`CFN_GUARD`에 cfn-guard 경로를 주면 guard 규칙도 실행) |
| MCP 서버 | `cd ai-agent/appsignals-mcp && python -m pytest tests -q` |
| 애드온 스크립트 | `python installer/scripts/tests/app_signals_wiring_test.py`, `cd installer/app-signals/rca && python -m pytest tests -q` |
