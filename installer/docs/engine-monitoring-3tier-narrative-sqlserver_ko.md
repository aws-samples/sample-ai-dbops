# SQL Server 모니터링 3단계 강화 서사: AWS 기본 → +Exporter → +커스텀

> **최종 코드 기준**: PRODUCTION `04e1021be8583772ac37802c93c4c6b8ccb09aa5` / WORKSHOP `edca4dde36fba38ac3733f125a2b2a2ddc7a2772`. **문서 개정**: 2026-10-15 18:05 KST. `custom-metrics/COLLECTOR_SYNC_NOTES_ko.md`와 최종 SQL·수집기 입력·배포 참조를 대조했다. 정적 확인이며 실제 DB 실행·Exporter 수신·배포·부하/비용 실측 증거는 없다.

> **대상**: Amazon RDS for SQL Server (일부 항목은 EC2 자체설치/온프레미스 공통)
> **최초 작성일**: 2026-09-27 · 현행 코드 대조일: 2026-10-15
> **관점**: "무엇을 모니터링할 수 있는가"를 세 단계로 **누적**하여 서술한다. 각 단계는 앞 단계를 대체하는 것이 아니라 **앞 단계가 못 보던 사각지대를 채우는 강화(reinforcement)**다.
> **표기**: 지원 수집 가능 / 지원(요약) 요약·집계 형태만 / 조건부 추가 설정(커스텀 collector 등) 필요 / 미지원 불가
> **근거**: 본 문서는 검증된 표준 DMV·AWS 공식 메트릭·공개 오픈소스 도구(awaragi/prometheus-mssql-exporter, burningalchemist/sql_exporter)에만 근거하며, 존재하지 않는 메트릭은 기재하지 않는다.

---

## 2026-10-15 판독 기준과 수집 원칙

이 문서는 **수집 가능한 원천**, **현재 저장소에 정의된 쿼리**, **운영 환경에서 실제 수신한 데이터**를 구분한다. 이번 검증은 공식 문서·공개 코드·로컬 YAML의 정적 대조이며 실제 배포·DB 실행·부하/비용 측정을 하지 않았다. 뒤의 관측 목록에는 온디맨드 진단 가능 항목도 포함되므로, 모든 항목이 현재 숫자 메트릭으로 상시 저장된다는 뜻은 아니다.

- **기능표는 중복 지원을 모두 표시한다.** 실제 수집에서는 의미·단위·차원·집계·측정범위가 동등한 지표를 **DB 직접 접속형 Exporter로 우선 수집**해 CloudWatch API 호출을 줄인다. YACE는 CloudWatch API를 호출하므로 같은 절감 논리를 적용하지 않는다. AAS·AWS 호스트·서비스 고유 지표는 별도 유지한다.
- CloudWatch 서비스 메트릭, Enhanced Monitoring, Database Insights Standard/Advanced는 소스·활성화·요금이 다른 계층이다. 통합 화면이 있다는 이유로 모두 무료 또는 자동 활성이라고 하지 않는다. 일반 DB exporter와 RDS 호스트 OS 관측도 구분한다.
- **숫자 집계 / 온디맨드 전문 / 전문의 지속 저장·검색 UI**는 서로 다른 기능이다. SQL·세션 ID·플랜 JSON을 무제한 Prometheus label로 저장하지 않는다. 수집하지 않은 과거 사건은 복원할 수 없다.
- 표의 기본/옵션은 collector 버전과 실제 실행 플래그에 따라 다르다. SQL 그룹 키와 최종 `/metrics` 이름도 다를 수 있다. 주기는 예시이며 scrape·캐시·DB 쿼리 실행 간격을 각각 확인한다.
- 이후의 '보강'은 앞 단계나 상용 제품에 기능이 없다는 뜻이 아니다. 상세 상용 비교와 근거는 `db-monitoring-platform-comparison_ko.md`, `db-monitoring-collector-sources_ko.md`를 따른다.

### AWS 기능 범위 확인

RDS SQL Server는 Advanced 실행계획 분석 지원 범위에 포함된다. 반면 PostgreSQL용 Advanced SQL lock 분석을 SQL Server에도 제공한다고 확대하지 않는다. Query Store 집계 메트릭과 계획 전문·이력·비교 UI는 다른 기능이다.

근거: [[AWS]](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Database-Insights.html)


## 서사의 뼈대: 세 단계가 각각 무엇을 강화하는가

| 단계 | 수집 수단 | 한 문장 요약 | DB 접속 | 주기 조정 |
|------|-----------|--------------|:-------:|:---------:|
| **1단계: AWS 기본** | CloudWatch Database Insights (CloudWatch 기본 메트릭 + Performance Insights + Enhanced Monitoring) | **인프라·OS·엔진 부하(AAS)·대기 이벤트·Top SQL**을 관리형으로 즉시 확보 | 불필요 | AWS 관리(CW 기본 60초·PI AAS 1초는 고정, **Enhanced Monitoring은 1~60초 범위에서 사용자 설정 가능**이므로 '전부 조정 불가'는 아님) |
| **2단계: +기본 Prometheus Exporter** | awaragi/prometheus-mssql-exporter (하드코딩 ~25종) | **엔진 내부 카운터를 Prometheus 시계열로 통합**: AWS 종속 없이 온프레미스·멀티클라우드와 동일 도구로 관측 | 필요 | Prometheus scrape 간격 조정 |
| **3단계: +커스텀 스크립트(DMV)** | 표준 DMV 직접 쿼리 (dm_exec_*, dm_os_*, dm_tran_*, dm_db_*, dm_hadr_*) | **블로킹 집계·wait_stats·인덱스·Version Store·CPU 압력 보강. 데드락/계획 원문은 수동 SQL로 분리** | 필요 | 3-tier(realtime 초 / standard 분 / deep 시간) 조정 |

**핵심 논지**: 1단계는 넓고 관리형이지만 SQL Server 고유의 세밀한 원인 규명에는 미치지 못한다. 2단계는 데이터를 AWS 밖 시계열 생태계(Prometheus/Grafana)로 옮기지만, 기본 Exporter는 고정 메트릭이라 커버리지 자체는 1·3단계와 중복이 크다. 3단계는 DMV를 직접 쿼리하여 "누가 누구를 막는가", "무엇을 대기하는가"의 **근본 원인 후보**를 보강하는 계층이다.

---

## 1단계: AWS 기본 모니터링으로 가능한 것

Amazon RDS for SQL Server는 AWS 콘솔 활성화만으로 세 가지 관리형 축을 제공한다. 이 셋을 통합한 것이 **CloudWatch Database Insights**다.

