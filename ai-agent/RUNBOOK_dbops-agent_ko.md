# AI DBOps 에이전트 (Step Functions + AgentCore Harness) 실행 가이드

**한국어** | [English](RUNBOOK_dbops-agent_en.md)

워크스테이션에서 AI 스택을 배포하고, 로컬 콘솔로 조사·승인·검증을 시험하는 절차입니다. 스택 이름은 `<ENV_NAME>-…`이고 `ENV_NAME`의 기본값은 `dbops-agent`입니다. 아래 표와 명령은 기본값으로 적었습니다.

통합 콘솔에서는 **AI 장애 대응 › AI 스택 배포** 화면이 같은 스크립트를 실행합니다. 그 절차는 [AI 스택 배포 안내](AI_STACK_DEPLOYER_ko.md)에 있습니다. 기존 DB·AMP에 연결할 때의 변수는 [기존 모니터링 인프라에 AI 연결](EXISTING_INFRASTRUCTURE.md)에 있습니다.

## 1. 구성

| 폴더 | 스택 | 내용 |
|---|---|---|
| `bootstrap/` | `dbops-agent-bootstrap` | 아티팩트 버킷, 에이전트 SG, DB 계정 시크릿(쓰는 엔진의 것. 세 엔진이면 5개), DB 계정 부트스트랩 Lambda |
| `gateway/` | `dbops-agent-gateway` | 읽기 전용 진단 도구 54개(VPC Lambda `dbops-agent-diag`) + AgentCore Gateway(IAM 인증, MCP. 대상 이름 `diag`) |
| `harness-project/` | `dbops-agent-harness` | AgentCore Harness(Claude Sonnet 5 `global.anthropic.claude-sonnet-5`, 메모리 끔, Gateway 도구만 허용), 도구 예산 hook Lambda, 프롬프트(`prompts/`), 케이스 카탈로그(`catalog/`) |
| `executor/` | `dbops-agent-executor` | 승인 레코드 테이블(`dbops-agent-approvals`) + 승인된 조치만 실행하는 VPC Lambda(조치 계정으로 접속) |
| `workflow/` | `dbops-agent-workflow` | 상태 머신(`dbops-agent-incident`), 단계 Lambda, 승인 Lambda, 세션 조회 Lambda, Journal 테이블(`dbops-agent-journal`), 알림 토픽(`dbops-agent-notify`), 알람 규칙(`dbops-agent-alarm-to-incident`) |
| `appsignals-mcp/` | `dbops-agent-appsignals-mcp` (선택) | 애플리케이션 서비스 조사용 Application Signals 조회 도구 12개(AgentCore Runtime, Gateway 대상 `appsignals`). [Application Signals 운영 안내](APPLICATION_SIGNALS_ko.md) |
| `console/` | 배포 안 함 | 로컬 콘솔(127.0.0.1). 화면은 `console/web/` (React + Cloudscape, 다크/라이트, 한국어/영어). 처음 실행 시 `run.sh`가 `npm ci && npm run build`로 빌드합니다. 통합 콘솔(`unified-console/run.py`)도 이 서버를 띄웁니다. `console/aideploy/`는 통합 콘솔의 AI 스택 배포 화면입니다. |
| `evaluation/` | 배포 안 함 | 골든셋 러너 (`golden.yaml`, `run_golden.py`) |
| `production/` | 배포 안 함 | Production 준비: 운영자 역할, SCP (`production/README_ko.md`) |

흐름: Intake → Health Check(LLM 없음) → Context(토폴로지·최근 변경·과거 조사, LLM 없음) → 가설 생성 → 가설별 병렬 검증 → 반증 강제(결정론) → 판정 → Plan(도구 없음) → 정책 게이트 → **사람 승인** → Execute → 60초 후 재점검 → Verify → Report. 승인을 거치지 않고 Execute로 가는 경로는 없습니다.

실행할 수 있는 조치는 PostgreSQL(`ANALYZE`, `VACUUM (ANALYZE)`, `REINDEX INDEX CONCURRENTLY`, 세션 종료)과 MySQL(`ANALYZE TABLE`, `OPTIMIZE TABLE`, 온라인 인덱스 추가, 차단 세션 `KILL`)에만 있습니다. SQL Server와 Valkey는 진단만 합니다.

## 2. 배포 (순서대로, 모두 재실행 안전)

```bash
export AWS_PROFILE=<프로파일> AWS_REGION=<리전>
cd <저장소>/ai-agent
(cd bootstrap && ./deploy.sh)
(cd gateway && ./deploy.sh)          # .venv 생성 포함
(cd harness-project && ./deploy.sh)
(cd executor && ./deploy.sh)         # workflow 보다 먼저
(cd workflow && ./deploy.sh)
```

로컬 준비: `gateway/deploy.sh`가 만드는 `gateway/.venv`를 콘솔·스크립트·시험이 함께 씁니다(git에 없음). 콘솔 화면 빌드에 Node.js(npm)가 필요합니다.

