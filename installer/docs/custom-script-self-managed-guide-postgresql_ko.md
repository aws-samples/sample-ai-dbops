# PostgreSQL(EC2 자체관리형/온프레미스) Self-Managed 환경 Custom Script 보강 가이드

> 대상: EC2 자체관리형, 온프레미스, 타 클라우드 PostgreSQL. RDS/Aurora의 Standard/Advanced 모드 구분을 그대로 적용하지 않는다.
> 기준: `engine-monitoring-3tier-narrative-postgresql_ko.md`, `custom-metrics/COLLECTOR_SYNC_NOTES_ko.md`, 최종 수집기와 빌더/배포 코드.
> **최종 코드 대조**: 2026-10-15 17:58 KST · PRODUCTION `04e1021be8583772ac37802c93c4c6b8ccb09aa5` · WORKSHOP `edca4dde36fba38ac3733f125a2b2a2ddc7a2772`
> **검증**: 소스·배포 입력 정적 대조 및 오프라인 테스트만 수행. 실제 DB SQL 실행·Exporter 실행·배포·장애 재현·부하/비용 측정은 수행하지 않았다.

## 0. 환경별 전제와 수집 우선순위

**EC2 자체관리 PostgreSQL도 CloudWatch agent 기반 Database Insights 경험을 선택할 수 있다.** 따라서 모든 self-managed에 Database Insights가 전혀 없다는 전제는 사용하지 않는다. `postgresql-nonaws-custom-queries.yaml` 상단도 EC2 agent 경로를 명시한다. 이는 RDS/Aurora Standard/Advanced의 기능·활성화·보존 정책을 그대로 보장하는 의미가 아니다. 온프레미스/타 클라우드에는 이 EC2 지원을 자동 확장하지 않는다. [[1]](https://aws.amazon.com/blogs/database/monitor-self-managed-databases-with-amazon-cloudwatch-database-insights/)

**동등한 의미·단위·차원·집계범위이면 기본/확장 Exporter를 우선한다.** 비율·증가율은 기존 카운터를 PromQL로 계산하고, 그것만을 위해 Custom SQL을 반드시 추가하지 않는다. AWS와 Exporter 양쪽에 가능한 기능은 비교표에 모두 표시한다. AAS·호스트/서비스 고유 지표처럼 동등하지 않은 원천은 별도 유지한다. CloudWatch API 절감은 목표이며 실측 결과가 아니다.

## 1. 최종 구현과 기본 빌드에 연결된 범위

`postgres_exporter --extend.query-path`는 하나의 YAML 입력을 읽는다. `scripts/build-pg-queries.py`가 legacy 2개(`postgresql-nonaws-custom-queries.yaml`, `postgresql-custom-queries.yaml`)와 선택 tier를 병합하고, PRODUCTION `deploy.sh`·WORKSHOP `deploy-all.sh`·`scripts/central-sync.sh`가 이를 참조한다. 파일명 nonaws라고 해서 자동 배포에서 제외되는 MySQL과 다르다.

| 구분 | 최종 상태 | 주기/제약 |
|---|---|---|
| legacy 2개 | **기본 빌드 입력**, `--tiers`와 무관하게 포함 | cache 미설정이면 매 scrape. `none`도 legacy를 남기므로 커스텀 완전 해제와 다름 |
| realtime / standard / deep | 선택 등급의 tier를 병합 | realtime 매 scrape, standard 기본 60s, deep 기본 3600s 캐시. 쿼리의 기존 cache가 우선하며 설정/환경변수로 변경 가능 |
| `optional-pg16-io-fsync.yaml` | 구현됨, **기본 빌드·배포 제외** | PG16+ 확인 후 명시적 병합, cache 60s |
| `optional-pgstattuple-bloat.yaml` | 구현됨, **기본 빌드·배포 제외** | 확장·권한·스캔 비용 확인 후 명시적 병합, cache 86400s |
| `postgresql/ondemand-sql/*.sql` 4개 (2026-10-15 기준 — 2026-10-19 현재 5개, §8.3) | 수동 SELECT 파일, **scrape 대상 아님** | 세션 원문·관계·메모리. 자동 실행·이력 저장·세션 종료 없음 |

최종 병합은 전체 tier 56개, realtime만 선택한 bronze 23개 쿼리다(두 저장소 오프라인 테스트 결과) — **이 수치는 2026-10-15 당시 기록이며 2026-10-19 재측정값은 §8.4 를 따른다.** 중복 **키** 검사는 있으나 의미가 같은 별도 이름의 모든 쿼리 중복을 제거한 것은 아니다. 기존 legacy와 tier의 일부 wait/WAL/SLRU 등은 겹칠 수 있다.

## 2. 호스트 CPU·메모리와 연결

자체관리 호스트는 node_exporter로 CPU·메모리·Swap·디스크를 수집하는 접근을 우선 권장한다. EC2 agent Database Insights를 사용하는 경우에는 실제 호스트 관측 원천과 중복을 조정한다. DB 쿼리만으로 OS CPU·메모리·Swap을 대체할 수 없다.

연결 수는 기본 `pg_stat_database.numbackends` 등으로 얻을 수 있다. 이미 tier에 `pg_rt_sessions_summary_active_sessions`, `pg_rt_sessions_summary_idle_in_transaction`, `pg_rt_sessions_summary_idle_in_transaction_aborted`, `pg_rt_sessions_summary_total_sessions`가 정의되어 있어 상태별 분해가 필요하다고 새 스크립트를 무조건 작성할 필요도 없다. `pg_stat_activity`의 모집단은 애플리케이션 연결만의 수와 다를 수 있으므로 DatabaseConnections와 무조건 동등하게 놓지 않는다.

활성 세션/대기 집계(`pg_rt_active_sessions_by_wait_session_count`)는 순간 스냅샷이다. NULL wait를 `CPU`로 표시하는 기존 분류는 CPU 사용률 측정이 아니며, PI AAS와 동일한 샘플 계약을 갖지 않는다.

## 3. 엔진지표: PromQL 우선, 이미 있는 쿼리의 의미 확인

| 요구 | 권장 경로 | 최종 코드에 있는 보완과 한계 |
|---|---|---|
| 캐시 히트율 | 기본 exporter의 blks_hit/read 카운터에 같은 기간 `rate()`를 적용한 비율 | `pg_rt_database_counters_cache_hit_ratio`도 있지만 통계 reset 이후 누적 비율(0~1)이며 무활동 분모 0에서 1.0 반환. 최근 구간 비율/CW 지표와 자동 동등하지 않음 |
| Deadlocks | `pg_stat_database_deadlocks`에 `rate()`/`increase()` 적용 | tier의 `pg_rt_database_counters_deadlocks`도 있음. 의미가 같으면 중복 Custom을 새로 추가하지 않음 |
| 트랜잭션 처리량 | xact_commit/rollback의 `rate()` | `pg_rt_database_counters_commits`, `_rollbacks`도 누적 카운터. 처리량이 커밋 지연(ms)의 근사치인 것은 아님 |
| 커밋 지연 | 별도 시간 계측 원천 검토 | commit 횟수·WAL sync 시간만으로 CW CommitLatency를 동일하게 재현하지 못함 |
| 체크포인트 | exporter 버전별 지원 확인 후 필요한 경우 기존 버전 분기형 쿼리 | `pg_rt_checkpointer_stats_checkpoints_timed`, `_checkpoints_req`, `_buffers_checkpoint`, `_buffers_clean`, `_maxwritten_clean`, `_buffers_alloc`. PG17+는 `pg_stat_checkpointer`의 num_timed/num_requested/buffers_written, 이전 버전은 bgwriter를 참조. **write_time/sync_time·CheckpointLag를 직접 내보내는 쿼리는 아님** |

이번 동기화는 legacy에 중복 추가됐던 `pg_database_counters`와 무조건 PG17 뷰를 참조하던 `pg_checkpointer_stats`를 제거하고 기존 realtime 쿼리를 유지했다. realtime 제외 등급에서는 해당 tier 보완이 없으므로 기본 exporter 범위를 확인한다. 표의 이름은 설정상 `<쿼리 키>_<값 컬럼>` 조합이며 실제 `/metrics` 응답은 이번에 확인하지 않았다.

## 4. PG16 I/O·bloat·확장 요구조건

- **I/O**: legacy `pg_stat_io`는 reads/writes/hits/evictions 등 기존 값을 이미 조회한다. 새 standard의 전체 중복 `pg_std_io_stats`는 제거됐다. opt-in `pg_opt_io_fsync_fsyncs`와 `pg_opt_io_fsync_fsync_time`은 legacy에 없던 fsync 횟수·시간(ms)만 보완한다. 라벨은 backend_type/object/context, fsyncs가 NULL인 행은 제외한다. 시간 0은 미계측일 수 있어 무부하 확정값이 아니다.
- **중요한 잔존 버전 경계**: 새 opt-in을 분리했어도 빌더는 legacy의 PG16+ `pg_stat_io`를 버전 필터 없이 병합한다. PG15 이하에서 그대로 성공한다고 보증하지 않는다. PG17 분기 수정도 전체 쿼리의 모든 버전 호환 보증이 아니다.
- **bloat**: 기본 deep `pg_deep_table_bloat`는 n_dead_tup 기반 추정(상위 30, n_dead_tup>10000), `pg_deep_index_bloat`는 크기 비율 기반 대리값이다. 물리 실측과 구분한다. 마지막 VACUUM/ANALYZE 경과는 수동·자동 중 최근 시각을 사용하도록 수정됐으며, 양쪽 이력이 NULL이면 SQL의 1970년 대체값으로 매우 큰 경과시간이 될 수 있다. help의 -1 설명만 신뢰하지 않는다.
- **선택 물리 실측**: `pg_opt_pgstattuple_bloat_dead_tuple_percent`, `_dead_tuple_count`, `_dead_tuple_len`, `_table_len`, `_free_space`, `_free_percent`가 구현됐다. `pgstattuple` 설치·EXECUTE 권한(예: pg_stat_scan_tables)을 먼저 확인한다. MATERIALIZED CTE로 영구 일반 테이블 중 relpages 1~131072의 상위 5개를 먼저 고른다. 기본 8KB 기준 1GiB의 **카탈로그 페이지 추정 제한**이며 최신 실제 크기·총 I/O 비용을 보증하지 않는다. cache 86400s는 exporter 캐시이지 영속적인 하루 1회 스케줄 보장이 아니다.
- `pg_stat_statements`의 설치·preload·대상 DB 권한/컬럼 버전, deep의 별도 `pg_wait_sampling` 확장, PG13+ SLRU/공유 메모리 뷰를 확인한다. 샘플 count는 그대로 AAS가 아니다. 논리 복제 오류 뷰는 PG15+, 논리 디코딩 통계는 PG14+, confl_* 충돌 컬럼은 PG18+ 차이가 있으며 미지원·NULL·0을 구분한다.

## 5. 세션·블로킹·백엔드 메모리: 구현된 수동 파일

| 파일 (`custom-metrics/postgresql/ondemand-sql/`) | 결과와 경계 |
|---|---|
| `active-sessions-detail.sql` | client backend의 현재 활성 세션/SQL 앞 300자, 자기 연결 제외, LIMIT 50. 짧은 사건 누락 가능 |
| `blocking-chain-detail.sql` | 직접 blocked↔blocking 관계와 SQL 앞 200자, LIMIT 50. 자동 재귀 이력 그래프 아님. query_start 기반 시간은 정확한 락 대기 시간 아님 |
| `idle-in-transaction-detail.sql` | idle/aborted 포함, backend_xmin·TX 나이·idle 지속시간·직전 SQL 앞 300자, LIMIT 50. 마지막 SQL을 현재 실행 SQL로 오해하지 않음 |
| `backend-memory-contexts.sql` | PG14+ 공통 컬럼의 현재 접속 백엔드 메모리, LIMIT 30. 다른 backend를 조회하지 않으며 로그 출력 함수도 호출하지 않음 |

다른 사용자의 SQL을 보려면 pg_read_all_stats 등 적절한 권한이 필요하다. **SQL 원문·PID·계획 JSON은 Prometheus 라벨로 저장하지 않는다.** 수동 파일은 수집기가 아니며 이력을 자동 남기지 않는다. 별도 보존 시 마스킹·접근통제를 적용한다.

## 6. 실행계획 원문·이력·회귀 비교

Aurora PG의 조건부 Advanced 계획 지원과 RDS PG·EC2 agent의 지원범위는 따로 확인한다. 기본/확장 postgres_exporter의 statement 통계만으로 계획 원문을 생성할 수 없다.

self-managed에서는 온디맨드 `EXPLAIN (FORMAT JSON)` 또는 승인된 `auto_explain` 로깅을 선택할 수 있다. **auto_explain 로그 파서·영속 저장·이력 diff/UI는 이번 최종 수집기에 구현·배선된 기능이 아니라 별도 설계 후보**다. 로컬 로그를 CloudWatch Logs로 별도 전달할 수도 있으므로 “self-managed에는 Logs export가 없다”거나 “auto_explain만 유일한 방법”이라고 하지 않는다. 계획/SQL 전문은 파일·객체/문서 저장소 등 별도 통제 경로에 보존하며 시계열 라벨로 적재하지 않는다. EXPLAIN ANALYZE는 실제 실행을 수반하므로 별도 승인·비용 검토 대상이다.

## 7. 복제·슬롯과 최종 확인

기본 exporter의 replication/replication_slot/wal 수집이 요구를 충족하면 우선 사용한다. `pg_std_slot_wal_status_slot_count`, `pg_std_slot_retention_summary_*`는 이미 구현된 상태/위험 집계이며 필요 시 보완한다. `safe_wal_size`는 WAL 보존 여유이지 디스크 free bytes가 아니다. `inactive` 또는 원천 미지원값만으로 슬롯 삭제를 결정하지 않는다. Aurora 공유 스토리지/Global Database와 일반 스트리밍 복제 지표는 동등하지 않다.

두 저장소에서 `python -B scripts/tests/test_collector_matrix_sync.py`, `python -B scripts/tests/pg_gap_metrics_test.py` 모두 종료코드 0. YAML 구조·병합·신규 11종 등 오프라인 결과다. 실제 적용 전 버전/확장/권한, 각 grade에 남는 legacy, 실제 metric 이름·오류·단위, 조회 부하를 별도 확인해야 한다.

## 8. (2026-10-19 추가) PG 공식 통계 뷰 공백 보완분과 self-managed 전제

> **상태: 잠정(INTERIM) 보완분 — 최종 감사 완료가 아니다.** 2026-10-19 공식 PDF(PostgreSQL 17.10, 3075쪽)와 현행 소스(YAML/SQL 원문) 대조의 1차 결과이며, 후속 회차에서 항목이 추가·정정될 수 있다. 버전 표기는 **PG17.10 공식 매뉴얼을 기준선**으로 하고 PG18 신설·제거 필드만 'PG18+' 로 따로 적는다(실측 예: PG17 매뉴얼 본문에 `op_bytes`·`pg_stat_recovery_prefetch`·`pg_stat_progress_copy`·`pg_stat_progress_basebackup`·`pg_stat_gssapi`·`pg_statio_all_sequences` 는 존재하고, `read_bytes`/`write_bytes`/`extend_bytes` 와 `parallel_workers_launched` 는 **등장하지 않는다** = PG18 신설).


> §1 의 "전체 tier 56개 / bronze 23개"와 §7 의 테스트 결과는 **2026-10-15 당시 수치(역사적 기록)** 다.
> 2026-10-19 오프라인 재측정값은 아래 §8.4 로 갱신한다. 실 DB·Exporter 실행·배포·부하 측정은 이번에도 **하지 않았다.**

### 8.1 신규 기본 수집 6건 (Custom ○ = 필요하여 실제 수집·배선)

| 쿼리 키 (tier) | 원천 / 버전 | master · cache · 라벨 | self-managed 관점의 쓸모와 경계 |
|---|---|---|---|
| `pg_std_subscription_workers` (standard) | `pg_stat_subscription`(PG10+) | `master: true` · 60s · 라벨 없음 | 논리 복제 워커 수·최근 메시지 수신 경과. **이 뷰는 공유 카탈로그 `pg_subscription` 과 조인하며 `subdbid` 필터가 없어 클러스터 전체 범위다** → 접속 DB 기준으로 좁혀진다고 보지 않으며 `database` 라벨도 붙이지 않는다. `max_message_receipt_age_seconds` 는 메인 워커만 대상(PG16+ `leader_pid` 가 있는 병렬 apply 워커 제외)이고 **apply 지연이 아니다**. 비활성 구독도 `main_workers_not_running` 에 포함되므로 단독 경보 금지 |
| `pg_std_recovery_prefetch` (standard) | `pg_stat_recovery_prefetch`(PG15+) | `master: true` · 60s · 라벨 `prefetch_mode` (metric definitions 13개 = GAUGE 7 + COUNTER 6) | 자체 구축 스트리밍 스탠바이의 WAL 재생이 프리페치로 커버되는지. 프라이머리·PG14 이하에서는 `applicable=0` 이고 COUNTER 6개는 SQL NULL → exporter v0.16 에서 **NaN 으로 노출**(시계열 소멸 아님). Aurora 스토리지 재생과 의미가 다르다 |
| `pg_std_connection_security` (standard) | `pg_stat_activity`+`pg_stat_ssl`(PG9.5+)+`pg_stat_gssapi`(PG12+) | `master: true` · 300s · 라벨 `backend_type` (GAUGE metric definitions 8개) | 평문·구버전 TLS·GSS 암호화 접속 분포. 자체 관리 환경은 TLS 설정이 수작업이라 공백이 크다. `ssl IS NULL` 은 **가시성 없음**이며 평문으로 세지 않는다(`tls_visibility_unknown`). 로컬 유닉스 소켓도 `non_tls_connections` 에 들어가므로 자동으로 "비보안"이 아니다. **GSSAPI 는 self-managed 전용 기능이 아니다** — RDS for PostgreSQL 도 Kerberos/GSSAPI 인증을 지원하므로 "RDS 에 GSSAPI 가 없다"는 전제는 쓰지 않는다 |
| `pg_std_catalog_health` (standard) | `pg_stat_sys_tables`·`pg_stat_sys_indexes`·`pg_statio_sys_tables`·`pg_statio_sys_indexes` | `master: false` · 300s · 라벨 `database` | 카탈로그 자체의 dead tuple·I/O. DDL 이 잦은 환경에서 `pg_stat_user_*` 로는 구조적으로 보이지 않던 영역이다. 카탈로그 통계는 **DB 범위**라 DB별로 접속해야 하며, 누적값이지만 reset·DDL 로 감소할 수 있어 **GAUGE 로 선언**(`rate()` 전제 금지) |
| `pg_deep_sequence_io` (deep) | `pg_statio_all_sequences` | `master: false` · 3600s · 라벨 `database`,`scope` | 시퀀스 블록 읽기/히트. `scope` 는 `user`/`system` 2값 고정이며 시퀀스 이름 라벨은 만들지 않는다. **`nextval` 호출 수나 시퀀스 캐시 적중률이 아니다.** 시퀀스가 없는 scope 는 행 자체가 없다 |
| `pg_deep_fk_topology` (deep) | `pg_constraint`(`contype='f' AND conparentid=0`) | `master: false` · 3600s · 라벨 `database` | FK 의존 규모(참조 무결성 검사 잠금 조사용 배경값). 루트 FK 만 세고 파티션 자식 복사본은 제외. **경합의 증거가 아니라 토폴로지**이며 FK 삭제 권고는 없다 |

권한: 위 6건은 모두 읽기 전용 표준 뷰/카탈로그 조회다. 단, `pg_stat_ssl`·`pg_stat_gssapi`·`pg_stat_subscription` 의 일부 컬럼은 권한이 없으면 NULL 로 보인다(그래서 `tls_visibility_unknown`, `workers_without_receipt_timestamp` 를 분리해 노출한다). `pg_monitor`/`pg_read_all_stats` 부여 여부를 환경별로 확인한다. `create-monitoring-user.sh` 의 GRANT 변경은 이 보완에 필요하지 않다.

### 8.2 기존 행 확장 — `pg_std_maintenance_progress`

CREATE INDEX/ANALYZE/CLUSTER 9개 정의에 COPY(`pg_stat_progress_copy`, PG14+) 7개와 basebackup(`pg_stat_progress_basebackup`, PG13+) 7개가 더해져 **GAUGE metric definitions 23개**가 됐다(라벨 없음, 캐시 60초 유지). (metric definitions 기준이며 실제 시계열 수는 라벨 카디널리티에 따라 달라진다). `copy_bytes_processed`·`basebackup_bytes_streamed` 는 **현재 실행 중인 작업들의 스냅샷 합이며 누적 카운터가 아니다**(작업 종료 시 감소). `bytes_total`/`backup_total` 이 없는 작업은 `*_unknown_total` 로 분리하고 비율에서 제외한다(진행률 0% 로 오해 금지, 산출 불가 시 `-1`). `basebackup_running` 은 **스트리밍 `BASE_BACKUP` 세션 수이며 RDS/Aurora 관리형 스냅샷 진행률이 아니다** — 자체 관리 환경의 `pg_basebackup`/백업 도구 추적에만 쓴다.

### 8.3 opt-in · 온디맨드 추가분 (Custom □ = 필요하나 부하 예상 → 명시 활성화)

| 추가분 | 상태 | 경계 |
|---|---|---|
| `optional-pg-function-stats.yaml` / `pg_opt_function_stats` | 구현 완료, **기본 빌드·배포 제외**. `--optional pg-function-stats` 또는 `PG_OPTIONAL_QUERIES` | `master: false` · cache 300s · 라벨 `database`,`tracking_mode`. 원천 `pg_stat_user_functions` 는 `track_functions≠none` 일 때만 채워지고, **그 설정을 켜는 비용이 애플리케이션 실행 경로에 붙는다. 이 파일은 설정을 바꾸지 않는다.** `tracking_enabled`/`tracking_mode` 는 수집 세션이 보는 값일 뿐이며, `total_seconds` 는 중첩 호출에서 중복 계상될 수 있다(`self_seconds` 와 구분). 설정을 끈 뒤에도 과거 통계가 남을 수 있다 |
| `ondemand-sql/fk-topology-detail.sql` | 수동 SELECT 5번째 파일, **scrape 대상 아님** | child/parent 스키마·테이블별 FK 수와 `not_validated` 수, `LIMIT 50`. **`LIMIT` 은 출력 상한이며 카탈로그 스캔 비용 상한이 아니다.** 쓰기·자동 조치·FK 삭제 권고 없음 |

§1 표의 "`optional-pg16-io-fsync` / `optional-pgstattuple-bloat` 2건"과 "`ondemand-sql/*.sql` 4개"는 작성 당시 기준이다. 2026-10-19 실측 기준 opt-in 파일은 **5개**(`pg-buffercache`, `pg-function-stats`, `pg-visibility`, `pg16-io-fsync`, `pgstattuple-bloat`), 온디맨드 수동 SQL 은 **5개**다.

### 8.4 2026-10-19 오프라인 재측정 (DB 미접속)

| 항목 | 값 |
|---|---|
| 기본 빌드(legacy + 전체 tier) | **PRODUCTION 59건 / WORKSHOP 59건 (양 repo 동일)**. 등급별 bronze 19 / silver 45 / gold 59 도 양 repo 동일. `pg_std_vacuum_horizon_session_cohort` 는 **Production 에도 추가되어 WORKSHOP 전용이 아니다** |
| `--tiers realtime`(bronze) | 양 저장소 **19건** (legacy 17 + realtime 6 − 동일 SQL 중복 4) |
| opt-in 파일 | **5개** (`--list-optional`) |
| 신규 6건 포함 / opt-in 미포함 | 기본 빌드에 6건 전부 포함, `pg_opt_function_stats` 미포함 확인 |
| 테스트(`python3 -B`) | `pg_gap_metrics_test.py`·`pg_stats_extensions_test.py`·`pg_exporter_options_test.py` 양 저장소 exit 0. `pg_version_compat_test.py` 는 1차 exit 1(FAIL 1건: `pg_opt_function_stats` 건수 상한 가드 없음) → **테스트 오탐(`GROUP BY` 없는 단일행 집계 분류 오류)으로 판정·수정 후 재실행 양 저장소 exit 0** |

E+ 경계 정정: postgres_exporter v0.16.0 의 **기본 활성** 컬렉터에 `statio_user_tables` 가 포함되므로 이는 E0 다. `statio_user_indexes` 와 `stat_wal_receiver` 는 **opt-in 컬렉터 플래그(E+)** 이며 신규 Custom 이 아니다. `stat_wal_receiver` 배선은 담당자가 `PG_ENABLE_WAL_RECEIVER`(기본 **false**) 검증 후 `--collector.stat_wal_receiver`/`--no-collector.stat_wal_receiver` 를 주입하도록 작업 완료를 보고했다(`auto-discovery/discovery.sh:528-539` 직접 확인). legacy `pg_stat_io` 바이트 환산(**PG16/17 = `reads`×`op_bytes`, PG18 = `op_bytes` 제거·`read_bytes`/`write_bytes`/`extend_bytes` 신설**)과 extend 전용 행·nullable 처리 보정은 **다른 담당자 진행 중**이라 완료로 인용하지 않는다.

NULL 표기 규약: `*_supported`/`applicable`=0 은 뷰·권한 부재(쿼리 실패 아님), `-1` 은 명시적 산출 불가 대체값, SQL NULL 은 exporter v0.16 `util.go` `dbToFloat64(nil)` → **NaN 으로 노출**(시계열 소멸이 아님), 행 없음은 시계열 자체가 없음이다. 공식 통계 뷰·컬럼의 전수 커버리지는 주장하지 않는다.
