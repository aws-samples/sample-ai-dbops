# AI DBOps (Workshop) — DB 로그 수집(db_logs) 배포·패키징·권한 문서

이 문서의 범위는 **배포 산출물 배선(packaging/permission wiring)** 이다. 수집기(`ai-agent/db_logs`)
자체의 스키마·수집 로직·런타임 동작은 패키지 소유자 문서를 따른다.

> Workshop 전용 문서다. PRODUCTION 배포 스크립트와 **동일한 기능**을 제공하지만 구현이 다르다:
> Workshop `setup/deploy.sh` 는 Lambda 아카이브를 `lambda/` 안에서 만들고,
> `setup/iam_policy.json` 을 `sed`(계정/리전만)로 렌더한다. 그 차이를 그대로 유지한 채 기능만 이식했다.

## 1. 무엇을 하고, 무엇을 하지 않는가

하는 것
- 이미 CloudWatch Logs 로 **내보내진** DB 로그를 읽는다(`logs:FilterLogEvents`,
  `logs:DescribeLogStreams`).
- 수집 범위·한도는 `config/ai-db-logs.yaml` 한 곳에서 결정되고, 배포는 그 파일을 그대로 운반한다.

하지 않는 것
- 로그 **생산** 설정을 바꾸지 않는다: RDS 로그 내보내기/파라미터 그룹, ElastiCache 로그 전송 설정,
  `rds:DownloadDBLogFilePortion` 같은 권한은 어느 정책에도 없다.
- CloudWatch Logs Insights(`logs:StartQuery` 등), `logs:Unmask`, `logs:GetLogEvents`,
  `logs:DescribeLogGroups` 를 쓰지 않는다(그룹 부재는 `ResourceNotFoundException` 으로 판별한다).
- 설정이 없거나 깨졌을 때 "조용히 비활성"으로 넘어가지 않는다 — 배포가 중단된다.

## 2. 배포 산출물 배선

### 2.1 트리거 이미지 (`trigger/Dockerfile`)
- `COPY db_logs/ /app/db_logs/` — 디렉터리 그대로 복사한다. 평탄화하면 `python3 -m db_logs` 와
  상대 import 가 깨진다.
- 복사 후 `__pycache__`/`*.pyc` 제거, 필수 모듈(`__init__.py`, `__main__.py`, `config.py`) 부재 시
  **빌드 실패**.
- `COPY config/ai-db-logs.yaml /app/config/ai-db-logs.yaml` — 이미지 점검용 기준 파일이며
  운영 설정의 출처가 아니다(출처는 ConfigMap).
- `RUN PYTHONPATH=/app python3 -m db_logs --validate --config /app/config/ai-db-logs.yaml`
  — 네트워크/AWS 호출 없는 오프라인 스키마 점검. 불일치면 이미지를 만들지 않는다.

### 2.2 Kubernetes (`trigger/deployment.yaml`, `setup/deploy-trigger.sh`)
- Deployment 환경변수 `DB_LOG_CONFIG=/config/ai-db-logs.yaml` (읽기전용 ConfigMap 마운트).
  이 값을 비우면 패키지 내부 기본값으로 내려가 운영자가 올린 한도·범위가 **조용히 무시**된다.
- ConfigMap 은 4개 파일로 만들어진다: `ai-trigger-rules.yaml`, `ai-analysis-exclusions.yaml`,
  `ai-deep-dive.yaml`, `ai-db-logs.yaml`. `dbops.aws/config-hash` 가 4개 전체를 포함하므로
  로그 설정만 바뀌어도 통제된 Pod 교체가 일어난다.
- 렌더러는 필수 환경변수 집합에 `DB_LOG_CONFIG` 를 포함하고, 그 값이 `/config/` 아래를 가리키면
  **그 파일이 ConfigMap 에 실제로 실려 있는지** 확인한다. 아니면 배포 중단.
- `ai-db-logs.yaml` 의 출처는 셸이 해석한 실제 경로다:
  `DB_LOG_CONFIG` → `${TRIGGER_CONFIG_DIR}/ai-db-logs.yaml` → `ai-agent/config/ai-db-logs.yaml`.

### 2.3 Lambda (`setup/deploy.sh`, Workshop 고유)
- 아카이브는 `lambda/invoke_harness.zip`. 핸들러 모듈은 `lambda/` 안에서 평탄하게 담고
  (`handler=invoke_harness.lambda_handler`), `db_logs` 는 `ai-agent/` 기준 `zip -qr` 로 덧붙여
  **패키지 디렉터리 구조를 보존**한다.
- `rm -f "${LAMBDA_ZIP}"` 를 먼저 수행한다. zip 은 기존 항목을 유지하므로, 지우지 않으면 삭제된
  모듈이 패키지에 남아 구버전 코드가 실행될 수 있다.
