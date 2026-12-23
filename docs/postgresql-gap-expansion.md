# PostgreSQL 보완형/공백형 메트릭 확장 (2026-10-14)

## 현재 수집기 적용 상태

**현재 기준: PRODUCTION `04e1021` / WORKSHOP `edca4dd` (2026-10-15).** 코드·파일의 정적 대조이며 실제 DB·Exporter 실행, AWS/Kubernetes 배포, 부하·비용 측정 완료를 뜻하지 않는다.

이 문서는 기존 확장 분석과 현재 구현 경계를 함께 제공한다. 아래의 격리 클론 경로·행 번호·테스트 로그는 **2026-10-14 분석 당시 근거**이며 현재 저장소에서 다시 실행한 결과가 아니다. 최신 기능 설명은 [문서 목차](db-monitoring-document-index_ko.md), 최종 코드 변경 범위는 [COLLECTOR_SYNC_NOTES](../custom-metrics/COLLECTOR_SYNC_NOTES_ko.md)를 따른다.

### PostgreSQL: 기본 병합·opt-in·수동 진단

- `scripts/build-pg-queries.py`는 legacy 두 파일과 선택한 tier를 **단일 YAML**로 병합한다. 현재 gold/silver/bronze/none 쿼리 수는 **56/42/23/17**이며 시계열 수가 아니다.
- 중복 DB 카운터와 무조건 실행하는 PG17 전용 추가 체크포인터 쿼리를 제거하고 기존 버전 분기형 `pg_rt_checkpointer_stats`를 유지한다.
- `postgresql/optional-pg16-io-fsync.yaml`은 PG16+에서 legacy I/O에 없는 fsyncs/fsync_time을 보강하는 opt-in이다. `optional-pgstattuple-bloat.yaml`은 확장·권한·스캔 비용 확인 후 명시적으로 병합한다. 둘 다 기본 빌드/배포 제외이며, 제공을 자동 활성화로 보지 않는다.
- 활성 세션·블로킹 체인·idle-in-transaction 원문과 백엔드 메모리 SELECT는 `postgresql/ondemand-sql/` 수동 자료다. 백엔드 메모리 뷰는 **조회 연결 자신의 메모리**만 보여준다.
- **기존 조건 잔존**: legacy `pg_stat_io`는 PG16+를 요구하고 모든 grade에 병합된다. deep `pg_wait_sampling` 및 기존 `pg_stat_statements` 조건도 따로 확인해야 한다. opt-in 분리로 전체 PG 버전 호환성이 보증되는 것은 아니다.
- 기존 기본 bloat는 추정값이다. optional pgstattuple 실측 파일이 추가됐다는 사실과 상시수집·확장 설치·실DB 검증 완료는 구분한다.

[최신 PostgreSQL 3계층 설명](engine-monitoring-3tier-narrative-postgresql_ko.md) · [등급별 범위](grade-split-custom-metrics_ko.md)

---

작업자: PostgreSQL-metric-expansion (sub-agent). 대상 클론: `advanced-review/workshop`, `advanced-review/production` (양쪽 동일 반영).
최초 분석 당시 실제 깃 소스는 읽기 참조만 했다. 최종 반영 상태는 위 현재 수집기 적용 상태를 따른다.

> **검증 범위 고지**: 본 문서의 모든 검증은 **정적/오프라인(YAML 파싱·머지·정규식·파리티)** 이다.
> DB·AWS·K8s 에 접속하지 않았다. SQL 의 실제 반환 컬럼/권한/엔진 버전별 동작은 **DB 미검증**이다.
> "실환경 검증 완료"가 아니다.

## 1. 분류 기준

`target + definition + unit + time-semantics + statistical-scope` **전부** 일치할 때만 중복으로 판정(이름 매칭 아님).

