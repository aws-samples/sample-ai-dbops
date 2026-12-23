# 시나리오 가이드

## DB Incident Lifecycle

모든 시나리오는 10단계 라이프사이클을 따릅니다:

```
Observe → Detect → Investigate → Correlate → Diagnose → Recommend → Authorize → Act → Verify → Learn
```

| 단계 | 설명 |
|------|------|
| **Observe** | CloudWatch 메트릭, Performance Insights 지표 수집 |
| **Detect** | 임계치 초과 또는 이상 패턴 감지 |
| **Investigate** | 관련 지표·로그 심층 조사 |
| **Correlate** | 다중 데이터 소스 상관관계 분석 |
| **Diagnose** | Root Cause 특정 |
| **Recommend** | 조치 방안 제시 |
| **Authorize** | 정책에 따른 승인 (자동/수동) |
| **Act** | 실제 조치 수행 |
| **Verify** | Before/After 비교로 효과 확인 |
| **Learn** | 패턴 학습 및 Runbook 업데이트 |

---

## 시나리오 목록

| # | 시나리오 | 요약 |
|---|----------|------|
| 01 | [CPU 급등](./01_cpu_spike.md) | 비효율 쿼리로 인한 CPU 95% 급등 → Missing Index 진단 → CREATE INDEX CONCURRENTLY |
| 02 | [Lock 경합](./02_lock_contention.md) | 장시간 트랜잭션이 다수 세션 블로킹 → Blocking PID 식별 → 세션 종료 (승인 필요) |
| 03 | [테이블 Bloat](./03_bloat.md) | Dead tuple 급증으로 autovacuum 지연 → Bloat 비율 분석 → VACUUM 실행 |
| 04 | [Replication Lag](./04_replica_lag.md) | Replica 지연 증가 → WAL 생성량/네트워크 병목 분석 → 원인별 대응 |
| 05 | [비효율 쿼리](./05_bad_sql.md) | 특정 쿼리 latency 급증 → Execution Plan 분석 → 인덱스 최적화 |

---

## 사용법

각 시나리오 문서에는 다음이 포함됩니다:

1. **상황 설명** — 알람 조건과 초기 증상
2. **Evidence Chain** — 단계별 진단 경로
3. **Action** — 수행할 조치와 승인 수준
4. **Verify** — Before/After 메트릭 비교
5. **Harness 호출 예시** — boto3 코드 샘플
