# Custom Metrics Collection Guide / 커스텀 메트릭 수집 가이드

**수집기 소스 기준: PRODUCTION `04e1021` / WORKSHOP `edca4dd`.** 정적 코드 대조이며 실제 DB·Exporter 실행, 배포, 부하·비용 검증 완료를 의미하지 않는다.

## 현재 WORKSHOP 실행 경로

WORKSHOP은 독립 시연용 샘플 DB와 자동 부하 생성기가 의도된 구성이다. PRODUCTION은 실제 서비스 DB 이식용이며 샘플 DB·부하 생성기를 배포 구성에서 제외한다.

기본 Exporter가 제공하지 않는 수치만 보완하고, 동일 의미·단위·차원의 지표는 Exporter 우선으로 수집한다. 기능 비교표의 가용성과 기본 자동 실행 범위를 구분한다.

| 엔진 | 원본/실제 입력 | 기본 배선 |
|---|---|---|
| MySQL | `mysql/{tier}.yaml` → `scripts/convert-mysql-collectors.py` → `mysql/sql-exporter/{tier}.yaml` | mysqld_exporter(9104)는 기본 지표. 별도 Deployment/Service `mysql-sqlexporter`(9399)가 SQL 수집 |
| PostgreSQL | legacy 두 파일 + `postgresql/{tier}.yaml`을 `scripts/build-pg-queries.py`로 단일 YAML 병합 | postgres_exporter `--extend.query-path`, grade별 ConfigMap. gold/silver/bronze/none=59/45/19/17쿼리 |
| SQL Server | `sqlserver/{tier}.yaml`의 단일 collector, 최상위 queries/metrics | `mssql-exporter` Pod에 awaragi(4000)와 sql_exporter `0.14.3`(9399). custom Service `mssql-sqlexporter` |
| Redis/Valkey | `redis/redis-custom-metrics.lua` | `redis-custom-lua` 마운트. INFO·보호된 SLOWLOG/MEMORY/CLUSTER 집계. tier YAML은 카탈로그 |
| Oracle | `oracle/official/{tier}.yaml` 공식 형식, `oracle/{tier}.yaml` community 형식 구분 | 저장소 루트에는 Oracle 타깃을 만드는 배포 경로가 없음. 파일/중앙 게시 가능과 실제 배포는 구분 |

공식 mysqld_exporter에는 `--collect.custom_query.*` 경로를 추가하지 않는다. 과거 단일 `custom-metrics-configmap.yaml` 적용만으로 현재 커스텀 경로가 모두 켜진다는 안내는 사용하지 않는다.

```mermaid
flowchart LR
  A[엔진별 원본] --> B[변환 또는 병합]
  B --> C[중앙 ConfigMap 게시]
  C --> D[실제 Exporter 입력]
  D --> E[Prometheus]
  E --> F[AMP와 Grafana]
```

## 확장 절차

운영자가 변경 내용을 검토·승인한 뒤 실행하는 예다. 이 문서 갱신 중에는 아래 명령을 실행하지 않았다.

```bash
python scripts/convert-mysql-collectors.py
./scripts/central-sync.sh publish mysql
./scripts/central-sync.sh status
```

원본에 없는 값/라벨을 생성물에 직접 추가하지 않는다. PG는 단일 병합본과 기존 버전/확장 조건을 확인한다. SQL Server는 `query_ref` 및 값 컬럼별 메트릭명을 확인한다. Oracle은 선택한 Exporter가 지원하는 형식만 사용한다. 패널·AI 액션은 자동 생성되는 것이 아니므로 [확장 워크플로](README-extension-workflow.md)의 별도 단계를 따른다.

## 최종 collector의 의미와 실행 경계

- MySQL standard는 Buffer Pool 리스트 세부와 full-scan digest를 값 컬럼별로 변환한다. nonaws 세션 수는 계측 연결을 제외하고 빈 state를 CPU로 단정하지 않지만, 기존 realtime/standard의 전체 세션 라벨 제약이 해소된 것은 아니다.
- PG는 기존 버전 분기형 체크포인터를 유지한다. legacy `pg_stat_io`는 PG16+를 요구하고 모든 grade에 포함된다. deep `pg_wait_sampling` 등의 확장 조건도 남는다.
- SQL Server Version Store 누적 KB는 `rate()`로 초당값을 계산하고 update conflict ratio는 base 분모를 적용한 값이다. nonaws Query Store plan은 숫자 크기만 수집한다.
- Oracle plan 단계는 cost/cardinality/depth 숫자이며 SQL/XML 보존 기능이 아니다. autoextend headroom은 설정상 여유이며 디스크 free 보증이 아니다. community는 `scrapeinterval` 미지원으로 Prometheus `scrape_interval`을 사용한다.
- Redis cluster는 FAIL=`fail`, PFAIL=`fail?`, handshake를 각각 정확 토큰으로 집계한다. `cluster_nodes_fail_flagged`, `cluster_nodes_pfail_flagged`, `cluster_nodes_handshake_flagged`는 상태별 개수이며 개별 노드/슬롯 매핑이 아니다.

## 기본 배포와 분리된 자료

| 자료 | 활성화 경계 |
|---|---|
| `mysql/sql-exporter/nonaws.yaml` | 생성되지만 기본 세 tier 배포 제외, 수동 연결 |
| `postgresql/optional-pg16-io-fsync.yaml` | PG16+ legacy I/O의 fsync 보강, 기본 병합 제외 |
| `postgresql/optional-pgstattuple-bloat.yaml` | 확장·권한·전체 페이지 스캔 비용 확인 후 수동 병합 |
| `postgresql/ondemand-sql/*.sql` | 수동 진단. backend memory는 조회 연결 자신의 메모리 |
| `mysql/optional-session-diagnostics.sql` | 세션 상세·GTID 수동 조회. GTID 자체는 복제 일치 판정 아님 |
| `sqlserver/optional-*-ondemand.sql` | XML/XEL 수동 조회, 권한·대상 DB·파일 비용 확인 |
| `mssql-nonaws-custom-collectors.yaml`, `sqlserver/optional-alwayson.yaml` | 별도 collector 연결 및 DMV/AG 조건 확인 |
| Oracle nonaws 두 형식 | 선택한 Exporter 형식으로 별도 연결 |
| `oracle/optional-diagnostics-pack.yaml` | 라이선스·이용 조건·권한 확인 후 opt-in. 일반 수집에 ASH 권한을 자동 부여하지 않음 |

**예외**: `postgresql-nonaws-custom-queries.yaml`은 파일명과 달리 기본 legacy 병합에 포함된다. 모든 custom이 opt-in이라는 과거 안내는 틀리다.

## 운영 검증

`mysql-sqlexporter:9399`와 `mssql-sqlexporter:9399` 등 실제 custom endpoint에서 메트릭 이름·타입·라벨·값을 확인한다. 기본 9104/4000의 연결 성공만으로 전체 custom 성공을 판정하지 않는다. 노드/DB 권한, 엔진·확장 버전, 선택 grade, 실제 query duration, 라벨 증가량을 점검한다. 무거운 조회가 포함될 수 있어 모든 custom의 부하가 경미하다고 단정하지 않는다.

코드 구조와 오프라인 검증은 실DB SQL/Exporter 실행을 대신하지 않는다. [최종 변경 경계](COLLECTOR_SYNC_NOTES_ko.md), [수집 주기](../docs/custom-metrics-3tier-interval-implementation_ko.md), [self-managed 적용](README-nonaws-custom-metrics.md), [최신 기능 목차](../docs/db-monitoring-document-index_ko.md)를 함께 읽는다.
