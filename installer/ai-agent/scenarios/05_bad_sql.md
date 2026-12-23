# 시나리오 05: 비효율 쿼리 (Production)

## 상황

| 지표 | 값 | 소스 |
|------|-----|------|
| mean_exec_time (queryid=456) | 85ms → 3,200ms | DB 직접 |
| query exec rate | 450/min | Prometheus |
| CPU Utilization | 82% | CloudWatch |
| Top SQL contribution | 72% of total_exec_time | PI |
| 알람 | `aiops-query-latency-prod-db-01` | EventBridge |

---

## Evidence Chain (3중 소스)

### Step 1: Prometheus — 쿼리 성능 이상 감지

```promql
# PostgreSQL: 쿼리별 평균 실행시간 변화
pg_stat_statements_mean_exec_time_seconds{queryid="456", datname="production"}

# 쿼리 호출 빈도
rate(pg_stat_statements_calls_total{queryid="456", datname="production"}[5m])

# MySQL: 슬로우 쿼리 증가
rate(mysql_global_status_slow_queries[5m])

# SQL Server: 배치 요청 대비 대기 비율
rate(mssql_batch_requests_total[5m])
rate(mssql_compilations_total[5m])
```

```
Detect → queryid=456: mean_exec 85ms → 3200ms (38배 증가)
         호출 빈도 450/min 유지 → 총 부하 38배 증가
```

### Step 2: CloudWatch + PI — 전체 영향도

```
Investigate → CPU 82% (정상 45%)
              PI Top SQL: queryid=456이 72% 차지
              다른 쿼리는 정상 → 단일 쿼리 문제
```

### Step 3: DB 직접 — 쿼리 프로파일링

#### PostgreSQL

```sql
SELECT queryid, query, calls, mean_exec_time,
       total_exec_time,
       rows / NULLIF(calls, 0) AS avg_rows,
       shared_blks_hit / NULLIF(calls, 0) AS avg_hit,
       shared_blks_read / NULLIF(calls, 0) AS avg_read,
       (shared_blks_hit::float / NULLIF(shared_blks_hit + shared_blks_read, 0)) AS hit_ratio
FROM pg_stat_statements
WHERE queryid = 456;
```

```
Correlate → avg_rows = 1, avg_read = 48,000 blocks
            hit_ratio = 0.02 (거의 모든 읽기가 disk에서)
            → 인덱스 없이 Full Scan 수행 중
```

#### MySQL — Performance Schema

```sql
SELECT DIGEST_TEXT, COUNT_STAR, AVG_TIMER_WAIT/1000000000 AS avg_ms,
       SUM_ROWS_EXAMINED / COUNT_STAR AS avg_rows_examined,
       SUM_ROWS_SENT / COUNT_STAR AS avg_rows_sent,
       SUM_NO_INDEX_USED
FROM performance_schema.events_statements_summary_by_digest
WHERE DIGEST_TEXT LIKE '%orders%'
ORDER BY SUM_TIMER_WAIT DESC
LIMIT 5;
```

#### SQL Server — Query Store

```sql
SELECT qt.query_sql_text,
       rs.avg_duration / 1000.0 AS avg_duration_ms,
       rs.avg_logical_io_reads,
       rs.avg_physical_io_reads,
       rs.count_executions,
       p.query_plan
FROM sys.query_store_runtime_stats rs
JOIN sys.query_store_plan p ON p.plan_id = rs.plan_id
JOIN sys.query_store_query q ON q.query_id = p.query_id
JOIN sys.query_store_query_text qt ON qt.query_text_id = q.query_text_id
ORDER BY rs.avg_duration * rs.count_executions DESC;
```

### Step 4: EXPLAIN ANALYZE (엔진별)

#### PostgreSQL

```sql
EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)
SELECT o.*, c.name
FROM orders o
JOIN customers c ON c.id = o.customer_id
WHERE o.order_date = '2026-08-21'
  AND o.region = 'ap-northeast-2';
```

#### MySQL

```sql
EXPLAIN FORMAT=JSON
SELECT o.*, c.name
FROM orders o
JOIN customers c ON c.id = o.customer_id
WHERE o.order_date = '2026-08-21'
  AND o.region = 'ap-northeast-2';
```

#### SQL Server

```sql
SET STATISTICS IO ON;
SET STATISTICS TIME ON;

SELECT o.*, c.name
FROM orders o
JOIN customers c ON c.id = o.customer_id
WHERE o.order_date = '2026-08-21'
  AND o.region = 'ap-northeast-2'
OPTION (RECOMPILE);
```

### Step 5: Root Cause 진단

