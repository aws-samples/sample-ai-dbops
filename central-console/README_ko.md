# DBOPS 중앙 관리 콘솔

**한국어** | [English](README_en.md)

중앙 관리 콘솔은 모니터링 구성 파일을 화면에서 고치고, 그 변경을 `변경안 작성 → 승인 → 구성 저장 → 운영 반영` 순서로 처리합니다. 서버는 `dbops_console/`, 화면은 `peer-web/`입니다. 실행 방식은 두 가지입니다.

- **통합 콘솔 안에서**: `unified-console/run.py`가 중앙 서버를 loopback 주소에 띄우고, 통합 화면의 **중앙 관리** 메뉴가 이 서버를 사용합니다. 로그인은 통합 콘솔의 것을 그대로 쓰며 중앙 비밀번호를 따로 만들지 않습니다. 연결 방식과 관리 작업공간은 [통합 콘솔에서 중앙 관리 사용](docs/unified-console.md)을 확인하세요.
- **단독으로**: `console.py`로 직접 띄우고 로컬 계정으로 로그인합니다. 화면 주소는 `/peer/`입니다. 아래 [단독 실행](#단독-실행)을 따릅니다.

EKS 안에 컨테이너로 따로 올리는 절차는 [배포 가이드](../docs/README_ko.md)에 있습니다.

## 디렉터리 구성

| 경로 | 내용 |
|---|---|
| `console.py` | 실행 진입점. `serve`, `init-user`, `recover`, `acknowledge-deploy` 명령을 받습니다 |
| `dbops_console/` | 서버. `server.py`(HTTP 경계와 시작 옵션), `service.py`(변경 수명주기), `store.py`(SQLite 상태와 파일 저장), `auth.py`·`federation.py`(로그인), 화면별 모듈 |
| `peer-web/` | 현재 화면(React, Cloudscape). 단독 실행에서는 빌드 결과 `peer-web/dist`를 `/peer/`로 제공하고, 통합 콘솔은 `peer-web/src`를 자기 화면 번들에 넣어 사용합니다 |
| `web/` | 예전 단독 화면(`index.html`, `app.js`, `styles.css`). 서버는 이 화면을 제공하지 않으며 `/`, `/index.html`, `/app.js`, `/styles.css` 요청을 `/peer/`로 보냅니다. 파일은 배포 번들의 필수 목록(`scripts/lib/dbops_management/bundle.py`)과 정적 시험(`tests/ui_static_test.py`)이 참조합니다 |
| `data/diagnostic_action_catalog.json` | 진단·조치 카탈로그 데이터 |
| `examples/diagnosis-config.example.json` | 수동 진단 설정 예시 |
| `scripts/diagnose-now.py` | 콘솔 서버 없이 같은 진단 백엔드를 쓰는 CLI |
| `docs/` | [통합 콘솔 연결 안내](docs/unified-console.md)와 작업 메모(알림·임계치, 카탈로그, Grafana). `GRAFANA_VIEW_ko.md`와 `grafana/`가 설명하는 `Grafana 차트 보기` 화면은 예전 단독 화면(`web/`)에만 있습니다 |
| `tests/` | 서버와 화면 시험 |

## 화면

통합 콘솔의 **중앙 관리** 메뉴는 아래 열세 항목입니다(`peer-web/src/UnifiedCentral.jsx`).

| 메뉴 | 하는 일 |
|---|---|
| 관리 상태 | 연결한 모니터링 저장소(EKS 안 Prometheus 또는 AMP)에서 수집기·노드·저장소 상태를 고정 질의로 읽습니다. 미확인 항목을 먼저 보여 줍니다 |
| DB 엔진별 모니터링 | 수집할 DB 엔진과 제외할 DB 식별자를 지정하고, 엔진별 등록 대상 수와 실제 수집 관측을 함께 봅니다 |
| 계정 · 리전 | 계정별 수집 리전과 교차 계정 역할 ARN을 지정합니다 |
| 수집 주기 | 공통·엔진별 초/분/시간 주기와 일일 수집 시각을 정합니다 |
| 일일 설정 · 스키마 수집 | 하루 한 번 실제 적용 파라미터와 스키마를 수집할 서버·복제 그룹과 수집·보고 시각을 정합니다 |
| SNS 알림 | 수신 그룹의 이메일과 SNS 토픽, 일일 변경 보고 대상을 지정합니다 |
| 수집 스크립트 | 커스텀 수집 스크립트의 수집 여부와 초·분·시간 배치를 정하고, 신규 스크립트를 추가하고, 원본을 보거나 편집합니다 |
| 액션별 정책 | 진단·조치 항목(액션 ID)마다 조치 방식을 정합니다 |
| 감시 대상 등록 | 전체 감시 대상 목록을 확인하고 셀프 매니지드 DB를 등록·변경하거나 감시에서 제외합니다 |
| AI 분석 임계치 | 자동 분석 대상 DB와 지표별 호출 조건을 정하고 자동 분석 실행 상태를 봅니다 |
| 진단 · 조치 카탈로그 | 카탈로그 전체를 읽기 전용으로 조회합니다 |
| 실행 · 사후 리포트 | 조치 사후 리포트, 중앙 실행 승인 기록, 중앙 수집 지표 진단을 다룹니다 |
| 구성 변경 · 감사 기록 | 최근 구성 변경과 감사 기록을 보고, 변경을 검토·승인·저장·운영 반영합니다 |

단독 실행 화면(`/peer/`, `peer-web/src/App.jsx`)에는 로그인 화면과 **DB 환경 설정** 메뉴(위 표의 `DB 엔진별 모니터링`부터 `AI 분석 임계치`까지 아홉 화면), **DB 인시던트 조사** 메뉴(새 조사, 대상 DB, 조사 히스토리)가 있습니다. 조사 메뉴는 서버를 `--peer-incidents`로 시작했을 때만 동작합니다. `관리 상태`, `진단 · 조치 카탈로그`, `실행 · 사후 리포트`, `구성 변경 · 감사 기록` 화면은 통합 콘솔에만 있습니다. 단독 화면에서는 각 설정 화면 아래의 `구성 변경 이력`에서 변경을 다시 열어 검토합니다.

아래 기능은 서버 API로만 제공되고 현재 화면(`peer-web`)에는 없습니다.

- 사용량과 실행 저널 기반 실행 이력: `GET /api/state`의 `usage`·`executions`, `POST /api/refresh`(사용량은 `--metrics-origin`, 실행 이력은 `--execution-region` 필요)
- 플랫폼 설정(`settings`), 공통 조치 정책(`policies`), Grafana·AWS 링크(`connections`, `GET /api/dashboard-link`), 공통 수집 주기(`intervals`), 수동 대상(`targets`) 영역의 변경안
- 변경 되돌리기 초안: `POST /api/changes/<변경ID>/rollback`

### 화면 언어

상단 메뉴의 언어 항목에서 한국어와 English를 고릅니다. 기본은 한국어이고, 고른 언어는 브라우저(`localStorage`의 `dbops.lang`)에 저장되며 바꾸면 화면을 다시 불러옵니다. 코드에 적힌 한국어가 원문이고 영어는 사전에서 한국어 원문으로 찾습니다.

| 파일 (`peer-web/src/`) | 내용 |
|---|---|
| `i18n-en.js` | 화면 코드의 문구(`t("…")`) |
| `i18n-server-en.js` | 서버가 보내는 문구(안내, 오류, 계획 설명) |
| `i18n-catalog-en.js` | 카탈로그 내용. 영어 화면에서 액션별 정책·카탈로그 화면을 열 때 내려받습니다 |

사전에 없는 문구는 한국어로 남습니다. 서버에 저장되는 값과 서버로 보내는 값은 언어와 관계없이 그대로입니다.

## 무엇을 관리하는가

저장소에 `config.yaml`이 있으면 Production 구성(네임스페이스 `db-monitoring`), 없으면 Workshop 구성(네임스페이스 `observability`)으로 판정합니다(`dbops_console/settings.py`의 `variant`). 이 저장소의 루트에는 `config.yaml`이 없습니다. 통합 콘솔 호스트가 조립하는 관리 작업공간에는 설치 마법사가 배포한 `config.yaml` 사본이 있어 Production 구성으로 동작합니다.

아래 경로 가운데 오버레이와 등록부 파일(`custom-metrics/script-assignments.yaml`, `central-console/config/`, `central-console/manual-targets/`, `central-console/target-exclusions.yaml`, `central-console/connections.json`, `ai-agent/config/console_action_overrides.yaml`)은 처음 저장할 때 생깁니다.

- **수집 주기**: `custom-metrics/monitoring-config.yaml`의 `tiers`(공통)와 `engine_tiers`(엔진별)를 바꿉니다. 범위는 realtime 1~60초, standard 1~60분, deep 1~24시간이며 설정 파일의 `min`/`max`로 더 좁힐 수 있습니다. 엔진별 값(MySQL, PostgreSQL, SQL Server, Oracle, Valkey/Redis)은 비우면 공통값을 따릅니다. SQL 엔진의 초 단위 값은 공통 초 단위 값보다 짧게 둘 수 없습니다. Valkey/Redis는 초 단위만 받으며 이 값이 실제 scrape 주기입니다. Oracle은 공식 exporter 형식(`custom-metrics/oracle/official/`)의 지표별 `scrapeinterval`에만 주기를 넣고, community 형식 파일에는 주기 필드가 없습니다. 화면의 `엔진별 수집 주기 근거` 표는 소스 기준 명목값이며 배포·실측 값이 아닙니다.
- **일일 수집 시각**: 같은 파일의 `daily`(사용 여부, 시각, 시간대)와 엔진별 시각 덮어쓰기입니다. 검증된 이미지 digest(`daily.image`)와 명시적 대상(`daily.targets`)이 없으면 사용으로 바꿀 수 없습니다. 이 값을 클러스터에 게시하는 운영 반영 경로는 없습니다. 클러스터의 일일 수집 CronJob에는 사람이 `python3 scripts/daily-collection.py apply --config custom-metrics/monitoring-config.yaml --approve`를 실행해야 반영됩니다.
- **일일 설정 · 스키마 수집, SNS 알림**: `ai-agent/config/daily-reporting.yaml` 한 파일을 두 화면이 나눠 고칩니다. 수집 설정을 저장해도 수신 그룹은 바뀌지 않고, 그 반대도 같습니다. 수집 기준과 보고 정책은 [일일 설정·스키마 수집과 SNS 종합 보고](../docs/daily-reporting_ko.md)에 있습니다.
- **수집 스크립트**: 세 가지 변경이 있습니다.
  - 배치: 스크립트별 수집 여부와 초·분·시간 배치를 `custom-metrics/script-assignments.yaml`에 기록합니다. 원본 tier 파일은 바꾸지 않습니다. Valkey/Redis는 배치를 지원하지 않습니다.
  - 신규 추가: MySQL·PostgreSQL·SQL Server·Oracle은 읽기 전용 SQL 한 블록을 원본 tier 파일에 덧붙입니다(Oracle은 공식·community 형식 양쪽). Valkey/Redis는 기존 INFO 응답의 숫자 필드만 `custom-metrics/redis/console-scripts.yaml`에 등록하며 원본 Lua는 편집하지 않습니다.
  - 원본 편집: 엔진별 원본 tier 파일(`custom-metrics/<engine>/{realtime,standard,deep}.yaml`, `custom-metrics/oracle/official/`)만 편집합니다. 생성물인 `custom-metrics/mysql/sql-exporter/*.yaml`은 원본을 고쳐야 하고, `redis-custom-metrics.lua`는 안전한 문법 검증 수단이 없어 편집할 수 없습니다. SQL은 `SELECT`/`WITH`/`SHOW`/`EXPLAIN`으로 시작하는 읽기 전용 구문만 받습니다. 정적 검증은 사용자 정의 함수의 부작용까지 증명하지 못하므로 exporter DB 계정의 읽기 전용 최소 권한과 statement timeout이 함께 필요합니다.
- **DB 엔진별 모니터링, 계정 · 리전**: 자동 발견 대상 엔진, 제외 식별자, 수집 계정·리전입니다. Workshop 구성은 `auto-discovery/discovery-scope.json`에, Production 구성은 `config.yaml`의 `monitoring.auto_discovery`에 저장합니다. 통합 콘솔 호스트의 작업공간에서는 `config.yaml`을 바꾸지 않고 `central-console/config/discovery-overrides.json`에 덮어쓰기로 저장합니다. 엔진을 끄거나 식별자를 제외해도 이미 실행 중인 Exporter, Secret, 서비스 DB는 삭제하지 않습니다.
- **감시 대상 등록**: 등록·선언된 대상과 연결한 Prometheus의 실제 관측을 한 목록에 보여 줍니다. 등록만으로 수집 중이라고 표시하지 않으며 관측이 없거나 오래되면 미확인입니다.
  - 셀프 매니지드 DB 등록·변경: 대상 ID, 엔진, 호스트·포트, 기존 Kubernetes Secret 이름, TLS 모드를 `central-console/manual-targets/registry.yaml`과 생성 매니페스트에 저장합니다. 비밀번호 원문은 받지 않습니다. 콘솔에서 등록하는 Valkey/Redis는 Secret 참조와 TLS가 필요합니다. TLS 설정을 매니페스트만으로 입증할 수 없는 엔진은 위험 수용 사유(`tls.insecure_ack`)를 적어야 등록됩니다. 사설 CA 번들 마운트는 지원하지 않습니다. 기본 Exporter만 등록하며 수동 대상의 커스텀 SQL 등급과 일일 수집은 자동으로 연결되지 않습니다.
  - 감시 제외: 대상별 실시간 감시 제외를 `central-console/target-exclusions.yaml`에 기록합니다. 확인된 Prometheus scrape 경로에서만 뺍니다. Exporter의 DB 조회와 일일 수집은 계속될 수 있습니다.
  - 연결 점검: 수집기와 같은 네트워크 출발 위치를 검증하는 점검기는 `console.py`가 연결하지 않으므로 화면에서 점검은 비활성입니다.
- **액션별 정책**: 카탈로그의 액션 ID마다 `report_only`(상세 보고만, 기본), `approval`(승인 후 실행), `auto`(자동 조치) 중 하나를 `central-console/config/activity-policies.json`에 저장합니다. 상세 보고보다 적극적인 방식은 실행 경로가 검토된 13개 항목에만, 공통 조치 정책(`ai-agent/policy/action_policy.yaml`)이 허용하는 범위 안에서 고를 수 있습니다. 같은 엔진·조치를 공유하는 항목에는 가장 제한적인 값이 적용됩니다. 이 파일은 조치 실행기에 `AIOPS_ACTIVITY_POLICY_FILE`로 연결했을 때만 제한 방향으로 읽힙니다. 콘솔은 실행기 연결 여부를 확인하지 못하며, 저장만으로 자동·승인 실행이 켜지지 않습니다.
- **AI 분석 임계치**: `ai-agent/config/ai-trigger-rules.yaml`의 대상과 지표별 규칙입니다. 대상 추가(MySQL, PostgreSQL, SQL Server의 엔진 기본 지표로 생성)·삭제, 자동 분석 사용 여부, 이미 선언된 규칙 값(`min`, `absolute`, `increase_percent`, `decrease_percent`, `cooldown_seconds`, `max`)을 바꿉니다. 상승 판정은 `현재값 ≥ min` 이고 `absolute` 또는 `increase_percent`를 넘을 때이며, `decrease_percent`는 `min`과 무관합니다. 비교 기준은 직전 1분 평균이고, 기준값이 없거나 0이면 판정을 건너뜁니다. `max`는 별도 SNS 경보 후보이며 이 값만으로 Bedrock을 호출하지 않습니다. 이 변경에는 운영 반영 단계가 없습니다. 통합 콘솔에서는 실행기가 함께 띄운 트리거 관리자(`ai-agent/trigger/hostd.py`)가 저장된 파일을 감지해 트리거를 다시 시작하고, 화면의 `자동 분석 실행 상태`가 그 상태 파일(`--ai-trigger-status-file`)을 읽습니다. 단독 실행에는 트리거 관리자가 연결되지 않습니다.
- **진단 · 조치 카탈로그**: 아래 [진단·조치 카탈로그](#진단조치-카탈로그)를 확인하세요.
- **사후 리포트**: 조치 실행기가 쓴 리포트(`aiops.action_report/v1`)를 `--action-report-dir` 폴더 또는 S3 접두사(`DBOPS_ACTION_REPORT_S3`, `s3://버킷/접두사/`)에서 읽기 전용으로 보여 줍니다. 실행기가 그 위치에 쓰지 않으면 목록은 비어 있으며, 실행이 없었다는 뜻이 아닙니다.
- **실행 승인**: `--execution-region`과 `--approval-table`을 지정하면 승인 테이블의 요청을 조회합니다. 승인·거부는 `--enable-live-writes`와 approver 이상 권한, 현재 요청의 대상·조치·파라미터 해시 일치, 4자 이상 사유가 필요합니다. 승인은 승인 레코드의 상태만 바꾸며 DB 조치를 실행하지 않습니다. 실행 저널(`ai-agent/tools/execution_journal.py`)은 실행 환경에서 `AIOPS_EXECUTION_JOURNAL_ENABLED`가 `true`일 때만 기록하고, 기본 로그 그룹은 `/aiops/action-executions`입니다. 실제 DB 커넥션 경계의 `executing` 단계 기록은 연결되어 있지 않습니다.
- **플랫폼 설정, 공통 조치 정책, 링크**(API 전용): 플랫폼 설정은 허용 목록에 있고 형식·범위가 확인되는 값만 바꿉니다. 임의 환경변수·파일·명령 실행 기능은 없습니다. 공통 조치 정책 오버레이(`ai-agent/config/console_action_overrides.yaml`)는 기존 정책을 제한하는 방향으로만 저장되고, 조치 실행 환경의 `AIOPS_CONSOLE_POLICY_FILE`에 그 파일 경로를 지정해야 적용됩니다. 지정한 파일이 없거나 잘못되면 실행기가 조치를 거부합니다. 링크(`central-console/connections.json`)는 HTTPS 주소만 저장하며 가용성과 권한은 확인하지 않습니다.

통합 콘솔 호스트의 작업공간에서는 `config.yaml`을 쓰는 변경과 플랫폼 설정 변경을 받지 않습니다(`managed_by_installer`). 그 값은 `[설치 · 배포]` 메뉴에서 바꾸고 다시 배포합니다. 설치 마법사의 기본 배포가 아직 없으면 배포가 소비하는 영역의 변경안도 받지 않습니다(`installation_required`).

## 변경 흐름

1. **변경안 작성**: 화면에서 값을 바꾸고 변경 사유(3~1000자)를 적어 `변경안 생성`을 누릅니다. 서버가 입력을 검증하고 파일 차이와 반영 계획을 만듭니다. 상태는 `검토 대기`입니다. 한 변경은 파일 30개, 파일당 1MiB까지입니다.
2. **승인**: 변경 검토 화면에서 파일 변경 내역과 경고를 확인하고 승인 사유를 적어 `변경안 승인`을 누릅니다. 상태는 `승인 완료`가 됩니다. 그 사이 다른 변경이 저장되어 구성 버전이 달라졌으면 승인할 수 없고 새 변경안이 필요합니다.
3. **구성 저장**: 관리자가 `승인된 구성 저장`을 누릅니다. 서버가 계획을 다시 검증하고 파일을 씁니다. 원본 파일이나 계획이 승인 뒤 달라졌으면 거부합니다. 저장되면 구성 버전이 1 올라가고 상태는 `구성 파일 저장 완료`입니다. 저장만으로는 배포된 수집기나 조치 실행기에 반영되지 않습니다.
4. **운영 반영**: 운영 반영 경로가 있는 변경은 관리자가 `승인된 운영 반영 실행`을 누릅니다. 이 버튼은 서버를 `--enable-live --enable-live-writes`로 시작했을 때만 나옵니다. 꺼져 있으면 화면이 같은 작업을 호스트에서 직접 실행하는 명령을 보여 줍니다.

![변경 검토 화면: 파일 변경 내역을 보고 승인합니다](../unified-console/workshop/assets/06-ce-2-review.png)

커스텀 스크립트와 수집 주기의 운영 반영은 고친 파일 하나가 아니라 **엔진 단위**입니다. 변경안에 표시되는 범위 경고와 게시 원본 수를 함께 검토하세요.

### 작성자와 승인자가 같을 때

기본값은 같은 사람의 승인을 허용하되 표시합니다. 승인 전 검토 화면에 `작성자와 승인자가 같습니다. 승인하면 독립 검토 없이 승인한 사실이 감사 기록에 남습니다.`가 보이고, 승인된 변경에는 `작성자와 승인자가 같습니다. 독립 검토 없이 승인된 변경입니다.` 경고가 붙으며 감사 기록(`change_approved`)에 `self_approved: true`가 남습니다.

`serve --require-independent-approval`로 시작하면 작성자의 승인을 거부하고(`change_approval_refused` 기록) 승인 버튼이 비활성입니다. 이 모드로 다시 시작하면 그 전에 같은 사람이 승인한 변경도 구성 저장과 운영 반영에서 거부되므로, 다른 승인자가 검토할 새 변경안을 작성해야 합니다. 통합 콘솔에서는 콘솔 스택의 `CentralOptionsJson`에 `"--require-independent-approval"`을 넣고, 컨테이너 배포에서는 환경변수 `DBOPS_REQUIRE_INDEPENDENT_APPROVAL=true`를 줍니다(`true`/`false` 외의 값이면 기동하지 않습니다). 이 옵션은 구성 변경의 승인 정책이며 DB 조치 실행 승인과는 별개입니다.

### 운영 반영이 하는 일

| 변경 | 실행하는 것 | 게시 대상 |
|---|---|---|
| 수집 주기(초·분·시간), 수집 스크립트 배치, 사용 상태로 등록한 신규 SQL, Valkey/Redis INFO 필드 등록, 원본 스크립트 편집 | 엔진마다 `scripts/central-sync.sh publish <engine> --version console-<해시>`, 이어서 `status`와 ConfigMap 내용 대조 | 그 엔진의 중앙 ConfigMap: `<engine>-custom-queries-{realtime,standard,deep}`, `<engine>-exporter-params`, 엔진별 `mysql-collectors`, `mssql-collectors`, `oracle-custom-metrics`, `redis-custom-lua`, `postgresql-custom-queries-{gold,silver,bronze,none}`. 게시 전후 상태는 이력 ConfigMap `<engine>-exporter-history-<버전>`으로 남습니다 |
| DB 엔진별 모니터링, 계정 · 리전(통합 콘솔 호스트의 작업공간) | `scripts/central-target-sync.py discovery`. 엔진 수집을 끄거나 다시 켠 변경은 이어서 `scripts/central-scrape-sync.py publish` | `db-discovery` CronJob의 ConfigMap `db-discovery-config`, `prometheus-server` ConfigMap의 scrape 설정 |
| 셀프 매니지드 DB 등록·변경 | `scripts/dbops-manual-target.py publish-saved`, 이어서 scrape 게시 | 그 대상 하나의 Exporter 객체, `prometheus-server` ConfigMap |
| 감시 제외·재포함 | `scripts/central-scrape-sync.py publish` | `prometheus-server` ConfigMap |
| 일일 설정 · 스키마 수집, SNS 알림 | SNS 구독 신청·해지, `ai-agent/setup/daily-reporting-sync.sh publish`와 `verify` | 일일 수집기 ConfigMap `ai-daily-reporting-config` |
| 일일 수집 시각, 액션별 정책, AI 분석 임계치 | 없음(저장만) | — |

- 중앙 ConfigMap을 Exporter에 적용하는 것은 클러스터의 `custom-metrics-propagate` CronJob(10분 주기)입니다. 그래서 게시와 내용 대조가 모두 맞아도 결과는 `게시됨 · 수집 확인 안 됨`이며 `반영 확인됨`이 아닙니다.
- 게시 버전은 승인된 게시 원본의 해시로 정해집니다. 승인 뒤 그 엔진의 게시 원본이 하나라도 바뀌면 운영 반영 전에 멈춥니다.
- SQL 엔진의 초 단위 주기를 바꿔도 Prometheus의 scrape 주기는 바뀌지 않습니다. Valkey/Redis의 초 단위 값은 `redis-exporter-params`에 게시되지만, 중앙 ConfigMap을 확인했다고 실제 scrape 주기가 바뀌었다고 판정하지 않습니다.
- SNS는 운영 반영을 실행한 사람 본인의 검증된 이메일만 구독 신청하고, 이 콘솔이 만든 구독만 해지합니다. 다른 수신자는 각자 구독해야 합니다.
- 일일 수집기 게시는 설치 마법사가 남긴 설치 기록(`.dbops-state/daily-reporting-binding.json`)이 켜짐일 때만 하며, Workshop 구성에서는 하지 않습니다.
- 실행기가 실행하는 명령은 고정된 허용 목록(`dbops_console/worker.py`)뿐입니다. 임의 명령은 실행하지 않습니다.

### 운영 반영 결과 상태

| 화면 표시 | 값 | 의미 |
|---|---|---|
| 아직 반영하지 않음 | `not_applied` | 저장만 된 상태 |
| 반영 실행 중 | `deploying` | 실행 중. 화면을 벗어나도 호스트의 작업은 계속됩니다 |
| 게시됨 · 수집 확인 안 됨 | `published_pending` | 게시와 읽기 확인까지 끝남. 수집기 적용과 실제 수집은 확인하지 않음 |
| 반영 확인됨 | `verified` | 모든 읽기 검증이 정확 대조로 통과 |
| 일부만 확인됨 | `partial` | 일부 단계만 확인됨 |
| 재배포 필요 | `requires_redeploy` | 콘솔이 실행할 반영 경로가 없어 별도 재배포가 필요 |
| 실패 — 실제 상태 확인 필요 | `failed` | 게시 또는 게시 후 확인 실패. 일부만 반영됐을 수 있습니다 |
| 실행하지 않음 (클러스터 변경 없음) | `not_executed` | 사전 조회나 계획 대조에서 멈춰 아무것도 쓰지 않음 |

운영 반영은 `아직 반영하지 않음`과 `실행하지 않음` 상태에서만 실행할 수 있습니다. `실패`는 실제 상태를 확인한 뒤 새 변경안으로 진행합니다. 서버는 자동으로 다시 시도하지 않습니다. `게시됨 · 수집 확인 안 됨` 상태의 변경에서는 `개별 지표 관측 조회`로 등록한 `aki_*` 지표의 마지막 표본 시각을 읽을 수 있습니다(선언된 Aurora PostgreSQL 대상만).

운영 반영 중 서버가 멈추면 그 변경이 `반영 실행 중`으로 남아 다른 변경을 막습니다. [중단 복구](#중단-복구)의 절차로 풉니다.

## 역할

| 역할 | 허용 작업 |
|---|---|
| `viewer` | 구성·카탈로그·상태·기록 조회 |
| `editor` | 조회, 변경안 작성, 운영 수집 상태 조회, 진단 실행 |
| `approver` | 조회, 변경안과 실행 요청 승인, 운영 수집 상태 조회, 진단 실행 |
| `admin` | 위 전부와 구성 저장, 운영 반영 |

화면은 역할에 따라 버튼을 숨기거나 끄지만 판정은 서버가 요청마다 다시 합니다(`dbops_console/auth.py`). 작성자와 승인자를 나누려면 editor와 approver 계정을 따로 쓰고 admin은 저장·운영 반영과 복구용으로 제한하세요. 통합 콘솔에서 Cognito 그룹이 역할로 바뀌는 방식은 [통합 콘솔에서 중앙 관리 사용](docs/unified-console.md#역할)에 있습니다.

## 감사 기록

`구성 변경 · 감사 기록` 화면과 `GET /api/audit`는 최근 200건을, `GET /api/settings-changes`는 최근 변경 100건을 돌려줍니다. 이벤트 이름은 아래와 같습니다.

| 이벤트 | 기록 시점 |
|---|---|
| `user_created`, `login`, `login_failed` | 로컬 계정 생성과 로그인(단독 실행) |
| `change_drafted`, `change_approved`, `change_approval_refused` | 변경안 작성, 승인, 작성자 승인 거부 |
| `file_apply_started`, `file_apply_completed`, `file_apply_interrupted`, `file_apply_recovered` | 구성 저장 시작·완료·중단, `recover` 복구 |
| `live_deploy_started`, `live_deploy_finished`, `live_deploy_manually_acknowledged` | 운영 반영 시작·종료, `acknowledge-deploy` 확인 |
| `target_inventory_refreshed`, `observations_refreshed` | 운영 수집 상태 조회, `POST /api/refresh` |
| `network_check_unavailable`, `network_check_requested`, `network_check_completed` | 연결 점검 요청 |
| `execution_decision_requested`, `execution_decision_unconfirmed`, `execution_decision_confirmed` | 실행 요청 승인·거부 |
| `diagnosis_recorded` | 진단 결과 저장 |
| `peer_request_received`, `peer_request_unconfirmed`, `peer_request_returned` | 인시던트 조사 요청(`--peer-incidents`) |

통합 콘솔에서 `실행 사용자`는 Cognito `sub`(로컬 실행은 `local-operator`)입니다.

## 단독 실행

### 전제

- Python 3와 PyYAML이 필요합니다. 운영 조회(AMP, Bedrock, 승인 테이블, S3 리포트)에는 boto3가 필요합니다(`unified-console/requirements.txt`). 화면은 Node.js와 npm으로 빌드합니다.
- 콘솔 호스트와 저장소 쓰기 권한이 신뢰 경계입니다. 저장소에 쓸 수 있는 OS 사용자는 서버와 배포 코드도 바꿀 수 있으므로 최소 권한으로 제한하세요.
- 상태 폴더(`--state-dir`)에는 `console.sqlite3`가 생기고 비밀번호 해시, 세션, 변경 전후 원문이 저장됩니다. 저장소와 다른 비공개 디렉터리를 쓰고 Git·공유·백업 공개 대상에서 빼세요. 서버는 폴더를 `0700`, 파일을 `0600`으로 맞춥니다.
- 상태 폴더는 저장소마다 따로 씁니다. 다른 저장소에 연결된 상태 폴더로 시작하면 거부합니다(`state_repo_mismatch`).
- 기본 계정과 기본 비밀번호는 없습니다. 관리자 계정을 직접 만듭니다.

### 시작

저장소 루트에서 실행합니다. 먼저 화면을 빌드하고, `DBOPS_CONSOLE_INIT_PASSWORD` 환경변수에 14~256자 비밀번호를 넣은 뒤 관리자 계정을 만듭니다.

```text
(cd central-console/peer-web && npm ci && npm run build)
python central-console/console.py init-user --state-dir central-console/private-state --username admin --role admin
python central-console/console.py serve --state-dir central-console/private-state
```

기본 주소는 `http://127.0.0.1:8765`이고 화면은 `/peer/`입니다. 계정을 만든 뒤 비밀번호 환경변수를 지우세요. 화면을 빌드하지 않았으면 `/peer/`는 404입니다. 빌드 결과는 `--repo`가 가리키는 저장소의 `central-console/peer-web/dist`에서 읽습니다. 두 저장소를 함께 띄우려면 `--state-dir`과 `--port`를 각각 다르게 줍니다.

저장소 루트를 그대로 관리 작업공간으로 쓰면 Workshop 구성으로 읽습니다. 이 저장소에는 워크숍 배포 스크립트(`deploy-all.sh`)가 없으므로, 그 스크립트가 읽던 플랫폼 설정의 환경변수 행은 읽기 전용으로 표시되고 자동 발견 범위(`auto-discovery/discovery-scope.json`)는 저장만 됩니다.

로그인 세션은 1시간이며, 같은 주소·이름으로 15분 안에 5번 틀리면 잠시 거부합니다. loopback이 아닌 주소에 열려면 `--tls-cert`, `--tls-key`와 정확한 `--origin`이 필요합니다. 이 서버는 표준 라이브러리 HTTP 서버이므로 사내망·VPN과 방화벽 허용 목록 뒤에 두세요.

### 시작 옵션

| 옵션 | 뜻 |
|---|---|
| `--repo` | 읽고 쓸 구성 작업공간. 기본은 이 저장소 루트이며 `custom-metrics/monitoring-config.yaml`이 있어야 합니다 |
| `--state-dir` | 상태 폴더(필수) |
| `--host`, `--port`, `--origin`, `--tls-cert`, `--tls-key` | 수신 주소. 기본 `127.0.0.1:8765` |
| `--enable-live` | 운영 조회를 켭니다. `--health-*`, `--diagnosis-config`, `--execution-region`, `--metrics-origin`, `--peer-incidents`는 이 옵션이 있어야 동작합니다. 없으면 외부 조회를 하지 않습니다 |
| `--enable-live-writes` | 운영 반영과 실행 요청 승인을 켭니다. `--enable-live`와 함께만 받습니다 |
| `--health-region`, `--health-cluster-name`과 `--health-workspace-id` 또는 `--health-prometheus-namespace` | 관리 상태와 감시 대상 관측의 출처. 리전·클러스터·출처 셋을 모두 줘야 하며, AMP와 클러스터 안 Prometheus를 함께 줄 수 없습니다 |
| `--health-prometheus-service`, `--health-prometheus-port`, `--health-prometheus-local-port`, `--health-prometheus-single-cluster` | 클러스터 안 Prometheus의 Service(기본 `prometheus-server:80`), 로컬 포트 포워드, 단일 클러스터 모드. 네임스페이스와 함께만 받습니다 |
| `--diagnosis-config` | 수동 진단 설정 JSON |
| `--execution-region`, `--approval-table`, `--journal-log-group` | 실행 승인 테이블과 실행 저널. 승인 테이블 이름에는 기본값이 없습니다 |
| `--action-report-dir` | 사후 리포트 폴더(읽기 전용) |
| `--metrics-origin` | 사용량 조회용 HTTPS Prometheus 주소(API 전용). 서명 없는 HTTPS만 지원합니다 |
| `--peer-incidents` | 인시던트 조사 백엔드(`ai-agent/console`) 연결. 조사 시작·질문·승인은 `--enable-live-writes`도 필요합니다 |
| `--ai-trigger-status-file` | 트리거 관리자가 쓰는 상태 파일(읽기 전용) |
| `--federation-secret-file` | 통합 콘솔 연결용 공유 비밀 파일. 지정하면 로컬 로그인을 쓰지 않습니다 |
| `--require-independent-approval` | 작성자와 승인자 분리 강제 |
| `--username`, `--role`, `--password-env` | `init-user`용. 역할 기본값은 `admin`, 비밀번호 환경변수 기본값은 `DBOPS_CONSOLE_INIT_PASSWORD` |
| `--change-id`, `--reason` | `recover`, `acknowledge-deploy`용 |

상태 조회(`--health-*`)와 수동 진단(`--diagnosis-config`)이 서로 다른 저장소를 가리키면 `health_backend_mismatch`로 기동하지 않습니다. 화면에 저장한 주소를 서버가 임의로 호출하는 경로는 없습니다.

## 중단 복구

구성 저장이 중간에 멈춘 변경(`복구 확인 필요`)은 `recover`로 저장 전 상태로 되돌립니다. 파일이 이 변경이 쓴 내용임을 기록으로 증명할 수 없으면 아무것도 쓰거나 지우지 않고 멈추므로 그때는 수동으로 복구합니다.

```text
python central-console/console.py recover --state-dir central-console/private-state --change-id <변경ID>
```

운영 반영이 중간에 멈춘 변경은 실제 Kubernetes 리소스 상태를 직접 확인한 뒤에만 아래 명령으로 잠금을 풉니다.

```text
python central-console/console.py acknowledge-deploy --state-dir central-console/private-state --change-id <변경ID> --reason "실제 리소스 확인 결과와 후속 조치"
```

이 명령은 재배포나 롤백을 하지 않습니다. 그 운영 반영을 `실패`로 남기고 잠금만 해제합니다.

## 수동 진단

`--diagnosis-config`로 진단 설정을 주면 등록한 대상의 수집 지표를 고정 질의로 읽고 Bedrock 모델에 분석을 요청합니다. 통합 콘솔에서는 `실행 · 사후 리포트` 화면의 `중앙 수집 지표 진단`에서 `진단 범위`(개별 대상 또는 연결 대상 전체)와 질문(1~2000자)을 넣고 `읽기 전용 진단 실행`을 누릅니다. editor, approver, admin 역할이 실행할 수 있습니다. 결과는 JSON으로 표시되고 서버에 최근 100건이 저장됩니다. 서버 없이 실행하려면 `central-console/scripts/diagnose-now.py --config <설정 JSON>`을 씁니다. 설정 형식은 `examples/diagnosis-config.example.json`을 참고하세요.

진단은 읽기 전용입니다. 모델 도구 호출, 세션 종료, 설정 변경, SQL 실행을 하지 않으며 사용자 질문에서 임의 PromQL이나 SQL을 만들어 실행하지 않습니다. 모델 호출에는 비용이 들 수 있습니다. 비밀번호나 개인정보를 질문에 넣지 마세요.

### 연결 대상 전체 진단의 조건

질문 예시:

- 지금 CPU 사용량이 30% 넘는 서버 중에서 조치를 검토해 볼 만한 서버와 근거를 알려줘.
- MySQL 서버 중에서 slow query가 초당 1개 이상 발생하는 곳이 있나? 최근 5분 평균 발생률과 추가 확인 사항을 알려줘.

결과는 해석한 조건(`criteria`), 조건 충족(`candidates`), 조건 미충족(`not_candidates`), 판정 불가(`undetermined`), 조건 적용 제외(`excluded`), 모집단 범위(`coverage`)로 나뉩니다. 서버 분류는 고정 지표와 비교 조건으로 계산하고, 지원하지 않거나 중의적인 질문은 조건을 다시 입력하도록 요청합니다.

- CPU: 대상에 연결한 RDS 인스턴스의 CloudWatch `AWS/RDS CPUUtilization`, `Average`, 300초 구간입니다. 프로세스 CPU 초/초와 인스턴스 전체 CPU 사용률을 서로 바꿔 쓰지 않습니다. 진단 설정에 `cloudwatch_db_instance_identifier`가 없는 대상은 제외 사유와 함께 표시합니다. AMP의 `db_instance` 레이블과 RDS 식별자가 같다고 가정하지 않습니다.
- MySQL 슬로 쿼리: `dbha:mysql_global_status_slow_queries:rate5m`, 최근 5분 평균 초당 발생률입니다. `1건/초 이상`은 순간 1초 구간의 건수가 아니라 이 평균 발생률과 비교합니다.
- `30% 넘는`과 `30% 초과`는 `>30`, `1개 이상`은 `>=1`로 해석합니다.
- 진단 설정에 등록된 대상만 평가합니다. 관리 중이지만 진단 설정에 없는 대상은 `coverage`에 따로 표시합니다.
- 조건을 충족한 서버는 검토 후보입니다. CPU 30% 초과 자체가 장애나 튜닝 필요의 충분한 근거는 아닙니다.

## 진단·조치 카탈로그

카탈로그는 기본 283개와 확장 3개, 모두 286개 활동입니다. MySQL 63개, PostgreSQL 65개, SQL Server 63개, Oracle 56개, Valkey/Redis 20개, DynamoDB 19개입니다. 기존 활동 보완 28개는 해당 기본 활동에 붙여 보여 주며 별도 활동으로 세지 않습니다. `액션별 정책` 화면(통합 콘솔에서는 `진단 · 조치 카탈로그`에서도)에서 엔진을 고르고 액션 ID·현상·권고 조치로 검색한 뒤, 항목을 열어 조사 현상, 권고 조치, 판단 근거, 제약, 수집 지표와 스크립트, 원문 슬라이드 근거를 확인합니다.

문서상 지원 분류는 작성 당시의 분류이며 현재 도구의 실행 가능 여부, 실제 배포, 조치 승인, 운영 검증 결과가 아닙니다. 카탈로그 화면은 DB 조치를 실행하지 않습니다.

- 데이터: `central-console/data/diagnostic_action_catalog.json`
- 목록: `GET /api/activities`, 항목별 정책과 함께는 `GET /api/activity-policies`
- 상세: `GET /api/activities/<액션ID>`
- 카탈로그 파일이 없거나 형식이 틀리면 목록을 읽지 못했다고 표시합니다. 실행 가능한 조치가 0개라는 뜻으로 바꾸지 않습니다.

## 시험

AWS를 호출하지 않는 시험입니다. 저장소 루트에서 실행합니다.

```text
python -m pytest -q central-console/tests
(cd central-console/peer-web && npm test)
```
