# DBOPS 최종 코드와 상용 비교 근거: 수집기 출처

> **최종 코드 기준**: PRODUCTION `04e1021be8583772ac37802c93c4c6b8ccb09aa5` / WORKSHOP `edca4dde36fba38ac3733f125a2b2a2ddc7a2772`. **문서 개정**: 2026-10-15 18:03 KST. `custom-metrics/COLLECTOR_SYNC_NOTES_ko.md`와 최종 SQL·수집기 입력·배포 참조를 대조했다. 정적 확인이며 실제 DB 실행·Exporter 수신·배포·부하/비용 실측 증거는 없다.

기준일: 2026-10-15. 공개 수집기 코드, 원문 README/매니페스트, 제품 공식 문서에서 직접 확인한 범위를 구분한다. 사람이 읽는 GitHub 링크와 실제로 열람한 주소가 다르면 양쪽을 표기한다.

## 범위 및 현재 상태

- **상용 비교군**: Datadog, New Relic, Grafana Cloud(Alloy) 3개
- **확인 강도**: 파일별 고정 SHA 재검증, 이동 브랜치 `main` 열람, README·설정 파일 열람, 공식 제품 문서는 별도 표기한다. 확인하지 않은 세부 수집 쿼리는 추정하지 않는다.

## 공통 주의사항

- **파일별 commit SHA는 "그 파일이 그 시점에 그 내용이었다"는 보장일 뿐, 저장소의 다른 파일들이 동일 release/tag로 함께 묶여 있었다는 보장이 아니다.** (예: Datadog MySQL 3파일도 서로 다른 SHA.)
- **README/매니페스트만 읽은 항목은 실행 코드 분석처럼 서술하지 않는다.** "확인방식" 열이 README/공식문서/매니페스트인 항목은 코드 레벨 실행 로직 추적이 아니라 벤더가 문서화한 설정값·목록 확인에 한정됨을 구분 표기.
- 확인방식 분류: **코드(SHA고정)** raw.githubusercontent.com 특정 commit SHA / **코드(브랜치추적)** branch=main·master 포인터(이후 HEAD 변경 시 내용 달라질 수 있음) / **README** 패키지 설명문서 / **공식문서** vendor docs·blog·customers 페이지(비코드) / **매니페스트** manifest.yml 등 설정파일.

---
## 0. 우리 DBOPS 최종 코드: 비교표의 로컬 근거

이 절은 상용 수집기의 검증 이력과 별도다. 실제 읽은 기준은 `AWS_AI_DBOPS_PRODUCTION` 저장소의 `04e1021be8583772ac37802c93c4c6b8ccb09aa5`, `AWS_AI_DBOPS_WORKSHOP`의 `edca4dde36fba38ac3733f125a2b2a2ddc7a2772`다. 코드 경로의 HEAD 대비 미커밋 차이가 없음을 확인하고 두 최종 커밋의 전 엔진 변경·동기화 노트를 읽었다. 저장소 URL을 확인 없이 만들어 붙이지 않는다.

