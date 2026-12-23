# 기존 인프라에 통합 콘솔 배포하기

**한국어** | [English](DEPLOYMENT_en.md)

새 계정에서 콘솔부터 설치하려면 [CloudFormation 하나로 통합 콘솔 설치하기](QUICK_CREATE_ko.md)를 따릅니다. 해당 경로는 기존 스택의 Export나 EKS 없이 시작하며, 릴리스의 `quick-create.json`을 CloudFormation에 업로드합니다. 콘솔을 연 뒤 설치 마법사에서 모니터링을, AI 스택 배포 화면에서 AI 스택을 배포합니다.

아래 안내는 기존 모니터링 VPC·DB·EKS·AMP와 워크스테이션에서 배포한 AI 스택에 `console-host.json` 기반 통합 웹 콘솔을 연결하는 경로입니다. 두 템플릿은 필요한 입력과 사용자 준비 절차가 다릅니다.

| 구분 | `quick-create.json` | `console-host.json` |
|---|---|---|
| 호스트 네트워크 | 새로 만들거나 기존 VPC·서브넷을 파라미터로 지정 | `<InfraPrefix>-VpcId`, `<InfraPrefix>-PrivateSubnets` Export |
| 코드 전달 | `ArtifactUrl`, `ArtifactSha256` 파라미터. 스택이 만든 버킷에 보관 | `<EnvName>-ArtifactsBucket` Export의 버킷에 올린 묶음(`CodeKey`, `CodeSha256`) |
| 릴리스 적용 | 스택 업데이트가 호스트에 적용하고 완료를 기다림 | 배포기(`deploy.py --execute --wait`)가 스택 완료 뒤 호스트에 적용 |
| 첫 사용자 | `admin` 사용자를 스택이 만듦 | 운영자가 Cognito에 직접 만듦(로그인 아이디는 이메일) |
| 임시 비밀번호 유효 기간 | 30일 | 3일 |
| MFA | `OFF` 고정 | `MfaMode`로 `OFF`, `OPTIONAL`, `ON` 선택 |
| `AllowedCidrs` | 필수 | 선택. 비우면 IP 검사 없이 Cognito 로그인만 적용 |
| EKS 조회 권한 | `EksClusterName`을 입력하고 `EksAccessEntry`가 `Create`일 때만 생성 | 항상 생성(`--cluster`의 클러스터가 있어야 함) |

## 1. 기존 인프라와 AI 준비

[AI 연결 안내](../../ai-agent/EXISTING_INFRASTRUCTURE.md)에 따라 `ENV_NAME`으로 AI 스택 다섯 개(bootstrap, gateway, harness, executor, workflow)를 워크스테이션에서 배포합니다. 콘솔 스택을 만들 때 반드시 있어야 하는 것은 `INFRA_PREFIX`의 `VpcId`, `PrivateSubnets` Export와 bootstrap 스택의 `<ENV_NAME>-ArtifactsBucket` Export입니다. 나머지 AI 스택은 콘솔이 실행 중에 찾습니다.

콘솔의 `--env-name`은 AI 스택의 `ENV_NAME`과 같은 값을 씁니다. 이렇게 배포한 AI 스택은 콘솔의 **AI 스택 배포** 화면에 "외부에서 배포"로 표시되며, 그 화면은 이 스택을 바꾸거나 지우지 않습니다. 변경과 삭제는 워크스테이션의 `deploy.sh`로 합니다.

호스트는 기존 private subnet에 생성됩니다. AWS API와 설치 도구 다운로드에 필요한 외부 통신 경로가 있어야 합니다. 기존 DB의 비밀번호나 클러스터 네트워크를 교체하지 않습니다.

