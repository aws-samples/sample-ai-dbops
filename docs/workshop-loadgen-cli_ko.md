# 시나리오 07 부하 생성기: 기존 EKS에서 유한 Job으로 실행 (통합 시험용)

이 문서의 모든 명령은 **이 저장소 루트**에서 실행합니다. 설치 도구는 `scripts/integration/loadgen_setup.py`, 실행 도구는 `tools/loadgen.py`, 유한 실행 wrapper는 `tools/run-bounded.sh`, 시나리오 원본은 `workshop-scenarios/`입니다.

이 저장소에는 **07번 잠금 블로킹 체인**(MySQL: 보유자 1 + 대기자 1, PostgreSQL: 3단 체인) 시나리오만 있습니다. 통합 콘솔에는 부하를 거는 화면이 없고, 터미널에서 실행합니다. 순서는 (0) 부하 생성기 설치(한 번) → (2~6) MySQL 07 실행·확인·중지 → (7) PostgreSQL 07 입니다. 먼저 MySQL **600초**를 실행하고 중지·DB 잔여 세션을 확인한 뒤 PostgreSQL을 실행하는 것을 권장합니다.

## 0. 부하 생성기 설치 (클러스터마다 한 번)

`tools/loadgen.py`는 `workshop-load` namespace의 부하 생성기 Deployment가 있어야 동작합니다. 없으면 아래 도구로 설치합니다. 설치된 Deployment는 **부하 없음**(`WORKSHOP_ENABLED_CASES=none`) 상태로 대기합니다.

```bash
export CTX="$(kubectl config current-context)"
python3 scripts/integration/loadgen_setup.py plan \
  --account "$AWS_ACCOUNT_ID" --region "$AWS_REGION" --cluster "$EKS_CLUSTER_NAME" --context "$CTX" \
  --mysql-cluster "$MYSQL_CLUSTER_ID" --postgresql-cluster "$PG_CLUSTER_ID"
python3 scripts/integration/loadgen_setup.py apply   <위와 같은 인자>
```

- `plan`은 조회만 합니다. 대상 DB의 writer 주소·마스터 계정·마스터 시크릿 이름과 만들 객체를 보여 주고, 시크릿 값은 읽지 않습니다.
- `apply`가 만드는 것: namespace `workshop-load`, ConfigMap 3개(스크립트, MySQL·PostgreSQL 07 SQL), Secret `workshop-loadgen-db`, Deployment 2개. 엔진을 하나만 지정하면 그 엔진 것만 만듭니다.
- PostgreSQL을 지정하면 `apply`가 올리는 Pod의 초기화 컨테이너(마스터 계정)가 DB에 역할 `workshop_loadgen`과 **빈 스키마 `workshop_07`** 을 만듭니다. 테이블과 행은 만들지 않고 부하도 없습니다. 부하 생성기 Pod는 `workshop_loadgen`으로 접속하므로, 부하(`tools/loadgen.py start`)를 걸지 않고도 `kubectl -n workshop-load exec deploy/postgresql-load-generator -c loadgen -- psql`로 이 스키마에 실습용 테이블을 만들 수 있습니다(통합 콘솔 워크샵 5-3이 이 방법으로 오래 유지되는 잠금을 만듭니다). 이 동작은 단위 테스트로만 확인했고 실환경에서는 아직 실행하지 않았습니다.
- 마스터 암호는 Secrets Manager에서 이 프로세스의 메모리로 읽어 `kubectl`의 표준 입력으로 Kubernetes Secret에 넣습니다. 출력·파일·명령줄에 남기지 않습니다. Secret이 이미 있으면 그대로 쓰고 마스터 시크릿을 읽지 않습니다. 기본은 RDS가 관리하는 마스터 시크릿이고, 없으면 `--mysql-secret` / `--postgresql-secret`으로 지정합니다.
- PostgreSQL 쪽은 Pod의 관리자 initContainer가 로그인 역할 `workshop_loadgen`을 만듭니다(설치 시점의 DB 변경). 그 역할의 암호는 마스터 암호에서 계산하므로 같은 DB에 다시 설치해도 같습니다.
- DB 보안 그룹에 EKS 클러스터 보안 그룹의 인바운드 규칙이 없으면 `plan`·`apply`가 알려 줍니다. 다른 규칙(CIDR 등)으로 이미 열려 있을 수 있으므로 막지는 않습니다. `apply --authorize-network`를 주면 없는 규칙만 추가합니다.
- 계정·EKS·kubectl 컨텍스트가 서로 다르거나, DB 엔진·포트·상태가 맞지 않으면 아무것도 만들기 전에 멈춥니다.
- 지울 때: `python3 scripts/integration/loadgen_setup.py remove …` (`REMOVE-LOADGEN` 입력 후 namespace 삭제). DB의 `workshop_07` 객체와 `workshop_loadgen` 역할, 추가한 보안 그룹 규칙은 남습니다.

