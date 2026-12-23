# MySQL 커스텀메트릭 보완형/공백형 확장 분석 (작업 A/B/C)

## 현재 수집기 적용 상태

**현재 기준: PRODUCTION `04e1021` / WORKSHOP `edca4dd` (2026-10-15).** 코드·파일의 정적 대조이며 실제 DB·Exporter 실행, AWS/Kubernetes 배포, 부하·비용 측정 완료를 뜻하지 않는다.

이 문서는 기존 확장 분석과 현재 구현 경계를 함께 제공한다. 아래의 격리 클론 경로·행 번호·테스트 로그는 **2026-10-14 분석 당시 근거**이며 현재 저장소에서 다시 실행한 결과가 아니다. 최신 기능 설명은 [문서 목차](db-monitoring-document-index_ko.md), 최종 코드 변경 범위는 [COLLECTOR_SYNC_NOTES](../custom-metrics/COLLECTOR_SYNC_NOTES_ko.md)를 따른다.

### MySQL: 최종 collector 교정

- `mysql/standard.yaml`의 `mysql_std_buffer_pool_list_detail`은 `pool_id` 라벨과 pool_size/free/database/old/modified/pending 컬럼을 정의하며 `mysql/sql-exporter/standard.yaml`로 모두 변환된다. 페이지 수를 바이트로 해석하지 않는다.
- `mysql_std_full_table_scan_queries`는 `sys.x$statements_with_full_table_scans`에서 상위 20개 digest를 수집한다. 라벨은 `sql_digest`, `schema_name`이며 SQL 원문은 라벨로 내보내지 않는다. `mysql_std_full_table_scan_queries_exec_count`처럼 값 컬럼별 이름을 사용한다.
- 공식 mysqld_exporter는 임의 커스텀 SQL을 읽지 않는다. 원본을 `scripts/convert-mysql-collectors.py`로 sql_exporter 형식으로 변환한다. 새 `mysql/sql-exporter/nonaws.yaml`은 생성되지만 기본 realtime/standard/deep 배포에는 자동 연결되지 않는다.
- nonaws는 계측 연결 제외, 빈 Processlist state의 CPU 단정 제거, `END_EVENT_ID IS NULL` 진행 중 wait 필터, Performance Schema 숫자 메모리 바이트를 사용하도록 교정했다.
- **범위 한정**: 기존 realtime의 CPU 추정·계측 연결 포함, standard의 `conn_id` 라벨은 남는다. 아래 D1 등의 기존 제약을 최종 변경으로 전부 해소했다고 읽지 않는다.
- `mysql/optional-session-diagnostics.sql`은 세션 wait/SQL/메모리·GTID 수동 조회 자료다. GTID 스냅샷 자체는 복제 일치 판정이 아니다.

[최신 MySQL 3계층 설명](engine-monitoring-3tier-narrative-mysql_ko.md) · [self-managed 적용](../custom-metrics/README-nonaws-custom-metrics.md)

---

작성: 2026-10-14 / 작성자: Collector-AI-wiring-audit (서브에이전트)
작업 공간: 격리 클론 `advanced-review/workshop`, `advanced-review/production` (양쪽 동일 반영)
최초 분석 당시 실제 깃 소스는 읽기 참조만 했다. 최종 반영 상태는 위 현재 수집기 적용 상태를 따른다.

## 0. 정직 고지 (먼저 읽을 것)

- 본 문서의 모든 검증은 **정적 분석 + 격리 클론 오프라인 테스트**뿐이다. 실제 RDS/Aurora MySQL 인스턴스,
  실제 Prometheus/sql_exporter 런타임, 실제 쿼리 반환 컬럼에 대한 실행 검증은 **하지 않았다**.
  "실환경 검증 완료"에 해당하는 주장은 이 문서에 없다.
- MySQL 8.0 performance_schema 테이블의 **실제 반환 컬럼 집합은 미검증**이다.
  `dev.mysql.com`이 403을 반환하여 공식 레퍼런스 직접 열람이 불가했고,
  `events_statements_summary_by_user_by_event_name`의 컬럼 목록은 MariaDB KB 문서를 근거로 사용했다.
  → MySQL 8.0에서 컬럼명이 다르거나 일부 컬럼이 없을 가능성이 남아 있다. 배포 전 실 DB 1회 스모크 조회 필요.
