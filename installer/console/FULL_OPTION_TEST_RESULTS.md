# 설치 콘솔 전체 옵션 검증 결과

검증일: 2026-11-13 UTC. 계획은 [FULL_OPTION_TEST_PLAN.md](FULL_OPTION_TEST_PLAN.md), 앞선 EKS 버전·노드 선택 검증은 [TEST_RESULTS.md](TEST_RESULTS.md)에 있다.

신규/기존 네트워크의 설치 콘솔, EKS/관리형 백엔드, 7개 애드온을 실제 배포·조회·변경·해제했다. 발견한 실패를 수정하고 해당 경로를 다시 실행했다. 모든 선택값의 모든 조합을 실배포한 것은 아니다. 아래에서 실제 배포, 자동 검사, 남은 외부 조건을 구분한다.

## 유지한 수집 구성

- **EKS 백엔드:** EKS의 exporter → Prometheus → EKS Grafana.
- **관리형 백엔드:** EKS의 exporter → EKS Prometheus(단기 저장/PVC 포함) → AMP → AMG. EKS Grafana는 설치하지 않는다.

관리형 모드에서도 Prometheus 수집기를 유지한다. 이번 검증에서 수집기의 배치나 저장 방식을 바꾸지 않았다.

## 실제 실행 범위

서울의 두 계정에서 기존 운영 자원과 구분한 시험 설치를 사용했다. `full-managed`는 신규 VPC의 관리형 백엔드, `full-local`은 그 VPC를 선택한 두 번째 콘솔의 EKS 백엔드다. 다른 계정의 MySQL 시험 DB, Oracle Free 시험 DB, 전용 AI Runtime과 조치용 테이블도 별도로 만들었다. 기존 운영 Runtime은 변경하지 않았다.

