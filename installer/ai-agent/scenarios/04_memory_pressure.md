# 시나리오 04: Memory Pressure

## 증상
- CloudWatch `FreeableMemory` 감소
- Buffer Pool Hit Ratio 하락
- OOM 위험 또는 Eviction 발생 (Redis)

## 대상 엔진
- **MySQL**: InnoDB Buffer Pool 압박
- **Redis**: maxmemory 도달, Eviction 발생
- **SQL Server**: Page Life Expectancy (PLE) 급감

## 3중 소스 Evidence Chain

### MySQL — Buffer Pool Pressure

#### 1단계: CloudWatch
```python
get_metric_statistics("prod-mysql-01", "BufferCacheHitRatio", minutes_back=60)
get_metric_statistics("prod-mysql-01", "FreeableMemory", minutes_back=60)
```
**기대:** Hit Ratio < 95%, FreeableMemory 감소 추세

#### 2단계: Prometheus
```promql
# Buffer Pool 히트율
(1 - mysql_global_status_innodb_buffer_pool_reads{instance="prod-mysql-01"}
     / mysql_global_status_innodb_buffer_pool_read_requests{instance="prod-mysql-01"})
* 100

# Dirty page 비율
mysql_global_status_innodb_buffer_pool_pages_dirty{instance="prod-mysql-01"}
/ mysql_global_status_innodb_buffer_pool_pages_total{instance="prod-mysql-01"}
* 100

# Disk read 증가
rate(mysql_global_status_innodb_buffer_pool_reads{instance="prod-mysql-01"}[5m])
```
**기대:** hit_ratio < 93%, dirty_ratio > 60%, disk reads 급증

#### 3단계: DB 직접 쿼리
```python
diag = get_diagnostic_tools("aurora-mysql", "prod-mysql-01", conn_params)
result = diag.get_innodb_status()
# SHOW ENGINE INNODB STATUS 파싱 → Buffer Pool 상세
```

---

### Redis — Memory Pressure & Eviction

#### 1단계: CloudWatch
```python
get_metric_statistics("prod-redis-01", "BytesUsedForCache",
    namespace="AWS/ElastiCache", minutes_back=60)
get_metric_statistics("prod-redis-01", "Evictions",
    namespace="AWS/ElastiCache", minutes_back=60)
get_metric_statistics("prod-redis-01", "CacheHitRate",
    namespace="AWS/ElastiCache", minutes_back=60)
```
**기대:** Evictions > 100, CacheHitRate 하락

#### 2단계: Prometheus
```promql
# 메모리 사용률
redis_memory_used_bytes{instance="prod-redis-01"}
/ redis_memory_max_bytes{instance="prod-redis-01"} * 100

# Fragmentation ratio
redis_memory_used_rss_bytes{instance="prod-redis-01"}
/ redis_memory_used_bytes{instance="prod-redis-01"}

# Eviction rate
rate(redis_evicted_keys_total{instance="prod-redis-01"}[5m])
```
**기대:** memory_used > 85%, fragmentation > 1.5, eviction_rate > 0

#### 3단계: DB 직접 쿼리
```python
diag = get_diagnostic_tools("redis", "prod-redis-01", conn_params)
memory = diag.get_memory_info()
slowlog = diag.get_slowlog(count=20)
client_list = diag.get_client_list()
```

---

### SQL Server — PLE Drop

#### 2단계: Prometheus
```promql
# [S37] 메트릭명은 sql_exporter 사이드카(sqlserver_rt_*/sqlserver_std_*) 기준.
#   lazy_writes/memory_grants_pending 은 awaragi 미제공 → 사이드카 메트릭 사용.
# Page Life Expectancy
sqlserver_rt_page_life_expectancy_cntr_value{instance="prod-sqlserver-01"}

# Lazy Writes (Buffer Pool 공간 부족 시 발생)
sqlserver_std_buffer_mgr_stalls_lazy_writes_per_sec{instance="prod-sqlserver-01"}

# Memory Grants Pending
sqlserver_rt_memory_grants_pending_cntr_value{instance="prod-sqlserver-01"}
```
**기대:** PLE < 300, lazy_writes > 0, memory_grants_pending > 0

## 교차 검증 (Redis 예시)
| Source | 메트릭 | 값 | Breached |
|--------|--------|-----|----------|
| CloudWatch | Evictions | 850 | ✅ |
| Prometheus | memory_used_pct | 92% | ✅ |
| DB Direct | memory_doctor | "High fragmentation" | ✅ |

**확신도: HIGH**

## 진단 (Redis)
> maxmemory 92% 도달로 Eviction 발생 중.
> Memory fragmentation ratio 1.8 (정상: < 1.5).
> MEMORY DOCTOR: "High allocator fragmentation detected"
> 원인: 다양한 크기의 키 빈번한 생성/삭제로 jemalloc arena 단편화.

## Action Plan

### Redis 자동 조치 (Policy: auto)
```python
action = get_action_tools("redis", "prod-redis-01", conn_params, policy_engine)

# 주의: 아래 Redis 조치 도구(memory_purge/config_set)는 예시이며 실제 미구현일 수 있음 — 수동 절차로 확인.
# ElastiCache는 CONFIG SET이 제한 명령이므로 파라미터 그룹 변경(ModifyCacheParameterGroup, 승인 필요)이 정식 경로.
# 1. MEMORY PURGE — jemalloc arena 반환
action.memory_purge()

# 2. Active defrag 활성화
action.config_set("activedefrag", "yes")   # 실제 Redis/Valkey 설정 키는 activedefrag
```

### MySQL 자동 조치 (Policy: auto)
```python
action = get_action_tools("aurora-mysql", "prod-mysql-01", conn_params, policy_engine)

# 문제 테이블 ANALYZE (통계 갱신 → 실행 계획 최적화)
action.analyze_table(schema="production", table="sessions")
```

### SQL Server 자동 조치 (Policy: auto)
```python
action = get_action_tools("sqlserver", "prod-sqlserver-01", conn_params, policy_engine)

# 통계 갱신 → 메모리 사용 최적화
action.analyze_table(schema="dbo", table="TransactionLog")
```

### After Verification (Redis)
| 메트릭 | Before | After | 변화 |
|--------|--------|-------|------|
| memory_used_pct | 92% | 78% | -15% ✅ |
| fragmentation_ratio | 1.8 | 1.2 | -33% ✅ |
| Evictions (5min) | 850 | 0 | -100% ✅ |
| CacheHitRate | 82% | 95% | +16% ✅ |
