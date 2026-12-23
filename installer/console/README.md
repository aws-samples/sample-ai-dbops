# 설치 콘솔

**한국어** | [English](README_en.md)

`deploy.sh`, 애드온 모듈, `cleanup.sh`를 브라우저에서 실행하는 웹 콘솔입니다. 화면은 React + Cloudscape(`web/`), 서버는 Python(`server.py`, `lib/`)입니다. 계정 안의 DB·VPC·EKS를 조회해 고르게 하고, 그 선택으로 `config.yaml`을 만들어 스크립트에 넘깁니다. AWS 호출은 콘솔이 실행되는 호스트의 자격 증명(인스턴스 역할 또는 `AWS_PROFILE`)으로 하며, 브라우저로 AWS 키를 보내지 않습니다.

이 문서의 경로와 명령은 `installer/`를 기준으로 합니다. CLI로 직접 배포하는 방법과 `config.yaml` 설명은 [설치기 README](../README.md)에 있습니다.

## 여는 방법

| 방법 | 접속 | 인증 | 안내 |
|---|---|---|---|
| 통합 콘솔 | 통합 콘솔의 **설치 · 배포** 메뉴 | 통합 콘솔의 로그인 | [통합 콘솔 설치](../../unified-console/host/QUICK_CREATE_ko.md), [통합 콘솔 실행](../../unified-console/README_ko.md) |
| CloudFront 설치 콘솔 | CloudFormation 출력의 `ConsoleUrl` (HTTPS) | 등록한 공인 IPv4에서만 접속 | [QUICK_START.md](QUICK_START.md), [단계별 워크샵 원본](../workshop/installer/README.md) |
| SSM 포트 포워딩 | `http://127.0.0.1:8800` | 열 때마다 새로 만드는 토큰 | 아래 [설치 호스트 만들기](#설치-호스트-만들기-ssm-방식) |
| 로컬 실행 | `http://127.0.0.1:8800` | 실행할 때 만든 토큰 | 아래 [로컬에서 실행](#로컬에서-실행) |

통합 콘솔 안에서는 같은 화면이 통합 콘솔의 메뉴·알림·로그인 아래에 들어갑니다(`web/src/UnifiedInstaller.jsx`). 단독 콘솔과 다른 점은 다음과 같습니다.

- 메뉴 이름이 조금 다릅니다(아래 [화면](#화면) 표).
- **AI 에이전트** 애드온은 메뉴에 나오지 않습니다. AI 장애 대응은 통합 콘솔의 **AI 스택 배포**가 맡습니다. 이 콘솔로 이미 설치해 둔 경우에만 애드온 목록에 나와 제거할 수 있습니다.
- 상태 폴더가 `installer/.console/`이 아니라 통합 콘솔 상태 폴더 아래의 `installer/`입니다(로컬 실행 기본값 `.unified-console/installer/`).

```
브라우저 ──▶ console/server.py (호스트의 127.0.0.1:8800)
              ├ 계정 조회: RDS·Aurora·ElastiCache·DynamoDB·VPC·서브넷·보안 그룹·EKS·Secrets Manager(목록만)
              ├ 마법사 입력 → config.yaml → deploy.sh --config (검증 / 배포 / 변경 적용)
              ├ 모니터링 계정 생성 (scripts/create-monitoring-user.sh → Secrets Manager)
              ├ 애드온 8개: 설정 적용, 이미지 준비, 동기화, 조회 권한 확인, Application Signals 설치
              ├ 앱 등록: 워크로드에 Application Signals 계측 주석
              └ cleanup.sh (계획 / 실행)
```

## 화면

| 단독 콘솔 메뉴 | 통합 콘솔 메뉴 | 하는 일 |
|---|---|---|
| 개요 | 설치 개요 | 계정·리전·실행 주체, IAM Identity Center, 배포 상태(프로젝트, 설정, EKS, 지표 백엔드, Grafana 또는 AMP·AMG, AI용 AMP 지표 미러, 알림 SNS), 이 호스트의 도구, 수집기 Pod |
| 설치 현황 | 설치 현황 · 애드온 상태 | 이 콘솔이 배포한 설치 한 건과 그 상세(애드온, 기본 구성, 앱 및 서비스, 작업 기록) |
| 기본 배포 (설치 마법사) | 기본 배포 마법사 | 다섯 단계로 설정을 만들고 검증·배포합니다 |
| 모니터링 계정 만들기 | 모니터링 계정 만들기 | DB에 읽기 전용 계정을 만들고 암호를 Secrets Manager에 저장합니다 |
| 애드온 | 애드온 설치 | 애드온 목록. 하위 메뉴에서 애드온마다 화면이 하나씩 열립니다 |
| 앱 등록 (Application Signals) | 앱 등록 (Application Signals) | 선택한 EKS의 워크로드에 계측 언어를 지정합니다 |
| 작업 기록 | 배포 작업 기록 | 실행한 작업의 상태·단계·로그 |
| 정리 | 리소스 정리 | 정리 계획을 보고 실행합니다 |

**개요**의 "이 호스트의 도구"는 브라우저를 연 PC가 아니라 콘솔 호스트를 검사합니다. `aws`, `kubectl`, `eksctl`, `helm`, `python3`, `jq`가 없으면 배포할 수 없고, `yq`·`dbops-mysql`·`psql`·`sqlcmd`·`redis-cli`는 선택으로 표시됩니다(DB 클라이언트는 모니터링 계정을 만들 때 씁니다).

## 기본 배포 마법사

| 단계 | 입력하는 것 |
|---|---|
| 1. 기본 정보 | 프로젝트 이름(소문자·숫자·하이픈, 리소스 이름 앞부분), AWS 계정, 리전. CloudFront 콘솔에서는 계정과 리전이 스택을 만든 값으로 고정됩니다 |
| 2. EKS 클러스터 | **새로 만들기**(클러스터 이름, 쿠버네티스 버전, 노드 인스턴스 타입, 노드 수 최소/기본/최대, VPC, 프라이빗 서브넷) 또는 **기존 클러스터 사용**(목록에서 선택) |
| 3. 모니터링할 DB | 계정에서 찾은 RDS·Aurora·ElastiCache 가운데 고르고, DB마다 이름·모니터링 계정·암호 비밀·등급을 정합니다. SQL Server는 대상 DB를 더 지정할 수 있습니다. DynamoDB는 스위치로 리전의 테이블 전체를 포함합니다 |
| 4. 네트워크 · 옵션 | DB 보안 그룹, VPC 피어링, 지표 백엔드(EKS 안에서 / AWS 관리형), 보관 기간과 Prometheus 디스크, AI 장애 대응용 지표 미러, Exporter HA, 기본 커스텀 메트릭 등급, CloudWatch 지표 수집, 알림과 알림 이메일, (관리형일 때) Grafana 그룹 |
| 5. 검토 및 배포 | 배포 전 확인 결과와 만들어질 `config.yaml`을 보고 **배포 설정 검증** → **배포** |

- **새 EKS의 버전과 노드 타입**은 AWS 조회 결과에서만 고릅니다. 버전은 표준 지원·연장 지원 여부를, 노드 타입은 vCPU·메모리를 함께 보여 주고, 고른 서브넷의 모든 가용 영역에서 제공되는 타입으로 좁힙니다. 목록은 x86_64 Nitro 기반 m·c·r·t 계열 가운데 2 vCPU·8GiB 이상입니다. 목록을 불러오지 못했거나 목록에 없는 값이면 다음 단계로 넘어가지 않습니다. 조회에는 `eks:DescribeClusterVersions`, `ec2:DescribeInstanceTypes`, `ec2:DescribeInstanceTypeOfferings`, `ec2:DescribeSubnets`가 필요합니다.
- **서브넷**은 서로 다른 가용 영역의 프라이빗 서브넷을 2개 이상 고릅니다. 기본 경로가 NAT·Transit Gateway 등으로 나가는 서브넷만 고를 수 있고, 퍼블릭·격리 서브넷은 비활성으로 표시됩니다.
- **Exporter HA**를 켜고 EKS를 새로 만들 때는 노드 기본 수가 Exporter 복제본 수보다 하나 이상 많아야 합니다(복제본 2개면 노드 3대).
- **암호 비밀**은 암호 문자열 그대로이거나 `password` 필드가 있는 JSON입니다. DB를 고르면 `db-monitoring/<DB 식별자>/monitor` 비밀이 있을 때 자동으로 채웁니다.
- **지표 미러**는 새 설치에서 켜져 있습니다. 끄면 통합 콘솔의 AI 장애 대응이 읽을 지표가 없습니다.
- **배포 설정 검증**은 `deploy.sh --dry-run`을 실행합니다. 도구·자격 증명·설정만 확인하고 리소스는 만들지 않습니다. 끝난 작업 화면의 **기본 배포 마법사로 돌아가기**를 누르면 5단계로 돌아옵니다.
- **배포**는 프로젝트 이름을 다시 입력해야 시작됩니다. 이미 있는 클러스터에는 `--skip-eks`로 실행합니다. 배포가 수집 검증까지 통과하면 적용 기록이 남고, 이후 5단계의 버튼은 **변경 적용**으로 바뀝니다.
- **변경 적용**은 기본 설치 상태 확인 → Prometheus 디스크 축소 여부 확인 → `deploy.sh --skip-eks` → 수집 검증 순서로 진행합니다. 애드온 화면의 **저장된 설정 적용**과 같은 작업입니다.
- 배포한 뒤에는 프로젝트·계정·리전·EKS·백엔드를 바꿔 저장할 수 없습니다. 바꾸려면 기존 설정으로 정리를 마친 뒤 새로 배포합니다.

## 모니터링 계정 만들기

DB를 고르고 관리자 계정·암호, 만들 모니터링 계정, Secrets Manager 이름을 입력한 뒤 **계정 만들기**를 누릅니다. MySQL·PostgreSQL·SQL Server를 지원하고, Oracle과 ElastiCache는 직접 만듭니다.

- 콘솔 호스트에서 DB 포트로 접속할 수 있어야 합니다. DB 보안 그룹이 호스트를 허용해야 하고, DB가 다른 VPC에 있으면 호스트 보안 그룹의 아웃바운드와 VPC 사이 경로도 필요합니다. 접속하지 못하면 계정을 만들지 않고 확인할 항목을 알려 줍니다.
- 모니터링 계정 암호는 콘솔이 무작위로 만들고, 새 암호로 로그인이 되는지 확인한 뒤에만 Secrets Manager에 저장합니다. 관리자 암호는 그 실행에만 쓰고 저장·기록하지 않습니다.
- 비밀 이름의 기본값은 `db-monitoring/<DB 식별자>/<계정>`이고 값은 암호 문자열입니다. 자동 디스커버리가 읽는 `/db-monitoring/<DB 식별자>/credentials`(JSON `username`·`password`)도 함께 만듭니다.
- 같은 이름의 비밀이 이미 있으면 덮어쓰지 않고 멈춥니다. SQL Server만 예외로, 계정과 비밀은 그대로 두고 그 계정을 지금 있는 모든 사용자 데이터베이스에 다시 등록합니다(계정을 만든 뒤에 생긴 데이터베이스용).

## 애드온

애드온 목록은 이름·방식·상태·최근 작업을 보여 주고, 이름을 누르거나 왼쪽 하위 메뉴에서 고르면 그 애드온의 화면이 열립니다. 방식이 "설정 후 다시 배포"인 애드온은 설정을 저장한 뒤 **저장된 설정 적용**으로 반영하고(프로젝트 이름 확인 필요), "콘솔에서 실행"인 애드온은 버튼이 바로 작업을 시작합니다.

![통합 콘솔의 애드온 목록과 왼쪽 하위 메뉴](../../unified-console/workshop/assets/03-addon-0-all.png)

| 애드온 | 방식 | 화면에서 하는 일 |
|---|---|---|
| 커스텀 메트릭 등급 | 설정 후 다시 배포 | **설치 마법사에서 설정**으로 기본 등급과 DB별 등급을 바꾸고 **저장된 설정 적용** |
| 중앙 동기화 | 콘솔에서 실행 | **상태 확인**, **지금 동기화**. CronJob `custom-metrics-propagate`는 기본 배포에 포함됩니다 |
| 네트워크 연결 | 설정 후 다시 배포 | 마법사 4단계의 DB 보안 그룹·VPC 피어링을 바꾸고 **저장된 설정 적용** |
| 자동 디스커버리 | 설정 후 다시 배포 | **이미지 자동 준비** → **켜기**, 발견할 DB 엔진, 지워진 DB의 수집기 자동 정리, 이미지 → **설정 저장** → **저장된 설정 적용**. **지금 발견 실행**은 CronJob을 한 번 실행하고 로그와 수집기 준비까지 확인합니다 |
| 일일 변경 보고 수집기 | 설정 후 다시 배포 | **이미지 준비** → **켜기**, 이미지 → **설정 저장** → **저장된 설정 적용**. 아래 [일일 변경 보고 수집기](#일일-변경-보고-수집기) |
| 멀티 어카운트 | 설정 후 다시 배포 | **대상 계정용 CF 템플릿 받기**, 대상 계정 목록(JSON) → **계정 설정 저장** → **조회 권한 확인** |
| AI 에이전트 | 콘솔에서 실행 | AgentCore Runtime ARN과 동작 모드를 넣고 **배포**, **제거**. 통합 콘솔에서는 이미 설치돼 있을 때만 나옵니다 |
| Application Signals (앱 계측) | 콘솔에서 실행 | 설치할 EKS를 고르고 **클러스터 접근 준비** → **계획 (dry-run)** → **설치** → **앱 등록**, **제거** |

### 자동 디스커버리

- **이미지 자동 준비**는 `auto-discovery/Dockerfile`과 호스트의 `kubectl`로 이미지를 빌드해 이 계정의 ECR `<프로젝트>/discovery-tools`에 올리고 digest를 이미지 칸에 채웁니다. 호스트에 Docker가 없으면 설치를 시도하고, 할 수 없으면 미리 빌드한 digest 이미지를 직접 입력합니다.
- 고른 엔진의 DB를 계정·리전에서 모두 찾지만, `/db-monitoring/<DB 식별자>/credentials` 비밀이 있는 DB만 수집합니다. Aurora는 인스턴스 비밀이 없으면 클러스터 식별자의 비밀을 씁니다. 비밀이 없어 건너뛴 DB는 화면에 목록으로 나옵니다.
- **지워진 DB의 수집기 자동 정리**는 콘솔에서 기본으로 켜져 있습니다. AWS에서 DB가 없어진 것을 두 번 연속 확인하면 자동 디스커버리가 만든 수집기만 지웁니다.
- 끄거나 엔진을 빼면 그 대상의 발견을 멈춥니다. 이미 붙은 수집기는 남습니다.

### 멀티 어카운트

1. 현재 계정에서 자동 디스커버리를 먼저 설치합니다.
2. **대상 계정용 CF 템플릿 받기**로 `db-monitoring-target-role.yaml`을 받습니다. 이 설치의 계정 ID와 디스커버리 실행 역할 이름(`<프로젝트>-<클러스터>-db-discovery-role`)이 기본값으로 채워져 있습니다. 대상 계정의 CloudFormation에 업로드해 역할 `DBMonitoringTargetRole`을 만듭니다.
3. 대상 계정 목록을 JSON으로 저장합니다. 최대 20개입니다.

   ```json
   [{"account_id": "111122223333",
     "role_arn": "arn:aws:iam::111122223333:role/DBMonitoringTargetRole",
     "regions": ["ap-northeast-2"]}]
   ```

   `external_id`를 생략하면 `db-monitoring-<대상 계정 ID>`를 씁니다. 그 계정에서 수집하지 않을 DB는 `excluded_identifiers`에 식별자를 적습니다.
4. **조회 권한 확인**은 디스커버리 실행 역할로 대상 역할을 맡아 리전마다 RDS·ElastiCache 조회가 되는지 봅니다. DB까지의 네트워크와 자격 증명 비밀은 확인하지 않습니다. 다른 계정의 DB는 그 계정의 Secrets Manager에 `/db-monitoring/<DB 식별자>/credentials` 비밀을 직접 만들어야 수집됩니다.
5. 자동 디스커버리 화면에서 **저장된 설정 적용**을 실행합니다.

### Application Signals

- **클러스터 접근 준비**는 고른 EKS에 콘솔 호스트 역할의 access entry를 만들고(클러스터 범위의 Admin·Edit 정책이 없으면 `AmazonEKSEditPolicy` 연결), 같은 VPC의 프라이빗 API라면 호스트 보안 그룹에서 오는 443을 클러스터 보안 그룹에 허용하고, IAM OIDC 공급자를 준비합니다. 콘솔이 EC2 호스트에서 실행 중이어야 하고, 클러스터의 인증 방식에 EKS API가 켜져 있어야 합니다.
- **설치**는 `app-signals/deploy-app-signals.sh`를 실행한 뒤 add-on이 ACTIVE이고 CloudWatch Agent가 준비됐는지 확인합니다.
- **제거**는 이 설치가 만든 표시 파일이 있는 클러스터만 대상으로 합니다.

## 앱 등록

EKS를 고르면 시스템·모니터링 네임스페이스(`kube-system`, `amazon-cloudwatch`, `db-monitoring`, `cert-manager` 등)를 뺀 Deployment·StatefulSet·DaemonSet이 나옵니다. 워크로드마다 언어(Java, Python, Node.js, .NET)를 고르고 **등록**을 누르면 Pod 템플릿에 계측 주석을 붙입니다. 템플릿이 바뀌므로 Pod가 교체됩니다.

- 등록 작업은 롤아웃이 끝나고 Pod에 SDK가 주입됐는지 확인한 뒤 완료됩니다. **다시 확인**은 같은 언어로 다시 검사하고, **계측 해제**는 주석을 뗍니다.
- 그 EKS에 Application Signals가 준비돼 있지 않으면 등록 버튼이 비활성이고, 애드온 화면으로 가는 안내가 나옵니다.
- "등록된 서비스" 표는 최근 3시간 동안 그 EKS에서 Application Signals에 보고된 서비스입니다. 등록한 앱에 요청이 들어와야 나타납니다.

## 설치 현황

1. 왼쪽 메뉴에서 **설치 현황**을 엽니다. 상단의 계정·리전이 확인하려는 환경인지 봅니다.
2. **최근 배포한 설치**에서 설치 이름·EKS 클러스터·현재 상태·설치된 애드온을 확인하고 설치 이름 또는 **상세 보기**를 누릅니다. 이 콘솔의 기본 설치 한 건이 한 행입니다.
3. **애드온** 탭은 기능별 설치 여부·현재 상태·버전·최근 작업을 보여 주고, 그 아래에 EKS에 등록된 애드온 목록이 나옵니다. 조회에 실패한 항목은 **확인 불가**로 표시해 미설치와 구분합니다.
4. **기본 구성** 탭은 기본 리소스, 대상 DB, 모니터링 Pod를, **앱 및 서비스** 탭은 같은 EKS의 계측한 앱과 최근 3시간에 보고된 서비스를, **작업 기록** 탭은 이 설치의 실행 결과를 보여 줍니다.
5. **이 설치의 애드온 관리**, **이 EKS의 앱 등록**으로 이동하면 대상 EKS가 유지됩니다. **새로고침**으로 현재 상태를 다시 조회합니다.

EKS의 정상 표시는 제어 영역 상태, Application Signals는 add-on 상태, 모니터링은 상시 실행 Pod와 컨트롤러의 준비 상태를 뜻합니다. 방금 만든 Pod는 10분까지 "진행 중"으로 봅니다. DB 연결과 지표 수집 성공은 배포 작업의 실행 결과와 Grafana의 최신 지표로 따로 확인합니다. AMP·AMG는 이 콘솔의 배포 기록에 있는 워크스페이스만 표시합니다.

## 작업 기록

콘솔이 실행한 모든 작업(검증, 배포, 변경 적용, 계정 만들기, 애드온, 앱 등록, 정리)이 한 줄씩 남습니다.

- 목록은 작업 이름, 상태(실행 중·성공·실패·취소됨·중단됨), 마지막 단계, 시작·종료 시각을 보여 줍니다.
- 작업 화면은 상태·마지막 단계·종료 코드와 **로그**를 보여 줍니다. 실행 중에는 2초마다 이어 받고, **끝까지 따라가기**로 자동 스크롤을 켜고 끕니다. 실행 중인 작업은 **취소**할 수 있습니다.
- 애드온·변경 적용·앱 등록 작업은 **실행 결과** 표에 점검 항목별 결과와 확인 내용을 남깁니다. 자동 디스커버리 수집기가 DB에 닿지 못한 경우처럼 실패는 아니지만 봐야 할 항목은 경고로 표시됩니다.
- 끝난 작업 아래에는 다음에 갈 화면의 버튼이 나옵니다(설치 현황 확인, 애드온으로 돌아가기, 기본 배포 마법사로 돌아가기 등).
- 한 번에 한 작업만 실행합니다. 작업이 도는 동안 설정 저장을 포함한 변경 요청은 거부됩니다.
- 로그에서는 암호·접속 문자열의 암호·액세스 키 형태를 지우고 저장합니다.

## 정리

**정리 계획 보기**는 `cleanup.sh --dry-run`을 실행해 지울 대상을 로그로 보여 줍니다. **정리 실행**은 프로젝트 이름을 다시 입력해야 시작됩니다.

- Application Signals는 기본 파이프라인과 따로 지웁니다. 설치 기록이 남아 있으면 정리 실행을 막으므로 애드온 화면에서 먼저 제거합니다. 통합 콘솔에서 AI 스택을 배포했다면 AI 장애 대응의 **AI 스택 배포 → 제거**에서 먼저 지웁니다.
- EKS 클러스터는 이 콘솔이 "새로 만들기"로 만든 경우에만 지울 수 있고, **설치 마법사로 만든 EKS 클러스터도 지우기**를 끄면 남깁니다. 기존 클러스터에 설치했다면 네임스페이스 `db-monitoring`만 정리합니다.
- 관리형 백엔드에서는 **AMP 워크스페이스(수집한 지표)는 남기기**를 고를 수 있습니다.
- 콘솔은 `cleanup.sh`를 `--force` 없이 실행하고 스크립트의 확인 질문에 답합니다. `--force`는 같은 이름의 EKS를 묻지 않고 지우기 때문입니다.
- 지우는 것과 남기는 것은 [설치기 README](../README.md)의 "정리" 절에 있습니다.

## 화면 언어

상단의 언어 메뉴에서 한국어와 English를 고릅니다. 기본은 한국어이고, 고른 언어는 브라우저에 저장되며 고르면 화면을 다시 불러옵니다. 통합 콘솔 안에서는 통합 콘솔 상단의 언어 메뉴를 따릅니다.

- 화면 문구는 `web/src/i18n-en.js`, 서버가 만든 문구(작업 제목·결과, 점검 내용, 오류, 애드온 설명)는 `i18n-server-en.js`, 스크립트가 로그에 쓰는 한국어 줄은 `i18n-log-en.js` 사전으로 영어 화면에서 바꿔 보여 줍니다. 저장된 값과 작업 기록은 그대로이고, 사전에 없는 문구는 한국어로 남습니다.
- Grafana 대시보드는 배포 또는 변경 적용을 시작한 화면의 언어로 설치됩니다. 영어일 때 대시보드 폴더의 `i18n/en.json`으로 패널 제목과 설명을 바꿉니다.

## 설치 호스트 만들기 (SSM 방식)

고객 VPC의 프라이빗 서브넷에 EC2 한 대를 만들고, 콘솔을 `127.0.0.1:8800`에만 띄웁니다. 인바운드 규칙과 공개 주소가 없고, 브라우저는 SSM 포트 포워딩으로 붙습니다.

```bash
cd installer

# 1) installer 트리를 압축해 같은 계정의 S3에 올립니다 (installer/ 안에서 실행해야 압축 파일의 최상위가 이 트리입니다)
git archive --format=tar.gz -o dbmon.tgz HEAD
aws s3 cp dbmon.tgz s3://<bucket>/dbmon.tgz

# 2) 호스트 스택 (DB가 있는 VPC의, NAT가 있는 프라이빗 서브넷)
aws cloudformation deploy --stack-name dbmon-console --template-file console/host/console-host-cfn.yaml \
  --capabilities CAPABILITY_IAM \
  --parameter-overrides VpcId=vpc-… SubnetId=subnet-… RepoArchiveS3Uri=s3://<bucket>/dbmon.tgz

# 3) 열기 (PC에 AWS CLI v2와 Session Manager 플러그인 필요). 토큰이 붙은 주소가 브라우저로 열립니다
./console/host/open-console.sh $(aws cloudformation describe-stacks --stack-name dbmon-console \
  --query "Stacks[0].Outputs[?OutputKey=='InstanceId'].OutputValue" --output text)
```

- 호스트 역할의 권한은 `DeployPolicyArn`(기본 `AdministratorAccess`)입니다. `deploy.sh`가 EKS·IAM 역할·보안 그룹 규칙·SNS 등을 만들기 때문입니다. 더 좁힌 정책이 있으면 지정합니다.
- `open-console.sh`는 열 때마다 호스트의 토큰을 새로 바꿉니다. 이전에 받은 주소는 더 이상 쓸 수 없습니다.
- 호스트 준비 로그는 `/var/log/dbmon-console-setup.log`, 서비스 이름은 `dbmon-console`입니다.
- 호스트에는 설정 초안과 배포 기록(`.console/`, `.generated/`)이 있습니다. 정리에 이 기록이 필요하므로, 모니터링을 정리하기 전에 호스트 스택을 지우지 않습니다.
- **기존 EKS 클러스터에 설치하려면** 호스트 역할에 그 클러스터의 access entry가 필요합니다. 없으면 배포 전 확인이 "클러스터 <이름>에 접근할 수 없습니다: …"로 막습니다.

  ```bash
  aws eks create-access-entry --cluster-name <cluster> --principal-arn <호스트 역할 ARN>
  aws eks associate-access-policy --cluster-name <cluster> --principal-arn <호스트 역할 ARN> \
    --policy-arn arn:aws:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy --access-scope type=cluster
  ```

  콘솔이 새로 만든 클러스터는 만든 주체(호스트 역할)가 관리자라 따로 할 일이 없습니다. Application Signals를 다른 EKS에 설치할 때는 애드온 화면의 **클러스터 접근 준비**가 access entry를 만듭니다.
- 모니터링 계정을 만들려면 호스트에서 DB 포트로 접속할 수 있어야 합니다.

### 로컬에서 실행

```bash
cd installer
AWS_PROFILE=… AWS_REGION=… ./console/run.sh --open      # [--port 8800]
```

Node.js 18 이상(화면이 빌드돼 있지 않으면 먼저 빌드합니다)과 `python3`의 `boto3`·`PyYAML`이 필요합니다. 터미널에 출력된 토큰 붙은 주소는 그 실행에서만 유효합니다.

## 보안

- 단독 실행은 `127.0.0.1`에만 바인딩합니다. 모든 API는 토큰(`X-Console-Token`)과 Host·Origin을 검사합니다. 토큰은 URL 조각(`#token=`)으로 한 번 넘기고 브라우저의 세션 저장소에만 둡니다.
- CloudFront 콘솔에서는 CloudFront 함수가 접속 IP를 검사하고, 서버는 요청이 그 배포를 거쳤는지(원본 비밀 헤더와 호스트) 다시 확인한 뒤 토큰을 내줍니다.
- 명령은 정해 둔 인자 배열만 실행하고 셸을 거치지 않습니다. 배포·변경 적용·정리·애드온 제거는 프로젝트 이름을 다시 입력해야 실행됩니다(서버도 같은 값을 검사합니다).
- Secrets Manager는 목록만 읽고 값은 읽지 않습니다. 관리자 암호는 작업의 환경 변수로만 넘기고 로그에서 지웁니다. 콘솔 토큰은 실행하는 스크립트에 넘기지 않습니다.
- 상태는 `.console/`(권한 0700)에 둡니다: 설정 초안 `draft.json`, 만든 `config.yaml`(0600), 작업 상태와 로그 `jobs/`, 콘솔 전용 kubeconfig `kube/`, 배포·적용 기록. `CONSOLE_DATA_DIR`로 위치를 바꿀 수 있습니다. 사용자의 기본 kubeconfig는 건드리지 않습니다.
- 작업이 도는 동안 콘솔을 재시작하지 않습니다. 정상 종료와 SIGTERM에서는 실행 중인 작업을 중지하고 완료 기록을 최대 8초 동안 저장합니다. 완료를 확인하지 못한 작업은 **중단됨**(`interrupted`)으로 남습니다. 이미 AWS가 접수한 생성·삭제는 되돌아가지 않으므로 다시 시작한 뒤 리소스 상태를 확인합니다.
- 같은 설치 폴더는 한 콘솔만 쓸 수 있습니다(`.console/server.lock`). 상태 폴더를 바꿔 실행해도 이 잠금은 유지됩니다. 코드를 갱신할 때는 `.console/`과 `.generated/`를 보존합니다.

## 배포 전 확인 (preflight)

마법사 5단계와 배포 요청에서 다음을 확인하고, 오류가 있으면 배포를 시작하지 않습니다.

| 확인 | 이유 |
|---|---|
| 관리형 백엔드인데 IAM Identity Center가 없거나, 고른 Grafana 그룹을 찾지 못함 | AMG를 만들 수 없습니다 |
| 새로 만들기인데 버전·노드 타입이 지금 AWS 목록에 없거나 서브넷의 가용 영역이 2개 미만 | EKS 생성이 중간에 실패합니다 |
| 새로 만들기인데 같은 이름의 EKS가 이미 있고 이 콘솔이 만든 것이 아님 | 정리할 때 그 클러스터를 지우게 됩니다. 다른 이름을 쓰거나 "기존 클러스터 사용"을 고릅니다 |
| 이 콘솔이 만든 EKS인데 버전·VPC·서브넷·노드 설정이 선택값과 다름 | 다시 배포해도 EKS 생성 설정은 바뀌지 않습니다 |
| 클러스터에 다른 Helm 릴리스 `prometheus`가 있음 | `deploy.sh`가 같은 릴리스 이름을 써서 클러스터 단위 리소스(ClusterRole `prometheus-server`)가 충돌합니다 |
| 클러스터의 `db-monitoring`에 모니터링이 이미 있는데 이 콘솔의 배포 기록이 없음 | 다른 콘솔의 설치를 넘겨받지 않습니다 |
| Prometheus 디스크를 지금보다 작게 지정함 | PV는 줄일 수 없습니다 |
| 클러스터에 접근할 수 없음 | 호스트 역할의 EKS access entry가 없으면 `kubectl`·`helm`이 실패합니다 |

## AI 에이전트 애드온의 소유권 확인

단독 콘솔의 AI 에이전트 애드온(`installer/ai-agent/`)은 이름이 `aiops-`로 시작하는 리소스를 씁니다. 배포와 정리 전에 기존 리소스의 `dbops-installer-owner` 태그를 모두 확인하고, 다른 설치의 것이거나 태그가 없는 리소스가 있으면 중단하고 보존합니다.

- 새 Lambda·IAM 정책·DynamoDB·EventBridge·SNS·SQS·S3에 소유권 태그를 기록하고, Lambda Layer는 버전 설명에 같은 값을 기록합니다.
- IAM 정책이 다른 역할이나 사용자와 공유돼 있으면 갱신하지 않습니다.
- 로컬 `.generated/console-ai-owner` 파일만으로 기존 리소스를 넘겨받거나 지우지 않습니다.
- 리소스가 없는 것과 권한 부족·조회 실패를 구분합니다. 조회가 실패하면 먼저 권한을 확인합니다.
- 사전 조건은 같은 계정·리전의 READY 상태 AgentCore Runtime과 IAM 역할 `aiops-lambda-role`입니다. 정리는 이 Runtime과 실행 역할을 지우지 않습니다. 통합 콘솔의 AI 스택 배포가 만든 Runtime은 이 애드온에 연결할 수 없습니다.
- 스크립트를 직접 실행할 때는 `INSTALLER_PROJECT_NAME`에 모니터링 설치의 프로젝트 이름을 넣습니다. 콘솔은 이 값을 자동으로 넘깁니다.

기본 호스트 역할(`AdministratorAccess`)에는 이 확인에 필요한 권한이 들어 있습니다. 좁힌 정책을 쓴다면 배포·정리 권한에 더해 아래 권한이 필요합니다. 이 표는 전체 배포 정책이 아닙니다.

| 대상 리소스 | 소유권 확인과 기록에 쓰는 권한 |
|---|---|
| Lambda `aiops-invoke-harness` | `lambda:GetFunction`, `lambda:ListTags`, `lambda:TagResource` |
| Lambda Layer `aiops-dependencies` | `lambda:ListLayerVersions` (소유권은 버전 설명에 기록) |
| IAM 정책 `aiops-agent-policy` | `iam:GetPolicy`, `iam:ListPolicyTags`, `iam:ListEntitiesForPolicy`, `iam:TagPolicy` |
| EventBridge `aiops-alarm-to-agent`, `aiops-scheduled-health-check` | `events:DescribeRule`, `events:ListTagsForResource`, `events:TagResource` |
| DynamoDB `aiops-approvals`, `aiops-reports` | `dynamodb:DescribeTable`, `dynamodb:ListTagsOfResource`, `dynamodb:TagResource` |
| SNS `aiops-reports` | `sns:GetTopicAttributes`, `sns:ListTagsForResource`, `sns:TagResource` |
| SQS `aiops-dlq` | `sqs:GetQueueUrl`, `sqs:ListQueueTags`, `sqs:TagQueue` |
| S3 `aiops-config-<account>-<region>` | `s3:GetBucketTagging`, `s3:PutBucketTagging` |

## 일일 변경 보고 수집기

DB 파라미터·스키마 변경을 하루 한 번 모아 비교하고 SNS 메일로 보고하는 수집기(`daily.reporting_service`, Deployment `ai-daily-reporting`)입니다. 설치 콘솔의 애드온 화면 또는 `deploy.sh`만으로 배포합니다. 보고 대상 DB·수신자·시각은 중앙 콘솔의 일일 보고 화면에서 정합니다. DB에는 조회만 합니다.

1. **이미지 준비**: 저장소 루트의 `ai-agent/`를 빌드 문맥으로 `ai-agent/daily/Dockerfile`을 빌드하고, 이미지 안의 RDS CA 번들 SHA-256과 실행 사용자(10001)를 확인한 뒤 ECR `<프로젝트>/daily-reporting`에 올립니다. 저장소가 없으면 태그 불변(IMMUTABLE)·푸시할 때 스캔·Project 태그로 만들고, 태그가 불변이 아니거나 이 설치의 Project 태그가 없는 저장소에는 올리지 않습니다. 결과(`<계정>.dkr.ecr.<리전>.amazonaws.com/<프로젝트>/daily-reporting@sha256:<digest>`, 빌드 시각, 번들 SHA-256)는 콘솔 데이터 폴더의 `daily-reporting-image.json`에 남습니다. Docker가 없는 호스트에서 이미지를 직접 입력할 때는 이 계정·리전 ECR `<프로젝트>/daily-reporting` 저장소에 올린 이미지의 digest만 씁니다. 중앙 콘솔이 다른 이미지를 거부하므로 설치 콘솔의 설정 저장과 `deploy.sh`도 다른 계정·리전·저장소 이미지와 태그만 지정한 값을 받지 않습니다.
2. **켜기**와 이미지를 **설정 저장**한 뒤 **저장된 설정 적용**을 누르면 콘솔이 `deploy.sh --config … --skip-eks`를 실행합니다. 설정 키는 `monitoring.daily_reporting.{enabled,image,storage_class,state_size}`이고, `storage_class`(기본 gp3)·`state_size`(기본 1Gi)는 `config.yaml`에서만 바꿉니다.
3. `deploy.sh`의 `deploy_daily_reporting`은 경보 설정 뒤에 돌며 이미지 digest 확인, KMS 키(회전 사용), S3 버킷(퍼블릭 차단·소유자 강제·SSE-KMS·TLS 강제·버전 관리), 기본 보고 토픽(`alias/aws/sns` 암호화), IRSA 역할·정책, 매니페스트, rollout과 파드 안 설정 검증, 바인딩 기록 순서로 진행합니다. 다시 배포해도 같은 단계를 탑니다.

- 네임스페이스가 `db-monitoring`이 아니면 `enabled: true`를 거부합니다. 중앙 콘솔이 수집기 설정을 `db-monitoring`에만 게시하기 때문입니다.
- `installer/` 옆에 저장소 루트 `ai-agent/`가 있는 통합 릴리스 전용입니다. installer 단독 릴리스(`console/host/build-release.py`)에서는 애드온 화면의 켜기·이미지 준비가 막히고, 설정 저장과 `deploy.sh`의 설정 로드가 배포 시작 전에 `enabled: true`를 거부합니다.
- 끄고 다시 배포하면 바인딩 파일을 Deployment 상태와 관계없이 먼저 `enabled: false`로 바꿉니다. 바꾸지 못해도 이 플랫폼이 만든 Deployment는 복제본 0개로 멈추고, 배포는 실패(종료 코드 1)로 끝나 끄기를 완료로 보고하지 않습니다. 계약에 맞지 않는 바인딩(예: `<프로젝트>/collector` 이미지로 쓴 파일)은 고치지 않고 그대로 둡니다. 중앙 콘솔도 이 파일을 거부하므로 게시에 쓰이지 않으며, 로그 안내대로 파일을 지우고 다시 배포합니다. 다른 설치의 바인딩은 건드리지 않습니다. Deployment 조회가 실패하면 멈추지만, 이 설치가 수집기를 배포한 기록(바인딩·`.generated/daily-reporting-manifest.yaml`)이 없으면 경고만 남기고 계속합니다.
- 설정 ConfigMap `ai-daily-reporting-config`는 없을 때만 만듭니다. 중앙 콘솔이 게시한 설정은 다시 배포해도 덮어쓰지 않습니다.
- 상태 PVC `ai-daily-reporting-state`도 없을 때만 만듭니다. `storage_class`·`state_size`는 처음 만들 때만 쓰이고, 이미 있는 PVC와 값이 다르면 경고만 남기고 PVC는 그대로 둡니다(수집 기록 보존). 크기 늘리기는 자동으로 하지 않습니다. StorageClass의 `allowVolumeExpansion`을 확인하고 경고에 나온 `kubectl patch pvc` 명령으로 직접 늘립니다. StorageClass 변경·축소는 새 PVC로 옮기는 일이라 사람이 판단합니다. 이미 있는 PVC에 `app=ai-daily-reporting` 라벨이 없으면 `cleanup.sh`의 상태 PVC 보호에서 빠지므로 경고와 직접 라벨을 붙이는 `kubectl label pvc` 명령을 남깁니다(자동으로 붙이지 않음).
- 어느 단계든 실패하면 Deployment를 복제본 0개로 두고 이유를 로그에 남깁니다. 끄면(`enabled: false`) 이 플랫폼이 만든 Deployment만 복제본 0개로 멈추고 ConfigMap·상태 PVC·S3·KMS·토픽은 남겨 다시 켜면 이어서 수집합니다.
- KMS·S3·토픽·역할은 Project·ManagedBy 태그가 이 설치와 같을 때만 재사용합니다.
- 소유 버킷의 버킷 정책은 배포할 때마다 TLS·SSE-KMS 강제 세 문장(`DenyInsecureTransport`·`DenyNonKmsPut`·`DenyOtherKmsKey`)으로 통째로 다시 씁니다. 버킷 정책에 직접 넣은 문장은 다음 배포에서 사라지므로 같은 계정 안의 추가 권한은 IAM 정책으로 줍니다. 퍼블릭 차단·객체 소유권·기본 암호화·버전 관리도 매번 같은 값으로 다시 맞춥니다.
- 새 KMS 키를 만든 뒤 별칭 연결이 실패하면 키는 별칭 없이 남고 자동으로 지우지 않습니다. 로그에 키 ID·ARN과 별칭을 직접 연결하는 `aws kms create-alias` 명령, 필요 없을 때 삭제를 예약하는 `aws kms schedule-key-deletion --pending-window-in-days 30` 명령이 나옵니다. 어느 쪽인지는 사람이 판단합니다. 별칭이 없는 채로 다시 배포하면 새 키를 또 만듭니다.
- 중앙 콘솔이 저장소·토픽·Secret 범위를 확인할 때 읽는 바인딩 파일을 `installer/.generated/daily-reporting-binding.json`(권한 0600)에 남깁니다. 저장소 접두사는 `daily-reporting`, 허용 Secret은 `db-monitoring/` 아래 이름과 `config.yaml`의 DB `password_secret_arn`·`auth_token_secret_arn`(ElastiCache AUTH 토큰) 중 같은 계정·리전의 것입니다. 수집기 IAM 정책도 같은 범위만 읽습니다.
- 수집기가 받는 Secret은 JSON 객체(`password` 필수, `username`은 Secret 값이 우선이고 없으면 서버 username) 또는 평문(값 전체가 비밀번호)입니다. MySQL·PostgreSQL·SQL Server·Oracle은 어느 형식이든 username을 얻지 못하면 `secret_invalid`로 멈춥니다. Valkey는 username이 선택이라 평문 AUTH 토큰(ElastiCache AUTH·`requirepass`)을 username 없이 password만으로 AUTH 하고(default 사용자), 서버 username이 있으면 그 ACL 사용자로 AUTH 합니다.
- 첫 수집은 기준선이라 메일이 없습니다.
- 정리(`cleanup.sh`)는 `app=ai-daily-reporting` 라벨이 붙은 Deployment·ServiceAccount·ConfigMap과 이 설치 태그가 있는 IAM 역할·정책, 이 설치가 만든 ECR 저장소만 지웁니다. S3 버킷·KMS 키·보고 토픽은 지우지 않고 이름과 직접 삭제 방법을 안내합니다. 상태 PVC(`app=ai-daily-reporting`)가 남아 있으면 정리 전체를 멈춥니다. 수집기를 복제본 0개로 멈추고 `/state/daily-reporting.db`와 S3 `daily-reporting/` 접두사를 보관한 뒤 PVC를 직접 지우고 다시 정리합니다.

### RDS CA 번들 SHA-256 갱신

이미지는 Amazon RDS 전역 CA 번들(`https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem`)을 빌드 때 받아 `ai-agent/daily/Dockerfile`의 `ARG RDS_CA_BUNDLE_SHA256`과 대조합니다. 번들 파일은 저장소에 넣지 않으므로 빌드 호스트가 이 주소에 접속할 수 있어야 합니다. AWS가 번들을 바꿔 빌드가 기대값·실제값을 출력하며 실패하면 다음 순서로 갱신합니다.

1. 공식 URL에서 번들을 받아 SHA-256을 직접 계산합니다(예: `sha256sum global-bundle.pem`).
2. AWS 문서의 인증서 교체 공지 등으로 바뀐 것이 맞는지 확인합니다.
3. `ARG RDS_CA_BUNDLE_SHA256` 기본값을 새 값으로 바꾸는 커밋을 만든 뒤 **이미지 준비**를 다시 실행합니다.

이미지 기록의 `rds_ca_bundle_sha256`으로 어떤 번들로 빌드했는지 확인할 수 있습니다. RDS 주소(`*.rds.amazonaws.com`)는 이 번들, ElastiCache 주소(`*.cache.amazonaws.com`)는 이미지의 시스템 CA 저장소를 자동으로 씁니다. 그 밖의 주소에 TLS가 필요하면 노드 설정에 CA 번들 경로를 지정합니다.

## 테스트

```bash
cd installer
python3 -m unittest discover -s console/tests      # 서버·설정·작업·소유권·정리·배포 스크립트 검사
cd console/web && npm ci && npm run build          # 화면 빌드
npm test                                           # 화면 로직 테스트 (node --test)
```

- `console/tests`의 CloudFront 함수 테스트는 `node`를 실행합니다.
- `console/tests/test_console.py`에는 `aws` 명령을 그대로 부르는 테스트가 있으므로, AWS 자격 증명이 없는 환경에서 실행합니다.
- 실제 AWS에서 수행한 검증 기록은 [인수 테스트 결과](TEST_RESULTS.md), [전체 옵션 검증 결과](FULL_OPTION_TEST_RESULTS.md), [시나리오](TEST_SCENARIOS.md)에 있습니다.
