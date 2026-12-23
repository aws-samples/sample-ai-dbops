# 커스텀 메트릭 수집 주기: 현재 적용 경로

**소스 기준: PRODUCTION `04e1021` / WORKSHOP `edca4dd`.** 아래 내용은 코드 정적 대조이며 DB·Exporter 실행, 배포, 부하·비용 측정 완료를 뜻하지 않는다.

## 주기와 등급을 분리한다

| tier | 기본값 | 설정 범위 |
|---|---|---|
| realtime | 10초 | 1~60초 |
| standard | 1분 | 1~60분 |
| deep | 1시간 | 1~24시간 |

`custom-metrics/monitoring-config.yaml`의 interval은 DB 조회 주기를 정한다. gold/silver/bronze는 포함할 tier를 정한다. Prometheus scrape는 Exporter가 노출한 값을 가져오는 주기이며, 같은 Exporter를 세 job으로 스크레이프한다고 SQL이 tier별로 분리되지는 않는다.

## 실제 입력 파일과 주기 제어

| 엔진 | Exporter 입력 및 주기 |
|---|---|
| MySQL | 기본 지표는 공식 mysqld_exporter. 임의 SQL은 `mysql/{tier}.yaml` 원본을 `scripts/convert-mysql-collectors.py`로 `mysql/sql-exporter/{tier}.yaml`로 변환한 뒤 sql_exporter의 collector `min_interval`로 제어 |
| PostgreSQL | `scripts/build-pg-queries.py`가 legacy 두 파일과 선택 tier를 단일 `queries.yaml`로 병합. standard/deep의 `cache_seconds`는 설정값 또는 `PG_STANDARD_CACHE_SEC`/`PG_DEEP_CACHE_SEC` 환경변수 사용. realtime과 legacy는 별도 캐시가 없으면 매 scrape 실행 |
| SQL Server | `sqlserver/{tier}.yaml` 단일 collector의 최상위 `queries`와 `metrics`를 사용. `min_interval`로 제어 |
| Oracle 공식 Exporter | `oracle/official/{tier}.yaml`의 `scrapeinterval`을 `scripts/render-tier-intervals.py`로 렌더하여 `oracle-custom-metrics`에 게시 |
| Oracle community Exporter | `oracle/{tier}.yaml`의 단일 `metrics` 목록 사용. community는 `scrapeinterval`을 지원하지 않으므로 Prometheus `scrape_interval`로 제어. 공식 형식의 interval 주입기를 community 파일에 적용하지 않음 |
| Redis/Valkey | 실제 실행물은 `redis/redis-custom-metrics.lua` 한 벌. tier YAML은 카탈로그이며 세 개의 독립 Lua 실행 주기가 아님. INFO 1회와 보호된 SLOWLOG/MEMORY/CLUSTER 집계가 scrape 때 실행 |

공식 mysqld_exporter의 `--collect.custom_query.hr/mr/lr`를 사용하라는 과거 안내는 적용하지 않는다. `mysql_collect_class`가 설정에 남아 있어도 공식 Exporter의 커스텀 SQL 인터페이스가 생기는 것은 아니다.

## 변경 절차

아래는 운영자가 검토 후 실행할 배포 변경 명령이며, 이 문서 갱신 중에는 실행하지 않았다.

```bash
./scripts/deploy-custom-metrics.sh set-interval standard 10
./scripts/central-sync.sh publish mysql
./scripts/central-sync.sh status
```

해당 엔진을 게시하면 현재 배포에서 읽는 생성물/병합본에 interval이 반영되는지 확인한다. MySQL·SQL Server는 실제 collector `min_interval`, PG는 병합본 `cache_seconds`, Oracle은 선택한 Exporter 형식을 확인한다. 실제 Exporter `/metrics`와 Prometheus target의 수집 시각도 별도로 검증한다.

## 기본 경로 밖의 파일

- MySQL `mysql/sql-exporter/nonaws.yaml`은 생성되지만 기본 tier 배포에는 연결되지 않는다.
- PostgreSQL `optional-pg16-io-fsync.yaml` 및 `optional-pgstattuple-bloat.yaml`은 기본 병합 제외. PG16 I/O 보강만 opt-in으로 분리됐으며 기존 legacy `pg_stat_io`의 PG16+ 요구조건과 deep `pg_wait_sampling` 확장 조건은 남는다.
- PostgreSQL `ondemand-sql/*.sql`, MySQL `optional-session-diagnostics.sql`, SQL Server `optional-*-ondemand.sql`은 수동 진단용이며 주기 설정 대상이 아니다.
- Oracle nonaws 두 형식과 `optional-diagnostics-pack.yaml`, SQL Server `optional-alwayson.yaml`은 명시적 활성화 필요. 라이선스·권한·환경 조건을 자동 충족하지 않는다.
- CloudWatch 서비스 메트릭/Database Insights의 실제 데이터 해상도는 이 tier 설정으로 바뀌지 않는다. DynamoDB는 이 SQL tier 경로에 포함되지 않는다.

## 적용 환경과 검증 한계

PRODUCTION은 실제 서비스 DB에 이식하는 구성으로 샘플 DB와 부하 생성기를 배포 구성에서 제외한다. WORKSHOP은 독립 시연용 샘플 DB·자동 부하가 의도된 기능이다. WORKSHOP 기본 배포에는 Oracle 타깃 생성 경로가 없으며, 파일 게시만으로 Oracle 수집이 시작되지 않는다.

이 문서는 과거 hr/mr/lr·Oracle community 자동 주입·tier별 scrape job 설명을 현재 코드 기준으로 교정했다. 과거 구현 검증 이력은 해당 audit/changelog 원본에 남기며, 이 문서로 재검증 완료를 주장하지 않는다.

[최신 문서 목차](db-monitoring-document-index_ko.md) · [수집기 변경 경계](../custom-metrics/COLLECTOR_SYNC_NOTES_ko.md)