- **보완형**: CW 또는 exporter 가 이미 같은 수치를 수집하지만 해석/귀속/범위가 불완전 → 기존 수치를 재생산하지 않고 "누구/무엇"만 좁히거나 보강.
- **공백형**: CW 네이티브 / 베이스 exporter / 기존 custom-metrics 어디에도 전혀 없는 진짜 공백.
- **policy-choice**: 기술적으로 이미 제공되지만 비용 등 이유로 안 켠 것(공백으로 과장하지 않음).

## 2. 대조한 소스 (실제 확인)

| 소스 | 확인 내용 |
|---|---|
| `custom-metrics/postgresql/{realtime,standard,deep}.yaml` | 전문 읽음(양 클론 diff 포함) |
| `custom-metrics/postgresql-custom-queries.yaml`, `postgresql-nonaws-custom-queries.yaml` | 레거시 17종 전문 읽음 |
| postgres_exporter **v0.15.0** `collector/pg_replication_slot.go` | `slot_current_wal_lsn / slot_confirmed_flush_lsn / slot_is_active` 뿐 → **wal_status·safe_wal_size 없음** |
| postgres_exporter **v0.16.0** 동 파일 | `pg_replication_slot_safe_wal_size_bytes`, `pg_replication_slot_wal_status{slot_name,slot_type,wal_status}`(value 1, NULL 이면 메트릭 자체 생략) **추가됨** |
| v0.16.0 `collector/` 디렉터리 | archiver / subscription / settings 전용 collector **없음** |
| v0.16.0 `cmd/postgres_exporter/postgres_exporter.go:239-252` | 레거시 builtin 맵이 `pg_stat_archiver` 수집(archived_count, failed_count, last_archive_age) |
| v0.16.0 `cmd/postgres_exporter/pg_setting.go:45` | `vartype IN ('bool','integer','real')` 만 → `max_wal_size`, `autovacuum_max_workers` 네이티브, `archive_mode`(enum) **미수집** |
| PG17 문서 `view-pg-replication-slots`, `system_views.sql` | wal_status 값(reserved/extended/unreserved/lost), safe_wal_size NULL 의미, `conflicting`(PG16)/`invalidation_reason`·`inactive_since`(PG17), `pg_stat_replication_slots` 컬럼 |
| `research/aws-rds-metrics.txt`, `aws-aurora-metrics.txt` | 관련 네이티브는 CheckpointLag, OldestReplicationSlotLag, OldestLogicalReplicationSlotLag, ReplicationSlotDiskUsage, MaximumUsedTransactionIDs 뿐 |
| 배포 이미지 | WORKSHOP: helm `prometheus-postgres-exporter 6.4.0` 이미지 오버라이드 없음 → **appVersion v0.15.0** (`deploy-all.sh:1545-1548`) / PRODUCTION: `prometheuscommunity/postgres-exporter:v0.16.0` 고정 (`deploy.sh:1268`) |
| 전수 grep (양 클론 `custom-metrics`,`prometheus`,`ai-agent/promql`) | `statistic_ext`, `subscription`, `jit_`, `archiver`, `pgbouncer`, `autovacuum_max_workers`, `backend_type = 'autovacuum`, `pg_foreign`, `max_wal_size` **참조 0건** |

## 3. 작업 A — AI 온디맨드 공백형 2항목의 Prometheus 상시수집화

AI 온디맨드 도구는 `ai-agent/tools/diagnostic_evidence_tools.py` 에 이미 구현(양 클론 동일):
`collect_pg_horizon_retention_evidence:858`, `collect_pg_replication_slot_evidence:1042`(`_PG_SLOT_CAUSE_SQL:988`, `_slot_status:1008`), `collect_pg_physical_space_evidence:1196`, `collect_pg_index_dependency_evidence:1435`(`_PG_INDEX_DEP_SQL:1332`, `_index_identity:1395`, `_drop_safety:1400`).
상시수집분은 **집계만**(count/max/enum/flag) 담당하고 상세 증거(슬롯별·인덱스별 row)는 AI 도구 레이어가 담당 — 역할 분리를 유지했다.

### A-1. 슬롯 wal_status / safe_wal_size

