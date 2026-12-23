# 중앙 관리와 설치 마법사 배포의 연결

**한국어** | [English](CENTRAL_BINDING_en.md)

통합 콘솔 호스트의 중앙 관리는 **이 콘솔의 설치 마법사가 배포한 구성**을 관리합니다. 별도 설정은 필요 없습니다. 호스트는 `unified-console/run.py`를 `--central-bind-installer`로 실행하며, 아래 내용은 이 옵션의 동작입니다.

## 작업공간

`/var/lib/dbops-unified/central-source`는 서비스가 시작할 때마다 `unified-console/central_workspace.py`가 조립합니다.

| 내용 | 출처 | 릴리스 업데이트 때 |
|---|---|---|
| `deploy.sh`, `custom-metrics/`, `auto-discovery/`, `alerting/`, `exporters/`, `grafana/`, `prometheus/`, `multi-account/`, `network/`, `dashboards/` | 릴리스의 `installer/` (마법사가 실제로 배포하는 소스) | 콘솔이 고치지 않은 파일만 새 릴리스 내용으로 바꿉니다 |
| `scripts/`, `central-console/`, `ai-agent/` 등 | 릴리스 루트 (중앙 관리 도구) | 같음 |
| `custom-metrics/monitoring-config.yaml` | 설치 마법사 쪽 파일 + 중앙 관리가 쓰는 `engine_tiers`, `daily` 블록 | 같음 |
| `management.yaml` | 없을 때만 릴리스의 `config/management.example.yaml`로 만듭니다 | 이미 있으면 바꾸지 않습니다 |
| `config.yaml` | 설치 마법사의 배포 설정 사본 (`modules/installer`의 `applied-config.json`, 없으면 `config.yaml`). 기본 배포 전에는 마법사 첫 화면의 기본값입니다 | 배포 기록이 바뀔 때마다 다시 씁니다 |
| `central-console/config/installation-binding.json` | 연결된 배포(프로젝트·클러스터·리전·계정·백엔드) | 같음 |
| `.dbops-state/kube-pin.env`, `.dbops-state/daily-reporting-binding.json` | 연결된 클러스터의 고정 정보(pin)와 설치 마법사가 남긴 일일 변경 보고 기록의 사본 | 호스트가 관리합니다 |

- 콘솔이 저장한 파일은 업데이트로 덮어쓰지 않습니다. 릴리스도 같은 파일을 바꿨으면 `.dbops-workspace.json`의 `conflicts`와 서비스 로그(`Central workspace refreshed`)에 남습니다.
- 이전 릴리스가 만든 작업공간(릴리스 전체 사본)은 지우지 않고 `central-source.pre-installer-<UTC 시각>`으로 옮깁니다. 그 안에 저장해 둔 변경은 새 작업공간으로 자동 이관하지 않습니다.
- 기본 배포 전에는 연결된 배포가 없습니다. 중앙 관리는 열리지만 배포가 소비하는 설정(수집 주기, 수집 스크립트, 감시 대상 등)은 저장하지 않고 그 이유를 화면에 보여 줍니다.

## 운영 조회 연결

스택 파라미터 `CentralOptionsJson`, `MetricsSourceJson`을 기본값(`[]`, `{}`)으로 두면 연결을 자동으로 정합니다.

| 마법사 백엔드 | 연결 |
|---|---|
| `eks` | 서비스가 `aws eks update-kubeconfig`로 전용 kubeconfig(`modules/central-kube/<리전>--<클러스터>`)를 만들고 `db-monitoring/prometheus-server:80`으로 포트 포워드(127.0.0.1:19191)를 직접 실행합니다. 로그: `modules/central-forward.log` |
| `managed` | 배포 기록의 AMP 워크스페이스 ID로 연결합니다. 호스트 역할에 그 워크스페이스 조회 권한이 있어야 합니다 |

- 배포 기록은 서비스 시작 뒤에 생기므로 서비스가 5초마다 확인합니다. 연결이 달라지면 중앙 관리 프로세스만 다시 시작합니다(같은 포트). 중앙 관리 프로세스의 로그는 `modules/central.log`입니다.
- 클러스터가 아직 없거나 접근할 수 없으면 운영 조회 없이 실행하고 60초마다 다시 시도합니다. 사유는 중앙 관리 화면 위쪽 안내의 "자세히 보기"에 표시됩니다.
- 처음 연결할 때 그 클러스터의 컨텍스트 이름·API 서버 주소·CA 지문을 `.dbops-state/kube-pin.env`에 고정합니다. 이후 kubeconfig가 이 값과 다르면 pin을 바꾸지 않고 그 kubeconfig를 쓰지 않습니다(사유 `kube_pin_conflict`). 이때 EKS 안 Prometheus 구성에서는 운영 조회가 끊기고, 어느 구성에서든 운영 반영은 실행되지 않습니다. 같은 이름으로 클러스터를 다시 만든 경우가 여기에 해당합니다.
- `CentralOptionsJson`에 조회 출처(`--enable-live`, `--health-*` 등)를 직접 쓰면 그 값을 그대로 씁니다. 이때 kubeconfig와 포트 포워드는 `MetricsSourceJson`이 정하고(`/var/lib/dbops-unified/kubeconfig`, `dbops-metrics-forward` 서비스), 설치 pin을 쓰지 않으므로 일일 수집기 설정 게시는 실행되지 않습니다.

## 함께 연결하는 것