- **CloudWatch 기본 메트릭**: 하이퍼바이저 관점의 인프라 지표 (네임스페이스 `AWS/RDS`, 1분 주기)
- **Performance Insights**: 엔진 부하(DB Load/AAS)를 대기 유형·Top SQL·호스트·사용자·DB 차원으로 분해 (1초 수집, 1분 CloudWatch 발행)
- **Enhanced Monitoring**: 인스턴스 내부 OS 지표를 에이전트로 직접 수집 (최소 1초 주기, CloudWatch Logs 저장)

### 1.1 감지·진단할 수 있는 상황 (상세)

**① 인프라·OS 포화 (CloudWatch + Enhanced Monitoring)**
- CPU 포화: `CPUUtilization`(하이퍼바이저) + Enhanced Monitoring `cpuUtilization.{user,kern,idle}`(인스턴스 내부, 1초). 하이퍼바이저 오버헤드까지 교차 검증 가능.
- 메모리 압박: `FreeableMemory`, `SwapUsage` + Enhanced Monitoring `memory.sqlServerTotKb`(★ SQL Server 프로세스가 실제 커밋한 메모리), `physAvailKb`.
- 스토리지 소진: `FreeStorageSpace`, `FreeStorageSpaceLogVolume`(전용 로그 볼륨).
- 디스크 I/O 병목: `ReadIOPS`/`WriteIOPS`, `ReadLatency`/`WriteLatency`(≥20ms 경고), `DiskQueueDepth`.
- 네트워크·크레딧: `NetworkReceive/TransmitThroughput`, T 인스턴스 `CPUCreditBalance`, gp2 `BurstBalance`, `EBSIOBalance%`.
- 프로세스/스레드/핸들 관측: Enhanced Monitoring `processList`(PID·CPU%·MEM%), `system.{handles,processes,threads}`: RDS는 OS 셸 접근이 불가한데도 이 계층을 노출한다.

**② 엔진 부하와 병목의 방향 (Performance Insights)**
- **DB Load(AAS, Average Active Sessions)**: `DBLoad`, `DBLoadCPU`, `DBLoadNonCPU`. `DBLoadRelativeToNumVCPUs > 1`이면 CPU 병목 가능성: 엔진이 "얼마나 바쁜가"를 vCPU 수 대비로 판단.
- **대기 유형(Wait Types) 분해**: `PAGEIOLATCH_*`(데이터 I/O), `WRITELOG`(로그 쓰기), `LCK_M_*`(잠금), `CXPACKET/CXCONSUMER`(병렬), `SOS_SCHEDULER_YIELD`(CPU), `ASYNC_NETWORK_IO`(느린 클라이언트), `RESOURCE_SEMAPHORE`/`MEMORY_ALLOCATION_EXT`(메모리), `THREADPOOL`(워커 고갈). DB Load를 이 대기 차원으로 슬라이싱하여 병목의 방향을 판별.
- **Top SQL**: DB Load 기여도 상위 SQL, 지원되는 SQL 실행 통계·대기 이벤트. Advanced는 실행계획 분석을 제공하지만 PG 전용 lock 분석을 SQL Server에 일반화하지 않는다.
- **차원 슬라이싱**: Waits/SQL/Hosts/Users/Databases 5차원으로 부하 분해.

**③ SQL Server 전용 Native Counter (Performance Insights)**
- 버퍼: `Buffer cache hit ratio`(≥99% 권장), `Page life expectancy`(≥300s 권장), `Page reads/writes/lookups`.
- 메모리: `Memory Grants Pending`(0이 아니면 메모리 압력).
- 잠금·동시성: `Processes blocked`(차단된 프로세스 수), `Number of Deadlocks`, `Latch Waits`.
- 처리량: `Batch Requests/sec`, `SQL Compilations/Re-Compilations/sec`, `Write Transactions`, `Log Flushes`/`Log Flush Waits`/`Log Bytes Flushed`.
- 접근 방식: `Page Splits`, `Forwarded Records`(힙 단편화 조기 신호).

**④ RDS·SQL Server 전용 상태 (CloudWatch)**
- **TempDB**: `TempDbDataFileUsage`(%), `TempDbLogFileUsage`(%), `TempDbAvailableDataSpace`, `TempDbAvailableLogSpace`: RDS가 관리형으로 노출하는 tempdb 사용률.
- **Agent Job 실패**: `FailedSQLServerAgentJobsCount`(지난 1분간 실패 작업 수).
- **복제 지연**: `ReplicaLag`/`ReadReplicaLag`, RDS Multi-AZ 상태.

**⑤ 로그 기반 이벤트 (CloudWatch Logs)**
- SQL Server 에러 로그, 로그인 실패, 데드락/장기 대기 이벤트, I/O 지연 경고를 CloudWatch Logs로 수집·검색.

### 1.2 1단계 요약표: 모니터링 범주 → 감지 가능 상황 → 사용 지표

| 모니터링 범주 | 감지 가능 상황 | 사용 지표(대표) |
|---------------|----------------|-----------------|
| 인프라(CloudWatch) | CPU/메모리/스토리지/디스크 I/O 포화, 크레딧 소진 | `CPUUtilization`, `FreeableMemory`, `FreeStorageSpace`, `ReadLatency`, `DiskQueueDepth`, `BurstBalance` |
| OS 내부(Enhanced Monitoring) | 인스턴스 내부 실측 CPU·프로세스·스레드·핸들, SQL Server 커밋 메모리 | `cpuUtilization.*`, `memory.sqlServerTotKb`, `processList`, `system.threads/handles` |
| 엔진 부하(PI) | 엔진이 바쁜가, CPU 병목인가, 무엇을 대기하는가 | `DBLoad`, `DBLoadRelativeToNumVCPUs`, Wait Types, Top SQL |
| 엔진 카운터(PI) | 버퍼 적중률·PLE·메모리 부여 대기·컴파일·잠금 카운터 | `Buffer cache hit ratio`, `Page life expectancy`, `Memory Grants Pending`, `Processes blocked`, `Number of Deadlocks`, `Batch Requests` |
| RDS 전용 상태 | tempdb 사용률, Agent Job 실패, 복제 지연 | `TempDbDataFileUsage`, `FailedSQLServerAgentJobsCount`, `ReplicaLag` |
| 로그 이벤트 | 에러·로그인 실패·데드락·I/O 경고 | CloudWatch Logs (error log) |

### 1.3 1단계의 한계

