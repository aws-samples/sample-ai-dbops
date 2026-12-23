# SQL Server · Oracle 커스텀 메트릭 보완형/공백형 확장 (2026-10-14)

## 현재 수집기 적용 상태

**현재 기준: PRODUCTION `04e1021` / WORKSHOP `edca4dd` (2026-10-15).** 코드·파일의 정적 대조이며 실제 DB·Exporter 실행, AWS/Kubernetes 배포, 부하·비용 측정 완료를 뜻하지 않는다.

이 문서는 기존 확장 분석과 현재 구현 경계를 함께 제공한다. 아래의 격리 클론 경로·행 번호·테스트 로그는 **2026-10-14 분석 당시 근거**이며 현재 저장소에서 다시 실행한 결과가 아니다. 최신 기능 설명은 [문서 목차](db-monitoring-document-index_ko.md), 최종 코드 변경 범위는 [COLLECTOR_SYNC_NOTES](../custom-metrics/COLLECTOR_SYNC_NOTES_ko.md)를 따른다.

### SQL Server·Oracle: 최종 형식과 증거 경계

| 대상 | 현재 해석 / 적용 |
|---|---|
| SQL Server collector | 단일 YAML의 최상위 `queries`와 `metrics`; 다중 값은 값 컬럼별 메트릭으로 매핑 |
| Version Store | `sqlserver_rt_version_store_kb_cntr_value`는 누적 KB counter. 초당 KB는 `rate(...[5m])`로 계산 |
| Update conflict | `sqlserver_rt_update_conflict_ratio_ratio`는 대응 base 카운터로 나눈 ratio |
| Query Store plan | nonaws `mssql_query_store_plan_xml_bytes`는 숫자 크기만 상시수집. XML 원문은 `sqlserver/optional-queryplan-xml-ondemand.sql`에서 대상 DB별 수동 조회 |
| Deadlock XEL | `sqlserver/optional-deadlock-xel-ondemand.sql`에서 파일 접근권한·읽기 비용 확인 후 수동 조회. victim-list로 피해자를 판정하며 나머지를 승자로 단정하지 않음 |
| Oracle plan 단계 | community/official `sup_sql_plan_steps`는 SQL/계획 원문 대신 cost/cardinality/depth 숫자. 상위 5 cursor와 child_number/step_id/plan_hash 라벨로 반환량·유일성 보강. cost/cardinality는 추정치이며 실제 처리 행수가 아님 |
| Oracle autoextend | `deep_datafile_autoextend`의 headroom은 설정상 확장 여유. 실제 디스크/ASM free 보증 아님 |
| Oracle nonaws | community `oracle-nonaws-custom-metrics.yaml` 또는 공식 `oracle/official/nonaws.yaml` 중 Exporter에 맞는 단일 `metrics` 형식 선택. 둘 다 기본 tier 배포 제외 |
| Oracle ASH | 일반 nonaws에서 분리. `oracle/optional-diagnostics-pack.yaml`은 해당 환경의 라이선스·이용 조건·권한 확인 후 별도 opt-in |

Oracle community에는 공식 Exporter의 `scrapeinterval`을 주입하지 않는다. WORKSHOP community standard의 기존 활성 필드 세 개는 최종 동기화에서 주석화했고, WORKSHOP 고유 SQL 주석은 유지했다. community 주기는 Prometheus `scrape_interval`로 정한다. 아래 최초 작업의 "community 미변경" 설명은 **당시 작업 범위**이며 최종 커밋에서는 community/official 양쪽을 교정했다.

SQL Server nonaws의 `min_interval` 미지정과 혼합 perf-counter gauge 등 기존 제약은 남아 있다. ASH/AG 선택 파일이나 수동 XML/XEL이 기본 tier에 자동 연결되거나 실DB 검증된 것은 아니다.

[최신 SQL Server 설명](engine-monitoring-3tier-narrative-sqlserver_ko.md) · [최신 Oracle 설명](engine-monitoring-3tier-narrative-oracle_ko.md)

---

> **검증 성격 고지**: 이 문서와 구현의 검증은 **전부 정적/오프라인/격리 검증**이다.
> 실제 RDS SQL Server·RDS Oracle 인스턴스, 실제 CloudWatch API, 실제 Kubernetes/exporter 런타임에
> **접속하거나 실행한 바 없다**. "실환경 검증 완료"가 아니며, 운영 반영 전 실인스턴스에서
> 권한·반환열·비용을 별도로 확인해야 한다.
>
> 작업 공간: 격리 클론 `advanced-review/workshop`, `advanced-review/production` 양쪽 동일 반영.
> 최초 분석 당시 실제 깃 소스는 읽기 참조·수정을 하지 않았다. 현재 반영 상태는 위 최종 적용 상태를 따른다
> (최초 확장 작업 당시의 사실 확인은 격리 클론 + 공식 문서/업스트림 원본으로 수행).