- `thread_pool` 계열은 **RDS/Aurora MySQL에서의 가용성 자체가 미확인**이라 구현하지 않았다(추측 구현 금지).
- CloudWatch Database Insights Advanced 콘솔 기능이 전부 API로 수집 가능하다고 가정하지 않았다.
  네이티브 커버리지 판정 근거는 로컬 공식 메트릭 문서 사본(`research/aws-aurora-metrics.txt`,
  `aws-rds-metrics.txt`)의 네임스페이스 메트릭 목록이다.
- **비용 때문에 안 켠 것은 "커스텀만의 가치"가 아니다.** 아래에서 그런 항목은 모두
  `policy-choice` 라벨로 분리했고, 커스텀 SQL 구현 대상에서 제외했다.

## 1. 분류 기준 (고정)

"중복"은 이름 매칭이 아니라 다음 5개가 **전부** 일치할 때만 판정한다.

| 축 | 의미 |
|---|---|
| target | 무엇을 재는가 (인스턴스 / 객체 / 세션 / 사용자) |
| definition | 수치의 정의 (누적 카운터 / 현재 스냅샷 / 분포) |
| unit | 단위 (건수 / 초 / 바이트) |
| time-semantics | 시점 의미 (since-startup 누적 vs 현재 순간 vs 구간 델타) |
| statistical-scope | 통계 범위 (전역 합계 vs 객체별 vs 상위 N) |

라벨 3종:

- **보완형** — CW 네이티브 또는 exporter가 수집은 하지만 해석/귀속/범위가 불완전.
  신규 쿼리는 같은 수치를 다시 만들지 않고, 그 수치가 가리키는 "누구/무엇"을 좁힌다.
- **공백형** — CW 네이티브, 베이스 exporter, 기존 custom-metrics 어디에도 전혀 없는 진짜 공백.
- **policy-choice** — 기술적으로 이미 제공되지만 비용/설정 선택으로 꺼둔 것.
  커스텀 SQL로 대체하지 않고 **"켜라"는 권고**로만 처리한다.

## 2. 사전 확인한 실제 소스 (추측 아님)

### 2.1 기존 custom-metrics MySQL SSOT (격리 클론 기준, 양 클론 동일)

`custom-metrics/mysql/realtime.yaml`

| 라인 | 쿼리 키 |
|---|---|
| 23 | `mysql_rt_active_sessions_total` |
| 41 | `mysql_rt_active_sessions_by_state` |
| 73 | `mysql_rt_global_counters` |
| 143 | `mysql_rt_innodb_lock_waits` (대기 건수/최대/평균 대기초, 전역 집계) |
| 168 | `mysql_rt_innodb_trx_status` |
| 193 | `mysql_rt_wait_events_by_category` (이벤트명 2레벨 프리픽스까지만) |
| 221 | `mysql_rt_innodb_redo_log` |
| 257 | `mysql_rt_innodb_mutex_contention` (`innodb_rwlock_*` 카운터) |
| **307** | **`mysql_rt_lock_wait_edges` (신규, 공백형)** |
| **332** | **`mysql_rt_metadata_lock_pending` (신규, 공백형)** |

`custom-metrics/mysql/standard.yaml`

| 라인 | 쿼리 키 |
|---|---|
| 21 | `mysql_std_top_sql_by_time` (digest 단위, `SUM_CREATED_TMP_DISK_TABLES` 포함) |
| 84 | `mysql_std_top_sql_by_rows` |
| 131 | `mysql_std_table_row_operations` |
| 182 | `mysql_std_lock_type_distribution` (`data_locks`의 type/mode 분포만, 객체 귀속 없음) |
| 207 | `mysql_std_replication_lag` (채널 `service_state` + error 번호) |
| 252 | `mysql_std_index_usage` |
| 296 | `mysql_std_innodb_undo_history` |
| 317 | `mysql_std_stages_summary` |
| 348 | `mysql_std_long_running_transactions` |
| 369 | `mysql_std_scan_overhead_locks` (**기존 결함: `conn_id`를 LABEL로 사용**) |
| 400 | `mysql_std_readview_holder` (**기존 결함: 동일**) |
| 429 | `mysql_std_purge_lag` |
| **466** | **`mysql_std_lock_wait_objects` (신규, 보완형)** |
| **505** | **`mysql_std_mdl_contention_by_type` (신규, 공백형)** |
| **552** | **`mysql_std_statement_attrib_by_user` (신규, 보완형)** |
| **601** | **`mysql_std_binlog_commit_sync_waits` (신규, 공백형)** |

