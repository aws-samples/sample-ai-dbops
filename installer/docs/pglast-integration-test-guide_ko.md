# PY-C1/C2 pglast 로컬 통합 테스트 가이드

**목적**: 실 DB·AWS 없이 로컬에서 validate_single_read_query(SQL 안전성 검증)의 실제 pglast 파싱을 검증한다. 정상 SELECT는 통과하고, 우회 시도(다중 statement·비-SELECT·SELECT INTO·CTE DML·부작용 함수·중첩 구조)는 차단되며, pglast 미설치 시 fail-closed로 거부되는지 확인한다.

**대상 파일**: 양 repo ai-agent/security/sql_validator.py + 테스트 ai-agent/tests/test_sql_validator_integration.py

> 이 테스트는 SQL을 **파싱/검증만** 한다. 어떤 쿼리도 DB에서 실행하지 않으므로 실 DB가 필요 없다. Lambda 런타임과 동일한 로직을 로컬에서 그대로 돌리는 것이다.

---

## 0. 중요 — pglast 는 Aurora 서버 extension 이 아니다

흔한 오해: "pglast 를 Aurora PostgreSQL 에서 못 쓰지 않나?" → **Aurora 에 설치하는 것이 아니다.**

| 구분 | pg_wait_sampling / pageinspect 등 | **pglast** |
|------|-----------------------------------|------------|
| 정체 | Aurora **서버에 CREATE EXTENSION** 하는 확장 | libpg_query(PostgreSQL 파서)의 **Python 래퍼 라이브러리** |
| 설치 위치 | DB 서버(shared_preload_libraries) | **AI Agent(Lambda) 런타임** (requirements → Lambda Layer) |
| Aurora 제약 | 일부 extension 은 Aurora 커스터마이즈 제한으로 미지원 | **무관** — DB 에 붙지 않음 |
| 동작 | DB 내부에서 실행 | Lambda 메모리에서 SQL 문자열을 **파싱만** (DB 통신 없음) |

동작 위치:
```
AI Agent(Lambda, Python)                 Aurora PostgreSQL
  validate_single_read_query
    -> pglast.parse_sql(sql)   ← 여기(메모리)에서만 파싱, DB 안 붙음
    -> safe=True 면 psycopg2 로 EXPLAIN 전송 ───→ (여기서 처음 DB 접속)
```
즉 pglast 는 **EXPLAIN 을 보내기 전에 "이 SQL 이 단일 읽기 쿼리인가"를 Agent 가 스스로 판정**하는 용도다. Aurora 가 PostgreSQL/MySQL/SQL Server 중 무엇이든, Aurora 설정과 무관하게 Agent 쪽에서만 돈다. (단 EXPLAIN 검증 로직 자체는 PostgreSQL 경로 대상이다.)

### 0-1. 그래서 진짜 확인할 것 = Lambda Layer 에 x86_64 wheel 로 들어갔는가
pglast 는 네이티브 확장(.so)이라 **Lambda(x86_64 Amazon Linux)용 wheel 로 빌드**되어 Layer 에 포함돼야 import 된다.
- deploy.sh 의 Layer 빌드는 **2단계**다: ① 네이티브 패키지(pglast/psycopg2/pyodbc/numpy 등)를 `--platform manylinux2014_x86_64 --only-binary=:all:` 로 x86_64 wheel 설치, ② 순수 Python 패키지 일반 설치. 빌드 끝에 `ls .../pglast*` 로 포함 여부를 검증하고 없으면 중단한다.
- **CloudShell(x86_64 Linux)에서 배포 권장** — 빌드 머신 아키텍처가 Lambda 와 일치해야 한다.
- Layer 에 pglast 가 없으면 Agent 는 fail-closed 로 **모든 SQL 검증을 거부**(EXPLAIN 전부 차단)하므로, 조용히 통과하는 사고는 없지만 진단이 멈춘다. 그래서 빌드 검증을 넣었다.

---

## 1. 전제 조건

- Python 3.9+ (작업 PC에 설치됨 - py 런처 사용 가능)
- pglast>=5.0 - requirements.txt에 이미 포함되어 있으나, 로컬 테스트용으로 별도 설치 필요
- (선택) pytest - 없으면 standalone 모드로 실행 가능

### pglast 설치 주의
pglast는 libpg_query(PostgreSQL C 파서)를 포함하는 네이티브 확장이다. 플랫폼별 wheel이 제공된다.

