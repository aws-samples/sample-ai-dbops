# Scenario 05: Bad SQL — End-to-End 진단 및 해결

## 시나리오 개요

| 항목 | 값 |
|------|-----|
| **증상** | 특정 쿼리의 응답 시간 급증, P99 latency 악화 |
| **근본 원인** | 비효율적 실행 계획 (Missing index + Nested Loop) |
| **해결 방법** | EXPLAIN → Composite INDEX → Before/After 검증 |
| **난이도** | ⭐⭐⭐⭐ |
| **자동 해결** | 조건부 — 진단(EXPLAIN=읽기전용)은 자동이나, 조치(CREATE_INDEX·EXPLAIN_ANALYZE)는 정책 의존. WORKSHOP 정책은 EXPLAIN_ANALYZE=HIGH(승인 필요 + 허용 시간대 제한), 대상 등급에 따라 CREATE_INDEX도 승인으로 격상될 수 있음. |

## 시나리오 흐름 (End-to-End)

```
Periodic Health Check (매시간)
    ↓
Agent: get_pg_stat_statements(sort_by="mean_exec_time")
    ↓ Top SQL: mean_exec_time=2500ms, calls=50000/hr
    ↓ "SELECT o.*, c.name FROM orders o JOIN customers c ON o.customer_id = c.id WHERE o.status = ? AND o.order_date > ?"
Agent: get_database_insight_metrics(metric_group="db_load")
    ↓ DB Load 3.5 AAS (경고 수준)
Agent: explain_query(sql="SELECT o.*, c.name FROM orders o JOIN customers c ON o.customer_id = c.id WHERE o.status = 'pending' AND o.order_date > '2025-01-01'")
    ↓ Nested Loop
    ↓   → Seq Scan on orders (filter: status='pending' AND order_date > ...)
    ↓      rows=500000, actual_rows=15000
    ↓   → Index Scan on customers using customers_pkey
Agent: get_relation_statistics(table_name="public.orders")
    ↓ n_live_tup=1500000, seq_scan=8500, idx_scan=200
Agent: ★ Root Cause: Missing composite index on orders(status, order_date)
    ↓ orders 테이블에 Sequential Scan + 높은 filter 비율
    ↓
Agent: capture_baseline(db_identifier="my-aurora-cluster")
    ↓ DB Load=3.5, mean_exec_time=2500ms, CPU=55%
Agent: create_index(
    schema="public", table="orders",
    columns=["status", "order_date"],
    index_name="idx_orders_status_date"
)
    ↓ CREATE INDEX CONCURRENTLY → SUCCESS
Agent: run_analyze(schema="public", table="orders")
    ↓ ANALYZE → 통계 갱신 (옵티마이저가 새 인덱스 인식)
Agent: verify_improvement(baseline, wait_seconds=120)
    ↓ DB Load=1.0, mean_exec_time=15ms, CPU=20% → RESOLVED
    ↓
Agent: explain_query(sql="...same query...")  // 검증용 2차 EXPLAIN
    ↓ Index Scan using idx_orders_status_date
    ↓   → Index Cond: (status = 'pending' AND order_date > '2025-01-01')
    ↓   rows=15000 (정확한 estimate!)
    ↓ Nested Loop → 이제 인덱스 기반으로 효율적
```

## 테스트 데이터 준비

```sql
-- 1. customers 테이블
CREATE TABLE customers (
    id SERIAL PRIMARY KEY,
    name VARCHAR(100),
    email VARCHAR(200),
    created_at TIMESTAMP DEFAULT now()
);

INSERT INTO customers (name, email)
SELECT
    'Customer_' || i,
    'customer_' || i || '@example.com'
FROM generate_series(1, 100000) AS i;

-- 2. orders 테이블 (인덱스 없이)
CREATE TABLE orders (
    id SERIAL PRIMARY KEY,
    customer_id INTEGER REFERENCES customers(id),
    order_date TIMESTAMP NOT NULL,
    amount DECIMAL(10,2),
    status VARCHAR(20) NOT NULL
);

-- 150만 건 삽입
INSERT INTO orders (customer_id, order_date, amount, status)
SELECT
    (random() * 99999 + 1)::int,
    now() - (random() * 365 || ' days')::interval,
    (random() * 500 + 10)::decimal(10,2),
    (ARRAY['pending', 'processing', 'shipped', 'delivered', 'cancelled'])[floor(random()*5+1)::int]
FROM generate_series(1, 1500000);

ANALYZE orders;
ANALYZE customers;

-- 3. 문제 쿼리를 반복 실행하여 pg_stat_statements에 등록
SELECT o.id, o.amount, c.name
FROM orders o
JOIN customers c ON o.customer_id = c.id
WHERE o.status = 'pending'
  AND o.order_date > now() - interval '30 days';
```

