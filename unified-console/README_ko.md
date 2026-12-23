# 통합 DB 운영 콘솔

**한국어** | [English](README_en.md)

`unified-console/run.py`는 세 모듈을 함께 띄우고 `ai-agent`의 Cloudscape 화면, 테마, 로그인을 공통으로 사용합니다. 왼쪽 메뉴의 **설치 · 배포**, **AI 장애 대응**, **중앙 관리** 묶음에서 각 기능으로 이동합니다. 세 기능은 같은 화면 안에서 열리며, 중앙 관리에 따로 로그인하지 않습니다.

| 메뉴 묶음 | 화면 | 실행 코드 |
|---|---|---|
| 설치 · 배포 | 설치 개요, 설치 현황 · 애드온 상태, 기본 배포 마법사, 모니터링 계정 만들기, 애드온 설치, 앱 등록 (Application Signals), 배포 작업 기록, 리소스 정리 | `installer/` |
| AI 장애 대응 | AI 스택 배포, DB 인스턴스 조사, 대상 DB, 애플리케이션 (Application Signals) | `ai-agent/` |
| 중앙 관리 | 관리 상태, DB 엔진별 모니터링, 계정 · 리전, 수집 주기, 일일 설정 · 스키마 수집, SNS 알림, 수집 스크립트, 액션별 정책, 감시 대상 등록, AI 분석 임계치, 진단 · 조치 카탈로그, 실행 · 사후 리포트, 구성 변경 · 감사 기록 | `central-console/` |

![운영 작업 공간. 세 묶음의 연결 상태와 왼쪽 메뉴를 보여 줍니다. AI 스택을 배포하기 전의 화면입니다.](workshop/assets/01-home-1.png)

- **애드온 설치** 아래에는 애드온마다 하위 메뉴가 있고, 애드온 하나가 한 화면을 씁니다: 커스텀 메트릭 등급, 중앙 동기화, 네트워크 연결, 자동 디스커버리, 일일 변경 보고 수집기, 멀티 어카운트, Application Signals (앱 계측).
- 설치기의 "AI 에이전트" 애드온은 통합 콘솔 메뉴에 나오지 않습니다(이 콘솔로 이미 설치해 둔 경우에만 애드온 목록에 보입니다). AI 장애 대응의 스택은 **AI 스택 배포** 화면에서 배포합니다.
- 상단 바의 언어 메뉴(지구본 아이콘)에서 한국어와 English를 고릅니다. 처음에는 한국어이고, 고른 언어는 브라우저에 저장되며 화면을 다시 불러옵니다. 영어 문구는 세 화면 소스(`ai-agent/console/web/src`, `installer/console/web/src`, `central-console/peer-web/src`)의 사전에 있습니다: 화면 문구는 `i18n-en.js`, 서버가 만든 문구는 `i18n-server-en.js`, 설치 작업 로그는 `installer/console/web/src/i18n-log-en.js`입니다. 사전에 없는 문장은 한국어로 보입니다. 영어 화면에서 시작한 AI 조사는 결과도 영어로 작성됩니다.

처음 사용하는 AWS 계정에는 [CloudFormation 하나로 통합 콘솔 설치하기](host/QUICK_CREATE_ko.md)를 따릅니다. 릴리스의 `quick-create.json`을 CloudFormation에 업로드하면 콘솔 호스트·Cognito 로그인·HTTPS 주소가 만들어집니다. 콘솔을 연 뒤 **기본 배포 마법사**에서 모니터링할 DB와 EKS·수집 옵션을 고르고, **AI 스택 배포**에서 AI 스택을 배포합니다. 기존 모니터링 스택은 콘솔 설치의 필수 조건이 아닙니다.

이미 모니터링 인프라와 AI 스택이 있으면 [기존 인프라에 통합 콘솔 배포하기](host/DEPLOYMENT_ko.md)를 확인합니다. 화면을 따라 하는 실습 안내서의 소스는 `workshop/`에 있습니다(한국어 본문 `pages/`, 영어 본문 `pages/en/`, 빌드 `build.py`, 게시 `publish.py`. 설명은 [워크샵 README](workshop/README.md)). 아래 1~3번은 로컬 실행 방법입니다.

## 1. 실행 환경 준비