로컬 배포에는 Python 3.11 이상, boto3, PyYAML, Node.js와 npm, 그리고 CloudFormation·IAM·Cognito·EC2·SSM 등을 생성할 수 있는 프로필이 필요합니다. 배포기는 역할 이름이 `Admin`인 역할을 맡은 자격 증명만 받습니다.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r unified-console/requirements.txt
cd ai-agent/console/web
npm ci
npm run build
cd ../../..
```

## 2. 모니터링 조회 대상 선택

설치 마법사로 기본 배포를 하면 중앙 관리는 그 배포의 클러스터와 Prometheus에 자동으로 연결됩니다([중앙 관리와 설치 마법사 배포의 연결](CENTRAL_BINDING_ko.md)). 이 절은 마법사가 배포하지 않은 다른 클러스터를 직접 지정할 때만 필요합니다.

중앙 관리에서 실제로 조회할 EKS 클러스터와 Prometheus Service를 정합니다. 예를 들어 `central-options.json`을 다음과 같이 만듭니다.

```json
[
  "--enable-live",
  "--health-region", "ap-northeast-2",
  "--health-cluster-name", "recording-dbmon-eks",
  "--health-prometheus-namespace", "db-monitoring",
  "--health-prometheus-service", "prometheus-server",
  "--health-prometheus-port", "80",
  "--health-prometheus-local-port", "19090",
  "--health-prometheus-single-cluster"
]
```

`--health-prometheus-single-cluster`는 해당 Prometheus가 한 클러스터만 수집하고, 시계열에 `cluster` 라벨이 없는 것을 확인했을 때만 사용합니다. 이 모드는 이름 있는 다른 클러스터의 시계열을 섞지 않습니다. AMP 등 다른 구성은 [중앙 관리 안내](../../central-console/docs/unified-console.md)를 따릅니다.

`metrics-source.json`에는 호스트가 연결할 실제 Service를 기록합니다. 이 값이 있으면 호스트가 전용 kubeconfig(`/var/lib/dbops-unified/kubeconfig`)를 만들고 `dbops-metrics-forward` 서비스로 `127.0.0.1:<local_port>` 포트 포워드를 유지합니다.

```json
{
  "cluster": "recording-dbmon-eks",
  "namespace": "db-monitoring",
  "service": "prometheus-server",
  "service_port": 80,
  "local_port": 19090
}
```

대상 EKS의 인증 모드는 access entry를 지원해야 합니다. 템플릿은 호스트 IAM 역할에 EKS 조회 정책과 `dbops-unified-metrics` 그룹의 access entry를 만듭니다. 이 access entry는 조건 없이 만들어지므로 `--cluster`(기본값 `recording-dbmon-eks`)에는 실제로 있는 클러스터 이름을 지정합니다. 대상 namespace에는 이 그룹의 `pods`, `services` 조회와 `pods/portforward` 생성만 허용하는 Role·RoleBinding도 필요합니다. 이는 Kubernetes 연결 요청이며 DB·Deployment·Secret 변경 권한은 아닙니다.

대상 클러스터의 RBAC을 관리할 수 있는 프로필로 아래 명령을 실행합니다. [RBAC 파일](prometheus-read-rbac.yaml)의 두 `namespace`를 실제 Prometheus namespace와 맞춥니다. 전용 kubeconfig를 사용하므로 기존 기본 컨텍스트를 바꾸지 않습니다.

```bash
aws eks update-kubeconfig \
  --profile my-admin-profile --region ap-northeast-2 \
  --name recording-dbmon-eks --kubeconfig /tmp/dbops-unified-kubeconfig
kubectl --kubeconfig /tmp/dbops-unified-kubeconfig apply \
  -f unified-console/host/prometheus-read-rbac.yaml
```

두 JSON 인자를 생략하면 스택 파라미터는 기본값(`[]`, `{}`)이 됩니다. 이때 중앙 관리는 설치 마법사의 기본 배포가 있으면 그 배포에 자동으로 연결하고, 없으면 운영 조회 없이 실행합니다. 화면에서 조회하지 못한 항목을 정상으로 판정하지 않습니다.

## 3. 템플릿 검증과 배포

`console-host.json`은 `render-template.py`가 `ai-agent/web/console-web.yaml`을 바탕으로 생성합니다. 템플릿을 수정했다면 재생성한 뒤 검증합니다.

```bash
.venv/bin/python unified-console/host/render-template.py
cfn-lint unified-console/host/console-host.json
cfn-guard validate \
  --data unified-console/host/console-host.json \
  --rules unified-console/host/console-host.guard
```

프로필·계정·리전·기존 접두사와 클러스터를 확인한 뒤 실행합니다. `--execute`를 생략하면 코드 업로드와 검토용 변경 집합 생성까지만 진행합니다.

```bash
.venv/bin/python unified-console/host/deploy.py \
  --profile my-admin-profile \
  --account 111122223333 \
  --region ap-northeast-2 \
  --env-name dbops-unified \
  --infra-prefix db-ai-ops \
  --cluster recording-dbmon-eks \
  --central-options central-options.json \
  --metrics-source metrics-source.json \
  --output /tmp/dbops-unified-deployment \
  --execute --wait
