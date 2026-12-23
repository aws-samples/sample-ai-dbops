# MySQL 커스텀 메트릭 데이터 소스 종합 가이드 (3계층)

> **작성일**: 2026-09-08
> **목적**: 3계층(커스텀 메트릭)이 **Performance Schema만이 아니라** 여러 MySQL 내부 소스에서 데이터를 추출함을 명확히 하고, 각 소스가 무엇을 제공하는지 정리
> **검증**: MySQL 8.0 공식 매뉴얼 + mysqld_exporter 소스코드 교차 검증 (부록 출처 참조)

---

## 0. 핵심 — 3계층은 단일 소스가 아니다

3계층 커스텀 메트릭은 흔히 "Performance Schema 기반"으로 오해되지만, 실제로는 **5개 이상의 서로 다른 내부 소스**에서 추출한다. 각 소스는 담는 정보가 다르며, 특정 정보는 오직 한 소스에만 존재한다.

| # | 데이터 소스 | 대표 추출 정보 | 다른 소스로 대체 가능? |
|---|-------------|----------------|:----------------------:|
| 1 | **performance_schema** | Wait Event 누적 통계, Statement digest, Lock 블로킹 체인 | ❌ 고유 |
| 2 | **information_schema** | InnoDB 메트릭(HLL/log_waits/AHI), 활성 트랜잭션, 테이블/인덱스 메타 | ❌ 고유 |
| 3 | **SHOW ENGINE INNODB STATUS** | 세마포어 대기 상세, 최근 데드락 전문, 버퍼풀 내부 상태 | ❌ 고유 (일부만 info_schema 중복) |
| 4 | **sys 스키마** | 미사용 인덱스, 사람이 읽기 쉬운 요약 뷰 | ⚠️ information_schema/performance_schema 위의 뷰 |
| 5 | **SHOW GLOBAL STATUS** | 전역 상태 카운터 | ✅ 2계층 exporter가 기본 수집 |

> 즉, "커스텀 메트릭 = Performance Schema"는 부정확하다. Performance Schema는 5개 소스 중 하나일 뿐이다.

---

## 1. performance_schema

### 제공하는 고유 정보

| 대상 테이블 | 추출 정보 | 활성화 필요? |
|-------------|-----------|:------------:|
| `events_statements_summary_by_digest` | Top SQL digest 통계 (examine_ratio, no_index_used, tmp_disk_tables 등) | ✅ 기본 ON (statements_digest) |
| `data_lock_waits` + `data_locks` | **Lock 블로킹 체인** (가해자↔피해자 관계) | ✅ 활성화 불필요 (SELECT 권한만) |
| `events_waits_summary_global_by_event_name` | Wait Event **누적 시간 통계** | ⚠️ events_waits consumer 활성화 필요 (기본 OFF) |
| `events_stages_summary_global_by_event_name` | 실행 단계별 시간 분해 | ⚠️ events_stages consumer 활성화 필요 (기본 OFF) |
| `memory_summary_global_by_event_name` | 메모리 사용 주체 | ⚠️ memory instrument 활성화 필요 |
| `threads` | 세션별 실시간 상태 | ✅ 기본 ON |

### 핵심 포인트

- **Lock 블로킹 체인(`data_lock_waits`)은 performance_schema의 가장 고유한 가치** — CloudWatch/exporter 어디에도 관계 정보 없음. 활성화 불필요.
- Wait/Stage 누적 통계는 consumer 활성화가 필요(기본 OFF) → [Performance Schema 심화 활성화 가이드] 참조.

---

## 2. information_schema

### 제공하는 고유 정보

| 대상 | 추출 정보 | 비고 |
|------|-----------|------|
| `information_schema.innodb_metrics` | **HLL**(`trx_rseg_history_len`), **log_waits**, **AHI 카운터**(adaptive_hash_searches) | 2계층 exporter는 기본 미수집 (innodb_metrics collector 비활성) |
| `information_schema.innodb_trx` | 활성 트랜잭션 상세 (trx_id, 시작시각, 쿼리, rows_modified) | HLL/Lock 원인 TX 특정에 필수 |
| `information_schema.tables` | 테이블별 data_length, index_length, data_free (단편화) | Bloat 추정 |
| `information_schema.processlist` | 세션 목록 (커넥션 상태) | 2계층 processlist collector 비활성 |
| `information_schema.innodb_buffer_page` | 버퍼풀 페이지 분포 | ⚠️ 부하 큼 — deep tier only |

### 핵심 포인트

- **HLL·log_waits·AHI는 `information_schema.innodb_metrics`에서 추출**한다. performance_schema가 아니다.
  - ⚠️ `innodb_metrics`의 일부 카운터는 `innodb_monitor_enable` 설정으로 활성화해야 값이 갱신됨 (예: adaptive_hash 계열). HLL(`trx_rseg_history_len`)은 기본 제공.
- **활성 트랜잭션(`innodb_trx`)은 Lock/HLL 원인 트랜잭션의 thread_id·쿼리 특정에 필수** — CloudWatch가 HLL 수치를 줘도, KILL 대상 확정은 이 소스가 필요.

---

## 3. SHOW ENGINE INNODB STATUS

### 제공하는 고유 정보 (다른 소스로 대체 불가)

| 섹션 | 추출 정보 |
|------|-----------|
| **SEMAPHORES** | mutex/rwlock 대기 상세, 세마포어 경합 (spin rounds, OS waits) |
| **LATEST DETECTED DEADLOCK** | 최근 데드락 **전문** (양쪽 트랜잭션의 SQL, 락 정보) |
| **LATEST FOREIGN KEY ERROR** | 최근 FK 오류 상세 |
| **BUFFER POOL AND MEMORY** | 버퍼풀 hit rate, read-ahead, 페이지 상태 (일부는 info_schema에도) |
| **TRANSACTIONS** | 활성 트랜잭션 요약 (info_schema.innodb_trx와 중복) |
| **LOG** | LSN, checkpoint, flush 상태 |

