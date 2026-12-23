# 8. 정리

실습으로 만든 것을 **만든 순서의 반대**로 지웁니다. 콘솔 스택을 먼저 지우면 EKS와 AI 스택을 화면으로 지울 수 없게 되므로 순서를 지킵니다.

| 순서 | 지우는 것 | 어디서 |
| --- | --- | --- |
| 1 | AI 자동 분석, 샘플 서비스, 부하 생성기 | 중앙 관리 화면, 콘솔 호스트 터미널 |
| 2 | AI 스택 | AI 장애 대응 → AI 스택 배포 → 제거 |
| 3 | Application Signals | 설치 · 배포 → 애드온 설치 → Application Signals (앱 계측) |
| 4 | 모니터링(수집기·Prometheus·Grafana)과 EKS | 설치 · 배포 → 리소스 정리 |
| 5 | DB에 만든 계정과 실습 객체 | 콘솔 호스트 Session Manager (호스트 IAM 역할이 있을 때) |
| 6 | 콘솔 스택 | AWS 콘솔의 CloudFormation |
| 7 | 남는 리소스 | AWS 콘솔 |

## 8-1. 실습으로 켠 것 끄기

6-8에서 AI 자동 분석을 켠 채로 두었다면 **중앙 관리 → AI 분석 임계치** 에서 **자동 분석 사용** 을 끄고 변경안 생성 → 변경안 승인 → 승인된 구성 저장을 진행합니다. 저장 뒤 실행 상태가 **중지됨** 으로 바뀝니다.

샘플 서비스(3-8)와 실습 도구(5-2)는 콘솔 호스트의 Session Manager 터미널에서 지웁니다. 터미널을 새로 열고 사용자 전환 한 줄(`sudo -u dbops -H bash`)을 먼저 실행한 뒤, 값을 바꿔 둔 두 번째 블록을 붙여 넣고 아래를 실행합니다. 두 번째 블록은 5-2를 했다면 5-2의 것을, 3-8만 했다면 3-8의 것을 씁니다. 3-8을 했다면 첫 줄을, 5-2를 했다면 둘째 줄을 실행합니다.

```bash
kubectl delete namespace shop
python3 scripts/integration/loadgen_setup.py remove $ARGS
```

첫 줄은 `namespace "shop" deleted`가 출력될 때까지 1분쯤 걸립니다. 둘째 줄은 `Type REMOVE-LOADGEN to delete namespace workshop-load on <클러스터>:` 라고 묻습니다. `REMOVE-LOADGEN`을 입력하고 Enter를 누릅니다. `Deleted namespace workshop-load. …`와 `workshop-load 네임스페이스를 지웠습니다. 남는 것: …`가 출력되면 끝난 것입니다. 출력의 남는 것 가운데 PostgreSQL의 `workshop_07` 스키마와 `workshop_loadgen` 역할은 8-5에서 다른 실습 계정과 함께 지웁니다. 보안 그룹 규칙 안내는 `apply`에 `--authorize-network`를 썼을 때만 해당하며, 이 실습은 그 옵션을 쓰지 않으므로 이 도구가 추가한 규칙은 없습니다. 기본 배포가 DB에 추가한 EKS 수집기용 규칙은 8-4의 정리가 회수하고, 1-4에서 직접 추가한 서브넷 CIDR 규칙은 8-7에서 따로 지웁니다.

## 8-2. AI 스택 제거

**AI 장애 대응 → AI 스택 배포** 의 **제거** 를 누릅니다. 제거 화면이 **제거 전 점검**, **삭제 순서**, **완전히 삭제되는 것**, **남는 것** 을 미리 보여 줍니다. 점검에 오류가 있으면 제거를 시작할 수 없습니다(실행 중인 조사가 있거나 알람 자동 시작이 켜져 있는 경우 등). 조사 이력과 승인 기록은 스택과 함께 삭제되므로, 남길 리포트는 5-6의 **다운로드** 로 먼저 받아 둡니다. **남는 것** 목록의 DB 계정은 8-5에서 먼저 지우고, 나머지는 8-7에서 지웁니다. 화면을 캡처하거나 적어 둡니다.

![AI 스택 제거 화면](../assets/08-cl-1-ai-remove.png)

