# 통합 콘솔 코드 묶음

**한국어** | [English](PACKAGING_en.md)

콘솔 호스트에 올리는 코드는 `unified-console/host/package.py`가 만드는 압축 파일 하나입니다. 저장소 최상위에서 공통 화면을 빌드한 뒤 실행합니다. 패키저 자체는 Python 표준 라이브러리와 Git만 사용하며 AWS 호출이나 Python 의존성 다운로드를 하지 않습니다.

```bash
cd ai-agent/console/web
npm ci
npm run build
cd ../../..
python3 unified-console/host/package.py --output /tmp/dbops-unified-release
```

출력은 압축 파일·manifest·체크섬 파일의 경로와 SHA256, 크기, 파일 수를 담은 JSON 한 줄입니다. `--output`을 생략하면 `unified-console/host/build`에 만듭니다. `unified-console-<SHA256>.tgz` 이름은 압축 파일 전체 바이트의 SHA256으로 정해집니다. 동일한 소스·실행 권한·UI 빌드 결과에서는 파일 수정 시각과 관계없이 같은 파일을 생성합니다. 기존의 같은 이름 파일이 다른 내용이면 덮어쓰지 않고 실패합니다.

묶음에 넣을 파일은 Git이 추적하는 파일과 Git이 무시하지 않는 미추적 파일에서 고릅니다. 커밋하지 않은 작업 폴더의 변경도 그대로 들어가므로, 릴리스를 만들 때는 작업 폴더의 상태를 먼저 확인합니다.

## 묶음에 들어가는 것

압축 내부의 구조는 저장소와 같습니다.

```text
UNIFIED_MANIFEST.json             파일별 SHA256·크기·실행 권한
unified-console/run.py            공통 실행기
unified-console/central_workspace.py   중앙 관리 작업공간 조립
unified-console/runtime_wiring.py      중앙 관리에 함께 연결하는 호스트 옵션
unified-console/requirements.txt  로컬 실행용 Python 의존성 목록
unified-console/host/prepare.py   호스트 구성·영구 상태 연결
unified-console/host/runtime-start.py  호스트 서비스 시작
unified-console/host/updater.py   검증된 새 버전 적용·실패 시 복원
unified-console/host/install-mysql-client.py  호스트 MySQL 클라이언트 설치
ai-agent/console/web/dist/        세 영역이 포함된 공통 UI
ai-agent/                        AI 콘솔·AI 스택 배포·정책·임계치 트리거·일일 수집 코드와 기본 구성
central-console/console.py, dbops_console/, data/diagnostic_action_catalog.json  중앙 관리 서버와 진단·조치 카탈로그
scripts/, custom-metrics/, ...   중앙 관리에서 읽고 적용하는 기본 소스
config/management.example.yaml   중앙 관리 구성 예제
config/management.bootstrap-example.yaml  중앙 관리 초기 구성 예제
installer/                      기본 배포·애드온·정리 실행 코드
installer/config.example.yaml   설치 구성 예제
```

루트에서는 `scripts`, `custom-metrics`, `alerting`, `prometheus`, `auto-discovery`, `multi-account`, `dynamodb`, `ha-config`, `manifests`, `dashboards`, `helm-charts`, `workshop-scenarios`, `tools` 폴더와 라이선스 파일이 들어갑니다. `ai-agent/appsignals-mcp/`에서는 콘솔의 AI 스택 배포가 쓰는 파일(`deploy-console.sh`, 템플릿, 빌드·점검 스크립트, 런타임 소스)만 들어가고, 워크스테이션용 `deploy.sh`와 테스트, 예시 호출 목록은 빠집니다.

호스트의 Python 실행 환경(`/opt/dbops-runtime`)은 호스트를 처음 만들 때 스택의 부팅 스크립트가 만들고 `boto3`와 `PyYAML`을 고정 버전으로 설치합니다. 호스트의 MySQL 클라이언트(`dbops-mysql`)가 쓰는 PyMySQL은 `install-mysql-client.py`가 해시를 고정해 설치합니다. 휠은 이 묶음에 포함하지 않습니다. 설치·중앙 관리의 개별 실행에 필요한 kubectl, eksctl, Helm, yq, DB 클라이언트 등의 도구도 부팅 스크립트와 호스트 준비 단계가 설치합니다.

