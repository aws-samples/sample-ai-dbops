# Self-managed 커스텀 메트릭 적용 가이드 / Non-AWS custom metrics

**소스 기준: PRODUCTION `04e1021` / WORKSHOP `edca4dd`.** 아래 내용은 코드 정적 대조이며 DB·Exporter 실행, 배포, 부하·비용 측정 완료를 뜻하지 않는다.

## 무엇을 제공하는가 / Semantics

EC2 자체 설치·온프레미스·타 클라우드에서 DB 내부 세션 스냅샷과 누적 통계를 보완한다. **순간 활성 세션 수는 PI/Database Insights의 시간평균 AAS와 동일하지 않다.** Top SQL은 누적값·조회 윈도우·대상 DB가 다를 수 있으므로 기능 비교와 실제 경로 선택을 구분한다. Exporter로 의미·단위·차원이 동등한 값이 있으면 우선 사용하고 CloudWatch 고유 지표는 유지한다.

These files supplement self-managed monitoring. Snapshot session counts and cumulative SQL statistics are not equivalent to PI AAS. File availability does not imply activation or successful collection.

EC2 PostgreSQL의 Database Insights 연동 가능 여부는 대상 버전·리전·Agent 설정을 별도로 확인한다. 이 README는 서비스 전체 지원 범위나 AAS 대체를 보증하지 않는다. RDS/Aurora에서도 모든 커스텀이 불필요하다고 일괄 판단하지 말고 실제 지표의 범위·단위를 대조한다.

## 실제 파일과 기본 배선 / Files and activation

| 엔진 | 올바른 입력 | 기본 배포 포함 여부 |
|---|---|---|
| MySQL | 원본 `mysql-nonaws-custom-queries.yaml` → `mysql/sql-exporter/nonaws.yaml`, collector `mysql_nonaws` | **수동 opt-in**. 공식 mysqld_exporter는 원본을 읽지 않는다. 변환기는 nonaws도 생성하지만 배포/중앙 게시가 읽는 것은 realtime/standard/deep뿐 |
| PostgreSQL | `postgresql-nonaws-custom-queries.yaml` + `postgresql-custom-queries.yaml` + 선택 tier를 `scripts/build-pg-queries.py`로 단일 YAML에 병합 | **legacy 두 파일은 모든 grade에 포함**. 파일명 nonaws만 보고 기본 off라고 판단하지 않는다. `none`도 legacy 17쿼리를 포함 |
| SQL Server | `mssql-nonaws-custom-collectors.yaml`, collector `mssql_nonaws_custom` | **수동 opt-in**. sql_exporter 주 설정의 `collector_files`와 `target.collectors` 양쪽에 연결해야 함 |
| Oracle community | `oracle-nonaws-custom-metrics.yaml`, 단일 `metrics` 목록 | **수동 opt-in**. community의 `--custom.metrics`에 이 YAML을 연결 |
| Oracle 공식 | `oracle/official/nonaws.yaml`, 단일 `metrics` 목록 | **수동 opt-in**. 공식 Exporter의 `metrics.custom` 목록에 연결. community와 중복 활성화하지 않음 |

