# AI DBOps 일일 메타데이터 수집 커버리지 (daily collectors)

대상 모듈: `ai-agent/daily/collectors.py`, `ai-agent/daily/adapters.py`, `ai-agent/daily/queries/*`
적용 범위: PRODUCTION / WORKSHOP 동일 코드(쌍둥이 파일)

## 1. 계약 (core owner 합의본)

```python
capture_target(target: dict, *, client_factory=None) -> dict
```

반환 스냅샷(최상위 키 고정, 추가 키 없음):

| 키 | 타입 | 설명 |
|---|---|---|
| `schema_version` | `1` | 스냅샷 포맷 버전 |
| `engine` | str | `mysql` / `postgresql` / `sqlserver` / `oracle` / `valkey` / `dynamodb` |
| `captured_at` | str | `%Y-%m-%dT%H:%M:%SZ` (UTC) |
| `parameters` | dict[str, JSON] | 적용 중인 비밀 아님 파라미터 값 |
| `objects` | dict[str, dict] | 안정 키 → 오브젝트 메타데이터. 모든 항목에 `scope` 필드 필수 |
| `coverage` | dict[str, {complete: bool, error?: str}] | `parameters` + 모든 오브젝트 스코프 |
| `errors` | list[str] | `"<scope>: <classification>"` 형태의 분류 문자열만 |

`target` 입력: `server_id`, `db_identifier`, `engine`, `region`, `secret_id`(dynamodb 제외 필수),
`endpoint{host,port}|None`, `timeout_seconds`(기본 60, 최대 600), `options{}`.

스코프 이름: `parameters`, `instance`, `database=<name>`, `schema=<OWNER>`, `table=<name>`.
오브젝트 스코프에는 `parameters` 를 쓰지 않는다(예약어). DB/스키마 이름에 공백·유니코드가 올 수 있다.

설정 사전 검증용 공개 API: `validate_options(engine, options) -> dict` (옵션 allowlist 검증 + 기본값 적용본 반환, 위반 시 `CaptureConfigError`).

## 2. 삭제 안전성 규칙

1. 모든 오브젝트는 `scope`를 가진다. 전일 대비 삭제 판정은 **해당 스코프가 `complete: true`일 때만** 허용된다.
2. 권한 부족 / 타임아웃 / 바이트·건수 절단 / 카탈로그 미존재는 예외를 던지지 않고 `complete: false` + `error` 분류로 기록된다. 이미 수집된 부분 결과는 보존된다.
3. 가시성 프로브(`visibility` 쿼리)로 "전체 메타데이터가 보이는 권한"을 증명하지 못하면 해당 스코프는 incomplete이다.
4. 0건 스코프는 `empty_is_provable=False` 경로에서 complete로 승격되지 않는다(권한 필터링과 실제 공백을 구분할 수 없음). Valkey ACL은 최소 `default` 사용자가 보여야 하며 0건이면 `permission_denied`로 incomplete.
5. 엔진별 부분 실패는 격리된다(예: PostgreSQL 데이터베이스 1개 실패가 나머지 DB 스코프를 오염시키지 않음).

## 3. 비밀/민감정보 처리

