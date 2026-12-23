# Aurora MySQL 장애 진단 가이드 — CloudWatch Database Insights + Exporter + 커스텀 메트릭

> **작성일**: 2026-09-08
> **대상**: AI DBOps Platform (WORKSHOP + PRODUCTION)
> **검증**: 모든 메트릭 사실관계는 AWS 공식 문서 및 mysqld_exporter 소스코드, MySQL 8.0 공식 매뉴얼로 교차 검증함 (부록 C 출처 참조)
> **주의**: 본 문서는 이전 버전의 사실 오류(예: "HLL은 CloudWatch에 없다")를 공식 문서 기준으로 전면 정정한 재작성본이다.

---

## 용어 정의 — CloudWatch Database Insights

Amazon Aurora의 모니터링 기능(CloudWatch 기본 메트릭 + Performance Insights + Enhanced Monitoring)은 **CloudWatch Database Insights**라는 단일 기능으로 통합되었다. 본 문서는 이 통합 명칭을 사용하며, 세부 데이터 출처를 구분할 필요가 있을 때만 다음 하위 개념을 언급한다:

- **CloudWatch 메트릭** (`AWS/RDS` 네임스페이스): 인스턴스/클러스터/DB 활동 메트릭 (예: `CPUUtilization`, `RollbackSegmentHistoryListLength`)
- **DB Load / Wait Event / Top SQL**: 세션 활동 분석 (AAS 기준, 구 Performance Insights)
- **호스트 메트릭** (구 Enhanced Monitoring): OS 레벨 `os.cpuUtilization.*`, `os.memory.*` 등

> 참고: https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Database-Insights.html

---

## 계층 구조 개요

| 계층 | 수집 수단 | DB 접속 | 강점 |
|------|-----------|:-------:|------|
| **1계층** | CloudWatch Database Insights | ❌ 없음 | DB Load(AAS), Wait Event, Top SQL, DB 활동 메트릭(Lock/HLL/Purge 포함), 호스트 메트릭 |
| **2계층** | Prometheus mysqld_exporter | ⭕ readonly | 엔진 상태 카운터(기본 6개 collector) |
| **3계층** | 커스텀 메트릭 (ConfigMap) | ⭕ readonly | 1·2계층이 구조적으로 못 보는 특정 심층 정보 |

### 2계층(mysqld_exporter) 기본 수집 범위 — 정확한 사실

mysqld_exporter는 **기본적으로 6개 collector만** 활성화한다 (소스코드 `scrapers` map 기준):

| 기본 활성 (6개) | 수집원 |
|-----------------|--------|
| `collect.global_status` | `SHOW GLOBAL STATUS` |
| `collect.global_variables` | `SHOW GLOBAL VARIABLES` |
| `collect.slave_status` | `SHOW SLAVE STATUS` |
| `collect.info_schema.innodb_cmp` | `information_schema.innodb_cmp` |
| `collect.info_schema.innodb_cmpmem` | `information_schema.innodb_cmpmem` |
| `collect.info_schema.query_response_time` | 쿼리 응답시간 분포 |

**⚠️ 기본 비활성 (별도 설정 필요)**: `collect.info_schema.innodb_metrics`(→ HLL·log_waits·AHI), `collect.perf_schema.eventswaits`, `collect.perf_schema.eventsstatements`(→ Top SQL digest), `collect.info_schema.processlist`, `collect.info_schema.tables` 등.

→ 즉, **2계층은 기본 상태에서 `Innodb_row_lock_*`(global_status 포함)은 제공하지만, HLL/Top SQL digest 등은 collector를 추가 활성화해야** 나온다.

---

### 3계층(커스텀 메트릭) 데이터 소스 — Performance Schema만이 아니다

3계층 커스텀 메트릭은 **단일 소스가 아니라 5개의 서로 다른 MySQL 내부 소스**에서 추출한다. 특정 정보는 오직 한 소스에만 존재한다.