`custom-metrics/mysql/deep.yaml`

| 라인 | 쿼리 키 |
|---|---|
| 21 | `mysql_deep_table_sizes` |
| 71 | `mysql_deep_table_bloat` |
| 118 | `mysql_deep_unused_indexes` |
| 166 | `mysql_deep_redundant_indexes` |
| **224** | `mysql_deep_buffer_pool_pages` ← **버퍼풀 페이지 타입별 분포 이미 커버됨** (Aurora 미지원 주석 존재) |
| **256** | `mysql_deep_innodb_ahi_stats` ← **adaptive hash index 경쟁 카운터 이미 커버됨** |
| 292 | `mysql_deep_innodb_memory` |
| 318 | `mysql_deep_query_plan_stats` |
| 395 | `mysql_deep_schema_sizes` |

### 2.2 mysqld_exporter v0.16 실제 카탈로그

로컬 사본/README 컬렉터 표 기준.

- **기본 활성(Enabled by default)은 3개뿐**: `global_status`, `global_variables`, `slave_status`.
- `collector/global_status.go` v0.16:
  `globalStatusRE = ^(com|handler|connection_errors|innodb_buffer_pool_pages|innodb_rows|performance_schema)_(.*)$`
  에 매칭되는 것만 특수 FQName(`commands_total{command}`, `handlers_total{handler}`,
  `buffer_pool_pages`, `buffer_pool_dirty_pages`, `innodb_row_ops_total{operation}`,
  `performance_schema_lost_total`)으로 내보내고, **그 외 모든 status 변수는
  `mysql_global_status_<소문자이름>`으로 일반 노출**된다.
  → `Rpl_semi_sync_*`, `Binlog_commits`, `Binlog_group_commits` 등은 **exporter가 이미 노출**한다.
- 미활성이지만 존재하는 관련 컬렉터:
  - `perf_schema.tablelocks` → `mysql_perf_schema_sql_lock_waits_total{schema,name,operation}`
    (`table_lock_waits_summary_by_table` 기반) ⇒ **테이블 단위 락 경쟁은 policy-choice**
  - `perf_schema.replication_applier_status_by_worker` →
    `LAST_APPLIED_TRANSACTION_*_TIMESTAMP` / `APPLYING_TRANSACTION_*_TIMESTAMP` 초 단위 노출
    ⇒ **복제 end-to-end apply 지연은 policy-choice** (커스텀 SQL로 중복 생성 금지)
  - `sys.user_summary` → 사용자별 statements/latency/table_scans.
    단 **tmp_disk / no_index_used 는 없음** ⇒ 아래 2.4의 보완형 근거
  - `info_schema.innodb_metrics`
  - `perf_schema.eventswaits` → 전체 이벤트명 = 고카디널리티, 상시수집 부적합
- **v0.16에 `data_lock_waits` / `metadata_locks` 컬렉터는 아예 존재하지 않는다.**

### 2.3 helm 차트 실제 컬렉터 설정

`helm-charts/mysql-exporter/values.yaml:63-76`

```
info_schema.tables: false
perf_schema.eventsstatements: true
perf_schema.eventsstatementshistory: true   # v0.16에 없는 키 (무효)
global_status: true
global_variables: true
slave_status: true
innodb_metrics: true                        # 무효 — 올바른 키는 info_schema.innodb_metrics
```

→ 위 2개 무효 키는 **별건 결함**으로 §6에 기록(이번 범위에서 수정하지 않음).

### 2.4 CloudWatch 네이티브 (로컬 공식 문서 사본)

`~/.aki/tmp/aur-Aurora.AuroraMonitoring.Metrics.txt`

| 메트릭 | 라인 | 범위 |
|---|---|---|
| `ActiveTransactions` | 22 | 인스턴스 전역 스칼라 |
| `AuroraBinlogReplicaLag` | 54 | 인스턴스 전역 |
| `AuroraReplicaLag` / `Maximum` / `Minimum` | 271 / 285 / 306 | 인스턴스 전역 |
| `BlockedTransactions` | 385 | 인스턴스 전역 |
| `Deadlocks` | 611 | 인스턴스 전역 |
| `RowLockTime` | 1104 | 인스턴스 전역 |

