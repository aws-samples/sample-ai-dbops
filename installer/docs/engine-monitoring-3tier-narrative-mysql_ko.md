# MySQL 모니터링 3단계 강화 서사: AWS 기본 → +Exporter → +커스텀

> **최종 코드 대조**: 2026-10-15 17:59 KST · PRODUCTION `04e1021` · WORKSHOP `edca4dd` (MySQL 선행 `f540193` 포함). 소스·설정 및 오프라인 검증 기준이며 운영 수집·배포 완료를 뜻하지 않는다.

> **대상**: Aurora MySQL, RDS for MySQL, EC2/온프레미스 MySQL
> **작성일**: 2026-09-27 · **현행화**: 2026-10-15
> **목적**: MySQL 모니터링을 세 단계로 누적 강화하며, 각 단계에서 (1) 어떤 상황을 감지·진단할 수 있게 되는가, (2) 무엇을 아직 못 보는가를 서술한다.
> **구성**: ① AWS 기본 모니터링(CloudWatch Database Insights) → ② +기본 Prometheus Exporter(mysqld_exporter) → ③ +커스텀 스크립트(표준 시스템 뷰 기반)

세 단계는 서로를 대체하지 않고 **누적**된다. 아래에서 각 단계가 이전 단계의 사각지대를 어떻게 메우는지를 "감지 가능해지는 상황" 관점으로 정리한다.

---

## 2026-10-15 판독 기준과 수집 원칙

이 문서는 **수집 가능한 원천**, **현재 저장소에 정의된 쿼리**, **운영 환경에서 실제 수신한 데이터**를 구분한다. 이번 검증은 공식 문서·공개 코드·로컬 YAML의 정적 대조이며 실제 배포·DB 실행·부하/비용 측정을 하지 않았다. 뒤의 관측 목록에는 온디맨드 진단 가능 항목도 포함되므로, 모든 항목이 현재 숫자 메트릭으로 상시 저장된다는 뜻은 아니다.

- **기능표는 중복 지원을 모두 표시한다.** 실제 수집에서는 의미·단위·차원·집계·측정범위가 동등한 지표를 **DB 직접 접속형 Exporter로 우선 수집**해 CloudWatch API 호출을 줄인다. YACE는 CloudWatch API를 호출하므로 같은 절감 논리를 적용하지 않는다. AAS·AWS 호스트·서비스 고유 지표는 별도 유지한다.
- CloudWatch 서비스 메트릭, Enhanced Monitoring, Database Insights Standard/Advanced는 소스·활성화·요금이 다른 계층이다. 통합 화면이 있다는 이유로 모두 무료 또는 자동 활성이라고 하지 않는다. 일반 DB exporter와 RDS 호스트 OS 관측도 구분한다.
- **숫자 집계 / 온디맨드 전문 / 전문의 지속 저장·검색 UI**는 서로 다른 기능이다. SQL·세션 ID·플랜 JSON을 무제한 Prometheus label로 저장하지 않는다. 수집하지 않은 과거 사건은 복원할 수 없다.
- 표의 기본/옵션은 collector 버전과 실제 실행 플래그에 따라 다르다. SQL 그룹 키와 최종 `/metrics` 이름도 다를 수 있다. 주기는 예시이며 scrape·캐시·DB 쿼리 실행 간격을 각각 확인한다.
- 이후의 '보강'은 앞 단계나 상용 제품에 기능이 없다는 뜻이 아니다. 상세 상용 비교와 근거는 `db-monitoring-platform-comparison_ko.md`, `db-monitoring-collector-sources_ko.md`를 따른다.

### AWS 기능 범위 확인

Aurora/RDS MySQL은 DB Load·Top SQL·wait 분석을 제공한다. Aurora의 HLL/purge 관련 지표도 이미 AWS 원천에 있다. 현행 Advanced 전용 lock/plan 지원표에는 MySQL이 포함되지 않는다. CloudWatch Logs로 내보낸 데드락·슬로우 로그는 별도 설정에 따른 경로이며, 메트릭 카운터와 전문 보존을 구분한다.

근거: [[AWS]](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Database-Insights.html)


## 1단계: AWS 기본 모니터링으로 가능한 것

AWS 기본 모니터링은 **① CloudWatch 기본 메트릭 + ② CloudWatch Database Insights(Performance Insights 통합) + ③ Enhanced Monitoring** 세 축이 하나로 묶인 관리형 서비스다. DB에 접속하거나 에이전트를 별도 설치하지 않아도 AWS 관리 영역에서 수집되며, 수집 주기는 AWS가 관리한다(대부분 60초, Performance Insights의 DB Load는 1초, Enhanced Monitoring은 1~60초 설정).

### 1.1 감지·진단 가능한 범주

