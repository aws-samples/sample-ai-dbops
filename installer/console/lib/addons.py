"""확장 모듈(애드온) 8개: 설명, 지금 상태, 콘솔이 할 수 있는 동작.

동작은 두 종류다.
  - config: 설치 마법사의 설정을 바꾸고 기본 배포를 다시 돌리면 적용 (deploy.sh가 그 키를 읽음)
  - job:    모듈 스크립트를 작업으로 실행 (jobs.ACTIONS에 정해 둔 인자 배열만)
상태는 읽기 전용 확인만 한다. 확인할 수 없으면 "unknown"이고 이유를 같이 돌려준다.
"""
import os
import json
from pathlib import Path

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
import configgen
from jobs import redact
from ai_ownership import OWNER_TAG, owner_value, token_for

ERRORS = (BotoCoreError, ClientError)
DAILY_REPORTING = "ai-daily-reporting"

CATALOG = [
    {"id": "custom-metrics", "name": "커스텀 메트릭 등급", "kind": "config",
     "summary": "DB마다 gold·silver·bronze·none 등급으로 커스텀 쿼리 범위와 주기(10초·1분·1시간)를 고릅니다.",
     "how": "설치 마법사에서 기본 등급과 DB별 등급을 바꾸고 마법사 5단계의 '변경 적용'을 누릅니다. "
            "이 화면의 '저장된 설정 적용'도 같은 작업입니다.", "default": "기본 gold"},
    {"id": "central-sync", "name": "중앙 동기화", "kind": "job",
     "summary": "쿼리 파일을 바꾸면 CronJob이 10분마다 exporter ConfigMap에 전파합니다. 기본 배포에 포함됩니다.",
     "how": "상태 확인·지금 동기화를 실행합니다.", "default": "기본 켜짐",
     "actions": [{"id": "status", "label": "상태 확인"}, {"id": "sync-now", "label": "지금 동기화"}]},
    {"id": "network", "name": "네트워크 연결", "kind": "config",
     "summary": "DB 보안 그룹에 EKS 인바운드를 추가하고, DB가 다른 VPC에 있으면 피어링·라우트를 만듭니다.",
     "how": "설치 마법사의 네트워크 단계에서 보안 그룹·피어링을 고르고 마법사 5단계의 '변경 적용'을 누릅니다. "
            "이 화면의 '저장된 설정 적용'도 같은 작업입니다.", "default": "보안 그룹은 선택, 피어링은 기본 끔"},
    {"id": "auto-discovery", "name": "자동 디스커버리", "kind": "config",
     "summary": "AWS API로 DB를 주기적으로 찾아 exporter를 자동으로 붙입니다.",
     "how": "'이미지 자동 준비'는 발견 작업(CronJob)을 실행할 컨테이너 이미지를 이 호스트에서 만들어 이 계정의 ECR에 올리고 "
            "아래 이미지 칸을 채웁니다(aws·kubectl·jq가 든 이미지, 공개 저장소의 이미지를 쓰지 않습니다). "
            "이미지를 준비한 뒤 켜기 여부를 저장하고 '저장된 설정 적용'을 실행합니다.",
     "default": "기본 꺼짐", "fields": [{"id": "enabled", "type": "bool"}, {"id": "image", "type": "text"}],
     "caution": "계정·리전에서 고른 엔진의 DB를 모두 찾습니다. 그 가운데 Secrets Manager에 /db-monitoring/<DB 식별자>/credentials 비밀"
                "(JSON: username, password)이 있는 DB만 수집하고, 비밀이 없는 DB는 건너뜁니다(아래 목록에 나옵니다). "
                "'모니터링 계정 만들기'로 계정을 만들면 이 비밀도 함께 저장되어 다음 실행에서 수집을 시작합니다. "
                "Aurora는 인스턴스 비밀이 없으면 클러스터 식별자의 비밀을 씁니다."},
    {"id": "daily-reporting", "name": "일일 변경 보고 수집기", "kind": "config",
     "summary": "DB 파라미터·스키마 변경을 하루 한 번 모아 비교하고 메일(SNS)로 보고합니다. DB에는 조회만 합니다.",
     "how": "'이미지 준비'로 이미지를 만든 뒤 켜기와 이미지(이 계정·리전 ECR <프로젝트>/daily-reporting 저장소의 URI@sha256 digest)를 "
            "저장하고 '저장된 설정 적용'을 실행합니다. 중앙 콘솔이 다른 이미지를 거부하므로 다른 저장소·태그만 지정한 값은 저장되지 않습니다. "
            "보고 대상 DB·수신자·시각은 중앙 콘솔의 일일 보고 화면에서 정합니다.",
     "default": "기본 꺼짐", "fields": [{"id": "enabled", "type": "bool"}, {"id": "image", "type": "text"}],
     "caution": "db-monitoring 네임스페이스에서만 켤 수 있습니다. 켜면 보고 보관용 S3 버킷·KMS 키·기본 SNS 토픽(alias/aws/sns 암호화)과 "
                "IRSA 역할을 만들고, 중앙 콘솔이 읽는 바인딩 파일(.generated/daily-reporting-binding.json)을 남깁니다. "
                "첫 수집은 기준선이라 메일이 없습니다. 이미지는 Amazon RDS 전역 CA 번들을 고정 SHA-256으로 대조해 포함하므로 "
                "빌드 때 truststore.pki.rds.amazonaws.com 에 접속할 수 있어야 합니다. "
                "제거(cleanup)는 상태 PVC·S3·KMS·토픽을 지우지 않고 남기며, 상태 PVC가 있으면 정리를 멈춥니다."},
    {"id": "multi-account", "name": "멀티 어카운트", "kind": "config",
     "summary": "Hub 계정 한 곳에서 여러 계정의 DB를 읽기 전용 역할로 봅니다.",
     "how": "현재 계정의 자동 발견 설치 후 '대상 계정용 CF 템플릿 받기'로 받은 파일을 대상 계정의 CloudFormation에 업로드합니다. "
            "현재 설치의 계정·실행 역할이 기본값으로 채워집니다. RoleName은 기본 DBMonitoringTargetRole을 사용합니다.",
     "default": "수동 적용",
     "caution": "대상 역할의 ExternalId는 기본 db-monitoring-<대상 계정 ID>입니다. "
                "다른 값을 사용하는 역할은 accounts 항목의 external_id에 같은 값을 설정합니다. "
                "DB 네트워크 연결과 대상 계정의 조회 권한도 준비해야 합니다."},
    {"id": "ai-agent", "name": "AI 에이전트", "kind": "job",
     "summary": "알림을 받아 CloudWatch·AMP·DB 직접 조회로 원인을 찾고 조치를 제안합니다(기본은 보고만).",
     "how": "미리 준비한 AgentCore Runtime ARN을 입력하면 알림 처리 Lambda를 연결합니다. Runtime 자체는 이 버튼으로 생성하지 않습니다.",
     "default": "별도 배포",
     "fields": [{"id": "harness_id", "type": "text"}, {"id": "operation_mode", "type": "select",
                                                       "options": ["report_only", "auto_execute"]}],
     "actions": [{"id": "deploy", "label": "배포"}, {"id": "cleanup", "label": "제거", "danger": True}],
     "caution": "사전 조건: 같은 계정·리전의 READY 상태 AgentCore Runtime과 aiops-lambda-role IAM 역할. "
                "설치 후 실제 진단 요청으로 응답을 확인하세요. "
                "통합 콘솔의 시나리오별 AI 장애 대응은 저장소 루트 ai-agent의 별도 워크플로를 사용합니다. "
                "통합 콘솔의 'AI 스택 배포'가 만든 harness 관리형 Runtime은 직접 호출을 거부하므로 연결할 수 없습니다(배포 전 확인에서 거부). "
                "에이전트의 Prometheus 근거는 AMP API로 읽으므로 'EKS 안에서' 백엔드에서는 CloudWatch·DB 직접 조회만 씁니다."},
    {"id": "app-signals", "name": "Application Signals (앱 계측)", "kind": "job",
     "summary": "고객 앱 클러스터에 CloudWatch Observability add-on을 설치해, 등록한 앱의 골든 지표·트레이스를 DB 지표와 잇습니다.",
     "how": "클러스터를 골라 설치한 뒤 '앱 등록'에서 워크로드에 언어를 지정합니다.", "default": "선택",
     "fields": [{"id": "clusters", "type": "clusters"}],
     "actions": [{"id": "deploy", "label": "설치"}, {"id": "dry-run", "label": "설치 계획(dry-run)"},
                 {"id": "cleanup", "label": "제거", "danger": True}]},
]
BY_ID = {a["id"]: a for a in CATALOG}


