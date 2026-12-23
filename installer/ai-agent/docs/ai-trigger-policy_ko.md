# AI DBOps T1 트리거 정책 및 운영 절차

작성: 2026-10-18. 범위: 합의된 LLM 호출 규칙 구현. **실제 AWS 배포·DB 실행·Git push는 수행하지 않았다.**

## 1. 처리 경로

```mermaid
flowchart LR
  A[기본·확장·Custom exporter / CW exporter] --> B[AMP 원시 시계열]
  B --> C[T1 AMP 조회와 규칙 평가]
  C --> D[SQLite 영속 저널: 서버별 단일 분석]
  D --> E[AgentCore 진단 Runtime]
  E --> F[결과 저장]
  F --> G[변화·요약 SNS 알림]
  C --> H[max 초과 SNS: LLM 쿨다운 독립]
```

기존 Lambda 직접 호출은 `AI_TRIGGER_POLICY_REQUIRED=true`(기본)에서 차단된다. 입력 이벤트의 `t1_approved` 같은 필드로 우회할 수 없다. 새 T1은 Lambda를 경유하지 않고 SDK로 지정 Runtime을 호출한다. 기존 수집기 SQL/YAML·tier 배치는 변경하지 않는다.

## 2. 합의 정책

| 항목 | 구현 |
|---|---|
| 증가·절대값 | 유효한 비교 기준값이 있을 때 현재값 ≥ min AND (절대 임계치 이상 OR 증가율 이상) |
| 감소 | 직전 기준값 대비 감소율 이상. 현재값 min 미만·실측 0도 감지 |
| 비교 기준 | 기본: 현재 **소스 관측시각 직전 60초**의 유일 관측값 산술 평균. 선택: `previous_sample` |
| 기준값 0·결측 | **해당 지표의 일반 LLM 트리거 판정 전체를 건너뛴다. 절대 임계치 분기도 살리지 않는다**(2026-10-18 사용자 최종 확정). 결측을 0 등으로 보정하지 않으며, 다른 지표나 다른 서버의 판정은 억제하지 않는다 |
| 현재값 결측·NaN·Inf·미래·신선도 초과 | 해당 지표의 판정 미실행. 0으로 채우지 않음 |
| 쿨다운 | 동일 server_id + metric id. 기본 3600초, 규칙별 변경. 워커가 실제 분석 트리거를 시작할 때 기록 |
| max 경보 | 값 ≥ max, LLM 쿨다운과 독립. 동일 서버·지표 최소 300초. LLM 재호출 예외가 아님 |
| 제외시간 | 서버별 반복 요일/매일 또는 일회성 지역시각. 분석과 SNS 둘 다 제외 |
| 딥다이브 | 기간을 명시한 서버, 제외시간보다 우선. 새 수집 묶음이 없으면 호출 안 함 |
| 병렬성 | 서버별 동시 1개. 다른 서버는 max_workers 한도에서 병렬 |
| 느린 분석 | 유입을 영속 pending에 병합. 구간 min/max/first/last/평균 및 트리거 시점 전달 |
| 일반모드 종료 | pending 중 신규 트리거가 있는 묶음만 후속 분석. 정상 유입만으로 무한 분석하지 않음 |
| 분석·알림 분리 | 결과는 모두 저널에 저장. findings의 원인·심각도·권고 변화만 알림, 동일 결과는 설정한 요약 주기 |

예: CPU min=10, absolute=50, increase_percent=30이면 3→5 무시, 30→39 감지, 현재55 절대감지. QPS 1000→0은 decrease_percent=30에서 감지한다.

기준값 무효(0·결측·NaN·Inf·음수)일 때는 현재값 55·90이어도 일반 분석을 시작하지 않고, `max` 이상이면 SNS 경보만 독립 발송한다. 따라서 수집 시작 직후나 기준 60초 구간이 비어 있는 첫 샘플은 **절대 임계치만 설정한 규칙도 발동하지 않는 워밍업 1구간**이다. 이는 기준값이 유효한 양수이고 현재 실측값이 0인 경우(100% 감소로 감지)와 구분된다. 기간 한정 딥다이브는 이 기준값 조건과 무관하게 수집 묶음마다 분석한다.

