최신 전체 옵션·7개 애드온 검증 결과는 [FULL_OPTION_TEST_RESULTS.md](FULL_OPTION_TEST_RESULTS.md)를 확인한다. 아래는 각 단계의 실행 당시 기록이다.

## 2026-11-13 — EKS 선택 옵션 실배포 검증

계정 `<ACCOUNT_ID>`, 서울 리전에서 선택 가능한 버전 7개·인스턴스 타입 289개를 조회했다. **2,023개 버전/타입 조합**은 draft → config.yaml → 실제 `deploy_eks_cluster`의 eksctl 파일 생성까지 모두 대조했다. 이 조합 검사는 외부 CLI 호출을 가로채며 AWS 리소스를 생성하지 않는다.

아래 **7개 조합은 실제 신규 EKS로 배포**했다. 기존 운영 설치와 분리한 소스 복사본·상태 디렉터리·kubeconfig를 사용했다. 운영 스크립트의 `load_config`, `validate_config`, `deploy_eks_cluster` 함수를 그대로 실행하고 EKS 단계에서 종료했다. 모니터링 전체를 일곱 번 설치한 시험은 아니다.

| Kubernetes | 노드 타입 | 최소 / 기본 / 최대 | 실제 Ready 노드 | 기본 Pod Ready | 결과 |
| --- | --- | --- | --- | --- | --- |
| 1.37 | m5a.large | 1 / 1 / 2 | 1 / 1 | 9 / 9 | 통과 |
| 1.36 | t3.large | 1 / 2 / 3 | 2 / 2 | 12 / 12 | 통과 |
| 1.35 | c6i.xlarge | 1 / 3 / 4 | 3 / 3 | 15 / 15 | 통과 |
| 1.34 | r6i.large | 1 / 1 / 2 | 1 / 1 | 9 / 9 | 통과 |
| 1.33 | m5.large | 1 / 2 / 3 | 2 / 2 | 12 / 12 | 통과 |
| 1.32 | m7i.large | 1 / 3 / 4 | 3 / 3 | 15 / 15 | 통과 |
| 1.31 | r7i.large | 1 / 1 / 2 | 1 / 1 | 9 / 9 | 통과 |

각 클러스터에서 AWS의 버전·노드 그룹 버전·인스턴스 타입·scalingConfig·VPC·서브넷과 선택값이 일치했다. EC2의 실제 타입·프라이빗 배치, kubelet 버전, 노드 Ready도 대조했다. 총 **13개 노드·81개 Pod**가 Ready다. 모든 클러스터의 vpc-cni, coredns, kube-proxy, aws-ebs-csi-driver와 eksctl이 기본 설치한 metrics-server는 ACTIVE이며 health issue가 없다.

발견하여 수정한 문제:

1. 소수/불리언 노드 수가 `int()` 변환으로 조용히 잘리는 문제를 차단했다. 최소·기본·최대에 양의 정수를 요구하며, 잘못된 값은 AWS 조회와 작업 생성 전에 거부한다.
2. 이미 만든 EKS에 `--skip-eks`로 재배포하면서 변경한 생성 옵션을 적용한 것처럼 기록할 수 있었다. 실제 기존 버전·노드 타입·수량·VPC·서브넷과 비교하여 다르면 차이를 알리고 거부한다. 별도로 변경한 EKS는 “기존 클러스터 사용”에서 선택한다.
3. 기존 클러스터 사용으로 전환했을 때 숨겨진 이전 노드 수 입력이 설정 변환을 실패시킬 수 있었다. 이 모드에서는 사용하지 않는 노드 생성 값을 결과 설정에서 제외한다. 실제 셸의 EKS 생성 생략 경로도 함께 검사했다.

화면에서도 EKS 입력 오류가 있으면 해당 단계에 머무르며, 수정 후 다음 단계로 진행하면 오류 알림을 제거한다. 동일 빌드와 실제 AWS 조회 결과를 사용하는 독립 localhost 초안에서 Chrome으로 소수·0 입력 거부 및 값 수정 후 진행/알림 제거를 확인했다. 운영 초안은 수정하지 않았다.

