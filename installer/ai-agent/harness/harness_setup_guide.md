# AgentCore Runtime 연결 준비

AI 애드온은 CloudWatch 알림을 받는 Lambda를 설치하고, 준비된 AgentCore Runtime에 진단 요청을 전달합니다. 기본 모니터링과 Application Signals는 이 애드온을 켜지 않아도 사용할 수 있습니다.

## 1. 연결할 Runtime 확인

설치 콘솔과 같은 계정·리전의 **Amazon Bedrock → AgentCore → Runtime**에서 진단용 Runtime을 선택합니다. 상태가 `READY`인지 확인하고 전체 ARN을 복사합니다.

```text
arn:aws:bedrock-agentcore:<리전>:<계정 ID>:runtime/<런타임 ID>
```

`bedrock-agent create-agent`로 만드는 Bedrock Agent는 이 ARN을 제공하지 않습니다. 이 애드온에는 AgentCore Runtime ARN이 필요합니다.

Runtime이 없다면 먼저 진단 애플리케이션을 AgentCore에 배포해야 합니다. 이 폴더의 시스템 프롬프트와 도구 목록만으로 Runtime이 만들어지지는 않습니다. Runtime 배포에는 실행 코드, 실행 역할, 모델 접근, 사용하는 조회 도구의 연결이 필요합니다. 공식 배포 절차는 [AgentCore Runtime](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/agents-tools-runtime.html)을 참고합니다.

## 2. 요청·응답 형식 확인

Runtime은 HTTP 프로토콜의 `/invocations`에서 다음 JSON을 받아야 합니다. `text` 안에는 알람·대상 DB·운영 모드·진단 지침이 JSON 문자열로 들어갑니다.

```json
{"text":"{\"alarm_name\":\"example\",\"db_identifier\":\"my-db\",\"mode\":\"report_only\",\"instruction\":\"근거를 조회하고 진단 결과를 보고하세요\"}"}
```

Runtime에서 실제 조회 도구를 실행하고 진단 문서를 응답하도록 구성합니다. `report_only`에서는 DB 변경을 실행하지 않습니다. 배포 전 Runtime 직접 호출로 요청 형식과 응답을 확인합니다.

## 3. Lambda 실행 역할 준비

같은 계정에 `aiops-lambda-role`을 준비합니다. 신뢰 주체는 Lambda 서비스이며, `setup/iam_policy.json`의 계정·리전·리소스를 실제 환경에 맞춰 검토합니다. 이 정책은 진단에 사용하는 AWS API, 설정 저장소, 리포트 이력 접근을 포함합니다. Runtime의 실행 역할과 Lambda의 실행 역할은 별개입니다.

## 4. 콘솔에서 연결 설치

1. **애드온 → AI 에이전트**를 엽니다.
2. **HARNESS_ID**에 1번의 전체 Runtime ARN을 입력합니다.
3. 동작 모드는 **report_only**를 선택합니다.
4. **배포**를 누릅니다.
5. 작업 화면에서 Runtime 준비, 실행 역할, Lambda 설치·연결 설정의 점검 결과를 확인합니다. 실패하면 표시된 원인을 해결한 뒤 다시 실행합니다.
6. 완료 후 애드온 카드의 **최근 작업 및 로그**에서 결과를 다시 볼 수 있습니다.

## 5. 진단 동작 확인

설치 완료는 Lambda와 Runtime 연결 설정을 확인한 결과입니다. 진단 품질과 도구 권한까지 확인하려면 시험 알람으로 실제 진단 요청을 보내고 리포트의 대상·조회 근거·오류를 확인합니다. Runtime이 없는 상태나 요청이 실패한 상태를 정상 진단으로 취급하지 않습니다.
