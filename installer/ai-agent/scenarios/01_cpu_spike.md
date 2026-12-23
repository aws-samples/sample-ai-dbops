# 시나리오 01: CPU 급등 (Production)

## 상황

| 지표 | 값 | 소스 |
|------|-----|------|
| CPU Utilization | 95% | CloudWatch |
| node_cpu_seconds_total (usr) | 0.95 | Prometheus |
| DB Load (AAS) | 15 | Performance Insights |
| pg_stat_activity active | 15 | DB 직접 |
| 알람 | `aiops-cpu-high-prod-db-01` | EventBridge |

---

## Evidence Chain (3중 소스)

### Step 1: CloudWatch — 초기 감지

```
Detect → CPUUtilization = 95% (임계치: 80%)
```

### Step 2: Prometheus — 시스템 레벨 확인

```promql
# [S29] 주의: 관리형 RDS/Aurora 는 node_exporter 가 없어 아래 node_*/process_* 메트릭이 없다.
#   호스트 CPU 는 CloudWatch CPUUtilization + Enhanced Monitoring os.cpuUtilization.* (rds:cpu_utilization_percent recording rule)
#   를 사용하라. 아래 node_* 쿼리는 EC2 self-managed PostgreSQL(node_exporter 배포) 환경에서만 유효.
# CPU 사용률 (user space)
100 - (avg by (instance) (rate(node_cpu_seconds_total{mode="idle", instance="prod-db-01"}[5m])) * 100)

# DB 프로세스별 CPU
rate(process_cpu_seconds_total{job="postgres"}[5m])

# Context Switch (과부하 지표)
rate(node_context_switches_total{instance="prod-db-01"}[5m])
```

```
Correlate → user CPU 95%, system CPU 3%, iowait 2%
            → 순수 연산 부하 (IO 아님)
            → context_switches 급증 → 다수 프로세스 경합
```

### Step 3: Performance Insights — DB Load

```promql
# Prometheus PostgreSQL Exporter
pg_stat_activity_count{state="active", datname="production"}
```

```
Investigate → Active Sessions = 15, Top Wait = CPU
```

### Step 4: Top SQL 식별

```promql
# 쿼리별 실행시간 증가율
topk(5, rate(pg_stat_statements_total_exec_time_seconds{datname="production"}[5m]))
```

```sql
-- DB 직접 조회
SELECT queryid, query, calls, mean_exec_time, total_exec_time
FROM pg_stat_statements
ORDER BY total_exec_time DESC
LIMIT 5;
```

```
Correlate → queryid=123 이 전체 DB Load의 68% 차지
            Prometheus와 PI 데이터 교차 확인 일치
```

### Step 5: EXPLAIN ANALYZE

```sql
EXPLAIN (ANALYZE, BUFFERS) SELECT * FROM orders
WHERE customer_id = 'C-9981' AND status = 'pending';
```

```
Diagnose → Seq Scan on orders
           rows_removed_by_filter = 18,000,000
           Root Cause: missing index on (customer_id, status)
```

---

## Action

**승인 수준**: 자동 ✅ (단, 대상이 `prod-*`=gold 등급이면 `upgrade_auto_to_approval`로 승인 필요로 격상됨 — 예외는 EXPLAIN/EXPLAIN_PLAN만)

### PostgreSQL

```sql
CREATE INDEX CONCURRENTLY idx_orders_customer_status
ON orders (customer_id, status);
```

### MySQL (InnoDB) 변형

```sql
-- MySQL 8.0+ 에서는 ALGORITHM=INPLACE로 온라인 DDL
ALTER TABLE orders ADD INDEX idx_orders_customer_status (customer_id, status),
ALGORITHM=INPLACE, LOCK=NONE;
```

### SQL Server 변형

```sql
-- ONLINE=ON으로 서비스 중단 없이 인덱스 생성
CREATE NONCLUSTERED INDEX IX_orders_customer_status
ON dbo.orders (customer_id, status)
WITH (ONLINE = ON);
```

---

## Verify (3중 소스)

| 지표 | Before | After | 소스 |
|------|--------|-------|------|
| CPU Utilization | 91% | 56% | CloudWatch |
| node_cpu user | 0.95 | 0.56 | Prometheus |
| Query Latency | 2,400ms | 380ms | pg_stat_statements |
| DB Load | 15 | 3.2 | PI |
| active sessions | 15 | 3 | DB 직접 |

### Prometheus 검증 쿼리

```promql
# CPU 정상화 확인
avg_over_time(
  (100 - avg by (instance) (rate(node_cpu_seconds_total{mode="idle", instance="prod-db-01"}[5m])) * 100)[30m:]
)

# 쿼리 실행시간 감소 확인
pg_stat_statements_mean_exec_time_seconds{queryid="123", datname="production"}
```

---

## Harness 호출 예시

```python
import boto3
import json

client = boto3.client('bedrock-agentcore', region_name='ap-northeast-2')

response = client.invoke_agent_runtime(
    agentRuntimeArn='arn:aws:bedrock:ap-northeast-2:<YOUR_ACCOUNT_ID>:harness/dbops-prod',
    runtimeSessionId='session-cpu-spike-001',
    payload=json.dumps({
            "alarm_name": "aiops-cpu-high-prod-db-01",
            "db_identifier": "prod-db-01",
            "alarm_state": "ALARM",
            "timestamp": "2026-08-22T03:15:00Z",
            "data_sources": ["cloudwatch", "prometheus", "db_direct"],
            "instruction": "DB 'prod-db-01'에서 CPU 95% 알람이 발생했습니다. 3중 소스로 교차 검증하고 Evidence Chain으로 진단해주세요."
        }).encode("utf-8")
)

print(json.dumps(response, indent=2, ensure_ascii=False))
```

---

## 학습 포인트

- 3중 소스 교차 검증으로 False Positive 제거
- Prometheus의 `rate()` 함수로 실시간 변화율 추적 가능
- 엔진별 Online DDL 옵션 차이 이해 필요
- CloudWatch는 1분 해상도, Prometheus는 15초 해상도 → 상세 분석에 Prometheus 활용