운영에 반영된 새 서버로 실제 시험 클러스터의 재배포 사전 검사를 실행했다. 일치하는 값은 통과했고, 생성 설정 7개 필드의 변경은 모두 차단했으며 배포 작업은 생성하지 않았다. 자동 검사는 백엔드 **129개**, 프런트엔드 **6개**, Vite 빌드와 diff 검사 통과. 최종 설치 릴리스는 `ee813f5fd57ed40af28b`, UI는 `index-Duz5dz0r.js`.

검증 후 시험 EKS 7개의 삭제가 모두 종료 코드 0으로 완료됐다. AWS API로 시험 클러스터·CloudFormation 스택·IAM 역할·OIDC 공급자·보안 그룹·네트워크 인터페이스·태그가 있는 EBS 볼륨이 남지 않고 시험 EC2 13대가 종료됐음을 확인했다. 기존 클러스터 3개는 ACTIVE다. `cleanup-final.result.json`, `cleanup-audit.json`에 정리 결과를 보관한다.

증거: 작업 공간 `artifacts/installer-option-tests-20261113/`의 `matrix-results.json`, `live-verification.json`, `live-preflight-check.result.json`, `ui-check-recovered.json`. **289개 타입을 전부 실배포한 것은 아니다.** 실제 배포는 위 7개 대표 타입이며, 다른 계정·리전·시점의 제공 용량과 할당량은 별도 조건이다.

## 이전 검증 — EKS creation selectors

- Kubernetes and node instance type now use searchable selects backed by EKS/EC2 APIs.
- Live console API: 7 supported versions; 289 x86_64 Nitro monitoring types common to ap-northeast-2a and ap-northeast-2c. Counts vary by AWS catalog.
- Standard/extended support labels and the extended-support warning verified in the deployed Chrome UI. Existing m5.large remains selectable even though AWS marks it previous-generation.
- Instance search (`m7i`) and choosing `m7i.large` verified using the identical built UI with cached live AWS responses and an isolated in-memory draft, after concurrent user activity was detected in the live console. No deployment was started by these UI checks.
- New tests cover paginated catalog results, all-AZ intersection, unavailable/invalid choices, wrong VPC, access denied, and stopping creation before launching a job.
- Backend: 122 tests passed. Frontend: 6 tests passed; production build passed.
- Workshop selection screenshots were captured from the isolated UI and annotated; no synthetic AWS results were added. Actual resource creation capacity/quota checks remain AWS deployment-time checks.

# 설치 콘솔 인수 테스트 결과

## 2026-11-13 후속: 설치 단위 상세와 앱 등록 UI

설치 현황을 리소스별 평면 목록에서 **기본 EKS 한 개를 기준으로 하는 설치 목록 → 설치 상세**로 변경했다. 상세에는 애드온 설치 여부·현재 상태·버전·최근 작업, 실제 EKS 애드온, 기본 구성, 앱·서비스, 작업 기록이 들어간다. 다른 EKS의 Application Signals를 기본 설치에 귀속시키지 않는다.

이번에는 `recording-dbmon-eks` 기본 EKS에 Application Signals를 설치했다. 앞선 시험에서 기존 `db-ai-ops-eks`에 설치했던 애드온은 유지하며, 이 설치의 상세에는 섞지 않는다. 설치 작업 `20261113T122855Z-4e4e0b`는 성공했고 실제 EKS 애드온 `v7.0.1-eksbuild.1`이 ACTIVE다.

