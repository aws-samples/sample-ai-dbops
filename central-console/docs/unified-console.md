# 통합 콘솔에서 중앙 관리 사용

**한국어** | [English](unified-console_en.md)

통합 콘솔(`unified-console/run.py`)은 설치(`installer/`), AI 장애 대응(`ai-agent/`), 중앙 관리(`central-console/`) 서버를 함께 띄우고 한 화면에서 엽니다. 왼쪽 메뉴의 **중앙 관리**를 고르면 중앙 화면이 같은 로그인 세션으로 열리며, 별도 사용자·비밀번호를 입력하지 않습니다.

## 중앙 관리 메뉴

| 메뉴 | 경로 |
|---|---|
| 관리 상태 | `#/central/health` |
| DB 엔진별 모니터링 | `#/central/settings/monitoring` |
| 계정 · 리전 | `#/central/settings/scope` |
| 수집 주기 | `#/central/settings/schedules` |
| 일일 설정 · 스키마 수집 | `#/central/settings/daily-reporting` |
| SNS 알림 | `#/central/settings/sns` |
| 수집 스크립트 | `#/central/settings/assignments` |
| 액션별 정책 | `#/central/settings/policies` |
| 감시 대상 등록 | `#/central/settings/targets` |
| AI 분석 임계치 | `#/central/settings/ai-thresholds` |
| 진단 · 조치 카탈로그 | `#/central/catalog` |
| 실행 · 사후 리포트 | `#/central/reports` |
| 구성 변경 · 감사 기록 | `#/central/history` |

