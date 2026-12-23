# AI DBOps 운영 모드 설정 가이드

## 개요

AI DBOps Agent는 **두 가지 운영 모드**를 제공하여, 조직의 운영 방침에 따라 자동 조치 또는 리포트만 생성하도록 선택할 수 있습니다.

| 모드 | 동작 | 적합한 환경 |
|------|------|-------------|
| **Auto-Execute** | Agent가 진단 + 조치 자동 수행 + 사후 리포트 | 빠른 대응 필요, DevOps 문화, 비영업시간 |
| **Report-Only** | Agent가 진단 + 상세 리포트만 생성 (조치는 관리자 수행) | 변경 통제 엄격, 규제 환경, DBA 수동 관리 |

---

## 1. 설정 방법

### 1.1 Config 파일로 기본 모드 설정

`../config/operation_modes.yaml`의 `active_mode` 값을 변경합니다:

```yaml
# config/operation_modes.yaml

# 기본값: "report_only" (진단·권고만). 자동 실행은 "auto_execute"로 변경
active_mode: "report_only"
```

변경 후 Agent를 재시작하거나 Lambda를 재배포하면 적용됩니다.

> **기본값은 `report_only`입니다.** 자동 실행(`auto_execute`)은 명시적으로 켜야 하며, 유일한 방법은 **Lambda 환경변수 `OPERATION_MODE=auto_execute` 를 설정하고 재배포**하는 것입니다. (호출 payload·EventBridge Input 의 `"mode"` 는 현재 무시됩니다 — 아래 1.2 [AGT-005] 경고 참조.)

### 1.2 런타임 Override (호출 시 모드 전환) — ⚠️ 미구현 (향후 참고 설계)

> ⚠️ **[AGT-005] 현재 구현 상태 (중요)**: 아래 1.2~1.4의 호출별 `mode` payload·EventBridge
> `Input`의 `mode`·시간대별 동적 전환은 **현재 Lambda(invoke_harness.py)에 구현되어 있지 않습니다.**
> Lambda 는 운영 모드를 **배포 시 설정된 `OPERATION_MODE` 환경변수에서만** 읽습니다
> (`os.environ.get('OPERATION_MODE', 'report_only')`). payload/EventBridge 에 `mode` 를 넣어도
> 무시되며, 안전측 기본값 `report_only` 로 동작합니다. 아래 예시는 **향후 구현 시의 참고 설계**이며,
> 지금은 모드를 바꾸려면 Lambda 환경변수 `OPERATION_MODE` 를 변경·재배포해야 합니다.
>
> (payload/rule 레벨 override 를 구현하려면 allow-list 검증 + env 설정보다 넓힐 수 없다는 제약을
>  함께 넣어야 합니다 — 모델/이벤트 입력이 자동실행 범위를 임의로 확대하지 못하도록.)

config의 `runtime_override: true`는 **현재 코드에서 참조되지 않습니다**(위 [AGT-005] 경고 참조). 아래는 향후 payload 레벨 override를 구현할 경우의 참고 예시이며, 현재는 Harness 호출 시 `mode` 파라미터를 넣어도 무시되고 `OPERATION_MODE` 환경변수만 적용됩니다습니다.

```python
# Lambda에서 Harness 호출 시 mode 전달
import json

input_payload = {
    "message": "CPU 알람이 발생했습니다. 진단해주세요.",
    "mode": "report_only",  # ← 이 호출만 report_only로 동작
    "context": {
        "alarm_name": "aiops-mysql-cpu-high",
        "db_identifier": "auroramysql-dat302"
    }
}

response = client.invoke_agent_runtime(
    agentRuntimeArn=harness_id,
    runtimeSessionId=session_id,
    payload=json.dumps(input_payload).encode("utf-8"),
)
```

### 1.3 EventBridge 룰에서 모드 지정

정기 Health Check과 알람 대응에 서로 다른 모드를 적용할 수 있습니다:

```json
// eventbridge/mysql_scheduled_rule.json — 정기 점검은 Report-Only
{
  "Input": "{\"source\":\"eventbridge_schedule\",\"mode\":\"report_only\",\"db_identifier\":\"auroramysql-dat302\"}"
}

// eventbridge/mysql_alarm_rule.json — 알람 대응
// (Input 미지정 시 Lambda OPERATION_MODE(기본 report_only) 사용, auto_execute는 명시 전환 필요)
```

### 1.4 시간대별 모드 전환 (Advanced)

Lambda에서 현재 시간에 따라 모드를 동적으로 결정할 수 있습니다:

```python
# lambda/invoke_harness.py 내부
from datetime import datetime, timezone, timedelta

KST = timezone(timedelta(hours=9))
current_hour = datetime.now(KST).hour

# 영업시간(09~18시)에는 Report-Only, 비영업시간에는 Auto-Execute
if 9 <= current_hour < 18:
    mode = "report_only"
else:
    mode = "auto_execute"
```

---

## 2. 각 모드의 동작 상세

### 2.1 Auto-Execute 모드

```
CloudWatch Alarm
     ↓
[Tier 1] CloudWatch + Prometheus 종합 분석
     ↓
Root Cause 파악 + 조치 방향 결정
     ↓
[Tier 3] Action 자동 수행
     ↓
검증 (Before/After 메트릭 비교)
     ↓
사후 리포트 생성 → SNS/Slack/Email 전송
```

**사후 리포트 내용:**
- 어떤 문제가 발생했는지
- 어떤 메트릭(CloudWatch + Prometheus)을 근거로 판단했는지
- 어떤 조치를 수행했는지 (SQL, 시간, 소요시간)
- Before/After 메트릭 비교 결과
- 추가 권고사항

**예시 (Auto-Execute 사후 리포트):**
```json
{
  "incident_id": "INC-MYSQL-2026-08-24-001",
  "mode": "auto_execute",
  "signal": {
    "alarm": "aiops-mysql-cpu-high",
    "triggered_at": "2026-08-24T14:30:00+09:00"
  },
  "diagnosis": {
    "root_cause": "employees.email 컬럼에 인덱스 없음 → Full Table Scan (1M rows/query)",
    "evidence": {
      "cloudwatch": {"db_load_aas": 6.2, "top_wait": "io/table/sql/handler (92%)"},
      "prometheus": {"innodb_rows_read_per_sec": 5000000, "select_scan_per_sec": 40}
    }
  },
  "action_performed": {
    "sql": "CREATE INDEX idx_employees_email ON workshop_db.employees(email) ALGORITHM=INPLACE, LOCK=NONE",
    "executed_at": "2026-08-24T14:31:15+09:00",
    "duration_sec": 8.3
  },
  "verification": {
    "baseline": {"cpu_percent": 85, "db_load_aas": 6.2},
    "after": {"cpu_percent": 12, "db_load_aas": 0.6},
    "verdict": "RESOLVED",
    "improvement": {"cpu": "-86%", "db_load": "-90%"}
  }
}
```

### 2.2 Report-Only 모드

```
CloudWatch Alarm
     ↓
[Tier 1] CloudWatch + Prometheus 종합 분석
     ↓
Root Cause 파악 + 조치 방향 결정
     ↓
상세 권고 리포트 생성 → SNS/Slack/Email 전송
     ↓
관리자가 리포트를 보고 직접 조치 여부 결정
```

**상세 권고 리포트 내용:**
- 문제점 식별
- 판단 근거 (메트릭 상세)
- 권고 조치 (복사-실행 가능한 SQL)
- 조치 전 검증 스크립트 (관리자가 DB에서 직접 실행)
- 예상 결과 (이 값이 나오면 문제 맞음)
- 조치 후 검증 스크립트 (개선 확인 방법)
- 위험도 + 예상 소요시간
- 롤백 방법

**예시 (Report-Only 리포트):**