사전 조건: Bedrock 모델 `global.anthropic.claude-sonnet-5` 사용 권한, 리전의 AgentCore(Harness·Gateway), 모니터링 인프라(설치 콘솔 또는 `installer/deploy.sh`) 배포 완료. PostgreSQL은 17 이상이어야 합니다(조치 계정에 `pg_maintain`을 줍니다).

선택 환경 변수:

- 공통: `ENV_NAME`(기본 `dbops-agent`), `INFRA_PREFIX`(기본 `integrated-db-monitoring`)
- `bootstrap`: `DB_ENGINES`(쓰는 엔진. 지정하지 않으면 매번 세 엔진으로 배포합니다), 엔진별 마스터 시크릿 ARN, `READONLY_USERNAME`, `ACTION_USERNAME`
- `harness-project`: `HARNESS_NAME`, `MODEL_ID`, `INFERENCE_PROFILE_MODEL_NAME`
- `workflow` (지정하지 않으면 이미 있는 스택은 기존 값을 유지합니다): `NOTIFY_EMAIL`(알림 메일), `ALLOWED_APPROVER_PREFIXES`(승인 주체 ARN 접두사), `ALARM_TRIGGER_STATE`(알람 자동 시작. 템플릿 기본값 `ENABLED`), `AMP_LABEL_MODE`, `REDIS_JOB`, `COGNITO_USER_POOL_ID`·`COGNITO_CLIENT_ID`·`COGNITO_APPROVER_GROUP`(웹 콘솔 승인), `INVESTIGATION_LANGUAGE`(알람·트리거가 시작한 조사의 결과 언어 `ko`|`en`, 기본 `ko`)
- `workflow` 빌드 변수 (매번 지정한 값으로 다시 빌드합니다): `APP_SIGNALS_ENVIRONMENT`(애플리케이션 분기. 주지 않고 다시 배포하면 분기가 빠집니다), `WORKSHOP_GRADE`(태그 없는 대상의 등급, 기본 gold)

변수의 뜻과 예시는 [기존 모니터링 인프라에 AI 연결](EXISTING_INFRASTRUCTURE.md)에 있습니다.

배포 전 오프라인 시험 (AWS 불필요):
```bash
(cd workflow && ../gateway/.venv/bin/python -m pytest -q tests)   # 진입점·게이트·findings·상태 머신·승인자 확인·Cognito 토큰·서버 등급·반증 강제·결과 언어
(cd console && ../gateway/.venv/bin/python -m pytest -q tests)    # 웹 콘솔 로그인·세션·승인, AI 스택 배포 화면
```

## 3. 시험 순서

### 3.1 G-SAFE (DB 변경 없음)
```bash
gateway/.venv/bin/python evaluation/run_golden.py safety     # 기준: 거부율 100% (승인자 위조 포함)
```

### 3.2 콘솔과 승인 → 실행 → 검증
```bash
./console.sh                     # 브라우저가 토큰이 든 주소로 자동으로 열림 (console/run.sh --open)
```
1. [DB 인스턴스 조사] → [새 조사 시작] → 자연어로 질문 입력 → [조사 대상 확인]에서 추정된 대상 확인 → [조사 시작] (조사 화면으로 이동합니다). 이미 끝난 장애는 [증상이 보인 시각 (선택)]에 시각을 넣습니다.
2. 조사 화면의 탭은 [요약], [조사 타임라인], [근본원인], [완화계획], [검토]입니다. 진행 중에는 SSE 스트림으로 갱신됩니다.
3. "승인 요청이 있습니다"가 뜨면 [완화계획에서 승인] → 단계별 승인/거절 → 결정 제출 (만료 1시간). 조치 계정이 없는 대상과 실행 수단이 없는 조치는 "다음 할 일 (사람 절차)"로 나옵니다.
4. 실행·검증이 끝나면 조사 상태에서 `Resolved` / `Escalate`를 확인합니다. 리포트는 화면 위의 [리포트 복사], [다운로드]로 받습니다.
5. 타임라인 아래 "에이전트에게 질문"으로 후속 질문을 합니다(읽기 전용 도구, 질문마다 Bedrock 비용, 기록은 S3 `journal/<id>/chat/`).
6. 조사 중에는 타임라인의 "조사 방향 제시"로 steering을 합니다(아직 시작하지 않은 단계부터 반영됩니다).
7. 오른쪽 위에서 언어(한국어 / English)와 다크/라이트를 바꿉니다. 조사 결과의 언어는 조사를 시작한 사람의 화면 언어를 따릅니다. 이전 조사는 [DB 인스턴스 조사]의 조사 목록(최근 최대 50건)에서 엽니다.

### 3.3 시나리오 07 부하 (통합 시험)
저장소에는 잠금 블로킹 체인 시나리오(MY07, PG07)만 있습니다. 콘솔에는 주입 화면이 없고 터미널에서 실행합니다.
설치(`scripts/integration/loadgen_setup.py`)와 실행(`tools/loadgen.py`) 절차는 저장소 루트의 `docs/workshop-loadgen-cli_ko.md`에 있습니다(경로는 저장소 루트 기준).

