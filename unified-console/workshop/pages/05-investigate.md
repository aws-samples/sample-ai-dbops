# 5. AI 장애 조사와 조치

이 장에서는 실습 DB에 일부러 잠금 대기를 만들고, **AI 장애 대응** 에서 조사를 시작해 원인과 조치 제안을 받고, 조치를 승인해 실행합니다. 이어서 애플리케이션 서비스를 조사합니다.

> **실습 전용 DB에서만 진행하세요.** 이 장은 잠금 대기를 만들고, 승인한 조치(세션 종료)를 실제로 실행합니다. 조사 한 건마다 Amazon Bedrock 모델 호출 요금이 발생합니다.

## 5-1. 대상 DB 확인

**AI 장애 대응 → 대상 DB** 에 이 콘솔이 모니터링하는 DB(2장에서 등록한 DB)가 나옵니다. 이것이 AI가 조사할 수 있는 DB 전부이고, 모니터링 대상이 바뀌면 이 목록도 따라갑니다. 카드의 **조사 방식** 은 DB에 직접 접속해 조회하는지, AWS 지표 · 로그만 보는지를 알려 줍니다. **수집 상태** 에 "Performance Insights 꺼짐" 같은 표시가 있으면 그 DB에서 그 기능이 꺼져 있다는 뜻입니다. 꺼져 있어도 실습은 진행됩니다. 조치는 4-2에서 조치 계정을 만든 DB에서만 실행합니다.

![대상 DB 목록](../assets/05-fleet-1-list.png)

**실시간 상태 보기** 를 누르면 그 DB의 헬스 체크 항목이 현재값·기준·최근 30분 그래프와 함께 표시됩니다. `ABNORMAL`이 있으면 그 항목이 조사의 출발점이 됩니다. **확인 불가** 는 값이 없다는 뜻이며 0이나 정상으로 보지 않습니다. **조사 때만** 이라고 표시된 항목은 조사를 시작해야 확인하는 항목입니다. **해당 없음** 은 그 DB의 구성에는 없는 항목입니다(예: reader가 없는 클러스터의 복제 지연). 이 화면의 **이 DB 조사 시작** 으로도 조사를 시작할 수 있습니다.

![DB의 실시간 상태](../assets/05-fleet-2-live.png)

## 5-2. 실습 도구 설치

잠금 상황은 DB에 접속해서 만들어야 하는데, 통합 콘솔에는 그런 화면이 없습니다. 그래서 EKS에 작은 Pod를 하나 띄우고 그 안에서 `psql`로 DB에 접속합니다. 이 Pod의 이름은 "부하 생성기(load generator)"이지만, 이 실습에서는 부하를 걸지 않고 DB에 접속하는 통로로만 씁니다.

이 도구는 **기본 포트를 쓰는 Aurora 클러스터** 에만 설치됩니다. 5-3의 잠금은 Aurora PostgreSQL에 만듭니다. Aurora MySQL은 없어도 됩니다.

명령은 콘솔 호스트에서 실행합니다. AWS 콘솔의 **EC2 → 인스턴스** 에서 콘솔 호스트(스택 출력의 `InstanceId`)를 선택하고 **연결** 을 누릅니다. 연결 방법에서 **SSM Session Manager** 를 고르고(화면에 따라 **Session Manager** 탭) 다시 **연결** 을 누르면 브라우저 터미널이 열립니다. 처음에는 **EC2 인스턴스 연결** 이 선택돼 있는데, 콘솔 호스트에는 퍼블릭 IP가 없어서 그 방법으로는 **연결** 버튼이 켜지지 않습니다.

먼저 사용자 전환 블록만 붙여 넣고 `dbops` 사용자 프롬프트로 바뀐 뒤, **`▼`와 `▲` 사이의 값을 자신의 환경에 맞게 바꾼** 두 번째 블록을 붙여 넣습니다.

