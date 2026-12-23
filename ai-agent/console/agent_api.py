"""
콘솔 BFF 의 분석 기능: 자연어 대상 추정(triage), Health Check 지표 시계열(AMP), 후속 질문(Harness).

모두 콘솔을 실행한 사람의 로컬 자격 증명으로 호출한다.
  - triage  : LLM 없이 키워드로 대상 DB 를 추정한다. 사람이 확인한 뒤 조사를 시작한다
  - metrics : 브라우저가 PromQL 을 보내지 않는다. Journal 에 기록된 Health Check 쿼리만 query_range 로 다시 조회한다
  - ask     : Harness 를 후속 질문 역할(prompts/ask.md)로 호출한다. 도구는 읽기 전용 Gateway(@dbops)만 허용하고,
              인시던트 종류에 맞는 타깃의 도구만 준다 (DB: diag___*, 애플리케이션 서비스: appsignals___* + prompts/application/ask.md).
              세션 ID 는 "<incident_id>-ask-<hex6>" 라 hook 이 도구 예산(10회)과 진행 기록을 적용한다.
              질문과 답은 S3 journal/<incident_id>/chat/ 에 남긴다 (Journal 테이블에는 쓰지 않음)
  - steer   : 조사 중 사람이 주는 방향(자연어). S3 journal/<incident_id>/steer/ 에 남기면 워크플로가
              가설 생성·병렬 검증·판정 입력에 넣는다 (아직 시작하지 않은 단계부터 반영)
  - live_health: 대상 DB 의 Health Check 항목(workflow/src/checks.py 와 같은 식)을 지금 시점에 AMP 로 조회한다.
                 조사의 헬스 체크와 판정 규칙이 같으므로 화면의 ABNORMAL 이 조사에서도 ABNORMAL 이다.
                 PI·로그 같은 도구 점검은 조회하지 않는다 (조사 때만)
"""

import importlib.util
import json
import math
import os
import re
import secrets
import ssl
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import (HTTPDefaultErrorHandler, HTTPErrorProcessor, HTTPRedirectHandler, HTTPSHandler,
                            OpenerDirector, ProxyHandler, Request, UnknownHandler)

from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.config import Config

try:  # python.org 배포판 macOS Python 은 시스템 CA 를 쓰지 않으므로 botocore 와 같은 certifi 번들을 쓴다
    import certifi
    _SSL = ssl.create_default_context(cafile=certifi.where())
except ImportError:
    _SSL = ssl.create_default_context()


def _open_https(request, *, timeout, context=None):
    """https 주소만 연다 (urlopen 과 같은 프록시 · 리디렉트 · HTTP 오류 처리, 같은 SSL 컨텍스트).

    file:// · ftp:// · data: 같은 다른 스킴은 처리기가 없어 열리지 않는다 (리디렉트로 넘어가도 마찬가지)."""
    url = request.full_url if isinstance(request, Request) else request
    scheme = urlsplit(url).scheme.lower()
    if scheme != "https":
        raise URLError(f"only https URLs are allowed (scheme={scheme or '-'})")
    opener = OpenerDirector()
    for handler in (ProxyHandler(), UnknownHandler(), HTTPDefaultErrorHandler(), HTTPRedirectHandler(),
                    HTTPErrorProcessor(), HTTPSHandler(context=context)):
        opener.add_handler(handler)
    return opener.open(request, timeout=timeout)


ASK_PROMPT = Path(__file__).resolve().parents[1] / "harness-project" / "prompts" / "ask.md"
# 애플리케이션(서비스) 인시던트의 후속 질문 프롬프트. 경로만 정해 두고 질문이 올 때 읽는다 (중앙 콘솔 번들에는 이 파일이 없다)
APP_ASK_PROMPT = Path(__file__).resolve().parents[1] / "harness-project" / "prompts" / "application" / "ask.md"
# 후속 질문이 쓸 수 있는 Gateway 도구. 인시던트 종류별로 그 타깃의 도구만 준다
#   DB 인시던트          : 진단 Lambda 타깃(diag)의 도구만. Application Signals 도구는 받지 않는다
#   애플리케이션 인시던트: Application Signals 타깃(appsignals)의 도구만. DB 진단 도구는 받지 않는다
ASK_DB_TOOLS = ["@dbops/diag___*"]
ASK_APP_TOOLS = ["@dbops/appsignals___*"]
ASK_BUDGET = 10
LIVE_MINUTES = 30          # 실시간 상태의 미니 그래프 범위(분)
LIVE_CACHE_S = 15          # 같은 대상을 여러 탭에서 열어도 AMP 조회는 15초에 한 번