- **Linux(CloudShell/EC2)**: pip install pglast - manylinux wheel 자동 설치, 가장 간단.
- **Windows**: pglast는 Windows wheel 지원이 제한적일 수 있다. 설치 실패 시 WSL2(Ubuntu) 또는 CloudShell(x86_64 Linux)에서 실행 권장.
- Lambda 배포 아티팩트는 CloudShell(x86_64 Linux)에서 빌드하므로, **로컬 통합 테스트도 CloudShell에서 수행하는 것을 권장**한다(런타임 환경과 일치).

```bash
# CloudShell 또는 Linux
cd ai-agent
python3 -m pip install --user pglast pytest
```

---

## 2. 실행 방법

### 2-1. pytest 사용 (권장)
```bash
cd ai-agent
python3 -m pytest tests/test_sql_validator_integration.py -v
```
기대 결과: test_safe_cases_pass(8건) + test_unsafe_cases_blocked(24건) 전부 PASS. test_fail_closed_without_parser는 pglast 설치 시 skip.

### 2-2. pytest 없이 standalone
```bash
cd ai-agent
python3 tests/test_sql_validator_integration.py
```
기대 출력(설치 시): "결과: 32/32 통과, 0 실패", 종료 코드 0.

### 2-3. pglast 미설치 환경(fail-closed 확인)
pglast를 설치하지 않은 상태로 실행하면:
```
[pglast 미설치] fail-closed: OK -> {'safe': False, 'reason': 'sql_parser_unavailable_fail_closed'}
```
-> 정상 SQL(SELECT 1)조차 거부됨을 확인(안전측 폐쇄). 이 경우 통과/차단 케이스 검증은 skip되므로, **반드시 pglast 설치 후 2-1/2-2로 전체 검증**해야 PY-C1/C2 라이브 항목이 닫힌다.

---

## 3. 검증 케이스 (테스트에 포함)

### 통과해야 하는 정상 SELECT (8건)
- SELECT 1
- SELECT * FROM pg_stat_activity WHERE state = 'active'
- 집계/인터벌: SELECT count(*) FROM orders WHERE created_at > now() - interval '1 day'
- CTE: WITH recent AS (SELECT ...) SELECT * FROM recent
- JOIN, ORDER BY/LIMIT, coalesce/sum
- 리터럴 안에 ;·-- 가 있어도 단일 SELECT이면 통과: SELECT 'a;b--c' AS lit

### 차단해야 하는 우회 시도 (24건)
| 분류 | 예시 | reason |
|------|------|--------|
| 다중 statement | SELECT '--probe'; SELECT 2 / SELECT 1; DROP TABLE t | multiple_or_zero_statements |
| 비-SELECT | UPDATE/DELETE/INSERT/TRUNCATE/CREATE | not_a_select |
| SELECT INTO | SELECT * INTO new_t FROM old_t | select_into_creates_table |
| CTE 내부 DML | WITH d AS (DELETE ... RETURNING) SELECT ... | data_modifying_node |
| 부작용 함수(정확) | pg_notify / pg_sleep / pg_read_file / nextval / set_config | sideeffect_function |
| 부작용 함수(접두) | pg_advisory_lock / pg_try_advisory_lock_shared / pg_advisory_xact_lock / dblink | sideeffect_function |
| 중첩 구조 내부 | SELECT * FROM (SELECT pg_sleep(1)) s / (VALUES (pg_notify(...))) | sideeffect_function |
| 문법 오류 | SELECT FROM WHERE | parse_error |
| 빈 입력 | "" / "   " | empty_sql |

> **핵심 회귀 케이스**: SELECT '--probe'; SELECT 2 - 과거 정규식 방식은 리터럴 안의 -- 를 주석으로 먼저 지워 단일문으로 오판했다. pglast는 2개 statement로 정확히 파싱해 거부한다.

---

## 4. 두 repo 동일 적용
- AWS_AI_DBOPS_WORKSHOP/ai-agent/tests/test_sql_validator_integration.py
- AWS_AI_DBOPS_PRODUCTION/ai-agent/tests/test_sql_validator_integration.py
- 두 파일은 내용이 동일하며, 각자 ../security/sql_validator.py를 경로 독립적으로 로드한다.

## 5. CI 연계(선택)
GitHub Actions 등에서 Linux 러너에 pip install pglast pytest 후 위 pytest를 돌리면, PY-C1/C2 안전성 회귀를 자동 감시할 수 있다. (실 DB 불필요하므로 CI에 적합)

---

## 6. 완료 판정
- pglast 설치 환경에서 pytest 32건 전부 PASS -> **PY-C1/C2 라이브(로컬 통합) 검증 완료**.
- 이 테스트는 SQL 파싱 계층만 검증한다. EXPLAIN/EXPLAIN ANALYZE가 실제 DB에서 read-only로 동작하는지, Lambda에서 pglast가 로드되는지는 별도 CloudShell 배포 검증 항목이다.
