# AI 교차 판별 (Claude ↔ 검토 모델) 정책

대상 코드: `ai-agent/lambda/aiops_common.py`, 설정: `ai-agent/config/model_config.yaml`,
테스트: `ai-agent/tests/test_cross_review.py`.
호출 지점(별도 소유): `ai-agent/trigger/runtime.py`, `ai-agent/lambda/invoke_harness.py`,
배포 주입: `ai-agent/setup/deploy.sh`, `ai-agent/setup/deploy-trigger.sh`.
이 문서는 기존 교차 판별 기능의 정책이며, 별도의 중복 경로를 새로 만든 것이 아니다.

## 1. 원칙

1. 모든 추론은 Amazon Bedrock 내부에서만 수행한다. 외부 LLM API(api.openai.com 등)·API 키 경로는
   존재하지 않는다. 모델 값은 Bedrock 모델 ID / 추론 프로파일 ID / Bedrock ARN 만 허용한다.
2. 기본값은 **꺼짐**이다. 설정(`cross_review.enabled` → `CROSS_REVIEW_ENABLED`)으로 명시 활성화해야 한다.
3. **검증된 합의만** 자동 조치의 근거가 된다. 합의 실패·검증 불가·모델 실패는 모두 승인 대기로 간다.
4. 설정값이 허용 범위를 벗어나면 조용히 보정(clamp)하지 않고 기동을 실패시킨다.
   설정값과 실제 동작이 달라지는 상태를 만들지 않는다.

## 2. 모델 파라미터 (각각 독립)

| 역할 | YAML | 환경변수 | 기본값 |
|---|---|---|---|
| 1차 진단(라벨·논쟁 기준) | `primary_model_id` | `PRIMARY_MODEL_ID` | 기존 Claude Sonnet 4.5 ID |
| 논쟁 시 1차 진단 측 | `cross_review.debate_model_id` | `DEBATE_MODEL_ID` | 미지정 시 `PRIMARY_MODEL_ID` |
| 독립 검토(GPT 계열) | `cross_review.review_model_id` | `CROSS_REVIEW_MODEL_ID` | 기존 `openai.gpt-oss-120b-1:0` |

세 값은 서로 독립 파라미터다. 이 작업에서 **새 모델 ID를 임의로 선택하지 않았다** — 저장소에 이미
존재하던 값을 그대로 유지했다. 리전별 제공 여부와 모델 액세스 활성화는 운영자가 확인해야 한다.

### 검증 범위

| 항목 | 허용 | 위반 시 |
|---|---|---|
| `CROSS_REVIEW_MAX_ROUNDS` | 정수 1~3 | `ValueError` (clamp 없음) |
| `CROSS_REVIEW_MAX_TOKENS` | 정수 256~8192 | `ValueError` |
| `CROSS_REVIEW_ENABLED` | `1/true/yes/on` · `0/false/no/off` (미설정=false) | `ValueError` (오탈자가 조용히 true/false 가 되지 않는다) |
| `CROSS_REVIEW_GRADES` | 소문자 토큰 콤마 목록 | `ValueError` |
| 모델 ID | Bedrock 모델 ID/프로파일/ARN | `ValueError` |
| 추론 엔드포인트 | 아래 3절 | `ValueError` |

배포 스크립트(`deploy.sh`, `deploy-trigger.sh`)도 같은 범위를 검증해야 한다 — 배포가 통과시킨 값을
런타임이 거부하면 배포 직후 기동 실패가 된다.

## 3. 추론 경로 고정 (엔드포인트 가드)

모델 ID 가 Bedrock 형식이어도 엔드포인트가 바뀌면 프롬프트와 진단 데이터가 AWS 밖으로 나간다.
`AWS_ENDPOINT_URL_BEDROCK_RUNTIME` / `AWS_ENDPOINT_URL_BEDROCK` / `AWS_ENDPOINT_URL` 과
**실제 클라이언트에 적용된 엔드포인트**(`client.meta.endpoint_url`, 공유 config 경유 포함)를
`converse` 호출 전에 검사한다.

허용: `https`, 사용자정보 없음, 쿼리/프래그먼트 없음, 경로 없음, 포트 443,
호스트가 `bedrock-runtime[-fips].<region>.amazonaws.com[.cn]` 또는
`AIOPS_BEDROCK_ENDPOINT_ALLOWLIST` 에 명시된 호스트.
VPC 엔드포인트는 자동 허용하지 않고 이 목록에 등록해야 한다.
거부 메시지에는 URL 전문·쿼리·자격정보를 남기지 않는다(출처 키와 호스트만 기록).

## 4. 진행 순서와 라운드 예산