HARNESS_MANAGED = ("이 Runtime은 AgentCore harness가 관리하는 Runtime이라 직접 호출할 수 없습니다. "
                   "통합 콘솔의 'AI 스택 배포'가 만든 Runtime은 이 애드온에 연결할 수 없으며, "
                   "그 환경의 AI 장애 대응은 통합 콘솔 메뉴에서 이미 동작합니다.")


def rolling_out(deployment):
    """Deployment 가 아직 새 Pod 를 올리는 중인가 (방금 만들었거나 방금 바꿨다).

    준비된 복제본이 모자란 까닭이 "시작하는 중" 인지 "실패" 인지는 Progressing 조건이 말해 준다: 올리는 동안에는
    True 이고 이유가 NewReplicaSetAvailable 이 아니다. 기한을 넘기면 False (ProgressDeadlineExceeded) 가 된다.
    """
    for condition in (deployment.get("status") or {}).get("conditions") or []:
        if condition.get("type") == "Progressing":
            return condition.get("status") == "True" and condition.get("reason") != "NewReplicaSetAvailable"
    return False


def harness_managed(control, runtime_arn):
    """True when a harness owns this Runtime (InvokeAgentRuntime is rejected for those).

    Returns None when it cannot be determined (older SDK, no permission)."""
    try:
        for page in control.get_paginator("list_harnesses").paginate():
            for item in page.get("harnesses", []):
                harness = control.get_harness(harnessId=item["harnessId"]).get("harness", {})
                environment = (harness.get("environment") or {}).get("agentCoreRuntimeEnvironment") or {}
                if environment.get("agentRuntimeArn") == runtime_arn:
                    return True
        return False
    except (AttributeError, KeyError, TypeError, *ERRORS):
        return None