| 실제 읽은 로컬 경로 | 확인한 구현 계약 | 배포/검증 경계 |
|---|---|---|
| `custom-metrics/COLLECTOR_SYNC_NOTES_ko.md` | 전 엔진 변경, 기본/opt-in/수동 경계와 오프라인 검사 범위 | Git 반영은 실제 배포·수집 성공이 아님 |
| `mysql/standard.yaml`, `mysql/sql-exporter/{standard,nonaws}.yaml`, `mysql-nonaws-custom-queries.yaml`, `scripts/convert-mysql-collectors.py` | Buffer Pool/full-scan 값별 매핑, digest label, nonaws 현재 wait/계측 연결 제외·숫자 메모리 | MySQL 원본은 공식 mysqld_exporter 직접 입력 아님. nonaws는 생성만 되고 기본 미연결 |
| `mysql/optional-session-diagnostics.sql` | 세션 wait/SQL·숫자 thread memory·GTID 증거 SELECT | 수동 전용, GTID 자동 비교/일치 판정 없음 |
| `postgresql/{realtime,standard,deep}.yaml` 최종 diff, `postgresql-nonaws-custom-queries.yaml`, `scripts/build-pg-queries.py` | 중복 DB/checkpointer 제거, legacy+tier 병합, 세션 전문 기본 수집 분리 | 기존 전체 PG SQL의 버전 호환 보증 아님 |
| `postgresql/ondemand-sql/*.sql`, `optional-pg16-io-fsync.yaml`, `optional-pgstattuple-bloat.yaml` | 수동 진단4개, PG16 fsync, 제한된 물리 bloat opt-in | optional 기본 빌드 제외. 확장/권한/스캔 비용 판단 별도 |
| `sqlserver/{realtime,standard,deep}.yaml`, `mssql-nonaws-custom-collectors.yaml` | 각각23/38/36 및 nonaws21 metric 정의. 값별 분리/query_ref, Version Store 누적 rate·base 분모, Job5분 gauge/XML bytes | tier는 배포 참조 있음, nonaws 기본 미연결. 실제 시계열 수·반환 성공 검증 아님 |
| `sqlserver/optional-{queryplan-xml,deadlock-xel}-ondemand.sql`, `optional-alwayson.yaml` | DB별 XML 수동 조회, 현재 XEL/victim-list, AG 숫자6개 | 수동 SQL 자동 실행/보존 없음. AG 기본 미연결 |
| `oracle/{realtime,standard,deep}.yaml`, `oracle/official/{realtime,standard,deep}.yaml` | 9/15/10 context, sup_sql_plan_steps 단계 수치, unused_indexes/datafile_autoextend | PRODUCTION 공식 tier 배포 연결. WORKSHOP central-sync 게시 경로, 초기 Oracle workload 확인 별도 |
| `oracle-nonaws-custom-metrics.yaml`, `oracle/official/nonaws.yaml` | 단일 metrics 목록, 동일10 context·SQL/라벨/값. 일반 파일 ASH 제외 | 둘 다 기본 미연결. community와 공식 주기 필드 혼용 금지 |
| `oracle/optional-diagnostics-pack.yaml` | ASH 최근5분 wait_class 집계, 세션 원본 미저장 | 기본 미연결. 라이선스·권한·이용 조건·배포 작업 별도 |
| `redis/redis-custom-metrics.lua`, `redis/standard.yaml` | 정확한 fail/fail?/handshake 토큰별 노드 count | 개별 노드/슬롯 매핑 아님. 명령 허용·노드 수·cluster 조건 존재 |
| PRODUCTION `deploy.sh`, WORKSHOP `deploy-all.sh`, 양쪽 `scripts/central-sync.sh` | 실제 ConfigMap 입력·collector 참조의 존재/부재 | 게시 경로와 실행 중 workload/수신 성공을 구분 |
| PRODUCTION `deploy.sh`의 `DDB_METRICS`, WORKSHOP `dynamodb/` 파일 목록 | full/exclusive는 복제 지표를 포함하지만 TTL `TimeToLiveDeletedItemCount`는 없음. PRODUCTION에는 `dynamodb/` 디렉터리 없음 | AWS 제공 지표와 현재 YACE 목록을 구분. Workshop의 rules/dashboard를 양쪽 공통 배포로 간주하지 않음 |
| `scripts/tests/test_collector_matrix_sync.py` | SQL exporter schema·MySQL 변환 일치·PG 병합·Oracle nonaws10 parity/Pack 분리 정적 검사 | 실제 DB SQL, exporter 바이너리, 배포·비용 측정 제외 |

`custom-metrics/` 아래 경로는 해당 접두사를 생략했다. 비교 문서가 “보유”라고 표시해도 정의·기본 연결·운영 수신 중 어느 단계인지를 함께 읽는다. Oracle 단계별 숫자와 SQL Server XML/XEL 수동 SQL 존재를 과거 문서처럼 미구현으로 쓰지 않고, 반대로 전문 이력·검색 UI 완료로 올리지 않는다.

## 1. Datadog: DataDog/integrations-core, DataDog/datadog-agent