| 바꿀 값 | 어디서 확인하나 |
| --- | --- |
| `EKS_CLUSTER` | **설치 · 배포 → 설치 개요** 의 **배포 상태** 에 `EKS <이름>`으로 표시됩니다. |
| `PG_CLUSTER`, `MYSQL_CLUSTER` | AWS 콘솔 **Aurora and RDS → 데이터베이스** 의 Aurora **클러스터** 식별자입니다(인스턴스 식별자가 아닙니다). Aurora MySQL이 없으면 `MYSQL_CLUSTER=''`처럼 따옴표만 남기고 비웁니다. |
| `PG_SECRET`, `MYSQL_SECRET` | 각 DB의 마스터 시크릿 이름입니다. 4-2에서 고른 것과 같습니다. RDS가 관리하는 시크릿(`rds!cluster-…`)도 작은따옴표 안에 그대로 넣습니다. Aurora MySQL이 없으면 `MYSQL_SECRET=''`으로 비웁니다. |

> **값을 바꾼 블록을 메모장에 복사해 두세요.** Session Manager 터미널은 20분 동안 입력이 없으면 끊깁니다. 터미널을 새로 열 때마다(5-3, 5-11, 8-1, 8-5) 사용자 전환 한 줄을 먼저 실행한 뒤 이 두 번째 블록을 다시 붙여 넣어야 합니다. 여러 번 붙여 넣어도 문제없습니다.

```bash
sudo -u dbops -H bash
```

```bash
# ▼ 자신의 값으로 바꿉니다
export AWS_REGION=ap-northeast-2        # 리전
EKS_CLUSTER='lab-mon-eks'               # 2장에서 만든(또는 고른) EKS 클러스터 이름
PG_CLUSTER='labdb-pg'                   # Aurora PostgreSQL 클러스터 식별자
PG_SECRET='labdb/postgresql/master'     # PostgreSQL 마스터 시크릿 이름
MYSQL_CLUSTER='labdb-mysql'             # Aurora MySQL 클러스터 식별자 (없으면 '' 로 비웁니다)
MYSQL_SECRET='labdb/mysql/master'       # MySQL 마스터 시크릿 이름 (없으면 '' 로 비웁니다)
# ▲
export PATH=/usr/local/bin:$PATH AWS_DEFAULT_REGION=$AWS_REGION
export KUBECONFIG=$HOME/workshop-kubeconfig
aws eks update-kubeconfig --region $AWS_REGION --name $EKS_CLUSTER \
  --kubeconfig $KUBECONFIG --alias $EKS_CLUSTER
cd /opt/dbops-unified/app
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
CTX=$(kubectl config current-context)
ARGS="--account $ACCOUNT --region $AWS_REGION --cluster $EKS_CLUSTER --context $CTX"
[ -n "$PG_CLUSTER" ] && ARGS="$ARGS --postgresql-cluster $PG_CLUSTER --postgresql-secret $PG_SECRET"
[ -n "$MYSQL_CLUSTER" ] && ARGS="$ARGS --mysql-cluster $MYSQL_CLUSTER --mysql-secret $MYSQL_SECRET"
P="kubectl -n workshop-load exec deploy/postgresql-load-generator -c loadgen --"
echo "클러스터: $EKS_CLUSTER · 리전: $AWS_REGION · PostgreSQL: $PG_CLUSTER · MySQL: $MYSQL_CLUSTER"
```

마지막 줄에 클러스터·리전·DB 이름이 자신의 값으로 나오면 준비된 것입니다. EKS 접속 준비 명령이 실패하면 클러스터 이름을 확인해 두 번째 블록을 다시 붙여 넣습니다. 계정 번호와 비밀 값은 화면에 출력하지 않습니다.

이제 설치합니다. 먼저 `plan`으로 무엇을 만들지 확인합니다. 아무것도 만들지 않습니다.

```bash
python3 scripts/integration/loadgen_setup.py plan $ARGS
```

`Plan only. Nothing was created and no secret value was read.`로 끝나면 정상입니다. `ERROR:`로 시작하는 줄이 나오면 클러스터 식별자와 시크릿 이름을 다시 확인합니다.

```bash
python3 scripts/integration/loadgen_setup.py apply $ARGS
kubectl -n workshop-load get deployments
```

`apply`는 Pod가 뜰 때까지 기다렸다가 끝납니다(1분쯤). 출력의 `Start scenario 07 with tools/loadgen.py …`는 이 실습에서 하지 않는 일이니 넘어갑니다. 마지막 명령에서 Deployment가 `1/1`로 나오면 준비된 것입니다.