## 0. 판정 기준과 근거 소스

분류는 이름 매칭이 아니라 **target + definition + unit + time-semantics + statistical-scope 전부 일치 시에만 "중복"**으로 판정했다.

| 라벨 | 정의 |
|---|---|
| **보완형** | CW 네이티브·베이스 익스포터·기존 custom-metrics 중 **어딘가는 이미 수집**하지만 해석/귀속/범위가 불완전 → 기존 수치를 다시 만들지 않고 "누구/무엇"을 좁힌다. |
| **공백형** | CW 네이티브·베이스 익스포터·기존 custom-metrics **어디에도 없는 진짜 공백**. |
| **policy-choice** | 기술적으로는 CW/익스포터가 제공하지만 비용/정책상 안 켠 것 → 커스텀 고유 가치로 포장하지 않는다. |

직접 열어 확인한 1차 소스(추측 없음):

| # | 소스 | 확인 내용 |
|---|---|---|
| S1 | `advanced-review/research/aws-rds-metrics.txt` (AWS/RDS 네임스페이스 공식 표 캐시) | SQL Server 전용 `TempDbAvailableDataSpace`/`TempDbAvailableLogSpace`/`TempDbDataFileUsage`/`TempDbLogFileUsage` 존재. `TransactionLogsDiskUsage`는 **PostgreSQL 전용**. `ReplicaLag`는 SQL Server·Oracle 포함. |
| S2 | `https://raw.githubusercontent.com/awaragi/prometheus-mssql-exporter/master/README.md` | 기본 메트릭 전량. 특히 `mssql_database_filesize{database,logicalname,type,filename}` = **파일별 물리 크기(KB)**, `mssql_log_growths{database}` = 증가 **횟수**, `mssql_io_stall{database,type}`/`mssql_io_stall_total{database}` = **DB 단위** 누적 stall(ms). |
| S3 | `https://raw.githubusercontent.com/oracle/oracle-db-appdev-monitoring/main/default-metrics.toml` | 공식 Oracle 익스포터 **기본 수집 전량**: `sessions`, `resource`(gv$resource_limit), `asm_diskgroup`, `activity`(gv$sysstat **4개 이름만**: parse count (total)/execute count/user commits/user rollbacks), `process`, `wait_time`(**gv$system_wait_class = wait_class 단위**), `tablespace`(dba_tablespace_usage_metrics bytes/max_bytes/free/used_percent), `db_system`(cpu_count/sga_max_size/pga_aggregate_limit 파라미터값), `db_platform`, `top_sql`(gv$sqlstats elapsed TOP 15), `cache_hit_ratio`(gv$con_sysmetric). |
| S4 | `advanced-review/{workshop,production}/custom-metrics/{sqlserver,oracle}/**` | 기존 커스텀 쿼리 전문(아래 파일:라인 인용은 모두 이 원본 기준). |
| S5 | `advanced-review/research/four-engine-catalogue.md` | Database Insights Advanced 공식 기능표 요지: **가이드형 SQL 락 분석은 PostgreSQL 계열 전용(SQL Server·Oracle 미지원)**, 실행계획 분석은 Aurora PG·RDS Oracle·RDS SQL Server 지원, Advanced 모드는 기본값이 아니라 명시적 옵션. |
| S6 | `production/deploy.sh:1399-1401,1656-1658`, `workshop/deploy-all.sh:1610-1612`, `workshop/scripts/central-sync.sh:83-90`, `scripts/render-tier-intervals.py` | 배포가 실제로 렌더하는 파일 집합(= 무엇이 기본 on 이고 무엇이 opt-in 인지 판단 근거). |

---

## 1. 작업 A — 카탈로그 `[진정한 Custom]` 항목 재분류

### 1.1 SQL Server