def _load_checks():
    """워크플로의 Health Check 정의를 그대로 읽는다 (식·임계가 조사와 어긋나지 않게)."""
    path = Path(__file__).resolve().parents[1] / "workflow" / "src" / "checks.py"
    spec = importlib.util.spec_from_file_location("dbops_checks", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.CHECKS


def judge(check: dict, value: float, b1h: float | None) -> tuple[str, str]:
    """healthcheck._judge 와 같은 규칙: 절대 임계 또는 (직전 1시간 평균의 배수 이상 + 하한 이상)."""
    reasons = []
    if check.get("abnormal"):
        op, th = check["abnormal"]
        if (op == ">=" and value >= th) or (op == "<" and value < th):
            reasons.append(f"임계 {op} {th}")
    if check.get("ratio") and b1h is not None and b1h > 0:
        k, floor = check["ratio"]
        if value >= floor and value >= k * b1h:
            reasons.append(f"직전 1시간 평균 대비 {value / b1h:.1f}배")
    return ("ABNORMAL", ", ".join(reasons)) if reasons else ("OK", "")
MAX_QUESTION = 2000
#: 조사 결과와 후속 답을 쓰는 언어 (요청의 language). 워크플로의 common.LANGUAGES 와 같다
LANGUAGES = ("ko", "en")
CONTEXT_LIMIT = 24 * 1024

# 자연어 → 엔진 (소문자 비교). 대상 이름이 직접 들어 있으면 그것이 우선
ENGINE_WORDS = {
    "postgresql": ("postgres", "postgresql", "포스트그레", "pg ", "pg클러스터", "pg 클러스터", "aurora pg", "pg의", "pg가", "pg에"),
    "mysql": ("mysql", "마이에스큐엘", "마이sql"),
    "sqlserver": ("sql server", "sqlserver", "mssql", "sql 서버"),
    "valkey": ("valkey", "redis", "레디스", "elasticache", "캐시"),
}


def triage(text: str, targets: list[dict]) -> dict:
    """자연어 → 대상 후보. {target_id, engine, reason, candidates}. 못 찾으면 target_id=None."""
    low = f" {text.lower()} "
    for t in targets:
        short = t["target_id"].split("monitoring-")[-1]
        if t["target_id"].lower() in low or short.lower() in low:
            return {"target_id": t["target_id"], "engine": t["engine"], "reason": f"대상 이름 '{short}' 언급",
                    "candidates": targets}
    for engine, words in ENGINE_WORDS.items():
        hit = next((w.strip() for w in words if w in low), None)
        if hit:
            match = [t for t in targets if t["engine"] == engine]
            if len(match) == 1:
                return {"target_id": match[0]["target_id"], "engine": engine, "reason": f"'{hit}' 언급",
                        "candidates": targets}
    return {"target_id": None, "engine": None, "reason": "질문에서 대상을 찾지 못했습니다. 대상을 골라 주세요",
            "candidates": targets}


def wizard_label(identifier: str) -> str:
    """설치 마법사가 식별자에서 만드는 수집기 이름 = db_instance 라벨 (installer/console/lib/inventory.py suggest_name,
    workflow/src/intake.py wizard_label 과 같은 규칙). 라벨 방식 target_id 에서만 쓴다."""
    if not identifier:
        return ""
    s = re.sub(r"[^a-z0-9-]+", "-", identifier.lower()).strip("-")
    if len(s) > 40:
        s = s[:41].rsplit("-", 1)[0]
    return s.rstrip("-") or "db"


def console_workspace(workspaces: list, infra_prefix: str, deployed: str = "", cluster: str = "") -> str | None:
    """콘솔이 지표를 읽는 AMP 워크스페이스 ID.

    AI 스택이 이미 워크스페이스에 연결되어 있으면(deployed: <ENV>-gateway 의 AmpWorkspaceId) 그것을 쓴다 — 진단 도구와
    콘솔이 같은 지표를 본다. 아직 없으면 배포 화면의 aideploy.model.forced_amp_workspace 와 같은 규칙이다: 지표 미러
    (태그 MetricsMirrorOf, ACTIVE) 가운데 이 콘솔의 마법사가 배포한 EKS(cluster)의 것, 아니면 미러가 하나일 때 그것,
    여럿이면 고르지 않는다. 미러가 없으면 별칭이 접두사로 시작하는 첫 워크스페이스.
    """
    if deployed and any(w.get("workspaceId") == deployed for w in workspaces):
        return deployed
    mirrors = [w for w in workspaces if (w.get("tags") or {}).get("MetricsMirrorOf")
               and (w.get("status") or {}).get("statusCode") == "ACTIVE" and w.get("workspaceId")]
    if mirrors:
        own = [w for w in mirrors if cluster and w["tags"]["MetricsMirrorOf"] == cluster]
        if len(own) == 1:
            return own[0]["workspaceId"]
        return mirrors[0]["workspaceId"] if len(mirrors) == 1 else None
    named = [w for w in workspaces if (w.get("alias") or "").startswith(infra_prefix)]
    return named[0]["workspaceId"] if named else None


def _own_cluster() -> str:
    """이 호스트의 설치 마법사가 배포한 EKS 이름 (aideploy.discovery.own_cluster 와 같은 기록을 읽는다)."""
    base = os.environ.get("DBOPS_INSTALLER_DATA")
    if not base:
        return ""
    try:
        record = json.loads((Path(base) / "deployed.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    name = record.get("cluster_name") if isinstance(record, dict) else None
    return name if isinstance(name, str) else ""


class AgentApi:
    def __init__(self, session, region: str, exports: dict, env_name: str, infra_prefix: str, journal_bucket: str):
        self.session, self.region = session, region
        self.harness_arn = exports.get(f"{env_name}-HarnessArn")
        self.bucket = journal_bucket
        self.s3 = session.client("s3")
        self._chat_cache: dict[str, dict] = {}
        self._live_cache: dict[str, tuple] = {}
        self.agentcore = session.client("bedrock-agentcore", config=Config(read_timeout=600, tcp_keepalive=True,
                                                                           retries={"max_attempts": 1}))
        workspace_id = console_workspace(session.client("amp").list_workspaces().get("workspaces", []), infra_prefix,
                                         deployed=self._gateway_workspace(session, env_name), cluster=_own_cluster())
        self.amp_endpoint = (f"https://aps-workspaces.{region}.amazonaws.com/workspaces/{workspace_id}"
                             if workspace_id else None)

    @staticmethod
    def _gateway_workspace(session, env_name: str) -> str:
        """배포된 AI 스택의 진단 도구가 읽는 워크스페이스. 스택이 없거나 조회하지 못하면 ""."""
        try:
            stack = session.client("cloudformation").describe_stacks(StackName=f"{env_name}-gateway")["Stacks"][0]
        except Exception:
            return ""
        return next((p.get("ParameterValue") or "" for p in stack.get("Parameters") or []
                     if p.get("ParameterKey") == "AmpWorkspaceId"), "")

    # ── 지표 시계열 ──
    def metric_series(self, incident: dict, check_id: str) -> dict:
        """Health Check 항목의 PromQL 을 조사 시점 전후로 query_range. 반환: {query, unit, series:[{label, points}]}"""
        hc = incident.get("hc") or {}
        item = next((r for r in hc.get("results", []) if r.get("id") == check_id), None)
        if not item or not item.get("query"):
            raw = self._hc_raw(incident["incident_id"], check_id)
            item = {**(item or {}), **({"query": raw.get("query")} if raw.get("query") else {})}
        query = item.get("query")
        if not query:
            return {"query": None, "series": [], "note": "이 점검은 시계열 쿼리가 없습니다"}
        meta = incident.get("meta") or {}
        started = _parse_ts(meta.get("started_at")) or datetime.now(timezone.utc)
        end = min(_parse_ts(meta.get("finished_at")) or datetime.now(timezone.utc), datetime.now(timezone.utc))
        end = max(end, started + timedelta(minutes=10))
        start = started - timedelta(minutes=60)
        # CloudWatch 점검은 구조화된 쿼리를 저장한다. 이를 AMP PromQL 로 보내면 HTTP 400.
        if isinstance(query, dict):
            return self._cloudwatch_metric_series(query, item, meta, start, end)
        if not self.amp_endpoint:
            return {"query": query, "series": [], "note": "AMP 조회 대상이 설정되지 않았습니다"}
        params = {"query": query, "start": f"{start.timestamp():.0f}", "end": f"{end.timestamp():.0f}", "step": "60"}
        data = self._amp_get("/api/v1/query_range", params)
        series = []
        for s in (data.get("data") or {}).get("result", [])[:5]:
            label = ", ".join(f"{k}={v}" for k, v in s.get("metric", {}).items() if k != "__name__") or item.get("title", check_id)
            pts = []
            for ts, v in s.get("values", []):
                try:
                    fv = float(v)
                except ValueError:
                    continue
                if fv == fv:
                    pts.append([int(float(ts)) * 1000, fv])
            series.append({"label": label[:120], "points": pts})
        return {"query": query, "unit": item.get("unit", ""), "title": item.get("title", check_id),
                "started_at": meta.get("started_at"), "series": series}

    def _cloudwatch_metric_series(self, query, item, meta, start, end):
        """브라우저 입력이 아닌 저장된 namespace·metric·dimension 으로만 원본을 읽는다."""
        if not query.get("namespace") or not query.get("metric") or not isinstance(query.get("dims"), dict):
            return {"query": query, "series": [], "note": "저장된 CloudWatch 조회 정보가 불완전합니다"}
        age = (datetime.now(timezone.utc) - start).total_seconds()
        period = 3600 if age > 63 * 86400 else 300 if age > 15 * 86400 else 60
        args = {
            "MetricDataQueries": [{"Id": "m", "ReturnData": True, "MetricStat": {
                "Metric": {"Namespace": query["namespace"], "MetricName": query["metric"],
                           "Dimensions": [{"Name": k, "Value": v} for k, v in query["dims"].items()]},
                "Period": period, "Stat": query.get("stat", "Average")}}],
            "StartTime": start, "EndTime": end, "ScanBy": "TimestampAscending",
        }
        client = self.session.client("cloudwatch", region_name=self.region)
        points = {}
        while True:
            response = client.get_metric_data(**args)
            for result in response.get("MetricDataResults", []):
                if result.get("StatusCode") not in (None, "Complete"):
                    raise ValueError("CloudWatch 시계열 조회가 완료되지 않았습니다")
                for ts, value in zip(result.get("Timestamps", []), result.get("Values", [])):
                    if math.isfinite(float(value)):
                        points[int(ts.timestamp() * 1000)] = float(value)
            token = response.get("NextToken")
            if not token:
                break
            args["NextToken"] = token
        return {"query": query, "unit": item.get("unit", ""), "title": item.get("title", query["metric"]),
                "started_at": meta.get("started_at"), "source": "cloudwatch", "period": period,
                "series": [{"label": item.get("title", query["metric"]), "points": sorted(points.items())}] if points else [],
                "note": "" if points else "이 조사 시간대에 CloudWatch 데이터포인트가 없습니다"}

    def _hc_raw(self, incident_id: str, check_id: str) -> dict:
        try:
            obj = self.s3.get_object(Bucket=self.bucket, Key=f"journal/{incident_id}/hc/{check_id}.json")
            return json.loads(obj["Body"].read())
        except Exception:
            return {}

    def _amp_get(self, path: str, params: dict) -> dict:
        # 공백을 + 가 아닌 %20 으로 인코딩해야 SigV4 정규 쿼리 문자열과 맞는다 (+ 이면 공백이 든 PromQL 이 403)
        url = f"{self.amp_endpoint}{path}?{urlencode(params, quote_via=quote)}"
        req = AWSRequest(method="GET", url=url)
        SigV4Auth(self.session.get_credentials().get_frozen_credentials(), "aps", self.region).add_auth(req)
        with _open_https(Request(url, headers=dict(req.headers)), timeout=20, context=_SSL) as r:
            return json.loads(r.read())

    # ── 실시간 상태 ──
    def _live_cloudwatch(self, check: dict, ctx: dict, now: float) -> dict:
        """CloudWatch 점검에는 expr이 없다. workflow와 같은 현재값/기준선/15분 최악값 규칙."""
        query = {"namespace": check["namespace"], "metric": check["metric"],
                 "stat": check.get("stat", "Average"),
                 "dims": {k: v.format(**ctx) for k, v in check["dims"].items()}}
        if not all(query["dims"].values()):
            raise ValueError("CloudWatch 대상 차원이 비어 있습니다")
        end = datetime.fromtimestamp(now, timezone.utc)
        result = self._cloudwatch_metric_series(query, check, {}, end - timedelta(minutes=65), end)
        points = result["series"][0]["points"] if result["series"] else []
        recent = [[ts, v] for ts, v in points if now - LIVE_MINUTES * 60 <= ts / 1000 <= now]
        out = {"source": "cloudwatch", "query": query, "points": recent, "value": None, "baseline_1h": None}
        if not points:
            return {**out, "status": "UNKNOWN", "note": "no_data: CloudWatch 데이터포인트 없음"}
        last_ts, value = points[-1]
        age = now - last_ts / 1000
        out["value"] = value
        if age > 600:
            return {**out, "status": "UNKNOWN", "note": f"stale: 최신 데이터포인트 {int(age)}초 전"}
        baseline = [v for ts, v in points if now - 65 * 60 <= ts / 1000 < now - 5 * 60]
        b1h = sum(baseline) / len(baseline) if baseline else None
        status, note = judge(check, value, b1h)
        worst = [v for ts, v in points if now - 15 * 60 <= ts / 1000 <= now]
        peak = (min if (check.get("abnormal") or (">=",))[0] == "<" else max)(worst) if worst else None
        if status == "OK" and peak is not None:
            peak_status, why = judge(check, peak, b1h)
            if peak_status == "ABNORMAL":
                status, note = peak_status, f"최근 15m 최악 {peak:g} ({why}), 현재 {value:g}"
        return {**out, "status": status, "note": note or f"최신 데이터포인트 {int(age)}초 전",
                "baseline_1h": b1h, "peak_15m": peak}

    def live_health(self, target_id: str, engine: str, ctx: dict) -> dict:
        """대상의 Health Check 항목을 지금 조회. 반환: {checks:[{id,title,unit,status,value,baseline_1h,rule,note,query,points}]}"""
        hit = self._live_cache.get(target_id)
        if hit and time.time() - hit[0] < LIVE_CACHE_S:
            return hit[1]
        checks = _load_checks().get(engine, [])
        now = time.time()

        def scalar(query: str) -> tuple[float | None, str | None]:
            try:
                response = self._amp_get("/api/v1/query", {"query": query})
                if response.get("status") == "error":
                    return None, response.get("error") or "AMP query failed"
                res = (response.get("data") or {}).get("result") or []
            except Exception as e:
                return None, str(e)[:160]
            if not res:
                return None, None
            try:
                v = float(res[0]["value"][1])
            except (KeyError, IndexError, TypeError, ValueError):
                return None, "unparseable"
            return (None, "nan") if v != v or v in (float("inf"), float("-inf")) else (v, None)

        def read_check(c: dict, base: dict) -> dict:
            if c["kind"] == "tool":
                return {**base, "status": "SKIPPED", "note": "조사 때만 확인 (PI·로그·DB 직접 조회 도구)"}
            if c["kind"] == "cloudwatch":
                if c["id"] in ("HC-PG-REPL", "HC-MY-REPL") and ctx.get("reader_count") == 0:
                    return {**base, "status": "SKIPPED", "note": "해당 없음: reader가 없는 클러스터", "value": None}
                return {**base, **self._live_cloudwatch(c, ctx, now)}
            if c["kind"] not in ("collector", "promql"):
                raise ValueError(f"지원하지 않는 점검 종류: {c['kind']}")
            if not self.amp_endpoint:
                return {**base, "status": "UNKNOWN", "note": "AMP 조회 대상이 설정되지 않았습니다"}
            expression = c["expr"].format(**ctx)
            query = expression
            if c["kind"] == "collector":
                query = f"max({query})"
            value, err = scalar(query)
            b1h = None
            if c["kind"] == "promql":
                b1h, _ = scalar(f"avg_over_time(({query})[1h:1m] offset 5m)")
            if err:
                status, note = "UNKNOWN", f"query_error: {err}"
            elif value is None:
                status, note = "UNKNOWN", "no_data: 시계열 없음"
            elif c["kind"] == "collector":
                age, _ = scalar(f"time() - max(timestamp({expression}))")
                status, note = ("ABNORMAL", "exporter 수집 실패") if value < 1 else (
                    ("UNKNOWN", f"stale: 최신 샘플 {int(age)}초 전") if age is not None and age > 180
                    else ("OK", ""))
            else:
                status, note = ("OK", "") if c.get("info") else judge(c, value, b1h)
                if status == "OK" and not c.get("info") and (c.get("abnormal") or c.get("ratio")):
                    fn = "min_over_time" if (c.get("abnormal") or (">=",))[0] == "<" else "max_over_time"
                    peak, _ = scalar(f"{fn}(({query})[15m:1m])")
                    if peak is not None:
                        st, why = judge(c, peak, b1h)
                        if st == "ABNORMAL":
                            status, note = st, f"최근 15m 최악 {peak:g} ({why}), 현재 {value:g}"
            points = []
            series_note = ""
            try:
                rng = self._amp_get("/api/v1/query_range", {"query": query, "start": f"{now - LIVE_MINUTES * 60:.0f}",
                                                              "end": f"{now:.0f}", "step": "60"})
                if rng.get("status") == "error":
                    raise ValueError(rng.get("error") or "AMP range query failed")
                series = ((rng.get("data") or {}).get("result") or [])[:1]
                for ts, v in (series[0]["values"] if series else []):
                    fv = float(v)
                    if math.isfinite(fv):
                        points.append([int(float(ts)) * 1000, fv])
            except Exception as e:
                series_note = f"추세 조회 실패: {str(e)[:120]}"
            return {**base, "status": status, "note": note, "value": value, "baseline_1h": b1h,
                    "source": "amp", "query": query, "points": points, "series_note": series_note}

        def one(c: dict) -> dict:
            base = {"id": c["id"], "title": c["title"], "unit": c.get("unit", ""), "kind": c["kind"],
                    "rule": _rule_text(c), "threshold": (c.get("abnormal") or (None, None))[1]}
            try:
                return read_check(c, base)
            except Exception as e:
                # 한 점검의 정의/권한/조회 오류가 다른 엔진 지표까지 화면에서 지우지 않도록 격리한다.
                return {**base, "status": "UNKNOWN", "value": None, "points": [],
                        "note": f"check_error: {type(e).__name__}: {str(e)[:160]}"}

        with ThreadPoolExecutor(max_workers=8) as pool:
            rows = list(pool.map(one, checks))
        out = {"target_id": target_id, "engine": engine, "observed_at": datetime.now(timezone.utc).isoformat(),
               "writer": ctx.get("W") or None, "checks": rows,
               "counts": {k: sum(1 for r in rows if r["status"] == k) for k in ("ABNORMAL", "OK", "UNKNOWN", "SKIPPED")}}
        self._live_cache[target_id] = (time.time(), out)
        return out

    # ── steering ──
    def steering(self, incident_id: str) -> list[dict]:
        out = []
        resp = self.s3.list_objects_v2(Bucket=self.bucket, Prefix=f"journal/{incident_id}/steer/")
        for o in sorted(resp.get("Contents", []), key=lambda x: x["Key"])[-20:]:
            rec = self._chat_cache.get(o["Key"])
            if rec is None:
                try:
                    rec = json.loads(self.s3.get_object(Bucket=self.bucket, Key=o["Key"])["Body"].read())
                except Exception:
                    continue
                self._chat_cache[o["Key"]] = rec
            out.append(rec)
        return out

    def add_steer(self, incident_id: str, text: str, by: str) -> dict:
        rec = {"text": text[:1000], "by": by, "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        key = f"journal/{incident_id}/steer/{rec['at']}-{secrets.token_hex(3)}.json"
        self.s3.put_object(Bucket=self.bucket, Key=key, Body=json.dumps(rec, ensure_ascii=False).encode("utf-8"),
                           ContentType="application/json", ServerSideEncryption="AES256")
        return rec

    # ── 후속 질문 ──
    def chats(self, incident_id: str) -> list[dict]:
        """후속 질문 기록. 상세 스트림이 2초마다 부르므로 객체 본문은 키별로 캐시하고 목록만 매번 조회한다."""
        out = []
        resp = self.s3.list_objects_v2(Bucket=self.bucket, Prefix=f"journal/{incident_id}/chat/")
        for o in sorted(resp.get("Contents", []), key=lambda x: x["Key"])[-50:]:
            rec = self._chat_cache.get(o["Key"])
            if rec is None:
                try:
                    rec = json.loads(self.s3.get_object(Bucket=self.bucket, Key=o["Key"])["Body"].read())
                except Exception:
                    continue
                self._chat_cache[o["Key"]] = rec
            out.append(rec)
        return out

    def _context(self, incident: dict, previous: list[dict]) -> dict:
        meta, inv = incident.get("meta") or {}, incident.get("inv") or {}
        t = meta.get("target") or {}

        def brief(h):
            return {"id": h.get("id"), "case_id": h.get("case_id"), "status": h.get("status"), "role": h.get("role"),
                    "statement": h.get("statement"),
                    "evidence_for": [e.get("observation") for e in (h.get("evidence_for") or [])][:3],
                    "children": [brief(c) for c in (h.get("children") or [])]}
        plan = incident.get("plan") or {}
        if t.get("engine") == "application":   # 서비스 대상: DB 식별자 대신 서비스·환경·선언된 의존성과 도구 인자
            target_keys = ("target_id", "engine", "service", "environment", "depends_on", "stores", "tool_args", "grade")
        else:
            target_keys = ("target_id", "engine", "engine_version", "writer_instance", "cluster_id",
                           "instance_id", "amp_instance_label", "grade")
        ctx = {
            "target": {k: t.get(k) for k in target_keys},
            "symptom": (meta.get("signal") or {}).get("symptom", ""),
            "incident_window": meta.get("window"),
            "status": meta.get("status"),
            "health_check": [{k: r.get(k) for k in ("id", "title", "status", "value", "baseline_1h", "unit", "note")}
                             for r in (incident.get("hc") or {}).get("results", []) if r.get("status") != "OK"],
            "investigation": {"verdict": inv.get("verdict"), "root_cause": inv.get("root_cause"),
                              "symptom_summary": inv.get("symptom_summary"),
                              "hypotheses": [brief(h) for h in inv.get("hypotheses") or []],
                              "investigation_gaps": inv.get("investigation_gaps")},
            "plan": {"summary": plan.get("summary"),
                     "steps": [{k: s.get(k) for k in ("step_id", "action", "params", "risk_level")}
                               for s in plan.get("executable_steps", []) + plan.get("human_steps", [])]},
            "verify": {k: (incident.get("verify") or {}).get(k) for k in ("verdict", "verdict_basis")},
            "previous_qa": [{"q": c.get("question"), "a": (c.get("answer") or "")[:800]} for c in previous[-3:]],
        }
        text = json.dumps(ctx, ensure_ascii=False, default=str)
        if len(text) > CONTEXT_LIMIT:   # 가설 근거부터 줄인다
            for h in ctx["investigation"]["hypotheses"]:
                h["evidence_for"] = h["evidence_for"][:1]
            ctx["previous_qa"] = ctx["previous_qa"][-1:]
        return ctx

    def ask(self, incident: dict, question: str, asked_by: str, language: str = ""):
        """후속 질문 스트림. (이벤트 이름, 데이터) 를 차례로 내보낸다: tool, delta, done, error."""
        incident_id = incident["incident_id"]
        if not self.harness_arn:
            yield "error", {"error": "Harness Export 가 없습니다"}
            return
        engine = ((incident.get("meta") or {}).get("target") or {}).get("engine")
        if engine == "application":
            if not APP_ASK_PROMPT.is_file():
                yield "error", {"error": "애플리케이션 인시던트의 후속 질문은 통합 콘솔에서만 지원합니다"}
                return
            prompt_path, allowed_tools = APP_ASK_PROMPT, ASK_APP_TOOLS
        else:
            prompt_path, allowed_tools = ASK_PROMPT, ASK_DB_TOOLS
        session_id = f"{incident_id}-ask-{secrets.token_hex(3)}"
        previous = self.chats(incident_id)
        # 답을 쓰는 언어: 묻는 사람의 화면 언어, 없으면 그 조사를 쓴 언어, 그것도 없으면 한국어 (프롬프트의 출력 규칙)
        answer_language = next((value for value in (language, (incident.get("meta") or {}).get("language")) if value in LANGUAGES), LANGUAGES[0])
        message = {"question": question, "language": answer_language, "incident": self._context(incident, previous),
                   "budget": {"max_tool_calls": ASK_BUDGET}}
        started = time.time()
        answer, tools, usage, stop = [], [], {}, ""
        try:
            resp = self.agentcore.invoke_harness(
                harnessArn=self.harness_arn, runtimeSessionId=session_id,
                messages=[{"role": "user", "content": [{"text": json.dumps(message, ensure_ascii=False, default=str)}]}],
                systemPrompt=[{"text": prompt_path.read_text(encoding="utf-8")}],
                allowedTools=list(allowed_tools), maxIterations=ASK_BUDGET + 4, maxTokens=8000, timeoutSeconds=300)
            current_tool = None
            text_block = None     # 모델 텍스트 블록이 바뀌면(도구 호출 전후) 문단을 나눈다
            for ev in resp["stream"]:
                if "contentBlockStart" in ev:
                    tu = (ev["contentBlockStart"].get("start") or {}).get("toolUse")
                    if tu:
                        current_tool = {"name": tu.get("name", ""), "input": "", "at": time.time() - started}
                        tools.append(current_tool)
                        yield "tool", {"name": current_tool["name"], "at": round(current_tool["at"], 1)}
                elif "contentBlockDelta" in ev:
                    delta = ev["contentBlockDelta"].get("delta") or {}
                    if delta.get("text"):
                        idx = ev["contentBlockDelta"].get("contentBlockIndex")
                        piece = delta["text"]
                        if text_block is not None and idx != text_block and answer:
                            piece = "\n\n" + piece
                        text_block = idx
                        answer.append(piece)
                        yield "delta", {"text": piece}
                    elif (delta.get("toolUse") or {}).get("input") and current_tool is not None:
                        current_tool["input"] += delta["toolUse"]["input"]
                elif "contentBlockStop" in ev and current_tool is not None:
                    yield "tool_input", {"name": current_tool["name"], "input": current_tool["input"][:400]}
                    current_tool = None
                elif "messageStop" in ev:
                    stop = ev["messageStop"].get("stopReason", "")
                elif "metadata" in ev:
                    usage = (ev["metadata"].get("usage") or {})
                elif any(k in ev for k in ("internalServerException", "validationException", "runtimeClientError")):
                    err = next(v for k, v in ev.items() if k != "ResponseMetadata")
                    raise RuntimeError(str(err)[:300])
        except Exception as e:
            yield "error", {"error": f"{type(e).__name__}: {str(e)[:300]}"}
            return
        record = {"question": question, "answer": "".join(answer), "asked_by": asked_by,
                  "asked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                  "session_id": session_id, "tools": [{"name": t["name"], "input": t["input"][:400]} for t in tools],
                  "stop_reason": stop, "duration_s": round(time.time() - started, 1),
                  "usage": {k: usage.get(k) for k in ("inputTokens", "outputTokens", "totalTokens")}}
        self.s3.put_object(Bucket=self.bucket, Key=f"journal/{incident_id}/chat/{record['asked_at']}-{session_id[-6:]}.json",
                           Body=json.dumps(record, ensure_ascii=False).encode("utf-8"),
                           ContentType="application/json", ServerSideEncryption="AES256")
        yield "done", record


def _rule_text(c: dict) -> str:
    """ABNORMAL 기준을 사람이 읽는 문장으로."""
    parts = []
    if c.get("abnormal"):
        op, th = c["abnormal"]
        parts.append(f"{'≥' if op == '>=' else '<'} {th:,}" if isinstance(th, (int, float)) else f"{op} {th}")
    if c.get("ratio"):
        k, floor = c["ratio"]
        parts.append(f"직전 1시간 평균의 {k}배 이상 (현재값 ≥ {floor:,})")
    if c["kind"] == "collector":
        parts.append("1 미만이면 수집 실패")
    return " 또는 ".join(parts) or "-"


def _parse_ts(value) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


QUESTION_RE = re.compile(r"\S")