**제거** 를 누르고 확인 창에 표시된 문구(예시 `delete dbops-lab`)를 그대로 입력한 뒤 **제거** 를 누릅니다.

![AI 스택 제거 확인 창](../assets/08-cl-2-ai-confirm.png)

작업이 스택을 배포의 역순으로 하나씩 지웁니다. 33~36분 걸리고, 그 가운데 20분쯤은 기반 스택(bootstrap)을 지우는 단계입니다. 그 단계에서 오래 멈춰 있는 것처럼 보여도 기다립니다.

**상태** 가 **성공** 이 되면 작업 화면에 "AI 스택 제거를 마쳤습니다"와 **지워지지 않고 남은 리소스 (직접 정리)** 가 나옵니다. S3 버킷 하나와, 4-2에서 고른 DB에 만든 계정입니다. DB 계정은 8-5에서, 버킷은 8-7에서 지웁니다. 오른쪽 위 **배포 상태** 를 누르면 화면이 "AI 스택이 아직 배포되지 않았습니다"로 돌아가 있고, 같은 목록이 **남아 있는 리소스** 에 계속 표시됩니다.

작업이 **실패** 로 끝나면 **AI 스택 배포** 화면에서 **제거** 를 다시 누릅니다. 이미 지운 스택은 건너뛰고 남은 것부터 이어서 지웁니다.

![AI 스택 제거 뒤의 화면](../assets/08-cl-4-ai-removed.png)

## 8-3. Application Signals 제거

3-7에서 Application Signals를 설치하지 않았다면 이 단계는 건너뜁니다.

**설치 · 배포 → 애드온 설치 → Application Signals (앱 계측)** 화면에서 **제거** 를 누르고 확인 창에 프로젝트 이름을 입력합니다. 이 애드온의 설치 기록이 남아 있으면 다음 단계의 정리가 시작되지 않으므로 먼저 지웁니다.

![Application Signals 화면의 제거 버튼](../assets/08-cl-5-as-card.png)

30초쯤 뒤 작업이 **성공** 이면 다음 단계로 갑니다.

![Application Signals 제거 작업의 결과](../assets/08-cl-6-as-job.png)

## 8-4. 모니터링과 EKS 정리

**설치 · 배포 → 리소스 정리** 를 엽니다(화면 제목은 "정리"). 마법사로 만든 EKS라면 **설치 마법사로 만든 EKS 클러스터도 지우기** 가 표시되고 선택돼 있습니다. 기존 클러스터에 설치했다면 이 항목이 없고 namespace `db-monitoring`만 정리합니다. 먼저 **정리 계획 보기** 로 무엇을 지울지 확인합니다. 계획에서는 `(계획) … 지울 예정`으로 표시되며 실제 삭제나 입력 요청은 하지 않습니다.

![리소스 정리 화면](../assets/08-cl-7-cleanup.png)

계획 작업의 로그에 지울 대상이 나열됩니다. 아무것도 지우지 않습니다.

![정리 계획 (dry-run) 작업](../assets/08-cl-8-dryrun.png)

왼쪽 메뉴의 **리소스 정리** 를 다시 열고 **정리 실행** 을 누릅니다. 확인 창에 프로젝트 이름을 입력합니다.

![정리 실행 확인 창](../assets/08-cl-9-cleanup-confirm.png)

작업이 수집기, Prometheus·Grafana, 이 설치가 만든 IAM 역할과 보안 그룹 규칙, AI용 AMP 지표 미러, EKS를 지웁니다. 13~20분 걸립니다. 로그 끝의 `일일 보고 보존(직접 삭제)` 줄은 일일 변경 보고 수집기(3-6)를 켠 적이 있을 때만 해당합니다. 켜지 않았다면 그 줄에 적힌 S3 버킷·KMS 키·SNS 주제는 만들어지지 않았으므로 지울 것이 없습니다. 성공하면 **마지막 단계: 완료** 와 종료 시각이 표시됩니다. **DB는 지우지 않습니다.**

![정리 작업의 결과](../assets/08-cl-11-cleanup-done.png)

## 8-5. DB에 만든 계정 지우기