def _gen(repo, name):
    try:
        with open(os.path.join(repo, ".generated", name), encoding="utf-8") as f:
            return f.read().strip() or None
    except OSError:
        return None


def status(session, repo, config, kube=None, data_dir=None, jobs=None, app_cluster=None):
    """애드온별 상태 {id: {state: on|off|unknown|n/a, detail}}."""
    out = {}
    mon = (config or {}).get("monitoring") or {}
    dbs = (config or {}).get("databases") or {}
    grades = sorted({d.get("grade") for v in dbs.values() for d in (v or []) if isinstance(d, dict) and d.get("grade")})
    out["custom-metrics"] = {"state": "configured",
                             "detail": f"기본 {mon.get('default_grade', 'gold')}" + (f", DB별 {', '.join(grades)}" if grades else "")}
    net = (config or {}).get("network") or {}
    sgs, peer = net.get("db_security_group_ids") or [], net.get("create_vpc_peering")
    out["network"] = {"state": "configured",
                      "detail": f"보안 그룹 {len(sgs)}개" + (", VPC 피어링" if peer else "")}
    ad = mon.get("auto_discovery") or {}
    out["auto-discovery"] = {"state": "configured",
                             "detail": ("켜기 선택" if ad.get("enabled") else "끄기 선택") + " · 다시 배포하면 적용됩니다"}
    dr = mon.get("daily_reporting") or {}
    binding = _read_json(Path(repo) / ".generated" / "daily-reporting-binding.json")
    out["daily-reporting"] = {"state": "configured",
                              "detail": ("켜기 선택" if dr.get("enabled") else "끄기 선택") + " · 다시 배포하면 적용됩니다"
                                        + (" · 중앙 콘솔 바인딩 " + ("켜짐" if binding.get("enabled") else "꺼짐") if binding else "")}
    unavailable = configgen.daily_reporting_unavailable(Path(repo).parent / "ai-agent")
    if unavailable:
        out["daily-reporting"]["unavailable"] = unavailable
    accts = ad.get("accounts") or []
    out["multi-account"] = {"state": "configured", "detail": f"설정된 계정 {len(accts)}개 · 별도 연결 검증 필요"}
    eks_name = ((config or {}).get("eks") or {}).get("cluster_name")
    region = (config or {}).get("aws_region") or session.region_name
    # 중앙 동기화: deploy.sh가 설치하는 CronJob
    if kube and eks_name and (_gen(repo, "amp-workspace-id") or _gen(repo, "grafana-eks")):
        try:
            kube.run(eks_name, ["-n", "db-monitoring", "get", "cronjob", "custom-metrics-propagate", "-o", "name"], timeout=20)
            out["central-sync"] = {"state": "on", "detail": "CronJob custom-metrics-propagate"}
        except Exception as e:  # noqa: BLE001 — 상태 확인 실패는 화면에 이유로만 보인다
            out["central-sync"] = {"state": "unknown", "detail": str(e)[:160]}
    else:
        out["central-sync"] = {"state": "off", "detail": "기본 배포 전"}
    # AI 에이전트: Lambda aiops-invoke-harness
    function_exists = False
    try:
        client_config = Config(connect_timeout=3, read_timeout=6, retries={"total_max_attempts": 2})
        function_response = session.client("lambda", region_name=region, config=client_config).get_function(
            FunctionName="aiops-invoke-harness")
        function = function_response["Configuration"]
        try:
            expected_owner = token_for(owner_value(str((config or {}).get("aws_account_id", "")),
                                                   region, (config or {}).get("project_name", "")))
        except ValueError:
            expected_owner = None
        function_exists = bool(expected_owner and function_response.get("Tags", {}).get(OWNER_TAG) == expected_owner)
        arn = function.get("Environment", {}).get("Variables", {}).get("HARNESS_ID", "")
        if expected_owner is None:
            out["ai-agent"] = {
                "state": "unknown",
                "detail": "기본 설치의 계정·프로젝트 설정을 완료하면 AI 애드온 소유권을 확인합니다."}
        elif function_response.get("TagsError"):
            function_exists = False
            out["ai-agent"] = {
                "state": "unknown",
                "detail": "Lambda 소유권 태그 조회 실패. lambda:ListTags 권한을 확인하세요."}
        elif not function_exists:
            out["ai-agent"] = {
                "state": "off", "external": True,
                "detail": "계정에 다른 소유권의 AI 에이전트가 있습니다. 이 설치의 애드온으로 표시하거나 변경·삭제하지 않습니다."}
        elif not arn or ":runtime/" not in arn:
            out["ai-agent"] = {"state": "degraded", "detail": "Lambda의 AgentCore Runtime 연결 설정이 없습니다."}
        else:
            runtime = session.client("bedrock-agentcore-control", region_name=region, config=client_config).get_agent_runtime(
                agentRuntimeId=arn.rsplit("/", 1)[1])
            control = session.client("bedrock-agentcore-control", region_name=region, config=client_config)
            ready = function.get("State") == "Active" and function.get("LastUpdateStatus") == "Successful" and runtime["status"] == "READY"
            if harness_managed(control, arn):
                out["ai-agent"] = {"state": "degraded", "detail": HARNESS_MANAGED}
            else:
                out["ai-agent"] = {"state": "on" if ready else "degraded",
                                   "detail": f"Lambda {function.get('State')} · Runtime {runtime['status']} · 실제 진단 응답은 별도 확인"}
    except ClientError as e:
        nf = e.response.get("Error", {}).get("Code") == "ResourceNotFoundException"
        out["ai-agent"] = {
            "state": ("degraded" if function_exists else "off") if nf else "unknown",
            "detail": ("연결된 AgentCore Runtime이 없습니다." if function_exists else "설치되지 않았습니다.") if nf else str(e)[:160],
        }
    except BotoCoreError as e:
        out["ai-agent"] = {"state": "unknown", "detail": str(e)[:160]}
    out["ai-agent"]["installed"] = True if function_exists else (
        None if out["ai-agent"]["state"] == "unknown" else False)
    # Application Signals: 이 플랫폼 표시 파일이 있는 클러스터
    marks = os.path.join(repo, ".generated", "app-signals")
    clusters = ([app_cluster] if app_cluster else
                sorted({f.rsplit(".", 1)[0] for f in os.listdir(marks)}) if os.path.isdir(marks) else [])
    states, healthy = [], True
    absent = False
    for c in clusters:
        try:
            a = session.client("eks", region_name=region).describe_addon(
                clusterName=c, addonName="amazon-cloudwatch-observability")["addon"]
            states.append(f"{c}: {a['status']} {a.get('addonVersion', '')}")
            healthy = healthy and a["status"] == "ACTIVE"
        except ERRORS as e:
            healthy = False
            absent = isinstance(e, ClientError) and e.response.get("Error", {}).get("Code") == "ResourceNotFoundException"
            states.append(f"{c}: 아직 설치하지 않았습니다." if absent else f"{c}: {str(e)[:80]}")
    out["app-signals"] = {"state": ("on" if healthy else "off" if absent and app_cluster else "unknown") if clusters else "off", "detail": "; ".join(states) or "설치한 클러스터 없음",
                          "clusters": clusters}
    if data_dir:
        applied = _read_json(Path(data_dir) / "applied-config.json")
        previous = applied.get("config") or {}
        scoped = all(previous.get(key) == config.get(key)
                     for key in ("aws_account_id", "aws_region", "project_name")) and bool(previous)
        fields = {
            "custom-metrics": lambda c: [(c.get("monitoring") or {}).get("default_grade"), c.get("databases")],
            "network": lambda c: c.get("network"),
            "auto-discovery": lambda c: (c.get("monitoring") or {}).get("auto_discovery"),
            "daily-reporting": lambda c: (c.get("monitoring") or {}).get("daily_reporting"),
        }
        for name, select in fields.items():
            matching = scoped and select(previous) == select(config)
            out[name].update(state="configured",
                             detail=out[name]["detail"] + (" · 적용 기록 있음" if matching else " · 적용 확인 필요"),
                             applied_at=applied.get("verified_at") if matching else None)
        if scoped and kube and eks_name:
            try:
                resources = json.loads(kube.run(eks_name, ["-n", "db-monitoring", "get",
                    "deployments,cronjobs,jobs", "-o", "json", "--request-timeout=6s"], timeout=10))["items"]
                reporter = next((r for r in resources if r["kind"] == "Deployment" and r["metadata"]["name"] == DAILY_REPORTING
                                 and (r["metadata"].get("labels") or {}).get("app") == DAILY_REPORTING), None)
                deployments = [r for r in resources if r["kind"] == "Deployment" and r is not reporter]
                cron = next((r for r in resources if r["kind"] == "CronJob"
                             and r["metadata"]["name"] == "db-discovery"), None)
                if out["custom-metrics"]["applied_at"]:
                    short = [r for r in deployments
                             if r.get("status", {}).get("readyReplicas", 0) < r.get("spec", {}).get("replicas", 1)]
                    unhealthy = [r["metadata"]["name"] for r in short]
                    # 방금 만들거나 바꾼 수집기는 준비될 때까지 몇 분 걸린다: 그동안은 "문제 있음" 이 아니라 "진행 중" 이다
                    starting = bool(short) and all(rolling_out(r) for r in short)
                    out["custom-metrics"].update(
                        state="missing" if not deployments else "pending" if starting else "degraded" if unhealthy else "on",
                        detail="설치된 수집기가 없습니다." if not deployments else
                               "수집기가 시작하는 중: " + ", ".join(unhealthy) if starting else
                               "준비되지 않은 수집기: " + ", ".join(unhealthy) if unhealthy else "등급 설정 적용 완료 · 수집기 준비 확인")
                if out["network"]["applied_at"]:
                    out["network"].update(state="verified", detail="배포 시 DB 연결 검증 통과 · 현재 수집 상태는 설치 현황에서 확인")
                desired = ad.get("enabled", False)
                if desired:
                    if not cron:
                        out["auto-discovery"].update(state="missing", detail="자동 발견 CronJob이 없습니다. 설정을 적용하세요.")
                    else:
                        suspended = cron["spec"].get("suspend", False)
                        actual_image = cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["image"]
                        ready = not suspended and actual_image == ad.get("image") and out["auto-discovery"]["applied_at"]
                        last_success = cron.get("status", {}).get("lastSuccessfulTime")
                        out["auto-discovery"].update(state="on" if ready and last_success else "waiting" if ready else "configured",
                            detail=f"CronJob {'일시 중지' if suspended else '활성'} · 최근 성공: {last_success or '아직 없음'}")
                        runs = [r for r in resources if r["kind"] == "Job" and
                                any(o.get("uid") == cron["metadata"].get("uid")
                                    and o.get("kind") == "CronJob" for o in r["metadata"].get("ownerReferences", []))]
                        latest = max(runs, key=lambda r: r["metadata"].get("creationTimestamp", ""), default=None)
                        if ready and latest:
                            conditions = latest.get("status", {}).get("conditions", [])
                            failed = next((c for c in conditions if c.get("status") == "True" and
                                           c.get("type") in {"Failed", "FailureTarget"}), None)
                            completed = any(c.get("status") == "True" and c.get("type") == "Complete" for c in conditions)
                            if failed:
                                out["auto-discovery"].update(state="degraded",
                                    detail=f"최근 실행 실패: {latest['metadata']['name']} · {failed.get('reason', '')}. 지금 발견 실행에서 로그를 확인하세요.")
                            elif completed:
                                out["auto-discovery"].update(state="on",
                                    detail=f"최근 실행 완료: {latest['metadata']['name']} · 수집기는 설치 현황에서 확인")
                            else:
                                out["auto-discovery"].update(state="waiting",
                                    detail=f"자동 발견 실행 중: {latest['metadata']['name']}")
                        waiting = discovery_waiting(kube, eks_name)
                        if waiting:
                            out["auto-discovery"]["waiting"] = waiting
                            if waiting["databases"]:
                                out["auto-discovery"]["detail"] += f" · 자격증명 비밀이 없어 건너뛴 DB {len(waiting['databases'])}개"
                elif not cron or cron["spec"].get("suspend", False):
                    out["auto-discovery"].update(state="off", detail="자동 발견 꺼짐")
                out["daily-reporting"].update(daily_reporting_state(reporter, dr, out["daily-reporting"]["applied_at"]))
            except Exception as error:
                for name in ("custom-metrics", "auto-discovery", "daily-reporting"):
                    out[name].update(state="unknown", detail=redact(str(error))[:250])
        if not accts:
            out["multi-account"].update(state="off", detail="추가 계정 미등록 · 기본 설치는 현재 계정만 사용")
        elif _read_json(Path(data_dir) / "verified-accounts.json").get("accounts") == accts:
            out["multi-account"].update(state="verified", detail=f"{len(accts)}개 계정의 역할·리소스 조회 검증 완료 · DB 연결은 별도 확인")
        if accts and not any(a.get("account_id") != config.get("aws_account_id") for a in accts):
            out["multi-account"].update(state="off", detail="현재 계정만 등록 · 교차 계정 대상 없음")
        for name, state in out.items():
            for job in jobs or []:
                meta, argv = job.get("meta") or {}, job.get("argv") or []
                if name == "app-signals" and app_cluster and not (
                        app_cluster in meta.get("clusters", []) or app_cluster in argv):
                    continue
                legacy = (name == "central-sync" and "scripts/central-sync.sh" in argv) or (
                    name == "app-signals" and "app-signals/deploy-app-signals.sh" in argv)
                # base-config: 마법사 5단계의 '변경 적용' (애드온 화면의 '저장된 설정 적용'과 같은 작업)
                applies_config = ((meta.get("addon") in fields or meta.get("addon") == "base-config")
                                  and meta.get("action") == "apply")
                match = meta.get("addon") == name or legacy or (
                    name in fields and (job.get("kind") == "deploy" or applies_config)
                    and meta.get("project") == config.get("project_name"))
                if name == "ai-agent" and meta.get("project") != config.get("project_name"):
                    continue
                if match:
                    state["last_job"] = {key: job.get(key) for key in ("id", "title", "status", "started", "ended", "step", "result")}
                    if name == "ai-agent" and job.get("status") in {"failed", "cancelled"}:
                        result = job.get("result") or {}
                        preflight = result.get("changes_started") is False or result.get("stage") in {
                            "기본 설치 상태 확인", "AI 에이전트 사전 조건 확인"}
                        owns_ai = _gen(repo, "console-ai-owner") == (
                            f"{config.get('aws_account_id')}|{region}|{config.get('project_name')}")
                        if not preflight and state["state"] != "unknown" and (function_exists or owns_ai):
                            state.update(state="degraded",
                                detail="마지막 설치·정리 작업이 완료되지 않았습니다. 남은 리소스와 작업 로그를 확인하세요.")
                        elif preflight:
                            state["detail"] += " 최근 설치 시도는 사전 조건 확인에서 중단되었습니다. 작업 로그를 확인하세요."
                    break
    return out


