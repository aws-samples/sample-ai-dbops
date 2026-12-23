# AI DBOps Production: Autonomous Multi-Engine DB Operations Based on 3 Data Sources / AI DBOps Production: 3중 데이터 소스 기반 멀티 엔진 자율 DB 운영

## Overview / 개요

A production DB operations agent implemented with the Amazon Bedrock AgentCore **Harness pattern**.
A single "DB Operations Agent" performs diagnosis, analysis, and remediation on a **Tool basis**,
and pinpoints the Root Cause by **cross-verifying 3 data sources**.

Amazon Bedrock AgentCore **Harness 패턴**으로 구현한 프로덕션 DB 운영 에이전트.
단일 "DB Operations Agent"가 **Tool 기반**으로 진단·분석·조치를 수행하며,
**3개 데이터 소스를 교차 검증**하여 Root Cause를 특정합니다.

## Differences vs. Workshop / Workshop 대비 차이점

| Category / 구분 | Workshop (git2) | Production (git3) |
|------|----------------|-------------------|
| DB Engine / DB 엔진 | Aurora PostgreSQL only / Aurora PostgreSQL 전용 | MySQL, PostgreSQL, SQL Server, Redis |
| Data Sources / 데이터 소스 | 2 (CW + DB direct) / 2개 (CW + DB직접) | **3 (CW + Prometheus/AMP + DB direct)** / **3개 (CW + Prometheus/AMP + DB직접)** |
| PromQL | None / 없음 | Per-engine dedicated queries + time-series compression / 엔진별 전용 쿼리 + 시계열 압축 |
| Diagnostic Tools / 진단 도구 | PG only / PG 전용 | Per-engine branching (Factory pattern) / 엔진별 분기 (Factory 패턴) |
| Action Tools / 액션 도구 | PG only / PG 전용 | Per-engine branching (INPLACE/ONLINE, etc.) / 엔진별 분기 (INPLACE/ONLINE 등) |
| Evidence | Double verification / 2중 검증 | **Triple cross-verification / 3중 교차 검증** |

## 3-Source Architecture / 3중 데이터 소스 아키텍처

```
┌─────────────────────────────────────────────────────────────────────┐
│                    DB Operations Agent (Bedrock)                      │
│                         system_prompt.md                              │
├──────────┬──────────────────┬──────────────────┬────────────────────┤
│          │                  │                  │                    │
│  ┌───────▼───────┐  ┌──────▼───────┐  ┌──────▼───────┐           │
│  │  CloudWatch   │  │ Prometheus   │  │  DB Direct   │           │
│  │  (surface sig)│  │ (engine int.)│  │ (realtime)   │           │
│  │  (표면 신호)   │  │ (엔진 내부)   │  │ (실시간 상태) │           │
│  └───────┬───────┘  └──────┬───────┘  └──────┬───────┘           │
│          │                  │                  │                    │
│          ▼                  ▼                  ▼                    │
│  CPU/Memory/IOPS    InnoDB/pg_stat     EXPLAIN/Locks              │
│  Conn/Latency       Wait Stats          Active Queries            │
│  연결수/Latency                                                     │
│  Network/Storage    Buffer Pool         Bloat/Replication         │
├──────────┴──────────────────┴──────────────────┴────────────────────┤
│                     Evidence Chain (3-way cross-verification / 3중 교차 검증)   │
├──────────────────────────────────────────────────────────────────────┤
│                     Action (approval-based / 승인 기반)                        │
└──────────────────────────────────────────────────────────────────────┘
```

## Per-Engine Diagnosis/Action / 지원 엔진별 진단/액션

### Aurora PostgreSQL
- **Diagnosis / 진단**: pg_stat_statements, pg_stat_activity, locks, bloat, autovacuum, replication, WAL
- **Automatic Actions / 자동 액션**: VACUUM, ANALYZE, CREATE INDEX CONCURRENTLY, REINDEX CONCURRENTLY
- **Approval Required / 승인 필요**: VACUUM FULL, REINDEX, CLUSTER, ALTER TABLE, KILL SESSION

### Aurora MySQL
- **Diagnosis / 진단**: performance_schema, information_schema, SHOW ENGINE INNODB STATUS, processlist
- **Automatic Actions / 자동 액션**: ANALYZE TABLE, OPTIMIZE TABLE, ALTER ADD INDEX (INPLACE)
- **Approval Required / 승인 필요**: ALTER TABLE (COPY), KILL SESSION, DROP INDEX

### SQL Server (RDS)
- **Diagnosis / 진단**: sys.dm_exec_query_stats, sys.dm_os_wait_stats, sys.dm_db_index_usage_stats, TempDB
- **Automatic Actions / 자동 액션**: UPDATE STATISTICS, CREATE INDEX (ONLINE), ALTER INDEX REBUILD (ONLINE)
- **Approval Required / 승인 필요**: ALTER INDEX REBUILD (OFFLINE), KILL SESSION, DROP INDEX

### ElastiCache Redis
- **Diagnosis / 진단**: INFO, SLOWLOG, MEMORY USAGE, CLIENT LIST
- **Automatic Actions / 자동 액션**: MEMORY PURGE, CONFIG SET maxmemory-policy
- **Approval Required / 승인 필요**: FLUSHDB, FLUSHALL, CONFIG REWRITE