| 영역 | 실제 읽은 파일 | 사람용 GitHub URL | 실제 fetch URL | commit | 확인방식 | 확인 내용 |
|---|---|---|---|---|---|---|
| MySQL | `statement_samples.py` | https://github.com/DataDog/integrations-core/blob/6ed7ad21f722d06bb98fdc67ee0430c829ea3ba4/mysql/datadog_checks/mysql/statement_samples.py | https://raw.githubusercontent.com/DataDog/integrations-core/6ed7ad21f722d06bb98fdc67ee0430c829ea3ba4/mysql/datadog_checks/mysql/statement_samples.py | `6ed7ad21f...ba4` | 코드(SHA고정) | 재EXPLAIN TTL 45초/샘플쿨다운240초, LIMIT 없음 |
| MySQL | `statements.py` | https://github.com/DataDog/integrations-core/blob/6ed7ad21f722d06bb98fdc67ee0430c829ea3ba4/mysql/datadog_checks/mysql/statements.py | https://raw.githubusercontent.com/DataDog/integrations-core/6ed7ad21f722d06bb98fdc67ee0430c829ea3ba4/mysql/datadog_checks/mysql/statements.py | `6ed7ad21f...ba4` | 코드(SHA고정) | 통계 수집주기 10초 기본 |
| MySQL | `config.py` | https://github.com/DataDog/integrations-core/blob/13fc336a6eccca8d4674e034de7fcfd6ed49430c/mysql/datadog_checks/mysql/config.py | https://raw.githubusercontent.com/DataDog/integrations-core/13fc336a6eccca8d4674e034de7fcfd6ed49430c/mysql/datadog_checks/mysql/config.py | `13fc336a6...30c` | 코드(SHA고정) | 주의:다른 SHA: 동일 release 미보장 |
| PostgreSQL | `statement_samples.py` | https://github.com/DataDog/integrations-core/blob/d8673729ea7f7604c526eebfd3c6d5dd3e45e617/postgres/datadog_checks/postgres/statement_samples.py | https://raw.githubusercontent.com/DataDog/integrations-core/d8673729ea7f7604c526eebfd3c6d5dd3e45e617/postgres/datadog_checks/postgres/statement_samples.py | `d8673729e...617` | 코드(SHA고정) | 재EXPLAIN TTL 60초, LIMIT0은 스키마프로브용 |
| PostgreSQL | `statements.py` | https://github.com/DataDog/integrations-core/blob/342217d48c87cf6328cb0264961905b9c48f712f/postgres/datadog_checks/postgres/statements.py | https://raw.githubusercontent.com/DataDog/integrations-core/342217d48c87cf6328cb0264961905b9c48f712f/postgres/datadog_checks/postgres/statements.py | `342217d48...12f` | 코드(SHA고정) | pg_stat_statements_max 경고는 초과시 발생 |
| PostgreSQL | `config.py` | https://github.com/DataDog/integrations-core/blob/a5c1ee55c79557379041a18c89457e321967aefa/postgres/datadog_checks/postgres/config.py | https://raw.githubusercontent.com/DataDog/integrations-core/a5c1ee55c79557379041a18c89457e321967aefa/postgres/datadog_checks/postgres/config.py | `a5c1ee55c...efa` | 코드(SHA고정) | 주의:PG군 내에서도 3개 SHA 혼재 |
| 공통 | `utils.py(RateLimitingTTLCache)` | https://github.com/DataDog/integrations-core/blob/4ab40ca447b4fe4ca941d7191c394406ab76abe8/datadog_checks_base/datadog_checks/base/utils/db/utils.py | https://raw.githubusercontent.com/DataDog/integrations-core/4ab40ca447b4fe4ca941d7191c394406ab76abe8/datadog_checks_base/datadog_checks/base/utils/db/utils.py | `4ab40ca44...be8` | 코드(SHA고정) | MySQL/PG 공통 쿨다운 캐시 구현 |
| SQL Server | `sqlserver.py/deadlocks.py/schemas.py/metrics.py/statements.py/activity.py/data_observability.py/agent_history.py(8파일)` | https://github.com/DataDog/integrations-core/tree/1ad7165b5d702e3f5fa725eef2b04ff81a5777ab/sqlserver/datadog_checks/sqlserver | https://raw.githubusercontent.com/DataDog/integrations-core/1ad7165b5d702e3f5fa725eef2b04ff81a5777ab/sqlserver/datadog_checks/sqlserver/deadlocks.py (대표 파일) | `1ad7165b5...7ab(2026-08-28)` | 코드(SHA고정) | deadlocks.py 재fetch, deadlock XDR파싱 로직 확인(8파일중 실바이트 재확인은 1개) |
| Redis/Valkey | `redisdb.py, constants.py` | https://github.com/DataDog/integrations-core/tree/6da6b3c100ead2bcae4aa7f8d6638d79c64ff4e0/redisdb/datadog_checks/redisdb | https://raw.githubusercontent.com/DataDog/integrations-core/6da6b3c100ead2bcae4aa7f8d6638d79c64ff4e0/redisdb/datadog_checks/redisdb/redisdb.py | `6da6b3c10...4e0(2026-08-12)` | 코드(SHA고정) | SLOWLOG는 메트릭으로만 환산, 전문 버림 |
| Oracle | `oracle.go` | https://github.com/DataDog/datadog-agent/blob/7a9e278b10ebc18e1f0becb8a5f5ce9aa8c54d47/pkg/collector/corechecks/oracle/oracle.go | https://raw.githubusercontent.com/DataDog/datadog-agent/7a9e278b10ebc18e1f0becb8a5f5ce9aa8c54d47/pkg/collector/corechecks/oracle/oracle.go | `7a9e278b1...d47(2026-10-12)` | 코드(SHA고정) | Oracle 체크 메인 구조 |
| Oracle | `activity.go` | https://github.com/DataDog/datadog-agent/blob/a8964160eaf5ebcb4091bfdb95ebfa25ddf3f70f/pkg/collector/corechecks/oracle/activity.go | https://raw.githubusercontent.com/DataDog/datadog-agent/a8964160eaf5ebcb4091bfdb95ebfa25ddf3f70f/pkg/collector/corechecks/oracle/activity.go | `a8964160e...70f(2026-06-08)` | 코드(SHA고정) | ASH는 opt-in, 기본 v$session(56/145/165행): oracle.go와 SHA/날짜 다름 |