`apply`는 namespace `workshop-load`에 Deployment를 만듭니다(PostgreSQL용 하나, MySQL을 넣었으면 MySQL용도 하나). PostgreSQL에는 이때 실습용 역할 `workshop_loadgen`과 빈 스키마 `workshop_07`도 만듭니다. 테이블은 아직 없습니다. 마스터 암호는 이 프로그램이 Secrets Manager에서 읽어 Kubernetes Secret에 바로 넣으며, 화면이나 파일에 남기지 않습니다.

## 5-3. 잠금 상황 만들기

5-2와 같은 터미널에서 이어서 실행합니다. 터미널이 끊겼거나 새로 열었다면 5-2의 사용자 전환 블록을 먼저 실행한 뒤 값을 바꿔 둔 두 번째 블록을 다시 붙여 넣습니다.

먼저 잠금을 걸 테이블 `workshop_07.accounts`와 행 10개를 만듭니다.

```bash
$P psql -c "CREATE TABLE IF NOT EXISTS workshop_07.accounts (id bigint PRIMARY KEY, balance numeric(14,2) NOT NULL); INSERT INTO workshop_07.accounts SELECT g, 1000.00 FROM generate_series(1, 10) AS g ON CONFLICT (id) DO NOTHING;"
$P psql -tAc "SELECT count(*) FROM workshop_07.accounts"
```

첫 명령이 `CREATE TABLE`과 `INSERT 0 10`을, 둘째 명령이 `10`을 출력하면 준비된 것입니다.

이제 세션 세 개를 만듭니다. A가 행 하나를 잡고 25분 동안 놓지 않고, B가 A를, C가 B를 기다립니다.

```bash
(nohup $P psql -c "BEGIN; UPDATE workshop_07.accounts SET balance = balance - 100 WHERE id = 1; SELECT pg_sleep(1500); ROLLBACK;" >/tmp/lock-a.log 2>&1 &)
sleep 6
(nohup $P psql -c "BEGIN; UPDATE workshop_07.accounts SET balance = balance - 100 WHERE id = 2; UPDATE workshop_07.accounts SET balance = balance - 100 WHERE id = 1; ROLLBACK;" >/tmp/lock-b.log 2>&1 &)
sleep 6
(nohup $P psql -c "UPDATE workshop_07.accounts SET balance = balance - 100 WHERE id = 2;" >/tmp/lock-c.log 2>&1 &)
sleep 8
$P psql -tAc "SELECT pid, wait_event_type, wait_event, pg_blocking_pids(pid) FROM pg_stat_activity WHERE usename = current_user AND pid <> pg_backend_pid() ORDER BY pid"
```

마지막 조회가 아래처럼 세 줄을 출력하면 준비된 것입니다. 첫 칸은 세션 번호(pid)라서 숫자는 다르게 나옵니다.

```text
6092|Timeout|PgSleep|{}
6098|Lock|Transactionid|{6092}
6102|Lock|Transactionid|{6098}
```

첫 줄이 잠금을 쥔 세션 A이고, 나머지 두 줄이 앞 세션을 기다리는 B와 C입니다. 세 줄이 아니면 `cat /tmp/lock-a.log`로 오류를 확인합니다.

> **세션 A는 25분 뒤 스스로 끝납니다.** 조사에 5~7분이 걸리므로, 이 블록을 실행한 뒤 바로 5-4로 넘어가 25분 안에 5-6의 승인까지 마칩니다. 시간이 지나 버렸다면 세션 세 개를 만드는 블록을 다시 실행하고 5-4부터 새로 조사합니다.

## 5-4. 조사 시작

**AI 장애 대응 → DB 인스턴스 조사 → 새 조사 시작** 을 엽니다. 증상을 평소 말하듯 적습니다. DB 이름을 함께 적으면 대상을 바로 찾습니다(아래 예시의 `labdb-pg`는 자신의 PostgreSQL 클러스터 식별자로 바꿉니다). 입력 칸 오른쪽 아래의 종이비행기 모양 버튼(마우스를 올리면 **대상 확인**)을 누릅니다.

```text
labdb-pg 에서 계좌 이체 처리가 몇 분 전부터 멈춘 것처럼 느립니다. UPDATE 문이 끝나지 않고 대기하는 세션이 쌓이고 있는데 원인을 찾아줘
```

![증상을 입력하는 화면](../assets/05-inv-1-ask.png)

