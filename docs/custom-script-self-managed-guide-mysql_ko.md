# MySQL(EC2 자체관리형/온프레미스) Self-Managed 모니터링 Custom Script 가이드

> 대상: EC2 자체관리형, 온프레미스, 타 클라우드 MySQL. 관리형 RDS/Aurora의 Database Insights 계층을 그대로 적용하지 않는다.
> 기준: `engine-monitoring-3tier-narrative-mysql_ko.md`, `custom-metrics/COLLECTOR_SYNC_NOTES_ko.md` 및 아래 최종 실제 코드.
> **최종 코드 대조**: 2026-10-15 17:58 KST · PRODUCTION `04e1021be8583772ac37802c93c4c6b8ccb09aa5` · WORKSHOP `edca4dde36fba38ac3733f125a2b2a2ddc7a2772`
> **검증**: 소스·배포 입력 정적 대조 및 오프라인 테스트만 수행. 실제 DB SQL 실행·Exporter 실행·배포·장애 재현·부하/비용 측정은 수행하지 않았다.

## 0. 적용 원칙과 구현·배선 경계

**기본/확장 Exporter에서 의미·단위·차원·집계범위가 동등한 지표를 먼저 수집하고, 남은 운영질문만 Custom으로 보완한다.** 관리형에서도 CW Advanced → Exporter 순으로 수집 우선순위를 정하는 것이 아니다. 기능 비교표에는 AWS와 Exporter의 중복 지원을 모두 인정하지만, 실제 경로는 Exporter 우선으로 CloudWatch API 호출 감소를 목표로 한다. 실제 비용 절감은 미측정이다. Custom 파일이 있다는 이유로 반드시 전부 켜지 않는다.

| 최종 구현 | 기본 배포 입력에 연결된 범위 | 별도 활성화/해석 |
|---|---|---|
| `mysql/{realtime,standard,deep}.yaml` 쿼리 원본 | `scripts/convert-mysql-collectors.py`의 생성물 `mysql/sql-exporter/{realtime,standard,deep}.yaml`을 PRODUCTION `deploy.sh`, WORKSHOP `deploy-all.sh`, `scripts/central-sync.sh`가 참조 | 공식 mysqld_exporter는 임의 Custom YAML을 직접 읽지 않는다. 별도 sql_exporter가 담당. 등급에 따라 사용 tier가 다르며, 코드의 `none`도 sql_exporter에는 realtime 최소값으로 폴백한다 |
| `mysql-nonaws-custom-queries.yaml` 13개 쿼리 | 생성물 `mysql/sql-exporter/nonaws.yaml`은 제공되지만 **기본 tier 배포에서 제외** | sql_exporter collector `mysql_nonaws`의 입력/마운트/target collector 선택을 별도로 연결해야 함. 파일 생성은 배포 활성화가 아님 |
| `mysql/optional-session-diagnostics.sql` | scrape 설정이 아닌 수동 SELECT 파일 | 세션별 wait/현재 SQL, 메모리, GTID 스냅샷. 자동 실행·지속 저장·GTID 비교 기능 없음 |

코드상 기본 주기는 tier `min_interval` 10s/60s/3600s이며 배포 렌더링 설정으로 달라질 수 있다. **nonaws의 현재 `min_interval`은 collector 전체 30s**다. 원본 HR/MR 주석은 쿼리별 스케줄이 아니다. Prometheus scrape 간격과 SQL 재실행 최소 간격을 별도로 확인한다.

`performance_schema=ON`, `setup_consumers`의 current wait/statement, 필요한 instrument의 ENABLED/TIMED, PFS·INNODB_TRX·INNODB_METRICS·sys 접근 권한을 확인한다. 파일 제공은 설정 변경·권한 부여를 자동 수행하지 않는다. 빈 결과·0을 미계측/권한 오류와 구분한다.

## 1. 활성 세션과 트랜잭션 상태: 구현됨, nonaws는 수동 opt-in

DB Load(AAS)가 필요한 경우에도 순간 활성 세션 수를 PI AAS의 완전한 대체라고 부르지 않는다. mysqld_exporter의 `threads_running`은 순간값이다. 동일 요구를 기본/확장 exporter로 충족하면 중복 Custom은 생략하고, 상태별 분해가 필요할 때 아래 구현을 선택한다.

| 원본 쿼리 키 | sql_exporter에 정의된 메트릭명 | 의미 |
|---|---|---|
| `mysql_active_sessions_total` | `mysql_active_sessions_total_active_sessions` | Sleep 제외 foreground 세션 순간 수. `PROCESSLIST_ID != CONNECTION_ID()`로 현재 수집 연결 제외 |
| `mysql_active_sessions_by_state` | `mysql_active_sessions_by_state_session_count` | `wait_state`별 순간 수. 빈/NULL 상태는 `active_unclassified`, CPU 사용 증거가 아님 |
| `mysql_active_transactions_by_state` | `mysql_active_transactions_by_state_tx_count`, `mysql_active_transactions_by_state_max_age_seconds` | RUNNING/LOCK WAIT/ROLLING BACK 등 상태별 TX 수·최장 TX 나이. `max_age_seconds`는 해당 상태에 머문 시간이나 정확한 락 대기 시간이 아님 |