| 시나리오 | 판정 | 확인한 내용 |
| --- | --- | --- |
| GROUP-01·02 | 통과 | 실제 Chrome에서 최근 배포 한 행 → 상세 클릭. 기본 EKS, 설치된 기능 5개, 실제 EKS 애드온 6개, 기본 모니터링 Pod 13/13을 API 결과와 대조. |
| GROUP-03 | 통과 | 적용 완료 설정 우선 사용·다른 EKS 제외·배포 기록 없는 리소스 제외·조회 거부를 확인 불가로 처리하는 회귀 검사. |
| APP-UI-01 | 통과 | 기본 EKS의 전용 Python 시험 앱을 UI에서 선택. 등록 확인 창 취소 후 작업 없음, 다시 등록 후 롤아웃 1/1·SDK 주입·완료 결과 확인. |
| APP-UI-02 | 통과 | UI의 같은 언어 다시 확인 성공. 계측 해제도 성공, SDK 제거·Pod 준비·계측 안 함 표시 확인. |
| APP-UI-03 | 통과 | 실제 HTTP 요청 30건 모두 200. `eks:recording-dbmon-eks/default` 서비스가 UI에 표시됨. 다른 EKS로 전환하면 해당 EKS의 상태와 서비스만 표시하며 애드온 관리 링크도 같은 대상을 유지. |
| APP-UI-04 | 통과 | 앱 정리 후 빈 목록 안내 확인. 접근 권한 없는 EKS에서는 조회 실패와 접근 준비 안내 확인. 요청 취소·503 복구·선택적 알림 콜백은 프런트엔드 회귀 검사. |

수정 사항: 앱 등록과 애드온 화면의 기본 대상을 설치의 EKS로 통일하고, 페이지 사이에서 선택한 EKS를 유지한다. 언어 선택 전 등록은 비활성화하며 등록·재확인·계측 해제를 구분한다. 조회 중 이전 클러스터의 응답을 버리고, 초기 조회에 알림 콜백이 없어도 화면이 정상 로드되도록 보완했다.

자동 검사 **백엔드 116개·프런트엔드 6개 및 Vite 빌드** 통과. 기존 콘솔에 배포했고 신규 설치용 릴리스는 `542e4788c24888c88c76`이다. 기본 EKS의 Application Signals와 모니터링은 유지한다. 전용 시험 앱 Deployment·ConfigMap은 계측 해제 후 제거했다. 원본 증거는 `artifacts/installer-installation-details-20261113/`에 보관한다.

## 이전 검증: 2026-11-13 기본 설치·애드온 연속 실행

현재 콘솔은 기본 설치 준비 확인 → 애드온 실행 → 리소스 준비 확인 → 결과 저장 순서로 처리한다. 설정 저장과 적용 완료를 구분하고, 실패한 단계·원인·최근 작업 링크를 표시한다. 앱 등록은 롤아웃과 실제 SDK 주입까지 확인한다. 페이지를 다시 열어도 성공·실패 결과가 유지된다.

대상은 `dbmon-console-film-1113` 설치 콘솔과 `recording-dbmon-eks` 기본 설치다. Application Signals는 기존 `db-ai-ops-eks`에 설치했다. 멀티 계정 검사는 `db-ai-ops-sso` 계정에 시험용 역할만 생성해 수행했다. 변경 전 각각 지정 계정의 Admin STS를 확인했다.

게시 릴리스: `f8ebd105b60bfd681cd3`. 설치 파일과 CF 템플릿의 S3 업로드 및 익명 HTTPS SHA256 검증을 완료했다. 웹 워크샵은 5개 장·26개 화면으로 갱신했다.