Python 3.11 이상, Node.js 20 이상과 npm, AWS 프로필이 있는 Linux 또는 macOS에서 저장소 최상위 폴더를 엽니다.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r unified-console/requirements.txt
cd ai-agent/console/web
npm ci
npm run build
cd ../../..
```

화면은 `ai-agent/console/web`에서 한 번만 빌드합니다. 이 빌드가 설치(`installer/console/web/src`)와 중앙 관리(`central-console/peer-web/src`) 화면 소스를 함께 묶습니다. 빌드 결과(`ai-agent/console/web/dist/index.html`)가 없으면 `run.py`는 시작하지 않습니다.

설치 작업에는 `aws`, `kubectl`, `eksctl`, `helm`, `python3`, `jq`가 필요합니다. `yq`, `dbops-mysql`, `psql`, `sqlcmd`, `redis-cli`는 선택 도구로 표시됩니다. 설치 개요 화면의 **이 호스트의 도구**는 브라우저를 실행한 PC가 아니라 콘솔을 실행한 호스트의 명령어를 검사합니다. `installer/console/QUICK_START.md`의 호스트 구성과 IAM 권한을 준비한 뒤 배포합니다.

## 2. 세 기능 함께 열기

기존 AWS 프로필 이름과 사용할 리전으로 바꿉니다. `ENV_NAME`은 AI 스택 이름의 접두사이고(`<ENV_NAME>-workflow` 등), `INFRA_PREFIX`는 기존 모니터링 인프라의 CloudFormation Export 접두사입니다. 지정하지 않으면 `ENV_NAME=dbops-agent`, `INFRA_PREFIX=integrated-db-monitoring`, `AWS_REGION=us-east-1`을 씁니다.

```bash
export AWS_PROFILE=my-workshop
export AWS_REGION=ap-northeast-2
export ENV_NAME=dbops-agent
export PATH="$PWD/.venv/bin:$PATH"
python unified-console/run.py --port 8790 --open
```

터미널에 표시된 주소(`http://127.0.0.1:<포트>/#token=…`)로 접속합니다. 로컬 실행은 시작할 때 만든 일회용 접속 토큰을 쓰고 `127.0.0.1`에만 열립니다. Cognito 그룹을 보지 않으며, 설치 실행 권한과 중앙 관리 admin 권한으로 동작합니다.

AI 스택이 없어도 콘솔은 시작합니다. 설치 · 배포와 중앙 관리는 그대로 쓸 수 있고, AI 화면에는 연결되지 않았다는 안내가 표시됩니다. **AI 스택 배포** 화면에서 배포를 마치면 콘솔이 다시 시작하지 않고 그 자리에서 AI에 연결합니다. AI 연결을 아예 시도하지 않으려면 다음과 같이 시작합니다.

```bash
python unified-console/run.py --skip-agent --port 8790 --open
```

`--skip-agent`로 시작한 콘솔은 AI 스택을 배포해도 연결하지 않으므로, AI를 쓰려면 이 옵션을 빼고 다시 시작합니다. AI 연결 실패를 빈 조사 목록이나 정상 상태로 표시하지 않습니다.

애플리케이션 (Application Signals) 화면의 조회는 이 콘솔의 마법사로 배포한 EKS가 있거나 `DBOPS_EKS_CLUSTER=<클러스터 이름>`을 지정했을 때 켜집니다.

## 3. 관리 대상과 권한 설정

세 화면이 같은 로그인과 메뉴를 사용하더라도 AWS 리소스의 소유권은 합쳐지지 않습니다.

- 설치 · 배포는 `installer/`의 `deploy.sh`와 `cleanup.sh`를 실행합니다. 초안, 생성한 설정, 작업 기록은 상태 폴더의 `installer/`(기본 `.unified-console/installer/`)에 보관합니다.
- 중앙 관리는 `--central-repo`로 지정한 폴더(기본값은 저장소 루트)를 관리 소스로 읽고, 화면 위쪽에 관리 중인 소스를 표시합니다. 이 기본 실행에서는 설치 마법사로 배포한 구성에 연결되지 않습니다. 콘솔 호스트처럼 마법사의 배포를 관리 대상으로 삼으려면 `--central-bind-installer`와 함께 `--central-repo`를 저장소 밖의 폴더로 지정합니다. 그 폴더에 관리 작업공간이 조립됩니다([중앙 관리와 설치 마법사 배포의 연결](host/CENTRAL_BINDING_ko.md)).
- AI는 `ENV_NAME`, `INFRA_PREFIX`, AWS 리전으로 정해진 AI 스택에 연결합니다. **AI 스택 배포** 화면으로 배포한 스택에는 그 화면에서 정한 접두사로 연결합니다. 조사 대상은 배포 마법사에서 고른 방식에 따라 "이 콘솔이 모니터링하는 DB"이거나 "이름이 접두사로 시작하는 DB"입니다. "이 콘솔이 모니터링하는 DB" 방식으로 배포한 콘솔 호스트에서는 콘솔이 2분마다 모니터링 대상을 다시 읽어 조사 대상 목록을 갱신합니다. 로컬 실행에서는 이 주기적 갱신이 돌지 않습니다. 자세한 내용은 [AI 스택 배포 안내](../ai-agent/AI_STACK_DEPLOYER_ko.md)에 있습니다.
- 중앙 관리의 **AI 분석 임계치**를 평가하는 트리거 관리자(`ai-agent/trigger/hostd.py`)는 `run.py`가 함께 띄웁니다. 상태는 상태 폴더의 `trigger/`, 로그는 `trigger-supervisor.log`에 남습니다. `--skip-trigger`를 주면 띄우지 않습니다.
- 일일 변경 보고 수집기는 **애드온 설치 → 일일 변경 보고 수집기**에서 켜고 `installer/deploy.sh`가 배포합니다. 배포가 끝나면 바인딩 파일 `installer/.generated/daily-reporting-binding.json`(권한 0600)이 남고, 중앙 관리는 이 파일로 보고 저장소·토픽·Secret 범위를 확인합니다. 콘솔 호스트에서는 `installer/.generated/`가 `/var/lib/dbops-unified/installer-generated`에 연결되어 코드를 갱신해도 남고, 호스트가 이 파일을 중앙 작업공간의 `.dbops-state/`로 복사합니다. 설치 절차는 [설치 콘솔 README](../installer/console/README.md)에 있습니다.

