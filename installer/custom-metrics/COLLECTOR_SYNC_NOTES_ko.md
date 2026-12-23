# 모니터링 매트릭스와 수집 코드 동기화: 적용 경계

이번 변경은 메트릭 정의와 Exporter 입력 형식을 정리한 것이다. Git 반영은 배포나 실제 DB 수집 성공을 의미하지 않는다.
기능 비교표의 수집 가능 여부와 기본 배포에서 자동 실행되는 범위도 다르다.

## 기본 원칙

- Exporter 기본/확장 수집으로 의미·단위·차원이 동등한 지표를 얻을 수 있으면 그 경로를 우선한다.
- CloudWatch 고유 지표와 Custom 보완 지표를 분리한다. self-managed 스냅샷/누적 통계는 PI AAS와 동등한 데이터가 아니다.
- SQL 원문, 세션 ID, 실행계획 XML 등 상세 증거는 이번 신규 상시수집에서 분리했다. 필요할 때 수동 조회하며 Prometheus 라벨로 저장하지 않는다.
- opt-in 파일은 제공만 한다. DB 권한 부여, 확장 설치, 라이선스 동의, 배포 활성화를 자동으로 수행하지 않는다.

## 엔진별 변경

### MySQL

- `mysql/standard.yaml`의 원본 정의와 `mysql/sql-exporter/standard.yaml`의 실제 sql_exporter 설정을 맞췄다. Buffer Pool 세부 값과 풀스캔 다이제스트의 라벨/값 컬럼을 모두 변환한다.
- 공식 mysqld_exporter는 임의의 커스텀 쿼리 파일을 직접 읽지 않는다. self-managed 원본 `mysql-nonaws-custom-queries.yaml`은 `mysql/sql-exporter/nonaws.yaml`로 변환해 사용할 수 있다.
- 변환은 `python scripts/convert-mysql-collectors.py`로 재현한다. nonaws 파일 생성만으로 배포에 연결되지는 않는다. 기존 tier 배포는 realtime/standard/deep만 읽는다.
- self-managed 수집은 계측용 현재 연결을 제외한다. 빈 Processlist 상태를 CPU 사용의 증거로 해석하지 않는다. 진행 중 wait는 `END_EVENT_ID IS NULL`로 구분한다.
- 메모리 바이트는 Performance Schema의 숫자 컬럼을 사용한다. INNODB_METRICS에 없는 이름이나 사람이 읽는 KiB 문자열을 바이트로 내보내지 않는다.
- 세션별 Wait/SQL/메모리와 GTID 스냅샷은 `mysql/optional-session-diagnostics.sql`의 수동 조회로 분리했다. GTID 출력 자체는 복제 일치 판정이 아니다.
- 데드락 카운터(올바른 lock_deadlocks 소스)와 InnoDB 트랜잭션 상태분포(저비용)는 `mysql/optional-deadlock-and-locking-diagnostics.sql`로, 테이블별 버퍼풀 페이지 분포(고비용 innodb_buffer_page 전체 스캔, PROCESS 권한 필요)는 별도 파일 `mysql/optional-buffer-pool-by-table-diagnostics.sql`로 분리했다(own-mysql-audit-20261015 근거, D=기본 비활성·opt-in, 2026-10-15 리드 피드백 반영: 저비용/고비용을 한 파일에 섞지 않음, 각 쿼리는 개별 선택 실행 가능). LIMIT은 반환 행 수만 제한하며 전체 버퍼풀 스캔 비용 자체를 줄이지 않고, MAX_EXECUTION_TIME은 best-effort 힌트일 뿐 보장된 중단이 아니다. 어떤 scrape tier(realtime/standard/deep.yaml)에도 자동 로드되지 않는다.

### PostgreSQL

