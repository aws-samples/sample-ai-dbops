# Scenario 04: Replica Lag

## 시나리오 개요

| 항목 | 값 |
|------|-----|
| **증상** | 읽기 복제본 지연 증가 (> 60초) |
| **근본 원인** | Writer에서 대량 WAL 생성 / Replica apply 지연 |
| **해결 방법** | 원인 분석 → 보고 (자동 해결 어려움) |
| **난이도** | ⭐⭐⭐ |
| **자동 해결** | ⚠️ 제한적 (분석 + 보고 위주) |

## 시나리오 흐름

```
CloudWatch Alarm (AuroraReplicaLag > 60s)
    ↓
Agent: get_database_insight_metrics(metric_group="db_load")
    ↓ Writer DB Load 확인
Agent: get_replication_status()
    ↓ replica_lag_seconds=85, replay_lag_bytes=536870912 (512MB)
Agent: get_wal_status()
    ↓ WAL generation rate 높음, checkpoint_write_time 증가
Agent: get_pg_stat_activity()
    ↓ Writer에서 bulk INSERT/UPDATE 진행 중 확인
Agent: get_pg_stat_statements(sort_by="rows")
    ↓ Bulk operation: INSERT INTO ... SELECT (rows=5000000)
Agent: ★ Root Cause: Bulk data load on writer generating excessive WAL
    ↓
Agent: format_incident_context(chain)
    ↓ 구조화된 리포트 생성 → 운영자에게 보고
    ↓ 권장사항: 
    ↓   1. Bulk load 완료까지 대기 (예상 시간 계산)
    ↓   2. 대안: 배치 크기 줄이기 / 비피크 시간에 실행
```

## 테스트 데이터 준비

```sql
-- Writer에서 대량 데이터 작업 수행 (WAL 대량 생성)
-- ⚠️ Aurora에서는 replica lag이 storage layer에서 발생하므로
--    on-prem PostgreSQL과 다르게 동작할 수 있습니다.

-- 1. 대형 테이블에 대량 INSERT
CREATE TABLE bulk_load_test (
    id SERIAL,
    data TEXT,
    created_at TIMESTAMP DEFAULT now()
);

-- 대량 삽입 (WAL 대량 생성)
INSERT INTO bulk_load_test (data)
SELECT repeat('x', 1000)
FROM generate_series(1, 5000000);

-- 2. 대량 UPDATE (모든 행 수정 → WAL 폭증)
UPDATE bulk_load_test SET data = repeat('y', 1000) WHERE id % 2 = 0;
```

## CloudWatch Alarm 생성

```bash
# Aurora Replica Lag 알람
aws cloudwatch put-metric-alarm \
    --alarm-name "aiops-replica-lag-my-aurora-cluster" \
    --namespace "AWS/RDS" \
    --metric-name "AuroraReplicaLag" \
    --dimensions Name=DBClusterIdentifier,Value=my-aurora-cluster \
    --statistic Average \
    --period 60 \
    --evaluation-periods 3 \
    --threshold 60000 \
    --comparison-operator GreaterThanThreshold
```

## 기대 결과

### Agent 행동 순서

1. **Signal 수신**: Replica Lag > 60s 알람
2. **Replication 상태**: `get_replication_status()` → lag 수치 확인
3. **WAL 상태**: `get_wal_status()` → WAL 생성량 확인
4. **Writer 분석**: `get_pg_stat_activity()` → 진행 중인 대량 작업 확인
5. **Top SQL**: `get_pg_stat_statements()` → 원인 쿼리 식별
6. **Root Cause**: "Bulk INSERT generating 512MB/min WAL, exceeding replica apply rate"
7. **Action**: 이 경우 "자동 해결"보다 "분석 보고"가 적절
8. **Report**: 구조화된 인시던트 리포트 생성

### 보고서 예시

```json
{
  "incident_id": "ec-20250115103000",
  "severity": "WARNING",
  "summary": {
    "signal": "aiops-replica-lag: AuroraReplicaLag = 85s (threshold: 60s)",
    "root_cause": "Bulk data load generating WAL at 512MB/min",
    "action_taken": "Analysis and report (no auto-remediation available)"
  },
  "recommendations": [
    {
      "priority": 1,
      "action": "Wait for bulk operation to complete",
      "estimated_time": "~15 minutes based on current progress",
      "risk": "NONE"
    },
    {
      "priority": 2,
      "action": "Reduce batch size for future bulk loads",
      "details": "Split into 100K row batches with 5s delay between batches",
      "risk": "NONE"
    },
    {
      "priority": 3,
      "action": "Schedule bulk operations during maintenance window",
      "details": "Move to off-peak hours (KST 02:00-05:00)",
      "risk": "NONE"
    }
  ],
  "monitoring": {
    "next_check": "5 minutes",
    "escalate_if": "Lag exceeds 300 seconds or continues increasing"
  }
}
```

## Replication 진단 쿼리 (참고)

```sql
-- Aurora에서의 replica lag 확인
SELECT
    server_id,
    session_id,
    replica_lag_in_msec,
    last_update_timestamp
FROM aurora_replica_status();

-- WAL 상태 (Writer)
SELECT
    pg_current_wal_lsn() AS current_lsn,
    pg_wal_lsn_diff(pg_current_wal_lsn(), sent_lsn) AS pending_bytes,
    pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn) AS replay_lag_bytes,
    state,
    sync_state
FROM pg_stat_replication;
```

## 학습 포인트

1. **모든 문제가 자동 해결 가능하진 않음**: Agent는 분석/보고도 가치 있는 작업
2. **Root Cause ≠ Action**: 원인을 알아도 즉시 해결할 수 없는 경우 존재
3. **WAL과 Replication**: WAL 생성 속도 > Apply 속도 → lag 발생 원리
4. **Aurora 특성**: Storage-based replication이므로 일반 PostgreSQL과 다름
5. **예방 권장사항**: 배치 크기 조절, 시간대 분산 등 운영 가이드 제시
6. **에스컬레이션 기준**: 자동 해결 불가 → 명확한 에스컬레이션 조건 제시
