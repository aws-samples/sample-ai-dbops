# Oracle 모니터링 3단계 강화 서사: AWS 기본 → +Exporter → +커스텀

> **최종 코드 기준**: PRODUCTION `04e1021be8583772ac37802c93c4c6b8ccb09aa5` / WORKSHOP `edca4dde36fba38ac3733f125a2b2a2ddc7a2772`. **문서 개정**: 2026-10-15 18:05 KST. `custom-metrics/COLLECTOR_SYNC_NOTES_ko.md`와 최종 SQL·수집기 입력·배포 참조를 대조했다. 정적 확인이며 실제 DB 실행·Exporter 수신·배포·부하/비용 실측 증거는 없다.

> **대상 엔진**: Oracle (RDS for Oracle, Oracle Database@AWS)
> **작성일**: 2026-09-27 · **현행화**: 2026-10-15
> **읽는 법**: 세 단계는 대체 관계가 아니라 **누적 강화** 관계다. 1단계(AWS 기본)가 커버하는 영역 위에 2단계(기본 Prometheus Exporter)가 AWS 기본에서 비어 있던 영역을 채우고, 3단계(커스텀 스크립트)가 앞의 두 단계로도 볼 수 없던 Oracle 엔진 내부 심층 영역을 채운다.
> **원칙**: 표준 V$ 동적 성능 뷰와 공식 도구만 사용한다. X$ 내부 테이블은 배제한다.

---

## 2026-10-15 판독 기준과 수집 원칙

이 문서는 **수집 가능한 원천**, **현재 저장소에 정의된 쿼리**, **운영 환경에서 실제 수신한 데이터**를 구분한다. 이번 검증은 공식 문서·공개 코드·로컬 YAML의 정적 대조이며 실제 배포·DB 실행·부하/비용 측정을 하지 않았다. 뒤의 관측 목록에는 온디맨드 진단 가능 항목도 포함되므로, 모든 항목이 현재 숫자 메트릭으로 상시 저장된다는 뜻은 아니다.

- **기능표는 중복 지원을 모두 표시한다.** 실제 수집에서는 의미·단위·차원·집계·측정범위가 동등한 지표를 **DB 직접 접속형 Exporter로 우선 수집**해 CloudWatch API 호출을 줄인다. YACE는 CloudWatch API를 호출하므로 같은 절감 논리를 적용하지 않는다. AAS·AWS 호스트·서비스 고유 지표는 별도 유지한다.
- CloudWatch 서비스 메트릭, Enhanced Monitoring, Database Insights Standard/Advanced는 소스·활성화·요금이 다른 계층이다. 통합 화면이 있다는 이유로 모두 무료 또는 자동 활성이라고 하지 않는다. 일반 DB exporter와 RDS 호스트 OS 관측도 구분한다.
- **숫자 집계 / 온디맨드 전문 / 전문의 지속 저장·검색 UI**는 서로 다른 기능이다. SQL·세션 ID·플랜 JSON을 무제한 Prometheus label로 저장하지 않는다. 수집하지 않은 과거 사건은 복원할 수 없다.
- 표의 기본/옵션은 collector 버전과 실제 실행 플래그에 따라 다르다. SQL 그룹 키와 최종 `/metrics` 이름도 다를 수 있다. 주기는 예시이며 scrape·캐시·DB 쿼리 실행 간격을 각각 확인한다.
- 이후의 '보강'은 앞 단계나 상용 제품에 기능이 없다는 뜻이 아니다. 상세 상용 비교와 근거는 `db-monitoring-platform-comparison_ko.md`, `db-monitoring-collector-sources_ko.md`를 따른다.

### AWS 기능 범위 확인

RDS Oracle은 Advanced 실행계획 분석 지원 범위에 포함된다. Oracle Diagnostics/Tuning Pack의 계약 조건과 Datadog DBM 같은 모니터링 제품 요금은 별개다. V$ACTIVE_SESSION_HISTORY 사용 opt-in 파일은 Oracle Diagnostics Pack 보유 확인 전 활성화하지 않는다. Oracle Database@AWS(ODB)와 RDS Oracle의 지원 범위를 혼동하지 않는다.

근거: [[AWS]](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Database-Insights.html)


## 서론: 세 단계의 정의와 경계

| 단계 | 수단 | DB 접속 | 수집 주기 조정 | 핵심 성격 |
|------|------|:------:|:------:|-----------|
| **1단계 · AWS 기본** | CloudWatch Database Insights = CloudWatch 기본 메트릭 + Performance Insights(PI) + Enhanced Monitoring(OS) | 불필요 | CW/PI는 고정, **Enhanced Monitoring만 1~60초 범위에서 사용자 조정 가능**(전부 미지원은 아님) | 부하(DB Load/AAS)·Top SQL·Wait Class·OS를 에이전트 없이 커버 |
| **2단계 · +기본 Exporter** | Prometheus Oracle exporter 기본 내장 메트릭 (V$ 뷰 기반) | 필요 | 지원 scrape 주기 자유 | AWS 기본에 없던 테이블스페이스·리소스 한도·시스템 통계 요약을 채움 |
| **3단계 · +커스텀 스크립트** | 표준 V$ 뷰 기반 커스텀 SQL (블로킹 체인, CR/Cleanout, Latch, Redo/Undo, Shared Pool 등) | 필요 | 지원 3-tier(realtime/standard/deep) 주기 조정 | Oracle 고유의 엔진 내부 경합·전조 신호를 심층 관측 |

> **중요: 배포 형태별 차이(반복 강조)**
> - **RDS for Oracle**: CloudWatch 기본 + **Database Insights(Performance Insights) + Enhanced Monitoring**을 모두 정식 지원한다. Exporter·커스텀도 마스터 사용자 권한 범위 내에서 접속 가능하다.
> - **ODB@AWS (Oracle Database@AWS, Exadata VM Cluster/Autonomous)**: `AWS/ODB` 네임스페이스로 **CloudWatch 기본 메트릭만** 게시되며, **CloudWatch Database Insights / Performance Insights는 지원하지 않는다.** 심층 관측은 OCI Ops Insights / Database Management로 수행한다. → 1단계의 "DB Load/Top SQL(PI)"을 ODB@AWS에서 기대해서는 안 된다.

