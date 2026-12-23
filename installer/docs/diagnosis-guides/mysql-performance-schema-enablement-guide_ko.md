# Aurora MySQL Performance Schema 심화 활성화 가이드 (옵션)

> **목적**: Performance Schema의 기본 비활성 consumer/instrument를 활성화하여 커스텀 메트릭 수집 범위를 확장하는 방법 정리
> **작성일**: 2026-09-08
> **검증**: 모든 기본값(ON/OFF)은 MySQL 8.0 공식 매뉴얼 및 mysqld_exporter 소스코드로 교차 검증 (부록 출처 참조)
> **주의**: ⚠️ 파라미터 튜닝은 각 운영 환경의 부하/요구사항에 따라 **사용자가 개별 판단**하여 적용해야 합니다. 본 문서는 활성화 시 얻는 모니터링 항목과 오버헤드를 안내합니다.

---

## 0. 개요 — 왜 이 가이드가 필요한가

[Aurora MySQL 장애 진단 가이드]에서 확인했듯, **CloudWatch Database Insights(1계층)는 리소스·Lock·HLL·Purge·Wait Event를 매우 폭넓게 제공**한다. 그러나 다음 두 상황에서는 Performance Schema 기반 커스텀 메트릭(3계층)이 필요하다:

1. **2계층(Prometheus Exporter) 단독 환경** — CloudWatch Database Insights를 쓰지 않고 Exporter만으로 모니터링하는 경우 (예: 온프레미스/타 클라우드, 또는 AWS라도 Grafana 중심 운영)
2. **1계층이 제공하지 않는 심층 정보** — 예: Wait Event의 **누적 시간 통계**(events_waits_summary), 실행 단계별 시간 분해(events_stages), 개별 쿼리 실행 이력(events_statements_history_long)

이런 데이터는 Performance Schema의 특정 consumer/instrument가 **활성화되어 있어야만** 수집된다.

---

## 1. Performance Schema 활성화 계층 (3단계 스위치)

Performance Schema는 **3단계 스위치**를 모두 켜야 데이터가 수집된다:

```
┌────────────────────────────────────────────────────────────────┐
│ 1. performance_schema = ON              (엔진 자체 활성화)        │
│         ↓                                                        │
│ 2. Instruments 활성화 (ENABLED='YES')   무엇을 계측할지          │
│    setup_instruments 테이블                                      │
│         ↓                                                        │
│ 3. Consumers 활성화 (ENABLED='YES')     어디에 기록할지          │
│    setup_consumers 테이블                                        │
└────────────────────────────────────────────────────────────────┘
```

**세 가지가 모두 켜져야** 해당 테이블에 데이터가 쌓인다. 하나라도 꺼져 있으면 조회해도 빈 값이다.

### Aurora MySQL 특이사항

- Aurora MySQL은 `performance_schema`를 **파라미터 그룹**(`performance_schema = 1`)으로 제어하며, 변경 시 **인스턴스 재시작 필요**.
- 일부 instrument/consumer는 런타임 `UPDATE`로 즉시 변경 가능(재시작 불필요)하나, 재시작 시 파라미터 그룹 설정값으로 초기화된다.

---

## 2. MySQL 8.0 기본 활성화 상태 (공식 매뉴얼 검증)

### Consumer 기본값

| Consumer | 기본값 | 비고 |
|----------|:------:|------|
| `global_instrumentation` | ✅ ON | |
| `thread_instrumentation` | ✅ ON | |
| `statements_digest` | ✅ ON | **Top SQL digest 집계는 기본 수집됨** |
| `events_statements_current` | ✅ ON | |
| `events_statements_history` | ✅ ON | 스레드별 최근 이력 |
| `events_statements_history_long` | ❌ OFF | 전역 최근 문장 이력 |
| `events_transactions_current` | ✅ ON | |
| `events_transactions_history` | ✅ ON | |
| `events_transactions_history_long` | ❌ OFF | |
| `events_waits_current` | ❌ **OFF** | wait 계열 전부 기본 비활성 |
| `events_waits_history` | ❌ **OFF** | |
| `events_waits_history_long` | ❌ **OFF** | |
| `events_stages_current` | ❌ **OFF** | stage 계열 전부 기본 비활성 |
| `events_stages_history` | ❌ **OFF** | |
| `events_stages_history_long` | ❌ **OFF** | |