- 이름 기준 차단: `is_secret_name()` (password/secret/token/key/credential/auth 계열) → 값은 `<redacted:secret-name>`.
- 값 기준 차단: `sanitize_value(value, name=...)`가 접속 문자열/자격증명 패턴을 마스킹하고, **dict/list 를 키 이름을 따라 재귀 적용**한다(중첩 구조의 `password`/`api_key` 키도 가려진다). DynamoDB 태그처럼 사용자가 키 이름을 정하는 구조도 이 경로를 쓴다.
- **컬럼 DEFAULT**: `column_default(column_name, raw, options)`.
  엔진별로 DEFAULT 는 식과 날리터럴이 섞여 온다(MySQL I_S.COLUMN_DEFAULT 는 따옴표 없는 날값,
  PostgreSQL/SQL Server 는 `'literal'::type` 형태). 규칙:
  1) 비밀 계열 컬럼명 → `<redacted:secret-name:sha256=…>`
  2) 안전 식 allowlist(`NULL`/숫자/`TRUE`/`FALSE`/`CURRENT_TIMESTAMP(n)`/`now()`/`sysdate`/`getdate()`/`uuid()` 등) → 평문 유지
  3) 그 외 모든 DEFAULT → `<expr:sha256=…>` (평문 리터럴 미저장, 변경 탐지는 지문으로 유지)
  **`include_masked_definitions` 와 무관하게** 안전식 밖 DEFAULT 는 지문만 남긴다. 인용 리터럴을 지워도 남은 날문자열이 안전하다는 증명이 되지 않기 때문이다(마스킹 옵트인은 뷰/루틴 본문에만 적용).
- DDL/정의문: 기본은 **해시 전용**(`definition_sha256`). 구조 비교가 필요한 인덱스/제약은 리터럴 마스킹본(`definition_masked`, 리터럴은 `?`로 치환)만 저장. 루틴 본문 원문은 `options.include_masked_definitions=True`를 명시해야 포함된다.
- 수집하지 않는 것: 비밀번호·인증 해시(`ACL GETUSER` passwords → `password_count`만), 업무 데이터 행, Redis 키 스캔, DynamoDB 아이템.
- 잔존 한계(정직한 고지): 비밀 식별은 **어휘적(이름/패턴 기반)** 이다. 비밀 계열 이름이 아닌 컬럼/파라미터에 담긴 날문자열 비밀은 이름으로 구분할 수 없다. DEFAULT 는 위 3)번 규칙으로 전부 지문화해 평문 유출을 막지만, `parameters` 등 일반 메타데이터 문자열 값은 이름·패턴에 걸리지 않으면 평문으로 남을 수 있다. 또한 지문은 sha256 앞 16자리 무가공 해시이므로 **엔트로피가 낮은 값(짧은 기본값)은 역추정 가능**하다. 지문은 변경 탐지용이며 비밀 보관용이 아니다.
- 오류 메시지는 드라이버 원문을 노출하지 않고 `adapters.classify()`의 분류 문자열만 쓴다:
  `auth_failed`, `tls_error`, `timeout`, `permission_denied`, `catalog_unavailable`, `connect_failed`, `driver_error`.

## 4. 엔진별 수집 범위

### MySQL
- 파라미터: `SHOW GLOBAL VARIABLES` (저장 전 sanitize)
- 오브젝트: 스키마, 테이블/뷰, 컬럼, 인덱스, 제약·외래키, 파티션, 트리거, 루틴, 이벤트, 사용자/권한(`SHOW GRANTS` 메타), 플러그인
- `information_schema.TABLES` 투영은 MySQL 8.0 업스트림 정의(`sql/dd/impl/system_views/tables.h`)에 존재하는 컬럼만 사용한다. `TABLESPACE_NAME` 은 `TABLES` 에 없고 `PARTITIONS`/`FILES` 에만 있으므로 수집하지 않는다(테스트로 회귀 고정).
- 가시성: `SHOW GRANTS FOR CURRENT_USER`
- 타임아웃: 세션 `MAX_EXECUTION_TIME` (SELECT 대상 서버측 취소)

### PostgreSQL
- 파라미터: `pg_settings` (source/unit 포함)
- 오브젝트: 데이터베이스, 스키마, 릴레이션/컬럼/인덱스, 제약, 시퀀스, 뷰·루틴(해시), 확장, 롤/권한, 퍼블리케이션·서브스크립션 메타
- 카탈로그는 `pg_catalog`만 사용(information_schema는 권한 필터링되어 삭제 오판 위험)
- 가시성: superuser / `pg_read_all_settings` / `pg_read_all_stats` 프로브 → 미보유 시 `parameters` incomplete
- `options.databases` 로 명시된 DB만 접속, 블라인드 크로스 DB 스캔 없음