실행 기록: 2026-11-27 에 설치 마법사가 만든 EKS(1.37)와 Aurora MySQL 클러스터에서 `plan` → `apply`(두 번) → `tools/loadgen.py plan` → `start`(07, 900초) → `inspect` → `stop` 을 실행해 확인했습니다. 부하 중 `Threads_running` 이 약 2 에서 4~5 로, `Innodb_row_lock_current_waits` 가 0 에서 1 로 올랐고 `stop` 뒤 원래 값으로 돌아왔습니다. PostgreSQL 쪽(`--postgresql-cluster`, PG07)은 오프라인 시험(`scripts/tests/test_integration_loadgen_setup.py`, 가짜 `aws`·`kubectl`)으로만 확인했습니다.

## 실행 전 알아둘 점

- 저장소를 받거나 `plan`을 실행하는 것만으로는 부하가 시작되지 않습니다. `start`에서 DB 주소 확인과 `RUN-WORKSHOP` 입력이 있어야 변경합니다.
- 계정 ID·리전·EKS 클러스터 이름은 실행하는 사람이 지정합니다(아래 예시의 `$AWS_ACCOUNT_ID`, `$AWS_REGION`, `$EKS_CLUSTER_NAME`). 실행할 때 계정·EKS API와 현재 kubectl 컨텍스트를 다시 대조합니다. DB 주소는 **현재 Deployment에서 읽으며 추측하거나 고정하지 않습니다.**
- 필요한 기존 자원: `workshop-load` namespace, `mysql-load-generator` 또는 `postgresql-load-generator` Deployment, 이들이 참조하는 기존 DB Secret (0번에서 설치). 없으면 `tools/loadgen.py`는 새 DB/Secret을 임의 생성하지 않고 중단합니다.
- 플랫폼의 Prometheus/Grafana/AMP, UI, IAM, 네트워크, 저장소는 설치·변경하지 않습니다. Secret 값도 읽거나 파일로 저장하지 않습니다. Kubernetes는 실행 시 기존 Secret 참조를 해석합니다.
- 선택한 엔진의 기존 부하 Deployment만 **replicas=0**으로 멈춥니다. 원래 템플릿·ConfigMap은 그대로입니다. 새 Job의 Pod에도 기존 라벨을 보존하고 실행 식별 라벨만 추가하여 기존 NetworkPolicy 선택조건을 유지합니다. 별도 ConfigMap 2개, Job 1개, 중복실행 잠금 ConfigMap 1개를 만듭니다. 다른 엔진의 기존 부하는 자동 중지하지 않습니다.
- **실습 전용 DB에서만 실행하십시오.** MySQL은 기존 관리자 계정을 사용합니다. PG는 관리자 init에서 역할·선택 스키마·exporter 스키마 접근 권한을 준비합니다. 테이블 기본 SELECT 권한과 실제 부하는 소유자인 `workshop_loadgen` 역할로 처리하여 관리자가 자신에게 `GRANT workshop_loadgen`을 추가하지 않도록 바꿨습니다. PostgreSQL 16+의 역할 생성자가 자동으로 받는 ADMIN 멤버십은 별개입니다. 새 스키마·샘플행과 PG 권한 준비 결과는 중지해도 남습니다.
- 07번은 MySQL 5행, PG 10행을 준비하며 누락 고정행만 보충합니다. 부하는 UPDATE 후 ROLLBACK을 반복합니다. 기존 객체 형태/소유권 충돌은 자동 삭제·소유권 이전으로 해결하지 않습니다.
- 본 부하 컨테이너 실행시간에는 샘플 준비도 포함됩니다(PG 관리자 init 시간은 별도). 기본 600초, 허용 180~1800초입니다. 본 부하 컨테이너의 내부 GNU timeout이 정상 시간종료를 담당하고, Kubernetes Job에는 준비 지연에 대비한 **선택 시간+600초** 최종 상한이 있습니다. 재시도는 꺼져 있습니다.
- Kubernetes 시간상한은 DB 서버의 문장을 강제 종료하는 보장이 아닙니다. Pod 중지 뒤 **DB 세션과 잠금 해제 확인이 필수**입니다.
- 같은 시간에 피어가 부하 Deployment를 수정하거나 다른 seed/부하를 시작하지 않도록 합의하십시오. 이 도구의 잠금은 다른 수동 작업이나 GitOps까지 막지는 못합니다. HPA 또는 미종료 Job을 발견하면 안전하게 중단합니다.