> 출처: MySQL 8.0 Reference Manual §29.4.7 (setup_consumers), §29.12.4 (wait consumers disabled by default), §29.12.5 (stage consumers disabled by default).

### Instrument 기본값

| Instrument | 기본 상태 | 비고 |
|------------|-----------|------|
| `statement/*` | ✅ Enabled + timed | |
| `transaction` | ✅ Enabled + timed | |
| `wait/*` | ⚠️ 혼합 | `wait/io/file/innodb/*`=ON, `wait/io/socket/*`=OFF 등 |
| `stage/*` | ❌ 대부분 OFF | 진행률(progress) instrument 일부만 ON |
| `memory/*` | ❌ 전역 미활성 | |

### ⭐ data_locks / data_lock_waits — 활성화 불필요

**Lock 블로킹 체인 조회에 쓰는 `performance_schema.data_locks` / `data_lock_waits`는 consumer/instrument 활성화가 전혀 필요 없다.** MySQL 8.0 공식 매뉴얼(§29.12.13):

> "Unlike most Performance Schema data collection, there are no instruments for controlling whether data lock information is collected... The Performance Schema collects information that is already available in the server, so there is no memory or CPU overhead."

→ **`SELECT` 권한만 있으면 즉시 사용 가능** (MySQL 8.0.1+ / Aurora MySQL 8.0). 별도 활성화 옵션 불필요.

---

## 3. 옵션별 활성화 가이드

각 옵션은 **독립적으로 활성화 가능**하며, 얻는 모니터링 항목과 오버헤드가 다르다.

### [옵션 A] Wait Event 누적 통계 — 2계층 단독 환경의 Wait 분석

> **1계층이 있으면**: CloudWatch Database Insights의 DB Load Wait Event가 이미 세션별 wait를 상세 제공하므로 이 옵션은 **대부분 불필요**하다.
> **2계층 단독 환경**: Exporter로 Wait Event 누적 통계를 얻으려면 이 옵션 활성화가 필요하다.

#### 활성화

```sql
UPDATE performance_schema.setup_instruments
SET ENABLED = 'YES', TIMED = 'YES'
WHERE NAME LIKE 'wait/%';

UPDATE performance_schema.setup_consumers
SET ENABLED = 'YES'
WHERE NAME IN ('events_waits_current', 'events_waits_history', 'events_waits_history_long');
```

#### 수집 가능해지는 것

| 쿼리 대상 | 내용 |
|-----------|------|
| `events_waits_summary_global_by_event_name` | mutex/rwlock/IO별 누적 대기 통계 |
| `events_waits_current` | 현재 각 세션의 대기 이벤트 |
| `events_waits_summary_by_instance` | 파일/인덱스별 I/O 대기 |

**오버헤드**: 🟡 중간 — wait 계측은 가장 빈번. `wait/synch/mutex/%`, `wait/synch/rwlock/%`, `wait/io/file/%`만 선택 활성화하여 최소화 권장.

---

### [옵션 B] Statement 개별 실행 이력

> **참고**: `statements_digest`(digest 집계)와 `events_statements_history`(스레드별 이력)는 **기본 ON**이므로 Top SQL digest 통계는 추가 활성화 없이 수집된다. 이 옵션은 **전역 개별 실행 추적**이 필요할 때만.

#### 활성화

```sql
UPDATE performance_schema.setup_consumers
SET ENABLED = 'YES'
WHERE NAME = 'events_statements_history_long';
```

#### 수집 가능해지는 것

- `events_statements_history_long` — 전역 최근 문장 이력 (특정 시점 개별 쿼리 추적)