| 카탈로그 항목 | 현재 수집 위치(파일:라인) | 재분류 | 근거 / 남아 있는 부족분 |
|---|---|---|---|
| 4. `sqlserver_rt_blocking_sessions` | `custom-metrics/sqlserver/realtime.yaml:27-35` (`COUNT(*)`, `COUNT(DISTINCT blocking_session_id)`, `MAX(wait_time)`) | **보완형** | DBI 가이드형 Lock 분석은 PG 전용(S5)이라 "항목 자체"는 CW/익스포터 공백을 메운다. 그러나 구현이 **개수 집계뿐**이어서 체인 깊이·루트 세션 귀속이 없다 → 신규 SS-1. |
| 5. `sqlserver_std_index_usage` | `standard.yaml:81-97` | **공백형(유지)** | `sys.dm_db_index_usage_stats`는 CW(S1)·awaragi(S2) 어디에도 없음. |
| 6. `sqlserver_std_file_io` | `standard.yaml:98-113` | **보완형(카탈로그 정정)** | 카탈로그는 "파일 단위 분해는 어디에도 없음 → 진정한 Custom"이라 했으나, awaragi가 `mssql_io_stall{database,type}`로 **DB 단위 누적 stall 을 이미 제공**(S2). 커스텀의 가치는 "존재하지 않는 지표"가 아니라 **파일 단위 귀속(범위 정밀화)** 이다. |
| 7. `sqlserver_deep_tempdb_usage` | `deep.yaml:71-79` | **보완형(카탈로그 정정)** | 카탈로그는 "tempdb 내부 상태는 CW 어느 경로로도 없음 → 진짜 공백"이라 했으나, CW 네이티브에 SQL Server 전용 **tempdb 공간 4종**이 존재(S1). 커스텀의 가치는 공간 총량이 아니라 **소비자 카테고리 귀속**(user/internal/version store). 실제로 비어 있는 축은 **경쟁(PAGELATCH)과 version store 수명** → 신규 SS-2. |
| 8. `sqlserver_deep_query_store_top_cpu` | `deep.yaml:81-95` | **공백형(유지)** | Query Store 뷰는 CW·awaragi 미제공. |
| 9. `sqlserver_deep_plan_regressions` | `deep.yaml:123-140` | **공백형(유지)** | 플랜 세대 비교는 미제공. |
| 10. `sqlserver_deep_missing_indexes` | `deep.yaml:27-46` | **공백형(유지)** | 옵티마이저 추천 DMV 미제공. |
| 11. `sqlserver_deep_index_fragmentation` | `deep.yaml:107-122` | **공백형(유지)** | 물리 단편화 미제공. |
| 12. `sqlserver_deep_database_file_sizes` | `deep.yaml:96-106` | **보완형(카탈로그 정정)** | 카탈로그는 "`mssql_database_filesize`는 증가 이벤트 카운터일 뿐"이라고 했는데 **틀렸다**: awaragi 공식 README 기준 `mssql_database_filesize{database,logicalname,type,filename}`는 **파일별 물리 크기(KB)**다(S2). 따라서 `size_mb`는 단위 스케일만 다른 **중복**이고, 고유분은 `space_used_mb`/`max_size_mb`뿐이다. 남은 공백은 "왜 못 줄어드나 / 더 늘 수 있나" → 신규 SS-4. |
| (주석) Agent 잡 | 미구현 | **공백형(후보, 이번 미구현)** | `msdb.dbo.sysjobhistory`는 CW·익스포터 미제공. 다만 `SQLAgentReaderRole` 권한 전제와 `run_date`/`run_time` 정수 인코딩 처리가 필요해 권한 미확인 상태로 기본 수집에 넣지 않았다(의도적 보류, 사실 기재). |

### 1.2 Oracle

