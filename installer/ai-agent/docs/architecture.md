# Architecture: AI DBOps Production Agent

## 설계 철학

### AgentCore Harness 패턴

기존의 "Supervisor → HealthCheck Agent → Action Agent" 분기 패턴 대신,
**단일 Agent + Tool** 구조를 채택합니다.

```
[기존 — 제거됨]                      [현재 — Harness 패턴]

Supervisor Agent                    DB Operations Agent
├── HealthCheck Agent               ├── Tool: cloudwatch_tools
├── Action Agent                    ├── Tool: prometheus_tools
└── Notification Agent              ├── Tool: db_diagnostic_tools
                                    ├── Tool: db_action_tools
                                    ├── Tool: evidence_chain
                                    ├── Tool: baseline_verify
                                    └── Tool: approval
```

**이유:**
1. LLM이 상황에 맞게 도구를 자율 선택하는 것이 경직된 분기보다 유연함
2. Tool 단위로 독립 테스트 가능
3. 구성 변경 = config 수정만 (코드 변경 불필요)
4. 디버깅 용이 (각 도구 호출 추적 가능)

## 3중 데이터 소스 아키텍처

```
                    ┌─────────────────────────────────┐
                    │     Amazon Bedrock AgentCore     │
                    │   (Claude Sonnet / system_prompt) │
                    └──────────────┬──────────────────┘
                                   │
              ┌────────────────────┼────────────────────┐
              │                    │                    │
    ┌─────────▼─────────┐ ┌──────▼──────────┐ ┌──────▼──────────┐
    │   CloudWatch       │ │  Prometheus/AMP  │ │   DB Direct      │
    │   (cloudwatch_     │ │  (prometheus_    │ │   (db_diagnostic_│
    │    tools.py)       │ │   tools.py)      │ │    tools.py)     │
    └─────────┬─────────┘ └──────┬──────────┘ └──────┬──────────┘
              │                    │                    │
              ▼                    ▼                    ▼
    ┌─────────────────┐  ┌────────────────┐  ┌────────────────────┐
    │ AWS CloudWatch   │  │ AMP Workspace  │  │ DB Instances       │
    │ Performance      │  │ (SigV4 Auth)   │  │ (readonly conn)    │
    │ Insights         │  │                │  │                    │
    └─────────────────┘  └────────────────┘  └────────────────────┘
```

### 각 소스의 역할

| 소스 | 역할 | 특성 | 비용 |
|------|------|------|------|
| CloudWatch | 표면 신호 감지 | 5분 주기, 인프라 수준 | 낮음 |
| Prometheus/AMP | 엔진 내부 동작 파악 | 15~60초 주기, 상세 | 중간 |
| DB Direct | 실시간 정확한 원인 특정 | 즉시, 가장 상세 | DB 부하 |

### 데이터 흐름

1. **Signal 단계**: CloudWatch 알람 또는 정기 점검에서 이상 감지
2. **Correlation 단계**: Prometheus에서 엔진 내부 메트릭으로 원인 단서 확인
3. **Root Cause 단계**: DB Direct에서 구체적 세션/쿼리/락 특정
4. **Action 단계**: 원인에 맞는 조치 실행 (승인 필요 시 HITL)
5. **Verify 단계**: Before/After 비교로 효과 검증

## 멀티 엔진 지원 설계

### Factory 패턴

```python
# 엔진별 진단 도구 인스턴스 생성
diagnostics = get_diagnostic_tools(
    engine="aurora-mysql",        # 엔진 종류
    instance="prod-mysql-writer", # 인스턴스 ID
    connection_params={...}       # readonly credential
)

# 동일한 인터페이스로 모든 엔진 진단
result = diagnostics.get_active_queries(min_duration_seconds=5)
result = diagnostics.get_locks()
result = diagnostics.explain_query(sql, analyze=False)
```

### 엔진별 차이 처리

| 메서드 | PostgreSQL | MySQL | SQL Server | Redis |
|--------|-----------|-------|------------|-------|
| active_queries | pg_stat_activity | processlist | dm_exec_requests | SLOWLOG |
| locks | pg_locks | data_lock_waits | dm_tran_locks | CLIENT LIST |
| explain | EXPLAIN (FORMAT JSON) | EXPLAIN FORMAT=JSON | SHOWPLAN_XML | N/A |
| replication | pg_stat_replication | SHOW REPLICA STATUS | dm_hadr_* | INFO replication |

## 시계열 압축 (LTTB)