| 시나리오 | 결과 | 실제 확인한 범위 |
| --- | --- | --- |
| 기본 설치 및 설정 재적용 | 통과 | 최초 배포 완료 기록을 보존하며 설정 재적용 성공. 선택 DB 연결·필수 지표 검사 통과. 최종 상시 Pod 13/13 Ready. |
| 커스텀 메트릭·네트워크 | 통과 | 적용 기록과 실제 수집기 준비를 확인. 같은 VPC의 기존 DB 접근과 지표 조회 통과. 최근 전체 설정 적용 작업을 두 카드에서도 표시. |
| 중앙 동기화 | 통과 | 실제 Kubernetes Job 종료 후 성공. 작업 `20261113T115610Z-33ea71`. |
| 자동 발견 | 통과 | Docker 도구 준비 → ECR 이미지 빌드·digest 저장 → 설정 적용 → Valkey 노드 2개 발견 → 수집기 2개 등록·각 복제본 2개 Ready. 작업 `20261113T115456Z-0c4c4c`. Prometheus에서 자동 등록 대상의 `redis_up` 4개 모두 1, 커스텀 지표 208개 시계열 확인. |
| Application Signals | 통과 | 접근 실패 재현 → 콘솔의 클러스터 접근 준비 → 애드온 설치 및 `ACTIVE`, CloudWatch Agent 준비 확인. 작업 `20261113T111606Z-8b30e9`. |
| 앱 등록 4종 | 통과 | Python·Node.js·Java·.NET 각각 SDK 주입과 롤아웃 성공. 앱마다 HTTP 200 요청 30회 후 Application Signals 서비스 4개 보고를 API와 Chrome에서 확인. |
| 멀티 계정 | 부분 검증 | 콘솔에서 내려받은 템플릿으로 대상 역할 CF `CREATE_COMPLETE`. 실제 자동 발견 IRSA 역할로 두 계정의 RDS·캐시 API 조회 성공. 작업 `20261113T114406Z-c7a9a2`. 다른 계정의 DB 연결·지표 수집은 미실행. |
| AI 에이전트 | 조건부 | 없는 Runtime ARN을 넣으면 사전 조건 단계에서 실패하고 원인·작업 이력을 표시. 현재 대상 계정에 Runtime이 없어 Lambda 연결 배포와 실제 진단은 미실행. 이 버튼은 준비된 Runtime에 연결하며 Runtime 자체를 생성하지 않는다. |
| 오류·완료 화면 | 통과 | 접근 권한 실패, 이미지 빌드 실패, 발견 Job 실패를 실제 재현. 복구 후 새 작업 성공 및 과거 실패 이력 보존 확인. Chrome에서 결과 표·최근 작업·서비스 목록과 CF 다운로드 확인. |

자동 검증은 **콘솔 회귀 110개, 프런트엔드 5개** 통과. 수정한 셸 구문과 대상 역할 CF lint·Guard도 통과했다. 실제 AWS 배포·서비스 보고 확인과 자동 테스트 결과를 구분한다. 이번 검증은 기존 기본 설치 재적용을 포함하며, 새로운 설치 콘솔 CF 생성 검증은 아래 11/12 기록과 별개다.

### 이번에 발견해 고친 문제

1. 애드온 작업의 선행 조건·완료 근거가 남지 않음 → 작업별 입력 스냅샷과 점검 결과를 저장하고 화면에 표시.
2. 앱에 계측 주석을 붙인 즉시 성공 처리 → 실제 롤아웃·준비 Pod·SDK init container를 확인. 복제본 0개는 확인 대기로 구분.
3. 설치 호스트가 업무 EKS API에 접근하지 못함 → 명시적 접근 준비 단계와 IAM 전파 대기 처리 추가.
4. 자동 발견 Dockerfile 부재와 설치 호스트의 coreutils 패키지 충돌 → 이미지 빌드 경로와 호환되는 의존성 설치로 수정.
5. Bash 기본값 처리 때문에 비밀 이름에 잘못된 접미사가 붙음 → 비밀 이름 기본값 할당 수정.
6. Redis shard `0001` 라벨이 YAML 숫자로 해석되어 등록 실패 → 문자열로 인용.
7. 발견 Job 실패 후 Pod와 로그가 사라지거나 로그 조회 시간 초과가 원인을 덮음 → 실패 Pod 보존, 실행 로그 전달, 원래 Job 실패 상태와 원인 유지.
8. 수집기 리소스 생성만으로 발견 성공 처리 → 등록된 수집기의 롤아웃까지 확인.
9. 대상 CF 출력의 리전 목록 직렬화와 IAM 역할 설명 형식 오류 → 실제 CF 생성에 맞춰 수정. 콘솔 다운로드 파일에 현재 Hub 계정·실행 역할 기본값 반영.
10. 설정 적용 후 일부 카드가 오래된 기본 배포 기록을 표시 → 공유 설정에 영향을 주는 최신 적용 작업을 표시.