- 설정은 패키지 형제 경로 `config/ai-db-logs.yaml` 로 함께 담는다(임시 스테이지에서 복사하므로
  운영자가 다른 경로를 쓰더라도 Lambda 안의 경로는 동일하다).
- 담은 뒤 아카이브를 **검증**한다: `db_logs/__init__.py`, `db_logs/__main__.py`,
  `db_logs/config.py`, `config/ai-db-logs.yaml`, `invoke_harness.py` 존재 + 평탄화 금지.
- 로컬 경로와 Lambda 경로를 분리한다:
  - 로컬 검증·IAM 렌더 → `DB_LOG_CONFIG_FILE`(`DB_LOG_CONFIG` → `config/ai-db-logs.yaml`)
  - Lambda 환경변수 → `DB_LOG_CONFIG=/var/task/config/ai-db-logs.yaml`
  - `/var/task` 는 로컬에 없으므로 **export 하지 않는다**. 이 스크립트는 뒤에서
    `deploy-trigger.sh` 를 호출하고, 그쪽은 같은 변수를 로컬 파일 경로로 해석한다.

### 2.4 검증 게이트 (클라우드 접근 **전**)
두 스크립트 모두 AWS 를 건드리기 전에 끝낸다. Workshop `deploy.sh` 는 리전을
`aws configure get region` 으로 읽으므로, 게이트는 그 호출보다도 앞에 있다
(`aws sts get-caller-identity` 보다 앞인 것은 물론이다).

| 상황 | 결과 |
|---|---|
| `db_logs` 패키지 또는 `__main__.py` 부재 | **중단** (exit 1) |
| `ai-db-logs.yaml` 부재(해석 순서 전부 실패) | **중단** |
| `python3 -m db_logs --validate` 실패(설정 불량, exit 2) | **중단** |
| `enabled: false` | 계속 진행 + 경고 출력(운영자의 명시적 선택) |
| `enabled: true` 인데 자원 목록이 비었음 | **중단** (트리거 렌더러) |

`enabled:false` 로 배포하면 분석 증거에 DB 로그가 포함되지 않고, IAM 의 `DBLogsRead` 문장도
생성되지 않는다. 다시 켤 때는 `enabled:true` 로 바꾼 뒤 **재실행(재렌더링)** 이 필요하다.

## 3. IAM — 정확히 무엇이 열리는가

두 역할 모두 동작은 같다: **설정에서 유도한 로그 그룹 ARN 만** 열고, 비활성이면 문장을 제거한다.

### 3.1 트리거 역할 (`trigger/iam-policy.json` → 렌더링)
- 커밋된 템플릿의 `Resource` 는 `["RENDER_DB_LOG_GROUP_RESOURCES"]` 토큰 하나다.
- `setup/deploy-trigger.sh` 렌더러가 `db_logs.config.log_group_resources(config, account, region)`
  결과로 채운다. 렌더 후 `RENDER_` 토큰이 남으면 배포가 중단된다.
- 렌더러는 계정/리전 일치와 전역 와일드카드 금지를 재확인한다
  (`arn:aws(-cn|-us-gov)?:logs:<region>:<account>:log-group:…`, `:log-group:*` 금지).
- 자원 목록이 비면(= `enabled:false`) `DBLogsRead` 문장을 **통째로 제거**한다.

### 3.2 ElastiCache / 임의 그룹명 제약 (중요)
ElastiCache 로그 전송(LogDeliveryConfigurations)의 대상 로그 그룹명은 **임의**다. 따라서
`/aws/elasticache/*` 같은 **관리형 접두어만으로는 충분하지 않다** — 자동 발견은 되지만 조회는
AccessDenied 가 된다. 관리형 접두어 밖의 대상은 `servers[].log_groups[].log_group` 에 **명시**해야
권한이 생긴다. 배포 스크립트는 로그 그룹 이름 규칙을 **추측해서 만들지 않는다**. 그래서 전역
`logs:*` / `Resource: "*"` 를 쓰지 않는다.

### 3.3 Lambda 역할 (`setup/iam_policy.json` + `setup/deploy.sh` 렌더)
Workshop 의 `setup/iam_policy.json` 은 `sed` 로 계정/리전만 치환되는 정적 템플릿이다. 따라서
커밋된 JSON 의 `DBLogsRead` 자원(`/aws/rds/*`, `/aws/elasticache/*`)은 **최소 템플릿일 뿐이며
서버별 커버리지 근거가 아니다**(3.2 참조).

`deploy.sh` 의 `[DB-LOGS-IAM]` 블록이 **IAM 호출 전에** 그 목록을 교체한다:
1. `sed` 렌더 결과(`setup/.generated-iam_policy.json`)를 읽는다.
2. `db_logs.config.log_group_resources(config, ACCOUNT_ID, REGION)` 로 자원 목록을 유도한다.
   파티션(`aws` / `aws-cn` / `aws-us-gov`)은 패키지가 리전에서 유도한다.