호스트는 조회 연결을 정할 때 아래 세 가지도 중앙 관리에 넘깁니다. 넘기지 못한 항목은 연결된 것으로 표시하지 않습니다.

| 항목 | 연결 방법 |
|---|---|
| 실행 · 사후 리포트 | 호스트의 `modules/action-reports` 폴더를 읽습니다. `CentralOptionsJson`에 `--action-report-s3 s3://<버킷>/<접두사>/`를 넣으면 그 S3 접두사를 읽습니다. 실행기가 같은 접두사에 리포트를 써야 합니다 |
| 승인 테이블 | `CentralOptionsJson`의 `--execution-region`과 `--approval-table`, 다음으로 작업공간 `management.yaml`에 적은 값을 씁니다. 둘 다 없으면 AI 스택의 CloudFormation Export `<EnvName>-ApprovalTable`을 찾습니다. Export가 없으면 미구성입니다. 테이블 이름을 추정하지 않습니다 |
| 진단 설정 | 운영자가 둔 `modules/diagnosis.json`을 씁니다. 없으면 작업공간의 `management.yaml`과 연결된 배포의 정보로 `modules/diagnosis.generated.json`을 만듭니다. 진단 모델이 선택되지 않았거나 계정·리전·클러스터·지표 출처가 배포와 다르면 만들지 않고, 사유를 `modules/diagnosis-status.json`에 남깁니다 |

승인 테이블과 진단 설정은 운영 조회가 연결됐을 때만 넘깁니다.

## 운영 반영 (수집 주기 · 수집 스크립트 배치)

저장한 변경을 클러스터에 게시하는 것은 운영자가 켜야 합니다.

- 켜기: `CentralOptionsJson`을 `["--enable-live-writes"]`로 둡니다. 조회 연결은 계속 자동으로 정해집니다. 변경 검토 화면에 **승인된 운영 반영 실행** 버튼이 생기고, admin 권한 사용자가 사유를 적어 실행합니다.
- 끄면(기본): 변경 검토 화면이 같은 작업을 호스트에서 직접 실행하는 명령을 보여 줍니다.
  ```bash
  cd /var/lib/dbops-unified/central-source
  export KUBECONFIG=/var/lib/dbops-unified/modules/central-kube/<리전>--<클러스터>
  NAMESPACE=db-monitoring bash scripts/central-sync.sh publish <engine>
  NAMESPACE=db-monitoring bash scripts/central-sync.sh status <engine>
  ```
- 게시는 엔진 단위입니다. 그 엔진의 중앙 ConfigMap 전체를 현재 저장된 구성으로 다시 게시하고, 게시 버전과 ConfigMap 내용을 읽어 저장본과 대조합니다. Exporter 반영은 클러스터의 `custom-metrics-propagate` CronJob이 수행하므로 결과는 "게시됨 · 수집 확인 안 됨"입니다.
- 클러스터에 닿지 않으면 아무것도 쓰지 않고 끝나며("실행하지 않음 (클러스터 변경 없음)") 다시 실행할 수 있습니다. 게시 도중 실패하면 실제 상태를 확인하기 전에는 다시 실행하지 않습니다.
- 초 단위 주기를 바꿔도 Prometheus의 scrape 주기는 바뀌지 않습니다(마법사의 배포 설정).
- 마법사에서 기본 배포나 **변경 적용**, 애드온 화면의 **저장된 설정 적용**을 다시 실행하면 중앙 ConfigMap이 마법사의 기본 내용으로 다시 게시됩니다. 그 뒤 운영 반영을 다시 실행합니다.

## 마법사의 배포 설정과 중앙 관리가 저장하는 값

`config.yaml`은 마법사 배포 설정의 사본이므로 중앙 관리에서 저장하지 않습니다. 마법사의 "모니터링할 DB"에 등록한 DB 목록처럼 이 파일에 있는 값은 [설치 · 배포] 메뉴에서 바꾸고 다시 배포합니다.

중앙 관리의 **DB 엔진별 모니터링**, **계정 · 리전**, **감시 대상 등록** 화면에서 바꾼 값은 `config.yaml`이 아니라 작업공간의 별도 파일에 저장합니다.

| 화면 | 저장 위치 | 클러스터 게시 도구 |
|---|---|---|
| DB 엔진별 모니터링, 계정 · 리전 (자동 발견 엔진·제외 식별자·수집 계정) | `central-console/config/discovery-overrides.json` | `scripts/central-target-sync.py` (기존 `db-discovery-config` ConfigMap 갱신) |
| 감시 대상 등록의 감시 제외 | `central-console/target-exclusions.yaml` | `scripts/central-scrape-sync.py` |
| 감시 대상 등록의 수동 등록 대상 | `central-console/manual-targets/` | `scripts/dbops-manual-target.py` |

이 게시도 운영 반영이 켜져 있을 때 변경 검토 화면에서 실행합니다.

마법사가 기본 배포나 **변경 적용**을 실행할 때 배포 스크립트는 EKS 단계 뒤에 이 작업공간을 점검합니다. 연결 기록과 kube pin, 작업공간의 게시 도구가 릴리스와 같은지, 위 파일을 바꾼 중앙 관리의 변경이 저장까지 끝났는지를 확인하고, 맞지 않으면 "중앙 재배포 사전 검증 실패"로 클러스터를 바꾸기 전에 멈춥니다. 위 파일이 있으면 Prometheus 수집 설정을 만들 때 감시 제외와 수동 등록 대상을 다시 적용합니다.