각 화면이 하는 일과 저장하는 파일은 [중앙 관리 콘솔 README](../README_ko.md#화면)에 있습니다.

화면 상단에는 관리 대상과 현재 중앙 권한이 표시됩니다. 설치 마법사의 배포에 연결된 작업공간이면 `관리 대상: <클러스터> · 네임스페이스 <네임스페이스>`, 기본 배포 전이면 `관리 대상: 아직 없음 (기본 배포 전)`, 연결 기록이 없는 작업공간이면 `관리 작업공간: <이름> · <구성 종류>`입니다. 운영 조회가 연결되지 않았으면 그 아래에 사유를 알리는 안내가 붙습니다.

설정은 `변경안 작성 → 내용 검토 → 승인 → 구성 저장` 순서로 처리하고, 운영 반영은 저장과 별도 단계입니다. 설정 화면 위쪽 안내에 현재 운영 조회와 운영 쓰기의 활성 여부가 표시됩니다. 변경 흐름, 작성자와 승인자가 같을 때의 경고, 운영 반영 결과 상태는 [README의 변경 흐름](../README_ko.md#변경-흐름)을 따릅니다.

상단 메뉴의 언어 항목에서 한국어와 English를 고릅니다. 중앙 화면의 영어 문구는 `central-console/peer-web/src/`의 `i18n-en.js`, `i18n-server-en.js`, `i18n-catalog-en.js`에 있습니다.

## 관리 작업공간

중앙 서버는 `--repo`로 받은 작업공간 하나의 구성 파일을 읽고 씁니다. 통합 실행기는 이 값을 `--central-repo`로 받습니다.

### 콘솔 호스트: 설치 마법사의 배포에 연결

콘솔 호스트의 시작 스크립트(`unified-console/host/runtime-start.py`)는 `--central-repo /var/lib/dbops-unified/central-source --central-bind-installer`로 실행합니다. 이 옵션을 주면 `unified-console/central_workspace.py`가 서비스를 시작할 때마다 작업공간을 조립하고, 중앙 관리는 **이 콘솔의 설치 마법사가 배포한 구성 하나**를 관리합니다.

| 작업공간의 내용 | 출처 |
|---|---|
| `scripts/`, `central-console/`, `ai-agent/` 등 | 릴리스 루트. `unified-console/`, `ai-agent/console/web/`, `installer/`는 넣지 않습니다(`installer/scripts/cloudwatch-scope.py`와 `installer/scripts/lib/dbops_cloudwatch_scope.py` 두 파일은 넣습니다) |
| `deploy.sh`, `alerting/`, `auto-discovery/`, `custom-metrics/`, `dashboards/`, `exporters/`, `grafana/`, `multi-account/`, `network/`, `prometheus/` | 릴리스의 `installer/`(마법사가 실제로 배포하는 소스). 루트의 같은 이름 디렉터리 대신 들어갑니다 |
| `custom-metrics/monitoring-config.yaml` | `installer/` 쪽 파일에 루트 파일의 `engine_tiers`, `daily` 블록을 덧붙인 것 |
| `config.yaml` | 마법사가 배포한 설정의 사본. 검증까지 끝난 배포 설정이 있으면 그것을, 없으면 마지막으로 생성한 설정을 씁니다. 기본 배포 전에는 마법사의 초기 설정입니다 |
| `central-console/config/installation-binding.json` | 연결 기록(프로젝트, 리전, 계정, 클러스터, 지표 백엔드, AMP 워크스페이스 ID). 기본 배포 전에는 `bound: false`입니다 |
| `management.yaml` | 없을 때만 `config/management.example.yaml`을 복사합니다 |

- 콘솔이 저장한 파일은 릴리스를 올려도 덮어쓰지 않습니다. 릴리스도 같은 파일을 바꿨으면 작업공간의 `.dbops-workspace.json`에 `conflicts`로 남습니다.
- 이 방식으로 조립하지 않은 기존 디렉터리가 그 자리에 있으면 지우지 않고 `<이름>.pre-installer-<UTC 시각>`으로 옮깁니다.
- `--central-repo`는 릴리스 디렉터리 밖이어야 합니다.
- `config.yaml`은 사본이므로 중앙 관리에서 저장하지 않습니다. 그 값은 `[설치 · 배포]` 메뉴에서 바꾸고 다시 배포합니다. 자동 발견 엔진·제외 식별자·수집 계정은 `central-console/config/discovery-overrides.json`에 덮어쓰기로 저장합니다.
- 기본 배포 전에는 `DB 엔진별 모니터링`, `계정 · 리전`, `수집 주기`, `수집 스크립트`, `감시 대상 등록` 화면이 릴리스 기본값을 조회만 하고 저장을 받지 않습니다.

### 그 밖의 실행: 작업공간을 직접 지정

`--central-bind-installer` 없이 실행하면 `--central-repo`의 기본값은 저장소 루트이고, 루트에는 `config.yaml`이 없으므로 Workshop 구성으로 읽습니다. 이때 중앙 관리는 설치 마법사가 만든 배포에 연결되지 않습니다. 다른 작업공간을 지정하려면 아래 조건을 갖춰야 합니다.

- `custom-metrics/monitoring-config.yaml`과 `scripts/lib/`(특히 `scripts/lib/dbops_manual`)가 있어야 합니다. 없으면 실행기가 시작을 거부합니다. `installer/`만 지정하면 `scripts/lib/dbops_manual`이 없어 거부됩니다.
- 중앙 서버의 상태 폴더는 통합 실행기의 `--state-dir` 아래 `central/`입니다. 다른 저장소에 연결된 상태 폴더를 다시 쓰면 중앙 서버가 시작을 거부합니다.
- 조회할 EKS 클러스터, 리전, AMP 또는 Prometheus는 아래 [조회 출처를 직접 지정](#조회-출처를-직접-지정)의 옵션으로 명시합니다.

## 운영 조회 연결

중앙 서버 옵션은 통합 실행기의 `--central-options <파일>`(JSON 배열)로 줍니다. 콘솔 호스트에서는 스택 파라미터 `CentralOptionsJson`이 이 파일이 됩니다. 받는 옵션은 `--enable-live`, `--enable-live-writes`, `--metrics-origin`, `--health-region`, `--health-workspace-id`, `--health-cluster-name`, `--health-prometheus-namespace`, `--health-prometheus-service`, `--health-prometheus-port`, `--health-prometheus-local-port`, `--health-prometheus-single-cluster`, `--diagnosis-config`, `--execution-region`, `--approval-table`, `--journal-log-group`, `--action-report-dir`, `--action-report-s3`, `--require-independent-approval`이며 그 밖의 옵션은 거부합니다.

### 설치 마법사의 배포를 따라 자동 연결

`--central-bind-installer`로 실행하고 옵션에 조회 출처(`--enable-live`, `--metrics-origin`, `--health-*`, `--diagnosis-config`)를 쓰지 않으면, 실행기가 연결 기록을 보고 조회 출처를 정합니다.

| 마법사의 지표 백엔드 | 연결 |
|---|---|
| `eks` | `aws eks update-kubeconfig`로 전용 kubeconfig(`<상태 폴더>/central-kube/<리전>--<클러스터>`)를 만들고, `db-monitoring` 네임스페이스의 `prometheus-server:80`으로 가는 포트 포워드(`127.0.0.1:19191`)를 실행기가 직접 유지합니다. 단일 클러스터 모드(`--health-prometheus-single-cluster`)로 읽습니다. 스택이 관리하는 포워드(`MetricsSourceJson`)가 같은 클러스터·네임스페이스·Service를 가리키면 그 포트를 그대로 씁니다 |
| `managed` | 배포 기록의 AMP 워크스페이스 ID로 연결합니다(`--health-workspace-id`). 호스트 역할에 그 워크스페이스 조회 권한이 있어야 합니다 |

- 실행기는 5초마다 설치 기록이 바뀌었는지 확인합니다. 연결이 달라지면 중앙 서버만 같은 포트로 다시 시작합니다.
- 기본 배포 전에는 운영 조회를 연결하지 않습니다. `eks` 백엔드에서 클러스터 접속 설정을 만들지 못하면 운영 조회 없이 실행하고 60초마다 다시 시도합니다. `managed` 백엔드에서는 조회는 연결하되, 운영 반영은 접속 설정이 만들어진 뒤에 할 수 있습니다. 사유는 중앙 화면 상단에 표시됩니다.
- 중앙 서버가 자동 연결 옵션으로 시작하지 못하면 운영 조회 없이 띄우고 `central.log`를 확인하라는 안내를 표시합니다.
- 옵션에 조회 출처를 직접 쓰면 그 값을 그대로 쓰고 자동 연결은 하지 않습니다.

### 함께 연결되는 것

`unified-console/runtime_wiring.py`가 아래를 정합니다. 연결하지 못한 항목은 옵션을 붙이지 않고 사유를 화면에 남깁니다.

- **사후 리포트**: 상태 폴더의 `action-reports/`를 `--action-report-dir`로 넘깁니다. 옵션에 `"--action-report-s3", "s3://버킷/접두사/"`를 쓰면 그 S3 접두사에서 읽습니다. 조치 실행기의 `AIOPS_ACTION_REPORT_S3`가 같은 값이어야 리포트가 보입니다.
- **실행 승인 테이블**: 이름을 추측하지 않습니다. 옵션의 `--execution-region`과 `--approval-table`, 작업공간 `management.yaml`의 `automatic_analysis`(`--central-bind-installer` 실행에서만), AI 스택의 CloudFormation export `<EnvName>-ApprovalTable` 순서로 찾고, 없으면 미구성으로 표시합니다. `--approval-table`이나 `--journal-log-group`만 쓰고 `--execution-region`을 빼면 실행기가 시작하지 않습니다.
- **수동 진단**: 상태 폴더에 `diagnosis.json`이 있으면 진단 계약 검증을 통과하고 운영 조회와 같은 출처를 가리킬 때만 `--diagnosis-config`로 넘깁니다. `--central-bind-installer` 실행에서 이 파일이 없으면 작업공간 `management.yaml`(모델과 대상)과 연결 기록으로 `diagnosis.generated.json`을 만듭니다. 모델이나 대상이 없거나 계정·리전·클러스터·지표 백엔드가 연결 기록과 다르면 만들지 않고 미구성으로 둡니다.
- **AI 분석 임계치 트리거**: `ai-agent/trigger/hostd.py`를 작업공간의 `ai-agent/config`로 실행하고 그 상태 파일을 중앙 서버에 `--ai-trigger-status-file`로 넘깁니다. `--skip-trigger`로 끕니다.

## 운영 반영

저장한 변경을 클러스터에 게시하는 것은 운영자가 켜야 합니다.

- **켜기**: 옵션에 `"--enable-live-writes"`를 넣습니다(콘솔 호스트는 `CentralOptionsJson`을 `["--enable-live-writes"]`로). 조회 연결은 계속 자동으로 정해집니다. 변경 검토 화면에 `승인된 운영 반영 실행` 버튼이 나옵니다.
- **꺼져 있을 때(기본)**: 변경 검토 화면이 `같은 작업을 호스트에서 직접 실행하는 명령`을 보여 줍니다. 수집 주기와 수집 스크립트 변경이면 아래와 같습니다.

```bash
cd <중앙 관리 작업공간>
export KUBECONFIG=<상태 폴더>/central-kube/<리전>--<클러스터>
NAMESPACE=db-monitoring bash scripts/central-sync.sh publish <engine>
NAMESPACE=db-monitoring bash scripts/central-sync.sh status <engine>
```

- 게시는 엔진 단위입니다. `scripts/central-sync.sh publish`가 그 엔진의 중앙 ConfigMap을 현재 저장된 구성으로 다시 만들고, 콘솔이 게시 버전과 ConfigMap 내용을 저장본과 대조합니다. Exporter에는 클러스터의 `custom-metrics-propagate` CronJob이 나중에 적용하므로 결과는 `게시됨 · 수집 확인 안 됨`입니다.
- 클러스터의 중앙 ConfigMap을 읽지 못하면 아무것도 쓰지 않고 끝나며(`실행하지 않음`) 다시 실행할 수 있습니다. 게시 도중 실패하면 실제 상태를 확인하기 전에는 다시 실행하지 않습니다.
- 운영 반영 요청의 응답이 끊겨도 화면이 변경 기록을 5초 간격으로 최대 10분까지 다시 읽어 결과를 보여 줍니다. 화면을 벗어나도 호스트의 작업은 계속되고 결과는 `구성 변경 · 감사 기록`에 남습니다.
- 설치 마법사에서 기본 배포나 저장된 설정 적용을 다시 실행하면 중앙 ConfigMap이 마법사의 기본 내용으로 다시 게시됩니다. 그 뒤 운영 반영을 다시 실행합니다.
- 자동 발견 게시는 승인 시점의 kubeconfig(context 이름, API 서버 주소, CA 해시)와 실행 직전 값이 같을 때만 실행합니다. 실행기는 설치 연결의 kubeconfig를 작업공간의 `.dbops-state/kube-pin.env`에 고정하고, 일일 수집기 게시는 이 고정 값 검증을 통과해야 실행합니다. `--central-bind-installer` 없이 실행한 콘솔에서는 일일 수집기 게시를 거부합니다(`kube_pin_rejected`).

화면별로 실행하는 명령과 게시 대상은 [README의 운영 반영이 하는 일](../README_ko.md#운영-반영이-하는-일)에 있습니다.

## 조회 출처를 직접 지정

마법사가 배포하지 않은 클러스터의 Prometheus를 읽거나 `--central-bind-installer` 없이 실행할 때만 필요합니다.

EKS의 `*.svc.cluster.local` 주소는 콘솔 호스트에서 직접 쓸 수 없습니다. 읽을 클러스터와 Service를 확인한 뒤 그 Service로 가는 로컬 포트 포워드를 유지합니다. 중앙 서버의 `--health-prometheus-local-port`는 **같은 호스트의 `127.0.0.1`만** 사용하며 임의 URL, 외부 프록시, 리다이렉트를 받지 않습니다.

1. 전용 kubeconfig에 조회 대상 EKS만 등록합니다. 다른 작업의 기본 Kubernetes 컨텍스트를 바꾸지 않습니다.
2. `kubectl --kubeconfig <전용 파일> --context <대상 컨텍스트> -n <모니터링 네임스페이스> get service <Prometheus 서비스>`로 이름과 포트를 확인합니다. 이 조회와 포트 포워드에는 해당 EKS의 접근 권한이 필요합니다.
3. 같은 컨텍스트에서 `kubectl --kubeconfig <전용 파일> --context <대상 컨텍스트> -n <모니터링 네임스페이스> port-forward --address 127.0.0.1 service/<Prometheus 서비스> 19090:<서비스 포트>`를 실행하고 유지합니다. 콘솔 호스트에서는 스택 파라미터 `MetricsSourceJson`에 클러스터·네임스페이스·Service·포트를 적으면 `dbops-metrics-forward` 서비스가 이 포워드를 유지합니다.
4. 옵션 파일(JSON 배열)에 아래 값을 넣습니다. 클러스터·네임스페이스·서비스는 2번에서 확인한 값으로 바꿉니다.

```json
[
  "--enable-live",
  "--health-region", "ap-northeast-2",
  "--health-cluster-name", "my-monitoring-eks",
  "--health-prometheus-namespace", "db-monitoring",
  "--health-prometheus-service", "prometheus-server",
  "--health-prometheus-port", "80",
  "--health-prometheus-local-port", "19090"
]
```

5. **중앙 관리 → 관리 상태**에서 `클러스터 · 리전`, `모니터링 출처`(`네임스페이스 / 서비스:포트`), 항목별 `원본 수집 시각`을 확인합니다. 포트 포워드가 끊기거나 조회가 실패하면 미확인으로 표시합니다. 연결됐다는 사실만으로 모든 수집 항목이 있거나 정상이라고 판정하지 않습니다.

로컬 포트는 `1024~65535`만 받습니다. 네임스페이스 없이 서비스·포트·로컬 포트만 주거나 AMP 워크스페이스와 함께 주면 서버가 시작을 거부합니다. 이 설정은 Prometheus 조회만 연결하며 `--enable-live-writes`를 켜지 않습니다.

기본 고정 질의는 `cluster="<설정한 클러스터 이름>"` 레이블이 정확히 일치하는 계열만 읽습니다. 그 레이블이 없는 지표는 미확인으로 남습니다. 실제 Prometheus의 레이블과 수집 설정을 먼저 확인하고, 표시를 채우려고 다른 클러스터로 범위를 넓히지 않습니다. AMP를 쓰면 로컬 포트 옵션 대신 같은 리전의 `--health-workspace-id`를 지정하며 SigV4 서명으로 조회합니다.

**단일 클러스터 전용 Prometheus**의 원시 지표에 `cluster` 레이블이 없으면 배열에 `"--health-prometheus-single-cluster"`를 추가할 수 있습니다. 먼저 포트 포워드의 EKS 컨텍스트와 서비스, Prometheus의 `/api/v1/status/config`에서 federation·remote-read·remote-write 수신 구성을 확인해 여러 클러스터를 합치는 저장소가 아님을 확인합니다. 다중 클러스터 저장소에는 쓰지 않습니다.

이 모드는 네임스페이스와 로컬 포트를 함께 지정해야 하며 `cluster=""`인 계열만 읽습니다. 이름이 있는 다른 클러스터의 계열을 섞지 않고, 원시 지표에 클러스터 레이블을 붙이지 않습니다. `감시 대상 등록` 목록에는 **클러스터 근거: 전용 Prometheus 연결**이 표시되고, 클러스터 레이블이 없는 관측에서는 감시 제외 변경을 만들지 않습니다.

상태 조회와 수동 진단 설정이 서로 다른 저장소를 가리키면 중앙 서버가 `health_backend_mismatch`로 시작하지 않습니다.

## 역할

통합 콘솔 서버가 검증한 Cognito 그룹을 아래 중앙 역할로 바꿉니다. 여러 그룹에 속하면 admin, approver, editor 순서로 먼저 맞는 것을 쓰고, 어느 그룹에도 없으면 `viewer`입니다. 로컬 실행(Cognito 없이 1회용 토큰으로 접속)에서는 `admin`입니다.

| Cognito 그룹 | 중앙 역할 | 허용 작업 |
|---|---|---|
| 없음 | `viewer` | 구성·카탈로그·상태·기록 조회 |
| `dbops-central-editor` | `editor` | 조회, 변경안 작성, 운영 수집 상태 조회, 진단 실행 |
| `dbops-central-approver` | `approver` | 조회, 변경안과 실행 요청 승인, 운영 수집 상태 조회, 진단 실행 |
| `dbops-central-admin` | `admin` | 위 전부와 구성 저장, 운영 반영 |

AI 조치 승인 그룹(`dbops-approver`)과 설치 그룹(`dbops-installers`)은 중앙 역할과 별개입니다. 브라우저에서 역할을 바꿔 보내도 적용되지 않습니다. 모든 API가 서버에서 역할을 다시 검사하고, 감사 기록에는 검증된 사용자 식별자가 남습니다.

## 서버 연결

통합 콘솔 서버(`ai-agent/console/server.py`)가 로그인 세션과 Host·Origin을 검증한 뒤 `/api/central/*` 요청을 loopback 중앙 서버의 `/api/*`로 전달합니다(`ai-agent/console/module_gateway.py`). 중앙 서버는 외부 인터페이스에 열지 않습니다.

중앙 서버의 통합 모드는 아래 옵션으로 켭니다. 통합 실행기는 임의의 loopback 포트와 실행 때 만든 비밀 파일로 이 명령을 대신 실행합니다.

```sh
python central-console/console.py serve \
  --repo "$PWD" \
  --state-dir /private/path/central-state \
  --host 127.0.0.1 \
  --port 8765 \
  --federation-secret-file /private/path/central-federation-secret
```

비밀 파일은 서버 실행 사용자 소유, 권한 `0600`, 32~512자의 공백 없는 ASCII 값이어야 합니다. 심볼릭 링크와 그룹·전체 읽기 권한은 받지 않습니다. 통합 콘솔 서버와 중앙 서버가 같은 파일의 값을 읽습니다. 이 값은 브라우저·로그·Git에 넣지 않습니다. 통합 모드는 `init-user`나 로컬 관리자 비밀번호를 요구하지 않으며, `--host`는 loopback IP여야 합니다.

통합 콘솔 서버가 요청마다 새로 넣는 헤더:

| 헤더 | 값 |
|---|---|
| `X-DBOps-Federation-Secret` | 비밀 파일의 값 |
| `X-DBOps-User` | 검증된 사용자 식별자. 출력 가능한 ASCII 1~200자이며 Cognito `sub`를 씁니다(로컬 실행은 `local-operator`) |
| `X-DBOps-Role` | 위 네 중앙 역할 중 하나 |
| `X-DBOps-Session` | 로그인 세션마다 다른 32~128자 URL-safe 식별자(세션 값의 SHA-256) |
| `X-DBOps-Verified-Email` | 선택. Cognito가 검증한(`email_verified`) 이메일일 때만 넣습니다. SNS 구독 신청에서 본인 이메일 확인에 씁니다 |

브라우저에서 들어온 이 헤더들은 쓰지 않고 서버에서 다시 만듭니다. 중앙 서버는 필수 헤더의 누락·중복, 다른 비밀값, loopback이 아닌 클라이언트를 거부합니다. 브라우저의 `Host`, `Origin`, 쿠키도 그대로 넘기지 않고, 중앙 요청의 Host·Origin을 loopback 주소로 바꿉니다.

`GET /api/central/session`은 `{user: {name, role}, csrf_token, authentication: "unified", live_enabled}`를 돌려줍니다. 중앙 화면은 이 CSRF 값을 이후 변경 요청의 `X-CSRF-Token`으로 보내고, 통합 콘솔 서버는 브라우저가 보낸 값을 그대로 전달합니다. 서버가 CSRF 값을 대신 채워 검사를 건너뛰지 않습니다. 로그인 세션·사용자·역할이 바뀌면 이전 CSRF 값은 쓸 수 없습니다.

통합 모드의 중앙 `/api/login`, `/api/logout`은 거부됩니다. 로그인·로그아웃은 통합 화면에서만 합니다. `--federation-secret-file` 없이 시작한 단독 콘솔은 로컬 비밀번호·세션·CSRF로 동작합니다.

## 화면 연결

통합 화면(`ai-agent/console/web`)은 `central-console/peer-web/src`를 번들에 넣어 `UnifiedCentral`을 직접 그립니다. 시작할 때 한 번 `configureTransport({api, stream, prefix: "/api/central"})`를 부릅니다. iframe이나 두 번째 로그인 화면을 쓰지 않습니다. 예전 단독 화면(`central-console/web`)은 통합 콘솔에서도 단독 실행에서도 제공하지 않습니다.

- `UnifiedCentral` props: `route`, `session`.
- 메뉴: `CENTRAL_NAV_ITEMS` export.
- 경로: `#/central/settings/<section>`, `#/central/health`, `#/central/catalog`, `#/central/reports`, `#/central/history`.
- 중앙 화면은 `/api/central/session`에서 받은 중앙 역할로만 버튼을 표시합니다. AI 승인 권한을 중앙 관리자 권한으로 보지 않습니다.
- 메뉴 이동과 로그아웃 전에는 취소할 수 있는 `console-before-navigation` 이벤트를 보내 저장하지 않은 입력을 확인합니다.
- 중앙 CSS는 `.unified-central` 안으로 제한합니다.

## 로컬 검증

AWS를 호출하지 않는 시험입니다. 저장소 루트에서 실행합니다.

```sh
python -m pytest central-console/tests/test_federation_http.py \
  central-console/tests/test_peer_settings_http.py -q
(cd central-console/peer-web && npm test)
python -m pytest central-console/tests/test_prometheus_local_connection.py \
  central-console/tests/test_console_startup.py -q
python -m pytest unified-console/tests/test_central_workspace.py -q
```

loopback HTTP로 인증 헤더·CSRF·Origin 거부, 역할별 권한, 변경안 작성→승인→저장, 소스 파일 재조회와 사용자별 감사 기록을 확인합니다. 작업공간 조립과 자동 연결 판정은 `unified-console/tests/`가 확인합니다.