```
라운드 0 (별도)   검토 모델이 1차 진단을 독립 검토
   └ 실질 합의 → 종료(consensus)
라운드 1..N       [1차 진단 측 반박 → 검토 모델 재검토]   N = max_rounds (1~3, 기본 3)
   └ 각 발언 후 실질 합의 검사 → 합의 시 즉시 종료
N회 후에도 미합의 → disagreement (양측 의견 모두 리포트)
```

라운드 0 의 초기 검토는 논쟁 라운드 예산에 포함되지 않는다.

## 5. 합의 판정 — 근사 비교 금지

`verdict: "agree"` 문자열만으로 합의를 선언하지 않는다. 다음을 모두 만족해야 `consensus` 다.

1. 양측 `needs_action` 이 같다.
2. 권고 조치가 일치한다: 정규화 후 **완전 일치**, 또는 양측 모두 확정된 '조치 없음' 표현.
   `needs_action` 이 양쪽 모두 `false` 여도 조치 문구를 대조한다.
3. 문제 식별이 일치한다: 정규화 완전 일치, 또는 1차 진단의 모든 `issue_key` 가 검토자 문구에
   **토큰 단위로** 등장(부분 문자열 비교 금지 — `cpu` 가 `not_cpu` 안에서 매칭되면 안 된다).

정규화 범위는 소문자화 · 내부 공백 1칸 축약 · 양끝 공백과 문장 끝 `.` `;` 제거까지다.
숫자·방향어·부정어·단위·조사 띄어쓰기는 보존하므로 `500 으로 상향` 과 `500으로 상향` 은 다른 값이다.

유사도 점수를 쓰지 않는 이유: 토큰 중복률 기준에서는
`max_connections 를 200 으로 상향` ↔ `max_connections 를 20 으로 하향`,
`do not restart the server` ↔ `restart the server` 가 합의로 통과한다. 수치·방향·부정어가 뒤집힌
조치를 자동 실행 근거로 만드는 것은 허용되지 않는다. **합의 건수가 줄어드는 쪽이 안전하다.**
`agree` 라고 말했지만 실질이 어긋나면 해당 라운드 기록에 `false_agreement_fields` 로 남기고
논쟁을 계속한다.

## 6. 상태와 자동 실행 차단

| status | 뜻 | `requires_human` | 자동 실행 |
|---|---|---|---|
| `consensus` | 조치·문제 일치가 검증된 합의 | false | 허용 |
| `consensus_unverified` | 검토자는 동의했으나 1차 진단이 `findings[]` JSON 계약을 지키지 않아 기계 검증 불가 | true | 금지 |
| `disagreement` | `max_rounds` 후에도 실질 합의 실패 | true | 금지 |
| `incomplete` | 모델 호출 실패·타임아웃·빈 응답·스키마 위반 → **결과 불명** | true | 금지 |

`incomplete` 는 합의가 아니고, 자동 조치의 근거도 아니다. 호출 측은 상태 문자열을 직접 비교하지 말고
`cross_review_blocks_automation(cr)` 하나만 보면 된다. 이 게이트는 `cr is None`(교차 판별 미적용)일
때만 `False` 를 돌려주고, `status == "consensus"` 이면서 `requires_human is False` 인 경우에만 통과시킨다.
빈 dict·필드 누락·dict 아닌 값은 상태 불명이므로 차단한다(fail-closed).
`publish_report` 는 차단 상태를 모두 `승인필요` 로 표기하며, 검증된 합의가 아닌데 조치가 실행된
기록이 들어오면 리포트 상태와 `logger.error` 에 정책 위반으로 남긴다.

어떤 실패 경로에서도 1차 진단 원문은 보존된다(`primary_output_preserved`, 리포트 본문의
`## AI 진단·권고`). 교차 판별 실패가 1차 결과를 덮어쓰거나 '정상'으로 바꾸지 않는다.

## 7. 검토 JSON 스키마 (fail-closed)

```json
{"verdict":"agree|partial|disagree","needs_action":true|false,
 "problem":"한 줄 요약","recommended_action":"권고 조치(없으면 '조치 불필요')",
 "rationale":"근거 3~5줄","risk":"조치 위험"}
```

의미 검증: 객체 여부, 필수 필드 존재, `verdict` 열거값, `needs_action` 은 진짜 불린(`"true"` 문자열 거부),
`problem`/`recommended_action`/`rationale` 은 공백 아닌 문자열, `risk` 는 문자열. 계약 외 필드는 버린다.
JSON 이 없거나 파싱·검증에 실패하면 가짜 `verdict` 를 만들어내지 않고 `incomplete` 로 끝낸다.

## 8. 실패 분류와 비밀값 마스킹

실패 사유는 원문을 그대로 남기지 않는다. 분류(`timeout`, `throttled`, `access_denied`,
`validation_error`, `model_unavailable`, `schema_error`, `empty_response`, `model_error`) 뒤에
300자 이내의 요약을 붙이고, ARN·12자리 계정 ID·IP·이메일·32자 이상 토큰을 마스킹한다.