| 카탈로그 항목 | 현재 수집 위치 | 재분류 | 근거 / 남아 있는 부족분 |
|---|---|---|---|
| 4. `std_lock_distribution` | `oracle/official/standard.yaml:100-117` | **공백형(항목 자체 유지)** + 보완 필요 | Oracle도 DBI 가이드형 Lock 분석 없음(S5), 익스포터 기본에도 락 지표 없음(S3). 단 `rt_blocking_sessions`(`realtime.yaml:86-103`)가 개수 집계뿐 → 체인 귀속 부족 → 신규 OR-6. |
| 5. `std_sga_components` | `standard.yaml:118-137` | **공백형(유지)** | 기본 `db_system`은 `sga_max_size` **파라미터 값**만 제공(S3) → 컴포넌트별 사용량과 정의가 다름. |
| 6. `std_redo_log_switches` | `standard.yaml:138-150` | **공백형(유지)** + 보완 필요 | 스위치 횟수만. 그룹 상태(ACTIVE/미아카이브)는 없음 → 신규 OR-2. |
| 7. `std_pga_stats` | `standard.yaml:151-170` | **공백형(유지)** | 기본은 `pga_aggregate_limit` 파라미터값만(S3), 실사용량 아님. |
| 8. `deep_tablespace_usage` | `deep.yaml:5-25` | **Exporter-equivalent(카탈로그 정정)** | 공식 익스포터 **기본** `tablespace` 컨텍스트가 동일 뷰(`dba_tablespace_usage_metrics`)에서 bytes/max_bytes/free/used_percent 를 제공(S3) → target·definition·unit·time-semantics·scope 전부 일치 = **중복**. "진정한 Custom"이 아니다. |
| 9. `deep_sql_plan_changes` | `deep.yaml:53-84` | **공백형(유지)** | 기본 `top_sql`은 elapsed 만(S3). |
| 10. `deep_stale_stats` | `deep.yaml:180-` | **공백형(유지)** | 통계 신선도 미제공. |
| 12. `std_shared_pool_reload` | `standard.yaml:207-` | **공백형(유지)** | `v$librarycache` 미제공. |
| (추가 발견) `deep_asm_diskgroup` | `deep.yaml:157-179` | **Exporter-equivalent** | 기본 `asm_diskgroup`(total/free)과 중복(S3). 더구나 RDS 관리형에서는 ASM 접근 자체가 해당 없을 수 있다. |
| (추가 발견) `rt_sysstat_counters` 중 4개 | `realtime.yaml:41-85` | **Exporter-equivalent(부분)** | `user_commits`,`user_rollbacks`,`parse count (total)`,`execute count`는 기본 `activity` 컨텍스트가 수집하는 **바로 그 4개 이름**(S3). 나머지(physical reads/writes 등)는 고유. |
| (추가 발견) `std_system_events`/`rt_system_events_by_class` | `standard.yaml:72-99`, `realtime.yaml:104-123` | **Exporter-equivalent(wait_class 단위)** | 기본 `wait_time`이 `gv$system_wait_class` 기반 wait_class 단위 누적초를 제공(S3). 커스텀도 wait_class 로 집계 → 중복. **event 단위**가 비어 있음 → 신규 OR-4. |
| (추가 발견) `rt_sessions_summary` | `realtime.yaml:22-40` | **보완형** | 기본 `sessions`가 status/type 별 세션 수를 제공(S3) → active/inactive 카운트는 중복. 고유분은 `max_session_duration_seconds`뿐. |

> 위 4건(**deep_tablespace_usage, deep_asm_diskgroup, rt_sysstat_counters 4개 이름, system_events wait_class**)은 **기존 구현의 중복**이며 이번 작업에서 **삭제하지 않았다**(제거는 대시보드/AI 프롬프트 의존성 조사 후 별도 승인 사안). 분류만 정정해 기록한다.

---

## 2. 작업 B — 신규 구현 (보완형/공백형)

공통 설계 규칙:
- **Prometheus 레이어 = 집계만**(count/max/avg/enum/flag). 세션 ID·SQL 텍스트·플랜 XML 같은 상세 증거는 **`ai-agent/tools` 온디맨드 레이어**가 담당하므로 역할을 겹치지 않게 분리했다.
- read-only 전용. KILL/ALTER/DBCC/인덱스 변경/통계 수집 등 **상태 변경문 0건**(오프라인 테스트 T3로 강제).
- 타임아웃/가드: Oracle 은 `querytimeout: 10s` + `scrapeinterval` 전건 명시. SQL Server 는 **서버측 문장 타임아웃 힌트가 존재하지 않으므로**(MySQL 의 `MAX_EXECUTION_TIME` 등가물 없음) ① sql_exporter 전역 `scrape_timeout`(`deploy.sh:1419-1425`의 메인 config), ② `OPTION (MAXDOP 1)` 전건 강제, ③ 경량 DMV 한정 + `TOP n` 행수 캡, ④ tier `min_interval`(10s/60s/3600s)로 상한을 구성했다. 다중 문장 배치(`SET LOCK_TIMEOUT`)는 익스포터의 배치 실행 호환성을 **확인하지 못했으므로 채택하지 않았다**(추측 금지).

### 2.1 SQL Server