콘솔이 추정한 **대상 DB** 를 보여 줍니다. 에이전트는 이 대상만 조회하므로, 맞지 않으면 여기서 바꿉니다. **증상이 보인 시각** 은 이미 끝난 장애를 조사할 때 넣는 칸입니다. 이 실습에서는 비워 둡니다. **조사 시작** 을 누릅니다.

![조사 대상을 확인하는 화면](../assets/05-inv-1b-proposal.png)

인시던트 화면으로 넘어가 **조사 중** 으로 표시됩니다. 시작 직후의 헬스 체크에서 이상으로 나온 지표(예: lock 대기 세션 수)가 **주요 지표** 에 그래프로 나옵니다. 조사가 끝날 때까지 화면이 스스로 갱신됩니다.

![조사 중인 인시던트 화면](../assets/05-inv-2-running.png)

## 5-5. 조사 결과 읽기

5~7분 지나면 상태가 **승인 대기** 로 바뀝니다(측정값 4분 44초, 4분 50초, 5분 31초, 5분 59초, 6분 40초, 6분 56초). 아래 화면은 이때의 모습입니다. **승인 대기** 가 아니라 **완화 계획 제시** 나 **데이터 부족** 으로 끝났다면 5-8을 봅니다.

**요약** 탭에 증상과 영향, 근본 원인, 완화 계획이 한 화면에 정리됩니다. 위쪽의 "승인 요청이 있습니다"는 사람의 결정을 기다리는 조치가 있다는 뜻입니다. 그 옆의 **만료** 는 승인할 수 있는 마지막 시각이고, 요청한 때부터 1시간 뒤입니다.

![승인 대기 상태의 요약 탭](../assets/05-inc-1-summary.png)

**근본원인** 탭은 결론과 그것을 뒷받침하는 관찰을 보여 줍니다. 관찰마다 실제로 조회한 결과(세션 목록 등)가 연결돼 있어, 결론이 무엇에 근거했는지 확인할 수 있습니다. 아래 화면에서는 잠금을 쥔 세션의 pid와 그 뒤에 줄 선 세션들을 조회 결과로 특정했습니다. **조사 타임라인** 탭은 같은 과정을 시간 순서로 보여 줍니다.

![근본원인 탭](../assets/05-inc-3-rootcause.png)

## 5-6. 조치 승인과 실행

**완화계획** 탭(또는 요약의 **완화계획에서 승인**)을 엽니다. **승인이 필요한 단계** 에 실행할 조치, 근거, 영향 범위, 사전 검증, 사후 검증 기준, 롤백 방법이 적혀 있습니다. 실행 수단이 없는 권고(애플리케이션 수정, 파라미터 변경 등)는 **사람 절차** 로 따로 나옵니다. 인시던트 화면의 **GOLD** 는 그 DB의 등급이고, GOLD 대상의 계획에는 "운영 영향이 큰 서버입니다"라는 경고가 함께 표시됩니다.

![완화계획 탭의 승인이 필요한 단계](../assets/05-inc-4-plan.png)

내용을 확인한 뒤 단계마다 **승인** 또는 **거절** 을 고르고(처음에는 **거절** 이 선택돼 있습니다), 코멘트를 적고(선택) **결정 제출** 을 누릅니다. 이 버튼에는 `결정 제출 (승인 1 · 거절 0)`처럼 고른 수가 함께 표시됩니다. 승인은 Cognito 그룹 `dbops-approver`의 사용자만 할 수 있습니다. `admin`은 이 그룹에 들어 있습니다.

![단계별 승인 선택과 결정 제출](../assets/05-inc-5-approve.png)

확인 창에 실행될 조치가 다시 표시됩니다. **제출** 을 누르면 승인한 단계가 바로 실행됩니다. 1~2분 기다리면 화면이 스스로 바뀝니다. 새로고침하지 않아도 됩니다.

![결정 제출 확인 창](../assets/05-inc-6-confirm.png)

**완화계획** 탭 위쪽에 **조치 후 확인** 이 나타납니다. 조치가 실행됐는지, 계획에 적힌 성공 기준을 만족하는지, 처음에 이상이던 헬스 체크가 60초 뒤 정상으로 돌아왔는지를 줄마다 보여 줍니다. 아래 화면에서는 대상 세션이 종료됐고 lock 대기 세션 수가 2에서 0으로, 최장 실행 쿼리 경과와 최장 트랜잭션 경과가 758.998초에서 0.002초로 돌아왔습니다.