3. 계정/리전 불일치, `:log-group:*` 전역 권한이면 **중단**한다(IAM 변경 없음).
4. `DBLogsRead` 의 `Resource` 를 교체한다. 자원 목록이 비면 문장을 제거한다.
5. `DBLogsRead` 외 **기존 문장은 하나도 바뀌지 않는다**(Sid 목록 동일성을 스크립트가 재확인하고,
   어긋나면 중단한다). 문장이 아예 없으면 산출물 손상으로 간주해 중단한다.
6. 렌더 후 `RENDER_DB_LOG_GROUP_RESOURCES` 토큰이 남아 있으면 중단한다.

허용 액션은 두 역할 모두 `logs:FilterLogEvents`, `logs:DescribeLogStreams` 뿐이다
(대상 식별용 `rds:Describe*` / `elasticache:Describe*` 는 기존 `TargetContextDescribe` 로 이미 허용,
`sts:GetCallerIdentity` 는 기본 허용이라 문장을 두지 않는다).

## 4. 증거의 한계 — 보고 시 함께 읽을 것
- 보이는 것은 **이미 내보내진 로그**뿐이다. 내보내기가 꺼져 있으면 "문제 없음"이 아니라
  "증거 없음"이다. 이 경로는 내보내기를 켜지 않는다.
- `enabled:false` 는 분석에서 DB 로그 증거가 **빠진다**는 뜻이다(없는데 있는 것처럼 보고되지 않는다).
- 설정에 명시되지 않은 임의 이름 로그 그룹은 권한이 없어 조회되지 않는다(3.2).
- 수집 오류는 해당 증거만 비활성 + 사유 보고로 처리되며, 다른 진단·메트릭 수집을 중단시키지 않는다.

## 5. 오프라인 회귀 테스트
`tests/test_db_logs_deployment.py` (Workshop 전용). AWS·클러스터·docker·`zip` 바이너리를 쓰지 않는다.
- 산출물 정적 검사(Dockerfile / deployment.yaml / 두 IAM 정책 / 두 배포 스크립트)
- `deploy.sh` 에 박힌 Lambda 패키지 검증기(`PYZIP`)를 추출해 `zipfile` 로 만든 레이아웃에 실행
  (정상 / 평탄화 / 설정 누락 / 모듈 누락 / 핸들러 누락)
- `deploy.sh` 에 박힌 IAM 후처리기(`PYPOL`)를 추출해 실제 설정으로 실행
  (관리형 접두어 밖 명시 매핑, `enabled:false` 문장 제거, 기타 문장 보존, 계정 불일치, 전역 와일드카드 거부)
- `deploy-trigger.sh` 를 stub `aws`/`kubectl` 로 실행: ConfigMap 적재·해시 변화, 설정 유도 ARN,
  운영자 설정 디렉터리 우선, 비활성 배포, 그리고 **AWS 호출 전 차단**(패키지/모듈/설정 부재·불량)
- `db_logs` 패키지가 들어오면 `RealPackageContractTest` 가 실제 패키지로 계약을 재확인한다
  (그때까지는 동일 계약의 stub 으로 돌아간다).

## 6. 이번 배선 범위에서 변경된 파일
| 파일 | 변경 |
|---|---|
| `setup/deploy.sh` | `[DB-LOGS-VALIDATE]` 게이트, `[DB-LOGS-PACKAGE]` 패키징·검증, `[DB-LOGS-IAM]` 설정 유도 렌더, Lambda `DB_LOG_CONFIG` 주입 |
| `setup/deploy-trigger.sh` | 게이트, ConfigMap 4번째 항목, 필수 환경변수·ConfigMap 정합 확인, 설정 유도 Logs 자원, 비활성 시 문장 제거 |
| `setup/iam_policy.json` | `DBLogsRead` 최소 템플릿 추가(기존 16개 문장 보존) |
| `trigger/Dockerfile` | `db_logs` 패키지·설정 복사, 필수 모듈 확인, 오프라인 `--validate` |
| `trigger/deployment.yaml` | `DB_LOG_CONFIG=/config/ai-db-logs.yaml`, 해시 4개 파일 |
| `trigger/iam-policy.json` | `DBLogsRead`(토큰 자원) 추가 |
| `tests/test_db_logs_deployment.py` | 신규(Workshop 전용 오프라인 회귀) |
| `tests/test_trigger_deployment.py` | 스테이징에 `db_logs` 산출물 추가(게이트가 먼저 돌기 때문) |
| `docs/ai-db-logs_ko.md` | 신규(이 문서) |

수집기 본체(`ai-agent/db_logs/*`)와 `config/ai-db-logs.yaml` 은 이 범위에 포함되지 않는다
(패키지 소유자 담당). 두 파일이 없으면 배포는 2.4 표대로 **중단**되고, 테스트는 동일 계약의
stub 으로 동작한다.
