# 시나리오 02: Lock 경합

## 상황

| 지표 | 값 |
|------|-----|
| DB Load | 급증 (AAS 12) |
| Top Wait Event | Lock:transactionid |
| Blocked Sessions | 8개 |
| 알람 | `aiops-lock-high-prod-db-01` |

다수의 세션이 Lock 대기 상태로 진입하며 DB Load가 급증.
서비스 응답시간이 전반적으로 증가하는 상황.

---

## Evidence Chain

### Step 1: Performance Insights — Wait Event

```
Detect → DB Load↑, Top Wait = Lock:transactionid
```

PI에서 Active Sessions의 대부분이 Lock wait 상태임을 확인합니다.

### Step 2: pg_locks 조회

```sql
SELECT blocked_locks.pid AS blocked_pid,
       blocking_locks.pid AS blocking_pid,
       blocked_activity.query AS blocked_query,
       blocking_activity.query AS blocking_query,
       blocking_activity.state AS blocking_state,
       now() - blocking_activity.xact_start AS blocking_duration
FROM pg_locks blocked_locks
JOIN pg_locks blocking_locks
  ON blocking_locks.locktype = blocked_locks.locktype
  AND blocking_locks.database = blocked_locks.database
  AND blocking_locks.relation = blocked_locks.relation
  AND blocking_locks.pid != blocked_locks.pid
JOIN pg_stat_activity blocked_activity ON blocked_activity.pid = blocked_locks.pid
JOIN pg_stat_activity blocking_activity ON blocking_activity.pid = blocking_locks.pid
WHERE NOT blocked_locks.granted;
```

```
결과:
  blocking_pid: 4821
  blocking_query: UPDATE accounts SET balance = balance - 500 WHERE id = 1001
  blocking_state: idle in transaction
  blocking_duration: 00:15:32
  blocked_sessions: 8개
```

### Step 3: Blocking PID 상세 분석

```sql
SELECT pid, usename, application_name, client_addr,
       xact_start, state, query
FROM pg_stat_activity
WHERE pid = 4821;
```

```
Diagnose → PID 4821이 15분간 idle in transaction 상태
           → 8개 세션 블로킹 중
           → 애플리케이션: batch-processor
```

### Step 4: 영향도 평가

```
Correlate → 8개 블로킹 세션 모두 accounts 테이블 대상
           → 서비스 전반 응답시간 증가
           → 비즈니스 임팩트: HIGH
```

---

## Action

**승인 수준**: Human Approval 필요 ⚠️

세션 종료는 데이터 정합성에 영향을 줄 수 있으므로 반드시 운영자 승인이 필요합니다.

```sql
-- 승인 후 실행
SELECT pg_terminate_backend(4821);
```

### 승인 요청 메시지 예시

```
🔴 Lock 경합 감지 — 승인 요청

상황:
- PID 4821 (batch-processor)이 15분간 idle in transaction
- 8개 세션이 블로킹되어 서비스 영향 중

제안 조치:
- pg_terminate_backend(4821) 실행

영향:
- 해당 트랜잭션 ROLLBACK됨
- 블로킹된 8개 세션 즉시 해제

승인하시겠습니까? [Y/N]
```

---

## Verify

| 지표 | Before | After | 변화 |
|------|--------|-------|------|
| Blocked Sessions | 8 | 0 | ✅ 해제 |
| Lock Wait Events | 12/sec | 0/sec | ✅ 정상 |
| DB Load | 12 | 3.5 | ↓ 71% |
| 응답시간 (P95) | 8,200ms | 450ms | ↓ 95% |

---

## Harness 호출 예시

```python
import boto3
import json

client = boto3.client('bedrock-agentcore', region_name='ap-northeast-2')

response = client.invoke_agent_runtime(
    agentRuntimeArn='arn:aws:bedrock:ap-northeast-2:<YOUR_ACCOUNT_ID>:harness/dbops-workshop',
    runtimeSessionId='session-lock-001',
    payload=json.dumps({
            "alarm_name": "aiops-lock-high-prod-db-01",
            "db_identifier": "prod-db-01",
            "alarm_state": "ALARM",
            "timestamp": "2026-08-22T09:30:00Z",
            "instruction": "DB 'prod-db-01'에서 Lock 경합이 감지되었습니다. Blocking 세션을 식별하고 조치를 제안해주세요."
        }).encode("utf-8")
)

print(json.dumps(response, indent=2, ensure_ascii=False))
```

---

## 학습 포인트

- `idle in transaction` 상태가 장시간 지속되면 Lock 경합의 주요 원인
- 세션 종료는 반드시 Human Approval 필요 (데이터 정합성 위험)
- `idle_in_transaction_session_timeout` 파라미터 설정으로 예방 가능
- 애플리케이션 레벨에서 트랜잭션 타임아웃 설정 권장
