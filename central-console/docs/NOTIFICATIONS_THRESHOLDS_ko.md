# 알림 설정 / 조건 임계치 중앙UI 배선 — 검토용 계획 (로컬 전용)

> 2026-11-27 추가: 이 저장소에는 `deploy-all.sh`가 없습니다. 아래에서 그 스크립트를 소비 근거로 든 workshop 행(경보 지속시간 `for`, `ALERT_EMAIL`)은 리더 검사에 실패해 읽기 전용(UNWIRED)으로 표시됩니다. 본문의 행 번호는 작성 당시 워크숍 저장소 기준입니다.

쓰기 범위는 이 폴더뿐입니다. stage(`dbops-ui-ai-20261105/{workshop,production}`)와 원본 repo 는
읽기만 했고, AWS·SNS·IAM·kubectl·DB 호출은 없습니다. 배포·구독·발행은 수행하지 않았습니다.

## 1. 전제 — 런타임이 실제로 읽는 값만 편집 대상

| 설정 | 저장 파일 | 소비 근거 | 이 패치 |
| --- | --- | --- | --- |
| AI 발동 임계치 6키 `min`·`absolute`·`increase_percent`·`decrease_percent`·`cooldown_seconds`·`max` | `ai-agent/config/ai-trigger-rules.yaml` `targets[i].metrics[j].rule` | `ai-agent/trigger/rules.py` `validate_rule` 허용키 전체 | **편집 추가** |
| 메트릭 질의 | 같은 파일 `targets[i].metrics[j].query` / `timestamp_query` | `trigger/config.py load()` 가 적재 시 검증 | **읽기전용(잠금)** |
| AI 리포트 SNS 토픽 ARN | `management.yaml` `automatic_analysis.report_topic_arn` | `deploy-trigger.sh` L82·L98 → `trigger/deployment.yaml` L128 `REPORT_TOPIC_ARN` → `trigger/runtime.py` L357-360 `sns.publish` | **편집 추가**(파일 있을 때만) |
| 경보 지속시간 `for` | `alerting/amp-alert-rules-complete.yaml` `groups[i].rules[j].for` | `deploy-all.sh` L1576-1593 이 이 파일을 `--data fileb://` 로 AMP 룰 그룹에 그대로 업로드 | **편집 추가(workshop)** |
| 경보 임계치 리터럴·표기 | 같은 파일 `expr` / `annotations.threshold` | 같음 | **읽기전용(잠금)** |
| 구독 이메일 | production `config.yaml alerting.email_endpoints` / workshop `ALERT_EMAIL` | `deploy.sh` L3663-3671 `aws sns subscribe`, `deploy-all.sh` L1601-1603 CFN `AlertEmailEndpoint` | **편집 추가** |
| production 경보 임계치 7키 | `config.yaml alerting.thresholds.*` | `deploy.sh` L3690-3760 `yq` | 기존 settings.py 에 **이미 배선됨**(변경 없음) |
| `ai-agent/config/thresholds.yaml` | — | 파일 주석에 **런타임 미참조** 명시 | **제외**(편집 대상 아님) |

제외 이유를 분명히 둔 것들:
- **'지속시간'은 AI 트리거 rule 스키마에 없습니다.** `validate_rule` 허용키 6개에 없고, 없는 키를
  넣으면 `trigger/config.py fields()` 가 적재를 거부합니다. 따라서 AI 쪽에는 가상 지속시간 필드를
  만들지 않았고, 지속시간은 실제로 존재하는 workshop 경보 룰의 `for` 만 노출합니다.
- `pagerduty_integration_key`·`severity_levels`·`slack_webhook_url` 는 읽는 코드가 없거나(앞 2개)
  경고만 출력(slack)하므로 추가하지 않았습니다.
- 최상위 신규 키(`rule_defaults` 류) 추가 금지: `trigger/config.py` allowlist 13키 외는 ValueError.

## 2. 초기 상태 동작 (가상값 삽입 금지)

`enabled: false`, `targets: []` 를 그대로 둡니다. 임계치 행은 **파일에 선언된 키에서만** 생성되므로
손대지 않은 저장소에서는 임계치 편집행이 **0개**입니다. 샘플 대상·예시 임계치·기본값을 파일에
심지 않습니다(테스트 `test_catalog_has_no_threshold_row_for_untouched_repo`,
`test_empty_targets_yields_no_rows`). 대상 등록은 기존 대상 등록 절차로 남겨 두고 이 패치가 다루지
않습니다(`ai_trigger.targets` 는 기존대로 잠금 유지).

## 3. 저장 경로 (저장 != 배포/구독)

