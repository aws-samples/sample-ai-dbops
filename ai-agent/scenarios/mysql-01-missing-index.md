# Scenario: Aurora MySQL Missing Index (Full Table Scan)

## 증상

- CloudWatch CPUUtilization 알람 발생 (Writer)
- Database Insights에서 `wait/io/table/sql/handler` Wait Event 급증
- DB Load 증가

## 원인

employees 테이블에 email, last_name 컬럼에 대한 인덱스가 없어
SELECT 쿼리마다 ~1,000,000 rows를 Full Table Scan합니다.

```sql
-- 문제 쿼리 1: email 등치 검색
SELECT * FROM employees WHERE email = ?;
-- rows_examined: ~1,000,000 / rows_returned: 1

-- 문제 쿼리 2: last_name prefix 검색
SELECT * FROM employees WHERE last_name LIKE 'prefix%';
-- rows_examined: ~1,000,000 / rows_returned: 수 건
```

## 진단 흐름

```
1. CloudWatch Alarm (CPUUtilization > 80%)
   ↓
2. Database Insights → wait/io/table/sql/handler
   ↓
3. Top SQL → rows_examined / rows_returned ratio 확인
   ↓
4. Agent: get_top_queries() → examine_to_return_ratio 높은 쿼리 식별
   ↓
5. Agent: get_index_stats(table_name="employees") → 인덱스 부재 확인
```

## Agent 해결

```python
# Health Check Agent가 진단
result = get_top_queries(sort_by="rows_examined", limit=5)
# → employees 테이블 쿼리 2개 식별 (examine_to_return_ratio > 100000)

# Action Agent가 인덱스 생성
create_index_online(
    schema_name="workshop_db",
    table_name="employees",
    index_name="idx_employees_email",
    columns="email"
)

create_index_online(
    schema_name="workshop_db",
    table_name="employees",
    index_name="idx_employees_lastname",
    columns="last_name"
)
```

## 검증

- DB Load 즉시 감소
- CPUUtilization 정상화
- wait/io/table/sql/handler 사라짐
- 주의: Top SQL의 누적 카운터는 서버 재시작 전까지 감소하지 않음
  → Database Telemetry의 live 그래프로 개선 확인

## Aurora MySQL Wait Event 참고

| Wait Event | 의미 | 대응 |
|---|---|---|
| wait/io/table/sql/handler | Storage engine row read | 인덱스 추가, 쿼리 최적화 |
| wait/synch/mutex/innodb/* | InnoDB internal mutex | Concurrency 조정 |
| wait/io/redo_log_flush | Redo log sync | innodb_flush_log_at_trx_commit 확인 |
| wait/lock/table/sql/handler | Table lock wait | Lock 분석, MDL 확인 |

## Policy Engine Risk Level

| Action | Risk | 승인 |
|---|---|---|
| ANALYZE TABLE | LOW | 자동 |
| CREATE INDEX (ALGORITHM=INPLACE) | MEDIUM | 조건부 자동 |
| KILL (blocking query) | HIGH | 승인 필요 |
| OPTIMIZE TABLE | HIGH | 승인 필요 |