- **원인의 "방향"은 알아도 "주범"은 못 짚는다**: `Processes blocked`가 5라는 것은 알지만 *어느 세션이 어느 세션을 어떤 SQL로 막고 있는지*(블로킹 체인 가·피해자 양쪽)는 알 수 없다. `Number of Deadlocks`는 세지만 *데드락 그래프·원인 SQL 전문*은 없다.
- **wait_stats 상세 부재**: DB Load의 대기 차원은 "지금 대기 중"의 요약이며, 인스턴스 재시작 이후 **누적 대기 통계(`dm_os_wait_stats`) 상위 N종**을 필터링해 병목의 근원을 순위화하는 뷰는 제공하지 않는다.
- **스키마·인덱스 사각지대**: 미사용 인덱스, 누락 인덱스(옵티마이저 권장), 인덱스 단편화, 메모리 Clerk별 분배 같은 스키마·엔진 내부 구조 진단이 없다.
- **Version Store/MVCC·CPU 압력 세부 부재**: 오래된 스냅샷 보유 트랜잭션(version store 홀더), Version Store 생성/정리율, Snapshot 격리 update conflict, 스케줄러 `runnable_tasks_count` 기반 CPU 압력 등은 노출되지 않는다.
- **AWS 종속 & 커스터마이징 제약**: 메트릭 집합이 AWS 사전 정의로 고정되어 임의 DMV 지표를 CloudWatch 네이티브 메트릭으로 추가할 수 없고, 온프레미스·타 클라우드와 동일 도구 체계로 통합하기 어렵다. Performance Insights Advanced·고빈도 Enhanced Monitoring은 추가 비용.

---

## 2단계: +기본 Prometheus Exporter(awaragi/prometheus-mssql-exporter) 추가 시 강화되는 영역

Prometheus 축은 SQL Server 엔진 내부 카운터를 **시계열(TSDB)로 수집**하여 Prometheus/Grafana/Alertmanager 생태계에 통합한다. **기본(Default)** 선택지는 `awaragi/prometheus-mssql-exporter`(Docker 기반 Node.js, 기본 포트 4000, MSSQL 2017/2019 검증)이며, RDS 엔드포인트로 원격 접속해 DMV를 쿼리한다(별도 컨테이너/EC2에서 실행). 필요 권한은 `GRANT VIEW ANY DEFINITION`, `GRANT VIEW SERVER STATE`.

### 2.1 주의: awaragi는 하드코딩 25종, 커스텀 쿼리 미지원

> **주의: 중요한 제약**: `awaragi/prometheus-mssql-exporter`는 소스코드(`src/index.js`)에 **하드코딩된 약 25종 고정 메트릭만** 노출하며 **커스텀 쿼리 메커니즘을 제공하지 않는다.** 추가 지표는 소스 수정/PR 기여가 필요하다.
>
> **대안**: 커스텀 쿼리가 필요하면 쿼리 구동형(query-driven)인 **`burningalchemist/sql_exporter`**(Go, MIT, 포트 9399)를 사용한다. YAML Collector로 임의 DMV를 메트릭화할 수 있으며, `mssql_standard` 표준 Collector(9종 내외 핵심 지표)를 기본 제공한다. 단, 표준 Collector도 wait_stats 상세·Top SQL·블로킹 같은 심층 지표는 커스텀 Collector 작성이 필요하다(사실상 3단계 영역으로 편입).

### 2.2 AWS 기본에서 못 보던 것 중 Exporter가 "채우는" 부분

엄밀히 말하면 awaragi의 25종 메트릭 자체는 대부분 1단계(Performance Insights Native Counter)·3단계(DMV)와 **내용이 중복**된다. Exporter가 실질적으로 강화하는 것은 *새로운 관측 항목*보다 **관측의 "형태와 소속"**이다.

- **AWS 종속 탈피: 도구 일관성**: 온프레미스·EC2·타 클라우드·RDS를 **동일한 Exporter/Grafana 대시보드/PromQL 경보**로 관측. Performance Insights는 RDS 전용이라 이 일관성을 줄 수 없다.
- **엔진 내부 카운터의 시계열화**: `mssql_page_life_expectancy`, `mssql_buffer`/`mssql_page_read_total`/`mssql_page_write_total`, `mssql_io_stall`(DB별·유형별 I/O 대기 ms), `mssql_batch_requests`, `mssql_transactions`(DB별), `mssql_log_growths`(로그 확장 횟수), `mssql_deadlocks`, `mssql_connections`(상태별)/`mssql_client_connections`(클라이언트별), `mssql_database_state`(ONLINE/SUSPECT 등 상태 코드), `mssql_database_filesize`(파일별 크기), `mssql_memory_utilization_percentage` 등을 PromQL로 자유롭게 질의·경보.
- **scrape 간격 조정 가능**: AWS 관리형과 달리 Prometheus scrape 주기(예: 15초)를 운영자가 조정.

### 2.3 이 Exporter의 명확한 한계 (고정 메트릭)

| 한계 | 설명 |
|------|------|
| **커스텀 쿼리 불가(awaragi)** | 하드코딩 25종만. wait_stats 상세·Top SQL·블로킹 체인·데드락 전문·인덱스 분석·TempDB 용도별 분해·Always On은 **미제공** → 3단계 커스텀 필수. |
| **표준 Collector의 심층 한계(sql_exporter)** | `mssql_standard`도 핵심 카운터 중심. 심층 진단은 커스텀 Collector 작성 필요. |
| **OS 레벨 지표 부재** | DB 인스턴스 접속 기반이라 OS CPU/디스크/프로세스/스레드를 볼 수 없음. RDS는 OS 접근도 불가 → 이 계층은 1단계 Enhanced Monitoring이 유일. (EC2라면 Windows exporter 별도 필요.) |
| **DMV 접근 권한 필요** | `VIEW SERVER STATE`/`VIEW ANY DEFINITION` 부여 필요. RDS는 일부 서버 수준 DMV가 제약될 수 있음. |
| **운영 부담** | Exporter 배포·업그레이드·가용성·보안(자격증명·TLS)을 직접 관리. |

### 2.4 2단계 요약표: 강화 영역 → 메트릭 → 진단 가능 상황

| 강화 영역 | 대표 메트릭(awaragi) | 진단 가능 상황 |
|-----------|----------------------|----------------|
| 도구 일관성(멀티환경) | (전체 25종을 Prometheus/Grafana로) | 온프레미스·EC2·타 클라우드·RDS를 단일 대시보드로 통합 관측 |
| 버퍼/메모리 | `mssql_page_life_expectancy`, `mssql_memory_utilization_percentage`, `mssql_total/available_physical_memory_kb` | 버퍼 압박·메모리 사용률 추세 |
| I/O | `mssql_io_stall`, `mssql_io_stall_total`, `mssql_page_read/write_total`, `mssql_lazy_write_total`, `mssql_page_checkpoint_total` | DB별·유형별 I/O 대기 누적·물리 I/O 활동 |
| 처리량 | `mssql_batch_requests`, `mssql_transactions` | 워크로드 볼륨·트랜잭션 처리량(DB별) |
| 연결·상태 | `mssql_connections`(상태별), `mssql_client_connections`, `mssql_database_state` | 연결 분포·DB 상태(SUSPECT/OFFLINE) 감지 |
| 로그·데드락(요약) | `mssql_log_growths`, `mssql_deadlocks`, `mssql_user_errors` | 로그 자동확장 빈도·데드락 발생 추세(카운트만) |