- 현재 수집 위치: `custom-metrics/postgresql/standard.yaml:329 pg_std_replication_slots` — `active`, `restart_lsn` 기준 retained bytes, (production 한정) `catalog_xmin_age`. **wal_status·safe_wal_size·invalidation_reason·conflicting·inactive_since 없음.** CW 는 `OldestReplicationSlotLag`/`ReplicationSlotDiskUsage`(bytes/인스턴스 단위)만.
- 라벨링: **WORKSHOP = 공백형** (exporter v0.15.0 이 wal_status/safe_wal_size 를 아예 제공하지 않음). **PRODUCTION = 보완형** (v0.16.0 이 슬롯별로 제공 → 신규분의 가치는 ① slot_name 라벨 없는 저카디널리티 상태 분포 ② safe_wal_size NULL(=제한없음/lost) 과 "컬럼 미지원(PG12 이하)" 의 분리 ③ invalidation_reason/conflicting/inactive_since — 이 3개는 exporter·CW 모두 미제공).
- 신규분: `standard.yaml:525 pg_std_slot_wal_status` (LABEL=`wal_status`,`slot_type` 2개만, 상태별 슬롯 개수 + 그룹 내 최악 safe_wal_size), `standard.yaml:557 pg_std_slot_retention_summary` (lost/unreserved/invalidated/conflicting/inactive 개수, 최악 retained bytes, 최소 safe_wal_size, 컬럼 지원 플래그).

### A-2. index-drop 안전가드

- 현재 수집 위치: `deep.yaml:123 pg_deep_unused_indexes` (= `idx_scan = 0` + 크기), `deep.yaml:78 pg_deep_index_bloat`. 제약조건(PK/UK/FK)·replica identity·동일 정의 중복 여부는 **어디에도 없음**. CW/exporter 네이티브에도 없음(`statio_user_indexes`, `stat_user_indexes` 는 사용횟수/IO 만).
- 라벨링: **공백형**.
- 신규분: `deep.yaml:502 pg_deep_index_drop_safety` — LABEL=`drop_verdict` 1개(값: `safe_to_drop` / `duplicate_candidate` / `needs_review` / `keep_constraint` / `keep_replica_identity` 등, `_drop_safety:1400` 의 우선순위를 SQL 로 이식), verdict별 인덱스 개수와 회수가능 bytes 합계. `deep.yaml:582 pg_deep_index_drop_scope` — 평가 후보 수 / 가드로 스킵된 수(인덱스 5000개 초과 시 스킵).
- 비용 가드: `pg_relation_size()` 호출을 `duplicate_candidate`/`needs_review` 분기에만 적용.

### A-3. horizon_retention / physical_space — 제안만(미구현)

- `horizon_retention`: 차단자 **식별**(pid/xid/슬롯명)이 본질이라 상시수집으로는 고카디널리티. 다만 `pg_std_vacuum_horizon:425` 가 이미 horizon age 를 수집하므로 **차단자 종류(long-running txn / slot / standby / prepared txn)별 개수 enum** 1종은 추가 가치가 있다 → 다음 사이클 제안.
- `physical_space`: pgstattuple 은 무거운 연산이라 상시수집 부적합(기본 비활성·opt-in·크기가드가 AI 도구에만 존재). 추정치는 `deep.yaml:25 pg_deep_table_bloat` 가 이미 수집 → 중복. **추가 불필요**.

## 4. 작업 B — 장애시나리오 비한정 전수 재탐색 결과