## 1. 실행 위치와 무결성 확인

필요 도구: 기존 AWS CLI, kubectl, Python 3.10+. 로컬 실행 도구에는 추가 Python 패키지가 필요 없습니다. MySQL 부하 Pod는 태그와 다이제스트로 고정된 `public.ecr.aws/docker/library/python:3.12.12-slim-bookworm` 이미지를 사용하고, 처음 SQL을 실행할 때 PyPI에서 해시 고정 `PyMySQL==1.2.3` wheel을 설치합니다. Pod에 PyPI egress가 없으면 설치에 실패하며 부하는 시작되지 않습니다(`부하 시작 실패: PyPI 접근 필요` 한 줄만 출력하고 MySQL 대기 루프에 들어가기 전에 종료). pip는 `--no-cache-dir --timeout 15 --retries 2`로 제한하며, pip 출력은 인덱스 URL·프록시 자격 노출을 막으려고 로그에 남기지 않습니다. 부하 없음(`none`)에서는 pip를 실행하지 않습니다. 부하 Pod 메모리 limit 256Mi(request 128Mi)는 pip 설치 시점의 실측을 하지 않았으므로(미확인) 근거 없이 올리지 않았습니다. 설치 중 OOMKilled가 관측되면 실측값을 근거로 별도 변경하십시오. PostgreSQL 이미지는 `postgres:16`입니다. 이미지 내부 Bash·GNU timeout이 필요합니다. 로컬 도구는 아무것도 설치하지 않습니다.

이 저장소를 작업 환경(CloudShell 등)에 가져온 뒤 저장소 루트에서 실행합니다. 업로드 메뉴가 없는 VPC CloudShell에서는 기존에 승인된 전달 경로를 사용하십시오. 실행 전에 `tools/` 하위 파일 무결성을 확인할 수 있습니다.

```bash
python3 tools/integrity/verify_package.py
```

이 검사는 `tools/MANIFEST.json`에 적힌 `tools/` 하위 파일만 대조합니다. 시나리오 SQL·플랫폼 설정·저장소의 다른 파일은 대상이 아니며, 그 무결성은 Git 이력으로 확인합니다. 불일치가 있으면 실행하지 마십시오.

`runs/`의 plan·실행 기록·로그는 보존하십시오. 실제 비밀번호는 들어가지 않지만 내부 주소·운영 로그이므로 공개 공유하지 마십시오.

## 2. MySQL 계획 확인: 부하 미실행

```bash
export CTX="$(kubectl config current-context)"
kubectl --context "$CTX" -n workshop-load get deployments,pods -o wide
python3 tools/loadgen.py plan \
  --account "$AWS_ACCOUNT_ID" --region "$AWS_REGION" \
  --cluster "$EKS_CLUSTER_NAME" --context "$CTX" \
  --engine mysql --cases 07 --seconds 600 --state runs/mysql-07
```

출력의 `host`, `cases`, `original_replicas`를 확인하십시오. `host`가 실습용 MySQL Writer인지 확인하십시오. plan 이후 Deployment가 바뀌면 start는 거부합니다. 그 경우 기존 기록을 지우지 말고 새로운 `--state` 경로로 plan을 다시 만드십시오.

다른 엔진의 기존 부하가 실행 중이면 지표에 그 영향이 섞일 수 있습니다. 초기 `get deployments,pods` 결과에서 확인하고, 다른 부하의 중지 여부는 별도로 결정하십시오.

## 3. MySQL 시작

```bash
read -r -p 'plan에 표시된 실습 DB host를 입력하세요: ' DB_HOST
python3 tools/loadgen.py start --state runs/mysql-07 --confirm-db "$DB_HOST"
```

다시 표시되는 변경 범위를 확인한 뒤 `RUN-WORKSHOP`을 입력하십시오. 기존 MySQL 부하 Pod가 사라진 것을 확인한 후 새 Job이 생성됩니다. server dry-run/권한 또는 중복실행 문제가 있으면 멈춥니다. **시작 요청 완료는 실제 SQL·메트릭 성공을 뜻하지 않습니다.**

## 4. 실행 결과 확인

```bash
python3 tools/loadgen.py inspect --state runs/mysql-07
```

필요한 시점에 같은 명령을 다시 실행할 수 있습니다. 이 명령은 로그·상태를 읽고 `runs/mysql-07/`에 저장하며 부하를 추가하지 않습니다.