| 모니터링 범주 | 감지 가능한 상황 | 사용 지표 |
|---|---|---|
| **부하 추세 (DB Load / AAS)** | 특정 시점에 평균 활성 세션이 vCPU 수를 초과하는 구간을 식별(단, AAS가 vCPU를 넘었다는 사실만으로 CPU 포화를 확정할 수는 없다: I/O·락 등 비CPU 대기도 AAS에 포함되므로 Wait Event 분해로 실제 대기 원인을 추가 확인해야 한다) | Database Insights DB Load (Average Active Sessions) |
| **Top SQL** | 부하 상위 SQL을 digest 단위로 지목, 실행 횟수·평균 지연·행수 확인 | Database Insights Top SQL (digest) |
| **Wait Event 상위** | 세션이 무엇을 기다리는지(I/O·락·mutex·조건변수) 대기 이벤트별 분해 | Database Insights Wait Events (~39종) |
| **CPU / 메모리** | CPU 포화, 가용 메모리 소진, 스왑 발생 | CPUUtilization, FreeableMemory, SwapUsage |
| **연결** | 커넥션 급증·포화, 로그인 실패 급증 | DatabaseConnections, LoginFailures |
| **I/O·스토리지** | 읽기/쓰기 IOPS·지연 급등, 스토리지 소진 | Read/WriteIOPS, Read/WriteLatency, FreeStorageSpace, VolumeBytesUsed |
| **복제 지연** | Reader 지연 급증 | AuroraReplicaLag (Aurora), 인스턴스 복제 지표 |
| **캐시 효율** | 버퍼 캐시·결과셋 캐시 적중률 저하 | BufferCacheHitRatio, ResultSetCacheHitRatio |
| **락·데드락(요약 수준)** | 차단 트랜잭션·데드락 발생 추세, 행 락 대기 시간 | BlockedTransactions, Deadlocks, RowLockTime |
| **Undo/Purge(요약)** | Undo 히스토리 누적, purge 진행 경계 | RollbackSegmentHistoryListLength(HLL), PurgeBoundary/FinishedPoint |
| **OS / 호스트 레벨** | CPU steal, 디스크 await, 프로세스별 자원, load average: 에이전트가 OS 레벨을 직접 수집 | Enhanced Monitoring (cpuUtilization, memory, diskIO, fileSys, loadAverageMinute, processList, swap) |
| **메모리 건강 / OOM (Aurora v3)** | OOM 회피 활동, 메모리 압박 상태 | AuroraMemoryHealthState |
| **로그** | 슬로우 쿼리·에러·감사 로그 이벤트 | CloudWatch Logs (slowquery, error, audit) |

### 1.2 이 단계의 강점

- **DB Load(AAS) + Wait Event 기반 Top SQL**: "지금 부하가 무엇 때문인가"를 대기 이벤트·SQL·호스트·사용자 차원으로 분해하는 강력한 분석. AWS가 이미 제공하는 핵심 분석이며, 다른 제품의 유사 분석과 실제 범위를 비교한다.
- **OS 레벨 관측(Enhanced Monitoring)**: CPU steal, 디스크 await, 프로세스별 자원까지 DB 접속 없이 확보. Exporter로는 불가하며 node_exporter 별도 배포가 필요한 영역이다.
- 에이전트·DB 접속 불필요(관리형), 통합 대시보드·알람 제공.

### 1.3 이 단계의 한계 (무엇을 못 보는가)

- **락 블로킹 체인 부재**: BlockedTransactions·Deadlocks는 "몇 건인가"만 보여줄 뿐, **누가 누구를 막는가(가해자↔피해자)**를 알 수 없다.
- **데드락 메트릭은 전문이 아니다**: 로그 설정·CloudWatch Logs export로 확보하는 전문과 카운터를 분리한다. 모든 사건이 자동 보존된다고 가정하지 않는다.
- **InnoDB 내부 카운터 세밀도 부족**: innodb_metrics 수준의 세밀한 엔진 내부 지표(세마포어 경합, checkpoint age, LRU/Free 리스트 등)는 제공되지 않는다.
- **스키마 관점 부재**: 미사용·중복 인덱스, 테이블 bloat, 풀스캔 유발 쿼리 등 튜닝 대상 식별 불가.
- **수집 주기는 메트릭 종류별로 다르며 전부 고정은 아니다**: CloudWatch 기본 메트릭과 Database Insights DB Load(AAS)는 각각 60초/1초로 사용자가 바꿀 수 없지만, Enhanced Monitoring은 1~60초 사이에서 사용자가 수집 주기를 설정할 수 있다(CW/PI/EM을 하나로 묶어 '전부 조정 불가'라고 서술하지 않는다). 다만 AWS가 정의한 메트릭 항목 자체를 사용자가 추가·확장할 수는 없다.

---

## 2단계: +기본 Prometheus Exporter(mysqld_exporter) 추가 시 강화되는 영역

mysqld_exporter는 DB에 접속해 `SHOW GLOBAL STATUS`·`SHOW GLOBAL VARIABLES`·`information_schema`·`performance_schema`를 쿼리하여 Prometheus 형식으로 노출한다. collector 단위로 on/off하며, v0.16.0 README 기준 기본 활성 collector는 `global_status`, `global_variables`, `slave_status`다. 나머지는 내장 opt-in과 커스텀 SQL을 구분한다.

### 2.1 AWS 기본에서 못 보던 것 → Exporter로 이제 보이는 것

기본 활성 `global_status`/`global_variables` collector만으로도 AWS 기본이 요약 수준으로만 다루던 **엔진 내부 카운터의 원자료**가 세밀하게 드러난다.

