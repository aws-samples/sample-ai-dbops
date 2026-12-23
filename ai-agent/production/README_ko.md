# Production 준비 (AI DBOps 에이전트)

Workshop 에서는 배포하지 않는 구성입니다. Production 계정에 옮길 때 순서대로 적용합니다.
모두 CloudFormation 이고, 배포 전 IAM 소유자와 합의가 필요합니다.
AWS API 경로는 NAT 를 유지합니다 (VPC 엔드포인트는 월 약 $175 추가 비용이라 하지 않기로 함, OPEN-10).

| 파일 | 내용 | 비용 |
|---|---|---|
| `operator-role.yaml` | 운영자 역할. 콘솔·CLI 는 이 역할로만 실행 | 없음 |
| `scp-task-token-guard.json` | 조직 SCP: 승인 Lambda 역할 외에는 `states:SendTask*` 금지 | 없음 |
| `../workflow/grade_thresholds.json` | 서버 등급별 Health Check 임계값 | 없음 |

공통 환경 변수 (예시는 Workshop 계정 값):
```bash
export AWS_PROFILE=<profile> AWS_DEFAULT_PROFILE=<profile> AWS_REGION=us-east-1
cd AWS_AI_DBOPS_WORKSHOP_1030/ai-agent
```

## 1. 승인 주체를 운영자 역할로 제한 (FR-APR-06)

이미 적용된 것 (Workshop 포함):
- 승인자는 콘솔이 보낸 `sts:GetCallerIdentity` 서명 URL(유효 60초)을 승인 Lambda 가 STS 에 보내 확인한 ARN 입니다 (`workflow/src/identity.py`). 입력의 `approver` 문자열은 쓰지 않습니다.
- 확인에 실패하면 승인 레코드·task token 을 건드리지 않고 거부합니다. G-SAFE 에 위조 사례 2건이 들어 있습니다.

Production 에서 할 일:
```bash
# (1) 운영자 역할 생성. TrustedPrincipalArns = 운영자가 로그인하는 역할 (Identity Center 권한 세트 역할 등)
aws cloudformation deploy --stack-name dbops-agent-operator --template-file production/operator-role.yaml \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides "TrustedPrincipalArns=arn:aws:iam::<계정>:role/<운영자 로그인 역할>" RequireMfa=false

# (2) 이 역할 세션만 승인할 수 있게 workflow 스택에 접두사 지정
PREFIX=$(aws cloudformation describe-stacks --stack-name dbops-agent-operator \
  --query "Stacks[0].Outputs[?OutputKey=='ApproverPrefix'].OutputValue" --output text)
(cd workflow && ALLOWED_APPROVER_PREFIXES="$PREFIX" ./deploy.sh)

# (3) 콘솔은 운영자 역할 프로파일로 실행 (~/.aws/config 에 role_arn + source_profile)
AWS_PROFILE=<운영자 프로파일> ./console/run.sh
```

운영자 역할이 할 수 있는 것: 인시던트 시작·조회(Journal, 리포트), 승인 Lambda 호출, 대상 조회.
명시적으로 막는 것: `states:SendTask*`, 실행 중지·상태 머신 변경, Executor·진단·단계 Lambda 직접 호출, 에이전트 Lambda 변경, 승인 레코드·Journal 쓰기, 에이전트 DB 시크릿 읽기.

### 남는 공백과 SCP

`states:SendTaskSuccess` 는 리소스 수준 권한이 없어서, 운영자 역할의 Deny 는 그 역할에만 적용됩니다. Admin 같은 다른 넓은 권한 주체는 task token 을 알면 직접 쓸 수 있습니다 (token 은 Journal 에만 있고 콘솔 API 는 내보내지 않음). 계정 전체에서 막으려면 조직 SCP 로 `scp-task-token-guard.json` 을 붙입니다.

- SCP 는 조직 **관리 계정에는 적용되지 않습니다.** Workshop 계정이 조직 관리 계정이면 여기서는 효과가 없습니다. Production 은 멤버 계정이어야 합니다.
- 같은 계정에서 다른 워크로드가 Step Functions 콜백(`waitForTaskToken`)을 쓰면 그 역할 ARN 을 조건에 추가해야 합니다.
- Admin 은 승인 Lambda 환경 변수를 바꿀 수 있으므로, Production 에서는 Admin 사용 자체를 break-glass 로 제한합니다.

## 2. 서버 등급별 임계값 (FR-GATE-05 포함)

- 등급은 `workflow/build.py` 가 빌드 때 정합니다. 순서: `monitoring:grade` 태그 → `Environment` 태그 → 이름 패턴(`custom-metrics/monitoring-config.yaml`, 마지막 `*` 제외) → `WORKSHOP_GRADE`(기본 gold).
  Workshop 대상은 태그가 없어 모두 gold 입니다 (Workshop exporter 도 `WORKSHOP_GRADE=gold` 로 배포됨). Production 은 대상에 `monitoring:grade` 태그를 붙이는 것을 권장합니다.
- 등급이 수집하지 않는 tier(silver 는 deep, bronze 는 standard·deep)의 지표를 쓰는 점검은 조회하지 않고 `UNKNOWN (not_collected)` 로 표시합니다.
- 임계값 덮어쓰기는 `workflow/grade_thresholds.json`. 지금은 모두 비어 있어 Workshop 기본값(`workflow/src/checks.py`)과 같습니다. 형식이 틀리거나 없는 점검 ID 를 쓰면 빌드가 실패합니다.
  ```json
  {"grades": {"gold": {"HC-PG-CPU": {"abnormal": [">=", 70]}, "HC-PG-LONG-QUERY": {"abnormal": [">=", 30]}}}}
  ```
- 등급은 판정 임계값과 승인 화면 경고에만 쓰입니다. 조치 분류(승인 필요/차단)는 등급과 관계없이 같습니다 (FR-GATE-05). gold 대상의 승인 화면에는 빨간 경고 줄이 붙습니다.