제외시간에도 기존 exporter→AMP 수집·원본보존은 유지된다. T1 비교 history는 갱신하지만 제외된 프레임을 pending 분석통계에 새로 합치지는 않는다. 제외 중 보류된 기존 보고서는 허용시간에 재전송할 수 있다.

시간은 각 파일의 명시적 IANA 지역시각(기본 예시 Asia/Seoul)이다. 컨테이너의 UTC 기본값에 의존하지 않는다. 구간은 `[start,end)`, 자정 넘김은 시작 요일 기준. DST 없는 시각은 설정 오류, 중복 시각은 첫 번째 시각(fold=0)으로 해석한다.

## 3. 설정 파일

- `config/ai-trigger-rules.yaml`: 활성화, 서버 및 명시적 PromQL·단위·신선도·임계치. **기본 disabled + targets 빈 목록**. 임의 운영 임계치를 자동 적용하지 않는다.
- `config/ai-analysis-exclusions.yaml`: 서버별 제외시간.
- `config/ai-deep-dive.yaml`: 서버별 시작·종료 기간 목록.

`context_selector`는 해당 서버 전체 수집 묶음을 선택해야 한다. 공유 AMP이면 계정·리전·instance 라벨까지 검증한다. 코드가 PromQL의 의미나 실제 단위를 자동 증명하지 않는다. `query`와 `timestamp_query`가 각각 정확히 한 시계열 또는 scalar인지 확인한다. counter 자체가 아니라 `rate()` 등 의미 있는 단위의 지표를 설정한다. QPS의 timestamp는 원본 counter 소스시각이어야 한다.

설정 확인(클라우드 호출 없음, ai-agent 디렉터리):

```bash
python3 -m trigger.service --config config --validate
cd tests && python3 -m unittest test_trigger_rules test_trigger_engine test_trigger_service \
  test_trigger_runtime test_trigger_deployment test_trigger_amp
```

원본 실제 샘플 시각을 수집 묶음 기준으로 사용한다. 수집기별 미세한 scrape 시각 차이는 임의 격자에 맞추지 않는다. 한 poll에서 받은 여러 묶음은 서버별 pending 한 구간으로 병합될 수 있다. 딥다이브의 매 수집 분석은 이 병합·서버별 동시1개 제약 안에서 수행된다.

## 4. 데이터 지연·비용·보존

- `ingestion_delay_seconds=30`, `replay_seconds=120`: 최근 겹침 구간 재조회와 영속 프레임 fingerprint로 늦게 보인 샘플을 복구한다. 샘플 원본 시각 중복은 평균에 중복 삽입하지 않는다. **설정한 재조회 구간보다 더 늦은 데이터의 T1 반영까지 보장하지 않는다.** AMP 원본은 AMP 보존기간 안에 남는다. 관측된 late_data/data_gap/backlog 경보로 파이프라인을 점검한다. late_data 알림은 서버당 `late_data_notice_seconds`(기본 1800, 허용 300~86400초)에 최대 1건이며, 그 사이의 지연 샘플 건수는 다음 알림의 `suppressed_count`로 합산 보고한다.
- 같은 source timestamp의 값 정정(늦은 입력에 따른 rate 재계산 포함)은 최초 관측값을 다시 트리거/평균에 넣지 않는다. 새로운 시각의 지연샘플 복구와 구분해야 한다. 최신 정정값은 AMP 원본 재조회로 확인할 수 있으나 T1 수정판정까지 보장하지 않는다.
- `context_lookback_seconds=300`: 느린 메트릭의 마지막 원본 값을 컨텍스트로 가져오는 범위. 시간단위 메트릭을 함께 분석하려면 실제 수집주기 이상으로 명시적으로 높여야 한다. 시각과 함께 전달하며 현재값이라고 속이지 않는다.
- AMP 캐시는 기본 비활성이다. 어댑터에 opt-in 구현은 있지만 서비스 설정에서는 활성화하지 않는다. 원시 입력 범위·조회과거구간의 완전한 일치를 증명하지 못하면 stale rate를 재사용할 수 있으므로 안전 우선이다.
- AMP 비용: 현재 서비스(캐시 미적용)의 페이지당 최대 `1 + 2 × 규칙수 × 유일샘플시각수` 질의. jitter 및 너무 넓은 selector는 비용·지연을 늘린다. 운영 전 실제 T/M과 지연을 측정해 poll 및 대상을 정해야 한다. 새 계층은 DB에 직접 부하를 가하지 않지만 AMP API 비용은 발생한다.
- 원본은 AMP, 판정·진단 결과·SNS 성공/실패는 SQLite WAL/PVC에 저장된다. `raw_ref.raw_query_promql`은 `query_amp` instant range-vector+`@` 평가시각으로 원본을 다시 읽는 표현식이다. resampling query_range와 구분한다.
- LLM 입력은 기본 100 signals 및 약64KB 통계예산. 빠진 지표 수와 원본조회 필요 여부를 명시한다. 전체 구간을 버리지 않는다. 병합 지표 10000개 초과는 수집 실패로 알리고 해당 커서를 커밋하지 않는다.
- 결과·알림 저널은 자동 삭제하지 않는다. 볼륨 잔여128MiB 미만이면 신규 수집/분석을 멈추고 state_capacity 경고. 외부 볼륨 사용률 경보, 백업, 운영자 승인 아카이브가 필요하다. AMP 보존기간보다 긴 적체는 복구 한계가 있다.