![조치 후 확인](../assets/05-inc-8-executed.png)

상태가 **해결됨** 으로 바뀌면 끝난 것입니다. 조사를 시작해서 **해결됨** 까지 7~9분 걸립니다(측정값 7분 8초, 7분 27초, 8분 41초, 8분 57초, 8분 59초, 9분 3초. 계획을 읽고 승인을 누르기까지의 1~2분 포함). 위쪽의 **리포트 복사**·**다운로드** 로 전체 리포트를 받을 수 있습니다.

![해결됨 상태의 인시던트](../assets/05-inc-7-final.png)

## 5-7. 검토 탭과 조사 목록

**검토** 탭은 결론을 뒷받침하는 근거가 충분한지 사람이 따져 볼 수 있게, 관찰과 출처의 연결, 반대 증거 확인 기록, 원인과 완화 계획의 연결을 모아 보여 줍니다. **워크플로 검사 기록** 에는 근거 연결을 자동으로 점검하다 걸린 항목이 남습니다.

![검토 탭](../assets/05-inc-9-review.png)

**DB 인스턴스 조사** 목록에 모든 조사가 상태와 함께 남습니다. 증상·ID·DB 이름으로 찾고 상태와 대상으로 걸러 볼 수 있습니다.

![조사 목록](../assets/05-inc-10-list.png)

## 5-8. 결과가 다르게 나왔을 때

같은 문제를 조사해도 결과는 매번 조금씩 다릅니다. 5-5에서 **승인 대기** 가 아닌 상태로 끝났다면 아래 표를 봅니다.

| 끝난 상태 | 할 일 |
| --- | --- |
| **완화 계획 제시** (승인할 단계가 없음) | 먼저 이 DB를 4-2에서 **조치 계정을 만들 DB** 로 골랐는지 확인합니다. **AI 장애 대응 → AI 스택 배포** 의 **설정 변경 후 다시 배포** 를 누르면 1단계에 고른 DB가 보입니다(확인만 하고 **나가기**). 고르지 않았거나 PostgreSQL 16 이하이면 몇 번을 조사해도 승인 단계는 나오지 않습니다. 골랐다면 5-3의 잠금을 둔 채 5-4부터 다시 조사합니다. |
| **데이터 부족** | 5-3의 마지막 조회 명령을 다시 실행해 세션 세 개가 살아 있는지 확인합니다. 세 줄이 나오면 5-4부터 다시 조사합니다. 세션 A가 이미 끝났다면 세션 세 개를 다시 만든 뒤 조사합니다. |

예시 환경에서 조사한 결과입니다(시간은 인시던트 기록의 시각 기준).

| 대상과 상황 | 결과 | 걸린 시간 |
| --- | --- | --- |
| PostgreSQL, 5-3의 잠금 (여섯 번) | 승인 대기 → 승인 → 해결됨. 잠금을 쥔 세션을 찾아 세션 종료(`PG_TERMINATE_BACKEND`)를 제안했고, 승인하자 실행돼 잠금 대기 세션이 2개에서 0개가 됐습니다. | 승인 요청까지 4분 44초~6분 56초, 해결됨까지 7분 8초~9분 3초 |
| MySQL, 같은 방식으로 만든 잠금 (한 번) | 승인 대기 → 승인 → 해결됨. 잠금을 쥔 세션을 찾아 세션 종료(`MY_KILL_BLOCKING`)를 제안했고, 승인하자 실행돼 잠금을 기다리던 트랜잭션이 2개에서 0개가 됐습니다. | 승인 요청까지 4분 57초, 해결됨까지 8분 11초 |

MySQL의 잠금은 이 실습의 단계에 없습니다. 위 결과는 5-3과 같은 방식으로 잠금을 만들고, 기다리는 세션이 도중에 포기하지 않도록 `innodb_lock_wait_timeout`을 1800초로 늘린 상태에서 조사한 것입니다.

`performance_schema`가 꺼진 MySQL(Aurora MySQL의 기본값)에서는 조치를 실행하기 직전에, 어느 세션이 어느 세션을 막고 있는지까지는 다시 확인하지 못합니다. 승인하기 전에 **근본원인** 탭의 근거를 직접 확인합니다.