## 기대 결과

### Agent 행동 순서 (5단계 자동화)

```
┌───────────────────────────────────────────────────────┐
│  Phase 1: Discovery (발견)                             │
│  ├─ pg_stat_statements → slow query 식별              │
│  └─ DB Load 확인 → 경고 수준                          │
│                                                       │
│  Phase 2: Diagnosis (진단)                             │
│  ├─ EXPLAIN → Seq Scan + high filter ratio 확인      │
│  ├─ relation_statistics → seq_scan 횟수 확인          │
│  └─ wait_events → IO:DataFileRead 비율 확인           │
│                                                       │
│  Phase 3: Root Cause (원인 도출)                       │
│  └─ "Missing composite index on (status, order_date)" │
│                                                       │
│  Phase 4: Remediation (조치)                           │
│  ├─ capture_baseline()                                │
│  ├─ create_index(columns=["status","order_date"])     │
│  └─ run_analyze() → 통계 갱신                         │
│                                                       │
│  Phase 5: Verification (검증)                          │
│  ├─ verify_improvement() → 메트릭 비교                │
│  └─ explain_query() → Index Scan 확인                 │
└───────────────────────────────────────────────────────┘
```

### EXPLAIN Before vs After

**Before (Seq Scan):**
```
Nested Loop  (cost=0.00..285000.00 rows=15000 width=120)
  -> Seq Scan on orders o  (cost=0.00..265000.00 rows=15000 width=80)
        Filter: (status = 'pending' AND order_date > '2025-01-01')
        Rows Removed by Filter: 1485000
  -> Index Scan using customers_pkey on customers c  (cost=0.42..1.33 rows=1 width=40)
        Index Cond: (id = o.customer_id)
```

**After (Index Scan):**
```
Nested Loop  (cost=0.85..45000.00 rows=15000 width=120)
  -> Index Scan using idx_orders_status_date on orders o  (cost=0.43..25000.00 rows=15000 width=80)
        Index Cond: (status = 'pending' AND order_date > '2025-01-01')
  -> Index Scan using customers_pkey on customers c  (cost=0.42..1.33 rows=1 width=40)
        Index Cond: (id = o.customer_id)
```

### Before/After 메트릭 비교

```json
{
  "verdict": "RESOLVED",
  "before": {
    "cpu_percent": 55.0,
    "db_load_aas": 3.5,
    "mean_exec_time_ms": 2500,
    "read_latency_ms": 25.0
  },
  "after": {
    "cpu_percent": 20.0,
    "db_load_aas": 1.0,
    "mean_exec_time_ms": 15,
    "read_latency_ms": 3.0
  },
  "improvements": {
    "cpu_percent": {"change_pct": 63.6, "direction": "improved"},
    "db_load_aas": {"change_pct": 71.4, "direction": "improved"},
    "mean_exec_time_ms": {"change_pct": 99.4, "direction": "improved"},
    "read_latency_ms": {"change_pct": 88.0, "direction": "improved"}
  },
  "avg_improvement_pct": 80.6
}
```

## 학습 포인트

1. **End-to-End 자동화**: 발견 → 진단 → 해결 → 검증을 사람 개입 없이 완료
2. **Composite Index 선택**: Agent가 WHERE 절 분석으로 최적 인덱스 구성 결정
3. **EXPLAIN의 힘**: "Rows Removed by Filter: 1485000" → 비효율 정량화
4. **이중 검증**: 메트릭 비교 + 2차 EXPLAIN으로 인덱스 사용 확인
5. **ANALYZE의 중요성**: 인덱스 생성 후 ANALYZE로 옵티마이저 통계 갱신
6. **Evidence Chain 완성**: PI(WHAT) + pg_stat(HOW MUCH) + EXPLAIN(WHY) = Root Cause

## 고급 변형

### 변형 A: Partial Index가 더 적합한 경우

```sql
-- status='pending'이 전체의 5%만 차지하는 경우
-- Agent가 cardinality 분석 후 Partial Index 추천
CREATE INDEX CONCURRENTLY idx_orders_pending_date
ON orders (order_date)
WHERE status = 'pending';
```

### 변형 B: 복합 인덱스 컬럼 순서 결정

```sql
-- selectivity 분석:
--   status: 5 distinct values → low selectivity
--   order_date range: ~3% of rows → medium selectivity
-- 결론: (status, order_date) 순서가 (order_date, status)보다 효율적
--        (equality first, then range)
```
