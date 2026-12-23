# 시나리오 03: 테이블 Bloat (Production)

## 상황

| 지표 | 값 | 소스 |
|------|-----|------|
| Dead Tuples (orders) | 12,000,000 | DB 직접 |
| pg_stat_user_tables_n_dead_tup | 12M | Prometheus |
| FreeStorageSpace 감소 | 급격 | CloudWatch |
| Bloat Ratio | ~38% | DB 직접 |
| 알람 | `aiops-bloat-high-prod-db-01` | EventBridge |

---

## Evidence Chain (3중 소스)

### Step 1: Prometheus — Bloat 메트릭 감지

```promql
# PostgreSQL Dead Tuple 추이
pg_stat_user_tables_n_dead_tup{relname="orders", datname="production"}

# Dead/Live 비율
pg_stat_user_tables_n_dead_tup{relname="orders"}
  / pg_stat_user_tables_n_live_tup{relname="orders"}

# MySQL InnoDB Fragmentation (유사 개념)
# [S30] 주의: mysql_info_schema_innodb_tablespace_* 는 mysqld_exporter innodb_metrics/tablespace
#   컬렉터가 활성(기본 off)일 때만 수집되며, Aurora MySQL 은 해당 information_schema 접근이 제한될 수 있다.
#   미수집 시 아래 §MySQL 의 information_schema.TABLES 직접 쿼리(data_length+index_length)를 근거로 사용.
mysql_info_schema_innodb_tablespace_allocated_size_bytes{table_name="orders"}
  - mysql_info_schema_innodb_tablespace_data_size_bytes{table_name="orders"}

# Autovacuum 실행 횟수
rate(pg_stat_user_tables_autovacuum_count{relname="orders"}[1h])
```

```
Detect → dead_tuples = 12M, dead/live ratio = 0.6
         autovacuum_count rate = 0 (최근 1시간 미실행)
```

### Step 2: CloudWatch — 스토리지 영향

```
Investigate → FreeStorageSpace: 50GB → 32GB (3일간 18GB 감소)
              ReadIOPS 증가 (불필요한 dead tuple 읽기)
```

### Step 3: DB 직접 — 상세 진단

#### PostgreSQL

```sql
SELECT relname, n_live_tup, n_dead_tup,
       n_dead_tup::float / NULLIF(n_live_tup, 0) AS dead_ratio,
       last_autovacuum, last_autoanalyze,
       pg_size_pretty(pg_total_relation_size(relid)) AS total_size
FROM pg_stat_user_tables
WHERE relname = 'orders';
```

#### MySQL — InnoDB Fragmentation

```sql
SELECT TABLE_NAME,
       DATA_LENGTH,
       DATA_FREE,
       ROUND(DATA_FREE / (DATA_LENGTH + DATA_FREE) * 100, 1) AS frag_pct
FROM information_schema.TABLES
WHERE TABLE_SCHEMA = 'production' AND TABLE_NAME = 'orders';
```

#### SQL Server — Index Fragmentation

```sql
SELECT object_name(ips.object_id) AS table_name,
       i.name AS index_name,
       ips.avg_fragmentation_in_percent,
       ips.page_count
FROM sys.dm_db_index_physical_stats(DB_ID(), NULL, NULL, NULL, 'LIMITED') ips
JOIN sys.indexes i ON i.object_id = ips.object_id AND i.index_id = ips.index_id
WHERE object_name(ips.object_id) = 'orders'
ORDER BY ips.avg_fragmentation_in_percent DESC;
```

### Step 4: Autovacuum 분석

```sql
-- PostgreSQL: autovacuum이 왜 실행되지 않는지
SELECT name, setting
FROM pg_settings
WHERE name IN (
    'autovacuum_vacuum_scale_factor',
    'autovacuum_vacuum_threshold',
    'autovacuum_max_workers',
    'autovacuum_vacuum_cost_limit',
    'autovacuum_vacuum_cost_delay'
);
```

```
Diagnose → autovacuum_vacuum_cost_limit = 200 (기본값, 너무 낮음)
           대형 테이블(20M rows)에 대해 throttling이 심해
           vacuum 완료까지 예상 72시간 → 실질적으로 따라잡지 못함
```

### Step 5: Prometheus — 시간축 상관분석

```promql
# Batch job 실행과 dead tuple 증가 상관관계
rate(pg_stat_user_tables_n_tup_del{relname="orders"}[5m])
rate(pg_stat_user_tables_n_tup_upd{relname="orders"}[5m])

# 스토리지 사용 추이
predict_linear(node_filesystem_avail_bytes{mountpoint="/data"}[6h], 24*3600)
```

