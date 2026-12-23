# Scenario: RDS Oracle Full Table Scan (Missing Index)

## 증상
- CPUUtilization 알람 발생
- Database Insights: `db file scattered read` Wait Event 급증 (User I/O)
- DB Load AAS 급등

## Tier 1 종합 분석
```
CloudWatch Database Insights:
  DB Load AAS: 7.5 (정상 1.5)
  Top Wait: db file scattered read (65%) → Full Table Scan
  Top SQL: SELECT * FROM orders WHERE order_date BETWEEN :1 AND :2 → 80% of load

Prometheus (oracledb_exporter) — 아래 수치는 Grafana/AMP 직접 조회 기준. AI Agent는 oracle_diagnostic_tools.py 의 CloudWatch Database Insights 경로로 진단한다(Oracle promql 로더 미사용):
  physical_reads/sec: 15,000 (평소 500)
  consistent_gets/sec: 200,000 (평소 20,000)
  buffer_cache_hit_ratio: 85% (평소 99%)
  → 대량 physical read = cache miss 급증

종합 판단:
  ✅ Root Cause 명확: orders.order_date에 인덱스 없음 → Full Table Scan
  → Tier 2 불필요, Tier 3 직행
```

## Tier 3 Action
```sql
-- Online Index 생성 (Enterprise Edition)
CREATE INDEX idx_orders_order_date ON orders(order_date) ONLINE;

-- 통계 갱신
EXEC DBMS_STATS.GATHER_TABLE_STATS('SCHEMA_OWNER', 'ORDERS', CASCADE => TRUE);
```

## Oracle Wait Event 참고
| Wait Event | Wait Class | 의미 |
|---|---|---|
| db file sequential read | User I/O | Single-block read (인덱스 기반) |
| db file scattered read | User I/O | Multi-block read (Full Scan) |
| log file sync | Commit | Redo log flush |
| buffer busy waits | Concurrency | Hot block contention |
| enq: TX - row lock | Concurrency | Row lock 대기 |