| 강화 영역 | 구체 메트릭 | 진단 가능해지는 상황 |
|---|---|---|
| **InnoDB 행 연산 상세** | `mysql_global_status_innodb_rows_read/inserted/updated/deleted` | DML 부하의 종류별 분해, read-heavy vs write-heavy 판별 |
| **InnoDB I/O 상세** | `innodb_data_reads/writes/read/written`, `innodb_data_fsyncs` | 엔진 레벨 물리 I/O·fsync 부하 추적 |
| **버퍼풀 페이지 상세** | `innodb_buffer_pool_pages_data/dirty/free/flushed`, `read_requests`, `reads` | dirty page 비율, 디스크 직접 읽기 급증(캐시 미스) 감지 |
| **Redo/로그 활동** | `innodb_log_waits`, `innodb_log_writes`, `innodb_os_log_fsyncs` | redo 버퍼 부족(log_waits), 로그 flush 빈도 |
| **행 락 카운터** | `innodb_row_lock_current_waits`, `innodb_row_lock_time`, `innodb_row_lock_waits` | 행 락 대기 규모·누적 시간 추세 |
| **임시테이블·정렬** | `created_tmp_disk_tables`, `created_tmp_files`, `sort_merge_passes`, `sort_scan` | 디스크 임시테이블 유발·정렬 부하 |
| **스캔 유형** | `select_full_join`, `select_scan`, `select_range` | 풀조인·풀스캔 발생 추세(집계 수준) |
| **캐시 효율** | `threads_created/cached`, `table_open_cache_hits/misses/overflows` | 스레드 캐시·테이블 오픈 캐시 효율 |
| **연결·처리량** | `threads_connected/running`, `max_used_connections`, `questions`, `commands_total{command=...}` | QPS/TPS, 문장 유형별 처리량, 커넥션 포화 |
| **복제·GTID** | `slave_status`(seconds_behind_master) | 복제 지연. (`gtid_executed`는 GTID 셋을 나타내는 **문자열** 값이라 Prometheus gauge로는 직접 노출되지 않는다: mysqld_exporter가 수치형 메트릭으로 변환해 주지 않으므로 GTID 일관성 확인은 이 표의 범위에서 제외) |
| **고빈도 수집** | Prometheus scrape_interval 자유 조정 | 초 단위 고빈도로 급변 구간 포착(주기 사용자 제어) |

### 2.2 옵션 collector 활성 시 추가로 강화되는 것

기본 활성만으로는 부족하며, 유의미한 관측에는 아래 옵션 collector 활성이 실질적으로 필요하다.

| 옵션 collector | 진단 가능해지는 상황 |
|---|---|
| `info_schema.innodb_metrics` | InnoDB 내부 카운터 세밀도(redo, lock, buffer, purge 등 다수) |
| `perf_schema.eventsstatements` | 문장 다이제스트별 통계(Top SQL 유사) |
| `perf_schema.tableiowaits` / `indexiowaits` | 테이블·인덱스별 I/O 대기 |
| `perf_schema.eventswaits` | 대기 이벤트별 집계 |
| `info_schema.processlist` | 세션 상태·명령별 집계 |
| `info_schema.tables` | 테이블별 크기/행수(부하 주의) |

### 2.3 Exporter의 핵심 가치와 여전히 남는 한계

**핵심 가치**
- InnoDB 내부 카운터의 세밀한 원자료 확보(AWS 기본이 요약만 하던 영역).
- 수집 주기를 초 단위까지 자유 조정, Grafana/PromQL 생태계 통합, 멀티 엔진 통합 관측.
- 벤더·환경 독립(온프레미스/EC2/타 클라우드 동일 방식): **CloudWatch Database Insights 미지원 환경에서 1단계를 대체**하는 것이 핵심 역할.

**여전히 남는 한계**
- **OS 레벨 메트릭 없음**: node_exporter로 보완 가능하나 **RDS/Aurora는 관리형 호스트라 OS 접근 권한이 없어 node_exporter를 설치할 수 없다**: 이 보완은 EC2/온프레미스 자체관리 MySQL에만 적용되며, RDS/Aurora의 OS 레벨 공백은 Enhanced Monitoring으로만 메울 수 있다.
- **락 블로킹 체인·데드락 전문 여전히 불가**: 카운터(집계)만 제공, "누가 누구를 막는가"·양쪽 SQL은 못 봄.
- **DB Load(AAS) 개념 없음**: Wait Event 기반 세션 프로파일링은 perf_schema 옵션 활성이 필요하고, AAS로 정규화된 관점은 여전히 부재.
- **개별 세션·트랜잭션 상세 부재**: processlist는 집계만, `innodb_trx`의 트랜잭션 나이·잠금 행수·idle-in-transaction 등 개별 진단은 불가.
- **스키마 튜닝 관점 부재**: 미사용/중복 인덱스, bloat 등은 기본 제공 collector로 다루지 못함.

---

## 3단계: +커스텀 스크립트 추가 시 강화되는 영역