- 처음 약 90초 동안 `WARMING` 또는 성공 횟수 0일 수 있습니다. 07번은 잠금 보유자/대기자의 한 주기가 완료돼야 성공을 기록합니다.
- 진행 중 `HEALTH OK ... loops fresh=1`과 07번 성공 횟수 증가를 확인합니다. 이것은 최근 클라이언트 SQL 성공과 루프 상태의 증거입니다. **실제 잠금 체인 존재와 메트릭 수신은 별도로 확인합니다.**
- `BOOTSTRAP_FAILED`, `FIXTURE_SHORT`, `PREPARATION_FAILED`, `GAVE_UP`, `DEGRADED`는 완료가 아닙니다. 오류가 나면 무작정 반복 실행하거나 전체 시나리오로 확대하지 마십시오.
- 정상 시간종료는 로그의 `DURATION_ENDED_WITH_SELECTED_CASE_EVIDENCE`, Job/Pod의 성공 종료로 확인합니다. `INCOMPLETE`, `DeadlineExceeded`, 조기 종료는 실패 또는 미완료입니다.
- Job 종료 후에도 로그와 ConfigMap은 남겨 둡니다. inspect로 확보한 뒤 stop으로 정리합니다. `stop` 이전에 증거를 보관하십시오.

## 5. 메트릭 도착 확인

피어가 구성한 **현재 데이터 소스**에서 부하 전·실행 중·종료 후를 비교하십시오. 새 Prometheus나 Grafana를 설치하지 않습니다.

MySQL 소스에 정의된 예시 메트릭:

- `mysql_rt_innodb_lock_waits_lock_wait_count`
- `mysql_rt_innodb_lock_waits_max_wait_seconds`
- `mysql_global_status_innodb_row_lock_waits` (누적 카운터는 `rate(...[5m])` 사용)

PostgreSQL 기본 관측에는 `pg_locks_count`, `pg_stat_database_xact_rollback`을 사용할 수 있습니다. `pg_locks_count`의 전체 수만으로 대기 체인 발생을 단정하지 마십시오. **DB 직접 조회**(`tools/checks/postgresql_readonly.sql`)로 `pg_blocking_pids()` 관계를 함께 확인합니다.

실제 수신 시리즈의 `cluster`, `db_engine`, `db_instance`, `instance`를 먼저 확인하여 정확한 DB를 한정하십시오. 환경마다 `instance` 값이 DB 이름 또는 다른 식별자일 수 있으므로 host를 그대로 대입하지 마십시오. `cluster`가 없으면 조건을 임의 삭제해 모든 DB를 합치지 말고 피어에게 라벨 연결을 확인하십시오.

성공 판단: 해당 DB의 최신 scrape/샘플 시각, 선택 지표의 실행 중 변화, 종료 뒤 대기 해소를 함께 봅니다. HA Pod별 시리즈는 그대로 확인하고 무조건 합산하지 마십시오. `up=1`, `Pod Running`만으로 종단 수집 검증 완료라고 판단하지 않습니다. 이 도구는 플랫폼에 메트릭을 직접 밀어 넣지 않습니다.

## 6. 중지 및 잔여 세션 확인

600초 자동 종료 전에도 아래 명령으로 중지할 수 있습니다.

```bash
python3 tools/loadgen.py inspect --state runs/mysql-07
python3 tools/loadgen.py stop --state runs/mysql-07
```

`STOP-WORKSHOP` 입력 후 **이번 실행 소유 UID·라벨이 맞는 Job과 ConfigMap만** 정리합니다. 기존 Deployment·샘플 데이터는 삭제하지 않고, 기존 replicas를 자동 복구하지 않습니다. 실패한 부분 실행도 같은 state의 stop으로 정리할 수 있습니다. 외부에서 자원이 바뀌었으면 임의 삭제하지 않고 거부합니다.

`stop` 도구가 AWS 조회 권한/일시 통신 문제로 시작조차 못 하지만 기존 kubectl 컨텍스트는 살아 있다면, 아래 긴급 중지 절차로 **plan에 기록된 이번 Job만** 지울 수 있습니다. 다른 namespace 전체 삭제나 기존 Deployment 재시작은 하지 마십시오. 이 경로는 소유 UID를 직접 재검증하지 않으므로 출력한 라벨·이름을 직접 확인해야 합니다.

```bash
RUN_ID="$(python3 -c 'import json; print(json.load(open("runs/mysql-07/plan.json"))["run"])')"
kubectl --context "$CTX" -n workshop-load get job "$RUN_ID" --show-labels
read -r -p '표시된 Job이 이번 실행이면 STOP 입력: ' CONFIRM
if [ "$CONFIRM" = STOP ]; then
  kubectl --context "$CTX" -n workshop-load delete job "$RUN_ID" --cascade=foreground --wait=true --timeout=180s
fi
```