| ID | 라벨 | 신규 식별자 | 계층 | 현재 어디서 수집되는지 vs 부족분 vs 신규분 |
|---|---|---|---|---|
| **SS-1** | 보완형 | `sqlserver_rt_blocking_chain_{max_chain_depth,root_blocker_count,idle_open_tran_root_count,root_max_open_tran_count}` | realtime(10s) | **현재**: `realtime.yaml:27-35`가 차단 세션 **개수**만. CW/DBI: SQL Server 는 가이드형 Lock 분석 미지원(S5). awaragi: 없음(S2). **부족**: A→B→C 체인 깊이, 최상위 루트, "루트가 sleeping 인데 미커밋"(= 애플리케이션 커넥션 반환 누락)의 구분. **신규**: 재귀 CTE 로 체인을 전개하되 `depth < 32` 가드로 블로킹 사이클에서도 종료, 세션 ID 라벨 없이 집계 4종만 노출. |
| **SS-2a** | 보완형 | `sqlserver_rt_tempdb_contention_{pagelatch_waiting_tasks,pagelatch_max_wait_ms,pageiolatch_waiting_tasks}` | realtime(10s) | **현재**: CW 가 tempdb **공간** 4종 제공(S1), `deep.yaml:71-79`가 소비자별 page 수(1시간). **부족**: 둘 다 "공간"이고 **경쟁**이 없음. `sys.dm_os_wait_stats`(누적, `standard.yaml:61-80`)와 달리 `sys.dm_os_waiting_tasks`는 **현재 대기 스냅샷**이라 time-semantics 가 달라 중복이 아니다. **신규**: `resource_description LIKE '2:%'`(dbid 2=tempdb)로 tempdb PAGELATCH/PAGEIOLATCH 대기 태스크 수·최장 대기만 집계. *한계(명시)*: PFS/GAM/SGAM 페이지 판별은 문자열 파싱 의존이 커서 하지 않고 tempdb PAGELATCH 전체를 합산한다. |
| **SS-2b** | 보완형 | `sqlserver_rt_version_store_age_{active_snapshot_tran_count,oldest_snapshot_tran_seconds}` | realtime(10s) | **현재**: `version_store_reserved_page_count`(`deep.yaml:71-79`)는 "얼마나 쌓였나"만. **부족**: "누가 오래 쥐고 있나(수명)". **신규**: `sys.dm_tran_active_snapshot_database_transactions` 의 건수·최장 수명 집계(카탈로그 7항이 "DBA 가 직접 조회 가능"이라고만 적어둔 뷰를 상시 집계로 승격). |
| **SS-2c** | 보완형 | `sqlserver_std_tempdb_file_config_{data_file_count,size_uniform_flag,percent_growth_flag}` | standard(60s) | **현재**: 없음(CW·awaragi·기존 커스텀 전부). **부족**: tempdb 할당 경쟁의 **구조적 원인**(파일 수/균등 크기/%증가)이 수치 옆에 없어 원인 귀속이 안 된다. **신규**: 설정 플래그 3종(라벨 없음 = 3 시리즈). |
| **SS-3a** | 공백형 | `sqlserver_deep_plan_cache_bloat_{total_plans,total_mb,single_use_plans,single_use_mb,single_use_pct}` | deep(3600s) | **현재**: realtime 의 `SQL Compilations/sec`·`SQL Re-Compilations/sec` 누적 카운터(`realtime.yaml:76-95`)는 "컴파일이 많다"만. CW/awaragi 에 플랜 캐시 구성 지표 없음. **부족**: 캐시가 **일회용 ad-hoc 플랜으로 부풀었는지**. **신규**: `sys.dm_exec_cached_plans` 집계 1행(`cacheobjtype='Compiled Plan'` + `objtype IN ('Adhoc','Prepared')`). 플랜 캐시 메모리 스캔 비용 때문에 **deep(기본 1시간) 계층 한정**. |
| **SS-3b** | 공백형 | `sqlserver_deep_plan_recompile_pressure_{max_plan_generation,regenerated_plan_count,cached_statement_count}` | deep(3600s) | **현재**: 재컴파일 **비율**만 존재. **부족**: 재컴파일 폭풍의 **집중도**(같은 쿼리의 플랜이 몇 세대 재생성됐나). **신규**: `plan_generation_num` 집계 3종(쿼리별 row dump 금지). |
| **SS-4a** | 공백형 | `sqlserver_std_log_reuse_wait_active{database_name,log_reuse_wait}` | standard(60s) | **현재**: 로그 **크기**는 awaragi `mssql_database_filesize`(S2)와 `deep.yaml:96-106`에 있음. CW 에는 SQL Server 용 로그 크기 지표 **없음**(`TransactionLogsDiskUsage`는 PostgreSQL 전용, S1). **부족**: "왜 잘리지 않나"(LOG_BACKUP/ACTIVE_TRANSACTION/AVAILABILITY_REPLICA 등). **신규**: `sys.databases.log_reuse_wait_desc`를 **열거형 flag(값=1)** 로 노출, `'NOTHING'` 제외 → 정상 시 시리즈 0개. `TOP 50` 캡. |
| **SS-4b** | 공백형 | `sqlserver_std_file_growth_config_{autogrowth_disabled,percent_growth,growth_headroom_mb}` | standard(60s) | **현재**: 크기/사용량/최대크기는 `deep.yaml:96-106`(1시간). **부족**: `growth=0`(자동증가 off), `is_percent_growth`, max_size 까지 **잔여 여유**. 이것들은 CW·익스포터·기존 커스텀 전부 미수집. **신규**: 파일별 flag 2종 + headroom(MB). `TOP 50` 캡. *주의*: `sys.database_files`는 접속 DB 한정(기존 `deep.yaml:96`과 동일 제약, 설계 일관). |
| **SS-5** | 공백형 · **opt-in(기본 off)** | `custom-metrics/sqlserver/optional-alwayson.yaml` → `sqlserver_opt_ag_replica_lag_*` 6종 | 미배포 | **현재**: `ReplicaLag`(CW, S1)는 RDS 복제 지연 1개 값. **부족**: AG 복제본의 log send queue/redo queue/동기화 상태/suspend 여부. **기본 off 이유**: ① 배포 스크립트가 `{realtime,standard,deep}.yaml` 3개만 렌더(S6)하므로 이 파일은 참조되지 않음, ② **RDS Multi-AZ SQL Server 에서 모니터링 계정의 `sys.dm_hadr_*` 접근 가능성을 이번 작업에서 확인하지 못했다**(미확인 전제를 기본 수집에 넣지 않음), ③ AG 없는 단일 인스턴스에서는 공집합이며 공집합을 "지연 0"으로 오판하면 안 됨. 켜는 절차는 파일 헤더에 기재. |
| **SS-6** | 상시수집 제외, 최종 코드에 수동 XEL SQL 제공 | 데드락 그래프 XML | 수동 | awaragi `mssql_deadlocks`(S2)가 **발생률**을 이미 제공. 희생자/리소스 식별은 XML 이므로 **Prometheus 시계열에 부적합**하고, `system_health` 링버퍼 XML 셰레딩은 비용이 커 상시 수집에 맞지 않는다. 역할 분리 원칙에 따라 **수동/온디맨드 상세 증거**로 분리한다. 최종 코드에는 `sqlserver/optional-deadlock-xel-ondemand.sql`을 제공하며 기본 tier에서는 읽지 않는다. |
| **SS-7** | (의도적 미구현) | 대기유형 "태스크 단위" 분해 | — | `realtime.yaml:37-51`이 이미 `sys.dm_exec_requests` 기준 wait_type 별 세션 수를 제공. `sys.dm_os_waiting_tasks` 기준은 병렬 워커 스레드까지 센다는 차이뿐이어서 **중복 위험이 가치보다 크다**고 판단해 구현하지 않았다(차이만 기록). |