커스텀 스크립트는 `performance_schema`·`information_schema`·`SHOW ENGINE INNODB STATUS`·`sys` 스키마를 조합한 쿼리로, **AWS 기본과 Exporter 둘 다에서 못 보던** MySQL·InnoDB 고유의 심층 관측을 채운다. 모두 MySQL/InnoDB **표준 시스템 뷰·공식 명령**만 사용한다.

### 3.1 커스텀 보강 및 온디맨드 진단

| 고유 관측 | 데이터 소스 | 비로소 진단 가능해지는 상황 |
|---|---|---|
| **Lock 블로킹 체인(가해자↔피해자)** | `performance_schema.data_lock_waits` + `information_schema.innodb_trx` | 어떤 트랜잭션이 어떤 트랜잭션을 막는지, 차단자의 나이·SQL까지 지목 |
| **최근 데드락 전문(양쪽 SQL)** | `SHOW ENGINE INNODB STATUS` (LATEST DETECTED DEADLOCK) | 과거 데드락의 양쪽 트랜잭션·SQL·락 원인 규명 |
| **락 종류별 분포 / Gap·Next-Key·Insert Intention Lock 상세** | `performance_schema.data_locks` (LOCK_MODE) | 팬텀 방지 락이 어디에 걸려 경합을 일으키는지 상세 파악 |
| **메타데이터 락(MDL)** | `performance_schema.metadata_locks` | DDL이 막히는 원인(MDL PENDING) 식별 |
| **SQL 문별 획득 잠금 레벨(스캔 경로)** | `information_schema.innodb_trx` (trx_rows_locked) | 과잉 스캔으로 불필요하게 많은 행을 잠그는 쿼리 식별 |
| **활성 ReadView 최장 보유 트랜잭션** | `information_schema.innodb_trx` | HLL 증가·purge 지연의 **원인 후보 트랜잭션** 식별(언두형 MVCC 스냅샷 홀더) |
| **Idle-in-transaction 세션** | `information_schema.innodb_trx` + `processlist` | 커밋 안 한 채 방치된 트랜잭션(락·HLL 원인) 포착 |
| **활성 트랜잭션 상세 / 상태 분포** | `information_schema.innodb_trx` | 트랜잭션 나이·수정 행·격리수준, LOCK WAIT 다수·롱런 조기 감지 |
| **KILL 대상 세션 식별 + rds_kill** | `information_schema.innodb_trx` + `processlist` | 문제 세션을 특정해 종료 대상으로 지목 |
| **Undo/Purge 지연 상세** | `information_schema.innodb_metrics` (trx_rseg_history_len, purge_* 계열) | purge가 워크로드를 못 따라가는 정체 규명 |
| **Buffer Pool LRU/Free/Flush 리스트** | `information_schema.innodb_buffer_pool_stats`, `mysql_std_buffer_pool_list_detail` | standard 원본과 sql_exporter 생성물의 8개 값 매핑 구현. free/dirty/old 페이지와 pending flush/read를 교차 확인하며 압박 원인을 추가 진단 |
| **버퍼풀 페이지 분포(테이블별)** | `information_schema.innodb_buffer_page` | 무엇이 버퍼풀을 점유하는지(무거움) |
| **Redo Log 용량 / Checkpoint Age** | `information_schema.innodb_metrics` (log_lsn_checkpoint_age 등) | checkpoint age가 redo 용량에 근접 → async flush 성능 급락 위험 |
| **InnoDB 세마포어/mutex 경합 상세** | `SHOW ENGINE INNODB STATUS` (SEMAPHORES) | mutex spin round·OS wait 경합 규명 |
| **미사용 인덱스 / 중복 인덱스** | `sys.schema_unused_indexes` / `sys.schema_redundant_indexes` | 삭제 **후보** 식별(이 뷰들은 모니터링 시작 이후의 관측 기간만 반영하므로, 드물게만 쓰이는 배치·연말정산성 쿼리가 그 사이 안 걸렸을 수 있다: 실제 삭제는 더 긴 기간의 사용 이력 확인 등 추가 검증이 필요하며, 이 뷰 하나만으로 안전한 삭제를 보증하지 않는다) |
| **풀스캔 다이제스트 / PK 없는 테이블 진단** | `mysql_std_full_table_scan_queries`는 `sys.x$statements_with_full_table_scans`; PK 점검은 별도 information_schema 조회 | standard는 `sql_digest`+`schema_name`별 누적 상위 20개 수치만 수집. SQL 원문·해당 테이블/PK 부재를 이 쿼리가 자동 특정하지는 않음 |
| **테이블 크기·bloat·파티션·Auto-increment 소진** | `information_schema.tables` / `partitions` / `columns` | 용량 추세, 단편화(OPTIMIZE 대상), PK 소진 경고 |
| **실행특성 회귀(rows_examined 급증)** | `events_statements_summary_by_digest` 추세 | 실행계획 회귀로 스캔 폭증하는 쿼리 저부하 감시 |
| **세션별 메모리 / Wait·SQL 원문** | `mysql/optional-session-diagnostics.sql`: `sys.x$memory_by_thread_by_current_bytes`, PFS current wait/statement | 수동 SELECT 파일 구현. 현재 수집 연결 제외·미완료 wait 한정. 원문/세션 ID는 Prometheus 라벨로 추가하지 않으며 누수는 반복 관측 필요 |