### 핵심 포인트

- **SEMAPHORES 섹션과 최근 데드락 전문은 오직 이 소스에만 존재**한다.
  - `Deadlocks` (CloudWatch)는 데드락 **횟수**만, 커스텀 `data_lock_waits`는 **현재** 블로킹만 본다. **과거 데드락의 상세 원인(SQL 포함)**은 `SHOW ENGINE INNODB STATUS`의 LATEST DETECTED DEADLOCK만 제공.
- ⚠️ 파싱 필요: 이 명령은 **텍스트 블록**을 반환하므로, exporter의 `collect.engine_innodb_status` collector(기본 비활성) 또는 커스텀 파서로 처리.
- ⚠️ 최근 데드락은 **가장 마지막 1건만** 보관 (누적 아님).

---

## 4. sys 스키마

### 제공하는 정보 (performance_schema/information_schema 위의 뷰)

| 뷰 | 추출 정보 |
|-----|-----------|
| `sys.schema_unused_indexes` | 미사용 인덱스 |
| `sys.schema_redundant_indexes` | 중복 인덱스 |
| `sys.schema_table_statistics` | 테이블별 I/O 요약 |
| `sys.statements_with_full_table_scans` | 풀스캔 쿼리 |
| `sys.innodb_lock_waits` | Lock 대기 요약 (data_lock_waits의 읽기 쉬운 뷰) |
| `sys.memory_global_by_current_bytes` | 메모리 사용 요약 |

### 핵심 포인트

- sys 스키마는 **새 데이터 소스가 아니라** performance_schema/information_schema를 사람이 읽기 쉽게 가공한 뷰다.
- 단, `sys.schema_unused_indexes` 등은 커스텀 쿼리를 크게 단순화하므로 실용적.
- ⚠️ 일부 sys 뷰는 하위 performance_schema consumer가 활성화되어야 데이터가 참.

---

## 5. SHOW GLOBAL STATUS (참고 — 주로 2계층)

- `Innodb_row_lock_*`, `Threads_*`, `Handler_*`, `Created_tmp_disk_tables`, `Slow_queries` 등 전역 카운터.
- **2계층 mysqld_exporter가 `collect.global_status`로 기본 수집**하므로, 3계층에서 중복 수집할 필요 없음.
- 커스텀에서는 global_status에 없는 세밀한 값(예: innodb_metrics의 세부 카운터)만 보완.

---

## 6. 장애별 데이터 소스 매핑

각 장애 진단에 어느 소스가 쓰이는지:

| 장애 | 1계층 (CW DB Insights) | 3계층 소스 |
|------|------------------------|-----------|
| Lock 블로킹 체인 | RowLockTime/Deadlocks/BlockedTransactions | **performance_schema.data_lock_waits** + information_schema.innodb_trx |
| 과거 데드락 상세 | Deadlocks (횟수만) | **SHOW ENGINE INNODB STATUS** (LATEST DEADLOCK) |
| HLL / Purge | RollbackSegmentHistoryListLength 등 | **information_schema.innodb_metrics** + innodb_trx (원인 TX) |
| Top SQL 정밀 | Top SQL (요약) | **performance_schema.events_statements_summary_by_digest** |
| 세마포어/mutex 경합 | DB Load Wait Event | **SHOW ENGINE INNODB STATUS** (SEMAPHORES) + perf_schema events_waits |
| 미사용/중복 인덱스 | — | **sys.schema_unused_indexes / schema_redundant_indexes** |
| 테이블 Bloat | — | **information_schema.tables** (data_free) |
| Wait Event 누적 통계 | DB Load (실시간 세션) | **performance_schema.events_waits_summary_*** (consumer 활성화 필요) |

---

## 7. 요약

- 3계층 커스텀 메트릭은 **5개 소스**에서 추출: performance_schema, information_schema, SHOW ENGINE INNODB STATUS, sys 스키마, (보조) SHOW GLOBAL STATUS.
- 소스별 고유 가치:
  - **performance_schema**: Lock 블로킹 체인(data_lock_waits), Top SQL digest, Wait/Stage 통계
  - **information_schema**: HLL·log_waits·AHI(innodb_metrics), 활성 트랜잭션(innodb_trx), 테이블 Bloat
  - **SHOW ENGINE INNODB STATUS**: 세마포어 경합, 과거 데드락 전문 (다른 소스로 불가)
  - **sys**: 미사용 인덱스 등 가공 뷰
- "커스텀 메트릭 = Performance Schema"는 부정확. Performance Schema는 다섯 중 하나이며, HLL·Bloat·데드락 전문·세마포어 경합 등은 **다른 소스**에서 온다.

---

## 부록. 출처

| 사실 | 출처 |
|------|------|
| performance_schema 테이블/기본값 | dev.mysql.com/doc/refman/8.0/en/performance-schema.html |
| data_lock_waits 활성화 불필요 | dev.mysql.com/doc/refman/8.0/en/performance-schema-data-lock-waits-table.html |
| information_schema.innodb_metrics | dev.mysql.com/doc/refman/8.0/en/information-schema-innodb-metrics-table.html |
| information_schema.innodb_trx | dev.mysql.com/doc/refman/8.0/en/information-schema-innodb-trx-table.html |
| SHOW ENGINE INNODB STATUS | dev.mysql.com/doc/refman/8.0/en/show-engine.html |
| sys 스키마 | dev.mysql.com/doc/refman/8.0/en/sys-schema.html |
| mysqld_exporter 기본 collector | github.com/prometheus/mysqld_exporter (scrapers map) |
