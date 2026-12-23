# AI DBOps — DB 로그 수집(db_logs) 배포·권한·한계 문서

작성: 2026-10-20. 범위: `ai-agent/db_logs` 패키지의 **배포·패키징·IAM 권한 배선**과 운영 한계.
**실제 AWS 배포·DB 실행·Git push 는 수행하지 않았다.** 이 문서는 PRODUCTION 저장소 기준이며,
WORKSHOP 은 동일 기능을 자체 스크립트 흐름으로 포팅한다(스크립트 이름·단계 번호가 다르다).

설정 스키마와 수집 동작의 소유자는 `db_logs` 패키지다(`ai-agent/config/ai-db-logs.yaml`).
이 문서는 그 설정이 **어떻게 이미지·Lambda·ConfigMap·IAM 에 실리는지**를 다룬다.

---

## 1. 무엇을 하고, 무엇을 하지 않는가

| 구분 | 내용 |
|---|---|
| 한다 | 이미 CloudWatch Logs 로 내보내진 로그를 **읽기**(`logs:FilterLogEvents`, `logs:DescribeLogStreams`) |
| 한다 | 대상 식별용 읽기(`rds:DescribeDBInstances/DBClusters`, `elasticache:DescribeCacheClusters/ReplicationGroups`, `sts:GetCallerIdentity`) |
| 하지 않는다 | 로그 **생산** 변경 — 로그 내보내기 설정, DB 파라미터 그룹, ElastiCache 로그 전송 설정을 바꾸지 않는다 |
| 하지 않는다 | CloudWatch Logs Insights(`StartQuery`/`GetQueryResults`) — 이 자동 경로에서는 쓰지 않는다 |
| 하지 않는다 | `logs:Unmask`(마스킹 해제), `logs:GetLogEvents`, DB 직접 접속, DB 로그파일 다운로드(`rds:DownloadDBLogFilePortion`) |

`sts:GetCallerIdentity` 는 계정 검증용으로 **필수**다. 거부되면 수집기는 아무 질의도 하지 않고
`account_verification_failed` 상태를 보고한다(조용히 비는 증거를 만들지 않는다).

ADOT(AWS Distro for OpenTelemetry)는 이 경로에 **쓰이지 않으며 필요하지도 않다**. 로그 조회는
CloudWatch Logs API 직접 호출이다. 메트릭 수집 쪽 구성은 이 문서의 범위가 아니다.

---

## 2. 배포 산출물 배선

### 2.1 트리거 이미지 (`ai-agent/trigger/Dockerfile`)

```
COPY db_logs/ /app/db_logs/            # 패키지 구조 유지(평탄화 금지)
RUN  ... __pycache__/*.pyc 제거 + __init__/__main__/config.py 존재 확인 + import 확인
COPY config/ai-db-logs.yaml /app/config/ai-db-logs.yaml
RUN  PYTHONPATH=/app python3 -m db_logs --validate --config /app/config/ai-db-logs.yaml
```

* 디렉터리 전체 복사: 모듈이 추가되어도 Dockerfile 수정이 필요 없고, 평탄화하면
  `python3 -m db_logs` 와 상대 import 가 깨진다.
* 마지막 `RUN` 은 **오프라인 점검**이다(클라우드 호출 없음). 패키지와 설정 스키마가 어긋나면
  이미지를 만들지 않는다.
* 이미지 안의 `/app/config/ai-db-logs.yaml` 은 **점검용 기준 파일**이며 운영 설정의 출처가 아니다.
  운영 출처는 항상 ConfigMap 이고, 경로는 `DB_LOG_CONFIG` 가 명시한다.

### 2.2 Kubernetes (`ai-agent/trigger/deployment.yaml`, `setup/deploy-trigger.sh`)

* Deployment 환경변수: `DB_LOG_CONFIG=/config/ai-db-logs.yaml` (필수. 렌더러가 누락을 거부한다)
* ConfigMap `ai-trigger-config` 의 데이터 키는 4개로 늘었다:
  `ai-trigger-rules.yaml`, `ai-analysis-exclusions.yaml`, `ai-deep-dive.yaml`, **`ai-db-logs.yaml`**
* `dbops.aws/config-hash` 가 4개 파일 전체를 덮는다 → **수집 설정만 바꿔도 Pod 가 교체된다**
  (의도된 통제 재시작).