---

## 3단계: +커스텀 스크립트(DMV) 추가 시 강화되는 영역

커스텀 축은 **표준 DMV의 제한된 숫자 집계**로 원인 후보를 좁힌다. 기본 tier의 블로킹 수·깊이와 개별 세션/SQL 전문은 다르며, 모든 DMV 조회 가능성을 구현 완료로 세지 않는다. `VIEW SERVER STATE`, `VIEW DATABASE STATE` 및 버전별 PERFORMANCE STATE 계열 권한을 대상 SQL별로 확인한다.

### 3.1 실제 tier에 정의된 관측과 반환 범위

| 관측 질문 | 최종 코드 근거 | 제공되는 데이터와 한계 |
|---|---|---|
| 블로킹 규모·체인 깊이 | realtime `sqlserver_rt_blocking_sessions`, `sqlserver_rt_blocking_chain` | blocked/blocking 수, 최대 wait, 깊이·루트·idle-open-tran 집계. 세션 ID/양쪽 SQL·과거 그래프는 반환하지 않음 |
| 현재 요청·wait 분포 | realtime `sqlserver_rt_active_sessions_by_wait_session_count`, `sqlserver_rt_session_summary_session_count` | `dm_exec_requests`의 상태/wait별 count. 계측 세션 명시 제외 없음, PI AAS와 동일하지 않음 |
| 누적 wait stats | standard `sqlserver_std_wait_stats` | 노이즈 wait 제외 후 누적 횟수/총 ms/signal ms. 최종 SQL에는 TOP 25 제한 없음 |
| Top SQL CPU·reads | standard `sqlserver_std_top_sql_by_cpu`, `sqlserver_std_top_sql_by_reads` | query_hash 기준 합산 TOP20 수치. SQL 전문/계획 반환 안 함. DB 이름은 MAX(st.dbid)로 선택하므로 DB별 엄밀한 귀속으로 해석하지 않음 |
| 메모리 Clerk·파일 I/O | standard `sqlserver_std_memory_clerks_size_bytes`, `sqlserver_std_file_io` | Clerk TOP15 bytes, 파일별 누적 읽기/쓰기·bytes·stall ms. 파일명 label 보안·시계열 수 확인 |
| CPU/워커 압력 | standard `sqlserver_std_scheduler_pressure` | VISIBLE ONLINE scheduler의 runnable/work_queue/pending I/O 집계. 현재 기본 위치는 realtime이 아니라 standard |
| TempDB 공간·경합·구성 | deep `sqlserver_deep_tempdb_usage`, realtime `sqlserver_rt_tempdb_contention`, standard `sqlserver_std_tempdb_file_config` | 용도별 page 수, 현재 PAGELATCH/PAGEIOLATCH, 파일 수·크기 균일성. PFS/GAM/SGAM 원인 확정 아님 |
| Snapshot 보유·Version Store | realtime `sqlserver_rt_version_store_age`, `sqlserver_rt_version_store_kb_cntr_value` | 활성 snapshot 수·최대 나이와 생성/정리 누적 counter. 보유 세션 전문은 없음 |
| Update conflict | realtime `sqlserver_rt_update_conflict_ratio_ratio` | 대응하는 Update conflict ratio base로 나눈 비율. Snapshot Transactions를 분모로 쓰지 않음 |
| 인덱스 사용·권고·단편화 | standard index_usage, deep missing_indexes/unused_indexes/index_fragmentation | 수치와 제한된 인덱스 식별자. CREATE 문 자동 생성이나 삭제 안전 보증 아님. LIMITED 물리 조회도 비용 검증 필요 |
| Query Store·계획 캐시 | deep query_store_top_cpu/plan_regressions/plan_cache_bloat/plan_recompile_pressure | 최근 1시간 CPU 집계, 최근 1일 복수 plan의 duration 범위, 캐시 단일사용 비율·plan generation 수. 원문 XML/실제 변경 사건 이력은 없음 |
| 로그 재사용·파일 성장 | standard log_reuse_wait/file_growth_config, deep database_file_sizes | 원인 enum과 설정상 파일 한도. growth_headroom=-1은 무제한 설정, 실제 디스크 여유 보증 아님 |

Query Store 평균 컬럼은 runtime 행별 AVG이며 모든 실행을 재가중한 전체 평균으로 단정하지 않는다. 같은 쿼리에 플랜이 여러 개라는 사실이나 max/min duration 비율만으로 회귀 원인을 확정하지 않는다. 미사용 인덱스는 DMV 통계가 유지된 기간의 후보일 뿐, 안전한 삭제를 뜻하지 않는다.

### 3.2 추가 파일 존재·연결·수동 진단을 구분

| 경로 | 코드에 있는 기능 | 기본 연결 상태 |
|---|---|---|
| `sqlserver/{realtime,standard,deep}.yaml` | sql_exporter용 단일 문서, 최상위 queries/metrics. 23/38/36개 metric 정의 | PRODUCTION deploy.sh / WORKSHOP deploy-all.sh 및 central-sync.sh의 tier 입력. 등급별 활성 범위 확인, 실제 수신 미검증 |
| `mssql-nonaws-custom-collectors.yaml` | 21개 metric: 활성 요청·Top SQL·Query Store·원시 perf counter·TempDB·Agent 실패·plan XML bytes | 기본 tier 목록에 없음. collector_files와 target collector를 별도 연결해야 함. min_interval 미지정 |
| `sqlserver/optional-alwayson.yaml` | send/redo 큐·상태·마지막 commit age 6개 metric | 기본 미연결 opt-in. 자체관리에서도 AG 사용 여부·권한 확인 필요 |
| `sqlserver/optional-queryplan-xml-ondemand.sql` | 대상 DB의 CPU 상위 20개 플랜 XML 수동 조회 | 자동 수집/저장 경로 없음 |
| `sqlserver/optional-deadlock-xel-ondemand.sql` | system_health 현재 XEL 1개에서 victim-list 기반 참여 세션·input buffer 조회 | 자동 폴링/이벤트 트리거/보존 경로 없음 |

