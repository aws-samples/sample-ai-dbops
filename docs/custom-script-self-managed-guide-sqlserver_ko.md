# SQL Server 자체관리 환경: 최종 수집기와 온디맨드 진단 가이드

> **최종 코드 기준**: PRODUCTION `04e1021be8583772ac37802c93c4c6b8ccb09aa5` / WORKSHOP `edca4dde36fba38ac3733f125a2b2a2ddc7a2772`. **문서 개정**: 2026-10-15 17:57 KST. `custom-metrics/COLLECTOR_SYNC_NOTES_ko.md`와 최종 SQL·수집기 입력·배포 참조를 대조했다. 정적 확인이며 실제 DB 실행·Exporter 수신·배포·부하/비용 실측 증거는 없다.

대상은 EC2 자체설치·온프레미스·타 클라우드의 SQL Server다. RDS SQL Server용 Database Insights/PI를 이 환경에 그대로 적용하지 않는다. EC2 호스트 CloudWatch Agent나 별도 로그 수집은 구성할 수 있으므로 “CloudWatch 자체가 없다”로 확대하지 않는다.

## 1. 먼저 선택할 구성과 현재 연결 상태

**기본은 기존 SQL Server 3-tier의 제한된 숫자 집계를 유지하고, 필요한 nonaws 쿼리만 검토해 명시적으로 연결한다.** 자체관리라는 이유만으로 모든 옵션을 기본 활성화하지 않는다.

| 파일 / 경로 | 최종 코드에 있는 것 | 기본 배포 연결 | 추가 판단 |
|---|---|---|---|
| `custom-metrics/sqlserver/{realtime,standard,deep}.yaml` | 각각 23/38/36개 metric 정의. `queries` SQL을 `query_ref`로 공유하고 값 컬럼별 단일 metric으로 분리 | sql_exporter sidecar의 tier collector 입력. 등급별 포함 범위 확인 | 기본 min_interval 10s/60s/3600s, 런타임 렌더링 설정 확인 |
| `custom-metrics/mssql-nonaws-custom-collectors.yaml` | 단일 `mssql_nonaws_custom` collector, 21개 metric 정의 | 기본 tier 배포 미연결 | 별도 `collector_files`와 target collector 선택 필요. 이 파일에는 `min_interval`이 없어 주기를 운영 설정에서 결정 |
| `custom-metrics/sqlserver/optional-alwayson.yaml` | AG 큐·건강 상태 등 6개 숫자 metric | 기본 미연결, opt-in | 실제 AG 구성·버전별 DMV 권한 검증 후 선택 |
| `optional-queryplan-xml-ondemand.sql`, `optional-deadlock-xel-ondemand.sql` | 사람이 실행하는 진단 SQL | 자동 실행·수집·보존 경로 없음 | 대상 DB/파일·권한·비용·민감정보 확인 |

metric 정의 개수는 실제 시계열 개수가 아니다. query_hash, DB, 파일, Job 등 라벨 값에 따라 시계열 수가 늘고 권한·환경에 따라 결과가 없을 수 있다. awaragi 기본 exporter는 임의 SQL collector를 읽지 않으므로 위 YAML은 burningalchemist/sql_exporter용이다.

## 2. SQL Agent 실패: 신규 구현 과제가 아니라 5분 창 gauge

`mssql_agent_job_failures`는 `msdb.dbo.sysjobhistory`와 `sysjobs`에서 `run_status=0`인 **최근 5분 실패 건수**를 조회한다. 마지막 수집 이후의 증분 이력 수집기가 아니며 원문 message 저장도 하지 않는다.

- 라벨은 `job_name`, `step_id`, `step_name`이다. 잡 결과 요약 `step_id="0"`와 실패한 개별 step을 합산하면 같은 실패를 중복 계산할 수 있다. 잡 실패 경보는 요약 행만 사용한다.
- 값은 이동 창 gauge다. `rate()`를 적용하거나 여러 scrape의 값을 더해 총 실패 수로 삼지 않는다. 수집 간격이 5분보다 길면 중간 실패를 놓칠 수 있다.
- `msdb` 조회 권한과 SQL Agent 존재를 확인한다. SQLAgentReaderRole 또는 최소한의 SELECT 범위를 운영자가 검토한다. Job 실패가 없는 결과와 권한 오류를 구분한다.
- nonaws collector는 기본 미연결이다. 기본 tier만 배포한 환경에서 이 메트릭이 자동 수집된다고 하지 않는다. 전용 잡 이력 검색 UI와 증분 저장은 남은 범위다.

## 3. 데드락 상세: 제공된 XEL 수동 조회를 사용

`custom-metrics/sqlserver/optional-deadlock-xel-ondemand.sql`은 실행 중인 `system_health`의 **현재 event_file 1개**를 찾아 `xml_deadlock_report`를 읽는다. `system_health*.xel` 와일드카드로 모든 롤오버 파일을 주기 파싱하는 수집 방식이 아니다.

피해자는 XML의 `victim-list`와 process ID를 조인해 판단한다. 그 밖의 참여자는 `survivor`이며 “승자”로 단정하지 않는다. 출력에는 사건 시각, 세션, 리소스, input buffer 등이 있지만 마지막 SELECT는 전체 deadlock XML을 반환하지 않는다. 전체 그래프 보존·마스킹·검색이 필요하면 별도 설계가 필요하다.