**오버헤드**: 🟢 낮음 — 고정 크기 메모리 버퍼.

---

### [옵션 C] Stage 계측 — 쿼리 실행 단계별 시간 분해

#### 활성화

```sql
UPDATE performance_schema.setup_instruments
SET ENABLED = 'YES', TIMED = 'YES'
WHERE NAME LIKE 'stage/%';

UPDATE performance_schema.setup_consumers
SET ENABLED = 'YES'
WHERE NAME IN ('events_stages_current', 'events_stages_history', 'events_stages_history_long');
```

#### 수집 가능해지는 것

| 쿼리 대상 | 내용 |
|-----------|------|
| `events_stages_summary_global_by_event_name` | 쿼리가 어느 단계(정렬/임시테이블/전송)에서 시간 소비 |
| `events_stages_current` | 느린 쿼리가 지금 어느 단계인지 |

**주요 Stage**: `stage/sql/Sorting result`, `stage/sql/Creating tmp table`, `stage/sql/Copying to tmp table on disk`(위험 신호), `stage/sql/Sending data`.

**오버헤드**: 🟡 중간 — 단계 전환마다 기록.

---

### [옵션 D] Memory 계측 — 메모리 사용 주체 추적

#### 활성화

```sql
UPDATE performance_schema.setup_instruments
SET ENABLED = 'YES'
WHERE NAME LIKE 'memory/%';
```

#### 수집 가능해지는 것

| 쿼리 대상 | 내용 |
|-----------|------|
| `memory_summary_global_by_event_name` | 어떤 내부 구조가 메모리를 얼마나 쓰는지 |
| `memory_summary_by_thread_by_event_name` | 세션별 메모리 (누수 추적) |

> **참고**: Aurora MySQL v3은 CloudWatch에서 `AuroraMemoryHealthState`, OOM 회피 메트릭을 이미 제공하므로, 1계층이 있으면 메모리 **상태 감지**는 충분하다. 이 옵션은 "어떤 내부 구조가 메모리를 쓰는지" 세부 주체 추적이 필요할 때.

**오버헤드**: 🟢 낮음 — 할당/해제 시점 카운트.

---

### [옵션 E] Transaction 이력

> **참고**: `transaction` instrument와 `events_transactions_current/history` consumer는 **기본 ON**이다. 이 옵션은 `events_transactions_history_long`(전역 이력)만 추가.

#### 활성화

```sql
UPDATE performance_schema.setup_consumers
SET ENABLED = 'YES'
WHERE NAME = 'events_transactions_history_long';
```

**오버헤드**: 🟢 낮음.

---

### [옵션 F] 영구 적용 — Aurora 파라미터 그룹

런타임 `UPDATE setup_*`는 **재시작 시 초기화**된다. 영구 적용은 파라미터 그룹 사용:

```
# DB 클러스터/인스턴스 파라미터 그룹
performance_schema = 1                                              # (재시작 필요)
performance-schema-instrument = 'wait/%=ON'
performance-schema-instrument = 'stage/%=ON'
performance-schema-consumer-events-waits-current = ON
performance-schema-consumer-events-waits-history = ON
performance-schema-consumer-events-stages-current = ON
performance-schema-consumer-events-statements-history-long = ON
performance-schema-consumer-events-transactions-history-long = ON
```

> ⚠️ `performance_schema` 자체 변경은 재시작 필요. instrument/consumer 파라미터는 재시작 시 반영.

---

## 4. 권장 활성화 프로파일 (사용자 개별 판단)

| 프로파일 | 활성화 옵션 | 오버헤드 | 적합 환경 |
|----------|-------------|:--------:|-----------|
| **최소** | 기본값 유지 (digest 집계만) | 🟢 매우 낮음 | 고부하 프로덕션 / 1계층(CW DB Insights) 사용 환경 |
| **표준** | E (transaction long) | 🟢 낮음 | 일반 프로덕션 |
| **심화** | B + C (statement long + stage) | 🟡 중간 | 성능 분석 / 스테이징 |
| **전체** | A + B + C + D + E (wait 포함) | 🟠 중~높음 | 2계층 단독 환경 / 장애 정밀 분석(일시) |

