"""
AI DBOps 로컬 콘솔 (BFF). 읽기 + 인시던트 시작 + 승인 + 후속 질문(읽기 전용 분석). 에이전트 로직은 Step Functions 쪽에 있다.
화면: web/ (React + Cloudscape, Vite 빌드 결과 web/dist 를 그대로 제공. 외부 CDN 없음)

보안 (FR-CON-01, 1014 콘솔 골격 이식)
  - 127.0.0.1 에만 바인딩. 외부 노출·퍼블릭 배포 없음
  - 모든 /api 요청은 시작 시 만든 1회용 토큰(X-Console-Token) 필요. Host/Origin 검사로 DNS rebinding·CSRF 차단
  - CSP default-src 'self' (외부 CDN·폰트·스크립트 없음, FR-CON-02), 요청 본문 크기 제한, 토큰은 로그에 남기지 않음
  - AWS 호출은 실행한 사람의 로컬 자격증명으로 한다
  - 승인은 승인 Lambda 호출로만 한다. task token 은 브라우저로 보내지 않는다

실행: AWS_PROFILE=<profile> AWS_REGION=us-east-1 ./run.sh [--port 8790]
  애플리케이션 (Application Signals) 화면 /api/appsignals/* : DBOPS_EKS_CLUSTER=<클러스터 이름> 을 주면 조회가 켜진다.
    웹 모드는 웹 설정(SSM)의 eks_cluster_name 을 쓴다. 이 화면은 AI 스택이 없어도 동작한다 (조사 시작만 AI 스택 필요).
    조사 대상 서비스 목록은 ai-agent/workflow/app_services.json 이다 (배포본의 기본값은 빈 목록: 조회만 된다)

웹 모드 (--web, ai-agent/web/console-web.yaml 의 EC2 에서만 실행)
  - CloudFront(WAF) → VPC origin → 프라이빗 EC2. 보안 그룹이 CloudFront 출발지만 받는다
  - 1회용 토큰 대신 Cognito 로그인 세션(HttpOnly 쿠키, web_auth.py). 로그인 전에는 화면 파일도 주지 않는다
  - Host 는 CloudFront 도메인만, Origin 은 같은 출처만 받는다
  - AWS 호출은 EC2 인스턴스 역할로 한다 (AWS_PROFILE 없음). 인시던트 시작·질문 기록에는 로그인 사용자를 남긴다
  - 승인: 서버는 승인 그룹 사용자인지 먼저 보고, 사용자 ID 토큰을 승인 Lambda 로 넘긴다. Lambda 가 토큰을 다시 검증한다
  WEB_CONFIG_PARAM=<SSM 파라미터 이름> python server.py --web --bind 0.0.0.0
"""

import argparse
import base64
import html
import json
import os
import queue
import re
import secrets
import time
import threading
from datetime import datetime, timezone
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import boto3

import agent_api
import tool_view
import web_auth
import module_gateway
from boto3.dynamodb.conditions import Attr, Key
from botocore.auth import SigV4QueryAuth
from botocore.awsrequest import AWSRequest

ENV_NAME = os.environ.get("ENV_NAME", "dbops-agent")
INFRA_PREFIX = os.environ.get("INFRA_PREFIX", "integrated-db-monitoring")
REGION = os.environ.get("AWS_REGION", "us-east-1")
DIAG_FUNCTION = os.environ.get("DBOPS_DIAG_FUNCTION", f"{ENV_NAME}-diag")
SESSION = boto3.Session(profile_name=os.environ.get("AWS_PROFILE"), region_name=REGION)

# Cloudscape 화면 빌드 결과 (cd web && npm run build)
STATIC_DIR = Path(__file__).resolve().parent / "web" / "dist"
TOKEN = secrets.token_urlsafe(24)
MAX_BODY = 16 * 1024
MAX_SYMPTOM = 2000
INC_RE = re.compile(r"^INC-\d{8}T\d{6}Z-[0-9a-f]{8}$")
USE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")     # hook 이 원본 저장 키로 쓰는 toolUseId 형식
STEP_RE = re.compile(r"^S[1-9]$")
CHECK_RE = re.compile(r"^HC-[A-Z0-9-]{2,40}$")
# 인시던트 상세 스트림 (SSE): 서버가 Journal 을 주기적으로 읽어 바뀐 경우에만 보낸다
STREAM_INTERVAL = 2       # 초
STREAM_PING = 15          # 변화가 없을 때 연결 유지용 주석 줄 간격(초)
STREAM_MAX = 30 * 60      # 한 연결의 최대 시간(초). 끊기면 브라우저가 다시 연결한다
# 브라우저로 보내지 않는 Journal 필드
HIDDEN_FIELDS = {"task_token", "ttl"}

STATIC_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".woff2": "font/woff2",
                ".woff": "font/woff", ".png": "image/png", ".ico": "image/x-icon"}
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    # font-src data: — Cloudscape CSS 가 글꼴을 data: URI 로 내장한다 (외부 출처는 여전히 불허)
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self' data:; "
                               "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
}


def _scan_all(table, **kwargs) -> list[dict]:
    """scan 은 한 번에 1MB 까지만 읽고 FilterExpression 은 그 뒤에 적용된다.
    Journal 이 1MB 를 넘으면 첫 페이지만으로는 찾는 항목이 빠지므로 끝까지 넘긴다."""
    items = []
    while True:
        resp = table.scan(**kwargs)
        items += resp["Items"]
        if "LastEvaluatedKey" not in resp:
            return items
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def _plain(obj):
    if isinstance(obj, Decimal):
        return int(obj) if obj == obj.to_integral_value() else float(obj)
    if isinstance(obj, dict):
        return {k: _plain(v) for k, v in obj.items() if k not in HIDDEN_FIELDS}
    if isinstance(obj, list):
        return [_plain(v) for v in obj]
    return obj


# 엔진별로 내보내는 DB 로그 종류 (CloudWatch Logs 로그 그룹 이름의 마지막 부분)
LOG_TYPES = {"postgresql": ["postgresql"], "mysql": ["error", "slowquery"], "sqlserver": ["error"]}
LINK_BEFORE_S = 3600      # 조사 시작 1시간 전부터 (장애 시작 시각이 조사보다 앞서므로)
LINK_AFTER_S = 600        # 조사 종료 10분 뒤까지


def _iso_epoch(s: str | None) -> float | None:
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _jsurl(s: str) -> str:
    """CloudWatch 지표 콘솔 URL 의 문자열 인코딩: 영숫자와 - _ . 외에는 *XX (16진)."""
    return "".join(c if c.isalnum() or c in "-_." else f"*{ord(c):02x}" for c in s)