### 보존 및 한계

기본 모니터링, 자동 발견, Application Signals는 후속 사용을 위해 유지했다. 언어별 시험 앱의 Deployment·ConfigMap 8개와 대상 계정의 시험용 CF 역할은 제거했다. 기존 업무 앱·DB 데이터·다른 클러스터는 보존했다.

자동 발견의 실제 신규 등록 검증은 Valkey 대상이다. 다른 계정의 DB 통신, AI Runtime/Lambda 실제 진단, Oracle·DynamoDB, AMG 로그인은 이번 통과 범위에 포함하지 않는다. 조회 API 성공을 DB 통신 또는 진단 성공으로 표시하지 않는다.

증거는 작업 공간의 `artifacts/installer-lifecycle-20261113/`에 보관한다. 고객 안내에는 내부 검증 기록 대신 실행 순서와 확인 기준, 실제 화면 5개를 추가했다. Git commit·push는 수행하지 않았다.

## 이전 검증: 2026-11-12

실행일: 2026-11-12. [시나리오](TEST_SCENARIOS.md)의 코드 검사, 자동 테스트, 실제 AWS 실행, 브라우저 확인을 구분해 기록한다.

32개 시나리오 중 30개를 아래에 명시한 범위에서 통과했고, 별도 환경이 필요한 2개는 조건부로 남겼다. 발견한 15개 유형의 문제를 수정하고 재검증했다. 기본 설치·재설치·지표 조회·정리 경로에 알려진 실패는 남지 않았다. 모든 선택 기능과 모든 고객 환경의 정상 동작을 보증하는 결과는 아니다.

최종 게시 릴리스: `2e4259145030327682cb`. 4개 엔진·두 백엔드 및 앱 계측의 최종 실환경 검증은 `319e532a992cf52f4c97`에서 수행했다. 이후 멀티 계정 ExternalId 전달과 안내만 수정하고 회귀 검사 및 콘솔 갱신을 확인했다. 기본 배포·정리·수집 코드는 동일하다. 실제 새 CF 설치는 별도 시험 스택에서 수행한 뒤 제거했고, 기존 설치 콘솔은 상태를 보존하며 갱신했다.

자동 검증: 콘솔 회귀 81개, EKS 배선 20개, Application Signals 배선 87개, PostgreSQL 정적 검사 5개 묶음, CF lint·Guard·쉘 구문 검사를 통과했다. PostgreSQL 쿼리 59개는 실제 조회 전용 연결에서도 실행했다.

## 검증 환경

- 지정 작업 계정(`db-ai-ops`), 서울 리전.
- 운영 설치 콘솔: CloudFormation `dbmon-console-web`.
- 새 콘솔 생성 시험: `dbmon-console-acceptance-20261112` (기존 VPC 사용).
- 모니터링 시험: `workshop-dbmon-eks`. 기존 `db-ai-ops-eks`, DB·캐시 데이터는 보존한다.
- DB 입력: 기존 조회 전용 모니터링 계정과 Secrets Manager. MySQL, PostgreSQL, SQL Server, Valkey.
- 원본 로그·API 결과·스크린샷: 작업 공간 `artifacts/installer-acceptance-20261112/`. 공개 릴리스에는 포함하지 않는다.

## 시나리오별 결과