```

배포기는 먼저 STS 계정과 `assumed-role/Admin/`을 확인합니다. 코드 묶음을 만들어 bootstrap 스택의 아티팩트 버킷에 올리고, 스택 `<env-name>-console-web`의 변경 집합을 만듭니다. 묶음과 SHA256(`deployment.json`), 변경 집합(`change-set.json`), 스택 출력(`outputs.json`), 호스트 적용 결과(`activation.json`)는 `--output` 폴더에 남깁니다. 변경 집합에 리소스 삭제나 교체가 있으면 중단합니다. API Gateway의 불변 Deployment 갱신은 예외입니다. API 메서드가 바뀌면 새 `ApiDeployment<해시>`가 추가되고 이전 것이 제거됩니다(예: CloudFront API 키를 처음 요구하는 업데이트의 `ApiDeployment74b0a93d04e9`).

`console-host.json`은 CloudFormation이 인라인으로 받는 51,200바이트보다 크므로, 배포기는 이 파일도 같은 아티팩트 버킷(`cloudformation/console-host/<SHA256>.json`)에 올리고 그 S3 주소(`TemplateURL`)로 템플릿 검증과 변경 집합을 만듭니다. 배포하는 자격 증명에는 코드 묶음과 마찬가지로 그 버킷의 `s3:PutObject`, `s3:GetObject` 권한이 필요합니다.

API Gateway는 CloudFront가 보내는 API 키(`x-api-key`, 값은 CloudFormation이 Secrets Manager에서 읽는 오리진 시크릿)가 있는 요청만 받습니다. 호스트 nginx의 `X-DBOps-Origin` 검사와 Cognito 로그인은 그대로입니다. 자체 콘솔 주소를 쓰려면 `--domain-name console.example.com --certificate-arn <us-east-1 ACM 인증서 ARN>`을 더합니다. 그러면 뷰어 TLS가 `TLSv1.2_2021` 이상이 되며, 그 이름에서 출력값 `DistributionDomainName`으로 가는 DNS 레코드를 만듭니다. 이 옵션 없이 업데이트하면 저장된 값을 유지하고, `--domain-name "" --certificate-arn ""`를 주면 CloudFront 주소로 돌아갑니다.

처음 만들 때 호스트 이미지는 최신 Amazon Linux 2023으로 정하고, 이후에는 기존 스택의 이미지를 유지합니다. `MfaMode`도 기존 스택의 값을 유지합니다. 배포기는 `AllowedCidrs`를 지정하지 않으므로 처음 만든 스택에는 IP 허용 목록이 없습니다. IP를 제한하려면 스택 업데이트로 `AllowedCidrs`를 넣으며, 이후 배포기는 그 값을 유지합니다.

스택 이름 `<env-name>-console-web`은 AI 전용 웹 콘솔(`ai-agent/web/deploy.sh`)의 스택 이름과 같습니다. 같은 `ENV_NAME`으로 AI 전용 웹 콘솔 스택이 이미 있으면 배포기는 그 스택을 업데이트하려 하고, 삭제나 교체가 포함되면 중단합니다.

`--wait`를 주면 배포기는 스택 완료 뒤 호스트에서 updater를 실행하고, 성공하면 `"status": "ready"`와 콘솔 주소(`url`)를 출력합니다. 이 출력이 나오면 호스트 서비스 확인까지 끝난 것입니다. `--wait` 없이 실행하면 배포기는 스택 변경만 시작합니다. 새로 만든 호스트는 첫 부팅 때 코드를 받아 시작하지만, 기존 호스트의 코드는 바뀌지 않으므로 [통합 콘솔 코드 묶음](PACKAGING.md)의 updater 명령을 직접 실행합니다. 호스트는 private EC2이며, 브라우저는 CloudFront HTTPS 주소로 접속합니다.

### 애플리케이션(Application Signals) 화면

"애플리케이션 (Application Signals)" 화면의 조회 기능에는 별도 스위치가 없습니다. `--cluster`로 EKS 클러스터 이름을 지정한 콘솔에서 항상 켜지며, AI 스택이 없어도 열립니다. 해당 클러스터에서 Application Signals로 보고하는 서비스가 없으면 빈 상태를 표시하고, 수집되지 않은 값을 0으로 표시하지 않습니다. 이 조회에 쓰는 읽기 권한(Application Signals, X-Ray, CloudWatch 지표)은 통합 콘솔의 호스트 역할이 이미 가진 `AdministratorAccess` 관리형 정책에서 나옵니다. 그래서 이 화면 때문에 호스트 역할을 바꾸지 않습니다. 역할을 고치면 CloudFormation이 그 역할의 ARN을 쓰는 EKS access entry(`MetricsAccessEntry`)를 조건부 교체로 표시하기 때문입니다. 두 guard 파일의 `appsignals_role_unchanged` 규칙은 인라인 정책에 `ReadApplicationSignals`, `ReadTraces` 문이나 두 서비스의 액션이 들어오면 실패하고, `AdministratorAccess`가 빠져도 실패합니다. 읽기 액션만 명시한 두 문은 범위를 좁힌 AI 전용 템플릿(`ai-agent/web/console-web.yaml`)과 운영자 역할(`ai-agent/production/operator-role.yaml`)에 있습니다.

AI 조사는 조사 대상으로 등록한 서비스에만 시작할 수 있습니다. 통합 콘솔에서 AI 스택을 배포한 경우에는 "AI 장애 대응 › AI 스택 배포" 마법사의 **서비스 조사 (선택)** 를 켜고 서비스를 골라 배포하면 등록됩니다. 그 배포 작업이 Application Signals 조회 도구(`<ENV>-appsignals-mcp` 스택)를 만들어 Gateway에 붙이고, 워크플로에 애플리케이션 분기를 넣고, 서비스 목록을 상태 디렉터리(`/var/lib/dbops-unified/modules/ai-deploy/app_services.json`)에 적습니다. 순서와 조건은 [AI 스택 배포 안내 9절](../../ai-agent/AI_STACK_DEPLOYER_ko.md#9-서비스-조사-application-signals-mcp-스택)에 있습니다.

호스트 코드 묶음에는 `ai-agent/appsignals-mcp/` 가운데 그 배포에 필요한 파일(`deploy-console.sh`, 템플릿, 빌드·점검 스크립트, 런타임 소스)만 들어 있습니다. 스택은 다른 AI 스택과 같이 CloudFormation 전용 역할로 만들어집니다. 워크스테이션용 `deploy.sh`(호출자 자격 증명으로 변경 세트를 직접 만듭니다)와 테스트, 예시 호출 목록은 포함하지 않습니다. 워크스테이션에서 AI 스택을 배포한 환경은 [Application Signals 운영 안내](../../ai-agent/APPLICATION_SIGNALS_ko.md)의 절차를 따르고, 그 경우의 서비스 목록은 `ai-agent/workflow/app_services.json`입니다.

## 4. Cognito 로그인과 역할 부여

스택 출력의 `UserPoolId`에 Cognito 사용자를 만들고 임시 비밀번호를 안전하게 전달합니다. 로그인 아이디는 이메일 주소입니다. 임시 비밀번호는 3일 뒤 만료되며, 비밀번호는 12자 이상으로 영문 대문자·소문자·숫자·기호를 모두 포함해야 합니다. 첫 로그인에서 새 비밀번호를 정하면 콘솔에 접속합니다. MFA 기본값은 `OFF`이며 인증 앱 등록이나 추가 인증 코드 입력은 필요하지 않습니다. 스택의 `MfaMode`를 `OPTIONAL` 또는 `ON`으로 바꿀 수 있고, 재배포 시 기존 스택의 선택을 유지합니다. 비밀번호·세션 토큰은 저장소나 스크린샷에 넣지 않습니다.

| 그룹 | 사용 기능 |
|---|---|
| `dbops-installers` | 설치 · 배포의 설정·실행·중지·정리, AI 스택 배포·제거 |
| `dbops-central-admin` | 중앙 관리 관리자(변경안 작성·승인, 구성 저장, 운영 반영) |
| `dbops-central-editor`, `dbops-central-approver` | 중앙 관리 변경안 작성, 변경안 승인 |
| `dbops-approver` | AI 조치 승인(그룹 이름은 `ApproverGroup` 파라미터 값) |

그룹은 공통 로그인 후 각 기능의 접근 권한을 결정합니다. 그룹이 없는 사용자는 조회와 AI 조사 시작·질문만 할 수 있습니다. 중앙 관리의 운영 반영은 별도로 `--enable-live-writes`를 설정해야 합니다. 관리 소스를 실제 대상에 맞추고 작성자·승인자 분리와 실행 정책을 확인한 뒤 켭니다.

AI workflow에도 같은 User Pool·Client ID를 연결하는 절차를 [AI 연결 안내](../../ai-agent/EXISTING_INFRASTRUCTURE.md)에 따라 완료합니다.

## 5. 처음 접속했을 때 확인

1. **운영 작업 공간**에서 세 묶음으로 이동합니다.
2. **설치 개요**에서 계정·리전·호스트 도구를 확인합니다. **기본 배포 마법사**에서 VPC·서브넷·DB·EKS 옵션을 조회합니다.
3. 새 호스트의 설치 목록은 비어 있습니다. 기존 계정의 EKS가 이 콘솔이 배포한 설치로 자동 등록되지는 않습니다.
4. **대상 DB**에서 실제 DB를 확인하고 **DB 인스턴스 조사**에서 조사를 시작합니다. 점검 항목의 "데이터 미확인"(상태 `UNKNOWN`)은 값을 읽지 못했다는 뜻이며 정상이 아닙니다.
5. **중앙 관리**에서 화면 위쪽의 관리 대상과 실제 조회 출처를 확인합니다. 구성에 선언된 대상과 관측된 대상을 자동으로 같은 소유권으로 처리하지 않습니다.
6. 로그아웃 후 API 접근이 다시 인증을 요구하는지 확인합니다.

## 6. 업데이트와 운영 상태

화면을 다시 빌드하고 3번 배포 명령을 새 코드에 대해 `--execute --wait`로 실행합니다. 호스트 updater가 코드 해시와 파일 manifest를 검사하고 적용 후 상태를 확인합니다. 실패하면 이전 코드를 복원하고 실패 결과를 남깁니다. 설치 작업이 진행 중일 때는 완료 후 업데이트합니다.

| 경로 | 보존 내용 |
|---|---|
| `/var/lib/dbops-unified/modules` | 모듈의 상태: 설치 초안·설정·작업 기록(`installer/`), 중앙 관리 데이터(`central/`), AI 스택 배포 기록(`ai-deploy/`), 임계치 트리거 상태(`trigger/`), 모듈 로그 |
| `/var/lib/dbops-unified/installer-generated` | 설치 생성 파일과 소유권 기록(일일 변경 보고 바인딩 `daily-reporting-binding.json` 포함). 릴리스의 `installer/.generated`가 이 폴더로 연결됩니다 |
| `/var/lib/dbops-unified/central-source` | 중앙 관리의 관리 작업공간. 콘솔이 저장한 파일은 유지하고, 고치지 않은 파일은 새 릴리스 내용으로 갱신 |
| `/var/lib/dbops-unified/host.json`, `central-options.json` | 스택 설정에서 만든 호스트 설정과 중앙 관리 옵션. 릴리스를 적용할 때 다시 만듭니다 |
| `/opt/dbops-unified/app` | 현재 릴리스의 코드. 이전 코드는 `/opt/dbops-unified/previous*`, 실패한 버전은 `failed-*`에 남습니다 |

콘솔이 만든 설치 설정은 `/var/lib/dbops-unified/modules/installer/config.yaml`에 있습니다. 릴리스 폴더에 `installer/config.yaml`을 직접 둔 경우에는 updater가 그 파일을 새 릴리스로 옮깁니다.

중앙 관리에서 저장한 파일은 업데이트로 덮어쓰지 않습니다. 릴리스가 같은 파일을 바꾼 경우에는 저장본을 유지하고 그 파일 이름을 작업공간의 `.dbops-workspace.json`(`conflicts`)과 서비스 로그에 남깁니다. 이전 형식의 작업공간은 `central-source.pre-installer-<시각>`으로 옮겨 보존합니다. 코드 롤백이 이미 수행한 AWS 작업까지 되돌리지는 않습니다.

호스트는 설치 작업을 수행하기 위한 관리자 IAM 권한을 사용하므로 신뢰할 수 있는 배포 운영자만 설치 그룹에 넣습니다. AI의 Executor 직접 호출·진단 Lambda 직접 호출·승인 기록 변경에 대한 명시적 거부는 호스트 역할에 유지합니다. CloudFront origin은 별도 비밀 헤더를 확인하고 캐시를 사용하지 않으며, 하위 모듈은 loopback에서만 요청을 받습니다.
