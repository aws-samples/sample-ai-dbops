# 시나리오 02: Lock 경합 (Production)

## 상황

| 지표 | 값 | 소스 |
|------|-----|------|
| DB Load | 12 (AAS) | Performance Insights |
| Top Wait | Lock:transactionid | PI |
| pg_locks blocked | 8 | DB 직접 |
| lock_wait_time rate | 급증 | Prometheus |
| 알람 | `aiops-lock-high-prod-db-01` | EventBridge |

---

## Evidence Chain (3중 소스)

### Step 1: Prometheus — Lock 메트릭 감지

```promql
# PostgreSQL Lock 대기 세션 수
sum(pg_std_lock_counts_waiting_count{datname="production"})  # 기본 exporter엔 granted 라벨 없음 → 커스텀 pg_std_lock_counts(waiting_count) 사용

# 최장 활성 트랜잭션 경과초(게이지) — rate() 금지(값 하락을 리셋으로 오인). 최근 창의 최대값 사용
max_over_time(pg_stat_activity_max_tx_duration{state="active"}[5m])

# MySQL InnoDB Lock Waits
rate(mysql_global_status_innodb_row_lock_waits[5m])

# SQL Server Lock Waits
rate(sqlserver_std_wait_stats_wait_time_ms{wait_type=~"LCK_M_.*",instance="prod-db-01"}[5m])
```

```
Detect → Lock 대기 세션 8개, 대기시간 증가 추세
```

### Step 2: DB 직접 — Lock Chain 분석

#### PostgreSQL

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

#### MySQL (InnoDB Lock)

```sql
SELECT r.trx_id AS waiting_trx_id,
       r.trx_mysql_thread_id AS waiting_pid,
       r.trx_query AS waiting_query,
       b.trx_id AS blocking_trx_id,
       b.trx_mysql_thread_id AS blocking_pid,
       b.trx_query AS blocking_query,
       TIMESTAMPDIFF(SECOND, b.trx_started, NOW()) AS blocking_duration_sec
FROM performance_schema.data_lock_waits w
JOIN information_schema.innodb_trx b ON b.trx_id = w.BLOCKING_ENGINE_TRANSACTION_ID
JOIN information_schema.innodb_trx r ON r.trx_id = w.REQUESTING_ENGINE_TRANSACTION_ID;
```

#### SQL Server (Wait Stats)

```sql
SELECT session_id AS blocked_pid,
       blocking_session_id AS blocking_pid,
       wait_type,
       wait_time / 1000.0 AS wait_time_sec,
       t.text AS blocked_query
FROM sys.dm_exec_requests r
CROSS APPLY sys.dm_exec_sql_text(r.sql_handle) t
WHERE blocking_session_id != 0;
```

### Step 3: Blocking PID 상세

```
Diagnose → PID 4821: idle in transaction, 15분 지속
           Application: batch-processor
           8개 세션 블로킹 중
```

### Step 4: Prometheus — 영향도 시계열 분석

```promql
# 블로킹 시작 시점과 응답시간 상관관계
histogram_quantile(0.95, rate(http_request_duration_seconds_bucket{service="order-api"}[5m]))

# 트랜잭션 처리량 감소
rate(pg_stat_database_xact_commit{datname="production"}[5m])
```

```
Correlate → 블로킹 시작 15:15 → P95 응답시간 즉시 상승
            TPS 450 → 180 (60% 감소)
```

---

## Action

**승인 수준**: Human Approval 필요 ⚠️

### PostgreSQL

```sql
SELECT pg_terminate_backend(4821);
```

### MySQL

```sql
KILL 4821;
```

### SQL Server

```sql
KILL 4821;
```

### 승인 요청 메시지

```
🔴 Lock 경합 감지 — 승인 요청

상황:
- PID 4821 (batch-processor)이 15분간 idle in transaction
- 8개 세션 블로킹, TPS 60% 감소

3중 소스 확인:
- CloudWatch: DB Load 12 ✓
- Prometheus: lock_wait 급증, P95 latency 8.2s ✓
- DB 직접: pg_locks 8 blocked ✓

제안 조치: pg_terminate_backend(4821)
영향: 해당 트랜잭션 ROLLBACK

승인하시겠습니까? [Y/N]
```

---

## Verify (3중 소스)

| 지표 | Before | After | 소스 |
|------|--------|-------|------|
| Blocked Sessions | 8 | 0 | DB 직접 |
| Lock Wait Rate | 12/sec | 0/sec | Prometheus |
| DB Load | 12 | 3.5 | PI |
| P95 Latency | 8,200ms | 450ms | Prometheus |
| TPS | 180 | 450 | Prometheus |

### Prometheus 검증

```promql
# Lock 해제 확인
sum(pg_std_lock_counts_waiting_count{datname="production"})  # 기본 exporter엔 granted 라벨 없음 → 커스텀 pg_std_lock_counts(waiting_count) 사용

# 응답시간 정상화
histogram_quantile(0.95, rate(http_request_duration_seconds_bucket{service="order-api"}[5m]))
```

---

## Harness 호출 예시

```python
import boto3
import json

client = boto3.client('bedrock-agentcore', region_name='ap-northeast-2')

response = client.invoke_agent_runtime(
    agentRuntimeArn='arn:aws:bedrock:ap-northeast-2:<YOUR_ACCOUNT_ID>:harness/dbops-prod',
    runtimeSessionId='session-lock-001',
    payload=json.dumps({
            "alarm_name": "aiops-lock-high-prod-db-01",
            "db_identifier": "prod-db-01",
            "alarm_state": "ALARM",
            "timestamp": "2026-08-22T09:30:00Z",
            "data_sources": ["cloudwatch", "prometheus", "db_direct"],
            "instruction": "DB 'prod-db-01'에서 Lock 경합이 감지되었습니다. 3중 소스로 Blocking chain을 분석하고 조치를 제안해주세요."
        }).encode("utf-8")
)

print(json.dumps(response, indent=2, ensure_ascii=False))
```

---

## 학습 포인트

- 엔진별 Lock 진단 뷰가 다름 → 통합 추상화 계층 필요
- MySQL 8.0+: `performance_schema.data_lock_waits` 사용 권장 (기존 `innodb_lock_waits` deprecated)
- SQL Server: `sys.dm_os_wait_stats`로 전체 wait 분포 확인
- Prometheus time-series로 "언제부터 블로킹이 시작됐는지" 정확히 추적 가능
- 예방: `idle_in_transaction_session_timeout` (PG), `innodb_lock_wait_timeout` (MySQL)
