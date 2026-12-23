# Scenario: RDS SQL Server Missing Index (Table Scan)

## 증상

- CloudWatch CPUUtilization 알람 발생
- Database Insights에서 PAGEIOLATCH_SH + SOS_SCHEDULER_YIELD Wait 급증
- Page Life Expectancy 급락

## 원인

Orders 테이블에 CustomerID 컬럼에 대한 인덱스가 없어
SELECT 쿼리마다 Table Scan으로 대량의 page를 읽음.

## 진단 흐름 (Tier 1 → Tier 3 직행)

```
Tier 1A (CloudWatch):
  DB Load AAS: 5.8, Top Wait: PAGEIOLATCH_SH (55%)
  Top SQL: SELECT * FROM Orders WHERE CustomerID=? → 85% of load

Tier 1B (Prometheus):
  page_life_expectancy: 300→50 (급락)
  buffer_cache_hit_ratio: 99%→85%
  ReadIOPS: 급증

→ Root Cause 명확: Missing Index
→ Tier 2 불필요
→ Tier 3: CREATE INDEX
```

## Tier 3 Action

```sql
-- Auto-Execute 모드
CREATE NONCLUSTERED INDEX IX_Orders_CustomerID
ON dbo.Orders(CustomerID)
WITH (ONLINE=ON, SORT_IN_TEMPDB=ON, MAXDOP=4);

-- 통계 갱신
UPDATE STATISTICS dbo.Orders IX_Orders_CustomerID;
```

## Report-Only 모드 리포트 내용

### 조치 전 검증
```sql
-- Missing Index DMV 확인
SELECT TOP 10
    migs.avg_user_impact,
    mid.statement,
    mid.equality_columns,
    mid.inequality_columns,
    mid.included_columns
FROM sys.dm_db_missing_index_group_stats migs
JOIN sys.dm_db_missing_index_groups mig ON migs.group_handle = mig.index_group_handle
JOIN sys.dm_db_missing_index_details mid ON mig.index_handle = mid.index_handle
ORDER BY migs.avg_user_impact DESC;

-- 실행계획 확인
SET SHOWPLAN_XML ON;
GO
SELECT * FROM Orders WHERE CustomerID = 12345;
GO
SET SHOWPLAN_XML OFF;
GO
-- "Table Scan" 또는 "Clustered Index Scan"이 보이면 인덱스 부재 확정
```

### 조치 후 검증
```sql
-- 실행계획 재확인 → "Index Seek" 변경 확인
SET SHOWPLAN_XML ON;
GO
SELECT * FROM Orders WHERE CustomerID = 12345;
GO
SET SHOWPLAN_XML OFF;
GO
```

## Policy Engine Risk Level

| Action | Risk | 승인 |
|---|---|---|
| UPDATE STATISTICS | LOW | 자동 |
| CREATE INDEX (ONLINE=ON) | MEDIUM | 조건부 자동 |
| KILL (blocking session) | HIGH | 승인 필요 |
| ALTER INDEX REBUILD (ONLINE=ON) | HIGH | 승인 필요 |
