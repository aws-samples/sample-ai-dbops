# Grafana Cloud Database Observability: 소스 기반 조사 보고서

> **최종 코드 기준**: PRODUCTION `04e1021be8583772ac37802c93c4c6b8ccb09aa5` / WORKSHOP `edca4dde36fba38ac3733f125a2b2a2ddc7a2772`. **문서 개정**: 2026-10-15 18:01 KST. `custom-metrics/COLLECTOR_SYNC_NOTES_ko.md`와 최종 SQL·수집기 입력·배포 참조를 대조했다. 정적 확인이며 실제 DB 실행·Exporter 수신·배포·부하/비용 실측 증거는 없다.

조사일: 2026-10-15 (Asia/Seoul). 범위: read-only, 공개 소스코드(GitHub `grafana/alloy`)·공식 문서·공개 사례만 근거. 유료 가입 및 Grafana Cloud 내부 UI 접근 없음.

## 요약

- Grafana Cloud의 "Database Observability"(이하 DBO) 기능은 수집기 쪽 소스코드가 `grafana/alloy`(Apache-2.0, 공개 저장소)에 공개되어 있다. 이번 조사는 MySQL/PostgreSQL/SQL Server 세 엔진의 수집기 소스를 직접 읽어 수집 SQL, 수집 주기, 배치/스로틀 로직, 타임아웃을 확인했다.
- **공식 문서상 GA(정식 지원) 엔진은 MySQL, PostgreSQL 두 가지뿐**이다. SQL Server는 저장소에 소스가 존재하고 활발히 커밋되고 있으나, 공식 지원 단계(퍼블릭 프리뷰/개발중 등)는 공식 문서에 등장하지 않아 **미확인**이다.
- Oracle, Redis/Valkey, DynamoDB용 DBO 전용 컴포넌트는 저장소에 존재하지 않는다(확인된 사실). 다만 이것이 "Grafana가 해당 엔진을 전혀 모니터링할 수 없다"는 뜻은 아니며, 범용 Prometheus Exporter나 클라우드 공급자 연동 등 별도 경로는 이번 조사에서 다루지 않았다(미검증).
- DBO 기능 자체를 특정해 다루는 named 글로벌 사례(2건 이상)는 찾지 못했다. LATAM Airlines 등의 named 사례는 Grafana Cloud 플랫폼 전반의 실사용 근거이며, DBO 기능 사용의 근거는 아니다.
- 수집기(에이전트) 소스가 공개되어 있다는 사실이 Grafana Cloud 서비스 전체(백엔드/대시보드 UI/AI 추천 엔진)의 소스 공개 여부를 의미하지는 않는다. 서비스 쪽 소스 공개 여부는 이번 조사에서 검증하지 않았다(미확인).
- APM 계측(Beyla, eBPF 기반)과 DBO(DB 엔진 내부 모니터링)는 서로 다른 아키텍처를 가진 별도 컴포넌트다.

## 1. Alloy `database_observability` 컴포넌트: 소스 기반 확인