재시도 정책: SDK 내부 재시도는 끈다(`total_max_attempts=1`, `read_timeout=120s`, `connect_timeout=10s`).
스로틀로 **거절된 것이 확인된** 경우만 최대 3회 지수 백오프로 재시도한다. 타임아웃은 원격에서
수행됐는지 알 수 없으므로 재시도하지 않고 `incomplete` 로 처리한다.

## 9. 1차 모델 표기의 한계 (중요)

`primary_model_id` 는 **리포트 표기·감사·논쟁용 라벨**이다. 이 값이 원격 AgentCore Runtime 의
추론 모델을 바꾸지 않는다. Harness 는 이 저장소 밖에서 생성되고 모델은 생성 시점에 고정된다
(`--foundation-model` 등). AgentCore 제어 플레인은 Runtime 의 **환경변수만** 노출하므로, 컨테이너가
실제로 선택하는 모델은 확인할 수 없다.

따라서 대조 가능한 것은 '선언값'까지다. `verify_primary_model_configuration(expected, remote_environment)`:

| status | 뜻 | 처리 |
|---|---|---|
| `declared_match` | 원격이 `PRIMARY_MODEL_ID` 로 선언한 값과 로컬 설정이 같음 | 진행. `actual_selection_verified=False` — 실제 추론 모델은 미증명 |
| `declared_mismatch` | 선언값과 로컬 설정이 다름 | 디스패치 중단(fail-closed) |
| `undeclared` | 원격에 `PRIMARY_MODEL_ID` 가 없음 | 대조 불가 — 리포트에 '원격 미선언 · 로컬 설정 표기값'으로 명시 |

`evidence_level` 은 항상 `environment_declaration` 이고 `actual_selection_verified` 는 항상 `False` 다.
증명할 수 없는 연결을 '검증됨'으로 표시하지 않는다.

**운영 요구사항**: Harness Runtime 생성 시 실제 사용 모델을 `PRIMARY_MODEL_ID` 환경변수로 선언할 것.
선언하지 않으면 리포트의 모델 표기는 로컬 설정값일 뿐이며 원격 실제 모델과 일치한다고 볼 수 없다.

## 10. 조치 게이트와의 일관성 (`security/action_guard.py`)

교차 판별은 Runtime 응답 '이후'에 수행되므로, 변경 조치의 실행 전 차단은 정책 단계
(`_cross_review_forces_human`)에서 걸어야 한다. 이 함수는 Lambda 로더와 **같은 토큰 규칙**으로
설정을 읽고, 설정이 불명이면 자동 실행을 허용하지 않는다.

| 설정 상태 | 판정 |
|---|---|
| `CROSS_REVIEW_ENABLED` 가 유효한 true + 등급 목록 유효 | 해당 등급이면 승인 강제 |
| 유효한 false | 승인 강제 안 함 |
| 해석 불가 값(`ture`, `2`, `maybe` …) | **승인 강제** (조용히 false 로 읽지 않는다) |
| 등급 목록이 비었거나 소문자 영문 토큰이 아님 | **승인 강제** |
| env 미설정 → YAML: `enabled` 해석 불가 / 등급 목록 불량 | **승인 강제** |
| env 미설정 → YAML 파일 없음 | 미구성 → 승인 강제 안 함 |
| env 미설정 → YAML 읽기·파싱 실패 | **승인 강제** |

같은 값에 대해 로더는 `ValueError` 로 기동을 실패시키고 게이트는 승인을 강제한다 — 두 경계의
판단이 어긋나지 않게 토큰 집합을 테스트로 묶어 두었다(`test_guard_token_sets_match_the_loader`).

## 11. 비용·부하

활성화 시 Bedrock 호출은 최대 `1 + 2 × max_rounds` 회(기본 7회) 발생하고, 모두 등급 필터
(`apply_to_grades`)를 통과한 사건에만 적용된다. 실질 합의 시 즉시 종료되므로 평균 호출 수는 더 적다.
비용을 줄이려면 `apply_to_grades: ["gold"]` 처럼 좁히거나 `max_rounds: 1` 로 둔다.

## 12. 테스트

`ai-agent/tests/test_cross_review.py` — 클라우드·LLM 호출 없음(모든 모델 응답은 주입).
설정 범위·불린 거부·엔드포인트 거부 형태·스키마 의미 위반·거짓 합의(수치/방향/부정어/issue_key)·
실패 fail-closed·원문 보존·리포트 상태 매핑·원격 모델 선언 대조·공개 API 고정(부모 호출 계약)·
조치 게이트 fail-closed 를 검증한다. 총 70개.