`mysql_active_transactions_active_transactions`는 RUNNING TX만 센다. 활성 세션·활성 TX는 모집단이 다르다. 30초 스냅샷의 시계열 평균을 계산할 수 있으나 짧은 사건 누락과 PI의 샘플 주기·wait 정규화 차이가 남는다.

**교정 범위를 확대하지 않는다.** 위 자기연결 제외·`active_unclassified` 교정은 nonaws에 적용되었다. 기존 tier `mysql_rt_active_sessions_by_state`는 빈 상태를 `CPU`로 분류하는 코드가 남아 있고, `mysql_rt_active_sessions_total`에는 자기연결 제외가 없다. 이 값으로 실제 CPU 사용 또는 PI AAS 동등성을 주장하지 않는다.

## 2. Wait·세션 메모리: 숫자 집계와 수동 원문 분리

- 상시 집계 후보: `mysql_current_waits_waiting_sessions`, `mysql_current_waits_avg_wait_ms`. `END_EVENT_ID IS NULL`인 미완료 wait만 집계하고 현재 수집 연결·Sleep 세션을 제외한다. TIMER_WAIT 미계측과 빈 결과를 정상 무대기로 단정하지 않는다.
- 누적 집계 후보: `mysql_wait_events_by_category_total_count`, `mysql_wait_events_by_category_total_wait_seconds`. wait category는 이벤트 이름의 앞 3개 구간이다. 누적 대기시간에 `rate()`를 적용할 수 있지만 활성 세션 기반 AAS 분해와 동일하지 않다. 기본 확장 `perf_schema.eventswaits`와 같은 의미를 중복 수집하지 않는다.
- **세션 귀속 원문은 수동**: `mysql/optional-session-diagnostics.sql` 첫 SELECT는 현재 wait와 현재 statement를 THREAD_ID로 연결하고 session_id/thread_id/current_sql을 결과로 반환한다(LIMIT 30). 이것은 Prometheus 라벨이 아니며, `events_waits_history`를 자동 병합하는 기능도 없다.
- 메모리 숫자 집계: `mysql_innodb_memory_by_instrument_current_bytes`, `mysql_innodb_memory_by_instrument_high_bytes`는 PFS의 숫자 바이트 컬럼을 사용하고 instrument 상위 20개만 본다. `mysql_innodb_memory_breakdown_undo_history_length`는 **HLL이며 bytes가 아니다**.
- 세션 메모리는 수동 SQL의 `sys.x$memory_by_thread_by_current_bytes` 숫자 뷰를 사용한다(LIMIT 20). 사람이 읽는 KiB 문자열의 formatted sys 뷰를 byte gauge로 내보내지 않는다. 일회성 큰 값만으로 누수를 확정하지 않는다.

SQL 원문·세션 ID를 새 Prometheus 라벨로 추가하지 않는다. 필요한 증거 보존은 마스킹·접근통제·보존기간을 갖춘 별도 저장소 설계 대상이다. 기존 standard의 `mysql_std_scan_overhead_locks`, `mysql_std_readview_holder`는 `conn_id` 라벨이 남아 있으므로, 이번 변경이 전체 세션 라벨 제거를 완료했다고 하지 않는다. LIMIT는 시간에 따른 라벨 누적이나 쿼리 전체 비용의 상한이 아니다.

## 3. 호스트 OS: node_exporter 병행

mysqld_exporter/sql_exporter의 DB 접속만으로 호스트 CPU steal·Swap·디스크 await를 수집할 수 없다. 자체관리 호스트에는 node_exporter를 병행하고 같은 Prometheus/Grafana에서 DB 지표와 교차 분석한다. RDS/Aurora에는 호스트 접근권이 없어 이 방식으로 설치할 수 없으며 관리형 OS 원천은 Enhanced Monitoring 등 별도 경로다. node_exporter 설치·배포가 이번 코드 동기화로 자동 수행되는 것은 아니다.

## 4. GTID 일관성: 스냅샷 조회는 구현, 비교 판정은 별도

수동 파일 마지막 SELECT는 `@@GLOBAL.server_uuid`, `@@GLOBAL.gtid_executed`를 반환한다. **소스/복제본 간 포함관계 비교, 0/1 일치 플래그, 주기 실행, 이력 저장은 구현되어 있지 않다.** GTID 문자열을 metric 라벨로 넣지 않는다. 비교가 필요하면 별도 권한과 토폴로지를 확인하고 샘플 시차·복제 지연을 고려해 외부에서 비교한다. 스냅샷 차이만으로 split-brain을 확정할 수 없다.