기본 시각 필터는 최근 1일이지만 현재 파일에 없는 과거 사건은 나오지 않는다. 시간 조건이 파일 읽기 비용을 제거하지도 않는다. XEL 접근, system_health 활성 상태, VIEW SERVER STATE 또는 해당 버전의 권한을 확인하고 수동 실행한다. 자동 이벤트 트리거·외부 저장 경로는 이번 코드에 없다.

## 4. 실행계획: XML 크기와 원문을 구분

- 기본 deep tier의 `sqlserver_deep_query_store_top_cpu`와 `sqlserver_deep_plan_regressions`는 Query Store 수치 집계다.
- nonaws의 `mssql_query_store_plan_xml_bytes`는 CPU 합계 기준 상위 20개 **플랜**의 `DATALENGTH(query_plan)`만 반환한다. `query_id`·`plan_id` 라벨이며 XML 원문 저장 기능이 아니다.
- 원문은 `custom-metrics/sqlserver/optional-queryplan-xml-ondemand.sql`에서 대상 DB별로 수동 조회한다. 기본 `@top_n=20`, `SUM(count_executions * avg_cpu_time)` 순위이며 SQL에 최근 1시간 조건은 없다. Query Store에 보유된 통계 범위를 사용한다.
- Query Store는 DB 범위 객체다. 한 연결로 전 DB를 수집한다고 가정하지 않는다. Query Store 활성화·조회 권한을 확인한다. 스크립트는 설정을 켜지 않는다.
- 변경 감지·정규화·주기적 원문 보존·플랜 비교 UI는 구현 완료가 아니다. Prometheus label에 XML을 넣지 않는다.

## 5. Always On은 자체관리에서도 opt-in

`optional-alwayson.yaml`은 send/redo 큐, replica database 수, unhealthy/suspended 수, 마지막 commit age를 정의한다. 자체관리에서는 권한을 설계할 수 있지만 모니터링 계정에 권한이 자동으로 생기지는 않는다. AG 사용 여부와 필요한 서버 권한, 실제 반환 행을 검증한 뒤 별도로 연결한다. 마지막 commit age는 유휴 DB에서도 커질 수 있어 전송 지연과 동일시하지 않는다. RDS Multi-AZ 권한 미확인도 그대로 남는다.

## 6. AAS와 누적 카운터의 해석

기존 realtime의 `sqlserver_rt_active_sessions_by_wait_session_count`와 nonaws의 `mssql_active_sessions_by_wait_type`에 활성 요청 스냅샷 SQL이 있다. 따라서 “DB Load를 보려면 세션 SQL/XML을 realtime label로 새로 수집해야 한다”는 설명은 틀리다. 관측값의 시간평균은 샘플 기반 근사이며 PI AAS와 동일하지 않다. 현재 SQL Server 쿼리는 `session_id>50` 필터이고 계측 연결을 명시적으로 제외하지 않으므로 자기 관측 영향도 검토한다.

| 값 | 올바른 해석 |
|---|---|
| `sqlserver_rt_version_store_kb_cntr_value{counter_name=...}` | 이름에 KB/s가 있어도 노출값은 누적 counter. `rate(...[5m])` 등으로 KB/s를 계산 |
| `sqlserver_rt_update_conflict_ratio_ratio` | `Update conflict ratio / Update conflict ratio base`. Snapshot Transactions를 분모로 쓰지 않음. base=0이면 결과 행 없음 |
| `sqlserver_rt_buffer_cache_hit_ratio_hit_ratio` | 대응하는 `Buffer cache hit ratio base`로 나눈 비율. base=0의 결측을 정상 100%로 채우지 않음 |
| nonaws `mssql_pi_counter_value` | 여러 성격의 원시 perf counter를 하나의 gauge로 노출. 행별 의미·단위·누적 여부를 확인해야 하며 전체에 일괄 rate 적용 금지 |

남은 주의점: nonaws의 `instance_name NOT IN ('_Total','')` 필터는 빈 instance의 카운터를 제외한다. 파일에 counter 이름이 나열됐다고 모두 실제 반환된다고 보증할 수 없다. `mssql_cpu_pressure`의 `context_switches_per_sec` 라벨도 SQL은 누적 `context_switches_count` 합계다. 이런 원시 값과 이름을 초당 지표로 오독하지 않는다. nonaws Top SQL의 sql_handle hash는 statement/plan별 행을 모두 구별한다고 보장하지 않아 라벨 충돌도 실DB에서 확인해야 한다.

## 7. 적용 전 확인과 남은 검증

VIEW SERVER/DATABASE STATE 또는 버전별 PERFORMANCE STATE 계열 권한, Query Store DB 범위, msdb·XEL 접근을 최소권한으로 확인한다. 템플릿의 접속 DB, 선택 collector, min_interval, scrape error와 `/metrics` 실제 값을 대조한다. 기본 tier와 nonaws의 중복 DMV 조회는 필요한 항목만 남겨 줄인다.

이번 변경은 문서 현행화다. 권한 부여, 배포 설정 수정, SQL 실행, 사건 보존 파이프라인 구축은 수행하지 않았다. 상세 카운터·상용 비교는 `engine-monitoring-3tier-narrative-sqlserver_ko.md`와 `db-monitoring-platform-comparison_ko.md`를 따른다.