PG라면 위 경로의 `runs/mysql-07`을 `runs/pg-07`로 바꿉니다. 통신 복구 후 원래 `stop` 도구로 전용 ConfigMap/실행잠금을 정리하십시오. EKS API 자체에 접근할 수 없으면 DB 관리자에게 개별 부하 세션 확인·중지를 요청해야 합니다.

Pod가 사라진 뒤 기존 DB 접속 도구(Workbench, psql 등)에서 `tools/checks/mysql_readonly.sql` 또는 `tools/checks/postgresql_readonly.sql`을 실행하십시오. 먼저 `inspection.json`의 Pod IP, 대상 DB·사용자, 세션 시작시각과 실제 실행문을 대조하십시오. Pod IP가 DB에 그대로 나타난다는 보장은 없으므로 IP만으로 종료 대상을 판단하지 마십시오.

잔여 세션이 있을 때만 권한 있는 관리자가 **개별 세션 ID를 확인하고** 강제 종료를 결정합니다. MySQL `KILL CONNECTION <확인한 id>`, PostgreSQL `SELECT pg_terminate_backend(<확인한 pid>);` 형태입니다. 이 명령은 SQL 파일에 실행문으로 넣지 않았고 도구도 자동 실행하지 않습니다. 특히 PG application_name은 기존 부하와 공유되므로 이름만으로 전체 세션을 종료하면 안 됩니다. 종료 후 다시 조회해 잠금·세션 해제를 확인하십시오.

기존 무한 부하를 다시 켜려면 원래 replicas와 현재 상태를 검토한 뒤 별도 결정하십시오. **이 도구의 기본 종료 상태는 기존 Deployment 0 유지**입니다.

## 7. PostgreSQL 실행

MySQL Job 정리와 DB 잔여 세션 확인을 마친 뒤 같은 흐름으로 실행합니다.

```bash
python3 tools/loadgen.py plan \
  --account "$AWS_ACCOUNT_ID" --region "$AWS_REGION" \
  --cluster "$EKS_CLUSTER_NAME" --context "$CTX" \
  --engine postgresql --cases 07 --seconds 600 --state runs/pg-07
read -r -p 'plan에 표시된 실습 PG host를 입력하세요: ' DB_HOST
python3 tools/loadgen.py start --state runs/pg-07 --confirm-db "$DB_HOST"
python3 tools/loadgen.py inspect --state runs/pg-07
```

PG는 관리자 준비 init 로그와 본 부하 로그가 모두 필요합니다. 관리자 init에는 자신에게 `GRANT workshop_loadgen`을 추가하는 문장이 없습니다. PostgreSQL 16+가 역할 생성자에게 자동 부여하는 ADMIN 멤버십이나 이전 버전에서 이미 남긴 멤버십은 자동 회수하지 않습니다.

기존 `workshop_07` 객체 소유자가 `workshop_loadgen`과 다르면 안전하게 거부하며, 자동 DROP이나 ALTER OWNER를 하지 않습니다. 07번 단독 실행에는 세션별 statement timeout 180초·lock timeout 120초·idle-in-transaction timeout 120초를 적용합니다. DB 전체 설정은 바꾸지 않습니다.

확인 후:

```bash
python3 tools/loadgen.py inspect --state runs/pg-07
python3 tools/loadgen.py stop --state runs/pg-07
```

## 다른 시나리오

없습니다. 07번 이외의 시나리오 SQL과 실행 로직은 이 저장소에서 제거했습니다. `tools/loadgen.py --cases`는 `07`만 받고, 부하 스크립트(`loadgen-common.sh`, `pg-loadgen-init.sh`)도 `07`·`all`(=07)·`none` 이외의 값을 거부합니다. 이전 매니페스트로 설치된 부하 생성기에 다른 번호가 설정돼 있어도 새 스크립트로 실행하는 Job은 07만 실행합니다.

## AI 조사와 함께 쓸 때

부하가 `HEALTH OK ... loops fresh=1`이 된 뒤 통합 콘솔의 [대상 DB] 화면에서 해당 DB의 조사를 시작합니다. 평가 러너로 시작해 채점까지 하려면 `ai-agent/evaluation/run_golden.py investigate PG07,MY07` → `score`를 씁니다(러너는 부하를 걸지 않습니다).

## 검증 범위

실제 AWS/EKS/DB, 이미지 내부 런타임, 지표 변화, DB 세션 정리는 이 저장소 반영 작업 중 실행하지 않았습니다. 미검증을 코드 수정 대신 사용하지 않았습니다.
