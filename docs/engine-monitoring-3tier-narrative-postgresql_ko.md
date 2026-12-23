# PostgreSQL 모니터링 3단계 강화 서사: AWS 기본 → +Exporter → +커스텀

> **최종 코드 대조**: 2026-10-15 17:59 KST · PRODUCTION `04e1021` · WORKSHOP `edca4dd` (MySQL 선행 `f540193` 포함). 소스·설정 및 오프라인 검증 기준이며 운영 수집·배포 완료를 뜻하지 않는다.

> **대상**: Aurora PostgreSQL, RDS for PostgreSQL, EC2 자체관리형 PostgreSQL
> **작성일**: 2026-09-27 · **현행화**: 2026-10-15
> **목적**: PostgreSQL 관측성을 세 단계로 누적 강화하는 서사. 각 단계에서 **어떤 상황을 감지·진단할 수 있게 되는가**를 중심으로, 앞 단계에서 못 보던 어느 영역이 새로 채워지는지를 설명한다.
> **표기 규칙**: 표준 시스템 뷰(`pg_stat_*`, `pg_locks` 등)와 표준·contrib 및 별도 확장을 구분한다.

---

## 2026-10-15 판독 기준과 수집 원칙

이 문서는 **수집 가능한 원천**, **현재 저장소에 정의된 쿼리**, **운영 환경에서 실제 수신한 데이터**를 구분한다. 이번 검증은 공식 문서·공개 코드·로컬 YAML의 정적 대조이며 실제 배포·DB 실행·부하/비용 측정을 하지 않았다. 뒤의 관측 목록에는 온디맨드 진단 가능 항목도 포함되므로, 모든 항목이 현재 숫자 메트릭으로 상시 저장된다는 뜻은 아니다.

- **기능표는 중복 지원을 모두 표시한다.** 실제 수집에서는 의미·단위·차원·집계·측정범위가 동등한 지표를 **DB 직접 접속형 Exporter로 우선 수집**해 CloudWatch API 호출을 줄인다. YACE는 CloudWatch API를 호출하므로 같은 절감 논리를 적용하지 않는다. AAS·AWS 호스트·서비스 고유 지표는 별도 유지한다.
- CloudWatch 서비스 메트릭, Enhanced Monitoring, Database Insights Standard/Advanced는 소스·활성화·요금이 다른 계층이다. 통합 화면이 있다는 이유로 모두 무료 또는 자동 활성이라고 하지 않는다. 일반 DB exporter와 RDS 호스트 OS 관측도 구분한다.
- **숫자 집계 / 온디맨드 전문 / 전문의 지속 저장·검색 UI**는 서로 다른 기능이다. SQL·세션 ID·플랜 JSON을 무제한 Prometheus label로 저장하지 않는다. 수집하지 않은 과거 사건은 복원할 수 없다.
- 표의 기본/옵션은 collector 버전과 실제 실행 플래그에 따라 다르다. SQL 그룹 키와 최종 `/metrics` 이름도 다를 수 있다. 주기는 예시이며 scrape·캐시·DB 쿼리 실행 간격을 각각 확인한다.
- 이후의 '보강'은 앞 단계나 상용 제품에 기능이 없다는 뜻이 아니다. 상세 상용 비교와 근거는 `db-monitoring-platform-comparison_ko.md`, `db-monitoring-collector-sources_ko.md`를 따른다.

### AWS 기능 범위 확인

Advanced의 SQL lock 분석은 Aurora PostgreSQL과 RDS PostgreSQL에서 조건부 지원되며 15개월 이력을 명시한다. 실행계획 분석 지원표는 Aurora PostgreSQL을 포함하지만 RDS PostgreSQL까지 일반화하지 않는다. EC2 자체관리 PostgreSQL은 CloudWatch agent 기반 별도 경험으로 fleet에 통합되며, RDS의 Standard/Advanced 구분을 그대로 적용하지 않는다.

근거: [[AWS]](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Database-Insights.html)


## 서론: 세 단계의 관점

PostgreSQL 관측은 다음 세 단계를 누적하며 커버리지를 넓힌다. 각 단계는 앞 단계를 대체하는 것이 아니라 **보완**한다.

| 단계 | 수집 수단 | 핵심 성격 | DB 접속 | 수집 주기 |
|------|-----------|-----------|:-------:|:---------:|
| **1단계 AWS 기본** | CloudWatch Database Insights (CloudWatch 기본 메트릭 + Performance Insights + Enhanced Monitoring 통합) | 관리형·OS 레벨·부하 프로파일링 | 불필요 | AWS 관리(CW 기본 60초·PI AAS 1초는 고정, **Enhanced Monitoring은 1~60초 범위에서 사용자 설정 가능**이므로 '전부 조정 불가'는 아님) |
| **2단계 +기본 Exporter** | postgres_exporter 내장 collector(버전별) | 테이블/인덱스·autovacuum·WAL 등 DB 내부 세부 통계 | 필요 | 조정 가능 |
| **3단계 +커스텀 스크립트** | 표준 시스템 뷰·공식 contrib 기반 자체 쿼리 | 블로킹 체인·Bloat·pg_stat_io/slru 등 심층·PostgreSQL 고유 | 필요 | tier(realtime/standard/deep)로 조정 가능 |

핵심 질문 세 가지에 답한다.
1. **AWS 기본**으로 어떤 상황을 모니터링할 수 있는가
2. **+기본 Exporter**를 추가하면 AWS 기본에서 못 하던 어느 영역이 강화되는가
3. **+커스텀 스크립트**를 추가하면 앞 둘에서 못 하던 어느 영역이 강화되는가

---

## 1단계: AWS 기본 모니터링으로 가능한 것

CloudWatch Database Insights는 **CloudWatch 기본 메트릭 + Performance Insights + Enhanced Monitoring**을 하나로 통합한 관리형 관측 계층이다. DB에 별도 접속하거나 exporter를 설치하지 않고도, 다음 범주의 상황을 **감지·진단**할 수 있다.

### 1.1 부하 프로파일링: DB Load(AAS)·Top SQL·Wait Event

Performance Insights가 제공하는 이 계층은 "지금 데이터베이스가 얼마나 바쁜가, 무엇을 기다리는가, 어떤 SQL이 부하를 만드는가"를 답한다.

- **DB Load (AAS, Average Active Sessions)**: CPU에 귀속된 AAS를 vCPU·CPU 사용률과 교차 확인한다. 전체 AAS에는 I/O·락 대기가 포함되므로 전체 AAS>vCPU만으로 CPU 포화를 확정하지 않는다.
- **차원 분석**: DB Load를 Wait Event / SQL(Top SQL) / Host / User / Database / Application 축으로 분해해 원인을 좁힌다.
- **Top SQL**: 부하 상위 SQL을 정규화된 쿼리(normalized query)로 식별하고 실행 통계를 제공한다.
- **Wait Event 분석**: 세션이 무엇을 기다리는지 카테고리로 분류한다: `CPU`, `IO:*`(DataFileRead, WALWrite 등), `Lock:*`(relation, transactionid, tuple 등), `LWLock:*`(BufferMapping, WALInsert, lock_manager 등), `Client:*`, `IPC:*`, `Timeout:*`.
- **수집 주기**: DB Load는 1초 해상도.

### 1.2 인스턴스·엔진 레벨 메트릭 (CloudWatch)