**8-4의 정리가 성공한 뒤, 8-6의 콘솔 스택을 지우기 전에** 진행합니다. 스택을 지우면 콘솔 호스트의 IAM 역할도 사라져 호스트에서 DB 마스터 시크릿을 읽지 못합니다. 호스트를 종료하면 프라이빗 DB에 접속할 길도 없어집니다. DB와 실습에 쓰던 데이터가 남아 있어야 한다면 이 단계는 실행하지 말고 소유자와 먼저 확인합니다. **이 블록은 DB 계정과 `workshop_07` 스키마 안의 테이블을 실제로 지웁니다.**

**EC2 → 인스턴스** 에서 1-7의 `InstanceId`에 해당하는 콘솔 호스트를 고르고 **스토리지** 탭에서 볼륨 ID를 적어 둡니다(8-7에서 디스크를 찾을 때 필요). 이어 **연결** 을 누릅니다. 연결 방법에서 **SSM Session Manager** 를 고르고(화면에 따라 **Session Manager** 탭) 다시 **연결** 을 누르면 브라우저 터미널이 열립니다. 처음에는 **EC2 인스턴스 연결** 이 선택돼 있는데, 콘솔 호스트에는 퍼블릭 IP가 없어서 그 방법으로는 **연결** 버튼이 켜지지 않습니다. 먼저 다음 줄로 콘솔 서비스 사용자로 바꿉니다.

```bash
sudo -u dbops -H bash
```

정리할 DB마다 아래 값에서 `▼`~`▲` 부분을 자신의 DB 식별자·마스터 시크릿 이름으로 바꾸세요. 정리하지 않을 엔진은 해당 식별자·시크릿을 `''`로 비웁니다(최소 한 엔진은 선택). **4-2에서 AI 계정을 만들지 않았으면** 읽기·조치 계정 이름도 둘 다 비워 모니터링 계정만 정리합니다. 만들었다면 두 이름을 4-2에서 확인해 입력합니다. SQL Server를 조사했다면 SQL Server 인스턴스·마스터 시크릿을 넣고, 없으면 두 값을 비웁니다. 값은 이름뿐이며 **암호는 입력하거나 화면에 출력하지 않습니다.** AI 계정을 만든 DB가 더 있다면 해당 DB마다 같은 방법으로 별도 실행하고 소유자와 확인합니다.

```bash
# ▼ 자신의 값으로 바꿉니다
DBOPS_REGION=ap-northeast-2
DBOPS_PG_CLUSTER=labdb-pg
DBOPS_PG_SECRET=labdb/postgresql/master
DBOPS_MYSQL_CLUSTER=labdb-mysql
DBOPS_MYSQL_SECRET=labdb/mysql/master
DBOPS_SQL_INSTANCE=labdb-mssql
DBOPS_SQL_SECRET=labdb/sqlserver/master
DBOPS_RO_USER=dbops_lab_ro
DBOPS_ACT_USER=dbops_lab_act
# ▲
export DBOPS_REGION DBOPS_PG_CLUSTER DBOPS_PG_SECRET DBOPS_MYSQL_CLUSTER DBOPS_MYSQL_SECRET DBOPS_SQL_INSTANCE DBOPS_SQL_SECRET DBOPS_RO_USER DBOPS_ACT_USER
CLEANUP_FILE=$(mktemp)
curl --proto =https --tlsv1.2 -fsSL {{FILES}}/cleanup-db-users.sh -o "$CLEANUP_FILE" && \
  printf "%s  %s\n" "{{CLEANUP_SHA256}}" "$CLEANUP_FILE" | sha256sum --check - && \
  DBOPS_DELETE=0 bash "$CLEANUP_FILE"
```

**여기에서 멈춰** 목록과 계정 소유자를 확인하고, DB 담당자와 실제 삭제를 결정하세요. 대상과 같은 이름의 계정을 다른 용도로 사용 중이라면 실행하지 마세요. 목록이 정확하고 보존할 DB 객체가 없을 때만 아래 별도 블록을 입력합니다.

```bash
DBOPS_DELETE=1 bash "$CLEANUP_FILE"
```

