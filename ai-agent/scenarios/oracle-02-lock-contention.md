# Scenario: RDS Oracle Lock Contention (enq: TX)

## 증상
- 애플리케이션 timeout 급증
- Database Insights: `enq: TX - row lock contention` Wait 급증
- Active sessions 폭증

## Tier 1 종합 분석
```
CloudWatch Database Insights:
  DB Load AAS: 18.0
  Top Wait: enq: TX - row lock contention (75%)
  Top SQL: 여러 DML 분산 — 단일 원인 특정 어려움

Prometheus (oracledb_exporter) — 아래 수치는 Grafana/AMP 직접 조회 기준. AI Agent는 oracle_diagnostic_tools.py 의 CloudWatch Database Insights 경로로 진단한다(Oracle promql 로더 미사용):
  enqueue_waits/sec: 300 (평소 5)
  user_commits/sec: 변화 없음 (blocking으로 진행 안 됨)

종합 판단:
  ⚠️ Lock contention 확실하지만 blocker session 특정 불가
  → Tier 2 필요: V$LOCK + V$SESSION으로 blocking chain 확인
```

## Tier 2 진단 (DB 접속)
```sql
SELECT s.sid, s.serial#, s.username, s.status,
       l.type, l.lmode, l.request, l.block,
       sq.sql_text
FROM v$lock l
JOIN v$session s ON l.sid = s.sid
LEFT JOIN v$sql sq ON s.sql_id = sq.sql_id
WHERE l.block = 1
ORDER BY l.block DESC, s.sid;
```

## Tier 3 Action
```sql
-- KILL SESSION (승인 필요)
-- RDS에서는:
EXEC rdsadmin.rds_kill_session(sid, serial#);
```

## RDS Oracle 특이사항
- `ALTER SYSTEM KILL SESSION` 대신 `rdsadmin.rds_kill_session` 사용
- SYS 접속 불가 → V$ 뷰는 grant으로 접근