## 5. 실패·재시작·알림

SQLite FULL synchronous + WAL, Kubernetes replicas=1/Recreate/RWO와 OS flock을 사용한다. 다중 복제/HPA/NFS 공유 금지. 동일 원격 서버를 서로 다른 클러스터·두 저장소에서 중복 설정하면 이 로컬 잠금으로 막을 수 없다. 대상은 하나의 dispatcher만 소유해야 한다.

원격 호출 timeout/실패/프로세스 중단은 원격 실행 종료 여부를 알 수 없으므로 해당 서버를 `blocked`로 보류한다. 자동 LLM 재시도는 하지 않는다. 쿨다운과 유입 pending은 보존한다. 이것은 사용자 미확정 실패정책에 적용한 보수적 구현 기본값이다.

SNS 실패는 결과를 없애거나 LLM을 재호출하지 않는다. pending report를 유지하고 최소5분 간격으로 재시도한다. SNS standard의 전달 중복 및 publish 성공 직후 로컬 기록 전 중단에 의한 중복은 보장 제거할 수 없다. 소비자도 notice_id/job_id 기준으로 멱등 처리한다. max 알림 실패는 다음 여전히 높은 새 샘플에서 최소5분 후 재시도한다.

불명 작업 해제 순서:
1. 서비스를 scale=0으로 정지하고 모든 기존 Pod 종료 및 **원격 Runtime 세션 종료**를 확인한다.
2. 같은 PVC를 연결한 승인된 유지보수 Pod/오프라인 환경에서 저널을 백업한다. 실행 중 서비스 Pod의 `kubectl exec`로는 flock 때문에 해제할 수 없다.
3. `python3 -m trigger.admin --state /state --server 실제서버ID`로 상태와 active.job_id 확인.
4. `python3 -m trigger.admin --state /state --server 실제서버ID --job-id 실제작업ID --ack-runtime-stopped`로 확인된 해당 작업만 해제한다. 쿨다운은 유지된다.
5. 유지보수 Pod를 종료하고 서비스를 다시 시작한다. 원격 종료 확인 없이 해제하면 중복 실행 위험.

## 6. 배포 전 필수 확인

`setup/deploy.sh`는 T1 설정을 먼저 검사하고 기존 자동 호출을 차단한 뒤 `deploy-trigger.sh`를 호출한다. 임계치 미설정 상태에서는 배포 전에 중단된다. 배포 중간 실패시 모니터링 공백이 생길 수 있으므로 점검창·복구계획이 필요하다. 변경 Lambda만 단독 배포하지 않는다. 기존 Lambda 활성/기존 EventBridge ENABLED 상태에서 신규 T1을 배포하는 우회 옵션은 지원하지 않는다.