> **권장 패턴**: 1계층(CloudWatch Database Insights)을 쓰는 AWS 환경은 대부분 **최소 프로파일**로 충분하다. 2계층 단독 환경이거나 Wait 누적 통계가 필요할 때만 상향. Aurora는 런타임 변경이 즉시 반영되므로 장애 분석 시 일시 상향 후 원복 가능.

---

## 5. 커스텀 메트릭 연동

옵션 활성화 후 커스텀 메트릭(`custom-metrics/mysql/`)에서 추가 수집 가능:

| 활성화 옵션 | tier | 추가 수집 쿼리 |
|-------------|------|----------------|
| A (wait) | standard | `events_waits_summary_global_by_event_name` Top 20 |
| C (stage) | standard | `events_stages_summary_global_by_event_name` |
| D (memory) | standard | `memory_summary_global_by_event_name` Top 20 |
| (기본 ON) | standard | `events_statements_summary_by_digest` (digest — 활성화 불필요) |
| (활성화 불필요) | standard | `data_lock_waits` 블로킹 체인 (consumer/instrument 불요) |

### 활성화 여부 자동 감지 (커스텀 메트릭에 포함 권장)

```sql
SELECT NAME AS consumer, (ENABLED='YES') AS enabled
FROM performance_schema.setup_consumers
WHERE NAME IN (
  'events_waits_history_long', 'events_stages_history_long',
  'events_statements_history_long', 'events_transactions_history_long'
);
```

→ Grafana에서 "어떤 옵션이 켜져 있는지" 대시보드로 확인 가능.

---

## 6. 요약

| 옵션 | 새로 얻는 것 | 오버헤드 | 1계층 있으면? |
|------|-------------|:--------:|---------------|
| A. Wait 계측 | mutex/rwlock/IO 누적 대기 | 🟡 중간 | 대부분 불필요 (DB Load가 제공) |
| B. Statement long | 개별 쿼리 실행 이력 | 🟢 낮음 | 상황별 |
| C. Stage 계측 | 실행 단계별 시간 분해 | 🟡 중간 | 유용 (1계층 미제공) |
| D. Memory 계측 | 메모리 사용 주체 | 🟢 낮음 | 세부 추적 시 |
| E. Transaction long | 트랜잭션 전역 이력 | 🟢 낮음 | 상황별 |

**핵심**:
- Performance Schema는 3단계 스위치(엔진 + instrument + consumer)를 모두 켜야 수집.
- `statements_digest`, `data_locks/data_lock_waits`는 **기본 활성/활성화 불필요** — Top SQL과 Lock 블로킹 체인은 추가 설정 없이 수집 가능.
- `events_waits_*`, `events_stages_*`는 **기본 OFF** — 활성화 시 오버헤드 발생하므로 사용자가 프로파일 선택.
- **1계층(CloudWatch Database Insights)을 쓰면** Wait/Memory 상당 부분이 이미 커버되므로, Performance Schema 심화 활성화는 **2계층 단독 환경**이나 **누적 통계가 필요한 특수 분석**에 주로 유용하다.

---

## 부록. 출처

| 사실 | 출처 |
|------|------|
| Consumer/Instrument 기본값 | dev.mysql.com/doc/refman/8.0/en/performance-schema-consumer-filtering.html (§29.4.7) |
| wait/stage consumer 기본 OFF | §29.12.4, §29.12.5 |
| data_locks/data_lock_waits 활성화 불필요 | dev.mysql.com/doc/refman/8.0/en/performance-schema-data-lock-waits-table.html (§29.12.13) |
| mysqld_exporter 기본 collector | github.com/prometheus/mysqld_exporter (scrapers map) |
| Aurora 메모리/OOM 메트릭 | docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/Aurora.AuroraMonitoring.Metrics.html |