### 3.2 수집 주기 tier 조정

커스텀 스크립트는 부하 등급에 따라 **3단계 tier로 수집 주기를 조정**할 수 있다.

| Tier | 주기 | 대표 항목 |
|---|---|---|
| **realtime (초 단위, ~10s)** | 급변 감지 | processlist, 활성 세션, HLL, 락 카운터, innodb_trx, Buffer Pool/Redo checkpoint age |
| **standard (분 단위, ~60s)** | 정기 진단 | Top SQL digest, 블로킹 체인, 락 분포/MDL, 테이블·인덱스 I/O, 복제 스레드 |
| **deep (기본 최소 간격 ~3600s)** | 심층·무거운 조회 | 테이블 크기/bloat 추정, 미사용·중복 인덱스, 버퍼풀 페이지 분포, statement 실행 통계. EXPLAIN 원문·데드락 전문·세마포어 상세는 별도 온디맨드 |

### 2026-10-14 추가: 신규 커스텀 메트릭 (gap-expansion)

> 2026-10-14 gap-expansion 작업으로 신규 6종이 `custom-metrics/mysql/{realtime,standard}.yaml`에 추가됐다. 전부 `performance_schema` 기반 집계이며 세션 ID·SQL 전문 같은 상세 증거는 노출하지 않는다(상세 증거는 `ai-agent/tools` 온디맨드 레이어 담당). 근거: `docs/mysql-gap-expansion.md`.

| 지표명 (위치) | 수집 방법 | 수치 변화가 의미하는 상황(의심 포인트) |
|---|---|---|
| `mysql_rt_lock_wait_edges` (realtime.yaml:307) | `performance_schema.data_lock_waits` 집계: edge_count, distinct_blockers, distinct_waiters, chained_blockers | edge_count↑ + distinct_blockers=1 → 세션 1개가 다수를 막는 단일 병목(현재 스냅샷의 blocker 후보, 실제 관계와 재발 원인 확인 필요). chained_blockers>0 → 블로커 자신도 대기 중인 **체인** 구조: 진짜 루트는 더 위에 있으므로 체인 전체를 추적해야 한다. |
| `mysql_rt_metadata_lock_pending` (realtime.yaml:332) | `performance_schema.metadata_locks` PENDING 상태 집계: pending_count, pending_objects, max_pending_seconds | pending_count↑ + max_pending_seconds↑ → DDL(`ALTER`/`FLUSH TABLES` 등)이 MDL 큐에 걸려 있고, 뒤이은 쿼리들은 전부 "그냥 느려짐"으로만 보인다. DDL 대기와 선행 트랜잭션의 MDL 보유 관계를 상세 조회해야 원인을 확인할 수 있다. |
| `mysql_std_mdl_contention_by_type` (standard.yaml:505) | `metadata_locks`를 lock_type/lock_status 라벨로 분해: lock_count, max_session_seconds | 특정 lock_type(예: EXCLUSIVE)만 급증 → 그 타입을 요구하는 DDL/트랜잭션이 몰려 있다는 신호. max_session_seconds는 세션 상태 경과의 대리값이므로 정확한 MDL 보유/대기 시작시각으로 해석하지 않는다. |
| `mysql_std_statement_attrib_by_user` (standard.yaml:552) | `events_statements_summary_by_user_by_event_name` 사용자 단위 집계: tmp_disk_tables, tmp_tables, no_index_used, select_full_join, rows_examined, statements | 특정 `user_name`만 tmp_disk_tables/no_index_used 비율이 높음 → 그 계정(배치·리포팅 등)이 인덱스 없이 대형 정렬·조인을 반복한다는 **사용자 귀속** 신호: digest 단위 집계로는 "여러 테넌트가 같은 쿼리를 쓸 때" 안 보이던 것. |
| `mysql_std_binlog_commit_sync_waits` (standard.yaml:601) | wait_group enum(binlog_fsync / semisync_ack / commit_order / other, CASE로 고정 분류): wait_count, wait_seconds, max_wait_seconds | binlog_fsync 버킷만 증가 → 스토리지/디스크 쓰기 지연. semisync_ack 버킷만 증가 → 세미싱크 복제본의 네트워크·부하 지연. commit_order 버킷 증가 → 커밋 직렬화 경합(동시 커밋 과다). |
| `mysql_std_lock_wait_objects` (standard.yaml:466) | `data_lock_waits`를 schema/table/index 라벨로 분해: waiting_edges, distinct_blockers | 특정 (schema, table, index)에서만 waiting_edges가 지속 → 그 인덱스/테이블이 락 경합의 핫스팟(인덱스 설계 미흡 또는 특정 배치가 반복적으로 장시간 잠그는 패턴)이라는 **객체 귀속** 신호: 기존 `mysql_std_lock_type_distribution`은 모드별 분포만 주고 "어느 객체"는 알려주지 않았다. |

### 3.4 최종 코드에 구현·연결된 범위 (2026-10-15)