| 데이터 소스 | 대표 추출 정보 |
|-------------|----------------|
| **performance_schema** | Lock 블로킹 체인(`data_lock_waits`), Top SQL digest, Wait/Stage 누적 통계 |
| **information_schema** | HLL·log_waits·AHI(`innodb_metrics`), 활성 트랜잭션(`innodb_trx`), 테이블 Bloat(`tables`) |
| **SHOW ENGINE INNODB STATUS** | 세마포어 경합, **과거 데드락 전문**(LATEST DETECTED DEADLOCK) — 다른 소스로 대체 불가 |
| **sys 스키마** | 미사용/중복 인덱스(`schema_unused_indexes`) 등 가공 뷰 |
| **SHOW GLOBAL STATUS** | 전역 카운터 — 주로 2계층 exporter가 담당, 3계층은 보완만 |

> ⚠️ 흔한 오해: "커스텀 메트릭 = Performance Schema"는 부정확하다. HLL·Bloat는 information_schema, 과거 데드락 전문·세마포어 경합은 SHOW ENGINE INNODB STATUS에서 온다. 자세한 내용은 [MySQL 커스텀 메트릭 데이터 소스 종합 가이드] 참조.

---

# Part 1. 각 장애의 계층별 감지 방법

각 장애를 **1계층에서 무엇이 되는지(사실 기반) → 2계층 보완 → 정확한 분석 방법** 순으로 정리한다.

---

## 1-1. CPU 급증 (CPU Saturation)

### 1계층 (CloudWatch Database Insights)

✅ 다음을 **모두 직접 제공**한다:
- `CPUUtilization` (%) — 인스턴스 CPU 사용률
- DB Load(AAS) — Wait Event 타입 중 **CPU** 비중으로 CPU 병목 확인 (AAS > vCPU 수 시 포화)
- 호스트 메트릭: `os.cpuUtilization.{user,system,wait,idle,nice,steal}` (1초 간격, 구 Enhanced Monitoring)
- Top SQL — CPU를 많이 쓰는 쿼리 랭킹

### 2계층 (Exporter) 보완

- `mysql_global_status_threads_running` — 실행 중 스레드 수
- `mysql_global_status_queries` (rate) — 처리량 추세

### 분석 방법

- AAS > vCPU + Wait=CPU 지배 → CPU 병목 확정. Top SQL로 원인 쿼리 특정.
- `threads_running`↑ + queries rate 정상 → 비효율 쿼리가 CPU 소모. queries rate도↑ → 트래픽 증가.

**계층 요약**: CPU 장애는 **1계층만으로 감지·원인 쿼리 특정까지 충분**하다. 2계층은 보조 지표.

---

## 1-2. 스토리지 I/O 병목

### 1계층

✅ 직접 제공:
- `ReadIOPS` / `WriteIOPS`, `ReadLatency` / `WriteLatency`, `DiskQueueDepth`
- `BufferCacheHitRatio` (%) — 버퍼 캐시 적중률 (CloudWatch 메트릭)
- DB Load Wait Event: `io/table/sql/handler`, `io/aurora_redo_log_flush` 등 I/O 대기 상세
- 호스트 메트릭: `os.diskIO.auroraStorage.*`

### 2계층 보완

- `mysql_global_status_innodb_buffer_pool_reads` (rate) — 디스크 직접 읽기
- `mysql_global_status_innodb_data_reads/writes` (rate)

### 분석 방법