실제 설치 `config.yaml`, `.generated/`, `.console/`, 상태 DB, 작업 로그, 로컬 자격증명, 테스트·문서·워크샵·node_modules·개발용 UI 소스는 제외합니다. 기존 운영 상태는 별도로 보존하며 코드 묶음으로 덮어쓰지 않습니다. 예제 구성과 프로그램이 읽는 기본 정책·쿼리 파일은 포함됩니다. Dockerfile은 제외하지만 설치 콘솔의 이미지 생성에 필요한 `installer/auto-discovery/Dockerfile`과 일일 변경 보고 수집기의 `ai-agent/daily/Dockerfile`은 포함합니다. 일일 보고 수집기 이미지는 `ai-agent/`를 빌드 문맥으로 쓰므로 그 Dockerfile이 COPY 하는 파일(`ai-agent/daily/tls/install_rds_ca.py`, `ai-agent/daily/ca-trust/README.md`, `daily/*.py`, `daily/queries/`, `requirements.txt`)과 `installer/deploy.sh`가 쓰는 `ai-agent/daily/reporting-iam-policy.json`, `ai-agent/setup/daily-reporting-install.py`·`render-daily-reporting.py`, 중앙 관리가 설정을 게시할 때 쓰는 `ai-agent/setup/daily-reporting-sync.sh`, `ai-agent/config/ai-daily.yaml`·`daily-reporting.yaml`을 필수 파일(`DAILY_REPORTING_FILES`)로 확인합니다. RDS CA 번들 파일은 묶음에 넣지 않고 이미지 빌드 때 받습니다.

심볼릭 링크·특수 파일·32MiB를 넘는 파일·자격증명 형태의 내용·필수 실행 파일 누락·UI 자산 누락이 발견되면 생성을 중단합니다. 패키지에 포함되는 소스와 빌드 결과를 검토한 뒤 배포합니다.

## 검증

검증에는 boto3와 PyYAML이 있는 Python 환경과 빌드된 공통 UI가 필요합니다. 실제 소스로 만든 압축 파일을 임시 폴더에 풀고, AWS 호출을 차단한 상태에서 세 서버와 공통 UI·중앙 관리 API를 확인합니다.

```bash
python -m unittest discover -s unified-console/host/tests -v
```

## 기존 호스트에 새 묶음 적용

호스트의 코드는 `unified-console/host/updater.py`가 바꿉니다. 호스트를 만든 템플릿에 따라 실행 경로가 다릅니다.

- **`quick-create.json`으로 만든 호스트.** 새 릴리스의 `ArtifactUrl`, `ArtifactSha256` 값으로 스택을 업데이트합니다([신규 설치 안내](QUICK_CREATE_ko.md) 10번 절). 스택이 호스트에 명령을 보내 묶음을 받고 SHA256을 대조한 뒤 updater를 실행하며, 그 결과가 성공일 때 업데이트가 끝납니다.
- **`console-host.json`으로 만든 호스트.** `deploy.py --execute --wait`가 묶음을 만들어 아티팩트 버킷에 올리고, 스택의 `CodeKey`·`CodeSha256`을 갱신한 뒤 호스트에서 updater를 실행합니다([기존 인프라 배포 안내](DEPLOYMENT_ko.md)). 스택만 갱신했다면 SSM의 Run Command에서 다음 명령을 root로 실행합니다.

```bash
/opt/dbops-runtime/bin/python \
  /opt/dbops-unified/app/unified-console/host/updater.py
```