이 도우미는 호스트의 AWS CLI로 마스터 시크릿을 읽어 `psql`·`dbops-mysql`·`sqlcmd`로 접속합니다. **첫 실행은 조회만** 하며 삭제 후보 역할·스키마·테이블을 보여 줍니다. 목록과 DB 식별자를 확인한 뒤, 이 실습에서 만든 대상임을 확신할 때만 `DBOPS_DELETE=1`로 다시 실행하세요. 재실행 때에도 `DELETE-DBOPS-USERS`를 직접 입력해야 지웁니다. 다른 글자를 넣으면 변경하지 않습니다. 입력한 뒤에도 아래 사전 점검을 한 번 더 실행하므로, 그 사이 DB 상태가 바뀌어 점검에 걸리면 변경 전에 중단합니다. PostgreSQL은 예상 외 스키마 객체·외부 소유 객체·역할 권한을 먼저 점검합니다(16 이상은 관리자 권한, 15 이하는 슈퍼유저 또는 CREATEROLE 권한과 대상 역할이 비슈퍼유저인지 확인). 조건이 맞으면 `workshop_07.accounts`와 스키마를 정리한 뒤 역할별 트랜잭션에서 `GRANT` → `REASSIGN OWNED` → `DROP OWNED` → `DROP ROLE`을 실행합니다. 권한 검사나 `GRANT`가 실패하면 원인 메시지를 DB 소유자와 확인한 뒤 같은 블록을 다시 실행하세요(권한 검사 실패 시 DB 변경 전 중단). MySQL은 고른 `%` 호스트 사용자만 `DROP USER`로 지웁니다. SQL Server는 `monitor` 세션을 확인해 접속 중이면 **자동 종료하지 않고 중단**합니다. 세션을 담당자가 직접 정리한 뒤 다시 실행하면 쓰기 가능한 사용자 DB의 `monitor` 사용자를 먼저, 로그인을 나중에 지웁니다. 사전 검사에서 MySQL의 대상 계정이 뷰·루틴·트리거·이벤트의 DEFINER이거나, SQL Server의 `monitor` 접속 세션이 있거나 읽기 전용·오프라인 사용자 DB의 계정 확인에 실패하면 **어떤 엔진도 삭제하지 않습니다**. SQL Server DB별 사용자 삭제에 오류가 생기면 로그인 삭제를 건너뜁니다. 삭제 도중 오류가 나면 일부 엔진은 이미 지워졌을 수 있으므로 DB 소유자와 원인을 확인한 뒤 같은 블록을 다시 실행하고 남은 목록을 확인하세요. 마스터 시크릿·기존 DB는 지우지 않습니다. 이 단계가 오류로 끝났다면 원인을 해결하거나 보존하기로 결정하기 전에는 8-6으로 넘어가지 않습니다. 스택을 지우면 호스트에서 이 도우미를 다시 실행할 수 없습니다.

## 8-6. 콘솔 스택 삭제

스택을 지우면 통합 콘솔에 더 접속할 수 없습니다. 지우기 전에 아래를 확인합니다.

- 8-2~8-4의 작업이 모두 **성공** 으로 끝났는지 봅니다. 콘솔 스택을 먼저 지우면 EKS와 AI 스택을 화면으로 지울 수 없습니다.
- 8-5에서 DB 정리를 마쳤거나 보존하기로 결정했는지 확인합니다. 스택 삭제 뒤에는 호스트 IAM 역할이 사라져 DB 시크릿을 읽을 수 없으므로 DB 정리를 나중으로 미루지 마세요.
- AWS 콘솔의 **CloudFormation → 스택** 에서 콘솔 스택을 누르고 **출력** 탭의 `InstanceId`, `UserPoolId`, `ArtifactBucket` 값을 적어 둡니다. 8-5에서 적은 볼륨 ID와 함께 8-7의 남은 자원을 찾을 때 씁니다.

같은 화면에서 **스택 삭제** 를 누릅니다.

![콘솔 스택의 스택 삭제 버튼](../assets/08-cl-13-cfn-delete.png)

확인 창에 스택 이름을 입력하고(**익스프레스 모드** 확인란은 그대로 둡니다) **스택 삭제** 를 누른 뒤 스택이 목록에서 사라질 때까지 기다립니다. 5분쯤 걸립니다.

