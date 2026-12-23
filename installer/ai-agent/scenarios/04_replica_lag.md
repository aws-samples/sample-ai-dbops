# 시나리오 04: Replication Lag (Production)

## 상황

| 지표 | 값 | 소스 |
|------|-----|------|
| ReplicaLag | 120초 (증가 추세) | CloudWatch |
| pg_stat_replication_replay_lag_seconds | 118s | Prometheus |
| replay_lag_bytes | 3.2 GB | DB 직접 |
| WAL 생성량 | 500 MB/min | DB 직접 |
| 알람 | `aiops-replica-lag-prod-db-01-read1` | EventBridge |

---

## Evidence Chain (3중 소스)

### Step 1: CloudWatch — 초기 감지

```
Detect → ReplicaLag = 120s, 5분 전 60s → 현재 120s (증가 추세)
```

### Step 2: Prometheus — 상세 시계열 분석

```promql
# PostgreSQL Replication Lag (SSOT: promql/postgresql_queries.yaml). Aurora 리더는 물리복제가 아니므로 이 메트릭이 비면 CloudWatch ReplicaLag(ms) 사용.
pg_stat_replication_replay_lag_seconds{instance="prod-db-01-read1"}

# Lag 증가율 (초/분)
deriv(pg_stat_replication_replay_lag_seconds{instance="prod-db-01-read1"}[10m])

# MySQL Replication Lag
mysql_slave_status_seconds_behind_master{instance="prod-db-01-read1"}

# SQL Server AG Lag
mssql_ag_redo_queue_size_bytes{replica="prod-db-01-read1"}

# WAL/Binlog 생성률
rate(pg_wal_bytes_total[5m])
rate(mysql_global_status_binlog_bytes_written[5m])

# Network Throughput (Primary → Replica)
rate(node_network_transmit_bytes_total{instance="prod-db-01", device="eth0"}[5m])
```

```
Investigate → lag 증가율: +12s/min (따라잡지 못하는 상태)
              WAL 생성: 500 MB/min
              Network TX: 200 MB/min (bottleneck 아님)
              → Replica의 replay 속도가 WAL 생성 속도를 따라가지 못함
```

### Step 3: DB 직접 — 복제 상태 상세

#### PostgreSQL

```sql
-- Primary에서
SELECT client_addr, state, sent_lsn, write_lsn, flush_lsn, replay_lsn,
       pg_wal_lsn_diff(sent_lsn, replay_lsn) AS replay_lag_bytes,
       pg_size_pretty(pg_wal_lsn_diff(sent_lsn, replay_lsn)) AS replay_lag_size,
       write_lag, flush_lag, replay_lag
FROM pg_stat_replication;
```

#### MySQL

```sql
-- Replica에서
SHOW REPLICA STATUS\G
-- 주요 확인 항목:
--   Seconds_Behind_Master
--   Relay_Log_Space
--   Read_Master_Log_Pos vs Exec_Master_Log_Pos
```

#### SQL Server (Always On AG)

```sql
SELECT ag.name AS ag_name,
       drs.database_id,
       drs.is_local,
       drs.synchronization_state_desc,
       drs.redo_queue_size / 1024.0 AS redo_queue_mb,
       drs.redo_rate / 1024.0 AS redo_rate_mb_sec,
       drs.log_send_queue_size / 1024.0 AS send_queue_mb
FROM sys.dm_hadr_database_replica_states drs
JOIN sys.availability_groups ag ON ag.group_id = drs.group_id
WHERE drs.is_primary_replica = 0;
```

### Step 4: 원인 분류 및 교차 검증

```promql
# Case A: Heavy Write 확인
rate(pg_stat_database_tup_inserted{datname="production"}[5m])
+ rate(pg_stat_database_tup_updated{datname="production"}[5m])
+ rate(pg_stat_database_tup_deleted{datname="production"}[5m])

# Case B: Replica CPU/IO 병목
node_cpu_seconds_total{instance="prod-db-01-read1", mode="idle"}
rate(node_disk_io_time_seconds_total{instance="prod-db-01-read1"}[5m])

# Case C: Replica Long Query 확인
pg_stat_activity_max_tx_duration{instance="prod-db-01-read1"}
```