Repo: `github.com/grafana/alloy` (OSS, Apache-2.0). 디렉터리 기준 최신 관련 커밋: `12fce7def9b4e1b448965c9668ec6b4b772f8f45` (2026-10-13, PR #7373).

### 1.1 MySQL (`internal/component/database_observability/mysql/collector`)

| 항목 | 확인 내용 | 근거 파일 |
|---|---|---|
| Query sample 소스 | `performance_schema.events_statements_history`, `events_waits_history`(현재/중첩), `threads` JOIN | `mysql_query_samples.go` L37-L91 |
| 활성화 선행조건 | `UPDATE performance_schema.setup_consumers SET ENABLED='YES' WHERE name in ('events_statements_cpu','events_waits_current','events_waits_history')`: Alloy가 직접 enable 시도 | `mysql_query_samples.go` L101-L103, `mysql_setup_consumers.go` |
| Lock/wait 원천 | `performance_schema.data_lock_waits` JOIN `data_locks` JOIN `events_statements_current` (양쪽: waiting/blocking) | `mysql_locks.go` L36-L46 |
| 수집 주기 | `CollectInterval time.Duration` (locks, query_samples 공통 필드, 설정값 주입, 코드 내 고정 상수 아님) | `mysql_locks.go` L53, `mysql_query_samples.go` L108 |
| EXPLAIN 주기/제어 | `ScrapeInterval`, 전역 `database_observability.EmitInterval` 쿨다운으로 동일 쿼리 재전송 억제 | `mysql_explain_plans.go` L537-L604 |
| LIMIT/하드코딩 상한 | 코드 내 `LIMIT` 리터럴 미발견(쿼리 자체엔 없음): 대신 setup_consumers on/off, 캐시+쿨다운(EmitInterval)으로 부하 제어 | 표에 기재한 파일 범위에서 확인 |

### 1.2 PostgreSQL (`internal/component/database_observability/postgres/collector`)

| 항목 | 확인 내용 | 근거 파일 |
|---|---|---|
| Query sample 소스 | `pg_stat_activity` (실시간 세션 스냅샷, query_id/query 텍스트 포함) + `pg_blocking_pids()` | `pg_query_samples.go` L39-L63 |
| EXPLAIN 대상 선정 | `pg_stat_statements` JOIN `pg_database`, PG17+는 `stats_since` 컬럼, 그 이전은 `pg_stat_statements_info.stats_reset` 조회로 대체 | `pg_explain_plans.go` L41-L52, L415-L432 |
| EXPLAIN 부하 제어 | `perScrapeRatio`로 `currentBatchSize = ceil(len(queryCache) * perScrapeRatio)` 산출 → 매 스크랩 전체가 아닌 비율만 처리. 실패 쿼리는 `queryDenylist`에 등록해 재시도 안 함. 호출 수 미변동 쿼리는 스킵(캐시 비교) | `pg_explain_plans.go` L415-L521 |
| Timeout | 명시적 `QueryTimeout` 상수는 발견하지 못함(SQL Server의 `DefaultQueryTimeout`과 같은 전역 상수는 없음: 없다고 단정은 아니며 미확인) | 표에 기재한 파일 범위에서 확인 |
| 쿼리 정규화 라이브러리 | `DataDog/go-sqllexer`(v0.2.4)를 import하여 SQL 파싱/정규화에 사용: Datadog이 공개한 OSS 라이브러리를 Grafana가 그대로 재사용 | `pg_explain_plans.go` import, `go.mod` L22 |
| 로그 수집 | `logs.go`에 PostgreSQL 로그(csvlog 등) 처리 로직 존재, `logTimezoneRefreshInterval = 1h` | `pg_logs.go` L35 |

### 1.3 SQL Server (`internal/component/database_observability/sql_server/collector`)

소스는 저장소에 존재하고 활발히 커밋되고 있다. **공식 지원 단계(GA/퍼블릭 프리뷰/내부 개발)는 공식 문서에 등장하지 않아 미확인**이며, "개발중"으로 확정해 서술하지 않는다.

| 항목 | 확인 내용 | 근거 파일 |
|---|---|---|
| 활성 세션/대기 | `sys.dm_exec_requests` JOIN `sys.dm_exec_sessions` LEFT JOIN `sys.dm_exec_connections` OUTER APPLY `sys.dm_exec_sql_text`; 대기는 `sys.dm_os_tasks` JOIN `sys.dm_os_waiting_tasks` | `sql_query_samples.go` L40-L95 |
| TopSQL/누적 통계 | Query Store 전제: `sys.database_query_store_options`로 `actual_state_desc='READ_WRITE'` 확인 후에만 수집(`checkQueryStoreState`); 미충족 시 수집 스킵하고 경고 로그 | `sql_query_store.go` 전체 |
| TOP 상한 | `SELECT TOP (@limit) q.query_hash ...`: 랭킹된 쿼리 해시만 상위 N개로 제한(파라미터화된 LIMIT 확인) | `sql_query_metrics.go` L37-L44 |
| Query timeout | `const DefaultQueryTimeout = 10 * time.Second`, `withQueryTimeout()`에 컨텍스트 타임아웃을 정의. 조사한 파일 중 명시적인 기본 상수를 확인했으며 모든 호출 경로 적용 여부는 별도 검증 필요 | `sql_query_timeout.go` 전체 |
| Explain/실행계획 | `sys.dm_exec_query_stats` JOIN 캐시된 plan, `showplan XML` 파싱, 구조적 해시 변경 시 또는 `EmitInterval` 경과 시에만 재전송 | `sql_explain_plans.go` L57, L244-L296 |
| 수집 주기 | `CollectInterval`(샘플/락/메트릭 공통), 코드 내 고정 간격 없음: 설정 주입 | 각 파일 공통 |

### 1.4 Oracle / Redis·Valkey / DynamoDB

- `grafana/alloy` 저장소의 `internal/component/database_observability/` 하위에는 `mysql`, `postgres`, `sql_server` 외 디렉터리가 **없다**(디렉터리 리스팅 직접 확인, 2026-10-15, commit `12fce7def9b4e1b448965c9668ec6b4b772f8f45`). 확인된 사실은 "DBO(쿼리레벨 로그) 전용 컴포넌트의 부재" 그 자체뿐이다.
- 이는 "Grafana가 Oracle/Redis·Valkey/DynamoDB를 전혀 모니터링할 수 없다"는 뜻이 아니다. 범용 Prometheus Exporter 통합(예: redis_exporter, oracledb_exporter)이나 클라우드 공급자 연동으로 메트릭 레벨 모니터링이 별도 경로로 가능할 수 있으나, 이는 DBO의 쿼리샘플/explain plan/wait-event **로그 수집 기능과는 별개의 제품/컴포넌트**이며, 해당 경로의 소스는 이번 조사에서 열어보지 않았다(미착수, 미검증).
- DynamoDB는 CloudWatch 기반 외부 메트릭 연동 가능성이 있을 것으로 **추정**하나, Alloy 전용 컴포넌트 소스를 직접 확인하지는 못했다: 단정하지 않고 미확인으로 둔다.

## 2. "Database Observability" 공식 범위: 공식 문서 확인

- `grafana.com/docs/grafana-cloud/monitor-applications/database-observability/`(루트) 및 `.../introduction/` 두 페이지 모두 "insights into your **MySQL and PostgreSQL** databases ... AWS RDS, Amazon Aurora, Azure Database, and Google Cloud SQL"로 명시한다. **SQL Server/Oracle/Redis/DynamoDB는 공식 문서에 등장하지 않는다.**
- 공식 아키텍처: **Alloy(수집, 공개 OSS) → Prometheus 메트릭(pg_stat_statements/Performance Schema 기반 Exporter) + Loki 구조화 로그(query_samples/query_details/schema_details/explain_plans 등 DBO 전용 컬렉터) → Grafana Cloud(Mimir+Loki 상관분석, AI 추천 UI)**. "단순 메트릭 통합(Exporter)"과 "DBO(쿼리 레벨 로그+상관분석+AI 추천)"는 공식적으로 구분된 레이어다.
- Job 라벨은 DBO 전용으로 항상 `integrations/db-o11y`로 고정되며, 일반 Exporter 통합과는 분리된 파이프라인임을 문서 자체가 명시한다.
- DBO는 2025-11-13 Grafana 블로그("Understand, diagnose, and optimize SQL queries: Introducing Grafana Cloud Database Observability")로 공식 발표된 비교적 신규 기능이다(이 조사 시점 기준 약 11개월 전 공개).

## 3. 글로벌 사용사례: named 사례 조사 결과

- LATAM Airlines 사례(`grafana.com/blog/.../how-latam-airlines-uses-grafana-cloud...`, 2025-03-07)는 "real-time observability" 전반에 대한 Grafana Cloud 플랫폼 실사용 근거다. 본문 전수 검색 결과 database/MySQL/PostgreSQL/SQL Server/Oracle/Redis/DynamoDB 키워드가 **0건**이며, DBO 기능 자체에 대한 언급도 없다. 즉 **플랫폼 전반의 실사용 근거일 뿐, DBO(DB 전용 기능) 사용의 근거로는 쓸 수 없다.**
- 블록체인/금융 인프라 기업 사례(`grafana.com/success/blockchain-from-datadog-to-grafana-cloud/`)는 사명이 "a leading financial infrastructure and blockchain company"로 익명 처리되어 있어 named 기준을 충족하지 못한다.
- **DBO 기능을 특정해 다루는 named 글로벌 사례(2건 이상)는 이번 조사에서 찾지 못했다: 정직하게 미확인으로 보고한다.** DBO가 2025-11-13에 공식 발표된 비교적 최근 기능이라 사례 축적이 아직 충분하지 않을 가능성이 있다는 설명은 가능하나, 이는 추정이며 확정된 사실은 아니다.

## 4. APM/Beyla 계측과 DB 내부 모니터링의 구분

- **Beyla**(`grafana.com/oss/beyla/`): eBPF 기반, HTTP/gRPC 요청 레벨 자동계측. Grafana Labs에서 시작해 2023년 발표되었고, 언어/런타임 코드 수정 없이 트레이스·메트릭을 수집해 Tempo(트레이스)·Mimir(메트릭)로 전송한다. **DB 서버 내부의 쿼리/락/대기이벤트를 보지 않으며**, DB로 나가는 네트워크 호출(레이턴시 등)만 외부에서 관측한다.
- **DBO 컴포넌트**(`database_observability/{mysql,postgres,sql_server}`): DB 엔진 내부 뷰(performance_schema, pg_stat_*, sys.dm_*, Query Store)에 직접 SQL을 실행해 쿼리 텍스트/실행계획/락/대기이벤트를 가져오며 Loki로 전송한다.
- 두 계측은 서로 다른 Alloy 컴포넌트/설계다. 공식 문서상 "로그와 메트릭을 상관분석한다"는 서술은 DBO 자체(메트릭+로그) 범위에 한정되며, Beyla와의 자동 상관 통합은 공식 문서상 확인되지 않았다(미확인). "APM 트레이스가 DB 내부까지 들여다본다"는 서술은 과장이다.

## 5. source 공개 범위에 대한 명확화

- 공개(Apache-2.0, GitHub `grafana/alloy`): **수집기(에이전트) 소스코드**. 이번에는 출처에 나열한 파일의 SQL·배치·타임아웃과 일부 라이브러리 의존성을 읽었으며 저장소 전체를 전수 검토하지는 않았다.
- "수집기 소스가 공개"라는 사실로부터 "Grafana Cloud SaaS 백엔드/저장소/대시보드 UI/AI 추천 엔진 전체가 공개(또는 비공개)"라는 결론을 추론할 수는 없다. 이번 조사는 Cloud 쪽 백엔드/UI/AI 추천 엔진의 소스 공개 여부 자체를 검증하지 않았으므로 **그 부분은 검증 범위 밖(미확인)**으로 둔다. 확정적으로 말할 수 있는 것은 "수집기(에이전트) 소스 공개가 Grafana Cloud 서비스 전체의 오픈소스화를 의미하지 않는다"는 범위 한정 그 자체뿐이다.
- go.mod 대조 결과: `github.com/lib/pq v1.12.3`(PostgreSQL 드라이버, pgx 아님), `github.com/microsoft/go-mssqldb v1.11.0`(MS 공식 드라이버), `github.com/DataDog/go-sqllexer v0.2.4`(쿼리 정규화에 DataDog OSS 라이브러리 직접 의존): 모두 upstream 공식/직접 의존이며 Grafana 자체 fork가 아니다(별도 fork 저장소를 가리키는 `replace` 지시어는 이번 조사에서 발견하지 못했으나, go.mod 전체를 라인 단위로 완전히 열람하지는 않았다).

## 6. 미확인/한계 (정직한 공백)

- **소스 pin 검증(2026-10-15)**: 1차 조사 시 `raw.githubusercontent.com/grafana/alloy/main/...`(이동 가능한 브랜치 `main`)로 읽은 핵심 파일 6개(MySQL: query_samples.go/locks.go/explain_plans.go, PostgreSQL: query_samples.go/explain_plans.go, SQL Server: query_timeout.go)를 **commit SHA `12fce7def9b4e1b448965c9668ec6b4b772f8f45`로 고정한 URL**로 재fetch하여 MD5 바이트 비교한 결과 **6/6 전부 일치**(main 당시 상태 = 해당 commit 상태, 조사 시점에 중간에 바뀌지 않았음을 확인). 나머지 파일들(index_stats.go, setup_consumers.go, pg_logs.go, sql_query_store.go, sql_query_metrics.go, sql_explain_plans.go 등)은 **여전히 `main`(이동 가능 브랜치)으로만 읽었고 개별 commit SHA로 재검증하지 않았다**: 이 파일들은 "이동 브랜치 읽음"으로 명시한다.
- Oracle/Redis·Valkey/DynamoDB용 DBO 전용 컬렉터 소스: 부재 확인(디렉터리 자체 없음, mysql/postgres/sql_server 외 없음). 범용 Exporter/클라우드 통합 경로의 존재 여부는 미검증.
- PostgreSQL/MySQL 컬렉터의 명시적 query timeout 상수: SQL Server처럼 전역 상수로 박혀있는 코드는 발견하지 못함: 미확인(없다고 단정은 아님, 커넥션 레벨/`context.WithTimeout` 호출부를 전수 추적하지 못했다).
- SQL Server의 공식 지원 단계(GA/퍼블릭 프리뷰/내부 개발): 미확인. 소스 존재 및 활발한 커밋 활동만 확인된 사실이다.
- DBO 전용 named 글로벌 사례 2건: 미확인(찾지 못함).
- Alloy 범용 Exporter 계열(redis_exporter, oracledb_exporter 등)의 소스 상세 분석: 이번 조사 범위에서 미착수.
- Grafana Cloud SaaS 백엔드/저장소/대시보드 UI/AI 추천 엔진의 소스 공개 여부: 미검증(검증 범위 밖).
- `go.mod`의 `replace` 지시어 유무: grep 결과에서 발견하지 못했으나 전체 파일을 라인 단위로 완전 열람하지는 않았다.

## 7. 최종 DBOPS 코드와 비교할 때의 경계

위 Grafana 조사 근거·SHA 검증 수준은 유지한다. 이번 현행화는 우리 DBOPS 최종 코드의 비교 기준을 수정한 것이며 Grafana Cloud를 새로 가동하거나 지원 범위를 추가 확인한 결과가 아니다. **소스/쿼리 존재, 배포 연결, 실제 수신은 별도 판정**이다.

| 질문 | Grafana 조사에서 확인한 것 | 최종 DBOPS 코드에서 확인한 것 | 같은 기능이라고 하지 않는 이유 |
|---|---|---|---|
| MySQL 쿼리/계획 | Alloy 샘플·EXPLAIN 수집 경로 | 원본→sql_exporter tier 변환 일치, Buffer Pool/full-scan 숫자 보강. nonaws 생성물은 기본 미연결, 세션/GTID 수동 SQL 분리 | digest별 숫자와 샘플/계획 로그 파이프라인은 다름 |
| PG 세션/관계 | pg_stat_activity·blocking 원천과 query sample 코드 | tier 숫자 집계 유지, 세션/관계/idle-in-tx/자기 메모리 상세 SQL 4개는 수동 전용 | 수동 조회가 과거 샘플 이력·자동 검색을 제공하지 않음 |
| PG 물리 bloat/I/O | 이번 DBO 세부 동등성 미확인 | PG16 fsync·pgstattuple 파일 제공, 기본 병합/배포 미연결 opt-in | 제공 SQL·필수 확장·비용 검증과 운영 활성화는 다름 |
| SQL Server 실행계획 | 캐시 showplan XML 파싱/재전송 조건. 제품 지원 단계 미확인 | tier Query Store 숫자, nonaws XML bytes, 대상 DB별 수동 XML SQL 제공 | XML 크기는 원문이 아니며 수동 원문 조회는 자동 보존·UI가 아님 |
| SQL Server 데드락 | 위 조사 파일에서 동등 기능 계약 미확인 | 현재 system_health XEL 1개 수동 조회, victim-list 기준 victim/survivor. 자동 보존 없음 | 실제 전체 그래프/과거 롤오버 사건 저장을 검증하지 않음 |
| Oracle 실행계획 | DBO 전용 디렉터리 미발견, 전체 Grafana 지원 부정 아님 | `sup_sql_plan_steps` 및 nonaws `sql_plan_steps`: 상위5 child cursor의 cost/cardinality/depth | 제한된 단계 숫자는 full plan tree·actual rows·전문 이력 UI가 아님 |
| Oracle 기본/선택 수집 | 범용 exporter 경로는 이 상용 조사 범위 밖 | PRODUCTION 공식 tier Pod 입력, WORKSHOP central-sync 게시. nonaws 공식/community 각각10 context 및 ASH Pack 파일은 기본 미연결 | 파일/게시 경로만으로 WORKSHOP 초기 Oracle workload 또는 실제 수신 성공을 주장하지 않음 |
| Redis/Valkey | DBO 전용 디렉터리 미발견 | Lua fail/fail?/handshake별 노드 count 분리 | 개별 노드 ID·슬롯 매핑·사건 이력 아님 |

SQL Server YAML은 queries/metrics 최상위 구조와 query_ref를 사용해 값별 metric을 분리한다. Version Store 생성/정리량은 누적 counter에서 rate를 계산하고, Update conflict는 대응 base로 나눈다. Oracle community 주기를 공식 전용 scrapeinterval 필드로 설정하지 않으며 nonaws/Diagnostics Pack 옵션은 별도 연결 작업이 필요하다.

우리 코드도 실DB·실제 exporter·배포·부하 검증은 하지 않았다. 상용 코드의 공개 범위와 자체 코드 정의 개수만으로 성능·비용 우열이나 제품 동등성을 판단하지 않는다. 자세한 배포/조건부 상태는 `db-monitoring-platform-comparison_ko.md` §8과 `custom-metrics/COLLECTOR_SYNC_NOTES_ko.md`를 따른다.

## References

- [[C1]](https://github.com/grafana/alloy/tree/main/internal/component/database_observability) grafana/alloy database_observability 디렉터리 (commit 12fce7def9b4e1b448965c9668ec6b4b772f8f45)
- [[C2]](https://raw.githubusercontent.com/grafana/alloy/12fce7def9b4e1b448965c9668ec6b4b772f8f45/internal/component/database_observability/mysql/collector/query_samples.go) MySQL query_samples.go (commit 고정 확인)
- [[C3]](https://raw.githubusercontent.com/grafana/alloy/12fce7def9b4e1b448965c9668ec6b4b772f8f45/internal/component/database_observability/mysql/collector/locks.go) MySQL locks.go (commit 고정 확인)
- [[C4]](https://raw.githubusercontent.com/grafana/alloy/12fce7def9b4e1b448965c9668ec6b4b772f8f45/internal/component/database_observability/mysql/collector/explain_plans.go) MySQL explain_plans.go (commit 고정 확인)
- [[C5]](https://raw.githubusercontent.com/grafana/alloy/main/internal/component/database_observability/mysql/collector/setup_consumers.go) MySQL setup_consumers.go (이동 브랜치 읽음)
- [[C6]](https://raw.githubusercontent.com/grafana/alloy/12fce7def9b4e1b448965c9668ec6b4b772f8f45/internal/component/database_observability/postgres/collector/query_samples.go) PostgreSQL query_samples.go (commit 고정 확인)
- [[C7]](https://raw.githubusercontent.com/grafana/alloy/12fce7def9b4e1b448965c9668ec6b4b772f8f45/internal/component/database_observability/postgres/collector/explain_plans.go) PostgreSQL explain_plans.go (commit 고정 확인)
- [[C8]](https://raw.githubusercontent.com/grafana/alloy/main/internal/component/database_observability/postgres/collector/logs.go) PostgreSQL logs.go (이동 브랜치 읽음)
- [[C9]](https://raw.githubusercontent.com/grafana/alloy/main/internal/component/database_observability/sql_server/collector/query_samples.go) SQL Server query_samples.go (이동 브랜치 읽음)
- [[C10]](https://raw.githubusercontent.com/grafana/alloy/main/internal/component/database_observability/sql_server/collector/query_store.go) SQL Server query_store.go (이동 브랜치 읽음)
- [[C11]](https://raw.githubusercontent.com/grafana/alloy/main/internal/component/database_observability/sql_server/collector/query_metrics.go) SQL Server query_metrics.go (이동 브랜치 읽음)
- [[C12]](https://raw.githubusercontent.com/grafana/alloy/12fce7def9b4e1b448965c9668ec6b4b772f8f45/internal/component/database_observability/sql_server/collector/query_timeout.go) SQL Server query_timeout.go (commit 고정 확인)
- [[C13]](https://raw.githubusercontent.com/grafana/alloy/main/internal/component/database_observability/sql_server/collector/explain_plans.go) SQL Server explain_plans.go (이동 브랜치 읽음)
- [[C14]](https://raw.githubusercontent.com/grafana/alloy/main/go.mod) grafana/alloy go.mod (이동 브랜치 읽음)
- [[E1]](https://grafana.com/docs/grafana-cloud/monitor-applications/database-observability/introduction/) 공식 Introduction 문서
- [[E2]](https://grafana.com/docs/grafana-cloud/monitor-applications/database-observability/) 공식 루트 문서
- [[E3]](https://grafana.com/blog/2025/11/13/understand-diagnose-and-optimize-sql-queries-introducing-grafana-cloud-database-observability) DBO 공식 런칭 블로그 (2025-11-13)
- [[E4]](https://grafana.com/oss/beyla/) Beyla 공식 소개
- [[E5]](https://grafana.com/blog/2025/03/07/how-latam-airlines-uses-grafana-cloud-for-real-time-observability-that-improves-customers-experiences/) LATAM Airlines 사례(플랫폼 전반, DB 특정 아님)
- [[E6]](https://grafana.com/success/blockchain-from-datadog-to-grafana-cloud/) 블록체인/금융인프라 기업 사례(사명 비공개, named 기준 미충족)
