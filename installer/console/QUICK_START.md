# CloudFront 설치 콘솔

**한국어** | [English](QUICK_START_en.md)

CloudFormation 스택 하나가 CloudFront HTTPS 주소와 프라이빗 EC2 설치 호스트를 만듭니다. CloudFront는 API Gateway와 VPC link를 통해 호스트에 연결합니다. 출력의 `ConsoleUrl`을 열고 웹 마법사에서 설치 대상 VPC·서브넷·DB를 선택합니다. 모니터링 구성은 EKS에 배포합니다.

이 문서는 설치 화면만 있는 **단독 설치 콘솔**을 다룹니다. AI 장애 대응·중앙 관리까지 함께 쓰는 통합 콘솔은 [CloudFormation 하나로 통합 콘솔 설치하기](../../unified-console/host/QUICK_CREATE_ko.md)를 따릅니다. 화면별 설명은 [설치 콘솔 README](README.md)에 있습니다.

별도 로그인 서버, Cognito, 사용자 계정 등록은 필요하지 않습니다. `AllowedClientIPv4`와 선택 항목 `AdditionalClientIPv4s`에 등록한 공인 IPv4에서만 접속할 수 있습니다(IPv6로는 접속할 수 없습니다). 같은 공인 IP를 공유하는 사람은 같은 설치 권한을 갖습니다. 기본 호스트 역할은 `AdministratorAccess`이므로 운영자가 통제하는 네트워크에서 사용합니다.

## 단계별 안내

화면 캡처가 있는 단계별 안내는 [워크샵 원본](../workshop/installer/README.md)에 있습니다.

1. 설치할 AWS 계정으로 로그인하고 리전을 선택합니다.
2. 게시된 릴리스의 `quick-create.json`을 내려받습니다. 저장소의 `host/quick-create.yaml`은 다운로드 주소와 SHA256이 비어 있는 원본이라 그대로는 쓸 수 없습니다.
3. CloudFormation → 스택 생성 → 새 리소스 사용(표준) → 템플릿 파일 업로드를 선택합니다.
4. 스택 이름과 `AllowedClientIPv4`를 입력합니다. 새 계정에서는 `NetworkMode=New`를 유지합니다.
5. IAM 리소스 생성 확인란을 선택하고 스택을 생성합니다.
6. `CREATE_COMPLETE`가 되면 출력의 `ConsoleUrl`을 엽니다. 스택은 호스트의 콘솔이 응답한 뒤에 완료됩니다.
7. **기본 배포 (설치 마법사)**에서 VPC와 서로 다른 가용 영역의 프라이빗 서브넷 2개 이상을 선택합니다. DB·수집 옵션을 지정한 뒤 5단계에서 **배포 설정 검증** → **배포**를 진행합니다.

CloudFormation의 네트워크는 **설치 호스트가 실행될 위치**입니다. 웹의 네트워크는 **EKS 수집기가 실행될 위치**입니다. 스택이 만든(또는 지정한) VPC와 프라이빗 서브넷이 마법사에 기본값으로 채워지며 다른 VPC로 바꿀 수도 있습니다. EKS와 DB 사이의 통신 경로가 있어야 합니다.

### 스택 파라미터