| ID | 판정 | 확인한 결과 |
| --- | --- | --- |
| BOOT-01 | 통과 | CF로 새 VPC·서브넷·CloudFront 콘솔 생성, 실제 콘솔에서 관리형 기본 설치 완료 |
| BOOT-02 | 통과 | 두 번째 CF에서 기존 VPC·서브넷 선택, 중복 VPC 없이 별도 콘솔·기본 설치 완료 |
| EKS-01 | 통과 | 새 EKS 생성, 기존 EKS 재사용/재적용 및 실제 모니터링 배치 |
| EKS-02 | 통과, 범위 제한 | 앞선 2,023개 설정 변환 검사와 7개 버전/대표 타입 실배포 근거 재사용. 289개 타입을 전부 생성한 시험은 아님 |
| EKS-03 | 통과 | 실제 VPC·서브넷·노드 설정 대조, 잘못된 입력 및 기존 생성 설정 변경을 적용한 것처럼 기록하는 경로 차단 |
| BE-01 | 통과 | EKS Prometheus·Grafana, 9개 대시보드, Grafana 데이터 소스의 실제 최신 MySQL 조회 |
| BE-02 | 통과 | AMP에 최신 DB 지표 도착, AMG API에서 데이터 소스·대시보드·조회 확인, EKS Grafana 없음 |
| BE-03 | 통과 | Prometheus 수집·PVC·remote_write와 AMP 규칙 확인. 기존 수집 구조 유지 |
| BE-04 | 통과 | 준비 조건/권한 실패의 원인과 실패 작업 보존, 실패를 설치 완료로 표시하지 않는 회귀 검사 |
| BE-05 | 부분 검증 | Admin/Editor/Viewer 그룹과 AMG 매핑 확인. 브라우저 로그인은 기존 Federate Integ 등록 만료로 중단 |
| DB-01 | 통과 | Aurora MySQL 실제 접속·지표, 교차 계정 MySQL도 별도 확인 |
| DB-02 | 통과 | Aurora PostgreSQL 실제 접속·지표, Aurora에서 지원하지 않는 쿼리 수정 후 재조회 |
| DB-03 | 통과 | SQL Server 실제 접속·지표 |
| DB-04 | 통과, 범위 제한 | Oracle Free 실제 DB 프로토콜 접속·서비스 이름·지표. RDS Oracle 생성 시험은 아님 |
| DB-05 | 통과, 범위 제한 | 기존 Valkey의 TLS 접속·최신 지표. 기존 서비스의 인증 설정은 변경하지 않음 |
| DB-06 | 통과 | 시험 DynamoDB의 CloudWatch 지표, 끄기 후 해당 수집기/현재 대상 제거 |
| MON-01 | 통과 | 수동 수집기 HA 2개/1개 변경, 서로 다른 노드 배치·PDB·실제 시계열 확인 |
| MON-02 | 통과 | gold/silver/bronze/none 재적용, Oracle 개별 등급 덮어쓰기, 적용된 쿼리/주기 대조 |
| MON-03 | 통과 | essential/exclusive/full/off 선택을 실제 설치에 적용, YACE 구성·현재 수집 대상·지표 확인 |
| MON-04 | 통과 | 로컬 Prometheus 2일/10Gi → 4일/15Gi 반영, 8Gi 축소 시도 거부, 15Gi 복구 확인 |
| NET-01 | 통과 | 선택한 DB SG에 시험 규칙만 추가, 실제 DB 통신 및 정리 시 해당 규칙만 제거 |
| NET-02 | 통과 | 같은/다른 계정 VPC 피어링·양방향 라우팅·DB 통신. 기존 피어링이 없는 경로도 재실행 확인 |
| ALERT-01 | 통과 | AMP 알림 → SNS → 전용 SQS 실제 전달. 끄기 후 알림 전송/규칙 비활성, recording 규칙·다른 구독 보존 |
| ALERT-02 | 미실행 | 실제 이메일 수신은 승인된 수신자/구독 확인이 없어 실행하지 않음. SQS 전달 성공을 이메일 성공으로 간주하지 않음 |
| ADD-01 | 통과 | 저장한 등급을 실제 수집기에 재적용, 최신 적용 작업 표시 |
| ADD-02 | 통과 | 중앙 시험 쿼리 `SELECT 1311`이 수동·자동 발견·교차 계정 MySQL 4개에 전파됨. 원본 복원 후 시험 지표 제거 확인 |
| ADD-03 | 통과 | 네트워크 설정 적용과 설치 상세 연결 상태, 소유 규칙·경로 기록 |
| ADD-04 | 통과 | 발견 이미지 빌드/digest, 실제 Job·exporter·지표, 끄기 후 CronJob 중지 |
| ADD-05 | 통과 | MySQL/PostgreSQL/SQL Server/Redis/DynamoDB 발견. MySQL만 선택한 재실행에서 선택 범위 반영, 기존 미선택 수집기 보존 |
| ADD-06 | 통과 | 대상 역할 CF, 실제 발견 역할/ExternalId, 다른 계정 DB까지 네트워크·접속·AMP 지표 확인 |
| ADD-07 | 통과 | 설치한 Lambda → 전용 Runtime → AMP/Bedrock → SNS/DynamoDB 보고서. report_only에서 변경 조치 거부 |
| ADD-08 | 통과, 범위 제한 | auto_execute 선택값·서버 정책 전달, 설치 Lambda의 실제 보고서. 전용 Runtime 직접 호출로 시험 테이블의 허용 ANALYZE와 금지 대상/명령 거부 확인 |
| ADD-09 | 통과 | 없는 Runtime/권한 실패, 부분 설치 상태, 실제 제거 및 다른 SNS 구독·외부 Runtime/역할/버킷 보존 |
| ADD-10 | 통과 | 선택 EKS의 CloudWatch Observability ACTIVE, 실제 Container Insights 지표, 제거 후 AWS 애드온·IAM 역할 없음 |
| ADD-11 | 통과 | 앞선 실제 Python/Node.js/Java/.NET SDK 주입·롤아웃, 각각 HTTP 200 요청 30회와 서비스 4개 보고 근거 재사용 |
| UI-01 | 통과 | 기본 EKS 한 행 → 설치 상세, 애드온 설치 여부·현재 상태·버전·최근 제거 작업 표시 |
| UI-02 | 통과 | 적용 상태/실패 이력 보존, 사전 조건 실패를 설치 수로 집계하지 않음 |
| UI-03 | 통과 | 실제 서버 연결 중단/복구, 재연결 안내 자동 제거. 실제 애드온 오류가 있으면 그 오류는 별도 유지 |
| CLEAN-01 | 기본 정리 통과·후속 정리 대기 | 기본 설치 2개 제거 성공, 시험 EKS·콘솔·DB·AMP·AMG·NAT·EIP 삭제. 삭제한 Runtime의 서비스 ENI 2개와 관련 네트워크/역할은 해제 대기 |
| RELEASE-01 | 통과 | 릴리스 `6de2e2419472f32af561`, 기존 콘솔 코드 갱신 시 저장 상태 해시 동일, 공개 워크샵/신규 CF 파일 반영 |