검증 한계: Oracle sysmetrics.go/locks.go 등 동일 디렉터리의 모든 파일을 개별 SHA로 검증한 것은 아니다. 엔진별 확인한 cache 기본값은 해당 모니터링 문서에 기재했고 전체 실패·재시도 경로를 전수 검증한 것은 아니다. 라이브 부하 실측 없음.


---
## 2. New Relic: nri-postgresql, nri-mysql, nri-mssql

### 2.1 PostgreSQL (nri-postgresql): 코드 직접 확인
| 실제 읽은 파일 | 사람용 GitHub URL | 실제 fetch URL | commit | 확인방식 | 확인 내용 |
|---|---|---|---|---|---|
| `queries.go` | https://github.com/newrelic/nri-postgresql/blob/9e48f8e481a5586b5c87b30cc39c351e41c400ad/src/query-performance-monitoring/queries/queries.go | https://raw.githubusercontent.com/newrelic/nri-postgresql/9e48f8e481a5586b5c87b30cc39c351e41c400ad/src/query-performance-monitoring/queries/queries.go | `9e48f8e48...4ad(2026-09-22)` | 코드(SHA고정, MD5재확인) | 17930바이트, MD5 9d110976bc83a13d00d0e5f1c47e89fe 일치 재확인 |
| `execution_plan_metrics.go` | https://github.com/newrelic/nri-postgresql/blob/9e48f8e481a5586b5c87b30cc39c351e41c400ad/src/query-performance-monitoring/performance-metrics/execution_plan_metrics.go | https://raw.githubusercontent.com/newrelic/nri-postgresql/9e48f8e481a5586b5c87b30cc39c351e41c400ad/src/query-performance-monitoring/performance-metrics/execution_plan_metrics.go | `9e48f8e48...4ad` | 코드(SHA고정, MD5재확인) | 4858바이트, EXPLAIN(FORMAT JSON) 쿼리당 1회 실행 확인 |
| `individual_query_metrics.go` | https://github.com/newrelic/nri-postgresql/blob/9e48f8e481a5586b5c87b30cc39c351e41c400ad/src/query-performance-monitoring/performance-metrics/individual_query_metrics.go | https://raw.githubusercontent.com/newrelic/nri-postgresql/9e48f8e481a5586b5c87b30cc39c351e41c400ad/src/query-performance-monitoring/performance-metrics/individual_query_metrics.go | `9e48f8e48...4ad` | 코드(SHA고정, MD5재확인) | 7290바이트 |
| `constants.go` | https://github.com/newrelic/nri-postgresql/blob/9e48f8e481a5586b5c87b30cc39c351e41c400ad/src/query-performance-monitoring/common-utils/constants.go | https://raw.githubusercontent.com/newrelic/nri-postgresql/9e48f8e481a5586b5c87b30cc39c351e41c400ad/src/query-performance-monitoring/common-utils/constants.go | `9e48f8e48...4ad` | 코드(SHA고정, MD5재확인) | 1022바이트, MaxIndividualQueryCountThreshold=10 등 상수 |
| `argument_list.go` | https://github.com/newrelic/nri-postgresql/blob/9e48f8e481a5586b5c87b30cc39c351e41c400ad/src/args/argument_list.go | https://raw.githubusercontent.com/newrelic/nri-postgresql/9e48f8e481a5586b5c87b30cc39c351e41c400ad/src/args/argument_list.go | `9e48f8e48...4ad` | 코드(SHA고정, MD5재확인) | 4729바이트, EnableQueryMonitoring 기본값 false |
| `query_performance_main.go (상위 호출부)` | https://github.com/newrelic/nri-postgresql/blob/9e48f8e481a5586b5c87b30cc39c351e41c400ad/src/query-performance-monitoring/query_performance_main.go | https://raw.githubusercontent.com/newrelic/nri-postgresql/9e48f8e481a5586b5c87b30cc39c351e41c400ad/src/query-performance-monitoring/query_performance_main.go | `9e48f8e481a5586b5c87b30cc39c351e41c400ad` | 코드(SHA고정, raw 본문 재열람) | cp.IsRds 분기 호출부 |
| `slow_query_metrics.go (상위 호출부)` | https://github.com/newrelic/nri-postgresql/blob/9e48f8e481a5586b5c87b30cc39c351e41c400ad/src/query-performance-monitoring/performance-metrics/slow_query_metrics.go | https://raw.githubusercontent.com/newrelic/nri-postgresql/9e48f8e481a5586b5c87b30cc39c351e41c400ad/src/query-performance-monitoring/performance-metrics/slow_query_metrics.go | `9e48f8e481a5586b5c87b30cc39c351e41c400ad` | 코드(SHA고정, raw 본문 재열람) | RDS 경로 slow-query 목록 정규화/매칭 로직 인용 |