설치와 중앙 관리의 AWS 프로필을 별도로 지정할 수 있습니다.

```bash
python unified-console/run.py \
  --installer-profile monitoring-installer \
  --central-profile monitoring-operator \
  --central-repo /path/to/central-workspace \
  --state-dir /path/to/persistent-console-state
```

`--central-repo`에는 중앙 관리가 쓰는 `scripts/lib/dbops_manual`과 `custom-metrics/monitoring-config.yaml`이 있는 작업 폴더가 필요합니다. `installer/`를 그대로 지정하면 이 라이브러리가 없어 실행을 거부합니다.

중앙 관리의 실제 AWS 조회·반영은 `--central-options`로 넘기는 중앙 관리 실행 옵션으로 켭니다. 값은 옵션의 JSON 배열 파일입니다. 예를 들어 실제 조회를 켜려면:

```bash
printf '%s\n' '["--enable-live"]' > central-options.json
python unified-console/run.py --central-options central-options.json
```

받는 옵션은 `--enable-live`, `--enable-live-writes`, `--metrics-origin`, `--health-*`(조회 출처), `--diagnosis-config`, `--execution-region`, `--approval-table`, `--journal-log-group`, `--action-report-dir`, `--action-report-s3`, `--require-independent-approval`입니다. `--enable-live-writes`는 `--enable-live`와 함께, `--approval-table`과 `--journal-log-group`은 `--execution-region`과 함께 지정합니다. 운영 반영을 켜도 중앙 관리의 변경안 생성·승인·저장 단계는 유지됩니다. 상태 수집용 AMP/EKS, 진단 모델, 실행 승인 테이블 설정은 [중앙 관리 안내](../central-console/README_ko.md)를 따릅니다.

## 4. Cognito 공통 인증

콘솔 호스트(`host/quick-create.json` 또는 `host/console-host.json`으로 만든 EC2)에서는 `host/runtime-start.py`가 호스트 설정(`/var/lib/dbops-unified/host.json`)을 읽어 `AWS_REGION`, `ENV_NAME`, `INFRA_PREFIX`, `WEB_CONFIG_PARAM`(`/<EnvName>/console-web/config`)을 설정하고 다음과 같이 실행합니다.

```bash
python unified-console/run.py --web --port 8790 \
  --state-dir /var/lib/dbops-unified/modules \
  --central-repo /var/lib/dbops-unified/central-source \
  --central-options /var/lib/dbops-unified/central-options.json \
  --central-bind-installer
```

`--web`는 호스트의 인스턴스 역할로만 실행합니다. `AWS_PROFILE`, `AWS_DEFAULT_PROFILE`이나 액세스 키 환경 변수가 있으면 시작을 거부하고, `WEB_CONFIG_PARAM`이 없어도 시작하지 않습니다.

외부 진입은 CloudFront → 스트리밍 REST API → 사설 NLB → 호스트의 nginx(8800) → 콘솔(`127.0.0.1:8790`) 경로입니다. nginx는 CloudFront가 붙이는 origin 비밀 헤더가 없는 요청을 403으로 거부합니다. 설치·중앙 관리 모듈 서버는 임의의 loopback 포트에만 열리고, 실행 때 만드는 0600 파일의 비밀 값으로 콘솔의 요청을 확인합니다. AI 전용 `ai-agent/web/deploy.sh`가 아니라 통합 호스트 배포 안내([스택 하나로 설치](host/QUICK_CREATE_ko.md), [기존 인프라에 배포](host/DEPLOYMENT_ko.md))를 사용합니다.