| ID | 판정 | 실행 및 근거 |
| --- | --- | --- |
| INS-01 | 통과 | 버전별 아카이브·템플릿 SHA256을 업로드 전후와 익명 HTTPS 다운로드에서 비교. 상태·자격 증명 제외 검사. |
| INS-02 | 통과 | CF lint, 프로젝트 Guard, 템플릿 회귀 검사. 실제 새 스택 CREATE_COMPLETE. |
| INS-03 | 통과 | 새 콘솔에서 계정·리전·도구 확인 및 마법사 5단계 실행. 실제 IP 변경 후 복원해도 EC2 ID 유지. |
| INS-04 | 통과 | 실제 다른 허용 IP 설정 시 HTTP 403, 원래 IP 복원 시 200. 토큰 없는 배포 401. Origin·원본 헤더 위조 회귀 검사. |
| CFG-01 | 통과 | 실제 VPC·서브넷·기존 EKS 발견. 브라우저에서 VPC 변경 시 이전 서브넷 선택 해제. |
| CFG-02 | 통과 | 4개 엔진의 실제 엔드포인트·TLS·보안 그룹·비밀 메타데이터 비교. 비밀 값은 화면·증거에 기록하지 않음. |
| CFG-03 | 통과 | 기본 EKS 백엔드의 실제 Valkey 배포·재배포, AMP·AMG 생략 확인. |
| CFG-04 | 통과 | 관리형 선택 및 Identity Center 부재 안내 확인. 새 EKS + AMP에 4개 엔진 실제 배포, 직접 조회로 각 2개 HA 복제본의 정상·최신 지표 확인. AMG는 안내대로 생략하며 로그인 시험은 범위 밖. |
| CFG-05 | 통과 | 잘못된 자료형·이름·포트·필수 값 거부. 잘못된 draft는 저장하지 않음. |
| CFG-06 | 통과 | HA 복제본·노드 여유·DynamoDB/CloudWatch 제약 회귀 검사. HA 복제본 2개 실제 배포. |
| CFG-07 | 통과 | 현재 설치의 계정·리전·프로젝트·클러스터·백엔드 전환 거부 및 기록 보존 검사. |
| JOB-01 | 통과 | 실제 계획 성공, DB 연결 실패(exit 1), 주소 복구 후 재배포 성공(exit 0). UI 상태와 로그 대조. |
| JOB-02 | 통과 | 잘못된 확인 문자열은 작업·설정·소유권을 바꾸지 않음. 실제 API 및 회귀 검사. |
| JOB-03 | 통과 | 실제 실행 중 설정 저장·중복 배포 HTTP 409. 종료 후 완료 기록을 확정할 때까지 잠금 유지 회귀 검사. |
| JOB-04 | 통과 | 새 콘솔의 계획 작업 취소 후 재실행 성공. 이전 프로세스 종료·시작 실패·완료 콜백 경합 회귀 검사. 실행 중 호스트 강제 종료는 미실행. |
| JOB-05 | 통과 | 로그 이어 읽기·DSN/암호/토큰 마스킹 회귀 검사. 실제 DB 작업 로그에서 비밀 노출 검사. |
| DEP-01 | 통과 | MySQL·PostgreSQL·SQL Server·Valkey 각각 HA 2개. 관리형/EKS 두 백엔드의 실제 배포·최신 지표 확인. 최종 EKS 상시 Pod 15개 Ready. |
| DEP-02 | 통과 | 같은 EKS에서 DB 주소 수정 후 재배포 성공, 새 클러스터 생성 없음. |
| DEP-03 | 통과 | 기존 설치 충돌·다른 콘솔 인수 거부·EKS 생성 중·AccessDenied를 없음으로 처리하지 않는 회귀 검사. |
| DEP-04 | 통과 | 시험 수집기의 DB 주소를 127.0.0.1:1로 설정 → DB 연결 실패 2개 → 작업 실패. 원래 주소 복원 후 0개. |
| OBS-01 | 통과 | 브라우저에서 EKS CREATING·실행 중 작업·아직 없는 Pod를 구분. 최종 EKS ACTIVE, 기본 백엔드, 상시 Pod 15개 Ready와 완료된 동기화 Job을 API·Kubernetes 결과와 대조. |
| OBS-02 | 통과 | 실제 Pod 안에서 promtool·amtool 통과. Prometheus 규칙 581개 healthy, 수집 대상 27개 up. Grafana 12.3.1 데이터 소스 OK·대시보드 9개. AMP 규칙 3개 네임스페이스·Alertmanager ACTIVE. 외부 이메일 발송은 범위 밖. |
| ADD-01 | 통과 | EKS·관리형 두 백엔드의 실제 즉시 동기화 성공. Kubernetes Job 완료·로그를 확인한 후 콘솔 작업이 성공으로 종료됨. 최종 EKS 동기화 작업 `20261112T140729Z-cb6050`. |
| ADD-02 | 조건부 | 유효한 digest 이미지 형식 검사·저장된 설정 표시 통과. 자동 발견용 이미지를 배포해 신규 DB를 발견하는 실환경 시험은 미실행. |
| ADD-03 | 통과 | 실제 애드온 설치 → Python 앱 자동 계측 → HTTP 요청 30개 → Application Signals 서비스 등록을 API와 Chrome에서 확인. 계측 해제·시험 앱 제거·애드온 제거까지 성공. 애드온이 남은 상태의 기본 정리는 거부됨. Java·Node.js·.NET 실제 계측은 미실행. |
| ADD-04 | 조건부 | Harness 등 사전 조건 검사와 다른 설치의 AI 리소스 보호 회귀 검사. 멀티 계정 ExternalId 누락을 수정하고 실제 셸 함수로 기본값·사용자값·잘못된 설정·STS 거부 4개 시험 통과. Harness·연결 대상 다른 계정이 없어 실제 AI/멀티 계정 배포 미실행. |
| CLN-01 | 통과 | 실제 정리 계획 성공, 기존 리소스 보존. 새 콘솔의 배포 계획도 리소스 생성 없이 종료. |
| CLN-02 | 통과 | 삭제 API 실패를 숨기지 않고 실패·소유권 보존·재시도를 허용하는 회귀 검사. 정상 삭제를 오류로 오인하지 않는 검사 포함. |
| CLN-03 | 통과 | EKS 삭제·유지 두 경로 모두 실제 성공. 유지 시 AMP와 시험 EKS 접근 규칙 제거, 기존 DB 접근 규칙 16개 보존. 기존 DB·캐시·업무 EKS도 보존. |
| CLN-04 | 통과 | 실제 전체 삭제 후 새 EKS를 만들었고, 모니터링만 정리한 뒤 같은 EKS에 기본 백엔드 4개 엔진을 재설치했다. |
| UI-01 | 통과 | 개요·마법사·작업·애드온·정리 화면, 오류 및 실행 중 표시를 실제 Chrome에서 확인. |
| DOC-01 | 통과 | 5개 장의 단계별 설명·네트워크 준비·오류 해결 절차 수정. 실제 실패 화면 2개와 빨간 박스 추가, 총 21개 이미지. 최종 CloudFront 게시와 HTTPS 파일·템플릿 일치 여부 확인. |