* 렌더러는 `DB_LOG_CONFIG` 가 `/config/` 아래를 가리키면 그 파일이 ConfigMap 에 실제로 실려
  있는지 확인하고, 아니면 배포를 중단한다. 이미지 사본으로 조용히 대체되면 운영자가 의도한
  제외 범위·한도·`enabled:false` 가 무시될 수 있기 때문이다.

설정 파일 해석 순서(배포 스크립트와 런타임이 동일):
`DB_LOG_CONFIG` → `<TRIGGER_CONFIG_DIR>/ai-db-logs.yaml` → `<ai-agent>/config/ai-db-logs.yaml`

### 2.3 Lambda (`ai-agent/setup/deploy.sh`)

```
rm -f "${LAMBDA_ZIP}"                                   # 이전 아카이브 잔여물 제거
zip -j  ... lambda/invoke_harness.py lambda/aiops_common.py
zip -r "${LAMBDA_ZIP}" db_logs -x '*__pycache__*' '*.pyc'   # 패키지 구조 보존(-j 금지)
(cd <stage> && zip "${LAMBDA_ZIP}" config/ai-db-logs.yaml)  # 패키지 형제 경로로 동봉
python3 ... zip 내부에 db_logs/__init__.py, __main__.py, config.py, config/ai-db-logs.yaml 존재 확인
```

Lambda 환경변수 `DB_LOG_CONFIG=/var/task/config/ai-db-logs.yaml`. 이 값은 **export 하지 않는다** —
같은 스크립트가 뒤에서 `deploy-trigger.sh` 를 호출하고, 그쪽은 같은 이름을 *로컬 파일 경로*로
해석하기 때문이다(`/var/task` 는 로컬에 없다).

### 2.4 검증 게이트 (클라우드 변경 **전**)

`setup/deploy.sh` 와 `setup/deploy-trigger.sh` 둘 다, 첫 AWS 호출보다 먼저 수행한다.

| 상황 | 결과 |
|---|---|
| `db_logs/__init__.py` 또는 `__main__.py` 없음 | **중단** (산출물 손상) |
| `ai-db-logs.yaml` 해석 실패(세 경로 모두 없음) | **중단** |
| `python3 -m db_logs --validate` 실패(exit 2) | **중단** |
| 위 모두 통과 + `enabled: true` | 진행. IAM Logs 문장 렌더링 |
| 위 모두 통과 + `enabled: false` | **진행**(운영자의 명시적 비활성화). 비활성 상태를 출력하고, IAM Logs 문장은 생성하지 않는다 |

"패키지·설정이 없으면 조용히 비활성"은 허용하지 않는다. 그 경우 분석에서 로그 증거가 사라지는데
그 사실이 리포트에도 남지 않기 때문이다. 반대로 `enabled:false` 는 정상 운영 선택이므로 배포를
막지 않고, 로그 생산 설정을 강제로 켜지도 않는다. 다시 켤 때는 `enabled:true` 로 바꾼 뒤
스크립트를 재실행해야 한다(IAM·ConfigMap 재렌더링 필요).

---

## 3. IAM — 정확히 무엇이 열리는가

### 3.1 트리거 역할 (`ai-agent/trigger/iam-policy.json` → 렌더링)

```json
{ "Sid": "DBLogsRead",
  "Action": ["logs:FilterLogEvents", "logs:DescribeLogStreams"],
  "Resource": ["<db_logs.config.log_group_resources(config, account, region) 결과>"] }
```

자원 목록은 **설정에서 유도**된다. 배포 스크립트가 로그 그룹 이름 규칙을 추측해 만들지 않는다.
`log_group_resources()` 가 돌려주는 ARN 형식은
`arn:<partition>:logs:<region>:<account>:log-group:<name>:*` 이고, 구성은 다음과 같다.

| 출처 | 내용 |
|---|---|
| `scope.iam_discovery_group_patterns` (기본 `/aws/rds/*`, `/aws/elasticache/*`) | 동적 탐색용 관리형 접두어. 설정에서 조정·제거 가능 |
| `servers[].log_groups[].log_group` | 운영자가 명시한 그룹 **이름**(ARN 합성 없음) |
| `servers[].cloudtrail_log_group` | 선택적 CloudTrail 그룹 매핑 |

배포 렌더러가 추가로 재확인하는 것:
계정·리전이 현재 자격증명과 일치할 것, 그리고 `:log-group:*` 같은 **전역 와일드카드 금지**.
어긋나면 렌더링 자체가 실패한다. 파티션(`aws`/`aws-cn`/`aws-us-gov`)은 패키지가 리전에서 유도한다.