기능 가능, 파일 구현, 기본 배포 입력 연결은 서로 다르다. MySQL 원본 YAML을 공식 mysqld_exporter가 읽는 것이 아니라 `scripts/convert-mysql-collectors.py`의 **sql_exporter 생성물**을 별도 exporter가 읽는다. PRODUCTION `deploy.sh`와 WORKSHOP `deploy-all.sh`, `scripts/central-sync.sh`는 `mysql/sql-exporter/{realtime,standard,deep}.yaml`을 참조하며, 선택 등급이 활성 tier를 결정한다. `none`도 sql_exporter에는 realtime으로 폴백하는 코드가 있으므로 완전 미수집으로 해석하지 않는다.

| 최종 코드 근거 | 설정에 정의된 실제 metric 이름 예 | 기본 배포/선택 실행 경계 |
|---|---|---|
| `mysql/standard.yaml` + `mysql/sql-exporter/standard.yaml`: `mysql_std_buffer_pool_list_detail` | `mysql_std_buffer_pool_list_detail_free_buffers`, `mysql_std_buffer_pool_list_detail_pending_flush_lru`, `mysql_std_buffer_pool_list_detail_pending_flush_list` | standard 선택 시 입력에 포함. pool_id 라벨, pool_size/database_pages/old_database_pages/modified_database_pages/pending_reads까지 **8개 값** 변환됨 |
| 동일 파일의 `mysql_std_full_table_scan_queries` | `mysql_std_full_table_scan_queries_no_index_used_count`, `mysql_std_full_table_scan_queries_rows_examined_avg` | standard 선택 시 포함. exec_count/no_good_index_used_count/rows_sent_avg까지 **5개 값**. 원문 query_sample 대신 digest+schema 라벨, Top20 누적 순위 |
| `mysql-nonaws-custom-queries.yaml` → `mysql/sql-exporter/nonaws.yaml` | `mysql_active_sessions_by_state_session_count`, `mysql_active_transactions_by_state_tx_count`, `mysql_current_waits_waiting_sessions`, `mysql_innodb_memory_by_instrument_current_bytes` | **구현됨, 기본 배포 제외**. 수동 opt-in collector 전체 `min_interval=30s`, 13개 쿼리/35개 값. HR/MR 주석은 개별 실행 주기가 아님 |
| `mysql/optional-session-diagnostics.sql` | metric이 아니라 SELECT 결과 | 세션 wait/현재 SQL·숫자 메모리·GTID 스냅샷 수동 조회. 자동 실행/전문 저장/GTID 일치 판정 없음 |

`f540193`의 buffer/full-scan 추가분은 최종 커밋에서 `queries`와 `metrics` 위치 및 모든 값 매핑이 교정되었다. 예전 `mysql_std_buffer_pool_free_buffers`, `mysql_std_full_table_scan_no_index_used_count` 같은 축약 이름을 최종 이름으로 사용하지 않는다. 실제 `/metrics` 응답은 미검증이며 표는 생성물에 정의된 이름이다.

nonaws 활성 세션은 `CONNECTION_ID()`를 제외하고 빈 상태는 `active_unclassified`로 둔다. 진행 중 wait는 `END_EVENT_ID IS NULL`로 거른다. 누적 wait time과 30s 스냅샷은 PI AAS와 동등하지 않다. 메모리 바이트는 PFS 숫자 컬럼, 세션별 메모리는 수동 x$ 뷰를 사용한다. HLL은 바이트가 아니다. GTID 문자열 조회는 비교 판정이 아니며 소스/replica 샘플 시차를 고려해야 한다.

**남은 기존 코드 경계**: nonaws 정정을 전체 tier에 확대하지 않는다. realtime의 기존 CPU 상태 추정/자기연결 포함, standard `mysql_std_scan_overhead_locks`·`mysql_std_readview_holder`의 `conn_id` 라벨, deep `mysql_deep_innodb_ahi_stats`의 `adaptive_hash_memory` 조회는 남아 있다. 세션 ID 라벨 전체 제거·정확한 CPU 프로파일·모든 메모리 값 검증이 완료됐다고 할 수 없다. LIMIT는 시간에 따른 라벨 누적·전체 SQL 비용을 제한하지 않는다. 이번 신규 SQL 원문은 metric 라벨로 저장하지 않고 수동 결과로 분리했다.

두 저장소의 `test_collector_matrix_sync.py`와 `pg_gap_metrics_test.py`를 `python -B`로 실행해 모두 종료코드 0을 확인했다. MySQL source/generated 매핑은 realtime 40, standard 67, deep 44, nonaws 35개. DB 실행·권한·계측·Exporter 동작·배포·부하/비용 검증은 아니다.

**07 Lock Blocking Chain 시나리오와의 관계**: 위 6종 중 `lock_wait_edges`(그래프 위상) + `lock_wait_objects`(객체 귀속) + `mdl_contention_by_type`(MDL 세분화)가 장애 시나리오 문서의 "07 Lock Blocking Chain"을 더 정밀하게 뒷받침한다.

---

## New Relic·Datadog MySQL 수집 방식: 실제 코드 비교