---

## 1단계: AWS 기본 모니터링으로 가능한 것

### 1.1 구성 요소

CloudWatch Database Insights는 세 가지를 통합한 관측 계층이다.

1. **CloudWatch 기본 메트릭**: 인스턴스/OS 레벨 지표 (1분 간격, 60초 데이터포인트 15일 보관)
2. **Performance Insights(PI)**: DB Load(AAS)와 차원 분해, native counters
3. **Enhanced Monitoring**: OS 프로세스 단위 상세 (최소 1초)

### 1.2 감지·진단 가능한 상황 (RDS Oracle 기준)

**부하 분석의 핵심: DB Load(AAS)와 차원 분해**
- `DBLoad`(평균 활성 세션 수, AAS), `DBLoadCPU`(CPU에 귀속된 활성 세션 AAS), `DBLoadNonCPU`(비CPU 대기 AAS)로 "지금 얼마나 바쁜가"를 정량화한다.
- DB Load를 **Wait Events / SQL / Hosts / Users** 차원으로 분해해 "무엇이 부하를 만드는가"를 진단한다.
- **Oracle Wait Class**: `User I/O`, `System I/O`, `Concurrency`, `Application`, `Commit`, `Configuration`, `Network`, `Scheduler`, `Cluster` 등으로 병목의 성격을 구분한다.
- **Top SQL**: sql_id 단위로 부하 상위 SQL을 식별하고 실행 통계를 확인한다.
- (라이선스 주의: PI 기본 DB Load·Top SQL 사용 조건과 Oracle 유료 Pack 뷰 조회 조건을 동일시하지 않는다. 사용하려는 기능·에디션별 계약을 별도 확인한다.)

**PI native counters (Oracle 엔진 카운터)**
- `db.User.*`: user commits, user calls, logons, SQL*Net roundtrips/bytes 등
- `db.Cache.*`: physical reads, db block gets, consistent gets, DBWR checkpoints 등 → Buffer Cache Hit Ratio 파생 관측
- `db.SQL.*`: parse count(total/hard), sorts(memory/disk) 등
- `db.Redo.*`: redo size

**OS / 호스트 레벨 (Enhanced Monitoring)**
- cpuUtilization, memory, diskIO, fileSys, loadAverage, network, processList(oracle 프로세스 단위): 최소 1초 해상도.
- CloudWatch 기본으로 CPUUtilization, FreeableMemory, ReadIOPS/WriteIOPS, ReadLatency/WriteLatency, FreeStorageSpace, SwapUsage, DiskQueueDepth, ReplicaLag(read replica 복제 지연) 등.

**로그 이벤트**
- Alert log / Listener log / Audit log / trace 파일을 CloudWatch Logs로 게시 → ORA-00600/07445, 데드락 발생 시점, ORA-01555 등 이벤트 감지.

### 1.3 표: 모니터링 범주 → 감지 가능 상황 → 사용 지표 (1단계)

| 모니터링 범주 | 감지 가능 상황 | 사용 지표 (RDS Oracle) |
|---------------|----------------|------------------------|
| 전체 부하 | DB가 얼마나 바빠졌는가, CPU 대 비CPU 대기 비중 | `DBLoad`, `DBLoadCPU`, `DBLoadNonCPU` (PI) |
| 대기 원인 | 부하가 어떤 Wait Class에서 발생하는가 | DB Load by Wait (User I/O/Concurrency/Commit 등) |
| SQL 병목 | 어떤 sql_id가 부하 상위인가 | Top SQL (PI, DB Load by SQL) |
| CPU/메모리 | OS 자원 포화, 스왑 사용 | `CPUUtilization`, `FreeableMemory`, `SwapUsage` |
| 디스크 I/O | IOPS/지연/큐 포화 | `ReadIOPS`/`WriteIOPS`, `ReadLatency`, `DiskQueueDepth` |
| 스토리지 | 디스크 포화 임박 | `FreeStorageSpace` |
| 연결 | 커넥션 급증/누수 | `DatabaseConnections` |
| 복제 | read replica 지연 | `ReplicaLag` |
| 엔진 카운터 | 커밋/파싱/캐시 읽기 추세 | PI native counters (db.User/Cache/SQL/Redo) |
| OS 프로세스 | 프로세스 단위 CPU/메모리 | Enhanced Monitoring processList |
| 이벤트/장애 | ORA- 에러, 데드락, 인스턴스 이벤트 | CloudWatch Logs (alert/listener/audit/trace) |
| ODB@AWS 인프라 | Exadata VM 클러스터/CDB/PDB 자원 | `AWS/ODB` CloudWatch (CPU/메모리/스토리지/active sessions) |

### 1.4 1단계의 한계

- **테이블스페이스 사용률·Redo 로그 스위치·리소스 한도(V$RESOURCE_LIMIT)** 등 스키마/구성 관점 지표가 CloudWatch에 없다.
- 기본 부하 분석과 실행계획·ASH 등 심화 기능의 지원·권한·라이선스 조건은 각각 확인한다. 모든 DB Load/Top SQL에 Diagnostics Pack이 필수라고 일괄 주장하지 않는다.
- CloudWatch/PI 발행 주기는 AWS 관리 영역이다. Enhanced Monitoring은 1~60초 범위에서 조정할 수 있어 모든 주기가 고정이라는 뜻은 아니다.
- 커스텀 확장이 불가능하다: 조직 고유 지표를 넣을 수 없다.
- **ODB@AWS는 Database Insights/PI 자체가 미지원**: 이 경우 1단계는 `AWS/ODB` CloudWatch 기본 메트릭만으로 축소된다.

---

## 2단계: +기본 Prometheus Exporter 추가 시 강화되는 영역

### 2.1 도구 선택 주의: 유지보수 상태