`TRIGGER_DRY_RUN=true`는 `deploy-trigger.sh`의 K8s 적용만 생략한다. AWS 조회와 K8s server dry-run은 수행하며, 상위 `deploy.sh`의 다른 AWS 변경을 막지 않는다. 오프라인 검증은 앞의 `--validate` 및 스텁 테스트만 사용한다.

배포자는 다음을 실제 환경에서 확인해야 한다. 이 작업에서는 실행하지 않았다.

- 기존 Runtime ARN/리전, 신규 응답 계약(findings JSON), 6개 엔진별 prompt 등록, `query_amp` 접근 권한.
- **원격 Runtime 및 Gateway/tool 서버의 OPERATION_MODE=report_only와 실제 DB 읽기전용 권한**. Runtime 설정은 기동 및 호출 직전 `GetAgentRuntimeEndpoint(DEFAULT)`의 liveVersion과 targetVersion이 일치하고 READY인 경우에만 그 버전을 `GetAgentRuntime`으로 조회하며, 다른 값/조회실패는 차단한다. 확인 직후 endpoint를 다른 주체가 변경하는 경쟁까지 잠그지는 못하므로 운용 중 원격 버전 변경은 T1 정지 후 수행한다. Gateway/tool 서버는 별도 운영자 확인이 필요하다. 트리거 Pod 환경변수나 입력 `mode`만으로 원격 도구 권한이 바뀌지 않는다. 쓰기 도구 자체를 제외하는 구성이 권장된다.
- EKS 대상 컨텍스트/OIDC/IRSA, AMP/SNS 리전·계정과 IAM, PVC·EBS CSI, 이미지 digest. 동시 운영중 기존 수동 Harness 호출도 정리.
- 원격 endpoint가 최종 JSON 객체, JSON 문자열 또는 `{result:JSON문자열}`을 반환하는지. 지원되지 않는 임의 SDK event stream은 schema warning이며 정상으로 간주하지 않는다.
- 변경된 프롬프트가 원격 Runtime에 자동 업로드되지는 않는다. 저장소에는 Runtime entrypoint 구현이 없고 외부 Harness는 별도 배포다. 따라서 로컬 mock 통과가 실제 AgentCore E2E 성공을 뜻하지 않는다.
- cross_review 옵션은 기존 Bedrock 설정을 재사용한다. 현재 gpt-oss와 사용자가 별도 요청한 GPT 계열 검증은 별도 후속 범위다. 이 구현에서 새로운 모델을 임의 선택하지 않았다.

소스의 예시 임계치·계정은 운영값이 아니다. 실제 배포·이미지 push·원격 변경은 별도 승인 후 수행한다. legacy rollback은 서비스를 먼저 정지하고 원격 작업이 없음을 확인한 뒤 `AI_TRIGGER_POLICY_REQUIRED=false`로만 명시적으로 연다. 두 경로를 동시에 열지 않는다.

## 7. 정리/폐기

기존 cleanup은 enabled 설정 또는 `.trigger-deployed` 마커가 있으면 첫 변경 전에 중단한다. root cleanup은 대상 클러스터의 trigger PVC도 조회해 자동 삭제를 막는다. namespace/PVC 일괄 삭제·EKS 삭제가 쿨다운과 분석 이력을 제거하기 때문이다.

의도적인 폐기는 운영자 승인 하에 서비스 정지→원격 종료확인→저널·AMP 근거 백업→PVC/권한 별도 폐기→설정 disabled/마커 정리 순서로 진행한다. 마커만 지우고 cleanup을 강행하지 않는다. 원격 runtime과 SNS만 삭제하고 트리거 Pod를 남기면 호출 실패·과금이 계속될 수 있다. 본 변경은 어떤 cleanup도 실행하지 않았다.

## 8. 범위 밖

수집 tier 재배치, DynamoDB custom 타당성 재설계, daily 그룹/스키마 diff, GPT 모델 계열 변경은 여기서 수행하지 않았다. Production에는 샘플DB/부하발생기를 추가하지 않았다. Workshop의 기존 독립 시연 기능은 보존했다.