수치형 binlog 복제 지연은 mysqld_exporter의 slave_status 경로가 우선이다. Aurora 공유 스토리지 복제/Global Database와 binlog 복제는 다른 메커니즘이므로 지표를 대체하지 않는다.

## 5. 기본 tier에 연결된 심층 집계와 수동 진단

| 항목 | 최종 구현/예시 메트릭 | 경계 |
|---|---|---|
| row lock·MDL | `mysql_rt_lock_wait_edges_edge_count`, `mysql_rt_metadata_lock_pending_pending_count`, `mysql_std_lock_wait_objects_waiting_edges`, `mysql_std_mdl_contention_by_type_lock_count` | 숫자/객체 집계. 가해·피해 SQL 관계와 과거 사건 전문은 별도 수동 진단 |
| Buffer Pool Free/Flush/LRU | `mysql_std_buffer_pool_list_detail_free_buffers`, `mysql_std_buffer_pool_list_detail_pending_flush_lru`, `mysql_std_buffer_pool_list_detail_pending_flush_list` 등 8개 | `innodb_buffer_pool_stats`, `pool_id` 라벨. 8개 값 모두 생성물 매핑 완료, 단위는 원본 페이지/대기 항목 수이며 byte 메모리로 혼동하지 않음 |
| 풀스캔 다이제스트 | `mysql_std_full_table_scan_queries_no_index_used_count`, `mysql_std_full_table_scan_queries_rows_examined_avg` 등 5개 | `sys.x$statements_with_full_table_scans`, `sql_digest`+`schema_name` 라벨. Top20 누적 순위이며 SQL 원문·테이블 귀속은 반환하지 않음 |
| 사용자 귀속·binlog commit sync | `mysql_std_statement_attrib_by_user_*`, `mysql_std_binlog_commit_sync_waits_*` | 누적 count/seconds는 증가율로 분석. 엔진·계측 상태 확인 |
| TX·purge·인덱스/bloat | tier의 TX 상태·long-running·purge 및 deep 추정/후보 쿼리 | 오래된 TX는 ReadView 원인 후보, 미사용 인덱스는 삭제 후보, DATA_FREE 추정은 실제 회수공간 보장 아님 |

`f540193`에서 추가된 buffer/full-scan 원본은 최종 `04e1021`에서 올바른 `queries`/`metrics` 구조와 값별 이름으로 정렬되었다. 과거 `mysql_std_buffer_pool_free_buffers` 또는 `mysql_std_full_table_scan_no_index_used_count` 이름 대신 위 **전체 쿼리 키+컬럼** 이름을 사용한다. 생성물 67개 standard/35개 nonaws 매핑은 오프라인 대조 통과했지만 실제 수신을 확인한 것은 아니다.

남은 경계: 기존 deep `mysql_deep_innodb_ahi_stats`에는 `adaptive_hash_memory` 조회가 남아 있다. nonaws의 메모리 정정이 기존 전체 tier의 메모리 유효성을 보증하지 않는다. 배포 버전에서 존재 여부/NULL 결과를 별도 검증한다.

## 6. 실행계획 원문·이력·회귀

MySQL의 Advanced 실행계획 지원 공백은 self-managed 여부와 무관하다. 기존 온디맨드 EXPLAIN 도구와 digest 실행 통계는 사용할 수 있지만, 계획 지속 캡처·마스킹·서명·이력 비교 UI가 구현된 것은 아니다. `mysql_deep_query_plan_stats`는 statement 통계이며 계획 원문을 생성하지 않는다. 필요 시 승인된 대상의 ANALYZE 없는 `EXPLAIN FORMAT=JSON`을 별도 진단하고, 원문 보존은 Prometheus 라벨이 아닌 별도 저장 경로로 설계한다.

## 7. 적용 순서와 검증 결과

1. 기본/확장 exporter의 실제 활성 collector·단위·라벨·reset을 확인하고 중복 지표를 정리한다.
2. 기존 tier의 등급과 생성물 배선을 확인한다. 부족한 self-managed 집계만 nonaws 30s collector로 수동 연결한다.
3. SQL 원문·세션 메모리·GTID는 수동 파일로 필요할 때 조회한다. 자동 대응·세션 종료는 이 파일의 기능이 아니다.
4. 실제 환경에서는 권한/버전/계측, scrape 오류·빈 결과, 노출 metric 이름과 부하를 확인한 후 운영 적용한다.

두 저장소에서 `python -B scripts/tests/test_collector_matrix_sync.py`와 `python -B scripts/tests/pg_gap_metrics_test.py`가 종료코드 0이었다. 이번 확인은 형식·소스/생성물 매핑·PG 병합 등 **오프라인 검증**이며 DB 실행 성공이나 배포 완료를 뜻하지 않는다.
