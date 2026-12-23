# 시나리오 01: CPU 급등

## 상황

| 지표 | 값 |
|------|-----|
| CPU Utilization | 95% |
| DB Load (AAS) | 15 |
| 정상 범위 | CPU < 70%, DB Load < 4 |
| 알람 | `aiops-cpu-high-prod-db-01` |

RDS PostgreSQL 인스턴스에서 CPU 사용률이 95%까지 급등하고,
Performance Insights의 DB Load가 vCPU 수(4)의 3.75배인 15까지 상승.

---

## Evidence Chain

### Step 1: CloudWatch CPU 확인

```
Observe → CPU Utilization = 95% (임계치: 80%)
```

CloudWatch 메트릭에서 CPUUtilization이 지속적으로 95% 이상 유지됨을 확인합니다.

### Step 2: Performance Insights — DB Load

```
Investigate → DB Load = 15, Top Wait = CPU
```

PI에서 Active Sessions가 15로 확인. 대부분의 세션이 CPU wait 상태.

### Step 3: Performance Insights — Top SQL

```
Correlate → queryid=123 이 전체 DB Load의 68% 차지
```

PI Top SQL에서 단일 쿼리가 부하의 대부분을 차지하고 있음을 식별합니다.

### Step 4: Wait Event 분석

```
Correlate → Wait Event = CPU, Wait Event Type = CPU
```

Lock이나 IO가 아닌 순수 CPU 소비 문제임을 확인합니다.

### Step 5: pg_stat_statements 조회

```sql
SELECT queryid, calls, mean_exec_time, total_exec_time
FROM pg_stat_statements
WHERE queryid = 123;
```

```
Diagnose → mean_exec_time: 120ms → 2400ms (20배 증가)
```

### Step 6: EXPLAIN ANALYZE

```sql
EXPLAIN (ANALYZE, BUFFERS) SELECT * FROM orders WHERE customer_id = 'C-9981' AND status = 'pending';
```

```
결과:
  Seq Scan on orders (rows=50, rows_removed_by_filter=18,000,000)
  Buffers: shared read=245,760
  Execution Time: 2,387.432 ms
```

### Step 7: Root Cause 진단

```
Diagnose → Missing Index on orders(customer_id, status)
           → Full Table Scan (18M rows filtered)
           → CPU 과부하
```

---

## Action

**승인 수준**: 자동 (CREATE INDEX CONCURRENTLY는 Non-blocking)

```sql
CREATE INDEX CONCURRENTLY idx_orders_customer_status
ON orders (customer_id, status);
```

- `CONCURRENTLY` 옵션으로 서비스 중단 없이 인덱스 생성
- 기존 쿼리에 영향 없음

---

## Verify

| 지표 | Before | After | 변화 |
|------|--------|-------|------|
| CPU Utilization | 91% | 56% | ↓ 35%p |
| Query Latency | 2,400ms | 380ms | ↓ 84% |
| DB Load | 15 | 3.2 | ↓ 79% |
| Rows Removed by Filter | 18,000,000 | 0 | Index Scan |

---

## Harness 호출 예시

```python
import boto3
import json

client = boto3.client('bedrock-agentcore', region_name='ap-northeast-2')

response = client.invoke_agent_runtime(
    agentRuntimeArn='arn:aws:bedrock:ap-northeast-2:<YOUR_ACCOUNT_ID>:harness/dbops-workshop',
    runtimeSessionId='session-cpu-spike-001',
    payload=json.dumps({
            "alarm_name": "aiops-cpu-high-prod-db-01",
            "db_identifier": "prod-db-01",
            "alarm_state": "ALARM",
            "timestamp": "2026-08-22T03:15:00Z",
            "instruction": "DB 'prod-db-01'에서 CPU 95% 알람이 발생했습니다. Evidence Chain으로 진단하고 조치해주세요."
        }).encode("utf-8")
)

print(json.dumps(response, indent=2, ensure_ascii=False))
```

---

## 학습 포인트

- Seq Scan + 대량 rows_removed_by_filter = Missing Index의 전형적 패턴
- `CREATE INDEX CONCURRENTLY`는 Lock을 잡지 않아 프로덕션에서 안전
- Evidence Chain을 통해 "CPU 높다" → "어떤 쿼리가" → "왜 느린지" → "해결책" 순서로 진단