| # | 후보 | 현재 수집 위치 (파일:라인) | 부족한 점 | 판정 | 조치 |
|---|---|---|---|---|---|
| 1 | autovacuum 워커 기아/대기열 깊이 | `postgresql-custom-queries.yaml:188 pg_autovacuum_progress`, `:249 pg_autovacuum_pending`(고정 1000 임계), `deep.yaml:234`; exporter `stat_activity_autovacuum` collector(기본 비활성·relname별 timestamp) | 실행 중 워커 **수** 가 어디에도 없음(세션 쿼리들은 모두 `backend_type='client backend'` 로 워커를 구조적으로 제외). pending 판정이 실제 트리거 공식(`threshold + scale_factor * reltuples`)·`reloptions` 오버라이드를 쓰지 않음 | **공백형** | 구현 `standard.yaml:653 pg_std_autovacuum_worker_queue` (워커 수 / `autovacuum_max_workers` 대비 포화 플래그 / 실제 공식 기반 pending 수 / 최장 워커 실행시간, 라벨 없음) |
| 2 | TOAST 테이블 bloat | `postgresql-custom-queries.yaml:290 pg_toast_table_bloat`, `deep.yaml:298 pg_deep_toast_analysis` — **크기(size)만** | `pg_stat_user_tables` 는 `pg_toast` 스키마를 구조적으로 제외 → TOAST 의 dead tuple/last_autovacuum/n_dead 비율이 전무. 큰 TOAST 가 vacuum 되지 않는 상황을 탐지 불가 | **공백형** | 구현 `standard.yaml:774 pg_std_toast_dead_tuples` (`pg_stat_all_tables` 중 `pg_toast` 한정 집계: dead tuple 합, 최악 dead ratio, 미vacuum 경과시간 최대) |
| 3 | 논리복제 충돌/해결 카운트 | `standard.yaml:460 pg_std_replication_conflicts`, `postgresql-nonaws-custom-queries.yaml:312 pg_conflicts_detail` — 이 둘은 **standby recovery conflict**(`pg_stat_database_conflicts`)로 정의·대상이 다름 | 구독자 측 적용 오류(`pg_stat_subscription_stats`: apply_error_count/sync_error_count, PG17 `confl_*`)가 exporter·CW·custom 어디에도 없음 | **공백형** | 구현 `standard.yaml:826 pg_std_logical_replication_errors` (구독 수 / apply·sync 오류 합 / PG17 confl_* 합, 버전·뷰 부재 시 graceful) |
| 4 | 논리 디코딩 spill/stream | 없음 (`pg_stat_replication_slots`) | 대용량 트랜잭션의 spill_bytes/stream_bytes 로 인한 디스크·지연 압박 신호 부재 | **공백형** | 구현 `standard.yaml:883 pg_std_logical_decoding_stats` (spill/stream txns·count·bytes 합계, 슬롯명 라벨 없음) |
| 5 | JIT 컴파일 오버헤드 | 없음 (grep `jit_` 0건) | `pg_stat_statements` 의 jit_functions / jit_generation_time 등이 미수집 → OLTP 에서 JIT 가 지연을 만드는 케이스 탐지 불가 | **공백형** | 구현 `standard.yaml:950 pg_std_jit_overhead` (JIT 사용 statement 수, 총 JIT 시간, 총 실행시간 대비 비율; `pg_stat_statements` 부재 시 graceful) |
| 6 | WAL 아카이빙 지연/실패 | exporter v0.16.0 레거시 builtin `pg_stat_archiver` → archived_count/failed_count/last_archive_age (`postgres_exporter.go:239-252`) | 카운터·마지막 성공 경과시간만. `archive_mode` enum 미노출(`pg_setting.go:45` 가 bool/int/real 만), 마지막 **실패** 경과시간·현재 실패중 플래그·아카이브 이력 없음 상태가 없음 | **보완형(좁은 범위)** | 구현 `standard.yaml:1014 pg_std_archiver_state` — 기존 카운터 **재생산 없이** archive_mode enum, 마지막 실패 경과초, failing_now 플래그, no_archive_history 플래그만 |
| 7 | extended statistics staleness | 없음 (grep `statistic_ext` 0건) | 다열 상관 통계가 생성됐지만 ANALYZE 되지 않아 플래너가 못 쓰는 상태를 탐지 불가 | **공백형** | 구현 `deep.yaml:616 pg_deep_extended_stats_staleness` (정의된 객체 수 / 데이터 없는(stale) 객체 수) |
| 8 | checkpoint 간격 대 max_wal_size 압박도 | 네이티브 `pg_settings_max_wal_size_bytes` + `pg_stat_wal`(`standard.yaml:251`, `postgresql-custom-queries.yaml:144`) + checkpointer(`realtime.yaml pg_rt_checkpointer_stats`) + CW `CheckpointLag` | 원시 값은 전부 있음 → 새 쿼리를 추가하면 **중복 생성**. 부족한 것은 "압박도" 파생 신호 | **보완형이지만 PromQL 파생으로 충분** | **미구현 / 제안**: `requested_checkpoints / (requested+timed)` 비율과 `wal_bytes rate × checkpoint_timeout / max_wal_size` 를 recording rule 로 (`ai-agent/promql` 또는 prometheus rules) |
| 9 | pgbouncer 커넥션 풀 대기열 | 양 클론에 pgbouncer 배포 없음(grep 0건) | 해당 없음 | **N/A** | 미구현. RDS Proxy 도입 시 CW `DatabaseConnectionsBorrowLatency` 등으로 커버됨을 문서화 |
| 10 | 파티션 프루닝 효과성 | 없음 | 프루닝 여부는 **실행계획 레벨** 정보로 카탈로그/통계 뷰에서 집계 불가. `pg_stat_user_tables` 의 파티션별 seq_scan 은 대리지표로 오해 유발 | **공백형이나 상시수집 부적합** | 미구현 — AI/EXPLAIN 레이어 과제로 이관 |
| 11 | FDW 원격 쿼리 타이밍 | 없음 | PostgreSQL 엔진이 FDW 원격 호출 타이밍 뷰를 제공하지 않음(postgres_fdw 에 통계 뷰 없음) | **수집 불가** | 미구현 |