SQL Server 다중 반환값은 각 값 컬럼별 단일 metric으로 분리한다. 예를 들어 `sqlserver_std_wait_stats`는 SQL 그룹명이고 노출 정의는 `_waiting_tasks_count`, `_wait_time_ms`, `_signal_wait_time_ms`다. 동일 SQL은 query_ref로 공유한다. **metric 정의 수는 라벨별 시계열 수가 아니다.**

Version Generation/Cleanup의 이름에 KB/s가 들어 있어도 `sqlserver_rt_version_store_kb_cntr_value`는 누적 counter이며 `rate(...[5m])`로 초당값을 만든다. Update conflict와 buffer cache hit ratio는 각각의 대응 base로 나누고 base=0이면 행을 내지 않는다. 결측을 정상 0 또는 100%로 채우지 않는다.

nonaws의 `mssql_pi_counter_value`는 서로 다른 성격의 원시 counter를 gauge 하나로 묶고 `instance_name NOT IN ('_Total','')`로 필터링한다. 따라서 파일에 적힌 이름이 모두 실제 노출된다고 보증하거나 전체에 일괄 rate를 적용하지 않는다. `mssql_cpu_pressure`의 context_switches_per_sec 라벨도 SQL은 누적 count 합계다. nonaws Top SQL은 sql_handle hash만으로 statement/plan별 행이 구별되는지 실DB 검증이 필요하다.

수동 XEL SQL은 현재 파일만 읽으므로 기본 최근 1일 필터가 하루 전체 사건 보존을 보증하지 않는다. 피해자 이외를 승자로 부르지 않으며, 마지막 결과는 참여자 필드이지 전체 deadlock XML 원문이 아니다. 전체 그래프·플랜의 지속 저장, 마스킹·검색 UI는 남은 범위다.

### 3.3 커스텀은 3단계 tier로 수집 주기 조정 가능

커스텀 스크립트는 항목별 DB 부하 등급에 따라 **수집 주기를 tier로 조정**한다. AWS 기본은 CW/PI 쪽은 고정이나 Enhanced Monitoring만 1~60초 조정이 가능한 제한적 범위이므로, 커스텀의 임의 tier 조정과는 유연성 차이가 있다.

| Tier | 주기 | 대상 부하 | 예시 항목 |
|------|------|-----------|-----------|
| **realtime (초 단위)** | 10초 | 메모리 상주 DMV 스냅샷(경부하) | 활성 요청/wait count, 블로킹 깊이, PLE·Memory Grants Pending, snapshot 나이·Version Store counter |
| **standard (분 단위)** | 60초 | 집계 DMV 조회(중경부하) | `dm_os_wait_stats`, Top SQL(`dm_exec_query_stats`), 메모리 Clerk, 파일 I/O, scheduler 압력, TempDB 파일 구성 |
| **deep (시간 단위)** | 3600초 | 전체 스캔·물리 구조 분석(중~고부하) | 미사용/누락 인덱스, 인덱스 단편화(LIMITED), Query Store 이력·계획 회귀, Ad-hoc 계획 비율 |
| **온디맨드** | 수동 실행 | 별도 비용·권한 확인 | 제공된 Query Store XML / 현재 XEL 상세 SQL. 이벤트 트리거 미구현 |

> **저부하 설계 원칙**: 메모리 상주 DMV도 세션·캐시 크기와 조회빈도에 따라 비용이 달라진다. 물리 구조 조회와 Query Store 이력 집계는 deep에 분리하고 실제 소요 시간을 확인한다. 이번에 제공된 계획 원문 SQL은 Query Store의 XML을 대상 DB별 상위 N개로 수동 조회한다. TOP N은 정렬·이력 스캔 전체 비용 상한이 아니다.

### 3.4 (2026-10-14 추가) 신규 커스텀 메트릭: gap-expansion

> 아래는 2026-10-14 gap-expansion의 관측 질문을 최종 코드 기준으로 설명한다. 최종 tier의 metric 정의는 realtime 23개, standard 38개, deep 36개이며 라벨별 시계열 개수와 다르다. Always On 6개 metric은 별도 opt-in이다. 당시 설계 기록보다 현재 SQL·매핑을 우선한다.

| 지표군 (ID, 위치) | 수집 방법 | 수치 변화가 의미하는 상황(의심 포인트) |
|---|---|---|
| **SS-1** `sqlserver_rt_blocking_chain_*` (realtime) | `sys.dm_exec_requests`의 blocking_session_id 재귀 CTE + dm_exec_sessions(depth<32 가드): max_chain_depth, root_blocker_count, idle_open_tran_root_count, root_max_open_tran_count | max_chain_depth↑ → 블로킹이 다단 체인으로 번져 있어 단일 세션만 kill해서는 안 풀릴 수 있음. idle_open_tran_root_count>0 → 체인의 뿌리가 sleeping인데 트랜잭션을 커밋/롤백하지 않은 상태(애플리케이션 커넥션 반환 누락 의심). |
| **SS-2a** `sqlserver_rt_tempdb_contention_*` (realtime) | `sys.dm_os_waiting_tasks`에서 `resource_description LIKE '2:%'`(tempdb) 필터: pagelatch_waiting_tasks, pagelatch_max_wait_ms, pageiolatch_waiting_tasks | pagelatch_waiting_tasks↑ → tempdb 페이지 래치 경합. 현재 집계는 PFS/GAM/SGAM 페이지 번호를 판별하지 않으므로 할당구조/파일수 원인 확정 불가. pageiolatch_waiting_tasks↑ → tempdb I/O 대기 후보. 파일 I/O stall·저장장치 지연·부하를 함께 확인하며 단독으로 스토리지 병목을 확정하지 않는다. |
| **SS-2b** `sqlserver_rt_version_store_age_*` (realtime) | `sys.dm_tran_active_snapshot_database_transactions`: active_snapshot_tran_count, oldest_snapshot_tran_seconds | oldest_snapshot_tran_seconds↑ → 오래된 snapshot 보유 후보. 실제 version store 증가·ADR 위치·업무 영향과 교차 확인하며 값 하나로 tempdb 팽창 원인을 확정하지 않는다. |
| **SS-2c** `sqlserver_std_tempdb_file_config_*` (standard) | `tempdb.sys.database_files`: data_file_count, size_uniform_flag, percent_growth_flag | 파일 수·크기 균일성·성장방식은 구성 점검 신호다. 코어 수보다 파일이 적다는 사실만으로 장애 원인을 확정하거나 코어마다 파일 하나를 권고하지 않는다. |
| **SS-3a** `sqlserver_deep_plan_cache_bloat_*` (deep) | `sys.dm_exec_cached_plans`(Compiled Plan, Adhoc/Prepared): total_plans, total_mb, single_use_plans/mb/pct | single_use_pct↑ → 캐시가 1회용(ad-hoc, 파라미터화 안 됨) 플랜으로 부풀어 메모리 압박(forced parameterization·sp_executesql 전환 검토 신호). |
| **SS-3b** `sqlserver_deep_plan_recompile_pressure_*` (deep) | `sys.dm_exec_query_stats`의 plan_generation_num 집계: max_plan_generation, regenerated_plan_count, cached_statement_count | max_plan_generation↑(같은 쿼리의 플랜이 여러 세대로 재생성) → 재컴파일 폭풍이 특정 쿼리에 집중(파라미터 스니핑·통계 변경 의심). |
| **SS-4a** `sqlserver_std_log_reuse_wait_active` (standard) | `sys.databases.log_reuse_wait_desc`를 enum flag로 노출(`NOTHING` 제외 → 정상 시 시리즈 0개) | `LOG_BACKUP` 상태 지속 → 로그 백업이 안 돌아 로그가 안 잘림(디스크 소진 위험). `ACTIVE_TRANSACTION` 지속 → 장기 미커밋 트랜잭션이 로그 재사용을 막음. `AVAILABILITY_REPLICA` 지속 → AG 보조 복제본이 로그를 못 따라가 쌓임. |
| **SS-4b** `sqlserver_std_file_growth_config_*` (standard) | `sys.database_files`: autogrowth_disabled, percent_growth, growth_headroom_mb(파일별) | growth=0과 max_size/size의 설정상 여유를 점검한다. headroom=-1은 무제한 설정이며 디스크 여유가 아니다. 이 수치만으로 실제 파일 내 free space나 확장 성공을 판단하지 않는다. |
| **SS-5 (opt-in, 기본 off)** `sqlserver_opt_ag_replica_lag_*` 6종 | `sys.dm_hadr_database_replica_states`: log_send_queue/redo_queue/동기화 상태/suspend 여부 | AG(Always On) 환경에서만 켠다. redo_queue_size↑ 지속 → 보조 복제본의 redo 적용이 밀려 장애조치 시 복구 지연 위험. **RDS Multi-AZ SQL Server에서 모니터링 계정의 `dm_hadr_*` 접근 가능성은 미확인**이므로 기본 off다. |