### SQL Server
- 파라미터: `sys.configurations`, `sys.dm_os_sys_info` 일부
- 오브젝트: 데이터베이스/파일, 스키마, 테이블·뷰, 컬럼, 인덱스, 제약, 루틴(해시), 로그인/사용자/롤 멤버십, 서버 기능 플래그
- 3부 이름 `{db}` 플레이스홀더로 명시 DB만 조회
- 가시성: `IS_SRVROLEMEMBER`, `HAS_PERMS_BY_NAME`

### Oracle
- 파라미터: `v$parameter` (dictionary)
- 오브젝트: 스키마(owner), 테이블/뷰, 컬럼, 인덱스, 제약, 파티션, 시퀀스, 패키지·프로시저(해시), 사용자/롤/권한, 테이블스페이스
- 바인드는 `:owner`만 사용(문자열 결합 금지), `options.schemas` 필수적으로 범위 한정
- 가시성: `session_privs UNION session_roles`

### Valkey / Redis
- `valkey_source="redis_protocol"`(기본): `CONFIG GET`은 **75개 allowlist 파라미터만** 개별 조회(`*` 금지), `INFO` 섹션 4개, `ACL LIST`/`ACL GETUSER` 메타(해시 제외), `MODULE LIST`
- `valkey_source="elasticache"`: 컨트롤플레인 `DescribeCacheClusters` / `DescribeReplicationGroups` / `DescribeCacheParameters` / `DescribeUsers` / `DescribeUserGroups`
- 관리형에서 `CONFIG`가 막혀 결과가 0건이면 `permission_denied` + elasticache 경로 안내로 incomplete
- 키스페이스 스캔 명령(`KEYS`/`SCAN`/`GET` 등) 미사용

### DynamoDB
- `ListTables`, `DescribeTable`, `DescribeTimeToLive`, `DescribeContinuousBackups`(옵션), `ListTagsOfResource`(옵션), `DescribeLimits`
- **멤버십 오브젝트**: `options.tables` 미지정(발굴 경로)에서 `ListTables` 가 **완전히** 성공한 경우에만 `instance` 스코프에 테이블 1건당 `catalog_table:<name>` (`kind: table_membership`, 필드는 `name` 뿐)을 남긴다. 테이블 삭제가 `removed` 키로 **정확한 이름**과 함께 드러나게 하기 위한 것이며(목록 1건이면 리더측 문자열 절단으로 이름이 가려질 수 있다), 테이블 상세는 그대로 `table=<name>` 스코프에 남는다.
- 열거가 절단(`dynamodb_max_tables` 초과)되거나 거부되면 멤버십을 만들지 않고 `instance` 스코프를 incomplete 로 둔다. 오브젝트 상한(`max_objects_per_scope`)을 넘으면 budget 이 `truncated` 로 끊어 역시 incomplete 가 된다. **불완전 열거는 어떤 경우에도 삭제 근거가 되지 않는다.**
- `options.tables` 를 명시한 경로는 사용자가 목록을 고정했으므로 멤버십을 만들지 않는다. 테이블이 삭제되면 `DescribeTable` 이 실패해 해당 스코프가 incomplete 가 되고(= 안전한 skip) 삭제로 보고되지 않는다.
- `Scan` / `Query` / `GetItem` 미사용
- `options.dynamodb_max_tables`(기본 200) 초과 시 incomplete

## 5. 옵션 (allowlist, 미지의 키는 `CaptureConfigError`)

`databases`, `schemas`, `tables`, `max_databases`(50), `max_objects_per_scope`(5000),
`max_rows_per_query`(20000), `max_bytes`(5,000,000), `max_definition_chars`(2000),
`include_masked_definitions`(False), `include_routine_source`(True),
`tls_required`(True), `tls_ca_bundle`, `odbc_driver`, `service_name`, `wallet_location`,
`parameters_database`, `valkey_source`, `elasticache_cluster_id`,
`elasticache_replication_group_id`, `dynamodb_include_tags`(False),
`dynamodb_include_continuous_backups`(True), `dynamodb_max_tables`(200).