공개 수집기의 정적 분석 결과이며 실측 부하 비교가 아니다. New Relic은 `EnableQueryMonitoring=false`가 기본값이므로 명시적 활성화가 필요하다. 아래 주기·상한은 읽은 코드의 기본 설정 또는 상수이며 배포 버전과 설정에 따라 달라질 수 있다.

| 비교 항목 | New Relic nri-mysql | Datadog mysql 체크 |
|---|---|---|
| 기본 원천 | performance_schema statement 계열 | performance_schema statement 계열 |
| 기본 주기 | slow-query fetch 기본 30초 | 샘플 기본 1초, 집계 통계 기본 10초. 서로 다른 작업 |
| 결과 제한 | default count 20, max30, 개별 count10 상수와 LIMIT 바인딩 확인. 모든 LIMIT와 상수의 호출부 매핑을 전수 검증한 것은 아님 | 확인한 EVENTS_STATEMENTS_CURRENT_QUERY에는 LIMIT 없음. 캐시 10000 항목 설정을 SQL LIMIT로 해석하지 않음 |
| EXPLAIN 대상 | SELECT/WITH 접두사 선별, 플레이스홀더(?) 스킵 | SELECT/TABLE/DELETE/INSERT/REPLACE/UPDATE/WITH 대상 처리, 플레이스홀더 스킵 |
| 실행 방식 | EXPLAIN FORMAT=JSON, ANALYZE 없음 | EXPLAIN FORMAT=json, ANALYZE 없음 |
| 재EXPLAIN 억제 | 확인한 핵심 파일에서 Datadog과 같은 키별 cooldown을 찾지 못함. 전체 수집기에 없다고 단정하지 않음 | query_signature별 TTL cache. 기본 설정과 코드식 45×60/60 기준 45초 cooldown |
| 실패 억제 | 전용 TTL 구조 미확인 | explain 오류 캐시 기본 7200초, 기본 최대5000 항목. 설정 재정의 가능 |
| 샘플 억제 | 전용 quota 구조 미확인 | query_signature+plan_signature별 기본 3600/15=240초 cooldown |
| timeout | 일반 수집5초, 계획 수집10초 상수 분리 | 연결 timeout10초, read timeout 기본 미설정. 전체 작업비용 상한과 동일하지 않음 |
| 시스템 스키마 제외 | mysql/information_schema/performance_schema/sys 제외 목록 확인 | 같은 방식의 명시적 목록은 읽은 파일 범위에서 미확인 |

**LIMIT는 반환 행 수를 제한할 뿐 스캔·집계·정렬 비용을 보장하지 않는다.** Datadog의 TTL도 같은 키의 반복 처리 억제이며 신규 쿼리 전체의 전역 비용 상한이 아니다. New Relic이 항상 저부하라거나 Datadog이 항상 고부하라는 결론을 내릴 실측 자료는 없다.

ANALYZE 없는 EXPLAIN은 일반적으로 쿼리 본문을 실행해 응답시간을 측정하지 않는 계획 요청이다. 그러나 계획 생성·권한 검사·카탈로그 조회에 비용이 발생하며 엔진·확장 함수별 부작용 가능성까지 포함해 완전 무해하다고 보장하지 않는다. EXPLAIN ANALYZE와는 별도의 동작이다.