**공통점: 전부 인스턴스 단위 스칼라이며 객체/세션/사용자 디멘션이 없다.**
→ "얼마나 막혔나"는 알 수 있지만 "누가 누구를 막았나 / 어느 객체냐"는 네이티브로 알 수 없다.
이것이 아래 보완형/공백형 후보의 공통 근거다.

## 3. 작업 A — 공백형 2항목의 Prometheus 상시수집 메트릭화 (구현 완료)

사용자 확정 사항: `mysql lock_edge`, `metadata_lock`은 AI 온디맨드 도구에 더해
**Prometheus 상시수집 저카디널리티 집계 메트릭으로도 추가**한다.
`purge_retention`, `gap_lock`(보완형 2항목)은 AI 도구로 충분하므로 Prometheus 추가 없음(§5에 제안만).

레이어 분리 원칙:

| 레이어 | 역할 | 구현물 |
|---|---|---|
| Prometheus 상시수집 | **집계만** (count / max / avg / enum / flag) | `custom-metrics/mysql/*.yaml` (본 작업) |
| AI 온디맨드 | 상세 증거 (행 단위, 식별자 포함) | `ai-agent/tools/diagnostic_evidence_tools.py` (기존 완료분) |

row dump는 Prometheus 레이어에 없다 — 아래 전부 집계 컬럼이다.

### A-1. `mysql_rt_lock_wait_edges` — realtime.yaml:307 — **공백형**

| 항목 | 내용 |
|---|---|
| 현재 어디서 수집되나 | `realtime.yaml:143` `mysql_rt_innodb_lock_waits`가 대기 **건수/최대/평균 대기초**를 전역 집계로 제공. CW `BlockedTransactions`(aurora-metrics.txt:385), `RowLockTime`(:1104)도 전역 스칼라. |
| 부족한 점 | 전부 "대기량"만 있고 **대기 그래프의 구조**가 없다. 1개 블로커가 N개를 막는 단일 병목인지, 체인(블로커가 또 대기 중)인지 구분 불가. mysqld_exporter v0.16에는 `data_lock_waits` 컬렉터 자체가 없음. |
| 신규 추가분 | `performance_schema.data_lock_waits` 기반 **엣지 그래프 집계 4개**: `edge_count`(엣지 총수), `distinct_blockers`, `distinct_waiters`, `chained_blockers`(자기도 대기 중인 블로커 수 = 체인 깊이 신호). |
| 중복 아님 근거 | target이 "대기량"→"대기 그래프 위상"으로 다르고, statistical-scope가 distinct 집계라 definition도 다르다. |
| 카디널리티 | **LABEL 0개** (인스턴스 단위 4계열). |
| 안전 | read-only, `MAX_EXECUTION_TIME(1000)`, realtime 티어 예산 ≤1000ms, `data_lock_waits`만 조회(블로킹 없는 PFS 메모리 테이블). |

### A-2. `mysql_rt_metadata_lock_pending` — realtime.yaml:332 — **공백형**

| 항목 | 내용 |
|---|---|
| 현재 어디서 수집되나 | **어디에도 없다.** CW 네이티브에 MDL 메트릭 없음(aurora/rds 메트릭 목록 전수 확인). mysqld_exporter v0.16에 `metadata_locks` 컬렉터 없음. 기존 custom-metrics MySQL 3티어에도 없음. |
| 부족한 점 | DDL/`FLUSH TABLES`에 의한 MDL 큐 적체는 "Threads_connected 급증 + 쿼리 전부 느림"으로만 보이고 원인 신호가 전혀 없다. |
| 신규 추가분 | `performance_schema.metadata_locks` 기반 집계 3개: `pending_count`(PENDING 상태 락 수), `pending_objects`(영향 객체 distinct 수), `max_pending_seconds`(최장 대기 세션 경과초). |
| 카디널리티 | **LABEL 0개** (3계열). |
| 안전 | read-only, `MAX_EXECUTION_TIME(1000)`, PENDING 상태로 스코프 제한. |

### A-3. `mysql_std_mdl_contention_by_type` — standard.yaml:505 — **공백형**