## 발견해 수정한 문제

1. DB 접속·필수 지표 수집 실패가 배포 성공으로 끝남 → 검증 실패 시 exit 1 및 실패 상태. 결과 요약 제목도 완료로 단정하지 않음.
2. 작업 중 draft 저장 또는 두 번째 실행이 첫 작업의 설정·소유권을 덮어쓸 수 있음 → 변경 요청 직렬화와 실행 중 거부.
3. 잘못된 확인 입력·프로세스 시작 실패가 배포 기록에 영향을 줌 → 사전 확인과 기록 롤백.
4. 정리 명령 실패가 무시되거나 정리 기록이 먼저 사라짐 → 실패 집계, 기록 보존, 성공 후에만 정리 완료 처리.
5. 소유권 원장 없는 기존 보안 그룹 규칙·AI 리소스가 삭제될 여지 → 원장/소유권이 확인된 대상만 정리.
6. EKS 조회 권한 오류 또는 생성 중 상태를 클러스터 없음으로 오인 → 없음·진행 중·조회 실패를 구분.
7. 다른 콘솔이 이미 설치된 모니터링을 새 설치처럼 인수할 수 있음 → 현재 설치 기록 없는 덮어쓰기 거부.
8. 설정만 저장한 애드온이 실행 중처럼 보이고 기본 EKS 중앙 동기화가 꺼짐으로 보임 → 저장된 설정과 실제 CronJob 상태 구분.
9. 중앙 동기화가 실제 완료 전 성공 표시 → Kubernetes Job 완료를 기다리고 실패·시간 초과를 반영.
10. 비정상 API 자료형·중복 서브넷·잘못된 복제본·시스템 namespace 계측 등의 입력 검증 누락 보완.
11. CF 접속 IP 변경 시 동적 최신 AMI가 설치 호스트 교체를 유발할 가능성 → 최초 AMI 고정. 실제 새 스택의 IP 변경에서 동일 호스트 유지 확인.
12. Aurora PostgreSQL 17에서 미지원 WAL 기능과 미설치 확장 쿼리가 수집을 실패시킴 → 지원 여부를 확인한 뒤 쿼리를 실행하고, 해당 버전과 호환되지 않는 내장 수집기 2개를 제외. 조회 전용 계정으로 커스텀 쿼리 59개를 실제 실행하여 오류 0개 확인. 미지원 기능은 지표 없음 또는 지원 여부 값으로 구분하며 정상 수치 0으로 대체하지 않음.