![스택 삭제 확인 창](../assets/08-cl-14-cfn-delete-confirm.png)

## 8-7. 남는 리소스

여기까지 해도 아래 항목은 지워지지 않습니다. AWS 콘솔에서 직접 지웁니다. 표의 위에서부터 차례로 지우면 됩니다.

> **콘솔 호스트(EC2)는 스택을 지워도 종료되지 않고 계속 실행됩니다.** 설치 상태와 로그인 계정을 보호하려고 일부러 남기는 리소스입니다. 더 쓰지 않는다면 반드시 직접 지웁니다. 남아 있는 동안 요금이 발생합니다.

| 남는 것 | 어디서 어떻게 지우나 |
| --- | --- |
| 콘솔 호스트 EC2 | **EC2 → 인스턴스** 에서 이름이 `<EnvName>-console-web`인 인스턴스(8-6에서 적어 둔 `InstanceId`)를 누릅니다. 8-5에서 볼륨 ID를 이미 적어 두었는지 확인하고 **인스턴스 상태 → 인스턴스 종료(삭제)** 를 누릅니다. |
| 콘솔 호스트의 디스크 | 인스턴스를 종료해도 디스크(50GiB)는 남습니다. 인스턴스가 **종료됨** 이 되면 **EC2 → 볼륨** 에서 적어 둔 ID의 볼륨을 고르고 **작업 → 볼륨 삭제** 를 누릅니다. 볼륨에는 이름이 없어서 ID로 찾아야 합니다. 설치 설정과 작업 기록이 들어 있던 디스크입니다. |
| 보안 그룹 2개 | 인스턴스가 **종료됨** 이 된 뒤에 지웁니다. **EC2 → 보안 그룹** 에서 이름이 `<스택 이름>-ConsoleSecurityGroup-…`인 그룹을 먼저, `<스택 이름>-NlbSecurityGroup-…`을 다음에 삭제합니다. 순서를 바꾸면 삭제되지 않습니다. |
| 1-4의 DB 보안 그룹 인바운드 규칙 | **EC2 → 보안 그룹** 에서 기존 DB 보안 그룹의 **인바운드 규칙** 을 열고, 1-4에서 직접 추가한 서브넷 CIDR·DB 포트 규칙만 찾아 삭제합니다. 기존 DB·다른 설치가 쓰는 규칙은 그대로 둡니다. 8-4가 회수하는 EKS 출처 규칙과는 다릅니다. |
| Cognito 사용자 풀 | **Amazon Cognito → 사용자 풀** 에서 이름이 `<EnvName>-console`인 풀(`UserPoolId`)을 삭제합니다. 콘솔 로그인 계정이 모두 사라집니다. |
| 릴리스 보관 버킷 | **S3** 에서 `<스택 이름>-consoleartifactbucket-…` 버킷(`ArtifactBucket`)을 **비우기** 로 비운 뒤 삭제합니다. |
| AI 스택의 아티팩트 버킷 | **S3** 에서 `<EnvName>-bootstrap-artifactsbucket-…` 버킷을 비운 뒤 삭제합니다. 4장을 하지 않았으면 없습니다. |
| CloudFormation 템플릿 업로드 버킷 | 1-2에서 파일을 올릴 때 CloudFormation이 `cf-templates-…` 버킷을 만들었을 수 있습니다. **S3** 에서 버킷 소유와 안의 파일을 확인하고, 이 실습에서 만든 버킷만 **비우기 → 버킷 삭제** 합니다. 공유 버킷이나 다른 스택 템플릿은 지우지 않습니다. |
| CloudFront origin 시크릿 | **Secrets Manager** 에서 이름이 `OriginSecret-…`으로 시작하는 시크릿을 삭제합니다. 여러 개가 보이면 **태그** 의 `aws:cloudformation:stack-name` 값이 이 스택 이름인 것을 고릅니다. |
| 모니터링 계정의 비밀 | **Secrets Manager** 에 DB마다 두 개가 남습니다. `db-monitoring/<DB 식별자>/monitor`와 `/db-monitoring/<DB 식별자>/credentials`(앞에 `/`가 있습니다)입니다. 둘 다 삭제합니다. 콘솔에서 삭제하면 최소 7일의 복구 대기 동안 같은 이름으로 다시 만들 수 없습니다. 같은 계정에서 즉시 재실습해야 하고 복구가 필요 없다는 결정을 한 뒤에만, 대상 비밀 이름을 확인해 AWS CLI의 `aws secretsmanager delete-secret --region ap-northeast-2 --secret-id <이 실습의 비밀 이름> --force-delete-without-recovery`로 지울 수 있습니다(복구 불가). |
| 로그 그룹 | **CloudWatch → 로그 그룹** 에서 `/aws/containerinsights/<EKS 클러스터 이름>/performance`, `/aws/lambda/<EnvName>-bootstrap-admin`, `/aws/bedrock-agentcore/runtimes/harness_…`(EnvName의 하이픈이 밑줄로 바뀐 이름), `/aws/application-signals/data`, `/aws/service-events/<서비스 이름>`(예: `shop-api`, `shop-web`)을 확인합니다. 4장의 AI를 하지 않았으면 Lambda·Harness 항목은 없습니다. 다른 실습과 공유하는 로그인지 확인하고 이 실습에서 만든 것만 삭제합니다. |
| DB에 만든 계정·5장의 실습용 객체 | 콘솔 스택을 지우기 전에 8-5에서 `monitor`, 고른 DB의 AI 읽기·조치 계정, `workshop_loadgen` 역할과 `workshop_07` 스키마를 정리하거나 보존하기로 결정했는지 확인합니다. SQL Server는 사용자 데이터베이스가 있을 때만 사용자 `monitor`가 생길 수 있습니다. |
| Application Signals 남긴 것 | 3-7에서 계정에 켠 Application Signals 사용 설정은 그대로 남습니다. 8-3 제거 로그의 `Kept`는 SLO 스택(만들었다면 직접 삭제), 시작 발견 기능(`start-discovery`), Transaction Search 설정, 앱에 붙인 계측 주석이 자동으로 지워지지 않았다는 뜻입니다. 이 실습에서 만든 것이 있는지 확인한 뒤 각 서비스에서 직접 정리하고, 공유 설정·다른 워크로드는 건드리지 않습니다. |
| 새로 만든 네트워크 (`NetworkMode`가 `New`였던 경우) | **VPC** 에서 이름이 `<스택 이름>-vpc`인 VPC를 찾아, 그 안의 NAT 게이트웨이 → Elastic IP → 서브넷·라우팅 테이블 → 인터넷 게이트웨이 → VPC 순서로 삭제합니다. NAT 게이트웨이와 Elastic IP는 남아 있는 동안 요금이 발생합니다. 이 안내는 `Existing`으로 진행했으므로 해당하지 않습니다. |