`enabled:false` 또는 자원 목록이 비면 이 문장은 **통째로 제거**된다(교차판별 비활성 시
Bedrock 문장을 제거하는 기존 방식과 동일).

대상 식별용 `rds:*Describe*` / `elasticache:*Describe*` 는 기존 `TargetContextDescribe` 문장이
이미 허용한다(새로 추가하지 않았다). `sts:GetCallerIdentity` 는 모든 주체에 기본 허용이다.

### 3.2 ElastiCache 제약 (중요)

ElastiCache 의 `LogDeliveryConfigurations` 대상 로그 그룹 이름은 **운영자가 임의로 정한다**.
보장된 네이밍 규칙이 없다.

* 자동 발견은 대상을 "찾을" 수 있지만 **권한을 만들어 주지 않는다**. 관리형 접두어
  (`/aws/elasticache/*`) 밖에 있는 대상은 조회 시 `AccessDenied` 가 되고, 보고는
  "비활성"이 아니라 **"확인 불가(권한/그룹 없음)"** 로 남는다.
* 정확히 읽어야 하면 `servers[].log_groups[].log_group` 에 이름을 명시해야 한다. 그러면
  그 이름만 IAM 자원에 추가된다. 전역 `logs:*` 나 `Resource:"*"` 로 우회하지 않는다.

### 3.3 Lambda 역할 (`ai-agent/setup/iam_policy.json` + `setup/deploy.sh` 렌더)

커밋된 `setup/iam_policy.json` 은 **정적 템플릿**이다. `DBLogsRead` 문장의 자원은 관리형 접두어
두 개(`/aws/rds/*`, `/aws/elasticache/*`)뿐이며, 이 JSON 파일 자체는 **서버별 권한 완전성의
근거가 아니다**.

`setup/deploy.sh` 는 IAM 을 변경하기 **전에** 이 템플릿을 설정 유도 값으로 교체한다
(`[DB-LOGS-IAM BEGIN/END]` 블록, 트리거 역할과 같은 `log_group_resources()` 호출).

| 상황 | 렌더 결과 |
|---|---|
| `enabled: true` | `DBLogsRead.Resource` = `log_group_resources(config, account, region)`. 관리형 접두어 + **설정에 명시된 임의 이름 그룹**(ElastiCache 로그 전송 대상, 사전 전달된 EC2/ODB 그룹, `cloudtrail_log_group`) |
| `enabled: false` | `DBLogsRead` 문장 **삭제** |
| 계정·리전 불일치 또는 전역 와일드카드 | **중단**(IAM 호출 전) |
| 템플릿에 `DBLogsRead` 문장이 없음 | **중단**(산출물 손상) |

즉 트리거 역할과 Lambda 역할의 동작은 같다: 자원은 설정에서 유도되고, 비활성이면 권한이
사라지고, 이름 규칙을 추측해 만들지 않는다. 차이는 **렌더 시점의 입력뿐**이다(트리거는
ConfigMap 에 실릴 파일, Lambda 는 zip 에 동봉될 같은 파일).

전제 조건: 운영자가 `servers[].log_groups[].log_group` 에 임의 이름 그룹을 적어야 그 그룹이
자원 목록에 들어간다. 적지 않으면 자동 발견은 대상을 찾아도 조회가 `AccessDenied` 가 되고
"확인 불가"로 보고된다(3.2 참조).

기존 레거시 진단 도구가 Insights 를 쓰는 경우 그 권한은 이 변경의 범위 밖이며 해당 역할에서
따로 관리한다(이번에 추가·제거하지 않았다). 참고로 이 정적 템플릿의 일부 기존 문장에는
`_comment` 키가 남아 있는데(예: `SecretsManagerAccess`), 이는 이번 변경과 무관한 기존 사항이다 —
새로 추가한 `DBLogsRead` 문장에는 주석 키를 넣지 않았다.

---

### 3.3b 정책 생성 ≠ 역할 연결 (`[DB-LOGS-ATTACH]`)

`deploy.sh` 는 `aiops-agent-policy` 를 생성/버전 갱신하지만 기존 흐름에는 **역할 연결
(attach-role-policy) 단계가 없었다**. 연결이 외부에서 이루어졌다고 가정하면, 정책에 DBLogsRead
가 들어 있어도 실제 수집은 `AccessDenied` 가 되고 "로그 없음"이 "문제 없음"으로 오해될 수 있다.

`[DB-LOGS-ATTACH BEGIN/END]` 블록이 이 공백을 닫는다.