13. MySQL·PostgreSQL v0.16 이미지에 없는 `/-/healthy` 경로가 컨테이너 재시작을 유발 → 실제 HTTP 200을 확인한 루트 경로로 생존·준비 확인. `/metrics`를 상태 검사마다 중복 실행하지 않으며 DB 접속은 지표 검증에서 따로 확인. 기본·자동 발견·개별 배포 템플릿을 함께 수정했다. 설정 파일 변경이 실행 중인 수집기의 쿼리 캐시에 남지 않도록 재배포 시 순차 갱신하고, rollout 완료를 필수로 검사한다.

14. PostgreSQL의 같은 이름/빈 이름 공유 메모리 영역이 중복 시계열을 만들어 `/metrics`가 HTTP 500으로 응답 → 이름별 합산으로 라벨을 유일하게 만들고, 중복·NULL·빈 이름 입력의 집계 결과를 회귀 검사. 각 DB 수집기 복제본별 정상·최신 지표도 필수로 검사한다. 정기 동기화로 Pod가 교체되는 순간에는 현재 목록을 다시 조회하고 최대 60초 동안 첫 지표를 기다린다. 지속되는 실패는 그대로 실패 처리한다.

15. 멀티 계정 수집기의 AssumeRole 요청에 ExternalId가 없어 제공한 대상 역할 템플릿의 신뢰 조건과 불일치 → 템플릿 기본값을 전달하고 계정별 `external_id` 재정의도 지원. 검증·탐색·정리가 같은 함수를 사용하며, 설정에 없는 역할이나 잘못된 형식은 STS 호출 전에 거부한다. 콘솔 안내와 예제 설정도 함께 수정했다.

## 검증의 한계

이 결과는 위 계정·리전·네트워크·DB 엔진 구성에서 확인한 범위다. 다른 계정의 SCP, 사설 네트워크 출구, 서비스 쿼터, 지원하지 않는 DB 버전까지 정상 동작을 보증하지 않는다. Oracle·DynamoDB, 다른 VPC의 DB에 대한 실제 피어링, AMG 로그인, 자동 발견 이미지, AI Harness·멀티 계정은 필요한 별도 시험 환경이 갖춰지면 추가로 검증해야 한다. 모니터링 계정 생성 화면을 통한 신규 DB 사용자 생성은 이번 실행에서 수행하지 않았으며 기존 조회 전용 계정을 사용했다. Application Signals는 Python을 실제 시험했고, 나머지 언어는 배선·입력 검증 범위다.

## 최종 보존 상태

시험용 신규 설치 콘솔은 삭제했다. Application Signals 시험 앱·애드온과 시험 AMP도 제거했다. 주 설치 콘솔과 4개 엔진을 수집하는 기본 EKS 모니터링은 후속 확인을 위해 유지했다.

원래 업무용 EKS, DB 7대, Valkey, DB 보안 그룹 규칙 16개, 기존 AMP·Grafana가 그대로 정상 상태임을 최종 AWS 조회로 확인했다. 원본 실패 기록은 수정 전 재현 근거로 보존하며 현재 배포 상태와 구분한다. Git commit·push는 하지 않았다.
