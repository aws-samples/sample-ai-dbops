# AI DBOps 웹 콘솔 (CloudFront 공개)

로컬 콘솔(`console/server.py`, 127.0.0.1 + 1회용 토큰)을 같은 코드로 인터넷에 연다. 로컬 콘솔은 그대로 쓸 수 있다.

이 문서의 `deploy.sh`와 `console-web.yaml`은 기존 **AI 서비스 단독 실행**을 유지합니다. 화면 소스를 통합해도 이 스택이 설치·중앙 관리 서버를 자동으로 기동하거나 설치용 AWS 권한을 추가하지 않습니다. 세 기능을 함께 실행하려면 전체 저장소와 필요한 도구를 준비하고 [통합 콘솔 실행 안내](../../unified-console/README_ko.md)에 따라 `unified-console/run.py`를 사용하세요. 기존 Cognito 설정을 사용하는 `--web` 실행도 해당 안내를 따릅니다.

통합 실행의 `--state-dir`(설치 작업·중앙 감사 DB)과 `--central-repo`(중앙에서 관리하는 구성 파일)는 코드 배포 시 교체되는 디렉터리 밖의 지속되는 경로에 둡니다. 이 스택의 `fetch.sh`는 새 코드 묶음을 받을 때 `app/`을 교체하며, 기본 EC2 루트 볼륨은 인스턴스 종료 시 삭제됩니다. 운영 구성과 작업 이력을 유지하려면 별도 영속 저장소와 백업을 준비해야 합니다.

```
브라우저 ──HTTPS──▶ CloudFront ── CloudFront Function (허용 IP만, 나머지 403)
                       │
                       └─ VPC origin (프라이빗 연결) ──HTTP 8790──▶ EC2 (프라이빗 서브넷, 퍼블릭 IP 없음)
                                                                   server.py --web
                                                                   ├─ 로그인: Cognito (코드 + PKCE, MFA)
                                                                   ├─ AWS 호출: EC2 인스턴스 역할
                                                                   └─ 승인: 승인 Lambda 호출 (사용자 ID 토큰 전달)
```

## 배포되는 리소스 (`console-web.yaml`, 스택 `<EnvName>-console-web`)

| 리소스 | 역할 |
| --- | --- |
| Cognito 사용자 풀, 도메인, 앱 클라이언트 | 관리형 로그인(코드 + PKCE, 공개 클라이언트). 셀프 가입 없음, MFA(TOTP) 기본 ON, 토큰 8시간 |
| Cognito 그룹 `dbops-approver` | 승인 권한 |
| EC2 (t4g.small, AL2023 arm64) | 프라이빗 서브넷, 퍼블릭 IP 없음, IMDSv2, EBS 암호화. systemd `dbops-console` 가 `server.py --web` 실행 |
| 보안 그룹 | 인바운드: CloudFront origin-facing 관리형 접두사 목록 → 8790 만. 아웃바운드: 443 (NAT 경유 AWS API·Cognito·EKS) |
| IAM 역할 `<EnvName>-console-web` | `production/operator-role.yaml` 과 같은 권한 + SSM 설정·코드 묶음 읽기 + `eks:DescribeCluster`. SendTask*·Executor 직접 호출·기록 쓰기·에이전트 시크릿은 명시 거부 |
| SSM 파라미터 `/<EnvName>/console-web/config` | Cognito·CloudFront 도메인·랩 설정·코드 묶음 키 (비밀 값 없음). 인스턴스가 시작할 때 읽어 순환 참조를 피한다 |
| CloudFront VPC origin + 배포 | 캐시 끔, 요청 헤더·쿠키 그대로 전달, HTTPS 리다이렉트, IPv6 끔 |
| CloudFront Function | 접속 IP 허용 목록 (viewer-request) |

코드 전달: `package.py` 가 콘솔 파일·화면 빌드·boto3 휠을 zip 하나로 묶어 아티팩트 버킷 `console-web/` 에 올린다.
EC2 는 서비스가 시작될 때마다 SSM 설정의 `code_key` 를 보고, 바뀐 경우에만 받아 새 venv 를 만든다 (PyPI 접속 없음).

## 배포 전 확인: VPC Block Public Access

계정·리전에 VPC Block Public Access(BPA)가 `block-ingress` 로 켜져 있으면 이 구성은 배포되지 않는다.
CloudFront VPC origin 은 프라이빗 서브넷의 EC2 로 가더라도 인터넷 게이트웨이로 들어오는 트래픽으로 취급되기 때문이다
(VPC origin 생성이 "Block Public Access ... endpoint subnets" 오류로 실패). 인터넷용 ALB/NLB 도 같은 이유로 안 된다.

```bash
aws ec2 describe-vpc-block-public-access-options --query VpcBlockPublicAccessOptions.InternetGatewayBlockMode
```

`off` 가 아니면 BPA 예외를 만들지 말고, BPA 가 꺼진 계정을 쓰거나 VPC 밖에서 서버를 돌리는 구성을 검토한다.

## 무엇이 지키나