### 2.2 Oracle — 라이선싱 경계 준수

**기본 수집에 쓴 객체는 전부 Pack 비종속**: `V$SESSION`, `V$SYSTEM_EVENT`, `V$UNDOSTAT`, `V$LOG`, `V$LATCH`, `V$SYSSTAT`.
`V$ACTIVE_SESSION_HISTORY`/`X$ASH`/`DBA_HIST_*`(허용 6종 예외 제외)/`DBMS_WORKLOAD_REPOSITORY`/`DBMS_ADDM`은 **기본 파일에서 0건**(오프라인 테스트 T6이 정규식으로 강제, 허용 6종은 화이트리스트 처리).

| ID | 라벨 | 신규 context | 계층 | 현재 vs 부족 vs 신규 |
|---|---|---|---|---|
| **OR-6** | 보완형 | `sup_blocking_chain` (`max_chain_depth`, `root_blocker_count`, `inactive_root_blocker_count`, `root_max_idle_seconds`) | realtime(10s) | **현재**: `realtime.yaml:86-103`이 차단 세션 개수·최장 대기만. CW/DBI: Oracle 도 가이드형 Lock 분석 미지원(S5). 익스포터 기본: 락 지표 없음(S3). **부족**: 체인 깊이와 루트 세션, "루트가 INACTIVE"(= 미커밋 방치) 구분. **신규**: `CONNECT BY NOCYCLE PRIOR blocking_session = sid` + `CONNECT_BY_ISLEAF` 로 루트 식별, 집계 4종만. 사이클 가드 `NOCYCLE`. |
| **OR-4** | 보완형 | `sup_wait_events_focus{event_name}` (`total_waits`, `time_waited_seconds`, `total_timeouts`) | realtime(10s) | **현재**: 익스포터 기본 `wait_time`은 `gv$system_wait_class` **wait_class 단위**(S3), 커스텀 `std_system_events`/`rt_system_events_by_class`도 wait_class 단위. **부족**: `enq: TX - row lock contention` 처럼 **event 단위** 구분. **신규**: 고신호 **13개 이벤트 고정 allowlist**(V$SYSTEM_EVENT 전체 노출 금지 → 카디널리티 상한 13). |
| **OR-1** | 공백형 | `sup_undo_risk` (`tuned_retention_seconds`, `max_query_seconds`, `retention_margin_seconds`, `snapshot_too_old_errors`, `no_space_errors`, `undo_blocks_used`) | standard(60s) | **현재**: `deep.yaml:85-100`이 `DBA_UNDO_EXTENTS` 상태별 **공간**(1시간), 익스포터 기본 `tablespace`도 공간(S3). **부족**: ORA-01555 의 실제 판정축인 **보유시간 vs 최장 쿼리**. **신규**: `V$UNDOSTAT` 최신 1행(`ROWNUM = 1`)에서 여유(음수=위험)와 버킷 내 ORA-01555/공간부족 건수. *주의 기재*: `ssolderrcnt`/`nospaceerrcnt`는 10분 버킷 값이라 counter 가 아니라 gauge 로 선언. |
| **OR-2** | 공백형 | `sup_redo_group_state` (`groups_total`, `groups_active`, `groups_current`, `groups_unarchived`, `max_group_bytes`) | standard(60s) | **현재**: `standard.yaml:138-150` 스위치 **횟수**, `realtime.yaml:141-159` redo sysstat 카운터. **부족**: "ACTIVE 그룹이 몇 개인가 / 아카이브 안 된 그룹이 있나" = 로그 스위치 스톨의 직접 원인. CW·익스포터 기본 전부 미수집. **신규**: `V$LOG` 집계 5종. |
| **OR-3** | 공백형 | `sup_latch_contention{latch_name}` (`gets`,`misses`,`sleeps`,`immediate_gets`,`immediate_misses`) | standard(60s) | **현재**: latch 지표 **전무**(CW·익스포터 기본·기존 커스텀). **부족**: Concurrency wait_class 가 올라갔을 때 어떤 latch 인지. **신규**: 고신호 **6개 latch 고정 allowlist**(V$LATCH 전체는 수백 행 → 금지). 12c+ 에서 mutex 로 대체된 latch 는 행이 없을 수 있어 `ignorezeroresult: true`. |
| **OR-5** | 공백형 | `sup_parallel_downgrade{stat_name}` (`value`) | standard(60s) | **현재**: 익스포터 기본 `activity`는 `gv$sysstat` **4개 이름만**(S3), 기존 커스텀 allowlist(`rt_sysstat_counters`/`rt_consistent_read`/`std_block_cleanout`/`std_buffer_cache_pressure`)에도 병렬 통계 없음. CW 에도 없음. **부족**: 병렬 쿼리가 **직렬로 다운그레이드**되어 느려진 상황의 탐지. **신규**: 다운그레이드 5단계 + 병렬화 통계 등 9개 이름 고정 allowlist. |
| **OR-7** | 공백형 · **opt-in(기본 off)** | `custom-metrics/oracle/optional-diagnostics-pack.yaml` → `optpack_ash_aas_by_event{wait_class}` | 미배포 | **라이선스 전제조건: Oracle Diagnostics Pack 보유**. `V$ACTIVE_SESSION_HISTORY`·`X$ASH`는 Pack 포함 객체이므로 **라이선스 없이 조회하면 위반**이다. 기본 off 근거: 배포 스크립트가 `official/{realtime,standard,deep}.yaml` 3개만 렌더(S6) → 이 파일 미참조. 수집 시에도 최근 5분 윈도우·wait_class 집계만(세션 row dump 금지). |