핵심 고정 소스:
- New Relic 기본 옵션 [[NR1]](https://github.com/newrelic/nri-mysql/blob/a951b6e4af848b39aa7ce5514e58c437b0c1b54a/src/args/argument_list.go)
- New Relic 상수·timeout [[NR2]](https://github.com/newrelic/nri-mysql/blob/f356e5168795477a3dff970ba366cd38d7ebb080/src/query-performance-monitoring/constants/constants.go)
- New Relic EXPLAIN [[NR3]](https://github.com/newrelic/nri-mysql/blob/f356e5168795477a3dff970ba366cd38d7ebb080/src/query-performance-monitoring/performance-metrics-collectors/query_execution_plan.go)
- Datadog 샘플·실패 cache [[DD1]](https://github.com/DataDog/integrations-core/blob/6ed7ad21f722d06bb98fdc67ee0430c829ea3ba4/mysql/datadog_checks/mysql/statement_samples.py)
- Datadog 집계 [[DD2]](https://github.com/DataDog/integrations-core/blob/6ed7ad21f722d06bb98fdc67ee0430c829ea3ba4/mysql/datadog_checks/mysql/statements.py)
- Datadog 공통 TTL cache [[DD3]](https://github.com/DataDog/integrations-core/blob/4ab40ca447b4fe4ca941d7191c394406ab76abe8/datadog_checks_base/datadog_checks/base/utils/db/utils.py)


## Datadog DBM 대비 보유 기능과 남는 격차

이번 확인은 WORKSHOP/PRODUCTION의 수집 쿼리·도구·구성을 읽은 정적 검토다. YAML에 정의된 기능을 미구현이라고 하지 않되, 실제 운영 수신·대시보드 표시를 검증했다고도 하지 않는다.

| 영역 | 현재 DBOPS에서 확인한 것 | Datadog 대비 남는 부분 |
|---|---|---|
| Top SQL 집계 | `custom-metrics/mysql/standard.yaml`의 `mysql_std_top_sql_by_time`, 누적 실행시간 상위 20개 집계 정의 | Datadog은 query metric·정규화 SQL·시간구간별 분석 UI를 제공. 누적 Top20는 최근 급증 쿼리를 놓칠 수 있고 top-N 교체/통계 reset에 주의 |
| SQL 텍스트 | 숫자 메트릭에는 digest/queryid 중심, SQL 전문은 온디맨드 진단과 구분 | ID→정규화 SQL 매핑을 지속 저장·검색하는 전용 경로는 확인 범위에서 찾지 못함 |
| 실행계획 | 온디맨드 EXPLAIN 도구 존재 | 계획의 지속 캡처·마스킹·서명·이력 비교 제품 기능은 별도. 비용 값 하나를 metric으로 추가해도 계획 전문을 복원할 수 없음 |
| 블로킹 | realtime 집계 쿼리와 온디맨드 관계 진단을 구분 | 숫자 edge/count만으로 과거 PID/스레드·SQL 관계 그래프를 복원할 수 없음. Datadog의 엔진별 지원 및 샘플 누락 조건도 확인 필요 |
| 앱 연계 | ADOT 관련 구성 존재와 query↔trace 연결 구현은 다른 사실 | 명시적인 앱 context 전파·query 식별·trace 저장 검증이 필요. Application Signals의 기존 calling-services 지원도 인정해야 함 |
| 화면 | 메트릭·Grafana 구성 존재 | 일부 디렉터리에 엔진명 JSON이 없다는 사실만으로 전체 UI 부재를 단정하지 않음. Datadog Query Details/plan 비교와 동등한 흐름은 확인하지 못함 |

MySQL의 row lock/MDL 집계와 최신 데드락 전문 조회는 데이터 형태가 다르다. `SHOW ENGINE INNODB STATUS` 최신 사건 조회만으로 모든 과거 데드락이 보존되는 것은 아니며, CloudWatch Logs의 설정된 경로도 별도로 비교한다.

권장 순서는 기존 시계열의 정상 수신·단위·무데이터를 먼저 검증하고, 필요한 SQL/plan/lock 전문에 한해 별도 저장·접근통제·이력 UI를 설계하는 것이다. 이 문서 작업에서 수집기 구현·배포는 변경하지 않았다. [[1]](https://docs.datadoghq.com/database_monitoring/query_metrics.md) [[2]](https://docs.datadoghq.com/database_monitoring/data_collected.md) [[3]](https://docs.datadoghq.com/database_monitoring/connect_dbm_and_apm.md)


## 결론

| 관측 범주 | AWS 원천·Advanced | 기본 Exporter | 커스텀 집계 / 별도 진단 |
|---|---|---|---|
| DB Load·wait 귀속·Top SQL | 제공 | statement/wait collector 옵션, AAS와 동등하지 않음 | Top20 집계 정의 있음; 누적 순위·제외 범위 주의 |
| 엔진 상태·buffer·HLL | AWS에도 일부 제공 | global status 및 innodb_metrics 옵션 | 오래된 TX 후보·purge 진행 교차 집계 |
| 커넥션·복제 | 제공(배포별) | 제공(collector별) | 필요한 원인별 분해만 추가 |
| OS·서비스 전용 | CW/EM 제공 | DB exporter만으로 불가 | 자체관리 호스트는 node_exporter 별도 |
| row lock·MDL | 카운터·wait, MySQL 전용 Advanced 관계 UI는 지원표 밖 | 집계 일부, 관계 전문 이력 없음 | edge/객체 집계 정의 있음. 세션/SQL 상세와 이력 저장은 별도 |
| 데드락 전문 | 로그 export 설정 경로 가능 | count와 전문은 다름 | 최신 상태 온디맨드 조회 가능. 모든 사건 이력은 별도 로그 수집 |
| plan·trace·전용 DBM UI | MySQL plan 지원표 밖, Application Signals 호출서비스 연계는 있음 | 숫자만으로 불가 | 온디맨드 EXPLAIN과 지속 이력/앱 계측은 별도 |

Aurora/RDS에서도 동등한 엔진 카운터는 Exporter 우선, AWS 고유 AAS/호스트/서비스 원천은 유지하고 커스텀은 추가 운영질문만 채운다. 자체관리 환경은 exporter·필요한 커스텀·node_exporter를 기반으로 한다. Exporter+스크립트만으로 상용 DBM의 전문 보존·계획 비교·trace 연계가 완성되지 않는다.



## 상용 비교표·출처와 함께 읽기

CloudWatch Database Insights, Datadog, New Relic, Grafana Cloud의 수집 항목과 제품 기능 비교는 `db-monitoring-platform-comparison_ko.md`를 따른다. 공개 수집기 GitHub 파일·고정 버전·실제 열람 URL은 `db-monitoring-collector-sources_ko.md`에 수록했다. 동일 기능은 AWS와 Exporter 양쪽에 표시하고, 실제 수집 경로는 의미·단위·차원이 동등할 때 직접 DB 접속형 Exporter를 우선한다. YACE는 CloudWatch API 기반이므로 이 방식만으로 호출 비용이 줄지 않는다.