- legacy와 tier 파일은 `scripts/build-pg-queries.py`가 하나의 입력으로 합친다. 중복된 DB 카운터와 무조건 실행되는 PG17 전용 체크포인터 추가 쿼리를 제거했다.
- 기존 버전 분기형 체크포인터 쿼리를 유지한다. 새 PG16 I/O 세부 및 pgstattuple은 버전/확장/비용 확인 후 opt-in으로 사용한다.
- 신규 세션 원문과 백엔드 메모리 진단은 기본 tier에서 분리했다. `postgresql/ondemand-sql/`의 SELECT 파일은 수동 진단 전용이다. 백엔드 메모리 뷰는 조회하는 연결 자신의 메모리만 보여준다.
- `postgresql/optional-pg16-io-fsync.yaml`은 PG16+에서만, `postgresql/optional-pgstattuple-bloat.yaml`은 확장·권한·스캔 비용을 확인한 뒤에만 명시적으로 병합한다. 두 파일 모두 기본 빌드·배포 경로에 연결되지 않는다.
- 이 수정은 기존 전체 PostgreSQL 쿼리의 모든 버전 호환성을 보증하지 않는다. 기존 확장(pg_stat_statements, pg_wait_sampling 등) 요구조건도 별도로 확인해야 한다.

### SQL Server

- 하나의 sql_exporter 파일 안에서 `queries`와 `metrics`를 올바른 위치에 정의한다. 다중 값은 각 값 컬럼별 메트릭으로 매핑한다.
- Version Store 생성/정리량은 누적 카운터로 노출하며 초당값은 `rate()`로 계산한다. Update conflict ratio는 대응하는 base 카운터로 나눈다.
- Query Store 플랜은 숫자 크기만 상시수집한다. XML 원문은 `sqlserver/optional-queryplan-xml-ondemand.sql`에서 대상 DB별로 조회한다.
- 데드락 XEL 파일 파싱은 `sqlserver/optional-deadlock-xel-ondemand.sql`로 분리했다. 피해자는 victim-list로 판단하며 나머지를 승자로 단정하지 않는다. 파일 읽기 비용과 접근 권한을 사전 확인한다.

### Oracle

- community/official 형식 모두 단일 YAML의 metrics 목록을 유지한다. WORKSHOP community `oracle/standard.yaml`에 기존부터 활성화되어 있던 `scrapeinterval` 3개는 community Exporter의 미지원 필드여서 이번 동기화에서 주석으로 돌리고, WORKSHOP 고유 SQL 주석 2줄은 유지했다. community 수집 주기는 Prometheus `scrape_interval`로 설정한다.
- 신규 SQL plan 단계는 수치 메트릭이며 SQL/계획 원문 보존 기능이 아니다. 라벨 유일성과 반환량을 제한한다.
- 데이터파일 autoextend 설정은 실제 디스크 여유 공간의 보증이 아니다.
- self-managed는 community `oracle-nonaws-custom-metrics.yaml` 또는 공식 `oracle/official/nonaws.yaml`을 환경의 Exporter에 맞춰 선택한다. 두 파일 모두 기본 tier 배포에는 포함되지 않는다. 기존 다중 YAML/미지원 형식은 community 단일 metrics 문서로 교정했다.
- self-managed 일반 수집과 ASH의 Diagnostics Pack 라이선스 경계를 분리한다. ASH는 `oracle/optional-diagnostics-pack.yaml`에서 권한뿐 아니라 해당 환경의 라이선스와 이용 조건을 확인한 뒤 opt-in해야 한다.

### Redis / Valkey

- CLUSTER NODES의 `fail`(FAIL), `fail?`(PFAIL), `handshake`를 쉼표로 나뉜 정확한 토큰으로 집계한다. PFAIL을 FAIL에 섞어 세지 않는다.
- 출력은 상태별 노드 개수다. 개별 노드 ID/슬롯 매핑 수집을 의미하지 않는다.
- 비클러스터, 명령 거부, 노드 수 상한에서는 기존 보호 동작을 유지한다.

## 오프라인 검증 재현

저장소 루트에서 실행한다. PyYAML이 필요하며 Lua fixture 테스트에는 lupa가 필요하다.

```powershell
python scripts/tests/test_collector_matrix_sync.py
python scripts/tests/test_redis_lua_metrics.py
python scripts/tests/pg_gap_metrics_test.py
python scripts/tests/validate_ss_oracle_metrics.py
```

검증 범위: YAML 중복 키, 실제 Exporter 설정 구조, query_ref 및 라벨/값 연결, MySQL 원본/생성물 일치, PostgreSQL 병합, Oracle 라이선스 분리, Redis Lua mock 실행.
검증 제외: 실제 DB에서 SQL 실행, Exporter 바이너리 실행, AWS/Kubernetes 배포, 장애 재현, 권한·라이선스 적합성 판단, 수집 부하/비용 측정.

기존 `docs/`의 미커밋 문서는 이번 수집기 후속 커밋에 포함하지 않는다.