def console_links(meta: dict, region: str, now: float | None = None) -> dict:
    """조사 대상 DB 를 AWS 콘솔에서 직접 확인하는 링크 (같은 시간대). DBA 가 에이전트 근거를 늘 보던 화면에서 대조하는 용도.
    링크만 만들고 AWS 를 호출하지 않는다. 콘솔 권한은 클릭한 사람의 AWS 로그인 권한을 따른다."""
    t = meta.get("target") or {}
    start = _iso_epoch(meta.get("started_at"))
    if start is None:
        return {"links": []}
    end = (_iso_epoch(meta.get("finished_at")) or now or time.time()) + LINK_AFTER_S
    start -= LINK_BEFORE_S
    iso = lambda e: datetime.fromtimestamp(e, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    host = f"https://{region}.console.aws.amazon.com"
    links = []
    writer = t.get("writer_instance")
    engine = t.get("engine")
    if writer:
        # RDS 콘솔의 모니터링 탭 (Performance Insights · Database Insights). 시간대는 URL 로 넘길 수 없어 화면에서 고른다
        links.append({"id": "rds", "label": f"RDS 모니터링 · {writer}", "time_in_url": False,
                      "href": f"{host}/rds/home?region={region}#database:id={writer};is-cluster=false;tab=monitoring"})
        metrics = "".join(f"~(~'AWS*2fRDS~'{m}~'DBInstanceIdentifier~'{_jsurl(writer)})"
                          for m in ("CPUUtilization", "DBLoad", "DatabaseConnections"))
        graph = (f"~(metrics~({metrics})~view~'timeSeries~stacked~false~region~'{region}~period~60"
                 f"~start~'{_jsurl(iso(start))}~end~'{_jsurl(iso(end))})")
        links.append({"id": "metrics", "label": "CloudWatch 지표 · CPU, DBLoad, 연결 수", "time_in_url": True,
                      "href": f"{host}/cloudwatch/home?region={region}#metricsV2?graph={graph}"})
        scope = f"cluster/{t['cluster_id']}" if t.get("cluster_id") else f"instance/{t.get('instance_id') or writer}"
        for lt in LOG_TYPES.get(engine, []):
            group = f"/aws/rds/{scope}/{lt}".replace("/", "$252F")
            links.append({"id": f"log-{lt}", "label": f"DB 로그 · {lt}", "time_in_url": True,
                          "href": f"{host}/cloudwatch/home?region={region}#logsV2:log-groups/log-group/{group}"
                                  f"/log-events$3Fstart$3D{int(start * 1000)}$26end$3D{int(end * 1000)}"})
    elif t.get("replication_group_id"):
        links.append({"id": "elasticache", "label": f"ElastiCache · {t['replication_group_id']}", "time_in_url": False,
                      "href": f"{host}/elasticache/home?region={region}#/valkey/{t['replication_group_id']}"})
    if meta.get("execution_arn"):
        links.append({"id": "sfn", "label": "Step Functions 실행 기록", "time_in_url": False,
                      "href": f"{host}/states/home?region={region}#/v2/executions/details/{meta['execution_arn']}"})
    return {"window": {"start": iso(start), "end": iso(end)}, "links": links}


APP_SERVICES_STATE = None      # 통합 콘솔: <AI 스택 배포의 상태 디렉터리>/app_services.json (main() 이 채운다)


def app_services_path() -> Path:
    """조사 대상 애플리케이션 서비스 목록 파일.

    통합 콘솔의 AI 스택 배포가 "서비스 조사" 를 켠 채로 끝나면 그 서비스 목록을 상태 디렉터리에 적는다 (aideploy/store.py).
    그 파일이 있으면 그것을 읽는다: 릴리스 폴더는 업데이트 때 바뀌지만 상태 디렉터리는 남는다. 없으면 워크플로
    빌드(workflow/build.py)와 같은 릴리스 폴더의 파일이다 (배포본의 기본값은 빈 목록).
    """
    state = APP_SERVICES_STATE
    if state is not None and Path(state).is_file():
        return Path(state)
    return Path(__file__).resolve().parents[1] / "workflow" / "app_services.json"


def _language(body: dict) -> dict:
    """요청의 language (조사 결과·답을 쓰는 언어, 화면 언어). ko·en 일 때만 넘긴다: 없으면 워크플로가 배포 기본값을 쓴다."""
    value = body.get("language")
    return {"language": value} if value in agent_api.LANGUAGES else {}


class Backend:
    """시작 시 1회 조회하는 리소스 식별자와 AWS 클라이언트."""

    def __init__(self):
        cfn = SESSION.client("cloudformation")
        ex = {}
        for page in cfn.get_paginator("list_exports").paginate():
            ex.update({e["Name"]: e["Value"] for e in page["Exports"]})
        try:
            self.state_machine = ex[f"{ENV_NAME}-StateMachineArn"]
            self.journal = SESSION.resource("dynamodb").Table(ex[f"{ENV_NAME}-JournalTable"])
            self.approvals = SESSION.resource("dynamodb").Table(ex[f"{ENV_NAME}-ApprovalTable"])
            self.approval_fn = ex[f"{ENV_NAME}-ApprovalFunctionName"]
            self.bucket = ex[f"{ENV_NAME}-ArtifactsBucket"]
        except KeyError as e:
            raise SystemExit(f"에이전트 스택 Export 가 없습니다: {e} (region={REGION})")
        self.session_read_fn = ex.get(f"{ENV_NAME}-SessionReadFunctionName")
        self.amp_label_mode = ex.get(f"{ENV_NAME}-AmpLabelMode", "cluster_endpoint")
        self.redis_job = ex.get(f"{ENV_NAME}-RedisJob", "redis")
        self.sfn = SESSION.client("stepfunctions")
        self.s3 = SESSION.client("s3")
        self.lam = SESSION.client("lambda")
        self.rds = SESSION.client("rds")
        self.ec = SESSION.client("elasticache")
        # 기반 스택이 켠 엔진: 그 엔진의 읽기 전용 계정 시크릿 Export 가 있다. 꺼 둔 엔진의 DB 는 에이전트 계정이 없어
        # 접두사가 같아도 대상이 아니다. 세 Export 가 하나도 없으면(엔진과 무관한 구성) 엔진을 가리지 않는다.
        keys = {"postgresql": "Pg", "mysql": "Mysql", "sqlserver": "SqlServer"}
        self.engines = {engine for engine, key in keys.items() if f"{ENV_NAME}-{key}ReadonlySecretArn" in ex} or set(keys)
        self.me = SESSION.client("sts").get_caller_identity()
        # 배포된 진단 스택이 클러스터가 아닌 RDS for MySQL / PostgreSQL 인스턴스를 대상으로 아는가: 그 스택의 템플릿에
        # TargetSource 파라미터가 있으면 그렇다 (그 전의 릴리스로 배포한 스택은 Aurora 클러스터만 안다 → 화면도 그대로 둔다)
        try:
            gateway = cfn.describe_stacks(StackName=f"{ENV_NAME}-gateway")["Stacks"][0]
            self.plain_rds = any(p.get("ParameterKey") == "TargetSource" for p in gateway.get("Parameters") or [])
        except Exception:
            self.plain_rds = False
        self._listed = None      # (읽은 시각, 대상 목록 파일에서 온 대상 | None) — _listed_targets
        self._prefix_targets = self._targets() if self._listed_targets() is None else []
        self._checks = None      # Health Check 정의 (도구 결과 상태 표시에 임계를 빌려 씀). 처음 쓸 때 읽는다
        self.agent = agent_api.AgentApi(SESSION, REGION, ex, ENV_NAME, INFRA_PREFIX, self.bucket)

    TARGET_LIST_KEY = "config/targets.json"      # AI 스택 버킷 안의 조사 대상 목록 (aideploy/targets.py 가 올린다)
    TARGET_LIST_TTL = 30

    @property
    def targets(self) -> list[dict]:
        """조사 대상. 대상 목록 파일이 있으면 (모니터링하는 DB 를 조사하는 배포) 그 목록이고, 30초마다 다시 읽는다:
        모니터링 대상이 바뀌면 콘솔을 다시 연결하지 않아도 따라간다. 없으면 연결할 때 접두사로 찾은 대상이다 (예전 동작)."""
        if "_fixed_targets" in self.__dict__:          # 밖에서 정해 준 목록 (테스트, 다른 모듈이 만든 백엔드)
            return self._fixed_targets
        listed = self._listed_targets()
        return listed if listed is not None else self.__dict__.get("_prefix_targets", [])

    @targets.setter
    def targets(self, value: list[dict]) -> None:
        self._fixed_targets = value

    def _listed_targets(self) -> list[dict] | None:
        now = time.time()
        self._listed = self.__dict__.get("_listed")
        if self._listed is not None and 0 <= now - self._listed[0] < self.TARGET_LIST_TTL:
            return self._listed[1]
        if not self.__dict__.get("bucket") or self.__dict__.get("s3") is None:
            return None
        kinds = {"aurora_cluster": "cluster", "rds_instance": "instance", "replication_group": "replication_group"}
        try:
            doc = json.loads(self.s3.get_object(Bucket=self.bucket, Key=self.TARGET_LIST_KEY)["Body"].read().decode("utf-8"))
            out = []
            for target_id, entry in sorted((doc.get("targets") or {}).items()):
                if not isinstance(entry, dict) or entry.get("kind") not in kinds \
                        or entry.get("engine") not in ("postgresql", "mysql", "sqlserver", "valkey"):
                    continue
                out.append({"target_id": target_id, "engine": entry["engine"], "kind": kinds[entry["kind"]],
                            "name": entry.get("name") or target_id, "metric_label": entry.get("metric_label") or target_id,
                            "role": entry.get("role"), "direct_sql": bool(entry.get("monitoring")),
                            "notes": [str(note)[:300] for note in entry.get("warnings") or []][:8], "listed": True})
        except Exception as error:
            code = getattr(error, "response", {}).get("Error", {}).get("Code", "") if hasattr(error, "response") else ""
            if code in ("NoSuchKey", "404"):
                out = None                                   # 파일이 없다: 접두사로 찾는 배포다
            elif self._listed is not None:
                out = self._listed[1]                        # 잠깐 읽지 못했다: 마지막으로 읽은 목록을 쓴다
            else:
                out = None
        self._listed = (now, out)
        return out

    def _targets(self) -> list[dict]:
        out = []
        for c in self.rds.describe_db_clusters()["DBClusters"]:
            engine = {"aurora-postgresql": "postgresql", "aurora-mysql": "mysql"}.get(c["Engine"])
            if c["DBClusterIdentifier"].startswith(INFRA_PREFIX) and engine and engine in self.engines:
                out.append({"target_id": c["DBClusterIdentifier"], "engine": engine, "kind": "cluster"})
        for d in self.rds.describe_db_instances()["DBInstances"]:
            if d["DBInstanceIdentifier"].startswith(INFRA_PREFIX) and d["Engine"].startswith("sqlserver") \
                    and "sqlserver" in self.engines:
                out.append({"target_id": d["DBInstanceIdentifier"], "engine": "sqlserver", "kind": "instance"})
            # 클러스터가 아닌 RDS for MySQL / PostgreSQL 인스턴스도 대상이다 (배포된 스택이 그것을 알 때만)
            plain = None if d.get("DBClusterIdentifier") else {"mysql": "mysql", "postgres": "postgresql"}.get(d["Engine"])
            if d["DBInstanceIdentifier"].startswith(INFRA_PREFIX) and plain and plain in self.engines \
                    and self.__dict__.get("plain_rds"):
                out.append({"target_id": d["DBInstanceIdentifier"], "engine": plain, "kind": "instance"})
        for rg in self.ec.describe_replication_groups()["ReplicationGroups"]:
            if rg["ReplicationGroupId"].startswith(INFRA_PREFIX):
                out.append({"target_id": rg["ReplicationGroupId"], "engine": "valkey", "kind": "replication_group"})
        return out

    def health_ctx(self, target_id: str) -> tuple[str, dict]:
        """Health Check 치환 값 (workflow intake.py 와 같은 규칙). writer·노드는 지금 시점으로 다시 읽는다."""
        t = next((x for x in self.targets if x["target_id"] == target_id), None)
        if not t:
            raise ValueError("관리 대상이 아닙니다")
        ctx = {"engine": t["engine"], "C": target_id, "W": "", "DBI": "", "CACHE": "none",
               "C_PREFIX": target_id.removesuffix("-cluster"),
               "L": f"job={json.dumps(getattr(self, 'redis_job', 'redis'))}"}
        if t["kind"] == "cluster":
            c = self.rds.describe_db_clusters(DBClusterIdentifier=target_id)["DBClusters"][0]
            members = c["DBClusterMembers"]
            ctx["W"] = next((m["DBInstanceIdentifier"] for m in members if m["IsClusterWriter"]), "")
            if ctx["W"] and all("IsClusterWriter" in member for member in members):
                ctx["reader_count"] = sum(not member["IsClusterWriter"] for member in members)
            # exporter 라벨은 배포 때 고정된 이름 (실제 writer 와 다를 수 있음, 클러스터 endpoint 로 접속)
            label = (t["metric_label"] if t.get("metric_label")      # 대상 목록이 수집기의 이름을 그대로 준다
                     else ctx["W"] if getattr(self, "amp_label_mode", "cluster_endpoint") == "per_instance"
                     else agent_api.wizard_label(target_id) if getattr(self, "amp_label_mode", "cluster_endpoint") == "target_id"
                     else f'{ctx["C_PREFIX"]}-writer')
            ctx["L"] = f"db_instance={json.dumps(label)}"
        elif t["kind"] == "instance":
            d = self.rds.describe_db_instances(DBInstanceIdentifier=target_id)["DBInstances"][0]
            label = (t["metric_label"] if t.get("metric_label")
                     else agent_api.wizard_label(target_id) if getattr(self, "amp_label_mode", "cluster_endpoint") == "target_id"
                     else target_id)
            ctx.update(W=target_id, DBI=d.get("DbiResourceId", ""), L=f'db_instance="{label}"')
        else:
            rg = self.ec.describe_replication_groups(ReplicationGroupId=target_id)["ReplicationGroups"][0]
            ctx["CACHE"] = "|".join(rg.get("MemberClusters", [])) or "none"
            if t.get("metric_label"):                              # 등록 이름 또는 노드 ID (intake.metric_scope 와 같다)
                names = [t["metric_label"], *rg.get("MemberClusters", [])]
                ctx["L"] += f",db_instance=~{json.dumps('|'.join(re.escape(name) for name in names))}"
            elif getattr(self, "amp_label_mode", "cluster_endpoint") == "per_instance" and rg.get("MemberClusters"):
                ctx["L"] += f",db_instance=~{json.dumps('|'.join(re.escape(node) for node in rg['MemberClusters']))}"
            if not t.get("metric_label") and getattr(self, "amp_label_mode", "cluster_endpoint") == "target_id":   # 등록 이름 또는 노드 ID (intake.metric_scope)
                names = [agent_api.wizard_label(target_id), *rg.get("MemberClusters", [])]
                ctx["L"] += f",db_instance=~{json.dumps('|'.join(re.escape(name) for name in names))}"
        return t["engine"], ctx

    # ── 조회 ──
    def fleet(self) -> list[dict]:
        """대상 카드: 현재 역할, 수집 상태 경고(PI·로그 내보내기), 최근 인시던트."""
        instances = {d["DBInstanceIdentifier"]: d for d in self.rds.describe_db_instances()["DBInstances"]}
        clusters = {c["DBClusterIdentifier"]: c for c in self.rds.describe_db_clusters()["DBClusters"]}
        latest = {}
        for inc in self.incidents(limit=200):
            latest.setdefault(inc["target_id"], inc)
        cards = []
        for t in self.targets:
            card = dict(t)
            warnings = []
            if t["kind"] == "cluster":
                c = clusters.get(t["target_id"], {})
                members = c.get("DBClusterMembers", [])
                card["writer"] = next((m["DBInstanceIdentifier"] for m in members if m["IsClusterWriter"]), None)
                card["readers"] = [m["DBInstanceIdentifier"] for m in members if not m["IsClusterWriter"]]
                card["status"] = c.get("Status")
                if not c.get("EnabledCloudwatchLogsExports"):
                    warnings.append("로그 내보내기 꺼짐")
                if card["writer"] and not instances.get(card["writer"], {}).get("PerformanceInsightsEnabled"):
                    warnings.append("Performance Insights 꺼짐")
            elif t["kind"] == "instance":
                d = instances.get(t["target_id"], {})
                card["status"] = d.get("DBInstanceStatus")
                if not d.get("EnabledCloudwatchLogsExports"):
                    warnings.append("로그 내보내기 꺼짐")
                if not d.get("PerformanceInsightsEnabled"):
                    warnings.append("Performance Insights 꺼짐")
            card["warnings"] = warnings
            card["latest"] = latest.get(t["target_id"])
            cards.append(card)
        return cards

    def incidents(self, limit: int = 50) -> list[dict]:
        items, kwargs = [], {"FilterExpression": Attr("sk").eq("META")}
        while True:
            resp = self.journal.scan(**kwargs)
            items += resp["Items"]
            if "LastEvaluatedKey" not in resp:
                break
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        items.sort(key=lambda i: i.get("started_at", ""), reverse=True)
        out = []
        for i in items[:limit]:
            t = i.get("target", {})
            out.append(_plain({"incident_id": i["pk"], "target_id": t.get("target_id"), "engine": t.get("engine"),
                               "status": i.get("status"), "started_at": i.get("started_at"),
                               "finished_at": i.get("finished_at"), "root_cause": i.get("root_cause_hypothesis"),
                               "symptom": (i.get("signal") or {}).get("symptom", "")[:160],
                               "tokens": (i.get("usage") or {}).get("TotalTokens")}))
        return out

    def incident(self, incident_id: str) -> dict:
        items, cursor = [], None
        while True:
            args = {"KeyConditionExpression": Key("pk").eq(incident_id)}
            if cursor:
                args["ExclusiveStartKey"] = cursor
            page = self.journal.query(**args)
            items.extend(page.get("Items", []))
            cursor = page.get("LastEvaluatedKey")
            if not cursor:
                break
        if not items:
            return {}
        by = {}
        steps, signals, progress, usage = [], [], [], []
        for it in items:
            sk = it["sk"]
            if sk.startswith("STEP#"):
                steps.append(_plain(it))
            elif sk.startswith("SIGNAL#"):
                signals.append(_plain(it))
            elif sk.startswith("PROGRESS#"):      # Harness lifecycle hook 이 남긴 도구 호출 기록 (FR-INV-11)
                # 새 형식: PROGRESS#<toolUseId> + started_at / 이전 형식: PROGRESS#<시각>#<id>
                at = it.get("started_at") or sk.split("#")[1]
                progress.append(_plain({**it, "at": at}))
            elif sk.startswith("USAGE#"):
                usage.append(_plain(it))
            elif sk.startswith("TOOLCOUNT#"):
                continue
            else:
                by[sk] = _plain(it)
        progress.sort(key=lambda p: p.get("at", ""))
        out = {"incident_id": incident_id, **{k.lower(): v for k, v in by.items()}, "steps": steps, "signals": signals,
               "progress": progress, "usage_by_phase": usage, "chats": self.agent.chats(incident_id),
               "steering": self.agent.steering(incident_id),
               "console_links": console_links(by.get("META") or {}, REGION)}
        report_ref = (by.get("META") or {}).get("report_ref")
        if report_ref:
            bucket, key = report_ref.removeprefix("s3://").split("/", 1)
            out["report_md"] = self.s3.get_object(Bucket=bucket, Key=key)["Body"].read().decode("utf-8")
        plan = by.get("PLAN") or {}
        records = []
        for st in plan.get("executable_steps", []):
            rec = self.approvals.get_item(Key={"request_id": st["approval_id"]}).get("Item")
            if rec:
                records.append(_plain({k: rec.get(k) for k in ("request_id", "status", "action_name", "instance",
                                                               "approver", "decided_at", "consumed_at", "step_id")}))
        out["approval_records"] = records
        return out

    def tool_result(self, incident_id: str, use_id: str) -> dict | None:
        """도구 호출 하나의 결과 요약 + 원본. 원본(S3)이 없는 이전 조사는 Journal 의 미리보기(1,500자)로 대신한다."""
        prog = self.journal.get_item(Key={"pk": incident_id, "sk": f"PROGRESS#{use_id}"}).get("Item")
        if not prog:
            return None
        meta = self.journal.get_item(Key={"pk": incident_id, "sk": "META"}).get("Item") or {}
        engine = (meta.get("target") or {}).get("engine")
        if self._checks is None:
            self._checks = {c["id"]: c for cs in agent_api._load_checks().values() for c in cs}
        rec, source = None, "preview"
        if prog.get("result_ref"):
            try:
                rec = json.loads(self.s3.get_object(Bucket=self.bucket, Key=f"journal/{incident_id}/tool/{use_id}.json")["Body"].read())
                source = "full"
            except Exception:
                rec = None
        result = rec["result"] if rec else prog.get("result_preview", "")
        # 도구 입력은 hook 의 before_tool_call 에만 들어오므로 원본 파일보다 Journal 의 입력(600자)을 우선한다
        tool_input = prog.get("input") or (rec or {}).get("input")
        view = tool_view.summarize(result, engine, self._checks, tool_input)
        return _plain({"tool": str(prog.get("tool", "")).removeprefix("diag___"), "phase": prog.get("phase"),
                       "input": tool_input, "source": source,
                       "bytes": rec.get("bytes") if rec else prog.get("result_chars"),
                       "stored_truncated": bool(rec and rec.get("truncated")),
                       "started_at": prog.get("started_at"), "ended_at": prog.get("ended_at"), **view})

    # ── 변경 (시작, 승인) ──
    def start(self, target_id: str, symptom: str, requested_by: str, incident_time: str = "", language: str = "") -> dict:
        if target_id not in {t["target_id"] for t in self.targets}:
            raise ValueError("관리 대상이 아닙니다")
        name = f"{target_id[-40:]}-{datetime.now():%H%M%S}-{secrets.token_hex(3)}"
        payload = {"target_id": target_id, "symptom": symptom, "source": "console", "requested_by": requested_by}
        if incident_time:
            payload["incident_time"] = incident_time   # Intake 가 형식·범위를 검사한다 (window.py)
        if language in agent_api.LANGUAGES:
            payload["language"] = language             # 조사 결과를 쓰는 언어 (화면 언어). 없으면 배포 기본값
        ex = self.sfn.start_execution(stateMachineArn=self.state_machine, name=name,
                                      input=json.dumps(payload, ensure_ascii=False))
        return {"execution_arn": ex["executionArn"], **self._wait_incident(ex["executionArn"])}

    def start_app(self, service: str, symptom: str, requested_by: str, incident_time: str = "", language: str = "") -> dict:
        """애플리케이션 서비스 조사 시작 (대상 svc-<service>). 서비스 목록(app_services_path())은 부를 때 읽는다.
        실행 ARN 은 돌려주지 않는다."""
        path = getattr(self, "app_services_path", None) or app_services_path()
        try:
            listed = json.loads(Path(path).read_text(encoding="utf-8"))
            names = {s["name"] for s in listed["services"]}
            prefix = str(listed.get("target_prefix") or "svc-")
        except (OSError, ValueError, KeyError, TypeError):
            raise ValueError("app_services_missing") from None
        if service not in names:
            raise ValueError("관리 대상이 아닙니다")
        target_id = prefix + service
        name = f"{target_id[-40:]}-{datetime.now():%H%M%S}-{secrets.token_hex(3)}"
        payload = {"target_id": target_id, "symptom": symptom, "source": "console", "requested_by": requested_by}
        if incident_time:
            payload["incident_time"] = incident_time   # Intake 가 형식·범위를 검사한다 (window.py)
        if language in agent_api.LANGUAGES:
            payload["language"] = language
        ex = self.sfn.start_execution(stateMachineArn=self.state_machine, name=name,
                                      input=json.dumps(payload, ensure_ascii=False))
        return {"target_id": target_id, **self._wait_incident(ex["executionArn"])}

    def _wait_incident(self, execution_arn: str, timeout: float = 20) -> dict:
        """Intake 가 만든 incident_id 를 찾는다 (화면이 바로 상세로 이동할 수 있게).
        병합(MERGED)이면 기존 인시던트, 거부(REJECTED)면 사유를 돌려준다."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            items = _scan_all(self.journal, FilterExpression=Attr("sk").eq("META") & Attr("execution_arn").eq(execution_arn),
                              ProjectionExpression="pk")
            if items:
                return {"incident_id": items[0]["pk"], "outcome": "STARTED"}
            d = self.sfn.describe_execution(executionArn=execution_arn)
            if d["status"] == "FAILED":
                return {"outcome": "REJECTED", "error": d.get("error", ""), "message": d.get("cause", "")[:500]}
            if d["status"] == "SUCCEEDED":    # Merged
                hist = self.sfn.get_execution_history(executionArn=execution_arn, reverseOrder=True, maxResults=20)
                for e in hist["events"]:
                    out = (e.get("taskSucceededEventDetails") or {}).get("output")
                    if out:
                        payload = (json.loads(out).get("Payload") or {})
                        if payload.get("incident_id"):
                            return {"incident_id": payload["incident_id"], "outcome": payload.get("outcome", "MERGED")}
                return {"outcome": "MERGED"}
            time.sleep(1)
        return {"outcome": "PENDING"}

    @staticmethod
    def _identity_proof() -> str:
        """승인자 증명: 이 콘솔의 자격 증명으로 서명한 리전 STS GetCallerIdentity URL (유효 60초).
        승인 Lambda 가 이 URL 을 STS 에 보내 실제 ARN 을 확인한다 (workflow/src/identity.py).
        boto3 generate_presigned_url('get_caller_identity') 는 현재 botocore(1.43)에서 서명이 맞지 않아
        SigV4 쿼리 서명을 직접 만든다."""
        creds = SESSION.get_credentials().get_frozen_credentials()
        req = AWSRequest(method="GET", url=f"https://sts.{REGION}.amazonaws.com/?Action=GetCallerIdentity&Version=2011-06-15")
        SigV4QueryAuth(creds, "sts", REGION, expires=60).add_auth(req)
        return req.url

    def step_session(self, incident_id: str, step_id: str) -> dict:
        """승인 대기 단계의 종료 대상 세션을 지금 다시 조회한다 (읽기 전용, 진단 Lambda 경유).

        MY_KILL_BLOCKING 만 지원. 대상 thread 가 지금도 다른 세션을 막는지, 무슨 쿼리를 실행 중인지 돌려준다.
        """
        facade = getattr(self, "session_read_fn", None)
        if facade:
            response = self.lam.invoke(
                FunctionName=facade,
                Payload=json.dumps({"incident_id": incident_id, "step_id": step_id}).encode())
            with response["Payload"] as body_stream:
                result = json.loads(body_stream.read() or b"{}")
            if response.get("FunctionError"):
                return {"status": "ERROR", "error": str(result.get("errorMessage") or "Session query failed")[:300]}
            return _plain(result)
        data = self.incident(incident_id)
        step = next((s for s in ((data.get("plan") or {}).get("executable_steps") or [])
                     if s.get("step_id") == step_id), None)
        if not step:
            return {"status": "NOT_FOUND"}
        action, params = step.get("action"), step.get("params") or {}
        if action != "MY_KILL_BLOCKING":
            return {"status": "UNSUPPORTED", "action": action}
        tgt = (data.get("meta") or {}).get("target") or {}
        db_id = tgt.get("cluster_id") or tgt.get("instance_id") or tgt.get("target_id")
        ctx = base64.b64encode(json.dumps({"custom": {"bedrockAgentCoreToolName": "diag___get_mysql_locking_details"}}).encode()).decode()
        resp = self.lam.invoke(FunctionName=DIAG_FUNCTION, ClientContext=ctx,
                               Payload=json.dumps({"db_identifier": db_id}).encode())
        body = json.loads(resp["Payload"].read() or b"{}")
        if resp.get("FunctionError") or body.get("error"):
            return {"status": "ERROR", "error": str(body.get("error") or body.get("errorMessage") or "")[:300]}
        tid = int(params.get("thread_id") or 0)
        rows = body.get("lock_waits") or []
        mine = [r for r in rows if str(r.get("blocking_thread_id")) == str(tid)]
        out = {"status": "OK", "thread_id": tid, "observed_at": body.get("observed_at"),
               "truncated": bool(body.get("truncated")), "is_blocking": bool(mine),
               # performance_schema 가 꺼진 DB 에서는 대기 쌍을 볼 수 없다: "막고 있지 않음" 이 아니라 "확인할 수 없음" 이다
               "blocking_known": body.get("performance_schema_enabled") is not False,
               "waiting_sessions": sorted({r.get("waiting_thread_id") for r in mine if r.get("waiting_thread_id") is not None}),
               "tables": sorted({f"{r.get('schema_name')}.{r.get('table_name')}" for r in mine})}
        if mine:
            r = mine[0]
            out["session"] = {k: r.get("blocking_" + k) for k in (
                "user", "host", "db", "command", "time_sec", "trx_state", "trx_started", "rows_locked",
                "rows_modified", "query", "info", "duration_sec")}
        return _plain(out)

    def approve(self, incident_id: str, decisions: dict, comment: str, id_token: str | None = None) -> dict:
        """id_token 이 있으면 웹 콘솔 사용자 승인 (Lambda 가 Cognito 토큰을 검증), 없으면 로컬 자격 증명 증명."""
        payload = {"incident_id": incident_id, "decisions": decisions, "comment": comment}
        if id_token:
            payload["identity_token"] = id_token
        else:
            payload["identity_proof"] = self._identity_proof()
        resp = self.lam.invoke(FunctionName=self.approval_fn, Payload=json.dumps(payload).encode())
        body = json.loads(resp["Payload"].read() or b"{}")
        if resp.get("FunctionError"):
            raise RuntimeError(body.get("errorMessage", "approval failed"))
        return body


BE: Backend | None = None
WEB = None   # --web 일 때 web_auth.WebAuth
MODULES = None
AGENT_ERROR = None
AIDEPLOY = None   # AI 스택 배포 화면 (aideploy/app.py 의 App). 통합 콘솔의 main() 에서만 채운다
HSTS = "max-age=31536000; includeSubDomains"
# Application Signals 화면. main() 에서만 채운다 (이 파일을 경로로 불러 쓰는 쪽에서는 None 그대로 → 경로가 없는 것과 같다)
APPSIG = None      # appsignals_api.AppSignalsApi (읽기 전용 조회)
APPROUTES = None   # appsignals_routes 모듈


def _load_sibling(name: str, relpath: str):
    """같은 폴더의 모듈을 파일 경로로 불러온다. 이름으로 import 하지 않는다."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parent / relpath)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Handler(BaseHTTPRequestHandler):
    server_version = "dbops-console"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 토큰이 노출되지 않도록 경로만
        print(f"[{datetime.now():%H:%M:%S}] {self.command} {urlparse(self.path).path} -> {args[1] if len(args) > 1 else ''}")

    sess = None   # 웹 모드: 이 요청의 로그인 세션 {"id_token", "claims", "exp"}

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0].lower()
        if WEB is not None:
            return host == WEB.public_host
        return host in ("127.0.0.1", "localhost")

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        if WEB is not None:
            return origin == WEB.origin
        o = urlparse(origin)
        return o.hostname in ("127.0.0.1", "localhost") and o.port == self.server.server_address[1]

    def _token_ok(self) -> bool:
        if WEB is not None:
            self.sess = WEB.session(web_auth.parse_cookies(self.headers.get("Cookie")).get(web_auth.SESSION_COOKIE))
            return self.sess is not None
        return secrets.compare_digest(self.headers.get("X-Console-Token") or "", TOKEN)

    def _who(self) -> str:
        """인시던트 시작·질문·방향 기록에 남길 사람. 웹 모드는 로그인 사용자, 로컬은 자격 증명 ARN."""
        if WEB is not None and self.sess:
            return WEB.who(self.sess["claims"])
        return BE.me["Arn"]

    def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8", extra: dict | None = None,
              cookies: list[str] | None = None):
        self.send_response(code)
        for k, v in SECURITY_HEADERS.items():
            self.send_header(k, v)
        if WEB is not None:
            self.send_header("Strict-Transport-Security", HSTS)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        for c in cookies or []:
            self.send_header("Set-Cookie", c)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8"))

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ValueError("body too large")
        if n == 0:
            return {}
        if "application/json" not in (self.headers.get("Content-Type") or ""):
            raise ValueError("Content-Type must be application/json")
        data = json.loads(self.rfile.read(n))
        if not isinstance(data, dict):
            raise ValueError("JSON object required")
        return data

    def _redirect(self, location: str, cookies: list[str] | None = None):
        self._send(302, b"", "text/plain; charset=utf-8", extra={"Location": location}, cookies=cookies)

    def _guard(self, api: bool) -> bool:
        # CloudFront 는 여러 사용자의 요청을 같은 연결로 보낸다. 이전 요청의 세션이 남지 않게 매번 비운다
        self.sess = None
        if not self._host_ok():
            self.close_connection = True
            self._json(403, {"error": "invalid host"})
            return False
        if api and not self._origin_ok():
            self.close_connection = True
            self._json(401, {"error": "unauthorized"})
            return False
        if api and not self._token_ok():
            self.close_connection = True
            # 웹 모드 화면은 이 응답을 받으면 /auth/login 으로 이동한다
            self._json(401, {"error": "login_required" if WEB is not None else "unauthorized"})
            return False
        return True

    def _module(self):
        if MODULES is None:
            return False
        claims = self.sess["claims"] if WEB is not None and self.sess else None
        sid = web_auth.parse_cookies(self.headers.get("Cookie")).get(web_auth.SESSION_COOKIE, "") if WEB else TOKEN
        return MODULES.handle(self, claims=claims, session_id=sid)

    def _config(self):
        state = BE.state_machine.split(":")[-1] if BE else None
        if WEB is not None:
            claims = self.sess["claims"]
            result = {"mode": "web", "region": REGION, "user": claims.get("email") or WEB.who(claims),
                      "can_approve": WEB.is_approver(claims), "state_machine": state}
        else:
            claims = None
            result = {"mode": "local", "region": REGION, "account": BE.me["Account"] if BE else None,
                      "caller": BE.me["Arn"] if BE else None, "can_approve": True, "state_machine": state}
        result["appsignals"] = {"configured": bool(APPSIG and APPSIG.cluster)}
        if MODULES is not None:
            pending = False
            if BE is None and AIDEPLOY is not None and not AIDEPLOY.link.skip_agent:
                record = AIDEPLOY.store.view_record()
                if record is None:
                    pending = True
                else:
                    account = AIDEPLOY._caller
                    belongs_here = (record.get("env_name") == AIDEPLOY.env and record.get("region") == AIDEPLOY.region
                                    and (not record.get("account_id") or account == record["account_id"]))
                    pending = belongs_here and (record.get("phase") == "removed"
                                                or record.get("phase") == "deploying" and bool(AIDEPLOY._running()))
            result["modules"] = {**MODULES.capabilities(claims),
                                 "agent": {"enabled": True, "ready": BE is not None,
                                           "deploymentPending": pending, "error": AGENT_ERROR}}
        return result

    def _page(self, code: int, title: str, text: str):
        """로그인 경로의 짧은 안내 화면 (스크립트 없음)."""
        body = (f"<!doctype html><meta charset=utf-8><title>{html.escape(title)}</title>"
                f"<p>{html.escape(text)}</p><p><a href=\"/auth/login\">다시 로그인</a></p>")
        self._send(code, body.encode("utf-8"), "text/html; charset=utf-8")

    def _auth_route(self, path: str):
        """웹 모드 로그인 경로 (/auth/*). 쿼리 값은 로그에 남기지 않는다 (log_message 는 경로만)."""
        cookies = web_auth.parse_cookies(self.headers.get("Cookie"))
        try:
            if path == "/auth/login":
                url, state = WEB.begin()
                return self._redirect(url, [web_auth.cookie(web_auth.LOGIN_COOKIE, state, web_auth.LOGIN_TTL)])
            if path == "/auth/callback":
                q = parse_qs(urlparse(self.path).query)
                if q.get("error"):
                    raise web_auth.AuthError("로그인이 취소되었거나 거부되었습니다")
                sid, claims = WEB.complete((q.get("code") or [""])[0], (q.get("state") or [""])[0],
                                           cookies.get(web_auth.LOGIN_COOKIE, ""))
                print(f"[{datetime.now():%H:%M:%S}] login {WEB.who(claims)}")
                return self._redirect("/#/home" if MODULES is not None else "/#/new", [web_auth.cookie(web_auth.SESSION_COOKIE, sid, claims["exp"] - time.time()),
                                                 web_auth.cookie(web_auth.LOGIN_COOKIE, "", 0)])
            if path == "/auth/logout":
                url = WEB.end(cookies.get(web_auth.SESSION_COOKIE))
                return self._redirect(url, [web_auth.cookie(web_auth.SESSION_COOKIE, "", 0)])
            if path == "/auth/signed-out":
                return self._page(200, "로그아웃", "로그아웃되었습니다.")
        except web_auth.AuthError as e:
            return self._page(400, "로그인 실패", str(e))
        return self._json(404, {"error": "not found"})

    def do_GET(self):
        path = urlparse(self.path).path
        if WEB is not None and path.startswith("/auth/"):
            if self._guard(api=False):
                self._auth_route(path)
            return
        if not path.startswith("/api/"):
            if self._guard(api=False):
                # 웹 모드: 로그인 전에는 화면 파일도 주지 않고 로그인으로 보낸다
                if WEB is not None and not self._token_ok():
                    return self._redirect("/auth/login")
                self._static(path)
            return
        if not self._guard(api=True):
            return
        try:
            if self._module():
                return
            if AIDEPLOY is not None and path.startswith("/api/ai-deploy/"):
                # BE 검사보다 앞: AI 스택이 아직 없을 때 쓰는 화면이다
                return AIDEPLOY.handle_get(self, path)
            if path == "/api/config":
                return self._json(200, self._config())
            if APPROUTES is not None and path.startswith("/api/appsignals/"):
                # BE 검사보다 앞: AI 스택이 없어도 Application Signals 화면은 동작한다
                return APPROUTES.handle_get(self, path, api=APPSIG, backend=BE, web=WEB,
                                            load_checks=agent_api._load_checks, judge=agent_api.judge)
            if BE is None:
                return self._json(503, {"error": AGENT_ERROR or "AI 에이전트가 아직 구성되지 않았습니다.",
                                        "code": "agent_unavailable"})
            if path == "/api/fleet":
                return self._json(200, BE.fleet())
            if path == "/api/incidents":
                return self._json(200, BE.incidents())
            m = re.fullmatch(r"/api/targets/([A-Za-z0-9-]{1,63})/health", path)
            if m:
                engine, ctx = BE.health_ctx(m.group(1))
                return self._json(200, _plain(BE.agent.live_health(m.group(1), engine, ctx)))
            m = re.fullmatch(r"/api/incidents/([^/]+)/metrics", path)
            if m and INC_RE.match(m.group(1)):
                check = (parse_qs(urlparse(self.path).query).get("check") or [""])[0]
                if not CHECK_RE.match(check):
                    return self._json(400, {"error": "check 형식 오류"})
                data = BE.incident(m.group(1))
                return self._json(200, BE.agent.metric_series(data, check)) if data else self._json(404, {"error": "not found"})
            m = re.fullmatch(r"/api/incidents/([^/]+)/tool/([^/]+)", path)
            if m and INC_RE.match(m.group(1)) and USE_ID_RE.match(m.group(2)):
                data = BE.tool_result(m.group(1), m.group(2))
                return self._json(200, data) if data else self._json(404, {"error": "not found"})
            m = re.fullmatch(r"/api/incidents/([^/]+)/steps/(S[1-9])/session", path)
            if m and INC_RE.match(m.group(1)):
                return self._json(200, BE.step_session(m.group(1), m.group(2)))
            m = re.fullmatch(r"/api/incidents/([^/]+)/stream", path)
            if m and INC_RE.match(m.group(1)):
                return self._stream_incident(m.group(1))
            m = re.fullmatch(r"/api/incidents/([^/]+)", path)
            if m and INC_RE.match(m.group(1)):
                data = BE.incident(m.group(1))
                return self._json(200, data) if data else self._json(404, {"error": "not found"})
            return self._json(404, {"error": "not found"})
        except Exception as e:
            return self._json(500, {"error": str(e)[:300]})

    def _sse_headers(self):
        self.send_response(200)
        for k, v in SECURITY_HEADERS.items():
            self.send_header(k, v)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def _sse(self, events):
        """Keep the transport alive while the model is waiting for a tool or first token."""
        self._sse_headers()
        pending = queue.Queue(maxsize=32)
        stopped = threading.Event()
        complete = object()
        iterator = iter(events)

        def enqueue(item):
            while not stopped.is_set():
                try:
                    pending.put(item, timeout=0.5)
                    return True
                except queue.Full:
                    pass
            return False

        def produce():
            try:
                for item in iterator:
                    if not enqueue(item):
                        break
            except Exception as exc:
                enqueue(("error", {"error": str(exc)[:300]}))
            finally:
                close = getattr(iterator, "close", None)
                if close:
                    try:
                        close()
                    except Exception:
                        pass
                enqueue(complete)

        threading.Thread(target=produce, name="console-sse-producer", daemon=True).start()
        started = time.monotonic()
        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while not stopped.is_set():
                if time.monotonic() - started >= STREAM_MAX:
                    self.wfile.write(b'event: error\ndata: {"error":"Stream time limit exceeded"}\n\n')
                    self.wfile.flush()
                    return
                try:
                    item = pending.get(timeout=STREAM_PING)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                if item is complete:
                    return
                name, data = item
                self.wfile.write(f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n".encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return
        finally:
            stopped.set()

    def _stream_incident(self, incident_id: str):
        """text/event-stream. 내용이 바뀔 때만 'incident' 이벤트, 인시던트가 끝나면 'end' 후 종료.
        토큰은 헤더로 검사한다 (EventSource 대신 fetch 스트림을 써서 URL 에 토큰을 넣지 않음)."""
        self._sse_headers()
        last, last_write, started = None, time.time(), time.time()
        try:
            while time.time() - started < STREAM_MAX:
                try:
                    data = BE.incident(incident_id)
                except Exception as e:  # 조회 실패는 알리고 끊는다 (브라우저가 폴링으로 전환)
                    self.wfile.write(f"event: error\ndata: {json.dumps({'error': str(e)[:300]})}\n\n".encode())
                    return
                payload = json.dumps(data, ensure_ascii=False, default=str)
                if payload != last:
                    self.wfile.write(f"event: incident\ndata: {payload}\n\n".encode("utf-8"))
                    last, last_write = payload, time.time()
                elif time.time() - last_write > STREAM_PING:
                    self.wfile.write(b": ping\n\n")
                    last_write = time.time()
                self.wfile.flush()
                if not data or (data.get("meta") or {}).get("finished_at"):
                    self.wfile.write(b"event: end\ndata: {}\n\n")
                    self.wfile.flush()
                    return
                time.sleep(STREAM_INTERVAL)
        except (BrokenPipeError, ConnectionResetError):
            return  # 브라우저가 화면을 떠남

    def do_POST(self):
        if not self._guard(api=True):
            return
        path = urlparse(self.path).path
        try:
            if AIDEPLOY is not None and path.startswith("/api/ai-deploy/"):
                return AIDEPLOY.handle_post(self, path)
            if self._module():
                return
            if APPROUTES is not None and path.startswith("/api/appsignals/"):
                return APPROUTES.handle_post(self, path, api=APPSIG, backend=BE, web=WEB,
                                             load_checks=agent_api._load_checks, judge=agent_api.judge)
            if BE is None:
                self.close_connection = True
                return self._json(503, {"error": AGENT_ERROR or "AI 에이전트가 아직 구성되지 않았습니다.",
                                        "code": "agent_unavailable"})
            body = self._body()
            if path == "/api/triage":
                return self._json(200, agent_api.triage(str(body.get("text", ""))[:MAX_SYMPTOM], BE.targets))
            m = re.fullmatch(r"/api/incidents/([^/]+)/steer", path)
            if m and INC_RE.match(m.group(1)):
                text = str(body.get("text", "")).strip()
                if not text or len(text) > 1000:
                    raise ValueError("steering 은 1~1000자")
                return self._json(200, BE.agent.add_steer(m.group(1), text, self._who()))
            m = re.fullmatch(r"/api/incidents/([^/]+)/ask", path)
            if m and INC_RE.match(m.group(1)):
                question = str(body.get("question", "")).strip()
                if not question or len(question) > agent_api.MAX_QUESTION:
                    raise ValueError(f"질문은 1~{agent_api.MAX_QUESTION}자")
                data = BE.incident(m.group(1))
                if not data:
                    return self._json(404, {"error": "not found"})
                return self._sse(BE.agent.ask(data, question, self._who(), **_language(body)))
            if path == "/api/incidents":
                symptom = str(body.get("symptom", "")).strip()[:MAX_SYMPTOM]
                when = str(body.get("incident_time") or "").strip()[:40]
                return self._json(202, BE.start(str(body.get("target_id", "")), symptom, self._who(),
                                                incident_time=when, **_language(body)))
            m = re.fullmatch(r"/api/incidents/([^/]+)/approval", path)
            if m and INC_RE.match(m.group(1)):
                raw = body.get("decisions") or {}
                if not isinstance(raw, dict) or len(raw) > 9:
                    raise ValueError("decisions 형식 오류")
                decisions = {}
                for k, v in raw.items():
                    if not STEP_RE.match(str(k)) or v not in ("approve", "reject"):
                        raise ValueError("decisions 형식 오류")
                    decisions[k] = v
                comment = str(body.get("comment", ""))[:1000]
                if WEB is not None:
                    if not WEB.is_approver(self.sess["claims"]):
                        return self._json(403, {"error": f"승인 권한이 없습니다 ({WEB.approver_group} 그룹 아님)"})
                    return self._json(200, BE.approve(m.group(1), decisions, comment, self.sess["id_token"]))
                return self._json(200, BE.approve(m.group(1), decisions, comment))
            return self._json(404, {"error": "not found"})
        except (ValueError, json.JSONDecodeError) as e:
            return self._json(400, {"error": str(e)[:300]})
        except Exception as e:
            return self._json(500, {"error": str(e)[:300]})

    def _static(self, path: str):
        if not STATIC_DIR.exists():
            return self._json(503, {"error": "화면이 빌드되지 않았습니다: cd console/web && npm ci && npm run build"})
        if path in ("", "/"):
            path = "/index.html"
        target = (STATIC_DIR / path.lstrip("/")).resolve()
        if STATIC_DIR not in target.parents or not target.is_file() or target.suffix not in STATIC_TYPES:
            return self._json(404, {"error": "not found"})
        return self._send(200, target.read_bytes(), STATIC_TYPES[target.suffix])


def main():
    global BE, MODULES, AGENT_ERROR
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=int(os.environ.get("CONSOLE_PORT", "8790")))
    ap.add_argument("--open", action="store_true", help="시작 후 기본 브라우저로 콘솔 열기")
    ap.add_argument("--web", action="store_true", help="웹 모드 (CloudFront 뒤 EC2 전용, Cognito 로그인)")
    ap.add_argument("--bind", default="127.0.0.1", help="바인딩 주소 (웹 모드에서만 127.0.0.1 이외 허용)")
    ap.add_argument("--modules-config", type=Path, help="통합 콘솔의 고정 loopback 서비스 설정")
    ap.add_argument("--skip-agent", action="store_true", help="통합 콘솔에서 AI AWS 연결을 시작하지 않음")
    args = ap.parse_args()
    global WEB
    if args.web:
        if os.environ.get("AWS_PROFILE"):
            raise SystemExit("웹 모드는 인스턴스 역할로만 실행합니다 (AWS_PROFILE 을 비우세요)")
        param = os.environ.get("WEB_CONFIG_PARAM")
        if not param:
            raise SystemExit("WEB_CONFIG_PARAM(SSM 파라미터 이름)을 설정하세요")
        web_cfg = web_auth.load_config(SESSION.client("ssm"), param)
        WEB = web_auth.WebAuth(web_cfg, REGION)
    elif args.bind != "127.0.0.1":
        raise SystemExit("로컬 콘솔은 127.0.0.1 에만 바인딩합니다")
    if args.modules_config:
        MODULES = module_gateway.Modules.load(args.modules_config)
    if args.skip_agent and MODULES is None:
        raise SystemExit("--skip-agent requires --modules-config")
    # Application Signals 화면: 여기서는 AWS 를 부르지 않고 파일도 열지 않는다 (모듈 2개를 경로로 불러 두기만 한다).
    # 불러오기에 실패해도 콘솔의 나머지는 그대로 시작한다
    global APPSIG, APPROUTES, APP_SERVICES_STATE
    if args.modules_config:
        # aideploy/entry.py 가 정하는 상태 디렉터리와 같은 자리다. 여기서는 파일을 만들지도 열지도 않는다
        APP_SERVICES_STATE = Path(os.environ.get("DBOPS_AI_DEPLOY_STATE_DIR")
                                  or Path(args.modules_config).resolve().parent.parent / "ai-deploy") / "app_services.json"
    try:
        routes = _load_sibling("appsignals_routes", "appsignals_routes.py")
        api_mod = _load_sibling("appsignals_api", "appsignals_api.py")
        cluster = web_cfg.get("eks_cluster_name", "") if args.web else os.environ.get("DBOPS_EKS_CLUSTER", "")
        cluster = str(cluster or "")
        api = api_mod.AppSignalsApi(SESSION, REGION, cluster, str(web_cfg.get("account_id", "") or "") if args.web else "",
                                    app_services_path)
        APPSIG, APPROUTES = api, routes
    except Exception as error:
        APPSIG = APPROUTES = None
        print(f"Application Signals screen unavailable ({type(error).__name__}); the rest of the console starts as usual.",
              flush=True)
    if args.skip_agent:
        AGENT_ERROR = "AI 연결을 시작하지 않았습니다. 설치 후 --skip-agent 없이 다시 시작하세요."
    else:
        try:
            BE = Backend()
        except (Exception, SystemExit) as error:
            if MODULES is None:
                raise
            AGENT_ERROR = "AI 인프라 연결에 실패했습니다. 환경 이름·리전·IAM 권한과 워크플로 배포 상태를 확인하세요."
            print(f"AI backend unavailable ({type(error).__name__}); installer and central console remain available.", flush=True)
    # AI 스택 배포 화면 (aideploy/): 통합 콘솔에서만 켠다. 배포 기록이 없으면 여기서 AWS 를 부르지 않는다.
    # 불러오기에 실패해도 콘솔의 나머지는 그대로 시작한다
    global AIDEPLOY
    try:
        if MODULES is not None:
            AIDEPLOY = _load_sibling("aideploy_entry", "aideploy/entry.py").configure(
                state=globals(), web_config=web_cfg if args.web else None,
                modules_config=args.modules_config, skip_agent=args.skip_agent)
    except Exception as error:
        AIDEPLOY = None
        print(f"AI stack deployment screen unavailable ({type(error).__name__}); the rest of the console starts as usual.",
              flush=True)
    srv = ThreadingHTTPServer((args.bind, args.port), Handler)
    srv.daemon_threads = True
    if WEB is not None:
        print(f"AI DBOps 웹 콘솔: https://{WEB.public_host}/ (bind {args.bind}:{args.port}, region={REGION})")
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        return
    page = "&page=home" if MODULES is not None else ""
    entry_url = f"http://127.0.0.1:{args.port}/#token={TOKEN}" + page
    print(f"AI DBOps 콘솔: {entry_url}")
    print(f"  region={REGION} agent={'ready' if BE else 'unavailable'}  (Ctrl+C 로 종료)")
    if args.open:
        import webbrowser
        webbrowser.open(entry_url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