| 위협 | 막는 곳 |
| --- | --- |
| 아무나 접속 | CloudFront Function 이 `AllowedCidrs`(IPv4) 밖을 403 으로 막음 (WAF 없음, IPv6 끔). `AllowedCidrs` 를 비우면 이 검사는 없다. 그다음 Cognito 로그인 + MFA, 셀프 가입 없음 |
| EC2 직접 접속 | 퍼블릭 IP 없음. 보안 그룹은 CloudFront origin-facing 접두사 목록에서 8790 만 받음. SSH 없음(Session Manager) |
| 로그인 없이 사용 | 로그인 전에는 화면 파일도 주지 않음. API 는 401 `login_required` |
| 토큰 탈취 (XSS) | 토큰은 서버 메모리에만. 브라우저에는 무작위 세션 ID(`__Host-` HttpOnly·Secure·SameSite=Lax 쿠키)만 |
| CSRF·로그인 CSRF | POST 는 Origin 이 같은 출처여야 함. 로그인 콜백은 state 쿠키와 서버 보관 state(1회용) 둘 다 맞아야 함, nonce 확인 |
| 승인 권한 없는 사용자 승인 | 서버가 먼저 `dbops-approver` 그룹 확인 → 승인 Lambda 가 ID 토큰 서명·발급자·클라이언트·만료·그룹을 다시 검증 |
| 콘솔 서버가 스스로 승인 | 승인 Lambda 가 EC2 역할(`<EnvName>-console-web`) STS 신원을 거부 (`DENIED_APPROVER_PREFIXES`). EC2 역할은 SendTask* 명시 거부 |
| 계정 정보 노출 | 웹 모드 `/api/config` 는 계정 ID·역할 ARN 을 보내지 않음 |

남는 위험: Cognito 로그인 화면(amazoncognito.com)은 IP 제한 밖이다 (비밀번호 대입은 Cognito 잠금·MFA 로 막음). 서버가 뚫리면 메모리에 있는 로그인 사용자 토큰(최대 8시간)으로 승인할 수 있다. CloudFront → EC2 구간은 HTTP(VPC 안 프라이빗 연결)다.

## 바뀐 파일

| 파일 | 내용 |
| --- | --- |
| `workflow/src/cognito_jwt.py` | Cognito ID 토큰 검증 (RS256, 표준 라이브러리만). 승인 Lambda 와 콘솔이 같이 씀 |
| `workflow/src/approval.py` | `identity_token`(웹) 경로 추가, 콘솔 EC2 역할 STS 승인 거부 |
| `workflow/template.yaml`, `deploy.sh` | `CognitoUserPoolId`, `CognitoClientId`, `CognitoApproverGroup` 파라미터 (비우면 기존과 같음) |
| `console/web_auth.py` | 로그인 흐름, 세션, 쿠키 |
| `console/server.py` | `--web`, `--bind`. Host·Origin 검사, 세션 검사, 시작자·질문자를 로그인 사용자로 기록 |
| `console/web/src/api.js`, `App.jsx` | 401 이면 로그인으로 이동, 상단에 사용자·로그아웃 |
| `web/console-web.yaml` | Cognito, EC2, 보안 그룹, IAM, VPC origin, CloudFront, SSM 설정 |
| `web/package.py`, `deploy.sh` | EC2 묶음(zip, boto3 휠 포함) 만들기와 배포 |

## 배포

사전 조건: `bootstrap`, `harness`, `executor`, `workflow` 스택과 networking 스택(NAT 있음). us-east-1.

```bash
cd ai-agent/web
AWS_PROFILE=<profile> AWS_REGION=us-east-1 ALLOWED_CIDRS=<내 공인 IP>/32 ./deploy.sh
```

순서: 화면 빌드 → 묶음 zip → S3 업로드 → `console-web` 스택 → workflow 스택 갱신(승인 Lambda 에 Cognito 설정) → EC2 서비스 재시작.
처음 배포는 VPC origin 과 CloudFront 때문에 15~25분 걸린다. EC2 서비스는 설정이 생길 때까지 15초마다 다시 시도한다.

사용자는 관리자가 만든다 (셀프 가입 없음). 처음 로그인할 때 비밀번호를 바꾸고 MFA(TOTP)를 등록한다.

```bash
aws cognito-idp admin-create-user --user-pool-id <UserPoolId> --username <email> \
  --user-attributes Name=email,Value=<email> Name=email_verified,Value=true
aws cognito-idp admin-add-user-to-group --user-pool-id <UserPoolId> --username <email> --group-name dbops-approver
```


허용 IP 바꾸기: 같은 명령을 `ALLOWED_CIDRS` 만 바꿔 다시 실행 (쉼표로 여러 개). `ALLOWED_CIDRS` 를 비우고 실행하면 IP 검사를 끄고 Cognito 로그인만으로 막는다.

코드 갱신: `./deploy.sh` 를 다시 실행한다. 스택의 `CodeKey` 만 바뀌고, 서비스 재시작 때 새 묶음을 받는다 (인스턴스는 그대로).

삭제: `./deploy.sh cleanup` (사용자 풀 포함).

## 비용 (켜 두는 동안)

EC2 t4g.small 약 $12/월, CloudFront 요청·전송량, Cognito 소규모 무료 구간.
안 쓸 때는 EC2 를 중지할 수 있다 (그동안 CloudFront 는 오류 화면을 돌려준다).

## 시험

```bash
cd ai-agent/workflow && ../gateway/.venv/bin/python -m pytest -q tests          # 토큰 검증, 승인자 확인
cd ai-agent/console  && ../gateway/.venv/bin/python -m pytest -q tests          # 웹 모드 로그인·세션·승인 경로
cfn-lint ai-agent/web/console-web.yaml ai-agent/workflow/template.yaml
```