## 5-9. 애플리케이션 화면

5-9와 5-10은 3-7~3-9에서 앱을 등록하고 4-4에서 **서비스 조사 사용** 을 켰을 때만 할 수 있습니다. 하지 않았다면 5-11로 넘어갑니다.

**AI 장애 대응 → 애플리케이션 (Application Signals)** 은 3장에서 등록한 서비스의 요청 수, p99 지연, 5xx·4xx, SLO를 보여 줍니다. 4장에서 **서비스 조사** 로 고른 서비스에는 **조사 가능** 표시가 붙습니다.

![서비스 목록](../assets/05-app-1-services.png)

**의존성** 탭은 서비스 사이의 호출 관계와 호출 수를, **트레이스** 탭은 저장된 요청을 5xx → 4xx → 느린 순으로 보여 줍니다. **SLO** 탭은 Application Signals에 SLO를 만들었을 때 채워집니다.

![트레이스 탭](../assets/05-app-4-traces.png)

서비스 이름을 누르면 상세 화면이 열립니다. 실시간 상태 점검, 오퍼레이션별 지표, 이 서비스가 호출하는 대상과 호출하는 쪽이 나옵니다. 샘플 서비스 `shop-web`은 `GET /product`에서 5xx가 계속 발생하도록 만들어져 있습니다. 5xx 비율이 기준(5%)보다 낮으면 일부 5xx가 있어도 상태 점검에는 **정상** 으로 표시됩니다.

![서비스 상세 화면](../assets/05-app-5-detail.png)

## 5-10. 서비스 조사

`shop-web`의 상세 화면에서 **이 서비스 조사 시작** 을 누르고 증상을 적은 뒤 **조사 시작** 을 누릅니다. 서비스 조사는 권고까지만 하고, 실행하는 조치는 없습니다.

```text
shop-web 서비스에서 5xx 오류가 계속 발생합니다. 원인이 shop-web 자체인지 의존하는 shop-api 인지 확인해 주세요.
```

![서비스 조사 시작 창](../assets/05-app-6-start.png)

DB 조사와 같은 인시던트 화면으로 넘어갑니다. 4~7분 뒤 상태가 **권고 제시** 로 바뀌면 끝난 것입니다(측정값 225초, 245초, 250초, 305초, 386초, 423초). 서비스 조사에서는 "완화 계획 제시"가 이 이름으로 표시됩니다.

**권고 제시** 로 끝난 조사는 원인을 `shop-web` 쪽으로 판정합니다(위 6회 모두). `shop-api`가 404로 응답한 것을 `shop-web`이 502로 바꿔 응답한다는 내용입니다. 샘플 서비스에 일부러 넣어 둔 동작과 같습니다.

같은 증상이라도 **데이터 부족** 으로 끝날 때가 드물지 않습니다. 최근 네 번의 실습에서는 조사 일곱 번 가운데 세 번이 그렇게 끝났습니다(3분 40초~6분 32초 뒤). 그때는 조사를 다시 시작합니다. 한 번 더 **데이터 부족** 이 나와도 다시 시작하면 됩니다. 네 번의 실습 모두 늦어도 세 번째 조사에서는 **권고 제시** 가 나왔습니다. 결과는 **DB 인스턴스 조사** 목록에 대상 `svc-shop-web`으로 함께 남습니다.

## 5-11. 실습 도구 내리기

실습을 마치면 5-2에서 띄운 Pod를 내립니다. 터미널이 끊겼거나 새로 열었다면 5-2의 사용자 전환 블록을 먼저 실행한 뒤 값을 바꿔 둔 두 번째 블록을 다시 붙여 넣습니다.

```bash
kubectl -n workshop-load scale deploy --all --replicas=0
```

`deployment.apps/… scaled`가 출력되면 된 것입니다. 5-3의 세션 A가 조치로 종료됐다면 B와 C는 이미 스스로 끝났습니다. 조치를 실행하지 않았더라도 Pod를 내리면 세션이 모두 끊깁니다.

DB에 만든 `workshop_07` 스키마와 `workshop_loadgen` 역할은 남습니다. 부하 생성기 자체는 8장에서 지웁니다.