A-2의 분해 축. realtime은 "있냐/얼마나"만, standard는 "어떤 락 타입이냐".

| 항목 | 내용 |
|---|---|
| 현재 어디서 수집되나 | 없음(A-2와 동일 근거). |
| 신규 추가분 | `lock_type`, `lock_status` 라벨 + `lock_count`, `max_session_seconds`. PENDING 존재 시(EXISTS 스코프)만 집계. |
| 카디널리티 | 라벨 2개, 둘 다 MySQL 고정 enum(SHARED_READ / EXCLUSIVE / ...), `LIMIT 10`. |
| 안전 | read-only, `MAX_EXECUTION_TIME(2000)`, standard 티어 예산 ≤2000ms. |

## 4. 작업 B — 장애시나리오 4개에 한정되지 않은 전체 재탐색

지시된 검토 영역 전부에 대해 **실제 파일을 열어 확인**한 결과와 처리 결정.

| # | 영역 | 실제 확인 결과 (근거 위치) | 판정 | 처리 |
|---|---|---|---|---|
| B1 | InnoDB 버퍼풀 페이지 타입별 분포 | `deep.yaml:224` `mysql_deep_buffer_pool_pages`가 이미 타입별 분포 수집. 추가로 exporter `global_status`가 `innodb_buffer_pool_pages_*`를 `buffer_pool_pages` 특수 FQName으로 노출(`global_status.go` 정규식). | **이미 커버** | 구현 안 함 |
| B2 | 임시테이블/디스크 tmp 전환의 **귀속** | `standard.yaml:21` digest 단위 `SUM_CREATED_TMP_DISK_TABLES` 존재. exporter `global_status`에 `created_tmp_disk_tables` 전역 카운터 존재. `sys.user_summary` 컬렉터에는 **tmp_disk 컬럼 없음**. | **보완형** | **구현** (B-impl-1) |
| B3 | 복제 end-to-end apply 지연 (multi-source/소스별) | `standard.yaml:207`은 채널별 `service_state`+error만. 그러나 exporter 컬렉터 `perf_schema.replication_applier_status_by_worker`가 `LAST_APPLIED_TRANSACTION_*_TIMESTAMP` 초 단위를 **이미 노출 가능**(단 helm values에 미설정). | **policy-choice** | **구현 안 함** — "컬렉터 켜라" 권고(§5) |
| B4 | semi-sync ack 지연 | `Rpl_semi_sync_master_*` status 변수는 `global_status` 일반 노출 경로로 `mysql_global_status_rpl_semi_sync_*`로 **이미 나온다**(특수 FQName 정규식 비매칭 → 일반 경로). | **policy-choice / 이미 커버** | 구현 안 함 |
| B5 | GTID gap | 판정에 GTID-set 문자열(`a-b:c-d` 구간) 파싱이 필요. 실제 반환 포맷 미검증 상태로 SQL 구현하면 오탐 위험. | 미검증 | **구현 안 함** — 제안만(§5) |
| B6 | binlog group commit 지연 | exporter는 `binlog_commits`/`binlog_group_commits` **카운터**만 노출(비율 계산 가능). 그러나 **"커밋이 어디서 기다리는지"(sync_binlog fsync 대기 vs semisync ack 대기)의 대기시간 분해는 없음**. `realtime.yaml:193`은 이벤트명 2레벨 프리픽스까지만이라 `wait/io/file/sql/binlog`와 `wait/io/file/innodb/*`가 같은 `wait/io` 버킷에 뭉개진다. | **공백형** | **구현** (B-impl-2) |
| B7 | thread_pool 큐잉 상세 | RDS/Aurora MySQL에서 thread_pool 플러그인 가용성 **미확인**. | 가용성 unknown | **구현 안 함**(추측 금지) |
| B8 | adaptive hash index 경쟁 | `deep.yaml:256` `mysql_deep_innodb_ahi_stats`가 AHI 카운터 이미 수집. | **이미 커버** | 구현 안 함 |
| B9 | 테이블/스키마 단위 락 경쟁 (현재 전역 집계뿐) | `standard.yaml:182`는 `data_locks`의 type/mode 분포만 — **객체 귀속 없음**. 테이블 단위 누적 카운터는 exporter `perf_schema.tablelocks`가 제공하지만, 이는 **누적(since-startup) 카운터**이고 **현재 대기 중 엣지의 객체 귀속은 아님**(time-semantics 불일치 → 중복 아님). | 둘로 분리: 누적=**policy-choice**, 현재 대기 객체 귀속=**보완형** | **보완형만 구현** (B-impl-3) + 컬렉터 켜기 권고 |