### 2.3 변경 파일 목록 (두 클론 동일)

```
custom-metrics/sqlserver/realtime.yaml          + query 3, metric 9
custom-metrics/sqlserver/standard.yaml          + query 2, metric 7   (log_reuse_wait 는 inline query)
custom-metrics/sqlserver/deep.yaml              + query 2, metric 8
custom-metrics/sqlserver/optional-alwayson.yaml (신규, opt-in 기본 off)
custom-metrics/oracle/official/realtime.yaml    + context 2
custom-metrics/oracle/official/standard.yaml    + context 4
custom-metrics/oracle/optional-diagnostics-pack.yaml (신규, opt-in 기본 off)
scripts/tests/validate_ss_oracle_metrics.py          (신규 오프라인 검증)
scripts/tests/run-sqlserver-oracle-metric-tests.sh   (신규 래퍼)
```

신규 Prometheus 시계열 상한(기본 on 분): SQL Server 24 메트릭(라벨 있는 것은 DB/파일 수 비례, `TOP 50` 캡), Oracle 6 context(이벤트 13 + latch 6 + sysstat 9 + 라벨 없는 집계).

**최초 작업의 미변경 결정 (최종 변경은 상단 참조)**:
- `custom-metrics/oracle/{standard,realtime,deep}.yaml`(레거시 비-official 포맷)은 **건드리지 않았다**. 프로덕션 `deploy.sh:1656-1658`과 워크숍 `central-sync.sh:83-85`가 모두 `oracle/official/*`만 렌더하므로 레거시본은 배선되어 있지 않고, 포맷이 다른 사본을 함께 수정하면 SSOT 가 둘로 갈라진다.
- 기존 중복 항목(§1.2 하단 4건) 삭제도 하지 않았다(대시보드/AI 의존성 조사 후 별도 승인 사안).