## 6. 접속·안전장치 (adapters.py)

- 자격증명은 `target["secret_id"]` → Secrets Manager 참조만 사용(평문 설정 금지)
- 엔드포인트 불일치 fail-closed, TLS는 기본 필수이며 `options.tls_ca_bundle` 없으면 접속 거부
- 쿼리는 읽기 전용 검증을 통과한 블록만 실행: `SELECT`/`WITH`/`SHOW` 시작, `;` 금지, DDL/DML 키워드 금지
- 데드라인(`_Deadline`)은 **협조적 마감시한**이다. 하드 보장이 아니며, 만료 후에는 새 쿼리/새 페이지를 시작하지 않는다(쿼리 루프와 ElastiCache/DynamoDB 페이지네이션 루프에 `set_deadline` 훅 전달). 이미 전송된 개별 호출은 드라이버/boto3 타임아웃(`timeout_seconds`)으로만 끊기므로 **capture 1회(및 tick 1회) 전체 소요에 대해 증명된 상한은 없다**: DNS 해석, TCP/TLS 연결, 소켓 read 와 재시도(`retries={"max_attempts": 2}`), 쿼리마다 반복되는 타임아웃, 스냅샷 I/O 가 누적될 수 있다. 상한이 필요하면 프로세스/스케줄러 수준의 외부 타임아웃으로 강제해야 한다.
- 스코프별 오브젝트 상한 + 전역 바이트 상한(`_Budget`)
- SQL Server는 `pyodbc.drivers()`에 지정 드라이버가 없으면 fail-closed

## 7. 오프라인 테스트

`ai-agent/tests/test_daily_collectors.py` — 61 케이스, 실제 DB/AWS 호출 없이 `client_factory` 주입 가짜 클라이언트로 검증.
전체/부분/오류/비밀 처리 4계열을 엔진별로 커버하며, 수집기 모듈이 파일 쓰기를 하지 않는다는 점도 검사한다.

실행:

```
cd ai-agent && python -m unittest tests.test_daily_collectors
```

## 7-1. 오프라인 통합 프로브(리포 외부)

`integration_probe.py` — 리포에 넣지 않는 증거용 스크립트(작업자 PC에만 있다).
엔진 6종에 대해 `capture_target(가짜 클라이언트)` → `engine.validate_snapshot` → (SnapshotStore 대역: JSON 직렬화 + sha256) → `engine.compare` / `engine.changes_notice` 를 Service.do_compare 와 동일 순서로 호출한다.
검증 항목: 계약 통과, complete 스코프 전수 비교, 전일 대비 변경 탐지(6종 모두 `changed: true`), 권한 거부로 incomplete 가 된 스코프가 `skipped(reason=incomplete_current)` 로 빠지고 **삭제로 보고되지 않음**, 리더측 `Redactor` 적용 후 통지에 비밀 평문 부재.
로그: `integration-probe-production.log`, `integration-probe-workshop.log` (둘 다 FAILURES: 0). Service 본체는 S3/SNS 런타임이 필요해 호출하지 않는다(클라우드 호출 금지).

## 8. 의존성

`pymysql>=1.1.0`, `psycopg2-binary>=2.9.9`, `oracledb>=2.0.0`, `redis>=5.0.0`, `boto3>=1.42.0`
(SQL Server 경로만 `pyodbc>=5.1.0` + `msodbcsql18`/`unixodbc`, 선택 레이어)

추가 IAM: `dynamodb:ListTables`, `dynamodb:DescribeLimits`,
`elasticache:DescribeCacheClusters/DescribeReplicationGroups/DescribeCacheParameters/DescribeUsers/DescribeUserGroups`
(기존 Describe 권한 외 신규 분량). 수집기 자체는 rds/s3/kms/sns/bedrock 호출을 하지 않는다.