| 상황 | 동작 |
|---|---|
| 실행 역할 확인 | 역할 이름을 규칙으로 추측하지 않고 `lambda get-function-configuration --query Role` 로 **배포된 함수의 실제 역할**을 읽는다(관례적인 `${PROJECT}-lambda-role` 이 아니어도 그 역할을 쓴다) |
| 역할 조회 실패 | **중단** (IAM 호출 전) |
| 정책이 그 역할에 연결됨 | 통과, IAM 변경 없음 |
| 연결 안 됨 + 기본값 | **중단**(fail-fast). 역할 관리자용 `attach-role-policy` 명령, `ALLOW_IAM_POLICY_ATTACH=true` 재실행, `enabled:false` 세 가지 선택지를 출력 |
| 연결 안 됨 + `ALLOW_IAM_POLICY_ATTACH=true` | 확인된 그 역할에만 연결 수행. 실패 시 **중단** |
| `enabled: false` | 검증 생략 — 기존 바인딩을 그대로 두고, 권한을 새로 붙이지 않는다 |

IAM 변경은 운영자가 명시적으로 허용할 때만 일어난다. 기본 경로는 "조용히 권한을 붙이는" 대신
"무엇이 빠졌는지 알려주고 멈춘다".

### 3.4 교차 계정(cross-account)은 지원 범위 밖 — 조용히 넘어가지 않는다

`CROSS_ACCOUNT_ROLE_NAME` 같은 역할 위임 경로는 이번 배선에 **없다**. 수집은 실행 계정의
CloudWatch Logs 만 읽는다.

| 지점 | 동작 |
|---|---|
| 배포(`deploy-trigger.sh` 렌더러, `deploy.sh` `[DB-LOGS-IAM]`) | 설정의 `account_id`·`region` 이 `sts:GetCallerIdentity` 계정/배포 리전과 다르면 **중단**. 다른 계정 ARN 을 정책에 넣지 않는다 |
| 런타임(`db_logs/collector.py`) | 대상 계정이 실행 계정과 다르면 수집을 건너뛰고 사유 `execution_account_differs_from_target_account_no_cross_account_fallback` 를 남긴다 — 증거는 **"확인 불가"** 로 보고되며 "문제 없음"이 아니다 |

즉 교차 계정 대상은 (a) 배포 시 잘못된 권한을 만들지 않고, (b) 런타임에 침묵하지 않는다.
필요하면 대상 계정마다 이 배선을 따로 배포하는 것이 현재의 유일한 방법이다.

### 3.5 조회 창·한도 경고

`[1/6b]` 게이트는 `--validate` 가 돌려준 JSON 을 그대로 출력하며 여기에 `limits`(창 길이,
그룹·페이지·이벤트·바이트 상한)가 포함된다. 운영자는 배포 로그에서 실제 적용될 창과 상한을
확인할 수 있다. 창 설정 자체의 정합성(`default_window_seconds <= max_window_seconds` 등)은
`db_logs/config.py` 가 검증하며 위반 시 **exit 2 → 배포 중단**이다. 창 경계의 지연 도착과
상한 절단이 결론에 미치는 영향은 5장을 함께 읽어야 한다.

## 4. 엔진별 지원 범위 — "내보내진 로그"만 보인다

아래 "원천 설정"이 꺼져 있으면 CloudWatch Logs 그룹 자체가 없거나 비어 있다. 그 상태의 보고는
**"비활성"이 아니라 "확인 불가/없음"** 이다. 수집기는 로그 생산을 켜지 않는다.

| 대상 | 원천 설정(서버마다 다름) | 비고 |
|---|---|---|
| RDS/Aurora MySQL·MariaDB | 로그 내보내기(`error`, `slowquery`, `general`, `audit`) + `slow_query_log`, `long_query_time`, `log_output=FILE` | 파라미터 그룹 값이 서버마다 다르다. `general`/`audit` 은 양이 커서 기본 수집 대상이 아니다 |
| RDS/Aurora PostgreSQL | 로그 내보내기(`postgresql`) + `log_min_duration_statement`, `log_statement`, `log_line_prefix` | 느린 쿼리 로깅 임계값이 서버마다 다르다 |
| RDS Oracle | 로그 내보내기(`alert`, `audit`, `trace`, `listener`) | 기본은 `alert`. 나머지는 명시 추가 |
| RDS SQL Server | 로그 내보내기(`error`, `agent`) | |
| ElastiCache Valkey/Redis OSS | 로그 전송 설정(`slow-log`, `engine-log`) + 대상=CloudWatch Logs + 형식(text/json) | **대상 그룹명이 임의** → 3.2 참조 |
| ElastiCache Memcached | 엔진 로그 없음 | 수집 대상 아님 |
| DynamoDB | **엔진 로그가 없다** | CloudTrail 데이터 이벤트는 성격이 다른 감사 로그이며(요청 메타데이터, 쿼리 텍스트 아님) 선택적으로 `servers[].cloudtrail_log_group` 매핑이 있을 때만 읽는다. 별도 비용·설정이 필요하다 |
| EC2 자가 운영 DB / Oracle Database@AWS(ODB) | CloudWatch Agent 등으로 **이미 전달된** 그룹만 | 자동 발견 규칙이 없다. `servers[].log_groups[]` 에 이름을 명시한 것만 읽는다 |

