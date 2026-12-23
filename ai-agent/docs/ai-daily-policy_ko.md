# AI DBOps 일일 변경점검(daily) 정책 및 운영 절차

작성: 2026-10-18. 범위: 확정된 daily 운영 6항목의 결정형 구현. **실제 AWS 배포·DB 접속·Git push는 수행하지 않았다.**

daily는 LLM을 호출하지 않는다. T1 트리거·교차검증과 독립적으로 동작하며, 지정 시각에 DB 파라미터와 DB 오브젝트 목록을 수집해 전일 스냅샷과 비교하고 변경점만 통지한다.

## 1. 처리 경로

```mermaid
flowchart LR
  A[서버별 지정 지역시각 도달] --> B[claimed: 저널에 당일 1회 선점]
  B --> C[capture: 파라미터·오브젝트 수집]
  C --> D[SSE-KMS S3 스냅샷 저장]
  D --> E[compare: 전일 성공 스냅샷과 scope별 비교]
  E --> F[outbox 적재 + report 저장]
  F --> G[SNS 통지 재시도 발송]
  D --> H[retention 경과 스냅샷 제한 삭제]
```

수집 구현(`daily/collectors.py`)과 자격증명 어댑터(`daily/adapters.py`)는 별도 담당이며, 본 문서 범위는 스케줄러·비교·저장·통지 정책이다. 스냅샷 암호화 객체가 유일한 비교 원본(source of truth)이고, 평문 사본을 디스크에 남기지 않는다.

## 2. 확정 정책

| 항목 | 구현 |
|---|---|
| 활성화 단위 | 서버별 `enabled`. 운영 등급·T1 활성 여부와 독립 |
| 실행 시각 | 서버별 `timezone`(IANA) + `run_at`(HH:MM) **명시 필수**. 암묵 기본 대상·기본 시각 없음 |
| DST | 존재하지 않는 시각은 설정 오류(`daily_schedule_invalid`), 중복 시각은 fold=0 |
| 첫 실행 | 비교 대상이 없으면 기준선만 저장하고 **변경 통지를 만들지 않는다**(`daily_baseline`, 기록만) |
| 비교 대상 | 전일(지역일) 성공 스냅샷. 없으면 **마지막 성공 스냅샷**, 양쪽 실제 날짜를 통지에 명시 |
| 부분 수집 | scope별 `coverage.complete`가 양쪽 모두 true인 scope만 비교. 불완전·판독불가 scope는 **삭제로 추정하지 않고** 비교를 건너뛰고 별도 고지 |
| 저장 | S3 SSE-KMS, `kms_key_arn`·`bucket` 명시 필수. put/get 모두 암호화·키 일치·digest 검증 |
| 보존 | 기본 30일, 설정 가능. 삭제는 1회 실행당 `max_deletes_per_run`(기본 50) 상한, 현재 키 보호 |
| 수명주기 | 버킷 lifecycle API를 **원격에서 호출하지 않는다**. 버저닝 버킷은 경고만 |
| 중복 방지 | 서버+대상일 기준 1회. 저널 lease 기반 소유권, 터미널 상태는 재선점 불가 |
| 재시작 | 같은 지역일에 한해 1회 catch-up. 지난 날짜로 선점된 실행은 **과거 날짜로 새 수집을 하지 않고** `daily_run_missed` 처리 |
| 통지 | 변경은 SNS 발송, 무변경·기준선은 저널 기록만, 실패는 별도 종류로 발송 |
| 재시도 | outbox가 발송 성공까지 보관. 재수집 없이 발송만 재시도, `max_notify_attempts` 초과 시 exhausted |
| 비밀정보 | 리더 측 이름 패턴 마스킹 + 허용목록, 값 스크럽·길이 절단. 원본 payload를 로그에 쓰지 않는다 |
| 로그 | 실패 로그는 **예외 타입만** 기록한다(메시지·traceback 미기록). 설정 로드/리로드 실패도 타입만 알리며, 상세는 운영자가 `validate-config` 로 로컬에서 본다. 통지·저널의 원인 문자열은 패턴 스크럽을 거치지만 임의의 비밀값까지 보장하지는 않는다 |

비교는 scope 단위다. `parameters` scope와 각 오브젝트 scope가 서로 독립적으로 완전성을 판정받고, 한 scope의 수집 실패가 다른 scope의 변경 통지를 막지 않는다. 통지 항목 수는 `max_changes_per_notice`로 제한되며 잘린 개수는 `omitted_count`로만 표시한다. **잘린 항목 자체는 저널에 저장하지 않는다**(저널에는 요약·스냅샷 키·digest만 남는다). 전체 diff가 필요하면 두 암호화 스냅샷 객체를 직접 비교해야 한다.

commit은 단일 `BEGIN IMMEDIATE` 트랜잭션에서 phase·본문·스냅샷 색인·outbox·notice·report를 함께 기록한다. 중간 실패 시 부분 반영이 남지 않는다.

## 3. 설정 파일

`config/ai-daily.yaml` 하나만 사용한다. **기본 `enabled: false` + `servers: []`** 이며 임의 운영값을 자동 적용하지 않는다.

```yaml
enabled: false
servers: []
#  - server_id: prod-mysql-1
#    enabled: true
#    engine: mysql            # mysql|postgresql|sqlserver|oracle|valkey|dynamodb
#    region: ap-northeast-2
#    db_identifier: prod-mysql-1
#    secret_id: dbops/prod-mysql-1   # dynamodb 제외 필수
#    timezone: Asia/Seoul
#    run_at: "03:10"
storage:
  bucket: ""
  prefix: "daily"
  kms_key_arn: ""
  retention_days: 30
  max_deletes_per_run: 50
notifications:
  topic_arn: ""
```

