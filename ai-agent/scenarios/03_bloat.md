# 시나리오 03: 테이블 Bloat

## 상황

| 지표 | 값 |
|------|-----|
| Dead Tuples (orders) | 12,000,000 |
| Live Tuples | 20,000,000 |
| Bloat Ratio | ~38% |
| Last Autovacuum | 3일 전 |
| 알람 | `aiops-bloat-high-prod-db-01` |

대량 UPDATE/DELETE 이후 dead tuple이 급증했으나 autovacuum이 따라가지 못하는 상황.
테이블 크기가 비정상적으로 커지고 Seq Scan 성능이 저하됨.

---

## Evidence Chain

### Step 1: pg_stat_user_tables 조회

```sql
SELECT relname, n_live_tup, n_dead_tup,
       n_dead_tup::float / NULLIF(n_live_tup, 0) AS dead_ratio,
       last_autovacuum, last_autoanalyze
FROM pg_stat_user_tables
WHERE relname = 'orders';
```

```
Detect → n_dead_tup = 12,000,000 (dead_ratio = 0.6)
         last_autovacuum = 3 days ago
```

### Step 2: Autovacuum 상태 확인

```sql
SELECT pid, datname, relid::regclass, phase,
       heap_blks_total, heap_blks_scanned, heap_blks_vacuumed
FROM pg_stat_progress_vacuum;
```

```
Investigate → autovacuum 프로세스가 실행 중이나 진행이 매우 느림
              또는 실행되지 않고 있음
```

### Step 3: Autovacuum 설정 vs 현실

```sql
SELECT name, setting
FROM pg_settings
WHERE name LIKE '%autovacuum%';
```

```
Correlate → autovacuum_vacuum_scale_factor = 0.2
            threshold = 0.2 * 20,000,000 = 4,000,000
            dead_tuples(12M) > threshold(4M) → 실행 조건 충족
            → autovacuum_max_workers 부족 또는 cost_limit으로 throttling
```

### Step 4: Bloat 비율 계산

```sql
SELECT schemaname, relname,
       pg_size_pretty(pg_total_relation_size(schemaname||'.'||relname)) AS total_size,
       pg_size_pretty(pg_relation_size(schemaname||'.'||relname)) AS table_size,
       -- 주의: 아래는 bloat가 아니라 인덱스+TOAST 비중. 실제 bloat는 pgstattuple 또는 n_dead_tup/(n_live_tup+n_dead_tup)로 측정.
       round(100 * (1 - pg_relation_size(schemaname||'.'||relname)::float
             / NULLIF(pg_total_relation_size(schemaname||'.'||relname), 0)), 1) AS index_toast_share_pct
FROM pg_stat_user_tables
WHERE relname = 'orders';
```

```
Diagnose → Table bloat ~38%
           → 불필요하게 큰 테이블 → Seq Scan 성능 저하
           → Root Cause: autovacuum throttling + 대량 batch update
```

---

## Action

### 단계 1: VACUUM ANALYZE (자동 승인)

**승인 수준**: 자동 ✅ (Non-blocking, 서비스 영향 없음)

```sql
VACUUM ANALYZE orders;
```

- Dead tuple 회수 및 통계 갱신
- 테이블 Lock 없음 (읽기/쓰기 가능)
- 디스크 공간은 OS에 반환하지 않음 (재사용 가능하게 마킹)

### 단계 2: VACUUM FULL (승인 필요, 필요 시)

**승인 수준**: Human Approval 필요 ⚠️

```sql
-- 승인 후 실행 (ACCESS EXCLUSIVE Lock 발생!)
VACUUM FULL orders;
```

- 테이블 재작성으로 디스크 공간 OS 반환
- **ACCESS EXCLUSIVE Lock** — 모든 읽기/쓰기 차단
- 다운타임 윈도우에서만 실행

---

## Verify

| 지표 | Before | After (VACUUM ANALYZE) | 변화 |
|------|--------|------------------------|------|
| Dead Tuples | 12,000,000 | 0 | ✅ 회수 |
| Bloat % | 38% | 38% (공간 재사용 가능) | - |
| Seq Scan Time | 4,200ms | 4,200ms (변화 없음) | - |

| 지표 | Before | After (VACUUM FULL) | 변화 |
|------|--------|---------------------|------|
| Dead Tuples | 12,000,000 | 0 | ✅ 회수 |
| Bloat % | 38% | ~2% | ✅ 정상 |
| Table Size | 18 GB | 11 GB | ↓ 39% |
| Seq Scan Time | 4,200ms | 2,600ms | ↓ 38% |

---

## Harness 호출 예시

```python
import boto3
import json

client = boto3.client('bedrock-agentcore', region_name='ap-northeast-2')

response = client.invoke_agent_runtime(
    agentRuntimeArn='arn:aws:bedrock:ap-northeast-2:<YOUR_ACCOUNT_ID>:harness/dbops-workshop',
    runtimeSessionId='session-bloat-001',
    payload=json.dumps({
            "alarm_name": "aiops-bloat-high-prod-db-01",
            "db_identifier": "prod-db-01",
            "alarm_state": "ALARM",
            "timestamp": "2026-08-22T06:00:00Z",
            "instruction": "DB 'prod-db-01'의 orders 테이블에서 dead tuple이 급증했습니다. Bloat 상태를 진단하고 VACUUM 전략을 제안해주세요."
        }).encode("utf-8")
)

print(json.dumps(response, indent=2, ensure_ascii=False))
```

---

## 학습 포인트

- `VACUUM ANALYZE`는 항상 안전 (자동 승인 가능)
- `VACUUM FULL`은 Exclusive Lock → 반드시 유지보수 윈도우에서
- `pg_repack` 확장을 사용하면 Lock 없이 테이블 재구성 가능
- Autovacuum 파라미터 튜닝으로 예방:
  - `autovacuum_vacuum_scale_factor` = 0.05 (대형 테이블)
  - `autovacuum_vacuum_cost_limit` = 2000 (기본 200)