> 주의: **`iamseth/oracledb_exporter`는 유지보수가 중단되었다.** 커뮤니티 de-facto 표준이었으나 더 이상 유지되지 않으므로, Oracle 공식 프로젝트 **`oracle-db-appdev-monitoring`(Oracle AI Database Metrics Exporter)로 이전을 권장**한다. 신규 구축은 공식 exporter를 사용한다. 아래 7개 context는 기본 관측 범주다. 실제 활성 목록·메트릭명은 선택한 exporter 버전과 설정으로 확인하며 ASM 등 환경별 조회 가능성을 보증하지 않는다.

### 2.2 기본 내장 메트릭: V$ 뷰 기반 (기본 7개 context)

Exporter는 DB에 접속해 V$/DBA_ 뷰를 SELECT하므로, AWS 기본(CloudWatch)에서 볼 수 없던 **DB 내부 구성·용량 지표**를 채운다.

| context | 소스 뷰 | 관측 내용 | AWS 기본 대비 |
|---------|---------|-----------|---------------|
| `sessions` | `V$SESSION` | status/type별 세션 수 | 겹침(요약) |
| `activity` | `V$SYSSTAT` | parse count, execute count, user commits/rollbacks | 겹침(요약) |
| `wait_time` | `V$WAITCLASSMETRIC` + `V$SYSTEM_WAIT_CLASS` | wait class별 대기 시간 비율 | 겹침(요약) |
| `tablespace` | `DBA_TABLESPACE_USAGE_METRICS` + `DBA_TABLESPACES` | 테이블스페이스 사용률/여유/최대 | **Exporter 고유** |
| `resource` | `V$RESOURCE_LIMIT` | 리소스 한도 대비 현재 사용(processes/sessions/enqueue 등) | **Exporter 고유** |
| `process` | `V$PROCESS` | 프로세스 수 | **Exporter 고유** |
| `asm_diskgroup` | `V$ASM_DISKGROUP_STAT` | ASM 디스크그룹 총량/여유 | **Exporter 고유** |

공식 `oracle-db-appdev-monitoring`은 여기에 `oracledb_db_system_value`(cpu_count, pga_aggregate_limit, sga_max_size), `oracledb_dbtype`, `oracledb_top_sql_elapsed`(sql_id/sql_text) 등을 기본으로 추가 제공해 커버리지가 더 넓다.

Exporter 자체 상태 메트릭: `oracledb_up`(접속 성공 1/0), `oracledb_exporter_last_scrape_duration_seconds`, `oracledb_exporter_last_scrape_error`, `oracledb_exporter_scrapes_total` 등.

### 2.3 표: 강화 영역 → 메트릭 → 진단 가능 상황 (2단계)

| 강화 영역 (AWS 기본에 없던 것) | 메트릭 | 진단 가능 상황 |
|------------------------------|--------|----------------|
| 테이블스페이스 용량 | `oracledb_tablespace_used_percent`, `_free_bytes` | 용량 포화 경고, autoextend 여유 소진 |
| 리소스 한도 | `oracledb_resource_current_utilization` / `_limit_value` | processes/sessions 한도 포화 임박 (ORA-00020 전조) |
| ASM 디스크그룹 | `oracledb_asm_diskgroup_free` | ASM 스토리지 여유 소진 |
| 프로세스 수 | `oracledb_process_count` | 프로세스 급증 감지 |
| 시스템 활동 카운터 | `oracledb_activity_*` | 커밋/실행/롤백 추세 (scrape 주기 자유 조정) |
| Wait Class 요약 | `oracledb_wait_time_*` | User I/O/Concurrency/Commit 등 클래스별 비중 |
| 접속 가용성 | `oracledb_up` | DB 도달 불가/스크레이프 실패 감지 |

### 2.4 2단계의 강점과 한계

- **강점**: AWS 기본에 없던 테이블스페이스·리소스 한도·ASM·프로세스 지표를 채우고, scrape 주기를 자유롭게 조정(realtime 가능)하며, Prometheus/Grafana 벤더 독립 파이프라인에 통합된다.
- **한계**: 기본 내장 메트릭은 **요약 수준**이다. Top SQL 상세, 블로킹 체인, 락 상세, SGA/PGA 상세, Undo/Redo 심층, Latch, Data Guard는 기본에 없어 커스텀 메트릭(3단계)이 필요하다. OS 레벨 지표도 없다(node_exporter로 보완 가능하나 **RDS는 관리형 호스트라 OS 접근이 없어 설치 불가**: EC2 자체관리 Oracle에만 적용되며, RDS의 OS 공백은 1단계 Enhanced Monitoring으로만 메운다). DB 접속·V$ SELECT 권한이 필요하다.

---

## 3단계: +커스텀 스크립트(V$ 뷰) 추가 시 강화되는 영역

### 3.1 성격: Oracle 엔진 고유 심층 관측

3단계는 표준 V$/DBA_ 뷰의 제한된 집계로 **경합·전조 신호**를 보강한다. RDS와 자체관리 모두 실제 모니터링 계정의 권한과 배포 형태를 확인한다. 자체관리라는 이유로 전 뷰 접근이 자동 허용되지 않으며, SQL로 조회 가능한 상세를 모두 기본 collector 구현으로 표시하지 않는다.

### 3.2 기본 tier에 실제 정의된 관측