**07 Lock Blocking Chain 시나리오와의 관계**: SS-1(블로킹 체인)이 핵심 보강이며, SS-4a(log_reuse_wait)와 SS-2b(version store age)는 "왜 로그/tempdb가 안 비워지는가"의 근접 원인 규명에 쓰인다.

---

## SQL Server: Datadog Database Monitoring 대비 실제 격차

### 비교 축
- **축 A(카운터)**: AWS 기본/exporter/custom-metrics가 수집하는 지표 수와 Datadog `sqlserver` integration의 지표 수.
- **축 B(제품 기능: 이력·플랜·APM·UI)**: 교착상태(deadlock) 캡처, 세션 활동(Activity) 스트림, 쿼리 통계+실행계획 저장·조회, 스키마 메타데이터 수집, SQL Agent 잡 이력, 임의 질의 결과 캡처(Data Observability), 그리고 이를 보여주는 전용 Database Monitoring UI. 지표(숫자) 개수가 아니라 **저장·연계·화면**의 유무가 핵심이다.

### 1. Datadog 쪽 코드 사실: `dbm_enabled` 게이팅

`sqlserver.py`에서 확인([[C1]](https://raw.githubusercontent.com/DataDog/integrations-core/1ad7165b5d702e3f5fa725eef2b04ff81a5777ab/sqlserver/datadog_checks/sqlserver/sqlserver.py)):

```
if self._config.dbm_enabled:
    self.activity = self.register_async_job(SqlserverActivity(self, self._config))
    self.deadlocks = self.register_async_job(Deadlocks(self, self._config))
```

Activity, Deadlocks, XE(Extended Events) 세션 핸들러는 `dbm_enabled=true`일 때만 등록된다. `schemas.py`(`dbm-schemas-` 커넥션 키), `statements.py`(쿼리 메트릭+플랜, `DBMAsyncJob` 상속), `data_observability.py`(사용자 정의 질의 결과 캡처), `agent_history.py`(SQL Agent 잡 이력, `msdb.dbo.sysjobhistory`) 역시 전부 DBM 전용 모듈이다([[C2]](https://raw.githubusercontent.com/DataDog/integrations-core/1ad7165b5d702e3f5fa725eef2b04ff81a5777ab/sqlserver/datadog_checks/sqlserver/deadlocks.py), [[C3]](https://raw.githubusercontent.com/DataDog/integrations-core/1ad7165b5d702e3f5fa725eef2b04ff81a5777ab/sqlserver/datadog_checks/sqlserver/schemas.py)).

반면 `metrics.py`(382줄)의 `SqlPerfCounterMetric`/`SqlOsWaitStat`/`SqlIoVirtualFileStat`/`SqlOsMemoryClerksStat`는 DBM 플래그와 무관하게 기본 체크에서 수집된다([[C4]](https://raw.githubusercontent.com/DataDog/integrations-core/1ad7165b5d702e3f5fa725eef2b04ff81a5777ab/sqlserver/datadog_checks/sqlserver/metrics.py)): 표준 체크도 perf-counter·wait-stat·IO-file-stat 수준의 카운터는 이미 폭넓게 보유한다.

### 2. 축 A: 카운터 비교 (실제 YAML 본문 확인)

> 아래 표의 "이미 보유"는 해당 쿼리가 YAML 파일에 정의되어 있고 본문을 직접 읽어 확인했다는 뜻이다. **운영 환경에서 실제로 스크레이프·적재·대시보드 반영까지 되는지는 이번 조사에서 검증하지 않았다.**

| 영역 | Datadog 근거 | 우리 구현 근거(실제 본문 확인) | 평가 |
|---|---|---|---|
| Top SQL (CPU/reads 기준) | `metrics.py` 기본 perf-counter + DBM `statements.py` 쿼리 통계 | `custom-metrics/sqlserver/standard.yaml`의 `sqlserver_std_top_sql_by_cpu`, `sqlserver_std_top_sql_by_reads`: `sys.dm_exec_query_stats` 기반 TOP 20, execution_count/worker_time/logical_reads/elapsed_time 컬럼으로 YAML에 정의됨(운영 환경 실제 수신 여부 미검증) | **이미 보유**: Top SQL 자체는 구현됨. 온디맨드 플랜 XML 조회는 별도 제공하나 전문 난독화·지속 저장은 미구현(§3) |
| Wait stats | `metrics.py`의 `SqlOsWaitStat` | `standard.yaml`의 `sqlserver_std_wait_stats`: `sys.dm_os_wait_stats` 전체(노이즈성 wait_type 제외 필터 포함) | **이미 보유** |
| 인덱스 사용/누락/미사용/단편화 | 확인범위 미발견(Datadog 쪽 전용 인덱스 권고 기능 미확인) | `standard.yaml`의 `sqlserver_std_index_usage`, `deep.yaml`의 `sqlserver_deep_missing_indexes`(비용 가중치 포함), `sqlserver_deep_unused_indexes`, `sqlserver_deep_index_fragmentation` | **보유, 동등성 미확인**(Datadog 쪽 동등 기능 존재 여부는 이번 범위에서 확인하지 못해 비교 보류) |
| Query Store 기반 CPU/플랜 회귀 | DBM `statements.py`의 플랜 캡처(난독화·중복제거) | `deep.yaml`의 `sqlserver_deep_query_store_top_cpu`(최근 1시간, query_id별 집계), `sqlserver_deep_plan_regressions`(동일 query_id의 플랜 간 duration 비율) | **이미 보유**: Query Store 집계 수준. Datadog은 플랜 XML 자체를 캡처·난독화해 저장하는 차이가 있음(§3) |
| 플랜 캐시 bloat / 재컴파일 압력 | 확인범위 미발견 | `deep.yaml`의 `sqlserver_deep_plan_cache_bloat`(단일사용 플랜 비율), `sqlserver_deep_plan_recompile_pressure`(plan_generation_num 집계) | **이미 보유, Datadog 쪽 동등기능 확인범위 미발견** |
| AlwaysOn AG 복제 지연 | manifest.json에 AlwaysOn 대시보드 명시([[C5]](https://raw.githubusercontent.com/DataDog/integrations-core/1ad7165b5d702e3f5fa725eef2b04ff81a5777ab/sqlserver/manifest.json)), 공식 setup 문서 가이드([[E1]](https://docs.datadoghq.com/database_monitoring/setup_sql_server.md)) | `custom-metrics/sqlserver/optional-alwayson.yaml`: `sys.dm_hadr_database_replica_states` 기반 `max_log_send_queue_kb`/`max_redo_queue_kb`/`unhealthy_sync_count`/`max_last_commit_age_seconds` 집계. **단, 기본 배포 3-tier(realtime/standard/deep) 목록에 없는 opt-in 파일**(파일 주석상 RDS Multi-AZ의 DMV 접근권한을 이번 작업에서 실제 확인하지 못해 기본 off로 명시) | **구현은 존재하나 기본 비활성**: "없음"과 "opt-in으로 꺼져 있음"을 구분해 서술 |
| Top SQL + Wait Events 온디맨드 조회(AWS Performance Insights 경유) | 해당 없음(Datadog과 다른 경로) | `ai-agent/tools/sqlserver_diagnostic_tools.py`의 `get_sqlserver_top_sql()`(PI `db.sql` 그룹바이, `avg_load_aas`, SQL문 200자 truncate), `get_sqlserver_wait_events()` | **AWS PI 기반 온디맨드 도구로 별도 경로 보유**: DB 직접 접속 없이 Tier1(CloudWatch/PI)만 사용, DMV 네이티브 접근은 exporter 쪽에서 수집(파일 상단 주석에 명시) |

### 3. 축 B: 제품 기능 격차 (이력·플랜·APM·UI, §2 Top SQL/Query Store 보유와는 별개)

Top SQL/Wait stats/Query Store 집계를 이미 보유한다고 해서 Datadog DBM의 아래 기능과 **동등하다고 단정하지 않는다**: 데이터 성격과 저장 방식이 다르다:

| Datadog DBM 기능 | 성격 | 우리 쪽 상태 |
|---|---|---|
| Deadlock XML 캡처+콜스택별 쿼리 서명화 | 사건(event) 단위, XE 세션에서 원문 XML 파싱 후 난독화 | `optional-deadlock-xel-ondemand.sql`의 현재 XEL 참여자 조회가 제공됨. victim-list 판정이며 전체 그래프 자동 수집·난독화·지속 보존은 미구현 |
| Active Session 샘플 스트림(Activity) | `dm_exec_sessions` 10초 간격 세션 스냅샷, Event Platform 전송 | `get_sqlserver_db_load()`(PI 기반 AAS)로 유사 목적의 집계값은 있으나, 세션별 상세(블로킹 체인 등) 스트림은 확인범위 미발견 |
| SQL 실행계획 캡처·난독화·플랜 캐시(원문 XML 저장) | 쿼리별 실행계획 트리를 수집·난독화해 백엔드에 보존, UI에서 플랜 비교 | 기본 deep는 수치 집계. nonaws에 `mssql_query_store_plan_xml_bytes`, 수동 `optional-queryplan-xml-ondemand.sql`도 제공됨. XML 조회 가능과 자동 캡처·난독화·이력 저장/UI는 다름 |
| 스키마 메타데이터 수집(DB/Table/Index/FK 트리, `max_tables=300`) | 스키마 전체를 주기적으로 수집해 트리 구조로 UI에 제공 | 확인범위 미발견 |
| Agent Job 이력 | `msdb.dbo.sysjobhistory` 증분 수집, UI에서 조회 | nonaws `mssql_agent_job_failures`는 최근 5분 실패 gauge, step_id=0 요약과 개별 step 분리. 기본 미연결이며 증분 이력·message 저장/UI는 없음 |
| Database Monitoring 전용 UI(쿼리 상세·플랜 뷰어·세션 타임라인) | UI/시각화 자체 | Grafana(`dashboards/grafana-sqlserver.json`, 존재만 확인·본문 미독): **다른 제품의 다른 UI**이며 패널 수로 등가 비교하지 않음 |

### 4. 극복 우선순위 (권고: 추가 구현 아님)

1. **(남은 과제) 데드락 사건 보존**: 현재 XEL의 수동 참여자 조회는 제공한다. 자동 추적·롤오버 관리·전체 그래프 보존·마스킹을 추가하려면 별도 설계와 비용 검증이 필요하다.
2. **(남은 과제) 실행계획 원문 보존**: Query Store XML 수동 조회 SQL은 이미 있다. 변경 감지·정규화·접근통제 저장·플랜 비교 UI는 아직 별도 구현이다.
3. **(남은 과제) Agent Job 이력**: 5분 창 실패 gauge는 이미 nonaws에 있다. 실제 연결·중복집계 방지 검증과 증분 이력 저장/UI는 별도다.
4. 그 외(세션 활동 스트림, 스키마 메타데이터, Data Observability류 임의 질의 캡처)는 백엔드 저장·조회 UI까지 포함하는 범위라 우선순위에서 뒤로 둠: 이는 가치 비교가 아니라 구현 범위 기준.

### References
- [[C1]](https://raw.githubusercontent.com/DataDog/integrations-core/1ad7165b5d702e3f5fa725eef2b04ff81a5777ab/sqlserver/datadog_checks/sqlserver/sqlserver.py) sqlserver.py
- [[C2]](https://raw.githubusercontent.com/DataDog/integrations-core/1ad7165b5d702e3f5fa725eef2b04ff81a5777ab/sqlserver/datadog_checks/sqlserver/deadlocks.py) deadlocks.py
- [[C3]](https://raw.githubusercontent.com/DataDog/integrations-core/1ad7165b5d702e3f5fa725eef2b04ff81a5777ab/sqlserver/datadog_checks/sqlserver/schemas.py) schemas.py
- [[C4]](https://raw.githubusercontent.com/DataDog/integrations-core/1ad7165b5d702e3f5fa725eef2b04ff81a5777ab/sqlserver/datadog_checks/sqlserver/metrics.py) metrics.py
- [[C5]](https://raw.githubusercontent.com/DataDog/integrations-core/1ad7165b5d702e3f5fa725eef2b04ff81a5777ab/sqlserver/manifest.json) manifest.json
- [[E1]](https://docs.datadoghq.com/database_monitoring/setup_sql_server.md) Datadog 공식 SQL Server DBM 설치 문서
- `custom-metrics/sqlserver/standard.yaml`, `deep.yaml`, `optional-alwayson.yaml`: WORKSHOP repo, 본문 전체 읽음(이번 교정 반영)
- `ai-agent/tools/sqlserver_diagnostic_tools.py`: WORKSHOP repo, 본문 읽음(PI 기반 Top SQL/Wait Events 도구 확인)


## New Relic SQL Server 수집기: PostgreSQL/MySQL과 다른 계획 경로

`nri-mssql` 커밋 `e6800d1fb0a91d0f05a4f72e3e61bdb050de29df`의 코드에서 다음을 확인했다. 이는 수집 코드 분석이며 실제 운영 수신이나 제품 UI 동등성을 검증한 결과가 아니다.

| 항목 | 확인한 동작 |
|---|---|
| 기능 활성화 | EnableQueryMonitoring=false 기본값, opt-in |
| slow-query 원천 | sys.dm_exec_query_stats + sys.dm_exec_sql_text + sys.dm_exec_plan_attributes |
| 실행계획 | sys.dm_exec_query_plan으로 캐시된 계획 XML을 읽고 RelOp 노드를 파싱. EXPLAIN을 붙여 원래 쿼리를 실행하는 방식이 아님 |
| wait 원천 | Query Store 기반 경로, historical 비활성 시 dm_exec_requests 직접 조회 경로. SQL Server 환경·설정별 조건 필요 |
| blocking | dm_exec_requests/dm_exec_sessions 및 SQL text/input buffer 조합 |
| 기본 설정 | response threshold1ms, count20, fetch interval15초 |
| 수집 범위 제한 | individual max10, grouped max30, SQL text truncate4094 상수. 일부 중간 SQL 상한5000과 활동 조회TOP1000은 서로 다른 단계 |
| 권한 검사 | 확인한 코드에서는 sysadmin 또는 VIEW SERVER STATE 검사. SQL Server 버전별 실제 필요 권한과 관리형 제한은 설치 가이드로 별도 확인 |

캐시된 계획은 실행 당시의 실제 행 수가 포함된 **actual execution plan을 항상 뜻하지 않는다**. 플랜 캐시 축출·권한·샘플 조건에 따라 누락될 수 있다. 같은 count20 기본값이 있다는 이유로 MySQL/PG와 동일한 비용·커버리지라고 추정하지 않는다.

근거: [[NR1]](https://github.com/newrelic/nri-mssql/blob/e6800d1fb0a91d0f05a4f72e3e61bdb050de29df/src/queryanalysis/config/query_config.go), [[NR2]](https://github.com/newrelic/nri-mssql/blob/e6800d1fb0a91d0f05a4f72e3e61bdb050de29df/src/args/argument_list.go), [[NR3]](https://github.com/newrelic/nri-mssql/blob/e6800d1fb0a91d0f05a4f72e3e61bdb050de29df/src/queryanalysis/validation/permissions.go).


## 결론

| 관측 범주 | AWS 원천·Advanced | 기본 Exporter | 커스텀 집계 / 별도 진단 |
|---|---|---|---|
| AAS·Top SQL·wait | 제공 | exporter별 고정 카운터 범위 | DMV Top SQL/wait 정의 있음 |
| 실행계획 | RDS SQL Server Advanced 조건부 제공 | 계획 전문 이력 없음 | 기본 Query Store 집계, nonaws XML bytes, 수동 XML 조회 제공. 자동 원문 이력은 없음 |
| TempDB·로그·CPU 압력 | AWS에도 일부 제공 | 구현체별 일부 제공 | 용도·대기·version store age·log reuse 집계 |
| blocking·deadlock | 카운터와 관계/전문 이력은 다름 | 고정 카운터 한계 | blocking scalar와 수동 현재 XEL 참여자 조회. 자동 사건/그래프 보존 별도 |
| AlwaysOn | 배포별 서비스/PI 신호 | 구현체별 확인 | optional-alwayson.yaml 정의, 기본 off·권한검증 필요 |
| OS·앱 연계 | EM/Application Signals 조건부 | DB exporter만으로 불가 | 자체관리 Windows exporter·앱 계측 별도 |

동등한 지표는 Exporter 우선이며, 선택한 exporter가 해당 카운터를 제공하지 않을 때 제한된 DMV 집계로 보강한다. Advanced 계획 분석을 이미 제공하는 환경에서 동일 기능을 자체 개발 완료처럼 설명하지 않는다. SQL Server DMV 권한은 버전별 VIEW SERVER/DATABASE PERFORMANCE STATE 등 변경사항을 확인한다.



## 상용 비교표·출처와 함께 읽기

CloudWatch Database Insights, Datadog, New Relic, Grafana Cloud의 수집 항목과 제품 기능 비교는 `db-monitoring-platform-comparison_ko.md`를 따른다. 공개 수집기 GitHub 파일·고정 버전·실제 열람 URL은 `db-monitoring-collector-sources_ko.md`에 수록했다. 동일 기능은 AWS와 Exporter 양쪽에 표시하고, 실제 수집 경로는 의미·단위·차원이 동등할 때 직접 DB 접속형 Exporter를 우선한다. YACE는 CloudWatch API 기반이므로 이 방식만으로 호출 비용이 줄지 않는다.