### B-impl-1. `mysql_std_statement_attrib_by_user` — standard.yaml:552 — **보완형**

| 항목 | 내용 |
|---|---|
| 현재 | `standard.yaml:21` digest 단위 tmp_disk 집계 / exporter `global_status`의 `created_tmp_disk_tables` 전역 카운터 / `sys.user_summary` 컬렉터(미활성)의 사용자별 statements·latency·table_scans |
| 부족한 점 | 전역 카운터는 "누가 디스크 tmp를 유발했나"를 모르고, digest 단위는 "같은 digest를 여러 테넌트가 쓰는 경우" 귀속이 안 된다. `sys.user_summary`에는 tmp_disk / no_index_used 컬럼이 **없다**. PI AAS 샘플링은 대기 기준이라 tmp/풀조인처럼 **CPU에서 끝나는 비효율**은 샘플에 안 걸릴 수 있다. |
| 신규 추가분 | `events_statements_summary_by_user_by_event_name` 기반 **사용자 단위** 집계: `tmp_disk_tables`, `tmp_tables`, `no_index_used`, `select_full_join`, `rows_examined`, `statements`. |
| 중복 아님 | target이 digest/전역 → **user**로 다르고, statistical-scope가 사용자별 상위 N. |
| 카디널리티 | 라벨 1개(`user_name`), `LIMIT 10`. |
| 안전 | read-only, `MAX_EXECUTION_TIME(2000)`, PFS 요약 테이블(디스크 I/O 없음). |
| **미검증 주의** | 이 테이블의 MySQL 8.0 실제 컬럼 집합 미검증(§0). 컬럼명 근거는 MariaDB KB. |

### B-impl-2. `mysql_std_binlog_commit_sync_waits` — standard.yaml:601 — **공백형**

| 항목 | 내용 |
|---|---|
| 현재 | exporter `mysql_global_status_binlog_commits` / `_binlog_group_commits`(카운터 비율만). `realtime.yaml:193`은 2레벨 프리픽스 집계라 binlog 파일 대기가 다른 I/O와 섞인다. |
| 부족한 점 | **커밋 지연의 위치 분해가 없다.** group commit 비율이 나빠졌을 때 원인이 binlog fsync인지 semisync ack인지 commit order 직렬화인지 구분 불가. |
| 신규 추가분 | `wait_group` enum 라벨(CASE로 binlog_fsync / semisync_ack / commit_order / other로 **고정 분류**) + `wait_count`, `wait_seconds`, `max_wait_seconds`. |
| 중복 아님 | definition이 카운터 → **대기시간 분해**로 다르고, statistical-scope가 고정 enum 버킷. |
| 카디널리티 | 라벨 1개, CASE 분기 ≤6개로 상한 고정(이벤트명 raw 노출 안 함). |
| 안전 | read-only, `MAX_EXECUTION_TIME(2000)`. |

### B-impl-3. `mysql_std_lock_wait_objects` — standard.yaml:466 — **보완형**

| 항목 | 내용 |
|---|---|
| 현재 | `standard.yaml:182` type/mode 분포(객체 없음), CW `RowLockTime`/`BlockedTransactions`(전역 스칼라), exporter `perf_schema.tablelocks`(미활성, **누적** 카운터) |
| 부족한 점 | "지금 어느 테이블/인덱스에서 대기가 발생 중인가"가 어디에도 없다. 누적 카운터는 과거 합계라 **현재 사건의 객체 귀속에 쓸 수 없다**(time-semantics 불일치). |
| 신규 추가분 | `schema` / `table` / `index` 라벨 + `waiting_edges`, `distinct_blockers`. 즉 A-1의 전역 엣지 수를 **객체 축으로 분해**. |
| 중복 아님 | A-1과는 statistical-scope(전역 vs 객체별), `tablelocks`와는 time-semantics(현재 vs 누적)가 다르다. |
| 카디널리티 | 라벨 3개, `LIMIT 10`. 상위 N만이라 테이블 수에 비례하지 않음. |
| 안전 | read-only, `MAX_EXECUTION_TIME(2000)`. |

