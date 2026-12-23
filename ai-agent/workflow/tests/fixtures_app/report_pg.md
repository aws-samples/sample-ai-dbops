대상: example-postgresql-cluster (writer `example-postgresql-writer`, reader example-postgresql-reader-1) | 엔진 postgresql 16.4 | 111122223333/ap-northeast-2/example-postgresql-cluster

# DB 인시던트 리포트 INC-20261118T010000Z-0a1b2c3d

- 상태: **Recommendation only** (완화 계획 제시 (조치 미실행))
- 시작: 2026-11-18T01:00:00Z / 종료: 2026-11-18T01:07:30Z / 소요 450초
- 증상(입력): 배치 이후 응답 지연
- 토큰: 입력 123,456 / 출력 7,890

> 실행 수단이 있는 조치가 없어 사람 절차만 제시합니다.

## 요약

주문 테이블 잠금 대기로 응답이 지연됐습니다.

**Root cause:** H1 (확신도 high, 근거 two_tools)

## 가설 트리

- ✅ **H1** [PG-TS-006] 장시간 트랜잭션이 orders 행 잠금을 잡고 있다 — supported / root_cause
  - 지지: `get_pg_locks` blocking pid 123; waiters 4
  - 지지: `get_pg_stat_activity` pid 123 idle in transaction 12분
  - 반증 확인 [가설 유지] 다른 테이블 잠금인가 (`get_pg_locks`)
    - 틀렸다면: orders 외 테이블 대기 / 실제: orders 만 대기 4
  - 반증 확인 [판단 불가] CPU 포화인가 (`get_top_sql`)
    - 틀렸다면: CPU 대기 우세 / 실제: Lock 대기 우세
    - [워크플로] 판단 불가
  - 판정 이유: 지지 근거 2개, 반증 조회 유지
  - ❔ **H1a** [케이스 없음] 배치 작업이 트랜잭션을 닫지 않았다 — inconclusive / open
- ❌ **H2** [PG-TS-030] 테이블 bloat — refuted / rejected
  - 반증 확인: dead tuple 비율 → 2% 로 낮음

## 권고 (모두 사람 승인 필요, 실행하지 않음)

| # | 액션 ID | 권고 | 위험도 | 내용 |
|---|---|---|---|---|
| 1 | PG-TS-006-A01 | 차단 세션 종료 검토 | MEDIUM | pid 123 종료 전 소유자 확인 승인 \| 필요 |

## 수집 공백

- Performance Insights: 비활성

## 추가 확인 권고

- 배치 스케줄 확인

## 조치 계획

차단 세션 1개를 종료한다.

| 단계 | 분류 | 조치 | 인자 | 위험도 | 사유 |
|---|---|---|---|---|---|
| S1 차단 세션 종료 | approval_required | PG_TERMINATE_BACKEND | `{"pid": 123}` | MEDIUM | 승인 필요 | 쓰기 |

## Health Check

ABNORMAL 1 / UNKNOWN 1 / OK 1

| 상태 | 점검 | 현재값 | 직전 1시간 | 전주 | 비고 |
|---|---|---|---|---|---|
| ABNORMAL | HC-PG-BLOCKING lock 대기(blocked) 세션 수 | 4 sessions | 0 | - | 임계 >= 1 |
| UNKNOWN | HC-PG-TOPSQL Top SQL (Performance Insights) | -  | - | - | pi_disabled: Performance Insights 비활성 |
| OK | HC-PG-CPU writer CPU 사용률(CloudWatch) | 12.35 % | 11.25 | 10 | 최신 데이터포인트 60초 전 |