마지막으로 아래 항목을 확인합니다.

- **CloudFormation → 스택** 에 `<EnvName>-`으로 시작하는 스택이 없습니다.
- **EKS → 클러스터** 에 2장에서 만든 클러스터가 없습니다.
- **EC2 → 인스턴스** 에서 `<EnvName>-console-web`이 **종료됨** 이고, 적어 둔 볼륨 ID의 디스크가 삭제됐습니다.
- **S3** 에서 이 실습의 콘솔·AI 아티팩트 버킷과 `cf-templates-…` 버킷이 남지 않았습니다(공유 버킷이면 보존 상태를 기록합니다).
- **EC2 → 보안 그룹** 에서 1-4에서 직접 추가한 DB 포트·서브넷 CIDR 규칙이 남지 않았습니다.
- **CloudWatch → 로그 그룹** 에서 `/aws/application-signals/data`와 `/aws/service-events/<서비스 이름>`의 이 실습용 로그가 남지 않았습니다(공유 로그이면 보존 상태를 기록합니다).

위 표는 `NetworkMode`가 `Existing`인 환경에서 8-1~8-6을 마친 뒤 남는 자원 기준입니다. DB 계정·객체는 8-5에서 스택 삭제 전에 정리합니다. SQL Server 사용자 `monitor`는 사용자 DB 유무에 따라 달라집니다.

> **참고:** "새로 만든 네트워크" 줄의 삭제 순서는 이 워크샵 환경에서 검증되지 않았습니다.