`none`은 모든 SQL을 없애는 모드가 아니다. 엔진에 따른 기본·최소 실시간 수집이 남는다. 자동 발견을 끄거나 엔진 선택을 좁혀도 이미 만든 수집기를 자동 삭제하지 않는다. 이 동작을 화면과 워크샵에 명시했다.

## 발견하여 수정한 문제

1. 자동 발견 MySQL의 DSN, 문자열 라벨, 정적 수집기 재사용, HA/PDB 및 등급 설정 반영 오류.
2. AMP/AMG 서명 요청의 공백 인코딩, Aurora PostgreSQL 비호환 쿼리, 오래된 Pod의 지표로 성공을 판정하던 경로.
3. 중앙 동기화가 자동 발견 수집기를 놓치던 selector와 5분 고정 시간 제한. 실제 Job의 완료/실패와 제한 시간을 관찰하고 실행 로그를 표시한다.
4. AI Lambda 패키지/레이어 빌드와 실행 정책 연결, 모델·모드 전달, 대상 없는 시간별 실행. 빈 대상의 자동 일정은 비활성화한다.
5. AI 정리에서 실패를 숨기거나 다른 구독/공유 리소스를 삭제할 수 있던 경로. 소유권과 공유 여부를 확인하고 실패를 보고한다.
6. 사전 조건에서 중단된 AI 작업을 설치 완료 개수에 포함하던 표시. 실제 Lambda 존재·Runtime 연결·부분 작업·과거 실패를 구분한다.
7. PVC 축소를 배포 도중에야 발견하던 경로. 마법사와 설정 적용 모두 실제 PVC 크기로 사전 검사한다.
8. Application Signals 제거 후 최근 작업 링크가 이전 설치를 가리키던 문제.
9. 발견 역할/정책 정리 누락, AMG 삭제 150초 조기 실패, 재실행 시 이미 없는 SG 규칙을 실패로 처리하던 문제. 전용 kubeconfig 삭제 후 잘못된 컨텍스트 제거 오류도 없앴다.

## 자동 검사와 화면

- 최종 콘솔 검사 **196개: 195개 통과, 1개 macOS Bash 3 환경 제외**. 제외된 Bash 동작은 앞서 실제 Linux 호스트에서 확인했다.
- 프런트엔드 **6개 통과**, Vite 빌드 통과.
- 2,023개 변환 검사는 AWS 실배포와 구분한다. 7개 EKS 생성 시험도 모니터링 전체를 일곱 번 설치한 시험과 구분한다.
- 워크샵은 **5개 장, 실제 화면 35장**이다. 이번 추가 화면은 Application Signals 설치/제거, AI 설치, 연결 중단/복구이며 계정 식별자를 가리고 조작·확인 위치에 빨간 박스를 넣었다.

## 근거와 남은 조건

이번 원본: 작업 공간 `artifacts/installer-full-options-20261113/`.