- **CPU/연결/메모리**: `CPUUtilization`, `DatabaseConnections`, `FreeableMemory`, `SwapUsage`
- **I/O**: `ReadIOPS`/`WriteIOPS`, `ReadLatency`/`WriteLatency`, `ReadThroughput`/`WriteThroughput`, `DiskQueueDepth`
- **스토리지**: `FreeStorageSpace`(RDS), `FreeLocalStorage`(Aurora)
- **복제 지연**: `ReplicaLag`, `AuroraReplicaLag`(ms), `AuroraGlobalDBReplicationLag`/`AuroraGlobalDBRPOLag`
- **엔진 지표**: `BufferCacheHitRatio`, `Deadlocks`, `CommitLatency`/`CommitThroughput`, `CheckpointLag`
- **WAL/슬롯**: `TransactionLogsGeneration`(WAL 생성 속도), `TransactionLogsDiskUsage`, `ReplicationSlotDiskUsage`, `OldestReplicationSlotLag`

### 1.3 PostgreSQL 고유: Wraparound 조기 경보

- **`MaximumUsedTransactionIDs`**: 사용된 최대 트랜잭션 ID. XID Wraparound 위험의 **최우선 경보 지표**다. autovacuum 실패로 XID가 고갈되면 강제 read-only(셧다운)에 이르므로, 이 지표를 AWS 기본에서 바로 관측할 수 있다는 점이 PostgreSQL 운영상 큰 장점이다.

### 1.4 OS 레벨 (Enhanced Monitoring)

Aurora/RDS 관리형에서 exporter나 node_exporter 없이 OS 수준 메트릭(`os.*`)을 확보한다.

| 그룹 | 항목 |
|------|------|
| cpuUtilization | user, system, idle, wait, steal 등 |
| memory | total, free, cached, buffers, active, dirty 등 |
| diskIO / physicalDeviceIO | readIOsPS, writeIOsPS, await, util 등 |
| fileSys | used, usedPercent |
| loadAverageMinute | one, five, fifteen |
| processList | 프로세스별 CPU/메모리(postgres 백엔드 포함) |
| swap / tasks | 스왑, 태스크 상태 |

### 1.5 로그 (CloudWatch Logs)

RDS/Aurora는 PostgreSQL 로그를 CloudWatch Logs로 export한다. 슬로우 쿼리(`log_min_duration_statement`), 에러/치명 로그(ERROR/FATAL/PANIC), **데드락 상세**(`log_lock_waits`), 잠금 대기, 체크포인트, autovacuum, 연결/해제, 임시파일 로그를 이벤트로 확보한다.

### 1.6 표: 모니터링 범주 → 감지 가능한 상황 → 사용 지표

| 모니터링 범주 | 감지 가능한 상황 | 사용 지표 |
|---------------|-----------------|-----------|
| 부하 수준 | DB가 과부하인가, CPU 병목인가 | DB Load(AAS) vs Max vCPU |
| 대기 원인 | 세션이 무엇을 기다리는가(IO/Lock/LWLock) | Wait Event 차원 분석 |
| 상위 SQL | 어떤 SQL이 부하를 만드는가 | Top SQL(정규화 쿼리) |
| 연결 | 커넥션이 포화인가 | DatabaseConnections |
| CPU/메모리 | 자원 압박·스왑 발생 | CPUUtilization, FreeableMemory, SwapUsage |
| I/O·스토리지 | 디스크 지연·여유 소진 | Read/WriteLatency, FreeStorageSpace |
| 캐시 효율 | 버퍼 히트율 저하 | BufferCacheHitRatio |
| 복제 | Standby·Aurora·Global DB 지연 | ReplicaLag, AuroraReplicaLag, AuroraGlobalDBReplicationLag |
| 데드락 | 데드락 발생 추세·상세 | Deadlocks, CloudWatch Logs |
| WAL | WAL 생성 속도·슬롯 디스크 사용 | TransactionLogsGeneration, ReplicationSlotDiskUsage |
| **XID Wraparound** | **트랜잭션 ID 고갈 조기 경보** | **MaximumUsedTransactionIDs** |
| OS 레벨 | 호스트 CPU/메모리/디스크/로드 | Enhanced Monitoring os.* |
| 로그 이벤트 | 슬로우/에러/데드락/체크포인트 | CloudWatch Logs |

> **참고**: EC2 자체관리형 PostgreSQL도 2026-09부터 CloudWatch Database Insights를 지원한다(CloudWatch Agent 설치 시 DB Load/Top SQL/Wait Events 수집). 즉 온프레미스가 아닌 EC2 환경도 1단계를 활용할 수 있다.

### 1.7 이 단계의 한계

AWS 기본은 인스턴스·부하·OS·로그를 폭넓게 커버하지만, **DB 내부 스키마 수준의 세부 통계**에는 도달하지 못한다.
- 테이블/인덱스 수준 활동(seq_scan vs idx_scan, DML 통계) 부재
- Dead tuple(`n_dead_tup`)·autovacuum 상세·last_autovacuum 시각 부족
- 인덱스별 I/O·TOAST I/O 부재
- 모드별 잠금 수(`pg_locks`) 미노출
- 기본 CloudWatch/PI 주기와 Enhanced Monitoring의 사용자 선택 간격을 구분한다. 모든 AWS 원천이 동일한 고정 주기는 아니다

---

## 2단계: +기본 Prometheus Exporter(postgres_exporter) 추가 시 강화되는 영역

postgres_exporter는 DB에 접속해 `pg_stat_*`·`pg_statio_*` 등 표준 시스템 뷰를 스크레이프한다. **내장 collector와 opt-in**으로, AWS 기본이 닿지 못한 **DB 내부 세부 통계** 영역을 채운다.

### 2.1 고정 버전의 내장 수집 기능