```markdown
# 🚨 AI DBOps 진단 리포트

## 문제 식별
employees 테이블에 대한 SELECT 쿼리 2건이 Full Table Scan을 수행 중.
매 호출마다 약 1,000,000 rows를 스캔하여 1건 반환.

## 판단 근거

| 메트릭 | 현재값 | 정상 범위 | 출처 |
|--------|--------|-----------|------|
| DB Load (AAS) | 6.2 | ~1.0 | CloudWatch PI |
| Top Wait Event | io/table/sql/handler (92%) | - | CloudWatch PI |
| innodb_rows_read/sec | 5,000,000 | ~50,000 | Prometheus |
| select_scan/sec | 40 | ~2 | Prometheus |
| buffer_pool_hit_ratio | 99.8% | >99% | Prometheus |
| CPUUtilization | 85% | <40% | CloudWatch |

## 근본 원인
`workshop_db.employees` 테이블의 `email` 및 `last_name` 컬럼에 인덱스가 없어
모든 조회가 Full Table Scan으로 실행됨.

## 권고 조치

### 조치 1: email 인덱스 생성
```sql
CREATE INDEX idx_employees_email
  ON workshop_db.employees(email)
  ALGORITHM=INPLACE, LOCK=NONE;
```

### 조치 2: last_name 인덱스 생성
```sql
CREATE INDEX idx_employees_lastname
  ON workshop_db.employees(last_name)
  ALGORITHM=INPLACE, LOCK=NONE;
```

## 조치 전 검증 (문제 확인 스크립트)

아래 쿼리를 DB에서 직접 실행하세요:

```sql
-- 현재 인덱스 확인
SHOW INDEX FROM workshop_db.employees;

-- 실행계획 확인 — "Table scan" 이 보이면 인덱스 부재 확정
EXPLAIN FORMAT=TREE
SELECT * FROM workshop_db.employees WHERE email = 'test@example.com';

-- rows_examined 확인
SELECT DIGEST_TEXT, SUM_ROWS_EXAMINED, COUNT_STAR,
       ROUND(SUM_ROWS_EXAMINED/COUNT_STAR) AS rows_per_call
FROM performance_schema.events_statements_summary_by_digest
WHERE DIGEST_TEXT LIKE '%employees%email%'
ORDER BY SUM_ROWS_EXAMINED DESC LIMIT 5;
```

### 예상 결과
- `SHOW INDEX`: email, last_name에 대한 인덱스 없음
- `EXPLAIN`: `-> Table scan on employees  (cost=... rows=1000000)`
- `rows_per_call` ≈ 1,000,000

## 조치 후 검증

인덱스 생성 후 아래를 실행하여 개선을 확인하세요:

```sql
-- 실행계획 재확인 — "Index lookup" 으로 변경되어야 함
EXPLAIN FORMAT=TREE
SELECT * FROM workshop_db.employees WHERE email = 'test@example.com';

-- DB Load 확인 (1~2분 후)
-- CloudWatch Database Insights 또는:
SHOW GLOBAL STATUS LIKE 'Threads_running';
-- 정상 범위(~5 이하)로 돌아왔으면 성공
```

### 예상 결과
- `EXPLAIN`: `-> Index lookup on employees using idx_employees_email (email='test@example.com')  (cost=1.0 rows=1)`
- DB Load: 6.2 → ~1.0 이하로 감소
- CPUUtilization: 85% → ~15% 이하로 감소

## 위험도: LOW ⬇️
- `ALGORITHM=INPLACE, LOCK=NONE` → 서비스 무중단 (DML 차단 없음)
- 인덱스 빌드 중 약간의 I/O 증가 가능 (1M rows: 약 5~15초 소요 예상)
- 인덱스 저장 공간 추가: ~30MB 예상 (email VARCHAR 기준)

## 롤백 방법
문제가 발생하면 아래로 인덱스를 제거하세요:
```sql
DROP INDEX idx_employees_email ON workshop_db.employees;
DROP INDEX idx_employees_lastname ON workshop_db.employees;
```
```