PG 상위 호출부 2개도 같은 고정 SHA의 raw 본문을 재열람했다. `cp.IsRds` 분기와 RDS 경로의 정규화된 쿼리 텍스트 매칭을 확인했으며, 운영 실행·수신을 검증한 것은 아니다.

PG 비RDS 경로는 `pg_stat_monitor` 적격성을 검사하고, 조건을 충족하지 않으면 해당 함수가 nil을 반환한다. 확장 미설치 시 RDS 경로로 자동 전환된다고 가정하지 않는다.

### 2.2 MySQL (nri-mysql): 코드 직접 확인
| 실제 읽은 파일 | 사람용 GitHub URL | 실제 fetch URL | commit | 확인방식 | 확인 내용 |
|---|---|---|---|---|---|
| `src/args/argument_list.go` | https://github.com/newrelic/nri-mysql/blob/a951b6e4af848b39aa7ce5514e58c437b0c1b54a/src/args/argument_list.go | https://raw.githubusercontent.com/newrelic/nri-mysql/a951b6e4af848b39aa7ce5514e58c437b0c1b54a/src/args/argument_list.go | `a951b6e4a...54a` | 코드(SHA고정) | EnableQueryMonitoring 기본 false(opt-in) |
| `constants/constants.go` | https://github.com/newrelic/nri-mysql/blob/f356e5168795477a3dff970ba366cd38d7ebb080/src/query-performance-monitoring/constants/constants.go | https://raw.githubusercontent.com/newrelic/nri-mysql/f356e5168795477a3dff970ba366cd38d7ebb080/src/query-performance-monitoring/constants/constants.go | `f356e5168...080` | 코드(SHA고정) | 주의:argument_list.go와 SHA 다름: 느린쿼리주기30초/상한20·30·10/타임아웃5초·10초(EXPLAIN전용) 등 상수 |
| `utils/queries.go` | https://github.com/newrelic/nri-mysql/blob/f356e5168795477a3dff970ba366cd38d7ebb080/src/query-performance-monitoring/utils/queries.go | https://raw.githubusercontent.com/newrelic/nri-mysql/f356e5168795477a3dff970ba366cd38d7ebb080/src/query-performance-monitoring/utils/queries.go | `f356e5168...080` | 코드(SHA고정) | LIMIT ? 바인딩 7곳, 상수와 1:1 매핑은 호출부 전체추적 못해 미확인 |
| `performance-metrics-collectors/query_execution_plan.go` | https://github.com/newrelic/nri-mysql/blob/f356e5168795477a3dff970ba366cd38d7ebb080/src/query-performance-monitoring/performance-metrics-collectors/query_execution_plan.go | https://raw.githubusercontent.com/newrelic/nri-mysql/f356e5168795477a3dff970ba366cd38d7ebb080/src/query-performance-monitoring/performance-metrics-collectors/query_execution_plan.go | `f356e5168...080` | 코드(SHA고정) | EXPLAIN대상 SELECT/WITH만, 플레이스홀더(?) 쿼리 스킵 로직 확인(71-77행) |