Aurora 는 클러스터 멤버마다 로그 스트림이 나뉜다. 그래서 `logs:DescribeLogStreams` 가 필요하고,
공용 그룹(`scope: shared`)은 설정에서 정확한 스트림 이름을 요구한다(범위를 넓게 추정하지 않는다).

---

## 5. 증거의 한계 — 보고 시 반드시 함께 읽을 것

* **지연 도착(late arrival)**: CloudWatch Logs 는 이벤트가 늦게 색인될 수 있다. 조회 창
  바로 앞·뒤 구간은 다음 조회에서야 보일 수 있고, 설정된 겹침 범위를 넘는 지연은 보장되지 않는다.
  "로그에 없음"은 "사건이 없었음"이 아니다.
* **상한 절단(capped)**: `limits.*`(창 길이, 그룹 수, 페이지 수, 이벤트 수, 출력 바이트)에 걸린
  결과는 **일부**다. 잘린 수집물을 완전한 증거처럼 해석하면 안 된다. 수집기는 절단 사실을
  상태로 보고한다.
* **생성 여부 불명 ≠ 비활성**: 그룹이 없거나 권한이 없을 때 보고는 "확인 불가"다. 로그 설정이
  꺼져 있다고 단정하지 않는다.
* **비용은 고정이 아니다**: CloudWatch Logs 는 조회(스캔)·저장·수집량에 따라 과금되고, 로그
  볼륨과 조회 빈도에 따라 달라진다. 고정 비용을 전제로 한도를 올리지 말 것. `general`/`audit`
  같은 대량 로그를 기본 수집에 넣지 않은 이유도 같다.
* **수집 실패는 분석을 멈추지 않는다**: 로그 수집 오류(권한·없는 그룹·타임아웃)는 해당 증거를
  "없음/확인 불가"로 남기고 끝난다. 다른 진단·메트릭 수집을 중단시키지 않는다.

---

## 6. 변경된 파일 (이번 배선 범위)

| 파일 | 변경 |
|---|---|
| `ai-agent/trigger/Dockerfile` | `db_logs` 패키지 복사(구조 보존)·필수 모듈 확인·오프라인 `--validate`, 기준 설정 사본 |
| `ai-agent/trigger/deployment.yaml` | `DB_LOG_CONFIG=/config/ai-db-logs.yaml` 환경변수, ConfigMap/해시 주석 갱신 |
| `ai-agent/trigger/iam-policy.json` | `DBLogsRead` 문장(토큰 `RENDER_DB_LOG_GROUP_RESOURCES`) |
| `ai-agent/setup/deploy-trigger.sh` | 클라우드 호출 전 검증 단계, ConfigMap 4번째 항목, `log_group_resources()` 기반 IAM 렌더링, 전역 와일드카드·계정 불일치 차단 |
| `ai-agent/setup/deploy.sh` | 클라우드 변경 전 검증(`[DB-LOGS-VALIDATE]`), 패키지 보존 zip + 설정 동봉(`[DB-LOGS-PACKAGE]`), Lambda `DB_LOG_CONFIG` |
| `ai-agent/setup/iam_policy.json` | `DBLogsRead` 문장(정적 템플릿: 관리형 접두어 기본값) |
| `ai-agent/setup/deploy.sh` (추가 블록) | `[DB-LOGS-IAM]` — IAM 변경 전 `DBLogsRead` 자원을 설정 유도 값으로 교체, 비활성 시 문장 제거 |
| `ai-agent/tests/test_db_logs_deployment.py` | 신규 오프라인 배선·권한 회귀 테스트 |
| `ai-agent/tests/test_trigger_deployment.py` | 스테이징에 `db_logs`+설정 추가(기존 계약 변경 없음) |