- `BufferCacheHitRatio` 급락 + `ReadIOPS`↑ + Wait=io/* → 버퍼 풀 부족 또는 콜드 데이터 대량 접근
- Aurora는 `BufferCacheHitRatio`를 CloudWatch에서 직접 주므로, 2계층에서 수동 계산할 필요가 없다.

**계층 요약**: **1계층만으로 충분**. (Aurora는 버퍼 적중률까지 CloudWatch 제공)

---

## 1-3. 커넥션 고갈

### 1계층

✅ 직접 제공:
- `DatabaseConnections` — 클라이언트 연결 수
- `ConnectionAttempts` — 연결 시도 수
- `AbortedClients` — 비정상 종료 연결 수
- `AuroraSlowConnectionHandleCount`, `AuroraSlowHandshakeCount` (v3) — 느린 핸드셰이크

### 2계층 보완

- `mysql_global_status_threads_connected` vs `threads_running` — 유휴 커넥션 다수 여부 판별

### 분석 방법

- `DatabaseConnections` → max_connections 근접 → 커넥션 누수/트래픽 폭증
- 2계층의 `threads_connected` 높은데 `threads_running` 낮음 → 유휴 커넥션 누수 (애플리케이션 풀 문제) — 이 구분은 2계층이 더 명확

**계층 요약**: 1계층으로 감지, 2계층으로 "유휴 vs 활성" 구분 보강.

---

## 1-4. Lock 경합 / 블로킹

### 1계층 (사실 정정)

✅ **1계층은 Lock 경합을 상당히 직접 관측한다** (이전 버전의 "감지만 가능" 서술은 부정확):
- `RowLockTime` (CloudWatch) — 행 락 획득 대기에 소비된 평균 시간
- `Deadlocks` (CloudWatch) — 초당 데드락 수
- `BlockedTransactions` (CloudWatch) — 초당 차단된 트랜잭션 수
- DB Load Wait Event: `synch/cond/innodb/row_lock_wait`, `lock/table/sql/handler` 등 — 락 대기 상세 분류
- PI 카운터: `db.Locks.Innodb_row_lock_time`(네이티브), `db.Locks.innodb_row_lock_waits`, `db.Locks.innodb_deadlocks`, `db.Locks.innodb_lock_timeouts`(비네이티브)

### 2계층 보완

- `mysql_global_status_innodb_row_lock_current_waits` — 현재 락 대기 수 (기본 제공)
- `mysql_global_status_innodb_row_lock_waits` (rate), `innodb_row_lock_time_avg`

### 1·2계층의 정확한 한계선

❌ **"어떤 트랜잭션/쿼리가 다른 것을 막는가"(blocking edge)는 1·2계층 어디에도 없다.**

**근거 (공식 문서 검증)**:
- CloudWatch/PI는 **"세션·인스턴스 단위의 집계·활동"**을 제공한다. `BlockedTransactions`는 "차단된 트랜잭션이 초당 몇 개"라는 **수치**이고, `RowLockTime`은 **시간 합계**다. 여기에 "누가 누구를 막는가"의 **관계(edge)**는 데이터 모델에 없다.
- 2계층 `innodb_row_lock_current_waits`도 **전역 스칼라 카운터**라 세션/쿼리 차원이 없다.
- 특히 blocking 주체가 **idle-in-transaction**(현재 쿼리 미실행)이면 DB Load/Top SQL/BlockedTransactions 어디에도 그 세션이 활동으로 나타나지 않는다.

### 3계층(커스텀)으로 돌파 — 이것이 커스텀의 핵심 가치

`performance_schema.data_lock_waits` + `information_schema.innodb_trx` 조인으로 **blocking 관계 그래프**를 직접 조회. (공식 확인: `data_lock_waits`는 consumer/instrument 불필요, `SELECT` 권한만 있으면 즉시 사용 가능 — MySQL 8.0/Aurora MySQL 8.0)

```sql
SELECT
  waiting_trx.trx_id            AS waiting_trx,
  waiting_trx.trx_mysql_thread_id AS waiting_thread,
  LEFT(waiting_trx.trx_query, 150) AS waiting_query,
  blocking_trx.trx_id           AS blocking_trx,
  blocking_trx.trx_mysql_thread_id AS blocking_thread,
  LEFT(COALESCE(blocking_trx.trx_query, '(idle in transaction — no active query)'), 150) AS blocking_query,
  blocking_trx.trx_state,
  TIMESTAMPDIFF(SECOND, blocking_trx.trx_started, NOW()) AS blocking_age_sec
FROM performance_schema.data_lock_waits w
JOIN information_schema.innodb_trx waiting_trx
  ON w.requesting_engine_transaction_id = waiting_trx.trx_id
JOIN information_schema.innodb_trx blocking_trx
  ON w.blocking_engine_transaction_id = blocking_trx.trx_id;
```

### 딥다이브 비교

| 확인 항목 | 1계층 (CW DB Insights) | 2계층 (Exporter 기본) | 3계층 (커스텀) |
|-----------|:----------------------:|:---------------------:|:--------------:|
| 락 경합 발생 | ✅ RowLockTime/Deadlocks/BlockedTransactions | ✅ innodb_row_lock_* | ✅ |
| 데드락 수 | ✅ Deadlocks | ✅ (global_status) | ✅ |
| 차단 트랜잭션 수 | ✅ BlockedTransactions | ⚠️ current_waits | ✅ |
| 락 대기 Wait Event 상세 | ✅ row_lock_wait 등 | ❌ | ✅ |
| **가해자 세션·쿼리 특정** | ❌ | ❌ | ✅ **data_lock_waits** |
| **가해자가 idle-in-tx일 때** | ❌ 활동에 안 나타남 | ❌ | ✅ 명시 |
| KILL 대상 확정 | ❌ | ❌ | ✅ |

**계층 요약**: Lock **경합의 규모·빈도·데드락은 1계층이 이미 잘 제공**한다. 커스텀의 유일한 고유 가치는 **blocking edge(가해자 특정)** 이다.

---

## 1-5. 복제 지연 (Replica Lag)

### 1계층

✅ 직접 제공:
- `AuroraReplicaLag` (ms), `AuroraReplicaLagMaximum` / `Minimum`
- `AuroraBinlogReplicaLag` (초, binlog 복제 시)

### 2계층 보완

- `mysql_slave_status_seconds_behind_master` (binlog 복제 시)

**계층 요약**: **1계층만으로 충분**.

---

## 1-6. 메모리 부족 / OOM

### 1계층

✅ 직접 제공:
- `FreeableMemory` — 가용 메모리
- 호스트 메트릭: `os.memory.{free,cached,buffers}`, `os.swap.*`
- `AuroraMemoryHealthState` (v3.06.1+): 0=정상/5=중간압박/10=심각 — **메모리 건강 상태 직접 제공**
- `AuroraMemoryNumDeclinedSqlTotal`, `AuroraMemoryNumKillConnTotal`, `AuroraMemoryNumKillQueryTotal` (v3.06.1+) — OOM 회피 활동
- `AuroraNumOomRecoveryTriggered/Successful`, `AuroraMillisecondsSpentInOomRecovery` (v3.08+)

### 2계층 보완

- `mysql_global_status_innodb_buffer_pool_pages_free`
- `mysql_global_status_created_tmp_disk_tables` (rate) — 디스크 임시테이블

**계층 요약**: Aurora MySQL v3은 **메모리 건강·OOM을 1계층에서 매우 상세히 제공**한다. 디스크 임시테이블 빈도는 2계층이 보강.

---

## 1-7. 슬로우 쿼리 / 비효율 쿼리

### 1계층

✅ 직접 제공:
- Top SQL — DB Load 기여도 랭킹, calls/latency/rows
- `SelectThroughput`, `DMLThroughput`, `DDLThroughput`, 각 `*Latency`
- slowquery 로그 (CloudWatch Logs)

### 2계층 보완

- `mysql_global_status_slow_queries` (rate)
- `mysql_global_status_select_scan`, `select_full_join`, `handler_read_rnd_next` (rate) — 풀스캔/조인 지표 (global_status, 기본 제공)

### 1계층의 한계선 + 커스텀 보완

⚠️ Top SQL은 "부하 1위 쿼리"는 주지만, **examine_ratio(스캔/반환 비율), no_index_used, tmp_disk_tables 같은 digest 세부 지표**는 화면에 없다. 이는 `events_statements_summary_by_digest`에 있으며 **MySQL에서는 기본 수집되지만**(statements_digest consumer ON), CloudWatch Top SQL UI가 이 컬럼들을 노출하지 않고, 2계층 exporter도 기본 미수집(`collect.perf_schema.eventsstatements` 비활성)이다.

```sql
-- 커스텀(deep tier): digest 세부 비효율 지표
SELECT
  DIGEST AS sql_digest, SCHEMA_NAME,
  COUNT_STAR AS exec_count,
  SUM_TIMER_WAIT/1e12 AS total_sec,
  ROUND(SUM_ROWS_EXAMINED / NULLIF(SUM_ROWS_SENT,0), 1) AS examine_ratio,
  SUM_NO_INDEX_USED AS no_index_used,
  SUM_SELECT_FULL_JOIN AS full_joins,
  SUM_CREATED_TMP_DISK_TABLES AS tmp_disk_tables
FROM performance_schema.events_statements_summary_by_digest
WHERE SCHEMA_NAME IS NOT NULL
ORDER BY SUM_TIMER_WAIT DESC LIMIT 20;
```

**계층 요약**: 부하 1위 쿼리 식별은 1계층으로 충분. **"왜 비효율인지" digest 세부 지표**는 커스텀으로 보완 (또는 2계층 eventsstatements collector 활성화).

---

## 1-8. InnoDB History List Length (HLL) / Purge 지연 — (사실 전면 정정)

> ⚠️ **이전 버전 오류 정정**: "HLL은 CloudWatch에 없다"는 서술은 **명백한 오류**였다. 아래가 정확한 사실이다.

### 1계층 (CloudWatch Database Insights) — HLL·Purge를 직접 제공

✅ Aurora MySQL은 다음을 **CloudWatch 메트릭으로 직접 제공**한다 (`AWS/RDS` 네임스페이스):

| CloudWatch 메트릭 | 설명 | 버전 |
|-------------------|------|------|
| `RollbackSegmentHistoryListLength` | **HLL 값 그 자체** | 전 버전 |
| `PurgeBoundary` | purge 허용 트랜잭션 번호. 장시간 미진행 시 롱 TX가 purge 차단 징후 | v2≥2.11 / v3≥3.08 |
| `PurgeFinishedPoint` | purge 진행 지점 (진행 속도) | v2≥2.11 / v3≥3.08 |
| `TruncateFinishedPoint` | undo truncation 진행 지점 | v2≥2.11 / v3≥3.08 |
| `TransactionAgeMaximum` | 가장 오래된 활성 트랜잭션 age | v3≥3.08 |
| `ActiveTransactions` | 초당 활성 트랜잭션 수 | v3.08+ 기본, 이전은 innodb_monitor_enable 필요 |

✅ PI 카운터로도 `db.Transactions.trx_rseg_history_len`(비네이티브) 제공.
✅ Aurora MySQL **Proactive Insights**가 HLL 급증을 자동 감지하고 원인(롱 트랜잭션)과 조치를 안내.

### 2계층 (Exporter) — 기본 미제공

❌ HLL(`trx_rseg_history_len`)은 `information_schema.innodb_metrics`에 있으며, 이 collector(`collect.info_schema.innodb_metrics`)는 **기본 비활성**이다. 2계층만 쓰는 환경에서는 별도 활성화 또는 커스텀 필요.

### 1계층의 한계선 + 3계층 보완

⚠️ 1계층은 HLL 수치·추세·purge 정체·가장 오래된 TX age까지 **모두 제공**하지만, **그 롱 트랜잭션의 정확한 thread_id / 쿼리 텍스트**(KILL 대상 확정)는 메트릭(스칼라)으로 표현되지 않는다. AWS 공식 문서도 조치 단계에서 `information_schema.innodb_trx` 조회를 안내한다.

```sql
-- 커스텀: HLL 급증 원인 트랜잭션 특정 (AWS 공식 문서 권장 쿼리 기반)
SELECT
  a.trx_id, a.trx_state, a.trx_started,
  TIMESTAMPDIFF(SECOND, a.trx_started, NOW()) AS seconds_open,
  a.trx_rows_modified, b.USER, b.host, b.db, b.command, b.state,
  LEFT(COALESCE(a.trx_query, '(idle in transaction)'), 150) AS query
FROM information_schema.innodb_trx a
JOIN information_schema.processlist b ON a.trx_mysql_thread_id = b.id
WHERE TIMESTAMPDIFF(SECOND, a.trx_started, NOW()) > 10
ORDER BY a.trx_started;
```

### 딥다이브 비교

| 확인 항목 | 1계층 (CW DB Insights) | 2계층 (Exporter 기본) | 3계층 (커스텀) |
|-----------|:----------------------:|:---------------------:|:--------------:|
| HLL 수치·추세 | ✅ RollbackSegmentHistoryListLength | ❌ 기본 미수집 | ✅ |
| Purge 정체 | ✅ PurgeBoundary/FinishedPoint | ❌ | △ |
| 가장 오래된 TX age | ✅ TransactionAgeMaximum(v3.08+) | ❌ | ✅ |
| 이상 자동 감지 | ✅ Proactive Insights | ❌ | ❌ |
| **원인 TX thread_id/쿼리** | ❌ (조회 안내만) | ❌ | ✅ KILL 대상 확정 |

**계층 요약**: HLL·Purge **감지·추세·자동 알림은 1계층이 이미 매우 잘 제공**한다. 커스텀은 "감지"가 아니라 **KILL 대상 트랜잭션 확정** 보조, 그리고 **2계층 단독 환경 보완** 역할이다.

---

# Part 2. 계층별 역할 종합

이전 버전은 "커스텀만이 HLL/Lock을 감지한다"고 과장했으나, **공식 문서 검증 결과 1계층(CloudWatch Database Insights)이 대부분을 이미 제공**한다. 커스텀 메트릭의 정직한 가치는 다음 3가지로 한정된다:

| 커스텀의 진짜 고유 가치 | 이유 | 해당 |
|-------------------------|------|------|
| **① Lock 블로킹 edge (가해자 특정)** | 관계 정보는 CloudWatch/PI/기본 exporter 어디에도 없음 (`data_lock_waits`만 보유) | 1-4 |
| **② 특정 세션/쿼리 확정** | 1계층은 수치·추세·자동알림까지, 커스텀은 KILL 대상 thread_id 확정 | 1-8 HLL, 1-4 Lock |
| **③ 2계층 단독 환경 보완** | Exporter 기본 6개 collector로는 HLL/digest 미수집 → 커스텀으로 채움 | 1-7, 1-8 |

**핵심 통찰**:
- CloudWatch Database Insights(1계층)는 리소스·Lock·HLL·Purge·복제·메모리·Top SQL을 **매우 폭넓게** 제공한다.
- 커스텀 메트릭은 "1계층이 못 보는 것"이 아니라, **주로 "관계(blocking edge)"와 "조치 대상 세션 확정"** 이라는 좁고 명확한 영역을 담당한다.
- 커스텀을 "만능 신규 감지 수단"으로 포장하는 것은 부정확하다. 정확한 포지셔닝은 **"1계층의 감지를 조치 가능 수준으로 정밀화하는 보조 계층"**이다.

---

# 부록 A. 장애 재현 스크립트 (결정론적 재현만)

> **누가 어디서 실행해도 항상 동일하게 재현되는** 케이스만 제공한다. Adaptive Hash Index 효율, 실행계획 변화처럼 워크로드/시점/통계에 의존하여 재현이 보장되지 않는 케이스는 제외한다.
> ⚠️ 반드시 **테스트/워크샵 전용 DB**에서만 실행. 프로덕션 금지.

## A-0. 공통 스키마 및 더미 데이터

```sql
CREATE DATABASE IF NOT EXISTS faultlab;
USE faultlab;

CREATE TABLE IF NOT EXISTS orders (
  id            BIGINT PRIMARY KEY AUTO_INCREMENT,
  customer_id   BIGINT NOT NULL,
  status        VARCHAR(20) NOT NULL,
  amount        DECIMAL(12,2) NOT NULL,
  region        VARCHAR(50) NOT NULL,
  note          VARCHAR(255),
  created_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS customers (
  id            BIGINT PRIMARY KEY AUTO_INCREMENT,
  name          VARCHAR(100) NOT NULL,
  email         VARCHAR(150) NOT NULL,
  grade         VARCHAR(20) NOT NULL,
  signup_at     DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB;

-- 더미 데이터 (재귀 CTE, MySQL 8.0+)
SET SESSION cte_max_recursion_depth = 1000000;

INSERT INTO customers (name, email, grade)
WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM seq WHERE n < 100000)
SELECT CONCAT('customer_', n), CONCAT('user', n, '@example.com'),
       ELT(1 + (n % 3), 'BRONZE', 'SILVER', 'GOLD') FROM seq;

INSERT INTO orders (customer_id, status, amount, region, note)
WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM seq WHERE n < 1000000)
SELECT 1 + FLOOR(RAND(n) * 100000),
       ELT(1 + (n % 4), 'PENDING', 'PAID', 'SHIPPED', 'CANCELLED'),
       ROUND(RAND(n) * 1000, 2),
       ELT(1 + (n % 5), 'us-east', 'us-west', 'eu', 'apac', 'sa'),
       REPEAT('x', 100)
FROM seq;
```

## A-1. Lock 블로킹 체인 (100% 결정론적)

```sql
-- 세션 1 (blocking 주체) — COMMIT 하지 않음
USE faultlab;
START TRANSACTION;
UPDATE orders SET status = 'PROCESSING' WHERE id = 100;
-- idle in transaction 상태로 유지 → id=100 행에 배타적 락 점유

-- 세션 2, 3, 4 ... (피해자) — 다른 커넥션
USE faultlab;
UPDATE orders SET status = 'SHIPPED' WHERE id = 100;  -- 무한 대기
```

**감지**: 1계층 `BlockedTransactions`↑, DB Load Wait=row_lock_wait. 단 세션1(idle)은 활동에 안 보임 → 부록 1-4 커스텀 쿼리로 blocking_thread 특정. **정리**: 세션1 `COMMIT/ROLLBACK` 또는 `KILL`.

## A-2. History List Length 폭증 (100% 결정론적)

```sql
-- 세션 1 (HLL 폭증 유발) — read view 고정, 미커밋
USE faultlab;
SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ;
START TRANSACTION;
SELECT COUNT(*) FROM orders;  -- 스냅샷 고정
-- COMMIT 하지 않음

-- 세션 2 (undo 대량 생성) — 다른 커넥션
USE faultlab;
UPDATE orders SET amount = amount + 1 WHERE id BETWEEN 1 AND 100000;
UPDATE orders SET amount = amount - 1 WHERE id BETWEEN 1 AND 100000;
UPDATE orders SET amount = amount + 1 WHERE id BETWEEN 1 AND 100000;
```

**감지**: 1계층 `RollbackSegmentHistoryListLength` 급증 + `PurgeBoundary` 정체 + Proactive Insights 알림. 원인 TX는 부록 1-8 커스텀 쿼리로 특정. **정리**: 세션1 `COMMIT`.

## A-3. 슬로우 쿼리 / 풀 테이블 스캔 (100% 결정론적)

```sql
USE faultlab;
-- note 컬럼 인덱스 없음 → 항상 풀스캔
SELECT COUNT(*) FROM orders WHERE note LIKE '%specific_pattern%';
-- amount 인덱스 없음 → 풀스캔 + 정렬
SELECT region, COUNT(*), AVG(amount) FROM orders
WHERE amount > 500 GROUP BY region ORDER BY COUNT(*) DESC;
```

**감지**: 2계층 `handler_read_rnd_next`↑, `select_scan`↑ (기본 제공). 1계층 Top SQL 상위. digest 세부는 부록 1-7 커스텀. **정리**: 인덱스 추가.

## A-4. 디스크 임시 테이블 (100% 결정론적)

```sql
USE faultlab;
SELECT CONCAT(region, '-', status) AS grp, COUNT(*) AS cnt,
       GROUP_CONCAT(id ORDER BY id SEPARATOR ',') AS id_list
FROM orders GROUP BY CONCAT(region, '-', status) ORDER BY cnt DESC;
```

**감지**: 2계층 `created_tmp_disk_tables` (rate)↑. **정리**: 쿼리 최적화 또는 (사용자 판단) tmp_table_size 조정.

## A-5. 커넥션 고갈 (100% 결정론적)

```bash
for i in $(seq 1 100); do
  MYSQL_PWD="$MYSQL_PASSWORD" dbops-mysql -h <endpoint> -u <user> faultlab -e "SELECT SLEEP(300);" &
done
```

**감지**: 1계층 `DatabaseConnections` max 근접. 2계층 `threads_connected`↑, `threads_running` 낮음(유휴). **정리**: `KILL` 또는 스크립트 종료.

## A-6. 미사용 인덱스 (100% 결정론적)

```sql
USE faultlab;
CREATE INDEX idx_orders_note ON orders(note(50));  -- 이 인덱스를 쓰지 않는 쿼리만 실행
SELECT COUNT(*) FROM orders WHERE status = 'PAID';
```

**감지**: 커스텀 `sys.schema_unused_indexes`에 `idx_orders_note` 표시. **정리**: `DROP INDEX` (검토 후).

## 재현 요약

| 시나리오 | 결정론적 | 주 감지 계층 |
|----------|:--------:|--------------|
| A-1 Lock 블로킹 체인 | ✅ | 1계층 감지 + 커스텀 가해자 특정 |
| A-2 HLL 폭증 | ✅ | 1계층(RollbackSegmentHistoryListLength+Proactive) + 커스텀 TX 특정 |
| A-3 슬로우/풀스캔 | ✅ | 1·2계층 + 커스텀 digest |
| A-4 디스크 임시테이블 | ✅ | 2계층 |
| A-5 커넥션 고갈 | ✅ | 1·2계층 |
| A-6 미사용 인덱스 | ✅ | 커스텀 |
| ~~AHI 효율~~ | ❌ 제외 | 워크로드 의존 (비결정적) |
| ~~실행계획 변화~~ | ❌ 제외 | 옵티마이저 통계 의존 |

---

# 부록 B. 1계층 CloudWatch Database Insights 주요 메트릭 (Aurora MySQL, 검증됨)

| 범주 | 메트릭 | 비고 |
|------|--------|------|
| CPU | `CPUUtilization`, `os.cpuUtilization.*` | 호스트 1초 |
| 메모리 | `FreeableMemory`, `AuroraMemoryHealthState`(v3.06.1+), `os.memory.*`, `os.swap.*` | |
| I/O | `ReadIOPS`,`WriteIOPS`,`ReadLatency`,`WriteLatency`,`DiskQueueDepth`,`BufferCacheHitRatio` | |
| 연결 | `DatabaseConnections`,`ConnectionAttempts`,`AbortedClients`,`AuroraSlowHandshakeCount`(v3) | |
| Lock | `RowLockTime`,`Deadlocks`,`BlockedTransactions` | + PI db.Locks.* |
| HLL/Purge | `RollbackSegmentHistoryListLength`,`PurgeBoundary`,`PurgeFinishedPoint`,`TruncateFinishedPoint`,`TransactionAgeMaximum` | Purge*는 v2≥2.11/v3≥3.08 |
| 트랜잭션 | `ActiveTransactions`,`CommitThroughput`,`CommitLatency`,`Deadlocks` | |
| 복제 | `AuroraReplicaLag`,`AuroraReplicaLagMaximum/Minimum`,`AuroraBinlogReplicaLag` | |
| 처리량 | `SelectThroughput`,`DMLThroughput`,`DDLThroughput` + 각 `*Latency` | |
| DB Load | AAS + Wait Event ~39종 (`synch/*`,`io/*`,`lock/*`) | 세션 활동 |
| Top SQL | 쿼리별 부하/calls/latency/rows | |

---

# 부록 C. 출처 및 검증

| 사실 | 출처 |
|------|------|
| Aurora MySQL CloudWatch 메트릭 (HLL/Lock/Purge 포함) | docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/Aurora.AuroraMonitoring.Metrics.html |
| HLL / Proactive Insights | .../proactive-insights.history-list.html |
| Wait Event 목록 | .../AuroraMySQL.Reference.Waitevents.html |
| PI 카운터 (db.Locks.*, db.Transactions.trx_rseg_history_len 등) | .../USER_PerfInsights_Counters.html |
| CloudWatch Database Insights 통합 | docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Database-Insights.html |
| mysqld_exporter 기본 6개 collector (innodb_metrics/perf_schema 비활성) | github.com/prometheus/mysqld_exporter (scrapers map) |
| Performance Schema 기본 consumer (waits/stages OFF, statements_digest ON) | dev.mysql.com/doc/refman/8.0/en/performance-schema-consumer-filtering.html |
| data_lock_waits (consumer/instrument 불필요) | dev.mysql.com/doc/refman/8.0/en/performance-schema-data-lock-waits-table.html |

> 본 문서의 계층별 감지 가능/불가 판정은 위 출처로 교차 검증되었다. 이전 버전의 "HLL은 CloudWatch에 없다" 등의 오류는 전면 정정되었다.