**인접 문제(수정하지 않고 보고)**: 워크숍 클론에는 `custom-metrics/oracle/official/`이 **원래 없었는데** `workshop/scripts/central-sync.sh:83-85`가 그 경로를 참조한다(기존 latent 불일치). 이번에 parity 를 맞추기 위해 프로덕션 official 3파일을 워크숍으로 **복사**한 뒤 신규 context 를 추가했다. 워크숍 `deploy-all.sh`에는 Oracle 배포 경로가 아예 없으므로 런타임 동작 변화는 없다.

---

## 3. 작업 C — 오프라인 테스트

`scripts/tests/run-sqlserver-oracle-metric-tests.sh` → `validate_ss_oracle_metrics.py` (AWS·kubectl·DB 접속 없음).

| 테스트 | 강제하는 계약 |
|---|---|
| T1 | 두 엔진 신규 식별자 존재 + 전 파일 YAML 파싱 |
| T2 | sql_exporter 0.14.3 계약: values 1개(아니면 value_label), `query_ref` 정의 존재, 메트릭명 유일 |
| T3 | read-only: `KILL/ALTER/UPDATE/DELETE/INSERT/MERGE/TRUNCATE/DROP/CREATE/GRANT/DBCC/EXEC/SHRINKFILE/REBUILD/VACUUM/DBMS_STATS/COMMIT/ROLLBACK/FOR UPDATE` 0건 |
| T4 | 저카디널리티: 라벨 allowlist, 신규 SQL 전건이 집계/`TOP n`/`ROWNUM`/고정 IN-list 중 하나 (row dump 금지) |
| T5 | Oracle 전 신규 context `querytimeout`+`scrapeinterval` 보유, SQL Server 신규 SQL 전건 `OPTION (MAXDOP 1)`, 블로킹 체인 재귀 깊이 가드, Oracle `NOCYCLE` 가드, collector `min_interval` 유지 |
| T6 | Oracle 라이선스 경계: 기본 파일에 Pack 종속 객체 0건(허용 6종 `DBA_HIST_*` 예외 화이트리스트) |
| T7 | opt-in 2파일이 배포/스크립트 어디에서도 참조되지 않음(= 기본 off), opt-in 파일에 라이선스 전제 문구 존재 |
| T8 | 기존 메트릭명 재사용 0건(중복 생성 금지) |
| T9 | `render-tier-intervals.py` 라운드트립 후에도 YAML 유효 + 신규 항목 유지 |

결과: **workshop PASS=43 / FAIL=0**, **production PASS=43 / FAIL=0**.
역검증(negative control): 격리 사본에 ① 재귀 depth 가드 제거 ② `KILL` 토큰 삽입 ③ 비허용 `DBA_HIST_ACTIVE_SESS_HISTORY` 사용을 주입했을 때 **정확히 3건 FAIL** 로 검출됨(테스트가 실제로 동작함을 확인).

parity: 두 클론의 신규 블록·opt-in 파일 **문자열 동일**(적용 스크립트가 같은 문자열을 삽입하도록 설계).

## 4. 남은 리스크 / 운영 반영 전 확인 필요

1. **전부 오프라인/정적 검증**이다. 실제 반환열·권한·실행 비용은 미검증.
2. SQL Server 권한: 신규 DMV 들은 `VIEW SERVER STATE`(2022 이상은 `VIEW SERVER PERFORMANCE STATE` 분리 영향) 전제. RDS 모니터링 계정에서 실제 조회 가능 여부 미확인.
3. `sys.database_files` 계열은 **접속 DB 한정** → 다중 DB 인스턴스에서는 DSN 기본 DB 만 보인다(기존 구현과 동일 제약).
4. Oracle 익스포터는 현재 `config.yaml`의 `rds_oracle: []`로 **실제 배포되어 있지 않다**(카탈로그 §2.3). 즉 Oracle 신규 context 는 타겟 등록 시점에 비로소 동작한다.
5. opt-in 2종은 켜는 순간 ① SQL Server AG DMV 권한, ② Oracle Diagnostics Pack **라이선스** 전제가 각각 성립해야 한다.
6. 기존 중복 4건(§1.2) 정리와 Agent 잡 수집은 후속 승인 대상.