| Cognito 그룹 | 권한 |
|---|---|
| 그룹 없음 | 화면 조회, AI 조사 시작과 질문, 중앙 관리 viewer |
| `dbops-installers` | 설치 · 배포의 설정·실행·중지·정리, AI 스택 배포·제거 |
| `dbops-central-editor` | 중앙 관리 editor (변경안 작성) |
| `dbops-central-approver` | 중앙 관리 approver (변경안 승인) |
| `dbops-central-admin` | 중앙 관리 admin (변경안 작성·승인, 구성 저장, 운영 반영) |
| `dbops-approver` | AI 조치 승인 (그룹 이름은 스택의 `ApproverGroup` 파라미터 값) |

중앙 관리 그룹이 여러 개면 admin → approver → editor 순서로 적용합니다. AI 승인 그룹으로 설치나 중앙 관리 권한이 생기지 않습니다. Cognito 그룹은 애플리케이션 기능의 권한이며, AWS IAM 권한을 대신하지 않습니다.

브라우저에는 HttpOnly 세션 쿠키만 보관하고 토큰은 서버 메모리에 둡니다. 그래서 콘솔 서비스가 다시 시작되면 다시 로그인합니다. 중앙 관리의 CSRF 검사와 승인 감사 기록을 유지하고, 로그인 세션이 끝나면 세 모듈의 API 요청을 모두 거부합니다.

## 5. 상태 보존과 종료

`Ctrl+C`는 통합 콘솔 프로세스를 종료합니다. 상태 폴더(기본 `.unified-console/`)의 설치 기록(`installer/`), 중앙 관리 SQLite 데이터(`central/console.sqlite3`), AI 스택 배포 기록(`ai-deploy/`)은 남습니다. 같은 상태 폴더로 다시 시작하면 기록을 이어서 봅니다. 상태 폴더 하나는 콘솔 하나만 쓸 수 있습니다. 상태 폴더는 실행 사용자에게만 허용하고(0700) Git에 올리지 않습니다.

설치 스크립트는 작업 폴더의 `installer/.generated/`(생성한 매니페스트, 워크스페이스 ID, 소유권 표시, 일일 보고 바인딩)도 사용합니다. `installer/ai-agent/setup/`의 배포 스크립트(예전 방식의 AI 에이전트 구성)를 실행했다면 그 폴더의 배포 표시 파일(`.trigger-deployed`, `.daily-deployed`)도 작업 폴더에 있습니다. 그래서 로컬 실행은 같은 작업 폴더에서 코드를 갱신하고, 이 파일과 상태 폴더를 함께 보존합니다. `.unified-console/`만 새 폴더에 복사해서 설치 소유권과 모든 운영 구성을 복원할 수는 없습니다. 중앙 관리로 수정한 구성 파일도 함께 보존합니다.

AWS 배포나 정리 작업이 실행 중일 때는 먼저 해당 화면의 작업 완료를 확인합니다. 콘솔 종료 시 실행 중인 로컬 작업은 중단하고 상태를 기록하지만, 이미 AWS에서 시작된 생성·삭제가 되돌려지지는 않습니다.

## 6. 확인

1. **운영 작업 공간**에서 세 묶음의 연결 상태를 확인합니다. "연결 구성됨"은 서버 연결 설정이 있다는 뜻이며, 실제 AWS 조회·설치 결과는 각 화면에서 확인합니다.
2. **설치 개요**에서 AWS 계정·리전·도구를 확인하고, **설치 현황 · 애드온 상태**에서 설치 하나를 열어 애드온과 작업 기록을 봅니다.
3. **AI 스택 배포**에서 스택 상태를 확인하고, **DB 인스턴스 조사**와 **대상 DB**를 조회합니다.
4. **중앙 관리**에서 화면 위쪽의 관리 대상(또는 관리 작업공간)과 현재 중앙 권한을 확인한 뒤, 변경안 생성 → 변경안 승인 → 승인된 구성 저장 순서를 확인합니다. 작성자가 직접 승인하면 경고와 함께 기록되고, 중앙 관리 옵션 `--require-independent-approval`을 주면 같은 사람의 승인을 거부합니다.
5. 웹 모드에서는 로그아웃 후 API가 다시 로그인을 요구하는지 확인합니다.

설치 현황의 설치 상세는 선택한 EKS의 애드온 설치 여부와 상태를 표시합니다.

![설치 상세 화면. 이 설치의 애드온과 EKS에 등록된 애드온을 보여 줍니다.](workshop/assets/02-inst-3-detail.png)

중앙 관리 화면은 위쪽에 관리 대상과 현재 권한을 표시하고, 변경안 → 승인 → 저장 절차로 설정을 바꿉니다.

![설치 마법사의 배포에 연결된 중앙 관리의 DB 엔진별 모니터링 화면](workshop/assets/06-ce-monitoring.png)