v0.16.0 README의 기본 활성 플래그 목록은 `database`, `locks`, `replication`, `replication_slot`, `stat_bgwriter`, `stat_database`, `stat_user_tables`, `statio_user_tables`, `wal`이다. legacy 기본 metric map·settings 노출과 collector 플래그는 별개이므로 '기본 collector 15개'처럼 서로 다른 버전·경로를 합산하지 않는다. PG17의 checkpointer 변경 등은 exporter 이미지별 호환성을 확인한다. [[P]](https://raw.githubusercontent.com/prometheus-community/postgres_exporter/v0.16.0/README.md)

| 주요 원천 | 관측 질문 | 제약 |
|---|---|---|
| pg_stat_database / pg_stat_user_tables | 호출·행·dead tuple·temp·vacuum 관련 통계 | 누적 reset과 근사 통계, 버전별 컬럼 확인 |
| pg_statio_user_tables | heap/index/TOAST block 읽기·hit | 디스크 실제 읽기와 OS 캐시 hit 구분 |
| replication / replication_slot | 복제·슬롯 관련 통계 | 실제 collector가 내보내는 컬럼과 지원버전 확인 |
| locks | 잠금 종류·모드별 count | PID별 관계 전문 이력은 아님 |
| bgwriter / wal | 백그라운드 쓰기·WAL 관련 값 | PG 버전에 따른 소스/컬럼 변경 확인 |

### 2.2 "AWS 기본에서 못 보던 것 → Exporter로 보이는 것"

| 강화 영역 | 구체 메트릭(표준 뷰) | 진단 가능해지는 상황 |
|-----------|---------------------|---------------------|
| **테이블 수준 활동** | pg_stat_user_tables: seq_scan, idx_scan | 인덱스 부재·풀스캔 핫 테이블 식별 |
| **테이블 DML 통계** | n_tup_ins/upd/del, n_tup_hot_upd | 쓰기 핫 테이블, HOT 업데이트 비율 |
| **Dead tuple** | n_dead_tup, n_live_tup | VACUUM 필요도·bloat 조기 신호 |
| **autovacuum 이력** | last_autovacuum, autovacuum_count | autovacuum 충분성 점검 |
| **테이블/TOAST I/O** | pg_statio_user_tables: heap/idx/toast blks | 테이블 단위 캐시 히트·대형 컬럼 접근 비용 |
| **bgwriter 세부** | buffers_clean, maxwritten_clean, buffers_backend | bgwriter 소진·백엔드 직접 쓰기 비중 |
| **WAL 세부** | pg_stat_wal: wal_bytes, wal_fpi, buffers_full | WAL 생성률·full page image 비율·wal_buffers 튜닝 |
| **모드별 잠금 수** | pg_locks: mode별 count | 잠금 규모·모드 분포 |
| **튜플 처리량** | pg_stat_database: tup_* | 읽기/쓰기 행 처리량 |
| **VACUUM 진행률** | pg_stat_progress_vacuum | 장시간 VACUUM 진행 추적 |

부가 이점: **고빈도 수집**(scrape 주기 자유), 벤더 독립, 온프레미스/EC2에서 1단계 대체.

### 2.3 선택적 collector (default-off): 플래그 활성 시

v0.16.0 README의 opt-in은 `database_wraparound`, `long_running_transactions`, `postmaster`, `process_idle`, `stat_activity_autovacuum`, `stat_statements`, `stat_wal_receiver`, `statio_user_indexes`, `xlog_location`이다. `stat_statements`에는 확장·권한이 필요하다. 현재 WORKSHOP 자동탐색 템플릿은 이를 켜도록 작성됐으나, 실제 이미지와 런타임 플래그의 유효성은 별도 확인해야 한다. upstream의 최신 기능을 구버전 이미지에 적용하지 않는다.

### 2.4 남는 한계

- **OS 레벨 없음**: node_exporter로 보완 가능하나 **RDS/Aurora는 관리형 호스트라 OS 접근 권한이 없어 node_exporter 설치가 불가**하다: 이 보완은 EC2/온프레미스 자체관리 PostgreSQL에만 적용되며, RDS/Aurora의 OS 레벨 공백은 1단계 Enhanced Monitoring으로만 메울 수 있다(대체 불가).
- **DB Load(AAS)/Wait Event 세션 프로파일링 없음**: `stat_activity`는 상태별 count까지만, wait_event 라벨은 미노출
- **잠금 블로킹 체인 부재**: 누가 누구를 막는지 알 수 없음
- **Bloat 물리 실측·삭제 안전 판정 부재**. 인덱스별 통계는 활성 collector/legacy 매핑에 따라 확인하며, 읽기 횟수 0만으로 안전한 삭제를 판정하지 않는다
- `pg_stat_io`(PG16+)·`pg_stat_slru`(PG13+) 등 심층 엔진 뷰 미제공
- pg_stat_statements 세부 컬럼(temp/wal/JIT) 미노출

---

## 3단계: +커스텀 스크립트 추가 시 강화되는 영역

커스텀은 표준 시스템 뷰·contrib 및 별도 확장의 쿼리로 필요한 심층 관측을 보완한다. SQL 전문은 수동 진단, 상시 수집은 숫자 집계 중심으로 분리한다. 아래 표는 관측 가능한 원천까지 포함한 목록이며 모든 행이 기본 YAML에 구현·연결된 것은 아니다. AWS Advanced의 PostgreSQL 락 관계 지원처럼 앞 단계와 중복되는 기능도 인정한다.

### 3.1 커스텀 보강 및 온디맨드 진단 → 데이터소스 → 진단 가능해지는 상황

| 커스텀 보강 관측 | 데이터소스(표준 뷰/공식 contrib) | 진단 가능해지는 상황 |
|------------------|----------------------------------|---------------------|
| **Lock 블로킹 체인**(PID+양쪽 쿼리) | `pg_blocking_pids()` + `pg_stat_activity`; `ondemand-sql/blocking-chain-detail.sql` | 기본 tier는 `pg_rt_blocking_sessions` 숫자 집계. 직접 관계·SQL 원문은 수동 파일, 자동 재귀/이력 저장 아님 |
| **Wait Event별 세션 집계** | `pg_stat_activity`(wait_event_type/event) | 대기 유형별 세션 분포(Exporter 미노출) |
| **Idle-in-transaction 세션** | `pg_rt_sessions_summary`; `ondemand-sql/idle-in-transaction-detail.sql` | 기본 숫자 집계와 수동 세션 특정 분리. aborted 상태도 조회하며 SQL은 현재 실행문이 아니라 유휴 직전 문장 |
| **개별 Long-running 쿼리** | `pg_long_running_queries` 집계; `ondemand-sql/active-sessions-detail.sql` | legacy는 5분 초과 count/시간 수치. 활성 세션 SQL 앞 300자는 별도 수동 조회이며 짧은 사건을 놓칠 수 있음 |
| **현재 접속 세션 메모리 컨텍스트** | `pg_backend_memory_contexts`(PG14+); `ondemand-sql/backend-memory-contexts.sql` | 기본 deep에서 제거, 수동 파일만 제공. 조회 연결 자신의 메모리만 반환하며 다른 PID 조회/로그 출력은 수행하지 않음 |
| **행 수준 락 상세** | 공식 contrib `pgrowlocks` | 튜플 단위 잠금 보유 현황 |
| **transactionid 락 대기 순서** | `pg_locks.waitstart` | 대기 순서 근사 |
| **Fast-Path Locking 상태** | `pg_locks.fastpath` | Lock Manager 경합 여부 |
| **Advisory Lock 현황** | `pg_locks`(locktype='advisory') | 애플리케이션 명시적 잠금 추적 |
| **pg_stat_io 매트릭스** | legacy `postgresql-custom-queries.yaml`의 `pg_stat_io`(PG16+) | 기본 빌드에 legacy가 포함됨. 새 중복 standard 쿼리는 제거, fsyncs/fsync_time만 `optional-pg16-io-fsync.yaml`로 선택 보강 |
| **SLRU 통계** | `pg_stat_slru`(PG13+) | subtransaction/multixact 병목 진단 |
| **버퍼캐시 페이지 분포** | 공식 contrib `pg_buffercache` | 무엇이 버퍼풀을 점유하는가 |
| **Wait Event 샘플링 프로파일**(AAS 근사) | 별도 확장 `pg_wait_sampling` | 대기 이벤트 시계열 프로파일(1단계 AAS와 상호보완) |
| **Wait Event 카탈로그**(PG17+) | `pg_wait_events` | 대기 이벤트 설명 조인 |
| **힙 페이지 물리구조/HOT 진단** | 공식 contrib `pageinspect` | 페이지 레이아웃·HOT 체인 진단 |
| **HOT Update 비율** | `pg_stat_user_tables.n_tup_hot_upd` | 추기형 MVCC 효율 |
| **테이블/인덱스 Bloat 실측·추정** | 기본 deep의 통계/크기 대리값; `optional-pgstattuple-bloat.yaml` | 물리 실측은 기본 배포 제외 opt-in 또는 수동 조회. dead tuple/free space와 실제 회수공간은 다르며 재작성은 별도 승인 |
| **미사용 인덱스**(idx_scan=0) | `pg_stat_user_indexes` + `pg_relation_size()` | 불필요 인덱스 제거(쓰기·용량 절감) |
| **중복/과잉 인덱스** | `pg_index` 컬럼 조합 비교 | 인덱스 정리 |
| **테이블/인덱스 크기** | `pg_relation_size()`, `pg_total_relation_size()` | 용량 추세 |
| **테이블별 XID age 상세** | `pg_class`(age(relfrozenxid)) | wraparound 임박 테이블 특정 |
| **Database Horizon/VACUUM 정리범위** | backend_xmin·복제슬롯·2PC 조합 | dead tuple 정리 가능 시점 파악 |
| **FSM/VM 상태** | 공식 contrib `pg_visibility` | 공간·index-only scan 효율 |
| **공유 메모리 할당 현황** | `pg_shmem_allocations` | 공유 메모리 사용 분석 |
| **transaction_timeout 파라미터**(PG17+) | `pg_settings` | 타임아웃 정책 확인 |
| **progress 뷰(create_index/analyze/cluster)** | pg_stat_progress_* | 재구성·인덱스 생성 진행 추적 |
| **논리 복제 구독 상태** | `pg_stat_subscription` | 논리 복제 apply 지연·오류 |
| **Standby 복제 충돌 상세** | `pg_stat_database_conflicts` | Standby 쿼리 취소 원인 |
| **pg_stat_statements 세부 컬럼** | temp_blks, wal_bytes, JIT, mean/stddev, plan time | 임시 스필·WAL 폭증·JIT 오버헤드 쿼리 |

### 3.2 tier(수집 주기) 조정

커스텀 스크립트는 부하에 따라 **3단계 tier로 수집 주기를 조정**할 수 있다.

| tier | 주기 | 대상 예시 |
|------|------|-----------|
| **realtime** | 10초 | pg_stat_activity 스냅샷, wait event, XID age, lock 대기, 블로킹 체인, TPS |
| **standard** | 기본 cache 60초 | pg_stat_statements Top SQL, 테이블/인덱스 통계, slot/horizon/JIT 등. legacy pg_stat_io/SLRU의 캐시는 이 tier 규칙과 별개 |
| **deep** | 기본 cache 3600초 | 통계 기반 bloat 추정, 미사용/삭제 검토 후보, 테이블별 XID age, wait sampling(별도 확장). pgstattuple 물리 실측·backend 메모리는 제외 |

이벤트/온디맨드 항목(로그 파싱, EXPLAIN 실행, 세션 메모리 컨텍스트)은 트리거 또는 수동 실행으로 처리한다.

### 3.3 (2026-10-14 추가) 신규 커스텀 메트릭: gap-expansion

> 2026-10-14 gap-expansion 11종(standard 8 + deep 3)은 최종 코드에도 유지된다. 표준 뷰와 **pg_stat_statements 확장(JIT)** 등 기반의 읽기 집계이며, 신규 11종의 라벨 허용목록은 `wal_status`/`slot_type`/`drop_verdict`다. 전체 기존 수집기의 모든 라벨을 제한한 것은 아니다. 아래 이름은 query key이며 실제 시계열은 값 컬럼을 붙인다. 근거: 최종 YAML 및 `docs/postgresql-gap-expansion.md`.

| 지표명 (위치) | 수집 방법 | 수치 변화가 의미하는 상황(의심 포인트) |
|---|---|---|
| `pg_std_autovacuum_worker_queue` (standard.yaml) | 실행 중 autovacuum 워커 수(`backend_type='autovacuum worker'`) + `autovacuum_max_workers` 대비 포화 비율 + 실제 트리거 공식(threshold+scale_factor×reltuples) 기반 pending 수 + 최장 워커 실행시간 | 워커 수가 `autovacuum_max_workers`에 도달(worker_saturation_ratio가 1 수준)한 채 지속 → 신규 autovacuum 요청이 대기열에 쌓여 다른 테이블의 bloat가 계속 진행 중. 최장 워커 실행시간↑ → 특정 큰 테이블이 워커를 오래 점유해 나머지가 밀림. |
| `pg_std_toast_dead_tuples` (standard.yaml) | `pg_stat_all_tables` 중 `pg_toast` 스키마 한정: dead tuple 합, 최악 dead ratio, 미vacuum 경과시간 최대 | 메인 테이블은 정상으로 보이는데 TOAST의 dead ratio·미vacuum 경과시간이 급증 → 대형 컬럼(JSON/TEXT 등)을 담은 TOAST 테이블이 vacuum되지 않고 bloat가 진행 중인 상황(`pg_stat_user_tables`는 TOAST를 구조적으로 제외해 기존엔 안 보였음). |
| `pg_std_logical_replication_errors` (standard.yaml) | pg_stat_subscription_stats의 apply/sync 오류와 존재하는 confl_* 컬럼 동적 집계 | apply/sync 오류는 PG15+ 뷰 기준. confl_*는 PG18+ 지원을 확인하며 구버전 0을 충돌 없음으로 단정하지 않는다. |
| `pg_std_logical_decoding_stats` (standard.yaml) | `pg_stat_replication_slots`의 spill/stream txns·count·bytes 합계 | spill_bytes 급증 → 대용량 트랜잭션이 logical decoding 버퍼를 초과해 디스크로 spill, I/O·지연 압박(구독측 지연의 선행 신호일 수 있음). |
| `pg_std_jit_overhead` (standard.yaml) | `pg_stat_statements`의 jit_functions/jit_generation_time 등: JIT 사용 statement 수, 총 JIT 시간, 총 실행시간 대비 비율 | JIT 시간 비율↑ → 짧은 OLTP 쿼리에까지 JIT 컴파일이 걸려 컴파일 자체가 오버헤드가 되는 상황(jit 관련 파라미터 재검토 신호). |
| `pg_std_archiver_state` (standard.yaml) | `pg_stat_archiver` + `pg_settings`(`archive_mode` enum): 마지막 실패 경과초, failing_now 플래그, no_archive_history 플래그 (기존 archived_count/failed_count는 재생산하지 않음) | failing_now=1 → WAL 아카이빙이 현재 실패 중(디스크 공간·PITR 복구 가능성에 직결). no_archive_history=1 → 아카이빙이 한 번도 성공한 적 없음(설정 오류 의심). |
| `pg_std_slot_wal_status` (standard.yaml) | wal_status/slot_type별 슬롯 수 | reserved/extended/unreserved/lost 구분. unreserved는 lost와 다르며 회복 가능. safe_wal_size는 별도 retention summary에서 본다. |
| `pg_std_slot_retention_summary` (standard.yaml) | 비활성/무효화/보존량 및 safe_wal_size 관련 집계 | inactive만으로 삭제 판단하지 않는다. safe_wal_size는 WAL 보존 허용여유이며 디스크 free bytes가 아니다. |
| `pg_deep_extended_stats_staleness` (deep.yaml) | pg_statistic_ext와 부모 pg_stat_all_tables의 ANALYZE 이력·변경량 조합 | 통계 객체 자체의 데이터 생성 여부 검사가 아니라 부모 ANALYZE 최신성 대리값. stats reset/수집권한도 확인한다. |
| `pg_deep_index_drop_safety` (deep.yaml) | 의존성·제약·replica identity·사용통계를 blocked/duplicate_candidate/needs_review/in_use로 분류 | safe_to_drop 판정은 없다. reviewable_bytes는 검토 후보 크기이며 안전 삭제나 실제 회수 공간 보장이 아니다. |
| `pg_deep_index_drop_scope` (deep.yaml) | 평가 후보 수 / 가드로 스킵된 수(인덱스 5000개 초과 시 스킵) | scope_skipped > 0 → 대규모 스키마에서 drop-safety 평가가 일부 생략됐다는 뜻(해당 인스턴스의 drop-safety 결과를 "완전한 전수조사"로 과신하면 안 됨). |

**07 Lock Blocking Chain / 09 Table Bloat / 10 Idle-in-Tx Horizon 시나리오와의 관계**: `pg_std_toast_dead_tuples`는 09(Table Bloat)의 사각지대(TOAST)를 보강하고, `pg_std_autovacuum_worker_queue`는 09·10 양쪽(워커 포화와 오래된 horizon은 서로 다른 정리 지연 요인이므로 별도 확인)에 걸린다. 나머지(복제/슬롯/JIT/인덱스 안전가드)는 10가지 장애 시나리오의 핵심 4종 밖의 보강 영역이다.

---

### 3.4 최종 구현·기본 배선·opt-in 구분

`postgres_exporter --extend.query-path`에는 **단일 YAML**이 전달된다. `scripts/build-pg-queries.py`는 legacy 2개(`postgresql-nonaws-custom-queries.yaml`, `postgresql-custom-queries.yaml`)와 선택 tier를 병합한다. 두 배포 스크립트 및 central-sync가 이 빌더를 호출한다. legacy는 모든 grade에 남으며, `none`도 legacy 17개를 포함한다. realtime 매 scrape, standard/deep 기본 캐시 60s/3600s이며 기존 쿼리별 cache·설정/환경변수가 우선한다. 파일명 nonaws가 기본 배포 제외를 뜻하지 않는다.

| 최종 소스 | 설정상 metric 이름 예 | 상태·정확한 의미 |
|---|---|---|
| realtime `pg_rt_database_counters` | `pg_rt_database_counters_commits`, `_rollbacks`, `_deadlocks`, `_cache_hit_ratio` | 기존 구현 유지, legacy에 중복 추가된 DB counter 제거. cache_hit_ratio는 0~1 누적 비율이고 분모 0에서 1.0. 동일 기본 exporter 카운터의 PromQL rate/ratio를 우선 재사용 |
| realtime `pg_rt_checkpointer_stats` | `pg_rt_checkpointer_stats_checkpoints_timed`, `_checkpoints_req`, `_buffers_checkpoint` | PG17+는 checkpointer의 num_timed/num_requested/buffers_written, 이전은 bgwriter. write_time/sync_time·CheckpointLag 수치 구현은 아님. legacy의 무조건 PG17 직접 참조 쿼리 제거 |
| `optional-pg16-io-fsync.yaml` | `pg_opt_io_fsync_fsyncs`, `pg_opt_io_fsync_fsync_time` | **기본 빌드 제외**, PG16+ 선택 병합. fsync 시간은 누적 ms, NULL fsync 행 제외, 0은 미계측일 수 있음. 기존 I/O 전체 재수집 아님 |
| `optional-pgstattuple-bloat.yaml` | `pg_opt_pgstattuple_bloat_dead_tuple_percent`, `_dead_tuple_count`, `_free_space`, `_free_percent`, `_table_len`, `_dead_tuple_len` | **기본 빌드 제외**, 확장·EXECUTE 권한·스캔 비용 확인 후 선택. MATERIALIZED 후보 선별, 영구 일반 테이블 relpages 1~131072 중 상위 5개, cache 86400s. relpages는 추정값이므로 실제 파일 1GiB 이하/실행비용 상한 보장 아님 |
| `ondemand-sql/` 4개 파일 | metric 아님 | active-sessions-detail / blocking-chain-detail / idle-in-transaction-detail / backend-memory-contexts. 수동 SELECT, SQL 원문·PID는 Prometheus 라벨로 적재하지 않음 |

**기본 구현의 남은 제약**: 빌더는 legacy PG16+ `pg_stat_io`를 버전 검사 없이 포함하므로 새 옵션 분리만으로 PG15 이하 호환이 확보된 것은 아니다. PG13+ SLRU·공유 메모리, PG14+ backend memory/논리 디코딩 통계, PG15+ 구독 오류 통계, PG17+ 체크포인터/이벤트 카탈로그, PG18+ confl_* 차이를 확인한다. `pg_stat_statements` 설치·preload/권한/확장 버전, deep의 별도 `pg_wait_sampling` 요구도 남아 있다. `pgrowlocks`/pageinspect/pg_buffercache 등 위 원천 목록의 모든 확장을 기본 설치·실행한다는 뜻이 아니다.

중복 키 검사는 의미상 중복 수집 전체 제거가 아니다. legacy와 tier에 일부 wait/WAL/SLRU 집계가 여전히 공존한다. 또한 기본 deep bloat의 최근 VACUUM/ANALYZE는 수동·자동 중 최근 시각으로 정정됐지만 모두 NULL이면 SQL의 1970년 대체값에 따른 큰 경과시간을 반환할 수 있다. 물리 bloat로 해석하거나 help의 -1 설명만 신뢰하지 않는다.

세션 상세는 기본 tier에서 분리되었다. 활성 세션 수·락 집계·horizon 같은 숫자는 유지하고, 다른 롤의 SQL 원문은 pg_read_all_stats 등 권한을 갖춘 수동 진단으로 조회한다. 메모리 파일은 **조회 연결 자신**만 보여 주므로 exporter 연결에서 호출하면 그 exporter의 메모리다. auto_explain 파싱·원문 영속 저장·계획 비교 UI는 이 변경의 구현 범위가 아니다.

양 저장소에서 `python -B`로 `test_collector_matrix_sync.py`, `pg_gap_metrics_test.py` 모두 종료코드 0. 전체 tier 병합 56개/bronze 23개, 신규 gap 11종 정적 검증 통과다(**2026-10-15 당시 수치 — 2026-10-19 재측정값은 §3.5 참조**). 실제 DB/Exporter 실행·버전별 호환·배포·부하/비용 측정 결과는 아니다.


### 3.5 (2026-10-19 추가) 공식 통계 뷰 공백 보완 — 3단계 커스텀 누적분

> **상태: 잠정(INTERIM) 보완분 — 최종 감사 완료가 아니다.** 2026-10-19 공식 PDF(PostgreSQL 17.10, 3075쪽)와 현행 소스(YAML/SQL 원문) 대조의 1차 결과이며, 후속 회차에서 항목이 추가·정정될 수 있다. 버전 표기는 **PG17.10 공식 매뉴얼을 기준선**으로 하고 PG18 신설·제거 필드만 'PG18+' 로 따로 적는다(실측 예: PG17 매뉴얼 본문에 `op_bytes`·`pg_stat_recovery_prefetch`·`pg_stat_progress_copy`·`pg_stat_progress_basebackup`·`pg_stat_gssapi`·`pg_statio_all_sequences` 는 존재하고, `read_bytes`/`write_bytes`/`extend_bytes` 와 `parallel_workers_launched` 는 **등장하지 않는다** = PG18 신설).


> §3.4 의 "전체 tier 병합 56개/bronze 23개"는 **2026-10-15 당시 수치(역사적 기록)** 다. 2026-10-19 오프라인 재측정값은 이 절 끝의 표로 갱신한다.
> 아래는 YAML/SQL 원문 대조 결과이며 **실 DB·Exporter 실행·배포·부하 측정을 하지 않았다.** 이름은 query key 이고 실제 시계열은 값 컬럼이 붙는다.

| 지표명 (위치) | tier · master · cache · 라벨 | 수집 방법 / 원천 | 수치 변화가 의미하는 상황과 판독 경계 |
|---|---|---|---|
| `pg_std_subscription_workers` (standard.yaml) | standard · `master: true` · 60s · 라벨 없음 | `pg_stat_subscription`(PG10+) 집계 6지표(GAUGE) | 논리 복제 워커가 떠 있는지·메시지를 언제 받았는지. **이 뷰는 공유 카탈로그 `pg_subscription` 과 조인하고 `subdbid` 필터가 없어 클러스터 전체 범위다** → `database` 라벨을 붙이지 않고 프라이머리에서 1회 수집한다. `max_message_receipt_age_seconds` 상승은 **apply 지연이 아니다**(퍼블리셔 유휴 시에도 증가). 메인 워커만 대상이며 PG16+ `leader_pid` 가 있는 병렬 apply 워커는 제외. 비활성 구독도 `main_workers_not_running` 에 포함 → 단독 경보 금지 |
| `pg_std_recovery_prefetch` (standard.yaml) | standard · `master: true` · 60s · 라벨 `prefetch_mode` (metric definitions 13개 = GAUGE 7 + COUNTER 6) | `pg_stat_recovery_prefetch`(PG15+). `to_regclass`+`pg_is_in_recovery()` 가드 뒤 `query_to_xml` | 스탠바이 WAL 재생이 프리페치로 커버되는가(`prefetch`/`hit` COUNTER) vs 재생 지점보다 얼마나 앞서 읽고 있는가(`wal_distance`/`block_distance`/`io_depth` GAUGE). 프라이머리·PG14 이하에서는 `applicable=0`, COUNTER 는 SQL NULL → exporter v0.16 에서 **NaN 노출**(시계열 소멸 아님). Aurora 공유 스토리지 재생과 의미가 다르다 |
| `pg_std_connection_security` (standard.yaml) | standard · `master: true` · 300s · 라벨 `backend_type` (GAUGE metric definitions 8개) | `pg_stat_activity` + `pg_stat_ssl`(PG9.5+) + `pg_stat_gssapi`(PG12+), `backend_type='client backend'` · 자기 PID 제외 | 평문·구버전 TLS(`SSLv2`/`SSLv3`/`TLSv1`/`TLSv1.1`)·GSS 암호화 접속 분포. `ssl IS NULL` 은 평문이 아니라 **가시성 없음**(`tls_visibility_unknown`), 로컬 소켓도 `non_tls_connections` 에 포함되어 자동으로 "비보안"이 아니다. 프린시펄·사용자 식별자는 라벨로 내보내지 않는다. **GSSAPI 를 RDS 미지원으로 적지 않는다**(RDS for PostgreSQL 은 Kerberos/GSSAPI 인증 지원) |
| `pg_std_catalog_health` (standard.yaml) | standard · `master: false` · 300s · 라벨 `database` | `pg_stat_sys_tables`/`pg_stat_sys_indexes`/`pg_statio_sys_tables`/`pg_statio_sys_indexes` 합계 11지표 | 카탈로그 dead tuple·카탈로그 인덱스/힙 I/O. `pg_stat_user_*` 가 카탈로그를 구조적으로 제외하므로 2단계·기존 커스텀에서 보이지 않던 영역이다(DDL·임시객체가 많은 환경의 카탈로그 bloat 신호). **DB 범위**라 DB별 접속 필요. 누적값이지만 reset·DDL 로 감소 가능 → **GAUGE 선언**(`rate()` 전제 금지), `dead_tuples` 는 추정치이며 물리 bloat 아님 |
| `pg_deep_sequence_io` (deep.yaml) | deep · `master: false` · 3600s · 라벨 `database`,`scope` | `pg_statio_all_sequences`, `scope`=`user`/`system` 2값 | 시퀀스 블록 읽기/버퍼 히트. **`nextval` 호출 수가 아니고 시퀀스 캐시 적중률도 아니다.** 시퀀스 이름 라벨은 만들지 않으며, 해당 scope 에 시퀀스가 없으면 행 자체가 없다 |
| `pg_deep_fk_topology` (deep.yaml) | deep · `master: false` · 3600s · 라벨 `database` | `pg_constraint`(`contype='f'`, `conparentid=0`) `MATERIALIZED` 1회 스캔 | FK 의존 규모(`foreign_keys`, `child_tables`, `parent_tables`, `not_validated`, `max_outgoing/incoming_per_table`). 참조 무결성 검사로 인한 잠금/대기(예: BufferContent 증거) 조사 시 배경값. **경합의 증거가 아니라 토폴로지**이며 파티션 자식 복사본은 제외, FK 삭제 권고는 포함하지 않는다 |
| `pg_std_maintenance_progress` **확장** (standard.yaml) | standard · `master: true` · 60s · 라벨 없음 | 기존 create_index/analyze/cluster 9개 + COPY(`pg_stat_progress_copy`, PG14+) 7개 + basebackup(`pg_stat_progress_basebackup`, PG13+) 7개 = **GAUGE metric definitions 23개** (metric definitions 기준이며 실제 시계열 수는 라벨 카디널리티에 따라 달라진다) | "지금 느린 원인이 대량 적재/백업인가"를 구분. `copy_bytes_processed`·`basebackup_bytes_streamed` 는 **현재 실행 중 작업의 스냅샷 합이며 누적 카운터가 아니다**(종료 시 감소). 총량 미지 작업은 `*_unknown_total` 로 분리하고 비율에서 제외(산출 불가 시 `-1`). `basebackup_running` 은 스트리밍 `BASE_BACKUP` 세션 수이며 **RDS/Aurora 관리형 스냅샷 진행률이 아니다** |
| `pg_opt_function_stats` (`optional-pg-function-stats.yaml`) | **기본 빌드 제외(opt-in)** · `master: false` · 300s · 라벨 `database`,`tracking_mode` | `pg_stat_user_functions`. `--optional pg-function-stats` 또는 `PG_OPTIONAL_QUERIES` | PL/함수 중심 워크로드의 호출 수·총/자기 실행시간. **원천이 `track_functions≠none` 을 요구하고 그 설정 자체가 애플리케이션 실행 경로 계측 비용을 더하므로 기본 OFF 다. 이 파일은 설정을 바꾸지 않는다.** `tracking_enabled`/`tracking_mode` 는 수집 세션이 보는 값, `total_seconds` 는 중첩 호출 중복 계상 가능 |
| `ondemand-sql/fk-topology-detail.sql` | 수동 SELECT (metric 아님) | 읽기 전용, `LIMIT 50` | child/parent 스키마·테이블별 FK 수와 `not_validated`. 집계값이 조사를 정당화한 뒤 수동 실행. **`LIMIT` 은 출력 상한이며 카탈로그 스캔 비용 상한이 아니다.** 온디맨드 수동 파일은 4개 → **5개** |

**Custom 표기**: 위 신규 6건과 `pg_std_maintenance_progress` 확장분은 **○(필요하여 실제 수집·기본 배선)**, `pg_opt_function_stats` 는 **□(필요하나 서비스 부하 예상 → 사용자 명시 추가/enable)** 다. □ 는 미구현·미확인이 아니다.

**E0/E+ 경계 정정**(§2.1·§2.3 과 함께 읽는다): postgres_exporter v0.16.0 의 기본 활성 목록에 `statio_user_tables` 가 포함되므로 이는 **E0** 다. `statio_user_indexes` 와 `stat_wal_receiver` 는 **opt-in 컬렉터 플래그(E+)** 이며 **신규 Custom 이 아니다.** `stat_wal_receiver` 배선은 담당자가 `PG_ENABLE_WAL_RECEIVER`(기본 **false**) 검증 후 플래그를 주입하는 방식으로 작업 완료를 보고했다(`auto-discovery/discovery.sh:528-539` 확인). legacy `pg_stat_io` 바이트 환산(**PG16/17 = 횟수 × `op_bytes`, PG18 = `op_bytes` 제거 후 `read_bytes`/`write_bytes`/`extend_bytes` 신설**)과 nullable 처리 보정, `pg_rt_checkpointer_stats`/`pg_rt_database_counters` 확장(`parallel_workers_to_launch`/`parallel_workers_launched` 는 **PG18+ 신설**이며 PG16 이 아니다)은 **다른 담당자 진행 중**이므로 완료·검증 완료로 인용하지 않는다.

**NULL 표기 규약**: `*_supported`/`applicable`=0 은 뷰·함수·권한 부재(쿼리 실패 아님), `-1` 은 명시적 산출 불가 대체값(실측 0 과 구분), SQL NULL 은 exporter v0.16 `util.go` `dbToFloat64(nil)` 결과로 **NaN 노출**(미발행·시계열 소멸 아님), 행 없음은 시계열 자체가 없음이다.

| 2026-10-19 오프라인 재측정 | 값 |
|---|---|
| 기본 빌드(legacy + 전체 tier) | **PRODUCTION 59건 / WORKSHOP 59건 (양 repo 동일)**. 등급별로 bronze(realtime) 19건 / silver(realtime+standard) 45건 / gold(전체) 59건, 양 repo 동일. `pg_std_vacuum_horizon_session_cohort` 는 **Production 에도 추가되어 WORKSHOP 전용이 아니다** |
| bronze(`--tiers realtime`) | 양 저장소 **19건** (legacy 17 + realtime 6 − 동일 SQL 중복 4) |
| opt-in 파일 | 4개 → **5개**(`pg-buffercache`, `pg-function-stats`, `pg-visibility`, `pg16-io-fsync`, `pgstattuple-bloat`) |
| 테스트(DB 미접속, `python3 -B`) | `pg_gap_metrics_test.py`·`pg_stats_extensions_test.py`·`pg_exporter_options_test.py` 양 저장소 exit 0. `pg_version_compat_test.py` 1차 exit 1(FAIL 1건) → **테스트 오탐 수정 후 재실행 양 저장소 exit 0** |

공식 통계 뷰·컬럼의 전수 커버리지는 주장하지 않는다. 실제 `/metrics` 노출 이름·값, 버전별 실행 결과, 배포·커밋은 확인하지 않았다.

---

## New Relic·Datadog PostgreSQL 수집 방식: 실제 호출 경로 비교

기준: 2026-10-15 공개 소스 정적 검토. New Relic `nri-postgresql`은 커밋 `9e48f8e481a5586b5c87b30cc39c351e41c400ad`, Datadog은 출처 등록부의 파일별 커밋을 기준으로 한다. 아래는 수집 구조 비교이며 DB 부하·오버헤드를 실측한 결과가 아니다.

**New Relic도 `pg_stat_activity`를 조회하고 `EXPLAIN (FORMAT JSON)`을 실행한다.** 다만 “확장이 없으면 무조건 폴백” 또는 “조회한 모든 세션에 EXPLAIN”이라는 설명도 정확하지 않다. 실제 상위 호출부는 `cp.IsRds`로 분기하며, RDS 경로는 세션 쿼리와 slow-query 목록을 정규화해 일치하는 항목을 선별한다. [[NR1]](https://github.com/newrelic/nri-postgresql/blob/9e48f8e481a5586b5c87b30cc39c351e41c400ad/src/query-performance-monitoring/query_performance_main.go) [[NR2]](https://github.com/newrelic/nri-postgresql/blob/9e48f8e481a5586b5c87b30cc39c351e41c400ad/src/query-performance-monitoring/performance-metrics/slow_query_metrics.go)

| 비교 항목 | New Relic nri-postgresql | Datadog postgres 체크 |
|---|---|---|
| 기본 원천 | `pg_stat_statements`, 별도 세션·대기·블로킹 쿼리 | `pg_stat_statements`, `pg_stat_activity` 등 |
| 기능 활성화 | `EnableQueryMonitoring=false` 기본값, 명시적 활성화 필요 | DBM 및 엔진별 query_metrics/samples/activity 설정 필요 |
| RDS/Aurora 경로 | `IsRds` 분기. `pg_stat_activity`의 쿼리 텍스트를 읽고 slow-query 목록과 정규화 문자열로 매칭 | 지원환경 설정에 따라 쿼리 지표와 활성 세션 스냅샷 수집 |
| 비RDS 경로 | 개별 샘플은 `pg_stat_monitor` 적격성 확인 후 조회. 확장 미충족 시 해당 함수는 nil 반환. RDS 경로로 자동 전환된다고 하지 않음 | `pg_stat_statements` 및 세션 원천을 사용. NR 확장 요구와 동일하지 않음 |
| 조회 범위 | slow-query 목록 기본 count 20. 비RDS 개별 샘플은 queryid별 `min(count,10)`. `IndividualQueryFromPgStat`, 일부 wait 조회에는 LIMIT 없음 | 원시 세션 조회와 전송 샘플 제한은 별개. 모든 조회가 고정 LIMIT로 제한된다는 근거 없음 |
| EXPLAIN 대상 선별 | RDS는 활동 텍스트와 일치한 slow-query 항목. 비RDS는 수집된 개별 샘플. 두 경로가 같은 `PopulateExecutionPlanMetrics`를 호출 | 샘플 후보에 대해 계획 수집 시도, 파라미터 쿼리용 전용 처리 경로도 존재 |
| 실행계획 생성 | 실제 텍스트에 `EXPLAIN (FORMAT JSON)` 실행, 결과의 plan node를 구조화. `GeneratePlanID()`는 수집기의 식별자 생성이며 서버 계획 캐시 적중의 증거가 아님 | 설치한 `datadog.explain_statement()` 등으로 ANALYZE 없는 계획 요청. 조건에 따라 계획 수집 실패/누락 가능 |
| 쿼리 본문 실행 | 확인한 경로는 ANALYZE 없음. 일반적인 실행계획 생성이며 본문 실행 결과를 측정하는 EXPLAIN ANALYZE와 다름 | 동일. opt-in auto_explain은 이미 수행되는 운영 실행의 계획 로깅으로 별도 구분 |
| 재EXPLAIN 억제 | 확인한 함수에 Datadog과 동일한 키별 cooldown을 확인하지 못함. 전체 수집기에서 없다고 단정하지 않음 | 기본 설정 기준 query signature별 60초 cooldown, 동일 query/plan 샘플은 240초 cooldown. MySQL의 45초와 다름 |
| wait/blocking | `pg_stat_activity` 직접 조회 경로 및 확장 기반 경로가 존재. “세션 폴링 없음”은 잘못된 설명 | query activity 및 엔진별 세션·wait 분석. 상세 지원은 설정·환경 확인 |
| 쿼리 수와 DB 비용 | 결과 LIMIT는 스캔·정렬·플래닝 비용 상한이 아님. RDS 활동 조회 무LIMIT도 모든 활동 쿼리를 EXPLAIN한다는 뜻은 아님 | 키별 cooldown은 새로운 서로 다른 쿼리 다수의 총비용 상한이 아님 |

NR의 기본 응답시간 설정은 1ms, count는 20으로 정의돼 있지만 **같은 설정이 모든 SQL 경로의 WHERE/LIMIT에 동일하게 적용된다고 일반화하지 않는다**. RDS 매칭은 현재/마지막 활동 텍스트를 얻지 못하면 누락될 수 있고, 정규화 문자열 일치는 실행 당시의 파라미터·계획과 완전히 같은 증거가 아니다. 양사 모두 수집 시점·권한·캐시·통계 리셋·샘플링 한계가 있다.

확인한 NR 주요 파일: [[NR3]](https://github.com/newrelic/nri-postgresql/blob/9e48f8e481a5586b5c87b30cc39c351e41c400ad/src/query-performance-monitoring/performance-metrics/individual_query_metrics.go), [[NR4]](https://github.com/newrelic/nri-postgresql/blob/9e48f8e481a5586b5c87b30cc39c351e41c400ad/src/query-performance-monitoring/performance-metrics/execution_plan_metrics.go), [[NR5]](https://github.com/newrelic/nri-postgresql/blob/9e48f8e481a5586b5c87b30cc39c351e41c400ad/src/query-performance-monitoring/queries/queries.go), [[NR6]](https://github.com/newrelic/nri-postgresql/blob/9e48f8e481a5586b5c87b30cc39c351e41c400ad/src/args/argument_list.go).

Datadog PostgreSQL 핵심 파일: [[DD1]](https://github.com/DataDog/integrations-core/blob/d8673729ea7f7604c526eebfd3c6d5dd3e45e617/postgres/datadog_checks/postgres/statement_samples.py), [[DD2]](https://github.com/DataDog/integrations-core/blob/342217d48c87cf6328cb0264961905b9c48f712f/postgres/datadog_checks/postgres/statements.py). 정확한 기본값·라이선스·데이터 마스킹과 실제 수집 주기는 대상 버전의 설정 및 PoC에서 확인한다.


## Datadog DBM 대비 보유 기능과 남는 격차

이번 확인은 WORKSHOP/PRODUCTION의 수집 쿼리·도구·구성을 읽은 정적 검토다. YAML에 정의된 기능을 미구현이라고 하지 않되, 실제 운영 수신·대시보드 표시를 검증했다고도 하지 않는다.

| 영역 | 현재 DBOPS에서 확인한 것 | Datadog 대비 남는 부분 |
|---|---|---|
| Top SQL 집계 | `custom-metrics/postgresql/standard.yaml`의 `pg_std_top_sql_by_time`, 누적 실행시간 상위 20개 집계 정의 | Datadog은 query metric·정규화 SQL·시간구간별 분석 UI를 제공. 누적 Top20는 최근 급증 쿼리를 놓칠 수 있고 top-N 교체/통계 reset에 주의 |
| SQL 텍스트 | 숫자 메트릭에는 digest/queryid 중심, SQL 전문은 온디맨드 진단과 구분 | ID→정규화 SQL 매핑을 지속 저장·검색하는 전용 경로는 확인 범위에서 찾지 못함 |
| 실행계획 | 온디맨드 EXPLAIN 도구 존재 | 계획의 지속 캡처·마스킹·서명·이력 비교 제품 기능은 별도. 비용 값 하나를 metric으로 추가해도 계획 전문을 복원할 수 없음 |
| 블로킹 | realtime 집계 쿼리와 온디맨드 관계 진단을 구분 | 숫자 edge/count만으로 과거 PID/스레드·SQL 관계 그래프를 복원할 수 없음. Datadog의 엔진별 지원 및 샘플 누락 조건도 확인 필요 |
| 앱 연계 | ADOT 관련 구성 존재와 query↔trace 연결 구현은 다른 사실 | 명시적인 앱 context 전파·query 식별·trace 저장 검증이 필요. Application Signals의 기존 calling-services 지원도 인정해야 함 |
| 화면 | 메트릭·Grafana 구성 존재 | 일부 디렉터리에 엔진명 JSON이 없다는 사실만으로 전체 UI 부재를 단정하지 않음. Datadog Query Details/plan 비교와 동등한 흐름은 확인하지 못함 |

AWS Advanced는 지원 PostgreSQL 환경에서 락 분석·이력을 이미 제공하며 Aurora PostgreSQL의 실행계획도 지원한다. 이를 커스텀의 고유 기능으로 표시하지 않는다. 우리 `pg_rt_blocking_sessions`의 query_start 기반 경과시간은 정확한 락 대기 시작시각이 아니다.

권장 순서는 기존 시계열의 정상 수신·단위·무데이터를 먼저 검증하고, 필요한 SQL/plan/lock 전문에 한해 별도 저장·접근통제·이력 UI를 설계하는 것이다. 이 문서 작업에서 수집기 구현·배포는 변경하지 않았다. [[1]](https://docs.datadoghq.com/database_monitoring/query_metrics.md) [[2]](https://docs.datadoghq.com/database_monitoring/data_collected.md) [[3]](https://docs.datadoghq.com/database_monitoring/connect_dbm_and_apm.md)


## 결론

| 관측 범주 | AWS 원천·Advanced | 기본 Exporter | 커스텀 집계 / 별도 진단 |
|---|---|---|---|
| AAS·wait·Top SQL | 제공 | stat_statements 옵션; 동일 AAS 분석은 아님 | Top20 집계 정의 있음 |
| table·vacuum·WAL·XID | AWS에도 일부 제공 | stat_user_tables/replication_slot 등, wraparound opt-in | horizon·TOAST·slot risk 등 원인 후보 보강 |
| 락 관계 | 지원 PG Advanced에서 제공 | count/모드별 수집, 전문 이력 없음 | blocked scalar 상시 정의 + PID/SQL 상세 온디맨드 |
| 실행계획 이력 | Aurora PG 조건부; RDS PG 지원표 밖 | 없음 | 온디맨드 EXPLAIN과 지속 저장은 별개 |
| bloat·인덱스 후보 | AWS 전용 기능과 동등성은 항목별 확인 | dead tuple 등 대리값·일부 옵션 | 제한된 실측/의존성 평가. 삭제 안전 보증 아님 |
| OS·앱 연계 | EM/Application Signals 조건부 제공 | DB exporter만으로 불가 | 호스트/앱 계측 별도 |

Aurora/RDS는 동등한 DB 카운터를 Exporter로 우선 수집하고 AWS 고유 분석을 유지한다. EC2 PG는 exporter 방식과 CloudWatch agent의 Database Insights 지원을 실제 요구·비용으로 선택한다. 커스텀은 부족한 운영질문에 집중하고 SQL/plan/사건 전문 저장 및 앱 연계는 별도 설계한다.



## 상용 비교표·출처와 함께 읽기

CloudWatch Database Insights, Datadog, New Relic, Grafana Cloud의 수집 항목과 제품 기능 비교는 `db-monitoring-platform-comparison_ko.md`를 따른다. 공개 수집기 GitHub 파일·고정 버전·실제 열람 URL은 `db-monitoring-collector-sources_ko.md`에 수록했다. 동일 기능은 AWS와 Exporter 양쪽에 표시하고, 실제 수집 경로는 의미·단위·차원이 동등할 때 직접 DB 접속형 Exporter를 우선한다. YACE는 CloudWatch API 기반이므로 이 방식만으로 호출 비용이 줄지 않는다.