| 관측 질문 | 최종 context / 소스 | 반환 범위와 한계 |
|---|---|---|
| 활성 세션·현재 blocking | realtime `rt_active_sessions_by_wait`, `rt_sessions_summary`, `rt_blocking_sessions` / V$SESSION | wait/status count와 최대 시간. 세션·SQL 전문 스트림 아님 |
| 블로킹 깊이·루트 | realtime `sup_blocking_chain` / V$SESSION CONNECT BY NOCYCLE | 깊이·루트 수·INACTIVE 루트 집계. 원본 SID/SQL/관계 이력 미노출 |
| 시스템 활동·대기 | realtime sysstat/system_events/consistent_read/redo_contention, standard `std_system_events` | 누적 카운터·현재 요약. PI AAS와 통계적 범위 다름 |
| 주요 wait·latch·병렬 하향 | `sup_wait_events_focus`, `sup_latch_contention`, `sup_parallel_downgrade` | 제한된 allowlist. counter 증가율과 reset 확인 |
| Top SQL | standard `std_top_sql_by_time`, `std_top_sql_by_gets` / V$SQL | sql_id별 child 합산 TOP20, parsing_schema_name은 MAX 선택. SQL 전문·모든 실행 이력 없음 |
| 계획 단계 숫자 | standard `sup_sql_plan_steps` / V$SQL_PLAN_STATISTICS_ALL | cost/cardinality/depth와 단계 식별 라벨. 전체 계획 전문·actual rows·비교 UI 없음 |
| 잠금 분포·SGA/PGA | standard `std_lock_distribution`, `std_sga_components`, `std_pga_stats` | type별 count, 구성요소 크기, PGA bytes. 세션별 잠금 상세 저장 아님 |
| Cleanout·cache·shared pool | standard `std_block_cleanout`, `std_buffer_cache_pressure`, `std_shared_pool_reload` | 관련 누적 통계. 원인 확정이나 ORA-04031 예측 보증 아님 |
| Undo/Redo 위험 | standard `sup_undo_risk`, `sup_redo_group_state`, `std_redo_log_switches`; deep `deep_undo_usage` | 최신 V$UNDOSTAT 행과 redo 상태, Undo extent 사용. 음수 margin·unarchived만으로 장애 확정 금지 |
| 용량·통계 | deep tablespace_usage/large_segments/table_sizes/stale_stats | 딕셔너리 수치·통계 기반 후보. 일부 값은 통계 최신성/권한에 의존 |
| 미사용 인덱스 | deep `deep_unused_indexes` / DBA_OBJECT_USAGE | owner별 monitored/unused count. MONITORING USAGE 대상으로 한정, 전체 인덱스 삭제 안전 판정 아님 |
| 파일 자동확장 | deep `deep_datafile_autoextend` / DBA_DATA_FILES | tablespace별 allocated/max/headroom. 설정상 한도이며 실제 디스크 여유/확장 성공 보증 아님 |
| Data Guard·ASM | deep `deep_dataguard_lag`, `deep_asm_diskgroup` | 배포 형태·권한별 lag와 공간. 행 부재를 정상 0으로 가정하지 않음 |
| 복수 plan의 성능 범위 | deep `deep_sql_plan_changes` / V$SQL | 캐시 내 plan_count/elapsed 범위 TOP20. 변경 시각·전체 계획 이력 아님 |

V$SESSION/V$SQL 조인으로 세션·SQL 원문을 더 조회하거나 alert/trace에서 데드락을 조사할 수는 있다. 그러나 현재 tier가 블로킹 전문을 완전 재구성·지속 저장하거나 trace를 자동 파싱한다는 증거는 없다. 조회 가능한 원천과 수집 연결·제품 이력을 구분한다.

### 3.3 실행계획·형식·배포 연결의 정확한 경계

**계획 단계 숫자는 이미 구현돼 있다.** community/official standard의 `sup_sql_plan_steps`는 V$SQL에서 누적 elapsed 상위 5개 sql_id/child_number를 선정하고 각 플랜의 cost/cardinality/depth를 내보낸다. 라벨은 sql_id, child_number, step_id, plan_hash, operation, options, object_name이다. 상위 5개는 플랜 대상 수이며 단계 행 수 상한이 아니다. 반환량·카디널리티와 DB 정렬 비용을 실제 환경에서 측정해야 한다.

이 자료에는 parent_id·predicate·SQL 원문·actual rows 등 전체 계획 재구성에 필요한 정보가 모두 있지 않다. 숫자 시계열 보존을 계획 전문의 정규화·완전한 이력·비교 UI로 부르지 않는다. NVL로 0을 채운 cost/cardinality는 실제 비용·처리행 수 0의 증거도 아니다.

| 파일 / 형식 | 코드 상태 | 기본 배포 연결 |
|---|---|---|
| `oracle/official/{realtime,standard,deep}.yaml` | 단일 metrics 목록, 각각 9/15/10 context. scrapeinterval/querytimeout 포함 | PRODUCTION deploy.sh의 공식 tier 렌더/Pod 입력. WORKSHOP은 central-sync.sh 게시 경로만 확인, deploy-all.sh 초기 Oracle workload 연결 미확인. 실제 수신 미검증 |
| `oracle/{realtime,standard,deep}.yaml` | community용 단일 metrics 목록 | 공식 exporter 기본 입력으로 혼용하지 않음. community 주기는 Prometheus scrape_interval로 설정 |
| `oracle-nonaws-custom-metrics.yaml` | community용 단일 metrics, 10 context | 기본 미연결 |
| `oracle/official/nonaws.yaml` | 공식용 10 context, community nonaws와 SQL/라벨/값 계약 일치 | 기본 미연결. exporter별 하나를 명시적으로 선택 |
| `oracle/optional-diagnostics-pack.yaml` | ASH 5분 wait_class AAS 숫자, 공식 전용 주기/timeout 필드 | 기본 렌더·마운트 목록에 없음. 라이선스·권한·이용 조건 확인 후 별도 연결 |

nonaws 10개는 `active_sessions_by_wait`, `sessions_summary`, `wait_events_total`, `wait_class_summary`, `top_sql_by_time`, `top_sql_by_io`, `sysstat_counters`, `redo_log_status`, `log_switches`, `sql_plan_steps`다. 일반 nonaws에는 ASH를 섞지 않는다. 세션 두 context는 계측 SID를 제외하지만 wait_class NULL을 CPU로 분류하는 현재 구현은 실제 CPU 시간/PI AAS 동일성을 보증하지 않는다. 기본 realtime과 nonaws의 현재 wait 판별·자기 연결 제외 조건도 같지 않다.

공식 nonaws는 세션 10s, log_switches 300s, 나머지 60s, querytimeout 10s다. community에는 공식 전용 scrapeinterval을 적용하지 않는다. WORKSHOP community standard에서 미지원 활성 scrapeinterval 3개를 주석 처리한 것이 최종 변경에 포함된다. 기존 SQL 주석 차이는 유지됐으므로 두 저장소의 모든 파일이 바이트 단위 동일하다고 주장하지 않는다.