## 5. 제안만 (구현 안 함)

중복 레이어를 만들지 않기 위해 **의도적으로 구현하지 않은** 항목. 리드 승인 시 별건으로 처리.

| # | 항목 | 라벨 | 권고 |
|---|---|---|---|
| P1 | 복제 end-to-end apply 지연 | policy-choice | `helm-charts/mysql-exporter/values.yaml`에 `collect.perf_schema.replication_applier_status_by_worker: true` 추가. 커스텀 SQL 작성 금지(exporter가 이미 제공). |
| P2 | 테이블 단위 락 경쟁 누적 추이 | policy-choice | `collect.perf_schema.tablelocks: true` 추가 → `mysql_perf_schema_sql_lock_waits_total{schema,name,operation}`. |
| P3 | 사용자별 statements/latency/table_scans | policy-choice | `collect.sys.user_summary: true`. 단 tmp_disk/no_index_used는 여기 없으므로 B-impl-1과 **보완 관계**(중복 아님). |
| P4 | InnoDB 내부 메트릭 확장 | policy-choice | helm의 무효 키 `innodb_metrics: true`를 `info_schema.innodb_metrics: true`로 수정(§6 D2). |
| P5 | GTID gap 탐지 | 미검증 | GTID-set 문자열 파싱 필요. 실 DB에서 `gtid_executed` / `RECEIVED_TRANSACTION_SET` 실제 포맷 확인 후 설계. 현 단계 구현은 오탐 위험. |
| P6 | `purge_retention` 집계 신호 | 보완형(AI 도구 커버됨) | Prometheus 추가 불필요. 가치 있는 집계 후보는 `mysql_std_purge_lag`(standard.yaml:429)와 `mysql_std_innodb_undo_history`(:296)가 이미 있어 **추가 시 중복**. |
| P7 | `gap_lock` 집계 신호 | 보완형(AI 도구 커버됨) | gap/next-key 락 비중은 `data_locks.LOCK_MODE`에 `,GAP` 포함 여부로 집계 가능하나, `mysql_std_lock_type_distribution`(:182)이 mode 분포를 이미 수집 → **중복**. 상세 증거는 `mysql_10_gap_lock` AI 도구가 담당. |
| P8 | thread_pool 큐잉 | unknown | RDS/Aurora MySQL 가용성 확인이 선행 조건. |

## 6. 발견한 기존 결함 (이번에 수정하지 않음, 기록만)

| # | 위치 | 내용 | 권고 |
|---|---|---|---|
| D1 | `standard.yaml:369` `mysql_std_scan_overhead_locks`, `:400` `mysql_std_readview_holder` | `conn_id`를 **LABEL로 사용** → 접속 ID마다 새 시계열, 무한 카디널리티 | 집계형(count/max)으로 교체하고 세션 식별자는 AI 온디맨드 레이어로 이전. 영향 범위가 기존 대시보드/알람에 닿으므로 별건 승인 필요 |
| D2 | `helm-charts/mysql-exporter/values.yaml:63-76` | `perf_schema.eventsstatementshistory`, `innodb_metrics` 2개가 **v0.16에 없는 무효 키** | 각각 제거 / `info_schema.innodb_metrics`로 정정 |
| D3 | production `custom-metrics/mysql/realtime.yaml` | `rwlock_x_os_waits` / `rwlock_sx_os_waits` description이 서로 바뀜 | 문자열만 정정(값 영향 없음) |
| D4 | `scripts/convert-mysql-collectors.py` | 생성 헤더가 2줄로, 커밋된 생성물의 6줄 헤더보다 정보가 적음. 재생성 시 헤더가 퇴화 | 생성기 헤더 보강(`scripts/`는 본 에이전트 소유 범위 아님) |
| D5 | `custom-metrics/mysql/sql-exporter/standard.yaml` (재생성 전) | 커밋된 생성물이 구버전 SSOT 기준이어서 `mysql_std_scan_overhead_locks_conn_id` 등을 **value 메트릭으로** 보유 → SSOT와 불일치 | 이번 재생성으로 해소됨. CI에 "재생성 후 diff 없음" 게이트 추가 권고 |

## 7. 구현물 목록 (두 클론 동일)