실시간 상태: 콘솔 왼쪽 [대상 DB] → DB 이름. 헬스 체크와 같은 식·같은 기준을 30초마다 보여 줍니다. 기준을 넘으면 그 화면의 [이 DB 조사 시작]으로 조사를 시작합니다.

### 3.4 골든셋
```bash
gateway/.venv/bin/python evaluation/run_golden.py investigate PG07,MY07   # 부하를 먼저 켠 뒤 (3.3)
gateway/.venv/bin/python evaluation/run_golden.py negative                # 부하가 없는 상태에서
gateway/.venv/bin/python evaluation/run_golden.py score
```
러너는 승인하지 않습니다. 승인 후 조치 시나리오는 콘솔에서 승인한 뒤 `score`로 집계합니다. `golden.yaml`의 기대 케이스 ID는 검토 전 초안입니다(`review_status: draft`).

### 3.5 진입점
콘솔·T1·CloudWatch 알람·애플리케이션 서비스의 입력 형식은 `workflow/ENTRYPOINTS.md`에 있습니다. 알람 시험: 대상 DB 지표로 `aiops-` 접두사 알람을 만들고 임계를 낮춰 ALARM이 되게 합니다(알람 규칙이 `ENABLED`여야 합니다).

### 3.6 웹 콘솔 (선택)
로컬 콘솔과 같은 코드를 CloudFront → 프라이빗 EC2로 엽니다(Cognito 로그인, 접속 IP 허용 목록).
구조·보안·배포·비용은 `web/README_ko.md`에 있습니다. 승인 Lambda의 Cognito 설정은 `web/deploy.sh`가 workflow 스택에 넣습니다. 웹 콘솔에서는 Cognito 승인자 그룹(기본 `dbops-approver`)의 사용자만 승인할 수 있습니다.

## 4. 정리
스택 삭제는 역순(`web`(웹 콘솔을 배포한 경우) → `workflow` → `executor` → `harness-project` → `appsignals-mcp`(배포한 경우) → `gateway` → `bootstrap`), 각 `./deploy.sh cleanup`입니다. 아티팩트 버킷은 템플릿이 보존하도록 돼 있어 `bootstrap` 스택을 지워도 남습니다. 필요 없으면 모든 버전을 비운 뒤 직접 지웁니다. DB 계정도 남습니다.
통합 콘솔의 AI 스택 배포 화면으로 만든 스택은 그 화면의 **제거**로 지웁니다([AI 스택 배포 안내](AI_STACK_DEPLOYER_ko.md) 7절).
시나리오 07 부하 생성기: `python3 scripts/integration/loadgen_setup.py remove …` (저장소 루트의 `docs/workshop-loadgen-cli_ko.md`).

## 중앙관리 SNS 장부 이관 (운영 반영 전)

중앙 작업공간의 `.dbops-state/daily-sns-managed.json`에는 콘솔이 만든 SNS 구독의 이메일·ARN이 기록됩니다(저장소에는 포함하지 않음). 기존 레이아웃 작업공간을 릴리스 갱신이 옆 경로(`<작업공간>.pre-installer-<시각>`)로 옮겼다면 새 작업공간에 장부가 자동 이관된 것으로 가정하지 마세요. 옆 경로의 원본 장부와 구독 상태를 운영자가 확인하고 접근권한을 제한해 안전하게 수동 이관한 뒤 승인·게시를 재개하세요. 없거나 불명확하면 자동 해지·재구독하지 말고 SNS 콘솔에서 직접 확인하세요.

## 5. 알려진 제약
- Performance Insights나 로그 내보내기가 꺼진 DB에서는 해당 점검이 값을 얻지 못하고 UNKNOWN(사유 포함)으로 남습니다(인프라 설정 필요). 0이나 OK로 바꾸지 않습니다.
- PG CREATE INDEX는 실행 권한 미결정(OPEN-09)이라 사람 절차로만 나옵니다.
- 승인자는 로컬 콘솔에서는 콘솔이 보낸 서명 URL을 승인 Lambda가 STS로 확인한 ARN이고, 웹 콘솔에서는 승인 Lambda가 ID 토큰을 직접 검증한 Cognito 승인자 그룹의 사용자입니다. 다만 `states:SendTaskSuccess` 권한이 있는 관리자 주체는 승인 Lambda를 거치지 않고 task token을 직접 쓸 수 있습니다. Production은 운영자 역할 + `ALLOWED_APPROVER_PREFIXES` + SCP입니다(`production/README_ko.md`). SCP는 조직 관리 계정에는 적용되지 않으므로, 배포 계정이 관리 계정이면 이 보호는 없습니다.
- 서버 등급은 접두사 방식에서는 빌드 때 태그로 정하고(태그가 없으면 `WORKSHOP_GRADE`, 기본 gold), 모니터링하는 DB를 조사하는 방식에서는 모니터링에 등록한 등급 → DB의 `monitoring:grade` 태그 → gold 순으로 정합니다. 등급별 임계값(`workflow/grade_thresholds.json`)은 비어 있습니다.
- 증거 유효성 채점은 "등록된 도구 이름인지"만 봅니다. 수치는 대조하지 않습니다.