### 3.4 커스텀은 3-tier 주기 조정 가능

커스텀 스크립트는 관측 항목의 부하 특성에 따라 **수집 주기를 3단계 tier로 조정**한다.

| tier | 주기(예) | 대상 항목 |
|------|:--------:|-----------|
| **realtime** | 10초 | 세션·블로킹 수/깊이, V$SYSSTAT·wait class/event, CR·redo 경합 집계 |
| **standard** | 60초 | Top SQL·계획 단계 수치, 잠금 분포, SGA/PGA, Cleanout/free buffer, Undo/Redo 위험 |
| **deep** | 3600초 | 세그먼트·미사용 인덱스 count·stale stats·데이터파일 설정·복수 plan 성능 범위·Data Guard/ASM |

> `V$` 뷰도 세션/SQL 수·조인·조회빈도에 따라 부하가 발생한다. 측정 후 realtime/standard에 배치하고, `DBA_SEGMENTS`/`DBA_FREE_SPACE` 전체 스캔은 딕셔너리 I/O 유발이라 deep에 배치한다.

### 3.5 (2026-10-14 추가) 신규 커스텀 메트릭: gap-expansion

> 2026-10-14 gap-expansion 작업으로 `custom-metrics/oracle/official/{realtime,standard}.yaml`에 신규 6개 context가 추가됐고, Diagnostics Pack 전제 opt-in 파일(`optional-diagnostics-pack.yaml`, 기본 off)이 신설됐다. 기본 tier의 신규 6개 context는 Pack 전제 객체와 분리된 표준 V$ 뷰 기반이고, ASH opt-in은 Diagnostics Pack 검토 대상이다. 최종 standard에는 계획 단계 수치도 추가됐다. 근거: `docs/sqlserver-oracle-gap-expansion.md`.

| 지표군 (ID) | 수집 방법 | 수치 변화가 의미하는 상황(의심 포인트) |
|---|---|---|
| **OR-6** `sup_blocking_chain` (realtime) | `V$SESSION` `CONNECT BY NOCYCLE PRIOR blocking_session = sid` + `CONNECT_BY_ISLEAF`: max_chain_depth, root_blocker_count, inactive_root_blocker_count, root_max_idle_seconds | INACTIVE 루트 후보·최대 유휴 시간을 보여 준다. INACTIVE 자체로 미커밋을 확정하지 않는다. root_blocker_count는 DISTINCT지만 inactive_root_blocker_count는 경로별 SUM이므로 공유 루트가 반복 집계될 수 있다. 원본 체인/트랜잭션 확인 필요. |
| **OR-4** `sup_wait_events_focus{event_name}` (realtime) | `V$SYSTEM_EVENT` 중 고신호 13개 이벤트 고정 allowlist: total_waits, time_waited_seconds, total_timeouts | 예: `enq: TX - row lock contention` 이벤트의 time_waited_seconds만 증가 → row-level 잠금 경합이 그 이벤트로 특정됨(기존 `wait_class='Concurrency'` 요약 집계만으로는 어떤 이벤트인지 안 보였음). |
| **OR-1** `sup_undo_risk` (standard) | `V$UNDOSTAT` 최신 1행: tuned_retention_seconds, max_query_seconds, retention_margin_seconds, snapshot_too_old_errors, no_space_errors, undo_blocks_used | retention_margin_seconds<0은 tuned retention보다 긴 쿼리가 관측된 점검 신호다. 오류 임박을 보증하지 않는다. snapshot_too_old_errors는 선택한 최신 V$UNDOSTAT 구간의 오류 count이며 현재 순간의 발생률과 구분한다. |
| **OR-2** `sup_redo_group_state` (standard) | `V$LOG` 집계: groups_total, groups_active, groups_current, groups_unarchived, max_group_bytes | groups_unarchived 증가는 점검 신호다. ARCHIVELOG 모드·CURRENT/ACTIVE 상태와 실제 archiving-needed wait를 함께 확인하며 이 비율만으로 stall 임박을 확정하지 않는다. |
| **OR-3** `sup_latch_contention{latch_name}` (standard) | `V$LATCH` 중 고신호 6개 latch 고정 allowlist: gets, misses, sleeps, immediate_gets, immediate_misses | 특정 latch_name(예: cache buffers chains)의 sleeps/gets 비율↑ → 그 latch에 대한 경합이 심각(버퍼 캐시 해시체인 경쟁: 핫 블록 존재 의심). 12c+에서 mutex로 대체된 latch는 행이 안 보일 수 있음(graceful). |
| **OR-5** `sup_parallel_downgrade{stat_name}` (standard) | `V$SYSSTAT` 중 병렬 다운그레이드 5단계 + 병렬화 통계 9개 이름 고정 allowlist | "Parallel operations downgraded to serial" 류 통계값↑ → 병렬 쿼리가 리소스 부족으로 직렬로 다운그레이드되어 느려지고 있음(parallel_max_servers 부족 또는 동시 병렬쿼리 과다 의심). |
| **OR-7 (opt-in, Diagnostics Pack 라이선스 전제, 기본 off)** `optpack_ash_aas_by_event{wait_class}` | `V$ACTIVE_SESSION_HISTORY` 최근 5분 윈도우, wait_class 집계만(세션 row dump 금지) | **Oracle Diagnostics Pack 라이선스 보유 조직만** 켠다. wait_class별 AAS 집계다. PI의 wait/SQL 차원보다 무조건 세밀하다는 의미가 아니며 세션 원본 이력은 저장하지 않는다. |

**07 Lock Blocking Chain 시나리오와의 관계**: OR-6(블로킹 체인)이 핵심 보강이며, OR-1(undo risk)은 ORA-01555 전조 탐지로 기존 "Undo·트랜잭션" 영역의 수치를 더 구체화한다.

---

## Oracle: Datadog Database Monitoring 대비 실제 격차