`validate-config`는 설정 형식 검증 외에 서버별 `options` 이름을 수집기 allowlist와 교차확인한다(`options_checked`, `option_errors`). 오타 옵션은 예정 시각의 수집 실패가 아니라 배포 검증 단계에서 `valid:false`와 종료코드 2로 드러난다. 수집기 모듈을 import할 수 없는 이미지에서는 통과가 아니라 `options_checked:false`로 보고한다.

스코프 문자열은 수집기 형식(`parameters`, `instance`, `database=<name>`, `schema=<OWNER>`, `table=<name>`)을 그대로 받는다. 제어문자·앞뒤 공백·256자 초과만 거부한다.

서버가 하나라도 있거나 `enabled: true`이면 `storage.bucket`, `storage.kms_key_arn`, `notifications.topic_arn`이 모두 필수다. `lease_seconds`는 `max(timeout_seconds) + 300` 이상이어야 한다. 환경변수(`DAILY_STATE_DIR`, `DAILY_SNAPSHOT_BUCKET/PREFIX/KMS_KEY_ARN`, `REPORT_TOPIC_ARN`)는 **교차확인 전용**이며 설정값의 대체 기본값이 아니다. 불일치하면 기동을 중단한다.

## 4. 통지 종류

| 종류 | 발송 | 의미 |
|---|---|---|
| `daily_changes` | SNS | 파라미터·오브젝트 변경 발생 |
| `daily_no_change` | 기록 | 변경 없음 |
| `daily_baseline` | 기록 | 첫 기준선 저장 |
| `daily_capture_incomplete` | SNS | 일부 scope 수집 불완전, 해당 scope 비교 보류 |
| `daily_baseline_gap` | SNS | 기준선 부재·판독불가·보존만료로 비교 불가 |
| `daily_capture_failed` / `daily_storage_failed` / `daily_compare_failed` | SNS | 단계별 실패 |
| `daily_run_missed` | SNS | 지난 날짜 선점 실행 폐기 |
| `daily_retention_failed` / `daily_retention_versioned` | SNS | 보존 삭제 실패 / 버저닝 버킷 경고 |
| `daily_schedule_invalid` / `daily_config_invalid` / `daily_state_capacity` | SNS | 설정·디스크 이상 |

## 5. 운영 명령

AWS·DB 호출이 없는 명령(`ai-agent` 디렉터리). 설정 검증과 로컬 저널 관리 명령이다. 조회 외 admin 옵션은 로컬 상태를 변경하므로 서비스 중지 확인이 필요하다:

```bash
python3 -m daily.service validate-config --config config   # 수집기 옵션 교차확인은 import 만, 호출 없음
python3 -m daily.admin --state /state --server <server_id>  # 저널 조회
python3 -m daily.admin --state /state --server <server_id> --retry-notices --ack-service-stopped
python3 -m daily.admin --state /state --server <server_id> --target-date <YYYY-MM-DD> \
  --reopen-recapture --ack-service-stopped
```

**실제 수집·저장·발송을 수행하는 명령(운영 영향 있음, 오프라인 점검 아님):**

```bash
python3 -m daily.service run --config config --once
```

`--once` 는 pass 를 1회 실행한다. 대상 시각이 지났다면 **DB 접속·S3 PutObject/GetObject·SNS Publish·보존 삭제가 실제로 일어나고 그 서버의 당일 1회 실행을 소비한다.** 승인된 환경에서만 실행한다.

`daily.admin`은 서비스와 같은 `process.lock`을 비차단으로 잡으므로 서비스 가동 중에는 실행되지 않는다. 상태 변경은 `--ack-service-stopped` 확인이 필수이고, 재수집 재개는 기록된 날짜 1건만 `claimed`로 되돌린다.

프로세스는 `$DAILY_STATE_DIR/process.lock` flock으로 단일 인스턴스를 보장하고, **tick 1회가 끝날 때만** `heartbeat`를 갱신한다. readiness는 "지난 tick을 끝냈다"는 신호이며 **livenessProbe가 없으므로 readiness 실패로 Pod가 재시작되지 않는다** — 효과는 NotReady 표시뿐이다. 수집 마감은 협조적이고(새 호출을 시작하지 않을 뿐) 서버측 쿼리는 취소되지 않으며 드라이버·botocore 재시도가 더해지므로 **tick 소요시간의 증명된 상한은 없다**. 따라서 한 인스턴스의 대상 수는 공식이 아니라 **실측 end-to-end tick 지연**으로 정하고, `heartbeat` 경과시간을 **독립 지표로 경보**한다(자동 복구가 없으므로 경보가 유일한 탐지 수단이다). 저널 `$DAILY_STATE_DIR/daily.db`는 자동 정리하지 않는다. 디스크 여유가 128 MiB 미만이면 수집을 멈추고 통지 발송만 계속한다.

## 6. 검증

```bash
cd ai-agent && python3 -m pytest tests/test_daily_config.py tests/test_daily_core.py \
  tests/test_daily_store.py tests/test_daily_service.py tests/test_daily_round2_fixes.py -q
```

가짜 시계·가짜 S3·가짜 SNS·가짜 수집기로 전 구간을 오프라인 검증한다(2026-10-18 기준 103 tests + 27 subtests, PRODUCTION·WORKSHOP 동일 소스). 실제 AWS·DB에 접속하는 테스트는 포함하지 않는다.