def daily_reporting_state(deployment, desired, applied_at):
    """일일 보고 수집기 Deployment(app=ai-daily-reporting) 와 저장된 설정을 비교한 카드 상태."""
    if not desired.get("enabled"):
        replicas = (deployment or {}).get("spec", {}).get("replicas", 1)
        if deployment and replicas:
            return {"state": "configured", "detail": "끄기 선택이지만 수집기가 아직 실행 중입니다. 설정을 적용하세요."}
        return {"state": "off", "detail": "일일 보고 수집기 꺼짐" + (" · 상태 PVC·S3·KMS·토픽 보존" if deployment else "")}
    if not deployment:
        return {"state": "missing", "detail": "일일 보고 수집기 Deployment가 없습니다. 설정을 적용하세요."}
    spec, status = deployment.get("spec") or {}, deployment.get("status") or {}
    replicas = spec.get("replicas", 1)
    image = ((spec.get("template") or {}).get("spec") or {}).get("containers", [{}])[0].get("image")
    if not replicas:
        return {"state": "degraded", "detail": "복제본 0개: 배포 단계가 실패해 멈춰 두었거나 수동으로 멈춘 상태입니다. 작업 로그를 확인하세요."}
    if status.get("readyReplicas", 0) < replicas:
        if rolling_out(deployment):
            return {"state": "pending", "detail": "일일 보고 수집기가 시작하는 중입니다."}
        return {"state": "degraded", "detail": "일일 보고 수집기가 준비되지 않았습니다. Pod 로그와 이벤트를 확인하세요."}
    if image != desired.get("image") or not applied_at:
        return {"state": "configured", "detail": "실행 중인 이미지가 저장된 설정과 다릅니다. 설정을 적용하세요."}
    return {"state": "on", "detail": "수집기 실행 중 · 보고 대상·수신자는 중앙 콘솔 일일 보고 화면에서 정합니다"}


def discovery_waiting(kube, cluster):
    """자동 발견이 자격증명 비밀이 없어 건너뛴 DB (discovery.sh 가 ConfigMap db-discovery-status 에 적는다).

    → {"checked_at": 시각, "databases": [{"engine", "identifier", "account", "region"}]} 또는 None (기록이 없거나 읽지 못함).
    """
    try:
        raw = kube.run(cluster, ["-n", "db-monitoring", "get", "configmap", "db-discovery-status", "--ignore-not-found",
                                 "-o", "json", "--request-timeout=6s"], timeout=10)
        data = (json.loads(raw).get("data") or {}) if raw.strip() else None
    except Exception:       # 카드의 부가 정보다: 못 읽어도 카드 상태는 그대로 둔다
        return None
    if data is None:
        return None
    databases = []
    for line in (data.get("waiting") or "").splitlines():
        parts = (line.split("\t") + ["", "", "", ""])[:4]
        if parts[1]:
            databases.append({"engine": parts[0], "identifier": parts[1], "account": parts[2], "region": parts[3]})
    return {"checked_at": data.get("checked_at") or "", "databases": databases}


def _read_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