### 비교 축
- **축 A(카운터)**: 테이블스페이스/세그먼트/실행계획/언두 등 수치 지표.
- **축 B(제품 기능: 이력·APM·UI)**: Lock 이벤트, Active Session History(ASH) 샘플링, SQL 문장 통계+실행계획 수집, Data Guard/Resource Manager 상태를 Datadog "Database Monitoring" 전용 UI로 연계하는 백엔드 파이프라인.

### 1. Datadog 쪽 코드 사실: `dbmEnabled` 게이팅 (Agent 코어 Go 체크, `DataDog/datadog-agent` 공개 저장소)

Oracle 체크는 `integrations-core`(Python)가 아니라 **Agent 코어의 Go 체크**로 `pkg/collector/corechecks/oracle/`에 공개돼 있다([[C1]](https://github.com/DataDog/datadog-agent/tree/7a9e278b10ebc18e1f0becb8a5f5ce9aa8c54d47/pkg/collector/corechecks/oracle)). `oracle.go`의 `Run()`을 확인한 결과([[C2]](https://raw.githubusercontent.com/DataDog/datadog-agent/7a9e278b10ebc18e1f0becb8a5f5ce9aa8c54d47/pkg/collector/corechecks/oracle/oracle.go)):

```go
if c.dbmEnabled {
    c.dataGuard()                         // Data Guard lag
    if c.config.QuerySamples.Enabled { c.SampleSession() }       // ASH 샘플링
    if c.config.QueryMetrics.Enabled { c.StatementMetrics() }    // SQL 통계+플랜
    if c.config.SharedMemory.Enabled { c.SharedMemory() }
    if c.config.Asm.Enabled { c.asmDiskgroups() }
    if c.config.ResourceManager.Enabled { c.resourceManager() }
    if c.config.Locks.Enabled { c.locks() }
}
```

**전송 채널은 기능별로 다르다**: DBM 활성화가 전제인 것과 Event Platform 이벤트로 전송되는 것은 서로 다른 축이다:
- `locks.go`는 `sender.EventPlatformEvent(payload, "dbm-metrics")`로 구조화 이벤트 전송(kind=`lock_metrics`)([[C3]](https://raw.githubusercontent.com/DataDog/datadog-agent/7a9e278b10ebc18e1f0becb8a5f5ce9aa8c54d47/pkg/collector/corechecks/oracle/locks.go)).
- `activity.go`(세션 활동 샘플링)와 `statements.go`(SQL 통계+플랜)도 `EventPlatformEvent`로 `dbm-activity`/`dbm-metrics` 채널에 전송([[C4]](https://raw.githubusercontent.com/DataDog/datadog-agent/a8964160eaf5ebcb4091bfdb95ebfa25ddf3f70f/pkg/collector/corechecks/oracle/activity.go)). `activity.go`의 `SampleSession()`은 기본적으로 `v$session`을 직접 쿼리하며, `QuerySamples.ActiveSessionHistory` 플래그가 true인 조건에서만 `v$active_session_history`(ASH)를 사용하는 조건부 경로다.
- 반면 `data_guard.go`, `resource_manager.go`, `asm_diskgroups.go`는 **일반 StatsD형 게이지 메트릭**(`oracle.data_guard.apply_lag`, `oracle.resource_manager.cpu_consumed_time`, `oracle.asm_diskgroup.free_mb` 등)으로 전송된다: `sendMetric()` 호출이며 Event Platform이 아니다. **즉 "DBM 활성화가 전제"인 것과 "Event Platform 이벤트로 가는 것"은 서로 다른 축이며, DBM 전제 기능 중 일부(Data Guard/Resource Manager/ASM)는 일반 메트릭으로, 일부(Lock/Activity/Statements)만 Event Platform 이벤트로 간다.**

`sysMetrics()`(sysmetrics.go)는 DBM 블록 밖에서 무조건 실행되지만, 개별 지표 단위로 한 번 더 `DBM` 플래그를 체크한다([[C5]](https://raw.githubusercontent.com/DataDog/datadog-agent/7a9e278b10ebc18e1f0becb8a5f5ce9aa8c54d47/pkg/collector/corechecks/oracle/sysmetrics.go) 642행): `physical_read_bytes`, `redo_generated`, `parse_failures` 등 다수가 DBM 플래그 true로 비활성 상태에서 전송 스킵된다. `Tablespaces()`(tablespace.go)는 DBM 게이팅과 무관하게 항상 수집된다.

### 2. 축 A: 카운터 비교 (official/deep.yaml, optional-diagnostics-pack.yaml 본문 확인)

> 아래 표의 "이미 보유"는 해당 쿼리가 YAML 파일에 정의되어 있고 본문을 직접 읽어 확인했다는 뜻이다. **운영 환경에서 실제로 스크레이프·적재·대시보드 반영까지 되는지는 이번 조사에서 검증하지 않았다.**

| 영역 | Datadog 근거 | 우리 구현 근거(본문 확인) | 평가 |
|---|---|---|---|
| 테이블스페이스 사용률 | `tablespaces.go`(DBM 무관, 상시 수집) | `custom-metrics/oracle/official/deep.yaml`의 `deep_tablespace_usage`(`dba_tablespace_usage_metrics` 기반 used/max/free bytes, used_pct) | **이미 보유, 양쪽 다 비DBM 범주** |
| SQL 실행계획 변경과 단계 수치 | DBM `statements.go`+`plan_queries.go`(SQL 통계+플랜, EventPlatform) | `official/deep.yaml`의 `deep_sql_plan_changes` 수치에 더해 `official/standard.yaml`과 community standard의 `sup_sql_plan_steps`, 양 nonaws의 `sql_plan_steps` 제공 | **단계별 cost/cardinality/depth 수치까지 보유**. Datadog의 PlanDefinition 단계 캡처 사실은 유지한다. 우리 쪽도 단계 숫자를 수집하지만 전체 계획 전문·정규화·이력·비교 UI와 동등하지 않음 |
| Data Guard lag | `data_guard.go`(DBM 전제, 일반 게이지 메트릭) | `official/deep.yaml`의 `deep_dataguard_lag`: `v$dataguard_stats`에서 transport/apply lag를 초 단위로 직접 변환 | **이미 보유**: Datadog과 동일 소스 뷰(`v$dataguard_stats`) 사용, 별도 Datadog 구독 없이 자체 쿼리로 정의됨(Oracle 기능권한/라이선스와 운영비는 별도 사안) |
| ASM 디스크그룹 | `asm_diskgroups.go`(DBM 전제) | `official/deep.yaml`의 `deep_asm_diskgroup`: `v$asm_diskgroup` 기반 total/free/usable_file_mb/used_pct | **이미 보유**: 별도 Datadog 구독 없이 자체 쿼리로 정의됨(Oracle 기능권한/라이선스와 운영비는 별도 사안) |
| 대기클래스별 평균 활성 세션(AAS) | DBM `activity.go`의 `SampleSession()`은 기본적으로 `v$session`을 직접 쿼리하며, `QuerySamples.ActiveSessionHistory` 플래그가 true인 조건에서만 `v$active_session_history`(ASH)를 사용하는 조건부 경로다. | `custom-metrics/oracle/optional-diagnostics-pack.yaml`의 `optpack_ash_aas_by_event`: `v$active_session_history`를 최근 5분 윈도우로 직접 조회, wait_class별 AAS 산출 | **이미 보유, opt-in**: 파일 주석상 Oracle Diagnostics Pack 라이선스 보유가 확인되기 전까지 기본 off로 설정됨. Oracle Diagnostics Pack 라이선스는 Oracle사에 지불하는 별도 기능 라이선스로, Datadog DBM 구독 여부와는 무관한 사안이다. Datadog 쪽도 ASH 경로 사용 여부가 opt-in이므로, 양쪽 모두 Oracle Diagnostics Pack 라이선스 보유 여부에 따라 ASH 사용을 켜거나 끄는 동일한 운영 판단을 갖는다 |
| 세그먼트/테이블 크기, Undo 사용량, Stale 통계 | 확인범위 미발견(Datadog 쪽 동등 기능 존재 여부 미확인) | `official/deep.yaml`의 `deep_large_segments`, `deep_table_sizes`, `deep_undo_usage`, `deep_stale_stats` | **이미 보유, Datadog 비교 대상 불명확** |

### 3. 축 B: 제품 기능 격차 (이력·APM·UI)

| Datadog DBM 기능 | 데이터 성격 | 우리 쪽 상태 |
|---|---|---|
| Lock 이벤트(세션별 블로킹, PDB/SID/프로그램/머신 태깅, Event Platform) | 사건 단위 이벤트 스트림 | `custom-metrics/oracle/*.yaml` 중 lock 이벤트 전용 쿼리 확인범위 미발견 |
| ASH 샘플 스트림을 Event Platform으로 전송 | 세션 샘플 스트림(이벤트) | `optpack_ash_aas_by_event`는 **wait_class별 집계 수치**(§2)이며, 세션 단위 원본 샘플 스트림 전송은 확인범위 미발견(해당 YAML 자체 주석도 "세션 단위 row dump 금지"를 명시) |
| SQL 문장 전문 수집+난독화+force matching signature | 쿼리 전문 보존 | `deep_sql_plan_changes`는 sql_id/집계치만, SQL 전문 보존은 확인범위 미발견(단, `ai-agent/tools`가 아닌 다른 경로 가능성은 배제 못함) |
| 실행계획 단계별 구조화 캡처(`v$sql_plan_statistics_all` operation/cost/cardinality 등, `plan_queries.go` 확인) | 단계별 구조화 행, XML 아님 | `sup_sql_plan_steps`/`sql_plan_steps`의 단계별 숫자와 라벨 정의 있음. 전체 전문 계획·변경 이력·비교 UI는 별도. 숫자까지 없다고 하지 않음 |
| Database Monitoring 전용 UI(락 트리·ASH 타임라인·쿼리 상세) | UI | Grafana(`dashboards/grafana-oracle.json`, 존재만 확인): 다른 제품의 다른 UI |

`ai-agent/tools/oracle_diagnostic_tools.py`는 함수별로 지원 범위가 다르다: 파일 상단 docstring은 "RDS Oracle 및 ODB 모두 지원"이라 적지만, 본문 함수 코드를 직접 읽으면 그 지원은 **인스턴스 목록 조회·CloudWatch 메트릭 수준에서만** 성립한다:
- `get_oracle_top_sql`/`get_oracle_wait_events`/`get_oracle_db_load`(AAS·Wait Event 상세): Performance Insights(PI) 기반, `pi.get_resource_metrics(ServiceType="RDS", ...)`로 **ServiceType이 코드에 "RDS"로 하드코딩**되어 있어 **RDS Oracle 전용**이며 docstring에도 각 함수 설명에 "(RDS Oracle)"이라 명시(본문 확인). DB에 직접 연결하지 않는다.
- `get_odb_vm_cluster_metrics`/`get_odb_database_metrics`: ODB용으로 **별도로 분리된 CloudWatch 전용 함수**(CpuUtilization/ExecuteCount/StorageUsed 등). PI 기반 AAS·Wait Event 분해는 제공하지 않는다: 즉 ODB는 RDS Oracle 대비 **CloudWatch 지표로 축소된 경로**이며, PI 기반 Top SQL/Wait Event 세부 분석은 ODB에는 없다.
따라서 "RDS/ODB 양쪽 지원"은 **인스턴스 디스커버리와 기본 CloudWatch 지표 수준**에서만 사실이고, PI 기반 Top SQL/Wait Event/DB Load(AAS)는 RDS Oracle에 한정된다. PI 기반 Top SQL은 SQL Server 쪽과 동일한 성격(§SQL Server 2번 표 참조)이며, Lock/ASH 세션 스트림과는 다른 범주(요약 지표 조회)다.

### 4. 극복 우선순위 (권고: 추가 구현 아님)

1. **(권고 불필요: 이미 보유)** Data Guard lag, ASM 디스크그룹, 테이블스페이스/세그먼트/Undo/Stale 통계는 YAML로 이미 자체 구현되어 있음(별도 Datadog 구독 없이 자체 쿼리로 정의, Oracle 기능권한/라이선스와 운영비는 별도 사안이며 운영 환경 실제 수신 여부는 미검증).
2. **(운영 판단, 기본 미연결)** ASH 집계 SQL은 제공한다. Diagnostics Pack의 해당 환경 이용 조건·권한을 확인한 뒤 렌더 목록·ConfigMap 마운트·exporter 입력을 별도로 연결하고 검증해야 한다. 단순히 이미 연결된 플래그를 켜는 것으로 설명하지 않는다.
3. **(권고, 중간)** Lock 이벤트(세션별 블로킹 상세): `v$lock` 조인은 가능하나 세션 메타데이터 조인 로직 재현 필요.
4. **(남은 과제)** 단계별 수치 쿼리는 이미 있다. 이를 다시 신규 구현 과제로 적지 않는다. 전체 계획 구조·predicate·SQL 전문의 안전한 캡처·정규화·버전별 보존과 비교 UI는 별도 저장 스키마/파이프라인 설계가 필요하다.
5. **(현행 유지, 우선순위 낮음)** SQL 문장 전문 보존+난독화, ASH 원본 세션 스트림의 Event Platform급 저장은 백엔드 파이프라인 전체를 수반해 구현 범위가 가장 넓음: 가치 비교가 아니라 범위 기준으로 뒤로 둠.

### References
- [[C1]](https://github.com/DataDog/datadog-agent/tree/7a9e278b10ebc18e1f0becb8a5f5ce9aa8c54d47/pkg/collector/corechecks/oracle) datadog-agent Oracle Go 체크 디렉토리(공개, 고정 SHA)
- [[C2]](https://raw.githubusercontent.com/DataDog/datadog-agent/7a9e278b10ebc18e1f0becb8a5f5ce9aa8c54d47/pkg/collector/corechecks/oracle/oracle.go) oracle.go
- [[C3]](https://raw.githubusercontent.com/DataDog/datadog-agent/7a9e278b10ebc18e1f0becb8a5f5ce9aa8c54d47/pkg/collector/corechecks/oracle/locks.go) locks.go
- [[C4]](https://raw.githubusercontent.com/DataDog/datadog-agent/a8964160eaf5ebcb4091bfdb95ebfa25ddf3f70f/pkg/collector/corechecks/oracle/activity.go) activity.go
- [[C5]](https://raw.githubusercontent.com/DataDog/datadog-agent/7a9e278b10ebc18e1f0becb8a5f5ce9aa8c54d47/pkg/collector/corechecks/oracle/sysmetrics.go) sysmetrics.go
- [[C6]](https://raw.githubusercontent.com/DataDog/datadog-agent/7a9e278b10ebc18e1f0becb8a5f5ce9aa8c54d47/pkg/collector/corechecks/oracle/plan_queries.go) plan_queries.go(planQuery12/planQuery11, v$sql_plan_statistics_all 확인)
- [[C7]](https://raw.githubusercontent.com/DataDog/datadog-agent/7a9e278b10ebc18e1f0becb8a5f5ce9aa8c54d47/pkg/collector/corechecks/oracle/statements.go) statements.go(PlanDefinition 구조체, ExecutionPlans.Enabled 게이팅 확인)
- data_guard.go, resource_manager.go, asm_diskgroups.go, tablespaces.go: 동일 디렉토리, 전송 방식(sendMetric vs EventPlatformEvent) 직접 확인
- `custom-metrics/oracle/official/deep.yaml`, `custom-metrics/oracle/optional-diagnostics-pack.yaml`: WORKSHOP repo, 본문 전체 읽음(이번 교정 반영)
- `ai-agent/tools/oracle_diagnostic_tools.py`: WORKSHOP repo, 본문 읽음


## 결론

| 관측 범주 | AWS 원천·Advanced | 기본 Exporter | 커스텀 집계 / 별도 진단 |
|---|---|---|---|
| AAS·wait·Top SQL | RDS 지원범위 제공 | 일부 세션/카운터, 같은 분석은 아님 | V$ 기반 추가 집계 |
| 실행계획 | RDS Oracle Advanced 조건부 | 전문 이력 없음 | plan_count 및 단계별 cost/cardinality/depth 구현. 전체 계획 전문·이력/UI는 별도 |
| tablespace·resource·ASM | 배포/서비스별 확인 | 선택한 exporter 내장 context | 제한된 risk/원인 집계; ASM 접근권한 별도 |
| Data Guard·Undo·Redo | AWS에도 관련 원천 일부 | exporter별 차이 | deep_dataguard_lag 등 정의, 실제 수신 별도 검증 |
| ASH 기반 AAS | native 제품별 지원조건 확인 | 기본 기능으로 간주하지 않음 | Diagnostics Pack opt-in 정의, 기본 미연결. 라이선스·권한·배포 작업 별도 |
| ODB 인프라·RDS OS | 각 서비스 원천 구분 | DB exporter로 호스트 전체 대체 불가 | 지원되지 않는 API를 도구명만 보고 지원한다고 하지 않음 |

RDS Oracle에서는 동등한 카운터를 Exporter로 우선 수집하고 AWS 전용 관측·계획 분석을 유지한다. ODB는 RDS용 PI API를 그대로 적용하지 않는다. 자체관리/ASM/Data Guard는 연결·권한·에디션·라이선스 조건을 먼저 확인한다. 상용 제품 요금이 없다는 것과 Oracle 라이선스 및 운영비가 없다는 것은 다르다.



## 상용 비교표·출처와 함께 읽기

CloudWatch Database Insights, Datadog, New Relic, Grafana Cloud의 수집 항목과 제품 기능 비교는 `db-monitoring-platform-comparison_ko.md`를 따른다. 공개 수집기 GitHub 파일·고정 버전·실제 열람 URL은 `db-monitoring-collector-sources_ko.md`에 수록했다. 동일 기능은 AWS와 Exporter 양쪽에 표시하고, 실제 수집 경로는 의미·단위·차원이 동등할 때 직접 DB 접속형 Exporter를 우선한다. YACE는 CloudWatch API 기반이므로 이 방식만으로 호출 비용이 줄지 않는다.