업데이트 도구는 호스트 계정·역할과 기존 코드 버킷을 확인한 뒤 다운로드한 파일의 SHA256과 내부 manifest를 검사합니다. 검사가 끝나면 서비스를 중지하고 코드를 교체합니다. 호스트 재구성과 상태 확인에 실패하면 이전 코드를 복원하며 명령 결과는 실패로 남깁니다. 스택 설정의 SHA256이 이미 적용된 값과 같으면 코드를 바꾸지 않고, 설정이 달라졌을 때만 호스트 설정을 다시 만들고 서비스를 재시작합니다.

중앙 관리 작업공간은 `/var/lib/dbops-unified/central-source`의 일반 파일로 유지되고(콘솔이 저장한 파일은 그대로, 나머지는 새 릴리스 내용으로 갱신 — [중앙 관리와 설치 마법사 배포의 연결](CENTRAL_BINDING_ko.md)), 설치 작업 기록·생성 파일·설치 구성도 보존됩니다. AI 스택 배포의 "서비스 조사"로 등록한 조사 대상 서비스 목록은 상태 디렉터리(`/var/lib/dbops-unified/modules/ai-deploy/app_services.json`)에 있어 업데이트와 무관하게 남습니다. 워크스테이션 절차로 운영자가 서비스를 채워 둔 릴리스 폴더의 목록(`ai-agent/workflow/app_services.json`)도 새 릴리스로 옮깁니다(비어 있는 기본값이면 새 릴리스의 파일을 그대로 씁니다). 진행 중인 설치 작업은 서비스 종료 절차에 따라 중단됩니다. 이미 실행한 AWS 작업은 코드 복원으로 되돌아가지 않습니다. 이전 코드와 실패한 버전은 `/opt/dbops-unified/previous*`, `failed-*`에 남고, 적용한 릴리스는 `/var/lib/dbops-unified/installed-release.json`에 기록됩니다.

## 신규 설치용 릴리스 게시

`quick-create.json`은 코드 묶음의 다운로드 주소와 SHA256을 기본값으로 담아 게시합니다. 공통 화면을 빌드한 뒤 저장소 최상위에서 실행합니다.

```bash
python3 unified-console/host/build-release.py --bucket <코드 게시 버킷> --download-origin https://<코드 CDN 도메인> --output /tmp/dbops-unified-releases
python3 unified-console/host/publish-release.py /tmp/dbops-unified-releases/<릴리스 ID> --profile <프로필> --expected-account <계정 ID>
```

`build-release.py`는 AWS를 호출하지 않습니다. 묶음을 만들고 저장소의 `quick-create.json`에 `ArtifactUrl`·`ArtifactSha256` 기본값을 채워 `<출력 폴더>/<릴리스 ID>/`에 `unified-console.tgz`, `quick-create.json`, `manifest.json`을 둡니다. 릴리스 ID는 묶음의 SHA256과 템플릿 내용에서 만든 20자리 값이라, 템플릿만 바뀌어도 새 릴리스가 됩니다. `--download-origin`은 끝에 `/`가 없는 `https://<이름>.cloudfront.net` 형식이어야 하고, 버킷 리전은 `--bucket-region`(기본 `ap-northeast-2`)으로 지정합니다.

`publish-release.py`는 역할 이름이 `Admin`인 역할을 맡은 프로필과 `--expected-account`의 계정이 일치할 때만 실행합니다. `unified-console.tgz`와 `quick-create.json` 두 파일을 버킷의 `unified-console-releases/<릴리스 ID>/` 아래에 올리고, 올린 파일을 익명 HTTPS로 다시 받아 SHA256을 대조합니다. 게시된 릴리스는 덮어쓰지 않습니다. 게시가 끝나면 `manifest.json`의 `published`가 `true`가 되고, 템플릿의 다운로드 주소(`template_download_url`)가 출력됩니다.

워크샵 안내서(`unified-console/workshop`)의 내려받기 버튼과 업데이트 값은 이 `manifest.json`에서 나옵니다. 새 릴리스를 게시하면 `unified-console/workshop/build.py --release-manifest <릴리스 폴더>/manifest.json`으로 다시 빌드하고 `publish.py`로 게시합니다. 절차는 [워크샵 README](../workshop/README.md)에 있습니다.