| 파라미터 | 기본값 | 뜻 |
|---|---|---|
| `AllowedClientIPv4` | 없음 (필수) | 접속을 허용할 공인 IPv4. `/32`를 붙이지 않습니다 |
| `AdditionalClientIPv4s` | 비어 있음 | 추가로 허용할 공인 IPv4. 쉼표로 구분하고 공백과 `/32`는 넣지 않습니다. 16개까지 |
| `NetworkMode` | `New` | `New`는 호스트용 네트워크를 만들고, `Existing`은 기존 VPC를 씁니다 |
| `ExistingVpcId`, `ExistingPrivateSubnet1`, `ExistingPrivateSubnet2` | 비어 있음 | `Existing`일 때 필수 |
| `VpcCidr` | `10.76.0.0/16` | `New`일 때 만들 VPC의 대역. 연결할 네트워크와 겹치지 않게 고릅니다 |
| `InstanceType` | `t3.large` | 호스트 인스턴스 타입 (`t3.large`, `t3.xlarge`, `m6i.large`, `m6i.xlarge`) |
| `InstallerImageId` | 비어 있음 | 호스트 AMI. 비우면 스택을 만들 때의 최신 Amazon Linux 2023을 씁니다 |
| `DeployPolicyArn` | `AdministratorAccess` | 호스트 역할에 붙일 배포 권한 정책 |
| `ArtifactUrl`, `ArtifactSha256` | 릴리스가 채움 | 설치 코드의 다운로드 주소와 SHA256. 값이 맞지 않으면 설치를 중단합니다 |

### 스택이 만드는 것

- 설치 호스트: 공개 주소가 없는 EC2 한 대(암호화된 gp3 40GiB). 릴리스를 내려받아 SHA256을 확인한 뒤 배포 도구(`kubectl`, `eksctl`, `helm`, `yq`, `jq`)와 DB 클라이언트(`psql`, `sqlcmd`, `redis-cli`, MySQL 클라이언트)를 설치하고 화면을 빌드해 콘솔을 서비스(`dbmon-console`)로 띄웁니다. 준비 로그는 호스트의 `/var/log/dbmon-console-setup.log`에 남습니다.
- 호스트 역할: `AmazonSSMManagedInstanceCore`, `DeployPolicyArn`의 정책, 그리고 이 스택의 설정 파라미터와 원본 비밀을 읽는 권한. `deploy.sh`와 애드온은 이 역할로 실행됩니다.
- 접속 경로: CloudFront 배포(접속 IP를 검사하는 함수 포함) → API Gateway HTTP API → VPC link → 호스트의 8800 포트. 호스트 보안 그룹은 VPC link에서 오는 8800만 받습니다.
- `NetworkMode=New`일 때: VPC, 인터넷 게이트웨이, 퍼블릭 서브넷 1개와 NAT 게이트웨이, 서로 다른 가용 영역의 프라이빗 서브넷 2개.

출력은 `ConsoleUrl`, `InstanceId`(SSM 진단용), `VpcId`, `PrivateSubnetIds`, `DistributionId`입니다.

## 기존 VPC로 설치 호스트 배치

`NetworkMode=Existing`을 선택하고 VPC ID와 서로 다른 가용 영역의 프라이빗 서브넷 ID 2개를 입력합니다. 두 서브넷이 그 VPC에 있고 가용 영역이 서로 다른지는 스택이 확인합니다. 호스트가 릴리스와 패키지를 내려받아야 하므로 NAT 또는 중앙 네트워크를 통한 외부 접근이 필요하고, 서브넷에 남은 프라이빗 IPv4 주소가 있어야 합니다. 계정의 VPC 공개 접근 차단은 변경하지 않습니다. 기존 네트워크를 삭제하거나 라우트를 바꾸지 않습니다.

## 업데이트와 정리