검증한계: 재EXPLAIN 쿨다운/실패재시도 억제/샘플쿼터 전용 캐시 로직은 이 4개 파일 범위에서 찾지 못함(완전부재 단정 아님, 조사범위 한정 명시).

### 2.3 SQL Server (nri-mssql): SHA 고정 tarball에서 Go 코드 직접 열람

조회 커밋 `e6800d1fb0a91d0f05a4f72e3e61bdb050de29df`(2026-09-29). 실제 취득·열람은 저장소 전체 고정-SHA [[tarball]](https://codeload.github.com/newrelic/nri-mssql/tar.gz/e6800d1fb0a91d0f05a4f72e3e61bdb050de29df) 압축 해제 방식이며, 아래 개별 파일의 `raw.githubusercontent.com` URL을 별도로 fetch했다고 말하지 않는다. 사람용 파일 링크는 같은 고정 SHA를 가리킨다.

| 분석 파일 | 사람용 고정 GitHub 링크 | 실제 취득 URL | 확인 내용 |
|---|---|---|---|
| `src/queryanalysis/config/query_config.go` | https://github.com/newrelic/nri-mssql/blob/e6800d1fb0a91d0f05a4f72e3e61bdb050de29df/src/queryanalysis/config/query_config.go | https://codeload.github.com/newrelic/nri-mssql/tar.gz/e6800d1fb0a91d0f05a4f72e3e61bdb050de29df | sys.dm_exec_query_plan으로 캐시 XML 읽기, slow query TOP 5000, wait/블로킹 경로, 개별 상한 10·그룹 상한 30 |
| `src/queryanalysis/models/query_execution_plan.go` | https://github.com/newrelic/nri-mssql/blob/e6800d1fb0a91d0f05a4f72e3e61bdb050de29df/src/queryanalysis/models/query_execution_plan.go | https://codeload.github.com/newrelic/nri-mssql/tar.gz/e6800d1fb0a91d0f05a4f72e3e61bdb050de29df | XML RelOp 노드·cost·spill 등의 필드 모델 |
| `src/args/argument_list.go` | https://github.com/newrelic/nri-mssql/blob/e6800d1fb0a91d0f05a4f72e3e61bdb050de29df/src/args/argument_list.go | https://codeload.github.com/newrelic/nri-mssql/tar.gz/e6800d1fb0a91d0f05a4f72e3e61bdb050de29df | EnableQueryMonitoring=false, 응답시간 1ms/count 20/fetch 15초 기본값 |
| `src/queryanalysis/validation/permissions.go` | https://github.com/newrelic/nri-mssql/blob/e6800d1fb0a91d0f05a4f72e3e61bdb050de29df/src/queryanalysis/validation/permissions.go | https://codeload.github.com/newrelic/nri-mssql/tar.gz/e6800d1fb0a91d0f05a4f72e3e61bdb050de29df | sysadmin 또는 VIEW SERVER STATE 권한 검사 |

EXPLAIN을 SQL에 붙여 다시 실행하는 MySQL/PG 경로와 다르다. Query Store가 켜지면 그 wait 통계를 쓰고, historical 정보를 끄면 `sys.dm_exec_requests` 직접 폴링 경로가 있다. 일부 쿼리는 TOP 1000·5000 등 제한을 쓰지만 반환 제한을 DB 전체 작업량 상한으로 간주하지 않는다. SaaS UI/보존 정책과 수집기 기능의 동등성은 별도 확인이 필요하다.

### 2.4 공개 사례(Named case, 규모 주장 아님: 사실 존재만 인용)
| 사례 | URL | 확인방식 | 비고 |
|---|---|---|---|
| bigbasket | https://newrelic.com/customers/bigbasket | 공식문서 | 일반 APM(느린 API/트랜잭션)으로 DB쿼리 식별: DPM 기능명 언급 없음 |
| Turo | https://newrelic.com/customers/turo | 공식문서 | 분산추적(Distributed Tracing)이 DB 이슈 locate: DPM 기능명 언급 없음 |
| WinZO | https://newrelic.com/customers/winzo | 공식문서 | 사례 본문에 DB·쿼리 사용 언급 없음. 전역 메뉴의 제품 링크는 사례 근거가 아님 |


---
## 3. Grafana Cloud Database Observability (Grafana Alloy)

공개 수집기: `grafana/alloy/internal/component/database_observability`. 아래 6개 파일만 고정 커밋 본문과 조사 시점 `main` 본문을 바이트로 대조해 일치했다. 나머지는 `main`을 열람했으나 파일별 고정 검증은 하지 않았다. 공식 문서의 GA 설명은 MySQL/PostgreSQL이고, SQL Server 소스 존재를 제품 GA로 환산하지 않는다.

| 엔진·파일 | 사람용 GitHub | 실제 열람 URL | 검증 수준 |
|---|---|---|---|
| C1 | https://github.com/grafana/alloy/tree/main/internal/component/database_observability | https://api.github.com/repos/grafana/alloy/contents/internal/component/database_observability | 디렉터리 API 목록 조회, 파일별 버전 검증과 구분 |
| C2 | https://github.com/grafana/alloy/blob/12fce7def9b4e1b448965c9668ec6b4b772f8f45/internal/component/database_observability/mysql/collector/query_samples.go | https://raw.githubusercontent.com/grafana/alloy/main/internal/component/database_observability/mysql/collector/query_samples.go<br>재검증: https://raw.githubusercontent.com/grafana/alloy/12fce7def9b4e1b448965c9668ec6b4b772f8f45/internal/component/database_observability/mysql/collector/query_samples.go | 고정 SHA 12fce7def9b4e1b448965c9668ec6b4b772f8f45 재열람, 이전 main 본문과 MD5 일치 |
| C3 | https://github.com/grafana/alloy/blob/12fce7def9b4e1b448965c9668ec6b4b772f8f45/internal/component/database_observability/mysql/collector/locks.go | https://raw.githubusercontent.com/grafana/alloy/main/internal/component/database_observability/mysql/collector/locks.go<br>재검증: https://raw.githubusercontent.com/grafana/alloy/12fce7def9b4e1b448965c9668ec6b4b772f8f45/internal/component/database_observability/mysql/collector/locks.go | 고정 SHA 12fce7def9b4e1b448965c9668ec6b4b772f8f45 재열람, 이전 main 본문과 MD5 일치 |
| C4 | https://github.com/grafana/alloy/blob/12fce7def9b4e1b448965c9668ec6b4b772f8f45/internal/component/database_observability/mysql/collector/explain_plans.go | https://raw.githubusercontent.com/grafana/alloy/main/internal/component/database_observability/mysql/collector/explain_plans.go<br>재검증: https://raw.githubusercontent.com/grafana/alloy/12fce7def9b4e1b448965c9668ec6b4b772f8f45/internal/component/database_observability/mysql/collector/explain_plans.go | 고정 SHA 12fce7def9b4e1b448965c9668ec6b4b772f8f45 재열람, 이전 main 본문과 MD5 일치 |
| C5 | https://github.com/grafana/alloy/blob/main/internal/component/database_observability/mysql/collector/setup_consumers.go | https://raw.githubusercontent.com/grafana/alloy/main/internal/component/database_observability/mysql/collector/setup_consumers.go | 이동 브랜치 main 조회; 파일별 고정 대조 미실시 |
| C6 | https://github.com/grafana/alloy/blob/12fce7def9b4e1b448965c9668ec6b4b772f8f45/internal/component/database_observability/postgres/collector/query_samples.go | https://raw.githubusercontent.com/grafana/alloy/main/internal/component/database_observability/postgres/collector/query_samples.go<br>재검증: https://raw.githubusercontent.com/grafana/alloy/12fce7def9b4e1b448965c9668ec6b4b772f8f45/internal/component/database_observability/postgres/collector/query_samples.go | 고정 SHA 12fce7def9b4e1b448965c9668ec6b4b772f8f45 재열람, 이전 main 본문과 MD5 일치 |
| C7 | https://github.com/grafana/alloy/blob/12fce7def9b4e1b448965c9668ec6b4b772f8f45/internal/component/database_observability/postgres/collector/explain_plans.go | https://raw.githubusercontent.com/grafana/alloy/main/internal/component/database_observability/postgres/collector/explain_plans.go<br>재검증: https://raw.githubusercontent.com/grafana/alloy/12fce7def9b4e1b448965c9668ec6b4b772f8f45/internal/component/database_observability/postgres/collector/explain_plans.go | 고정 SHA 12fce7def9b4e1b448965c9668ec6b4b772f8f45 재열람, 이전 main 본문과 MD5 일치 |
| C8 | https://github.com/grafana/alloy/blob/main/internal/component/database_observability/postgres/collector/logs.go | https://raw.githubusercontent.com/grafana/alloy/main/internal/component/database_observability/postgres/collector/logs.go | 이동 브랜치 main 조회; 파일별 고정 대조 미실시 |
| C9 | https://github.com/grafana/alloy/blob/main/internal/component/database_observability/sql_server/collector/query_samples.go | https://raw.githubusercontent.com/grafana/alloy/main/internal/component/database_observability/sql_server/collector/query_samples.go | 이동 브랜치 main 조회; 파일별 고정 대조 미실시 |
| C10 | https://github.com/grafana/alloy/blob/main/internal/component/database_observability/sql_server/collector/query_store.go | https://raw.githubusercontent.com/grafana/alloy/main/internal/component/database_observability/sql_server/collector/query_store.go | 이동 브랜치 main 조회; 파일별 고정 대조 미실시 |
| C11 | https://github.com/grafana/alloy/blob/main/internal/component/database_observability/sql_server/collector/query_metrics.go | https://raw.githubusercontent.com/grafana/alloy/main/internal/component/database_observability/sql_server/collector/query_metrics.go | 이동 브랜치 main 조회; 파일별 고정 대조 미실시 |
| C12 | https://github.com/grafana/alloy/blob/12fce7def9b4e1b448965c9668ec6b4b772f8f45/internal/component/database_observability/sql_server/collector/query_timeout.go | https://raw.githubusercontent.com/grafana/alloy/main/internal/component/database_observability/sql_server/collector/query_timeout.go<br>재검증: https://raw.githubusercontent.com/grafana/alloy/12fce7def9b4e1b448965c9668ec6b4b772f8f45/internal/component/database_observability/sql_server/collector/query_timeout.go | 고정 SHA 12fce7def9b4e1b448965c9668ec6b4b772f8f45 재열람, 이전 main 본문과 MD5 일치 |
| C13 | https://github.com/grafana/alloy/blob/main/internal/component/database_observability/sql_server/collector/explain_plans.go | https://raw.githubusercontent.com/grafana/alloy/main/internal/component/database_observability/sql_server/collector/explain_plans.go | 이동 브랜치 main 조회; 파일별 고정 대조 미실시 |
| C14 | https://github.com/grafana/alloy/blob/main/go.mod | https://raw.githubusercontent.com/grafana/alloy/main/go.mod | 이동 브랜치 main 조회; 파일별 고정 대조 미실시 |

이 표의 C1 디렉터리에는 MySQL/PG/SQL Server 이외 DBO 전용 디렉터리가 없었다. 이는 Grafana Cloud 전체에서 다른 엔진을 모니터링할 수 없다는 뜻이 아니다. [[공식 지원 범위]](https://grafana.com/docs/grafana-cloud/monitor-applications/database-observability/introduction/) · [[플랫폼 고객사례]](https://grafana.com/blog/2025/03/07/how-latam-airlines-uses-grafana-cloud-for-real-time-observability-that-improves-customers-experiences/). LATAM Airlines 사례는 DBO 사용 사례로 확인되지 않았다.


## 4. 검증 수준을 읽는 방법

파일별 SHA 고정은 동일 배포 release나 실운영 활성화의 증거가 아니다. 이동 브랜치 열람은 고정 SHA 재검증과 구분한다. 수집기 소스 분석은 SaaS UI·보존·가격·실측 성능 분석과 다르며 전체 수집기를 전수 검토한 것도 아니다. 기능 판단은 `db-monitoring-platform-comparison_ko.md`를 따른다.