- 백엔드/등급/HA: `managed-baseline-runtime.json`, `matrix-silver-final-runtime.json`, `matrix-bronze-runtime.json`, `matrix-none-runtime.json`, `option-off-proof.json`.
- 로컬 저장/조회: `local-backend-initial-runtime.json`, `local-backend-recovered-runtime.json`, `local-shrink-wizard-preflight.json`.
- 동기화: `central-probe-repaired-live-metric.result.json`, `central-query-restored-proof.result.json`.
- AI: `ai-installed-report_only.json`, `ai-installed-auto_execute.json`, `ai-report-dynamodb*.json`, `ai-cleanup-resource-proof.json`, `ai-fixture-*-denied*.json`.
- 앱 계측: `local-appsignals-metrics.json`, `local-appsignals-cleanup-proof.json`; 4개 언어는 앞선 `installer-lifecycle-20261113/reported-services.json`.
- 공개/업데이트: `final-release-publication.json`, `retained-console-update-result.json`, `retained-console-inventory.json`, `workshop-public-proof.json`.

AMG의 API 구성·조회는 성공했지만 **기존 SSO 등록 만료를 해결한 뒤 브라우저 로그인은 다시 확인해야 한다.** 실제 이메일 수신도 별도 확인이 필요하다. AI는 검증한 전용 Runtime의 요청 계약과 권한 정책을 전제로 하며, 임의의 외부 Runtime을 연결하면 동일 동작을 보장하지 않는다.

## 시험 자원 정리

19:33 UTC 확인 기준:

- 로컬 기본 정리 `20261113T184928Z-d5da73`, 관리형 기본 정리 `20261113T191118Z-16fd1a` 모두 성공. 후자는 수정한 재실행 경로로 끝까지 완료했고, 실제 콘솔의 성공 상태·종료 코드 0도 확인했다.
- 시험 EKS 2개와 관련 eksctl 스택, 설치 콘솔 CF 2개, 시험 MySQL/Oracle, AMP/AMG, AI Lambda·보고서 저장소·전용 S3, 대상 역할 CF, 발견 이미지 저장소, 시험 IdC 그룹을 정리했다. 시험 NAT 삭제와 EIP 해제도 완료했다.
- 시험 중 생성한 EBS 볼륨과 시험 로그 그룹은 남아 있지 않다.
- 원래 EKS 4개, DB 14개, 캐시·AMP·AMG·Runtime·Identity Center는 보존했다. 원래 보안 그룹의 인바운드/아웃바운드 규칙은 시험 전과 동일하다.
- **전체 자원 정리가 끝난 것은 아니다.** 삭제한 시험 Runtime의 `agentic_ai` ENI `eni-0a5c4734007a72144`, `eni-0bae6589977d0b71e`가 AWS 소유 인스턴스에 아직 연결돼 있다. 강제 분리하지 않았다. VPC `vpc-06f708bf4ec820c93`의 서브넷·라우트·인터넷 게이트웨이, Runtime SG `sg-030a03ef0affc5ca2`, 역할 `dbmon-full-1113-runtime`을 관련 자원으로 보존했다. 시험 서버·EKS·NAT·EIP는 이미 제거했다.

ENI가 사라진 뒤 현재 `db-ai-ops` 작업 공간에서 아래 명령으로 나머지 시험 네트워크·역할 정리를 마칠 수 있다. 스크립트는 계정/Admin 역할과 시험 자원 식별자를 검사하며, ENI가 사용 중이면 관련 네트워크를 보존한다.

```bash
source ./aws-env.sh
artifacts/installer-lifecycle-20261113/venv/bin/python \
  artifacts/installer-full-options-20261113/finish_fixture_cleanup.py
```

원본은 `baseline-*.json`, 최종 대조는 `final-baseline-*.json`과 `original-resource-comparison.json`이다. `final-cost-resource-audit.json`, `fixture-finalization-latest.json`, `runtime-remaining-enis.json`, `managed-cleanup-success-ui.png`에 정리 근거와 남은 상태를 보관했다.