```
Correlate → 매일 02:00 batch DELETE job 실행 시 dead tuple 400만 생성
            autovacuum cost_limit 200으로는 다음 batch 전까지 회수 불가
```

---

## Action

### 단계 1: VACUUM ANALYZE (자동 승인) — PostgreSQL

**승인 수준**: 자동 ✅ (단, 대상이 `prod-*`=gold 등급이면 `upgrade_auto_to_approval`로 승인 필요로 격상됨 — 예외는 EXPLAIN/EXPLAIN_PLAN만)

```sql
VACUUM ANALYZE orders;
```

### 단계 1: OPTIMIZE TABLE — MySQL

**승인 수준**: Human Approval 필요 ⚠️ (테이블 잠금 발생)

```sql
-- MySQL: OPTIMIZE는 테이블 재구성 (Lock 발생)
-- pt-online-schema-change 권장
ALTER TABLE orders ENGINE=InnoDB;
```

### 단계 1: INDEX REBUILD — SQL Server

**승인 수준**: Human Approval 필요 ⚠️ (ALTER_INDEX_REBUILD_ONLINE = approval; 종료 시점 스키마 잠금·로그/tempdb 폭증)

```sql
ALTER INDEX ALL ON dbo.orders REBUILD WITH (ONLINE = ON);
```

### 단계 2: VACUUM FULL / pg_repack (승인 필요) — PostgreSQL

**승인 수준**: Human Approval 필요 ⚠️

```sql
-- Option A: VACUUM FULL (Exclusive Lock)
VACUUM FULL orders;

-- Option B: pg_repack (No Lock, 권장)
-- pg_repack --table orders --no-superuser-check -d production
```

### 예방 조치: Autovacuum 파라미터 튜닝

```sql
-- 테이블 레벨 설정 (orders 전용)
ALTER TABLE orders SET (
    autovacuum_vacuum_scale_factor = 0.01,
    autovacuum_vacuum_cost_limit = 2000,
    autovacuum_vacuum_cost_delay = 2
);
```

---

## Verify (3중 소스)

| 지표 | Before | After | 소스 |
|------|--------|-------|------|
| Dead Tuples | 12,000,000 | 0 | DB 직접 |
| dead_tup (Prometheus) | 12M | 0 | Prometheus |
| Table Size | 18 GB | 11 GB | DB 직접 |
| FreeStorageSpace | 32 GB | 39 GB | CloudWatch |
| ReadIOPS | 12,000 | 7,500 | CloudWatch |

### Prometheus 검증

```promql
# Dead tuple 제거 확인
pg_stat_user_tables_n_dead_tup{relname="orders", datname="production"}

# 테이블 크기 변화
pg_total_relation_size_bytes{relname="orders", datname="production"}

# Autovacuum 정상 동작 확인
rate(pg_stat_user_tables_autovacuum_count{relname="orders"}[1h]) > 0
```

---

## Harness 호출 예시

```python
import boto3
import json

client = boto3.client('bedrock-agentcore', region_name='ap-northeast-2')

response = client.invoke_agent_runtime(
    agentRuntimeArn='arn:aws:bedrock:ap-northeast-2:<YOUR_ACCOUNT_ID>:harness/dbops-prod',
    runtimeSessionId='session-bloat-001',
    payload=json.dumps({
            "alarm_name": "aiops-bloat-high-prod-db-01",
            "db_identifier": "prod-db-01",
            "alarm_state": "ALARM",
            "timestamp": "2026-08-22T06:00:00Z",
            "data_sources": ["cloudwatch", "prometheus", "db_direct"],
            "instruction": "DB 'prod-db-01'의 orders 테이블에서 bloat가 감지되었습니다. 3중 소스로 진단하고 엔진에 맞는 정리 전략을 실행해주세요."
        }).encode("utf-8")
)

print(json.dumps(response, indent=2, ensure_ascii=False))
```

---

## 학습 포인트

- PostgreSQL bloat ≠ MySQL fragmentation ≠ SQL Server fragmentation (메커니즘이 다름)
- PostgreSQL: MVCC 기반 dead tuple → VACUUM 필요
- MySQL InnoDB: page split/merge → OPTIMIZE TABLE 또는 ALTER ENGINE=InnoDB
- SQL Server: B-tree fragmentation → ALTER INDEX REBUILD
- `predict_linear()`으로 스토리지 고갈 시점 예측 가능
- 테이블별 autovacuum 파라미터 분리 설정이 핵심