### 요약
- 신규 구현: **11종** (standard 8 + deep 3) — 공백형 9, 보완형 2(production 기준 slot 2종 중 1종 포함, archiver 1종).
- 제안만: checkpoint 압박도 recording rule, vacuum-horizon 차단자 종류별 개수, 파티션 프루닝(AI 레이어).
- 미구현 확정: physical_space 상시수집(중복), pgbouncer(미배포), FDW 타이밍(엔진 미제공).

## 5. 안전 제약 준수

| 제약 | 준수 방법 |
|---|---|
| read-only | 신규 11종 전부 SELECT. 테스트가 `UPDATE/DELETE/INSERT/ALTER/DROP/TRUNCATE/CREATE/GRANT/VACUUM/ANALYZE/SET/pg_terminate_backend/pg_cancel_backend` 정규식으로 금지 검사 |
| 자동조치 금지 | KILL/VACUUM/ALTER 호출 없음(동일 테스트) |
| 무거운 연산 | `pgstattuple/pgrowlocks/pageinspect/pg_ls_waldir` 금지 검사 통과. 물리검증은 AI 도구(opt-in·allowlist·256MiB 예산)에만 존재 |
| 저카디널리티 | 신규 쿼리의 LABEL 은 최대 2개, 허용목록 `{wal_status, slot_type, drop_verdict}` 로 제한. `slot_name/pid/index_name/query` 라벨 금지(테스트 강제) |
| 집계 전용 | 각 쿼리에 집계함수 또는 GROUP BY 필수(테스트 강제) → row dump 금지 |
| LIMIT/가드 | index-drop 평가는 인덱스 5000개 초과 시 스킵(`pg_deep_index_drop_scope.scope_skipped` 로 가시화) |

### 미해결 요구사항 R-1 (쿼리 타임아웃)
`statement_timeout` / `lock_timeout` / `idle_in_transaction_session_timeout` 는 양 클론의 deploy 스크립트·`scripts/`·`custom-metrics/` **어디에도 설정이 없다**(grep 0건).
postgres_exporter 는 쿼리별 타임아웃을 지원하지 않으므로 **exporter 전용 롤에 `ALTER ROLE <exporter> SET statement_timeout = '...'`** (+ `lock_timeout`, `idle_in_transaction_session_timeout`) 를 `scripts/create-monitoring-user.sh` / deploy 경로에서 설정해야 한다.
본 트랙은 공유 파일 충돌을 피하기 위해 **수정하지 않았다** — 리드 승인 후 별도 변경으로 처리할 것을 권고한다.