## Evidence Chain 3-Way Cross-Verification Example / Evidence Chain 3중 교차 검증 예시

```
[Signal] CloudWatch: CPU 95% sustained for 10min
    ↓
[Prometheus] InnoDB row_lock_waits 급증, buffer_pool_hit_ratio 저하
    ↓
[DB Direct] SHOW PROCESSLIST → 특정 쿼리 200초 실행, table lock 대기
    ↓
[Root Cause] 대량 UPDATE가 InnoDB lock 경합 유발 → CPU 포화
    ↓
[Action] KILL SESSION (승인 필요) + 인덱스 추가 권고
```

## Time-Series Compression / 시계열 압축 (MAX_DATAPOINTS_FOR_LLM = 50)

A Prometheus range query can return thousands of data points.
To protect the LLM context window, automatic compression is applied:

Prometheus 범위 쿼리는 수천 개 데이터포인트를 반환할 수 있음.
LLM 컨텍스트 윈도우를 보호하기 위해 자동 압축:

1. Original data points > 50 → apply the LTTB (Largest Triangle Three Buckets) algorithm
2. Pass along summary statistics: min, max, avg, p50, p95, p99
3. Anomaly detection: spikes/drops are preserved even during compression

1. 원본 데이터포인트 > 50개 → LTTB (Largest Triangle Three Buckets) 알고리즘 적용
2. 요약 통계 함께 전달: min, max, avg, p50, p95, p99
3. 이상 탐지: 급변점(spike/drop)은 압축 시에도 보존

## Quick Start

### 1. Prerequisites / 1. 사전 요구사항
```bash
pip install -r requirements.txt
```

### 2. Configure the config files / 2. 설정 파일 구성
```bash
cp config/db_config.yaml.example config/db_config.yaml
cp config/prometheus_config.yaml.example config/prometheus_config.yaml
# Edit to match your environment
# 환경에 맞게 편집
```

### 3. Create DB users / 3. DB 사용자 생성
```bash
# Create per-engine readonly + action users
# 엔진별 readonly + action 사용자 생성
psql -f setup/create_db_users.sql  # PostgreSQL
MYSQL_PWD="$DB_ADMIN_PASSWORD" dbops-mysql -h <DB엔드포인트> -u <관리자> < setup/create_db_users.sql  # MySQL 섹션
```

### 4. Apply IAM policy / 4. IAM 정책 적용
```bash
aws iam put-role-policy \
  --role-name AgentCoreRole \
  --policy-name DBOpsAgentPolicy \
  --policy-document file://setup/iam_policy.json
```

### 5. Verify AMP connectivity / 5. AMP 연결 확인
```bash
# Prometheus query test
# Prometheus 쿼리 테스트
aws amp query \
  --workspace-id ws-xxxxx \
  --query-string 'up{job="rds-exporter"}'
```

### 6. Run the Harness / 6. Harness 실행
```python
python harness/invocation_example.py
```

## File Structure / 파일 구조

```
ai-agent/
├── README.md                           # This file / 이 파일
├── requirements.txt                    # Python dependencies / Python 의존성
├── harness/
│   ├── system_prompt.md                # 3-source expert prompt / 3중 소스 전문가 프롬프트
│   ├── harness_setup_guide.md          # Harness setup guide / Harness 구성 가이드
│   └── invocation_example.py           # Execution example / 실행 예시
├── tools/
│   ├── __init__.py
│   ├── cloudwatch_tools.py             # CW Database Insight
│   ├── prometheus_tools.py             # AMP PromQL + time-series compression / AMP PromQL + 시계열 압축
│   ├── db_diagnostic_tools.py          # Multi-DB diagnosis / Multi-DB 진단
│   ├── db_action_tools.py             # Multi-DB actions / Multi-DB 액션
│   ├── evidence_chain.py              # 3-source Evidence Chain / 3중 소스 Evidence Chain
│   ├── baseline_verify.py             # Before/After verification / Before/After 검증
│   └── approval.py                    # Human-in-the-Loop
├── config/
│   ├── db_config.yaml                  # Multi-DB config / 멀티 DB 설정
│   ├── prometheus_config.yaml          # AMP config / AMP 설정
│   └── thresholds.yaml                # Per-engine thresholds / 엔진별 임계값
├── promql/
│   ├── mysql_queries.yaml
│   ├── postgresql_queries.yaml
│   ├── sqlserver_queries.yaml
│   └── redis_queries.yaml
├── security/
│   ├── sql_validator.py                # Multi-DB SQL validation / Multi-DB SQL 검증
│   └── allowed_actions.yaml            # Per-engine auto/approval classification / 엔진별 자동/승인 분류
├── eventbridge/
│   ├── alarm_rule.json
│   └── scheduled_rule.json
├── setup/
│   ├── create_db_users.sql
│   ├── iam_policy.json
│   └── deploy.sh
└── docs/
    └── architecture.md
```

## License / 라이선스

Internal Use Only — AWS Professional Services