- 접속 IP 변경: CloudFormation에서 스택 업데이트를 시작해 템플릿은 그대로 두고 `AllowedClientIPv4`만 바꿉니다. `UPDATE_COMPLETE` 후 다시 접속합니다. 허용되지 않은 IP로 열면 차단 화면에 현재 접속 IP가 표시됩니다.
- 회사망·VPN이 여러 공인 IPv4를 번갈아 사용하는 경우: 신뢰하는 추가 주소를 `AdditionalClientIPv4s`에 입력합니다.
- 호스트 AMI는 스택을 만들 때 고른 것으로 고정되므로, 접속 IP를 바꾸는 업데이트로 호스트가 교체되지 않습니다. 다른 변경을 함께 적용할 때는 변경 세트에서 `ConsoleHost` 교체 여부를 먼저 확인합니다. 호스트가 교체되면 그 안의 설정 초안과 배포 기록이 사라집니다.
- 설치 코드 업데이트: CloudFormation의 UserData 변경만으로 실행 중인 호스트의 코드가 갱신되지는 않습니다. 기존 콘솔에서 모니터링을 정리한 뒤 새 릴리스로 다시 설치할 수 있습니다. 기존 모니터링을 유지한 채 호스트를 옮기는 작업에서는 호스트의 `.console/`과 `.generated/`를 보존해야 합니다. 새 콘솔은 다른 콘솔의 설치를 자동으로 넘겨받지 않습니다.
- 모니터링 제거는 웹의 **정리** 화면에서 합니다. 스택을 먼저 삭제하지 않습니다.
- `NetworkMode=New`로 만든 네트워크는 스택을 삭제해도 남습니다. EKS 등 그 네트워크를 쓰는 리소스를 정리한 뒤 NAT 게이트웨이·탄력적 IP·서브넷·VPC를 직접 삭제해야 비용이 멈춥니다. 기존 VPC는 이 스택의 정리 대상이 아닙니다.

## 배포 파일 게시 (유지보수자)

고객 계정마다 이 절차를 반복하지 않습니다. 게시 계정에 `host/release-hosting.yaml` 스택을 한 번 만들어 두면, S3 공개 차단을 유지하면서 CloudFront OAC로 설치 코드와 워크샵만 제공합니다. 스택 출력의 `BucketName`과 `DownloadOrigin`을 아래 명령에 씁니다.

```bash
cd installer
python3 -m venv .venv-release
. .venv-release/bin/activate
pip install -r console/requirements.txt
python console/host/build-release.py \
  --bucket RELEASE_BUCKET --region ap-northeast-2 \
  --download-origin https://RELEASE_DISTRIBUTION.cloudfront.net \
  --output /tmp/dbmon-releases
python console/host/publish-release.py /tmp/dbmon-releases/RELEASE_ID \
  --profile PUBLISHER_PROFILE --expected-account PUBLISHER_ACCOUNT_ID
```

- `build-release.py`는 AWS를 호출하지 않습니다. 실행에 필요한 코드만 묶은 `dbmon.tgz`, 다운로드 주소와 SHA256을 채운 `quick-create.json`, `manifest.json`을 `<출력 폴더>/<릴리스 ID>/`에 만듭니다. 릴리스 ID는 압축 파일 SHA256의 앞 20자리입니다.
- 릴리스에는 `deploy.sh`·`cleanup.sh`·`config.example.yaml`과 실행 디렉터리(`console/`, `scripts/`, `custom-metrics/` 등)만 들어갑니다. `.console/`, `config.yaml`, 문서, 테스트, 이미지, 로그, 키 파일은 넣지 않고, 자격 증명 형태의 내용이 있는 파일을 만나면 빌드를 중단합니다.
- `publish-release.py`는 계정과 `Admin` 역할 세션인지 확인하고, 검토한 파일의 SHA256이 그대로인지 본 뒤 올립니다. 올린 뒤에는 익명 HTTPS 다운로드의 SHA256을 다시 비교합니다. 같은 릴리스 경로의 객체는 덮어쓰지 않으므로 릴리스 주소는 릴리스마다 고정됩니다.
- CloudFormation의 `TemplateURL`에는 S3 주소가 필요하므로, CloudFront로 제공하는 템플릿은 **내려받은 뒤 업로드**합니다.

이 installer 단독 릴리스에는 저장소 루트 `ai-agent/`가 없어 일일 변경 보고 수집기를 켤 수 없습니다(설치 콘솔과 `deploy.sh`가 배포 시작 전에 거부). 일일 보고는 `installer/`와 `ai-agent/`를 함께 싣는 통합 릴리스에서 씁니다.

SSM 포트 포워딩으로 여는 방법과 로컬 실행은 [설치 콘솔 README](README.md)에 있습니다.