```
Diagnose → Case A 확인: batch INSERT job이 분당 200만 rows 처리 중
           WAL 생성률 정상 대비 5배 증가
           Replica replay는 IO bound (disk utilization 95%)
```

---

## Action

원인에 따라 조치가 다릅니다:

### Case A: Heavy Write → 워크로드 분산

**승인 수준**: 자동 (권고 수준)

```
권고사항:
1. Batch job commit 빈도 증가: 100,000건 → 10,000건 단위
2. Batch job을 오프피크 시간으로 이동
3. 긴급: Replica 읽기 트래픽을 일시적으로 Primary로 전환
```

### Case B: Replica 리소스 부족

**승인 수준**: Human Approval 필요 ⚠️

```
권고: 인스턴스 클래스 업그레이드
- 현재: db.r6g.large (2 vCPU, 16 GB)
- 권고: db.r6g.xlarge (4 vCPU, 32 GB)
- 또는: storage IOPS 증가 (3000 → 6000)
```

### Case C: Replica Long TX → 종료

**승인 수준**: Human Approval 필요 ⚠️

```sql
-- PostgreSQL Replica
SELECT pg_terminate_backend(<pid>);

-- MySQL Replica
KILL <thread_id>;
```

### MySQL 특이 케이스: Single-threaded Replication

```sql
-- MySQL 8.0: 병렬 복제 활성화
SET GLOBAL replica_parallel_workers = 8;
-- ⚠️ replica_parallel_type 은 MySQL 8.0.26 deprecated, 8.4 에서 제거됨. MySQL 8.0.x(Aurora MySQL 3.x) 전용.
-- MySQL 8.4+ 에서는 이 라인을 생략(기본 LOGICAL_CLOCK). replica_parallel_workers 로 병렬도 설정.
SET GLOBAL replica_parallel_type = 'LOGICAL_CLOCK';
SET GLOBAL replica_preserve_commit_order = ON;
```

---

## Verify (3중 소스)

| 지표 | Before | After | 소스 |
|------|--------|-------|------|
| ReplicaLag | 120s | < 5s | CloudWatch |
| pg_stat_replication_replay_lag_seconds | 118s | 3s | Prometheus |
| replay_lag_bytes | 3.2 GB | < 10 MB | DB 직접 |
| WAL replay rate | 200 MB/min | 500 MB/min | DB 직접 |
| Replica disk util | 95% | 60% | Prometheus |

### Prometheus 검증

```promql
# Lag 정상화 확인
pg_stat_replication_replay_lag_seconds{instance="prod-db-01-read1"} < 5

# Lag 추세 (감소 확인)
deriv(pg_stat_replication_replay_lag_seconds{instance="prod-db-01-read1"}[10m]) < 0

# Replica IO 정상화
rate(node_disk_io_time_seconds_total{instance="prod-db-01-read1"}[5m]) < 0.8
```

---

## Harness 호출 예시

```python
import boto3
import json

client = boto3.client('bedrock-agentcore', region_name='ap-northeast-2')

response = client.invoke_agent_runtime(
    agentRuntimeArn='arn:aws:bedrock:ap-northeast-2:<YOUR_ACCOUNT_ID>:harness/dbops-prod',
    runtimeSessionId='session-replica-lag-001',
    payload=json.dumps({
            "alarm_name": "aiops-replica-lag-prod-db-01-read1",
            "db_identifier": "prod-db-01-read1",
            "alarm_state": "ALARM",
            "timestamp": "2026-08-22T14:00:00Z",
            "data_sources": ["cloudwatch", "prometheus", "db_direct"],
            "instruction": "Read Replica 'prod-db-01-read1'의 복제 지연이 120초입니다. 3중 소스로 원인을 분류하고 조치를 제안해주세요."
        }).encode("utf-8")
)

print(json.dumps(response, indent=2, ensure_ascii=False))
```

---

## 학습 포인트

- `deriv()` 함수로 lag "증가 추세 vs 감소 추세" 판단 → 자동 해소 여부 예측
- MySQL Single-threaded replication이 병목인 경우 `replica_parallel_workers` 필수
- SQL Server AG: `redo_rate`와 `redo_queue_size` 비율로 예상 catch-up 시간 계산
- Replica는 Primary 이상의 IO 성능 필요 (replay는 sequential write 아님)
- `hot_standby_feedback = on`과 Replica long TX 조합 → Primary vacuum 차단 주의