```
Diagnose → Seq Scan (PG) / Full Table Scan (MySQL) / Clustered Index Scan (MSSQL)
           on orders WHERE order_date = ? AND region = ?
           rows_removed_by_filter = 15,000,000
           Missing composite index on (order_date, region)
```

### Step 6: Prometheus — Plan 변경 시점 특정

```promql
# 실행시간 급변 시점 탐지
# 평균 실행시간(게이지)의 급변 탐지 — changes()는 매 스크레이프 미세변동을 세어 부적합. 변화량/기울기 사용
abs(delta(pg_stat_statements_mean_exec_time_seconds{queryid="456"}[1h]))

# Statistics 갱신 시점
pg_stat_user_tables_last_analyze_seconds{relname="orders"}
```

```
Correlate → 03:00에 대량 데이터 적재 후 statistics가 갱신되지 않아
            Planner가 잘못된 실행 계획 선택했을 가능성
```

---

## Action

**승인 수준**: 자동 ✅ (Online Index Creation) — 단, 대상이 `prod-*`=gold 등급이면 `upgrade_auto_to_approval`로 승인 필요로 격상됨 (예외는 EXPLAIN/EXPLAIN_PLAN만)

### PostgreSQL

```sql
CREATE INDEX CONCURRENTLY idx_orders_date_region
ON orders (order_date, region);

-- Statistics 갱신 (추가)
ANALYZE orders;
```

### MySQL

```sql
ALTER TABLE orders ADD INDEX idx_orders_date_region (order_date, region),
ALGORITHM=INPLACE, LOCK=NONE;

-- Statistics 갱신
ANALYZE TABLE orders;
```

### SQL Server

```sql
CREATE NONCLUSTERED INDEX IX_orders_date_region
ON dbo.orders (order_date, region)
INCLUDE (customer_id)  -- covering index
WITH (ONLINE = ON);

-- Statistics 갱신
UPDATE STATISTICS dbo.orders WITH FULLSCAN;
```

---

## Verify (3중 소스)

| 지표 | Before | After | 소스 |
|------|--------|-------|------|
| mean_exec_time | 3,200ms | 2.1ms | DB 직접 |
| pg_stat mean_exec | 3.2s | 0.0021s | Prometheus |
| CPU Utilization | 82% | 45% | CloudWatch |
| Scan Type | Seq Scan | Index Scan | EXPLAIN |
| shared_blks_read/call | 48,000 | 4 | DB 직접 |
| Buffer Hit Ratio | 2% | 99.9% | DB 직접 |

### Prometheus 검증

```promql
# 쿼리 실행시간 정상화
pg_stat_statements_mean_exec_time_seconds{queryid="456"} < 0.01

# 전체 DB 부하 감소
rate(pg_stat_statements_total_exec_time_seconds{datname="production"}[5m])

# Buffer hit ratio 개선
pg_stat_database_blks_hit{datname="production"}
  / (pg_stat_database_blks_hit{datname="production"} + pg_stat_database_blks_read{datname="production"})
```

---

## Harness 호출 예시

```python
import boto3
import json

client = boto3.client('bedrock-agentcore', region_name='ap-northeast-2')

response = client.invoke_agent_runtime(
    agentRuntimeArn='arn:aws:bedrock:ap-northeast-2:<YOUR_ACCOUNT_ID>:harness/dbops-prod',
    runtimeSessionId='session-bad-sql-001',
    payload=json.dumps({
            "alarm_name": "aiops-query-latency-prod-db-01",
            "db_identifier": "prod-db-01",
            "alarm_state": "ALARM",
            "timestamp": "2026-08-22T11:45:00Z",
            "data_sources": ["cloudwatch", "prometheus", "db_direct"],
            "instruction": "DB 'prod-db-01'에서 queryid=456의 latency가 38배 증가했습니다. 3중 소스로 원인을 진단하고 엔진에 맞는 최적화를 실행해주세요."
        }).encode("utf-8")
)

print(json.dumps(response, indent=2, ensure_ascii=False))
```

---

## 학습 포인트

- 엔진별 실행계획 분석 도구: EXPLAIN (PG), EXPLAIN FORMAT=JSON (MySQL), SET STATISTICS (MSSQL)
- SQL Server: `INCLUDE` 컬럼으로 Covering Index 구성 시 추가 Lookup 제거
- MySQL: `ALGORITHM=INPLACE, LOCK=NONE`은 5.6+ Online DDL (일부 제약 있음)
- Statistics 갱신이 안 된 경우 `ANALYZE`만으로 Plan이 정상화될 수 있음
- Prometheus `delta()`/`deriv()` 로 게이지 메트릭의 변화량·기울기를 보고 급변 탐지(게이지에 `changes()`는 미세변동을 세어 부적합)
- Query Store (MSSQL) / pg_stat_statements snapshots으로 Plan Regression 감지