Redis/Valkey는 SQL nonaws 파일이 아니라 `redis/redis-custom-metrics.lua`를 사용한다. OS 지표는 Linux [node_exporter](https://github.com/prometheus/node_exporter) 또는 Windows [windows_exporter](https://github.com/prometheus-community/windows_exporter)로 보완한다. 근거 없는 Exporter 95% 커버리지 수치는 사용하지 않는다.

## 엔진별 조건과 남은 한계

### MySQL

- Performance Schema 계측/consumer 및 조회 권한, `sys`/InnoDB 뷰 존재를 확인한다.
- nonaws 세션 수는 현재 계측 연결을 제외하고, 빈 Processlist state를 CPU 증거로 간주하지 않는다. 진행 중 wait는 `END_EVENT_ID IS NULL`로 한정한다.
- 메모리 바이트는 Performance Schema 숫자 컬럼이다. history-list length 같은 개수는 바이트가 아니다.
- 이 교정은 **nonaws 경로 한정**이다. 기존 realtime의 CPU 추정/계측 연결 포함, standard의 `conn_id` 라벨은 남아 있으므로 전체 해소라고 해석하지 않는다.
- 세션별 wait/SQL/메모리와 GTID는 `mysql/optional-session-diagnostics.sql` 수동 조회로 분리. GTID 출력만으로 복제 일치를 판정하지 않는다.

### PostgreSQL

- 현재 코드의 병합 쿼리 수는 gold/silver/bronze/none = **59/45/19/17**. 쿼리 수는 시계열 수가 아니다.
- PG16+ `pg_stat_io`를 쓰는 legacy와 deep의 `pg_wait_sampling` 등 기존 버전/확장 조건이 남는다. 낮은 grade도 legacy를 포함하므로 전체 버전 호환성을 보증하지 않는다.
- `postgresql/optional-pg16-io-fsync.yaml`은 legacy I/O에 없는 fsync 수치 보강만 제공한다. `optional-pgstattuple-bloat.yaml`은 확장·권한·스캔 비용 확인 후 수동 병합한다. 두 파일은 기본 빌드에 자동 포함되지 않는다.
- `postgresql/ondemand-sql/`의 세션/블로킹/idle-in-transaction SQL은 수동 진단용이다. `backend-memory-contexts.sql`은 **조회하는 연결 자신**의 메모리이며 타 세션 메모리 수집 기능이 아니다.

### SQL Server

- sql_exporter YAML의 `queries`와 `metrics`는 같은 collector의 최상위 목록이다. 다중 값은 값 컬럼별 메트릭으로 분리한다.
- 버전별 `VIEW SERVER STATE`/`VIEW SERVER PERFORMANCE STATE`, 대상 DB의 Query Store 상태·권한을 확인한다. 계정/확장/Query Store를 자동 설정하지 않는다.
- `mssql_query_store_plan_xml_bytes`는 **숫자 크기**이며 XML 원문이 아니다. 원문은 `sqlserver/optional-queryplan-xml-ondemand.sql`, XEL은 `optional-deadlock-xel-ondemand.sql`로 대상·권한·파일 비용을 확인 후 수동 조회한다. 피해자는 victim-list로 판정하며 나머지를 승자로 단정하지 않는다.
- nonaws collector는 `min_interval`을 고정하지 않는다. 운영자가 수집 주기와 부하를 검토해야 한다. 기존 `mssql_pi_counter_value`는 혼합 perf-counter gauge이므로 모든 값에 일괄 `rate()`를 적용하지 않는다.

### Oracle

- 일반 nonaws 두 형식은 같은 10 context를 제공한다. `oracledb_<context>_<컬럼>`으로 노출되며 계획 단계는 숫자 값이다.
- community는 `scrapeinterval`을 지원하지 않으므로 Prometheus `scrape_interval`을 사용한다. 공식 형식의 interval 필드를 community에 주입하지 않는다.
- 일반 수집에서 ASH를 분리했다. `oracle/optional-diagnostics-pack.yaml`은 **권한뿐 아니라 해당 환경의 Diagnostics Pack 라이선스·이용 조건** 확인 후 opt-in이다. ASH 권한을 일반 설치 절차에 일괄 부여하지 않는다.

## 수동 연결 절차 / Operator procedure

1. 사용할 엔진·Exporter 버전·대상 DB 범위와 필요한 지표를 고른다. 기존 수집과 중복 여부를 의미·단위·차원으로 비교한다.
2. MySQL 원본을 바꿨다면 저장소 루트의 `python scripts/convert-mysql-collectors.py`로 생성물을 재생성한다. 이 명령은 로컬 생성물을 변경하며 배포를 수행하지 않는다. nonaws 생성만으로 활성화되지 않는다.
3. sql_exporter는 선택한 collector 파일을 마운트하고 주 설정의 `collector_files`와 `target.collectors`에 명시한다. 기존 tier에 nonaws를 무조건 덧붙이지 않는다. PG는 단일 병합본, Oracle은 선택한 Exporter 전용 형식을 사용한다.
4. 변경 승인 후 대상만 배포하고 **실제 커스텀 Exporter endpoint**를 확인한다. MySQL 기본 9104가 아니라 sql_exporter 9399에서 nonaws 지표를 확인한다. SQL Server는 awaragi 4000과 sql_exporter 9399를 구분한다.
5. `/metrics`의 이름·타입·라벨·단위, Prometheus target, 권한 오류와 실제 조회 시간을 확인한다. `up=1` 또는 파일 존재만으로 모든 쿼리 성공을 판정하지 않는다.

WORKSHOP은 독립 시연용 샘플 DB와 자동 부하 생성기가 의도된 기능이다. MySQL custom은 별도 Deployment/Service `mysql-sqlexporter`, SQL Server는 Pod 사이드카/Service `mssql-sqlexporter`다. 기본 Workshop 배포에 Oracle 타깃 생성 경로는 없다.

## 검증 범위

현재 문서 교정은 파일 구조와 기본 배선의 정적 대조다. 실제 SQL·Exporter 실행, AWS/Kubernetes 배포 및 부하 측정은 하지 않았다. 재현용 오프라인 검사는 [COLLECTOR_SYNC_NOTES](COLLECTOR_SYNC_NOTES_ko.md), 기능/수집 경로 설명은 [최신 문서 목차](../docs/db-monitoring-document-index_ko.md)를 따른다.