Prometheus 범위 쿼리는 수천 개 데이터포인트를 반환할 수 있습니다.
LLM 컨텍스트 윈도우(~200K tokens)를 보호하면서도 의미 있는 정보를 전달하기 위해
**LTTB (Largest Triangle Three Buckets)** 알고리즘을 사용합니다.

```
원본: 1440개 데이터포인트 (24시간, 1분 간격)
       ↓ LTTB 압축
압축: 50개 데이터포인트 + 요약 통계 (min, max, avg, p50, p95, p99)
       ↓ 급변점 보존
최종: 50~55개 (시각적으로 중요한 포인트 + spike/drop 보존)
```

### 왜 LTTB인가?

- **단순 샘플링**: 중요한 패턴(spike/drop)을 놓칠 수 있음
- **평균 집계**: 극값이 사라져 이상 탐지에 부적합
- **LTTB**: 시각적으로 가장 대표적인 포인트를 보존 → 이상 패턴 유지

## 보안 설계

### Credential 분리

```
┌────────────────────┐     ┌────────────────────┐
│  readonly          │     │  action             │
│  credential        │     │  credential         │
├────────────────────┤     ├────────────────────┤
│ SELECT             │     │ SELECT              │
│ SHOW               │     │ CREATE INDEX        │
│ EXPLAIN            │     │ VACUUM/ANALYZE      │
│ 시스템 뷰 조회      │     │ KILL SESSION        │
│                    │     │ ALTER (승인 후)      │
└────────────────────┘     └────────────────────┘
       ↓                          ↓
   진단 도구만 사용             액션 도구만 사용
                               + HITL 승인 필요
```

### SQL Identifier 검증 흐름

```
사용자 입력 (테이블명, 인덱스명)
       ↓
validate_identifier()
       ↓ 검증 통과?
       ├── YES → 동적 SQL 생성 (quote_ident/backtick/bracket)
       └── NO  → SQLValidationError 발생 → 에이전트에 오류 반환
```

### 액션 승인 흐름

```
에이전트: "KILL SESSION 필요"
       ↓
validate_action_allowed(engine, action)
       ↓ auto_allowed?
       ├── YES → 즉시 실행
       └── NO  → request_approval()
                      ↓
                SSM에 요청 저장 + SNS 알림
                      ↓
                운영자: 승인/거부
                      ↓
                check_approval_status()
                      ↓ approved?
                      ├── YES → 실행
                      └── NO  → 에이전트에 거부 통보
```

## EventBridge 통합

```
┌──────────────┐     ┌──────────────┐     ┌──────────────┐
│  CloudWatch  │     │  EventBridge │     │   Lambda     │
│  Alarm       │────▶│  Rule        │────▶│  (invoke)    │
└──────────────┘     └──────────────┘     └──────┬───────┘
                                                  │
┌──────────────┐     ┌──────────────┐            │
│  Schedule    │     │  EventBridge │            ▼
│  (hourly)    │────▶│  Rule        │────▶┌──────────────┐
└──────────────┘     └──────────────┘     │  Bedrock     │
                                          │  Agent       │
                                          └──────────────┘
```

## 배포 아키텍처

```
┌─────────────────────────────────────────────────────────────────┐
│                        AWS Account                               │
├─────────────────────────────────────────────────────────────────┤
│                                                                  │
│  ┌──────────┐   ┌──────────┐   ┌──────────┐   ┌──────────┐   │
│  │ Bedrock  │   │ Lambda   │   │ EventBr. │   │ AMP      │   │
│  │ Agent    │   │ (invoke) │   │ Rules    │   │ Workspace│   │
│  └────┬─────┘   └────┬─────┘   └────┬─────┘   └────┬─────┘   │
│       │              │              │              │          │
│  ┌────▼──────────────▼──────────────▼──────────────▼─────┐   │
│  │                  IAM Role (DBOpsAgentRole)              │   │
│  └────────────────────────────────────────────────────────┘   │
│       │                                                       │
│  ┌────▼─────┐   ┌──────────┐   ┌──────────┐                 │
│  │ Secrets  │   │ SSM      │   │ SNS      │                 │
│  │ Manager  │   │ ParamStr │   │ Topic    │                 │
│  └──────────┘   └──────────┘   └──────────┘                 │
│                                                               │
├───────────────────────────────────────────────────────────────┤
│  ┌──────────┐   ┌──────────┐   ┌──────────┐   ┌──────────┐ │
│  │ Aurora   │   │ Aurora   │   │ RDS      │   │ ElastiC. │ │
│  │ PG       │   │ MySQL    │   │ SQL Svr  │   │ Redis    │ │
│  └──────────┘   └──────────┘   └──────────┘   └──────────┘ │
└─────────────────────────────────────────────────────────────────┘
```