## 6. 구현·테스트 결과 (오프라인)

변경 파일(양 클론 동일, 추가분 바이트 동일 — diff 0):
- `custom-metrics/postgresql/standard.yaml` (+551행, 신규 8종)
- `custom-metrics/postgresql/deep.yaml` (+178행, 신규 3종)
- `scripts/tests/pg_gap_metrics_test.py` (**신규 파일**, 두 클론 동일. 다른 트랙과의 충돌을 피해 기존 `run-offline-tests.sh` 는 건드리지 않았다)

검사 항목: YAML 파싱, 티어별 신규 키 존재, `build-pg-queries.py build()` 머지 성공(키 중복 시 SystemExit), `cache_seconds` 주입(standard=60 / deep=3600), `--tiers realtime`(bronze) 에 신규 쿼리 미포함, metrics 컬럼 ↔ SQL alias 양방향 일치, description 필수, LABEL 개수·허용목록, 집계/GROUP BY 필수, 괄호·따옴표 균형, 4중 따옴표 이스케이프 오류 탐지.

실행 로그:
```
--- workshop
ROOT = C:\Users\deokhyun\.aki\aki_workspace\advanced-review\workshop
[tier] realtime: 6 queries (...\realtime.yaml)
[tier] standard: 19 queries (...\standard.yaml)
[tier] deep: 14 queries (...\deep.yaml)
[build] merged queries: 56

PASS: 신규 11종 정적 검증 통과 (DB 미접속)
rc=0
--- production
ROOT = C:\Users\deokhyun\.aki\aki_workspace\advanced-review\production
[tier] realtime: 6 queries (...\realtime.yaml)
[tier] standard: 19 queries (...\standard.yaml)
[tier] deep: 14 queries (...\deep.yaml)
[build] merged queries: 56

PASS: 신규 11종 정적 검증 통과 (DB 미접속)
rc=0
```

파리티 확인: 추가된 블록(standard 551행 / deep 178행)과 테스트 스크립트를 `diff` 한 결과 **차이 0**.
기존 파일 상단의 양 클론 차이(production 전용 `catalog_xmin_age`, PG17/Aurora 주석, `pg_deep_table_bloat` 의 GREATEST/COALESCE 보정)는 **사전 존재 차이이며 손대지 않았다**.

## 7. 남은 한계 (반드시 함께 보고)

1. **DB 미실행**: SQL 의 실제 반환 컬럼명·타입·권한(`pg_stat_subscription_stats`, `pg_stat_replication_slots`, `pg_statistic_ext_data`, `pg_stat_archiver` 조회 권한)·엔진 버전별 컬럼 유무는 검증되지 않았다. 버전 분기는 `to_regclass`/`information_schema.columns`/`query_to_xml` 패턴으로 graceful 처리했으나 **실행 확인은 없다**.
2. **Aurora 제약 미검증**: Aurora PostgreSQL 에서 `pg_stat_archiver`(아카이빙을 엔진이 대행), `archive_mode` 값의 의미는 RDS/자체설치와 다를 수 있다. Aurora 에서는 archiver 메트릭이 무의미할 가능성이 있어 **대시보드 노출 전 실기기 확인 필요**.
3. **`master: true` 범위**: 테이블/TOAST/인덱스 집계는 프로젝트 기존 의미대로 **DSN 이 가리키는 DB 1개** 범위다(기존 설계 유지).
4. **카디널리티 실측 없음**: 라벨 허용목록으로 상한은 묶었으나 실제 시계열 증가량은 측정하지 않았다.
5. **당시 분석과 현재 반영 구분**: 아래 격리 클론 실행 로그는 2026-10-14 기록이다. 현재 저장소 반영은 PRODUCTION `04e1021` / WORKSHOP `edca4dd` 기준이며 실환경 검증은 여전히 별도다.