---

## 3. 리포트 전송 설정

### 3.1 SNS (이메일/Slack)

`../config/db_config.yaml`의 `sns_topic_arn`으로 리포트가 전송됩니다:

```yaml
aws:
  sns_topic_arn: "arn:aws:sns:us-west-2:123456789012:aiops-database-alerts"
```

Slack 연동: SNS → AWS Chatbot → Slack 채널

### 3.2 CloudWatch Logs

모든 리포트는 자동으로 CloudWatch Logs에 저장됩니다:

```yaml
aws:
  cloudwatch_log_group: "/aiops/reports"
```

### 3.3 DynamoDB (이력 관리)

인시던트 이력이 DynamoDB에 저장되어 추후 감사/분석에 활용됩니다:

```yaml
aws:
  dynamodb_table: "aiops-incident-history"
```

---

## 4. 조직별 권장 설정

| 조직 유형 | 권장 모드 | 근거 |
|-----------|-----------|------|
| **스타트업 / DevOps** | Auto-Execute | 빠른 대응, 인력 제한 |
| **금융 / 규제 산업** | Report-Only | 변경 통제, 감사 요구 |
| **일반 기업 (영업시간)** | Report-Only | 관리자 확인 후 조치 |
| **일반 기업 (비영업시간)** | Auto-Execute | 야간 자동 대응 |
| **개발/스테이징 환경** | Auto-Execute | 빠른 피드백 루프 |
| **프로덕션 (초기 도입)** | Report-Only | 신뢰 구축 기간 |
| **프로덕션 (안정화 후)** | Auto-Execute | 검증된 패턴만 자동 |

### 점진적 전환 전략

1. **1단계**: Report-Only로 시작 — Agent의 진단 정확도 검증
2. **2단계**: Low-risk Action만 Auto-Execute (ANALYZE, CREATE INDEX)
3. **3단계**: Medium-risk까지 Auto-Execute (검증된 패턴)
4. **4단계**: High-risk는 여전히 Report-Only (KILL, OPTIMIZE)

이를 위해 `action_classification`과 연동하여 Action별로 모드를 세분화할 수 있습니다:

```yaml
# config/operation_modes.yaml (Advanced)
active_mode: "hybrid"  # action risk에 따라 분기

hybrid_rules:
  low_risk: "auto_execute"     # ANALYZE, CREATE INDEX
  medium_risk: "auto_execute"  # REINDEX CONCURRENTLY
  high_risk: "report_only"    # KILL, OPTIMIZE, VACUUM FULL
  critical_risk: "report_only" # DROP, ALTER TABLE
```

---

## 5. 검증 및 테스트

### 모드 확인 명령

```python
# Harness 직접 호출로 현재 모드 확인
result = invoke_db_agent(
    message="현재 운영 모드가 무엇인지 알려줘.",
    context={"db_identifier": "auroramysql-dat302"}
)
# 응답: "현재 auto_execute 모드로 동작 중입니다."
```

### Report-Only 테스트

```python
# Report-Only 모드로 CPU 알람 시뮬레이션
result = invoke_db_agent(
    message="CPU가 85%입니다. 진단해주세요.",
    context={
        "alarm_name": "aiops-mysql-cpu-high",
        "db_identifier": "auroramysql-dat302",
        "mode": "report_only"  # [AGT-005] 현재 무시됨 — Lambda 는 OPERATION_MODE env 만 사용(payload mode 미반영)
    }
)
# 응답: 상세 리포트 (조치 미수행)
```

### Auto-Execute 테스트 (개발 환경에서만)

```python
result = invoke_db_agent(
    message="CPU가 85%입니다. 진단하고 조치해주세요.",
    context={
        "alarm_name": "aiops-mysql-cpu-high",
        "db_identifier": "auroramysql-dat302",
        "mode": "auto_execute"
    }
)
# 응답: 진단 + 조치 수행 + Before/After 검증 결과
```