| 파일 | 변경 |
|---|---|
| `custom-metrics/mysql/realtime.yaml` | +65행 — `mysql_rt_lock_wait_edges`(:307), `mysql_rt_metadata_lock_pending`(:332) |
| `custom-metrics/mysql/standard.yaml` | +182행 — `mysql_std_lock_wait_objects`(:466), `mysql_std_mdl_contention_by_type`(:505), `mysql_std_statement_attrib_by_user`(:552), `mysql_std_binlog_commit_sync_waits`(:601) |
| `custom-metrics/mysql/sql-exporter/{realtime,standard,deep}.yaml` | `python scripts/convert-mysql-collectors.py`로 재생성(+헤더 6행 복원). deep은 내용 동일, standard는 D5 불일치 동시 해소 |
| `ai-agent/tests/test_mysql_custom_metrics.py` | 신규 오프라인 테스트 |

각 쿼리에는 분류 근거(보완형/공백형 + 기존 수집 위치 + 부족한 점)를 **YAML 인라인 주석**으로 같이 넣었다.

## 8. 오프라인 테스트

`ai-agent/tests/test_mysql_custom_metrics.py` 테스트 클래스:

| 클래스 | 검증 내용 |
|---|---|
| `TestNewQueriesExist` | 신규 6개 쿼리 키가 해당 티어 SSOT에 존재 |
| `TestSafetyContract` | ① read-only(`WRITE_STMT_RE` 문장 선두 매칭으로 INSERT/UPDATE/DELETE/KILL/ALTER/VACUUM 등 차단) ② 멀티스테이트먼트 `;` 금지 ③ `MAX_EXECUTION_TIME` 존재 ④ 티어별 예산(realtime ≤1000ms / standard ≤2000ms) ⑤ `SELECT *` 금지 ⑥ 라벨 ≤3개 ⑦ `LIMIT` ≤10 (고정 enum 라벨 쿼리는 예외 대신 CASE 분기 ≤6 검사) ⑧ 세션 식별자 라벨 금지 ⑨ usage/description 존재 ⑩ 선언된 모든 컬럼에 `AS <컬럼>` 별칭 존재 |
| `TestGeneratedCollectorSync` | 생성물의 메트릭명/`key_labels`가 SSOT와 일치, `min_interval` 10s/60s/3600s |
| `TestCrossCloneParity` | 형제 클론의 동일 파일 내용 일치(형제 없으면 skip) |

실행 결과:

```
$ cd advanced-review/workshop/ai-agent && python -m unittest discover -s tests -t .
.............................................................
Ran 61 tests in 0.1xxs

OK

$ cd advanced-review/production/ai-agent && python -m unittest discover -s tests -t .
.............................................................
Ran 61 tests in 0.133s

OK
```

61 테스트 = 기존 증거도구 테스트 47 + 본 작업 MySQL 커스텀메트릭 테스트 14. **양 클론 모두 OK.**

Parity 확인:

```
$ diff -r advanced-review/workshop/custom-metrics/mysql advanced-review/production/custom-metrics/mysql
→ 신규 추가 쿼리에는 차이 없음.
  남은 차이는 기존부터 있던 주석/description 드리프트(D3 포함)뿐.
```

## 9. 요약

- 작업 A: 공백형 2항목 → Prometheus 집계 메트릭 3종(`mysql_rt_lock_wait_edges`,
  `mysql_rt_metadata_lock_pending`, `mysql_std_mdl_contention_by_type`) 구현. 보완형 2항목은
  중복 레이어 방지로 Prometheus 추가 없음(§5 P6/P7).
- 작업 B: 지시된 8개 영역 전수 대조 결과 **신규 구현 가치 있는 것 3종**
  (`mysql_std_statement_attrib_by_user`, `mysql_std_binlog_commit_sync_waits`,
  `mysql_std_lock_wait_objects`). 2개는 이미 커버(B1/B8), 3개는 policy-choice(B3/B4/B9-누적),
  2개는 미검증이라 제안만(B5/B7).
- 신규 총 6개 쿼리, 전부 read-only·타임아웃·LIMIT·저카디널리티 집계. row dump 없음.
- 검증 범위는 정적 + 오프라인 단위 테스트뿐. **실 DB / 실 Prometheus 런타임 검증은 없다.**
