# 시나리오 가이드 (Production)

## DB Incident Lifecycle

모든 시나리오는 10단계 라이프사이클을 따릅니다:

```
Observe → Detect → Investigate → Correlate → Diagnose → Recommend → Authorize → Act → Verify → Learn
```

| 단계 | 설명 |
|------|------|
| **Observe** | 3중 데이터 소스 (CloudWatch + Prometheus + DB 직접) 수집 |
| **Detect** | 임계치 초과 또는 이상 패턴 감지 |
| **Investigate** | 멀티 소스 교차 검증 |
| **Correlate** | 시간축 기반 상관관계 + 인프라 계층 연결 |
| **Diagnose** | Root Cause 특정 (엔진별 분기) |
| **Recommend** | 조치 방안 제시 (엔진별 최적화) |
| **Authorize** | 정책에 따른 승인 (자동/수동) |
| **Act** | 실제 조치 수행 |
| **Verify** | Before/After 비교 (3중 소스 모두 확인) |
| **Learn** | 패턴 학습 및 Runbook 업데이트 |

---

## 3중 데이터 소스 아키텍처

```
┌─────────────────────────────────────────────────────┐
│                  AI Agent                            │
├─────────────────────────────────────────────────────┤
│  ┌──────────┐  ┌──────────────┐  ┌──────────────┐  │
│  │CloudWatch│  │  Prometheus  │  │   DB 직접    │  │
│  │  Metrics │  │   /PromQL    │  │   쿼리       │  │
│  └────┬─────┘  └──────┬───────┘  └──────┬───────┘  │
│       │               │                  │          │
│       ▼               ▼                  ▼          │
│  RDS/Aurora      Node Exporter      pg_stat_*       │
│  메트릭          PostgreSQL Exp.    information_     │
│  PI 메트릭       MySQL Exporter     schema           │
│                  Custom Metrics     sys.dm_*         │
└─────────────────────────────────────────────────────┘
```

---

## 시나리오 목록

| # | 시나리오 | 요약 |
|---|----------|------|
| 01 | [CPU 급등](./01_cpu_spike.md) | 비효율 쿼리 CPU 급등 → 3중 소스 진단 → 엔진별 인덱스 생성 |
| 02 | [Lock 경합](./02_lock_contention.md) | Lock 경합 → 엔진별 Lock 진단 (PG/MySQL/MSSQL) → 세션 종료 |
| 03 | [테이블 Bloat](./03_bloat.md) | Dead tuple/InnoDB fragmentation → 엔진별 정리 전략 |
| 04 | [Replication Lag](./04_replica_lag.md) | 복제 지연 → WAL/binlog/AG 분석 → 원인별 대응 |
| 05 | [비효율 쿼리](./05_bad_sql.md) | 쿼리 성능 저하 → 엔진별 실행계획 분석 → 최적화 |

---

## 멀티 엔진 지원

| 엔진 | Lock 진단 | Bloat/Fragmentation | Replication |
|------|-----------|--------------------:|-------------|
| PostgreSQL | pg_locks, pg_stat_activity | pg_stat_user_tables, n_dead_tup | pg_stat_replication |
| MySQL | information_schema.innodb_locks | InnoDB fragmentation ratio | SHOW SLAVE STATUS |
| SQL Server | sys.dm_tran_locks, sys.dm_exec_requests | sys.dm_db_index_physical_stats | sys.dm_hadr_database_replica_states |

---

## Prometheus 연동

모든 시나리오에서 PromQL 쿼리 예시가 포함됩니다:

```promql
# 기본 메트릭 예시
rate(pg_stat_statements_total_exec_time_seconds[5m])
pg_stat_user_tables_n_dead_tup{datname="production"}
mysql_global_status_innodb_row_lock_waits
mssql_deadlocks_total
```
