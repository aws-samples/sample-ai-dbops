# Scenario: RDS SQL Server Blocking Chain

## 증상

- 애플리케이션 timeout 에러 급증
- Database Insights에서 LCK_M_IX / LCK_M_S Wait 급증
- Threads running 폭증

## 원인

장시간 실행되는 트랜잭션이 row/page lock을 보유한 채
다른 세션의 DML을 차단합니다.

## 진단 흐름 (Tier 1 → Tier 2 → Tier 3)

```
Tier 1A (CloudWatch):
  DB Load AAS: 20.0, Top Wait: LCK_M_IX (70%)
  Top SQL: 여러 쿼리 분산 — 단일 원인 특정 어려움

Tier 1B (Prometheus):
  lock_waits: 500/sec (평소 2)
  average_wait_time: 8000ms
  deadlocks: 0

→ Blocking 확실하지만 head blocker 특정 불가
→ Tier 2 필요: sys.dm_exec_requests blocking chain 확인
→ Tier 3: KILL blocking session (승인 필요)
```

## Tier 2 진단 (DB 접속)

```sql
-- Blocking chain 확인
SELECT
    r.session_id AS waiting_session,
    r.blocking_session_id AS blocking_session,
    r.wait_type,
    r.wait_time / 1000.0 AS wait_sec,
    t.text AS waiting_query,
    s.login_name AS blocking_login,
    bt.text AS blocking_query
FROM sys.dm_exec_requests r
JOIN sys.dm_exec_sessions s ON r.blocking_session_id = s.session_id
CROSS APPLY sys.dm_exec_sql_text(r.sql_handle) t
OUTER APPLY sys.dm_exec_sql_text(
    (SELECT most_recent_sql_handle FROM sys.dm_exec_connections WHERE session_id = r.blocking_session_id)
) bt
WHERE r.blocking_session_id > 0
ORDER BY r.wait_time DESC;
```

## Tier 3 Action

```sql
-- KILL (승인 필요)
KILL 157;  -- blocking session_id
```

## Policy Engine Risk Level

| Action | Risk | 승인 |
|---|---|---|
| Blocking chain 조회 (Tier 2) | 읽기 전용 | 자동 |
| KILL (blocking session) | HIGH | 승인 필요 |
