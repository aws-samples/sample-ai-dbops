# Scenario: Aurora MySQL Lock Contention

## 증상

- 애플리케이션에서 timeout/deadlock 에러 발생
- Database Insights에서 `wait/lock/table/sql/handler` 또는 InnoDB row lock wait 증가
- Threads_running 급증

## 원인

장시간 실행되는 트랜잭션(또는 idle in transaction)이 row-level lock을 보유한 채
다른 트랜잭션의 UPDATE/DELETE를 차단합니다.

## 진단 흐름

```
1. Database Insights → Lock 관련 Wait Event 확인
   ↓
2. Agent: get_locking_details() → blocking/waiting 트랜잭션 식별
   ↓
3. blocking_trx_started → 시작 시간 확인 (얼마나 오래 blocking 중인지)
   ↓
4. blocking_query → 어떤 쿼리가 Lock을 잡고 있는지 확인
   ↓
5. Policy Engine 승인 → kill_blocking_query()
```

## Agent 해결

```python
# Health Check Agent가 진단
lock_info = get_locking_details()
# → blocking_trx: trx_id=12345, blocking_thread_id=88, started=10분 전, query="UPDATE orders SET..."
# → waiting 5 sessions

# Action Agent가 blocking 쿼리 종료 (Policy Engine HIGH risk 승인 후)
# 주의: KILL 인자는 trx_id가 아니라 커넥션 thread id(trx_mysql_thread_id)다. 둘은 전혀 다른 번호 공간.
kill_blocking_query(
    thread_id=lock_info["lock_waits"][0]["blocking_thread_id"],
    reason="10분 이상 blocking, 5 sessions 대기 중"
)
```

## 검증

- get_locking_details() → lock_waits count = 0
- Threads_running 정상화
- 애플리케이션 timeout 에러 소멸

## 예방

- `innodb_lock_wait_timeout` 적절히 설정 (기본 50초)
- 애플리케이션에서 트랜잭션 크기 최소화
- 장시간 idle in transaction 방지 (wait_timeout)
- 인덱스 최적화로 lock 범위 축소

## Policy Engine Risk Level

| Action | Risk | 승인 |
|---|---|---|
| get_locking_details | 읽기 전용 | 자동 |
| KILL (blocking query) | HIGH | 승인 필요 |