기존 settings 계약을 그대로 씁니다: `catalog` → `validate` → `build_changes` 가 **변경 파일 목록만**
반환하고, 파일 쓰기는 store, 배포는 apply_config 플랜을 사람이 실행합니다. 모든 행과 변경에
`저장 != 배포` 주의가 붙고, 알림 관련 행에는 `저장 != 배포/구독: … SNS 토픽 생성·구독·발행은 이
경로가 실행하지 않는다` 를 추가로 붙입니다.

## 4. 추가한 파일

| 파일 | 역할 |
| --- | --- |
| `notification_threshold/addressing.py` | `targets[0].metrics[1].rule.absolute` 같은 **리스트 인덱스 경로** 지원. 선언된 한 줄만 치환, 주석 보존, 키 삽입 없음, YAML 전체 재직렬화 없음 |
| `notification_threshold/specs.py` | 실제 소비 항목만의 spec 행 생성 + 형식 검증(숫자/SNS ARN/duration/이메일) |
| `settings_patched.py` | stage `settings.py` 복사본에 위 두 모듈을 끼운 제안본(원본 대비 +52/−14행) |
| `settings_patched.diff` | 원본 대비 unified diff |
| `tests/test_notification_threshold.py` | 주입형 오프라인 테스트 36개 |

`settings_patched.py` 는 제안본이며 stage 에 넣지 않았습니다. 실제 통합 시 확장 모듈은
`central-console/dbops_console/notification_threshold/` 에 두는 전제로 `from .notification_threshold
import addressing, specs` 를 씁니다.

## 5. 핵심 변경 (원본 대비)

1. `_dynamic_specs()` 신설 — ai-trigger-rules.yaml / management.yaml / 경보 룰 파일을 읽어 행 생성.
   파일이 없으면 행을 만들지 않거나 잠금 사유를 붙입니다.
2. `set_yaml_value()` — 경로에 `[` 가 있으면 `addressing.set_path_value` 로 위임. 시퀀스 경로에
   리스트 값 대입은 거부.
3. `_expected_document()` / `_dig()` — 인덱스 경로를 아는 구현으로 교체. 동등성 가드
   (`safe_yaml(updated) == expected`)는 그대로 유지되어 렌더 결과가 기대 문서와 다르면 중단.
4. `_check_value()` — 새 타입 4종(`number`·`sns_arn`·`duration`·`email`/`email_list`)을
   `specs.check_value` 로 위임. bool·음수·비유한수·미지원키는 거부.
5. `_current()` — 잠금 행이 가리키는 파일이 없을 때 카탈로그가 깨지지 않게 None 반환.
6. `SOURCE_REFS` 에 `env.ALERT_EMAIL → deploy-all.sh` 추가(토큰이 배포 코드에 없으면 기존 규칙대로
   자동 비활성).

## 6. 테스트 (오프라인 36개, 전부 통과)

주입형: 임시 패키지에 stub `collection` 을 넣고 `settings_patched.py` 를 import 합니다. stage 를
import 하거나 수정하지 않습니다. 커버 범위
- 인덱스 범위 초과·미지의 키·형식 불량 경로 거부
- rule 허용키 **6개가 런타임 `rules.py` 선언과 일치**하는지 소스 대조
- bool·음수·비유한수·문자열 숫자 거부, `increase_percent 0` 거부
- 주석·앞뒤 줄 보존(변경 줄 수 정확히 1), 인라인 `- for: 5m` 치환
- 한 파일 동시 4키 변경 후 파싱 문서 동등성, 미변경 키 유지
- 실패 시 **무변경**(예외 후 원본 파일 바이트 동일), no_op 처리
- 잠금 행(expr·annotations·query·targets) 쓰기 거부
- **실제 stage 파일 회귀**: 손대지 않은 `ai-trigger-rules.yaml` → 임계치 행 0개,
  실제 `amp-alert-rules-complete.yaml` 52개 `for` 행만 편집 가능 + 1줄만 변경
- edition 분기: production 에는 workshop 경보 행·`ALERT_EMAIL` 이 나오지 않음

실행:
```
cd dbops-ui-ai-20261105/notification-threshold-patch
python3 -m unittest discover -s tests -p "test_notification_threshold.py"
```

## 7. 미검증 / 하지 않은 것

- stage 통합·루트 배선·실제 콘솔 화면 렌더: **안 함**(제안본만).
- AWS·SNS 토픽 생성/구독/발행, IAM 변경, AMP 룰 그룹 실제 업로드, 실배포: **안 함**.
- `for` 값 변경이 AMP 에서 실제로 적용되는지는 **실환경 미검증**입니다. 이 패치가 근거로 삼은 것은
  deploy-all.sh 가 이 파일을 그대로 업로드한다는 소스 사실까지입니다.
- production `alert-rules/` 디렉터리와 `sns-topics.yaml` 은 이번 범위에서 다루지 않았습니다.
