"""
컨텍스트 수집 단계 (DevOps Agent 의 "무엇이 영향을 받았고, 최근 무엇이 바뀌었나"). LLM 없음.

  topology        : 클러스터 구성(writer/reader, AZ, 인스턴스 등급), 엔드포인트, 파라미터 그룹, RDS Proxy,
                    CloudFormation 스택, Valkey 노드 역할
  runtime_clients : 지금 접속 중인 클라이언트(DB 사용자·데이터베이스별 세션 수, 상태, 대기) — 런타임 통신 패턴
  recent_changes  : 최근 24시간 RDS/ElastiCache 이벤트(failover, 재부팅, 파라미터 적용 …)와
                    CloudTrail 쓰기 API(ModifyDBCluster 등) — 시간순
  alarms          : 대상 차원을 가진 CloudWatch 알람의 현재 상태
  past_incidents  : 같은 대상의 최근 30일 조사와 root cause (과거 패턴 매칭용)

원칙: 조회 실패는 숨기지 않고 gaps 에 사유를 남긴다. 결과 원본은 S3, 요약은 Journal CONTEXT 와 가설 단계 입력으로.
"""

import json
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

import boto3
from boto3.dynamodb.conditions import Attr
from botocore.exceptions import BotoCoreError, ClientError

from common import call_tool, journal_put, s3_put_json, step_log, table

_rds = boto3.client("rds")
_ec = boto3.client("elasticache")
_ct = boto3.client("cloudtrail")
_cw = boto3.client("cloudwatch")

CHANGE_HOURS = 24
PAST_DAYS = 30
MAX_EVENTS = 40


def _iso(v) -> str:
    if isinstance(v, datetime):
        return v.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(v or "")


def _safe(gaps: list, area: str, fn, default=None):
    try:
        return fn()
    except (ClientError, BotoCoreError) as e:
        code = getattr(e, "response", {}).get("Error", {}).get("Code", type(e).__name__)
        gaps.append({"area": area, "reason": f"{code}: {str(e)[:160]}"})
        return default


# ───────────────────────────── 토폴로지 ─────────────────────────────

def _aurora_topology(t: dict, gaps: list) -> dict:
    cid = t["cluster_id"]
    c = _rds.describe_db_clusters(DBClusterIdentifier=cid)["DBClusters"][0]
    inst = {}
    for m in c["DBClusterMembers"]:
        d = _safe(gaps, f"instance {m['DBInstanceIdentifier']}",
                  lambda m=m: _rds.describe_db_instances(DBInstanceIdentifier=m["DBInstanceIdentifier"])["DBInstances"][0], {})
        inst[m["DBInstanceIdentifier"]] = {
            "role": "writer" if m["IsClusterWriter"] else "reader", "promotion_tier": m.get("PromotionTier"),
            "class": d.get("DBInstanceClass"), "az": d.get("AvailabilityZone"), "status": d.get("DBInstanceStatus"),
            "performance_insights": d.get("PerformanceInsightsEnabled"),
            "enhanced_monitoring_s": d.get("MonitoringInterval"),
        }
    proxies = []
    for p in _safe(gaps, "rds proxy", lambda: _rds.describe_db_proxies()["DBProxies"], []) or []:
        targets = _safe(gaps, f"proxy {p['DBProxyName']}",
                        lambda p=p: _rds.describe_db_proxy_targets(DBProxyName=p["DBProxyName"])["Targets"], []) or []
        if any(x.get("TrackedClusterId") == cid or x.get("RdsResourceId") == cid for x in targets):
            proxies.append({"name": p["DBProxyName"], "endpoint": p.get("Endpoint"), "status": p.get("Status")})
    tags = {x["Key"]: x["Value"] for x in c.get("TagList", [])}
    return {"kind": "aurora_cluster", "cluster": cid, "engine": c["Engine"], "engine_version": c["EngineVersion"],
            "status": c["Status"], "writer_endpoint": c.get("Endpoint"), "reader_endpoint": c.get("ReaderEndpoint"),
            "parameter_group": c.get("DBClusterParameterGroup"), "multi_az": c.get("MultiAZ"),
            "instances": inst, "rds_proxies": proxies,
            "cloudformation_stack": tags.get("aws:cloudformation:stack-name")}


def _instance_topology(t: dict, gaps: list) -> dict:
    d = _rds.describe_db_instances(DBInstanceIdentifier=t["instance_id"])["DBInstances"][0]
    tags = {x["Key"]: x["Value"] for x in d.get("TagList", [])}
    endpoint = d.get("Endpoint") or {}
    return {"kind": "rds_instance", "instance": t["instance_id"], "engine": d["Engine"], "engine_version": d["EngineVersion"],
            "class": d["DBInstanceClass"], "az": d.get("AvailabilityZone"), "multi_az": d.get("MultiAZ"),
            "status": d["DBInstanceStatus"], "parameter_groups": [p["DBParameterGroupName"] for p in d.get("DBParameterGroups", [])],
            # 클러스터가 아닌 단일 인스턴스: 주소는 인스턴스 엔드포인트 하나이고, 복제는 읽기 복제본으로만 있다
            "endpoint": endpoint.get("Address"), "port": endpoint.get("Port"),
            "replica_of": d.get("ReadReplicaSourceDBInstanceIdentifier") or d.get("ReadReplicaSourceDBClusterIdentifier"),
            "read_replicas": list(d.get("ReadReplicaDBInstanceIdentifiers") or []),
            "performance_insights": d.get("PerformanceInsightsEnabled"),
            "enhanced_monitoring_s": d.get("MonitoringInterval"),
            "storage": {"type": d.get("StorageType"), "allocated_gib": d.get("AllocatedStorage"),
                        "max_allocated_gib": d.get("MaxAllocatedStorage")},
            "cloudformation_stack": tags.get("aws:cloudformation:stack-name")}


def _valkey_topology(t: dict, gaps: list) -> dict:
    rg = _ec.describe_replication_groups(ReplicationGroupId=t["replication_group_id"])["ReplicationGroups"][0]
    nodes = [{"node": m["CacheClusterId"], "role": m.get("CurrentRole"), "az": m.get("PreferredAvailabilityZone")}
             for ng in rg["NodeGroups"] for m in ng["NodeGroupMembers"]]
    return {"kind": "replication_group", "replication_group": t["replication_group_id"], "status": rg["Status"],
            "node_type": rg.get("CacheNodeType"), "cluster_mode": rg.get("ClusterEnabled"), "nodes": nodes,
            "automatic_failover": rg.get("AutomaticFailover")}


def _members(t: dict, topo: dict) -> list[str]:
    ids = [t.get("cluster_id") or t.get("instance_id") or t.get("replication_group_id")]
    ids += list((topo.get("instances") or {}).keys()) + [n["node"] for n in topo.get("nodes", [])]
    return [i for i in ids if i]


# ───────────────────────────── 런타임 클라이언트 ─────────────────────────────

def _runtime_clients(t: dict, gaps: list) -> list[dict]:
    """지금 접속 중인 클라이언트(DB 사용자 · 데이터베이스)별 세션 수, 상태, 최장 실행 시간.
    PG 만 직접 조회한다 (get_pg_stat_activity 는 application_name/client_addr 를 주지 않음).
    다른 엔진은 Health Check 의 연결 지표로 대신한다."""
    if t["engine"] != "postgresql":
        return []
    raw = call_tool("get_pg_stat_activity", {"db_identifier": t.get("cluster_id") or t.get("instance_id")})
    if "error" in raw:
        gaps.append({"area": "runtime clients", "reason": str(raw["error"])[:200]})
        return []
    out: dict[tuple, dict] = {}
    for s in raw.get("sessions", []):
        key = (s.get("usename") or "?", s.get("datname") or "?")
        row = out.setdefault(key, {"user": key[0], "database": key[1], "states": Counter(), "longest_running_s": 0,
                                   "waits": Counter()})
        row["states"][s.get("state") or "?"] += 1
        if s.get("wait_event_type"):
            row["waits"][f"{s['wait_event_type']}:{s.get('wait_event')}"] += 1
        try:
            row["longest_running_s"] = max(row["longest_running_s"], int(s.get("running_seconds") or 0))
        except (TypeError, ValueError):
            pass
    rows = [{**r, "states": dict(r["states"]), "waits": dict(r["waits"].most_common(3))} for r in out.values()]
    return sorted(rows, key=lambda r: -sum(r["states"].values()))[:12]


# ───────────────────────────── 최근 변경 · 알람 ─────────────────────────────

def _recent_changes(t: dict, topo: dict, gaps: list) -> list[dict]:
    since = datetime.now(timezone.utc) - timedelta(hours=CHANGE_HOURS)
    events = []
    if t["engine"] == "valkey":
        evs = _safe(gaps, "elasticache events", lambda: _ec.describe_events(
            SourceIdentifier=t["replication_group_id"], SourceType="replication-group", StartTime=since)["Events"], []) or []
        for node in [n["node"] for n in topo.get("nodes", [])]:
            evs += _safe(gaps, f"elasticache events {node}", lambda node=node: _ec.describe_events(
                SourceIdentifier=node, SourceType="cache-cluster", StartTime=since)["Events"], []) or []
        events += [{"at": _iso(e["Date"]), "source": "ElastiCache 이벤트", "resource": e.get("SourceIdentifier"),
                    "detail": e.get("Message", "")[:200]} for e in evs]
    else:
        sources = [("db-cluster", t["cluster_id"])] if t.get("cluster_id") else []
        sources += [("db-instance", i) for i in (topo.get("instances") or {})] or [("db-instance", t.get("instance_id"))]
        for stype, sid in sources:
            if not sid:
                continue
            evs = _safe(gaps, f"rds events {sid}", lambda stype=stype, sid=sid: _rds.describe_events(
                SourceIdentifier=sid, SourceType=stype, StartTime=since)["Events"], []) or []
            events += [{"at": _iso(e["Date"]), "source": "RDS 이벤트", "resource": sid,
                        "detail": f"[{', '.join(e.get('EventCategories', []))}] {e.get('Message', '')}"[:220]} for e in evs]
    # CloudTrail: 대상 리소스 이름으로 쓰기 API (LookupEvents 는 초당 2회 제한 → 대상 자체만 조회)
    rid = t.get("cluster_id") or t.get("instance_id") or t.get("replication_group_id")
    trail = _safe(gaps, "cloudtrail", lambda: _ct.lookup_events(
        LookupAttributes=[{"AttributeKey": "ResourceName", "AttributeValue": rid}],
        StartTime=since, MaxResults=50)["Events"], []) or []
    for e in trail:
        if e.get("ReadOnly") == "true":
            continue
        who = ""
        try:
            who = (json.loads(e.get("CloudTrailEvent", "{}")).get("userIdentity") or {}).get("arn", "")
        except json.JSONDecodeError:
            pass
        events.append({"at": _iso(e["EventTime"]), "source": "CloudTrail", "resource": rid,
                       "detail": f"{e.get('EventName')} by {who.split('/')[-1] or e.get('Username', '?')}"})
    events.sort(key=lambda x: x["at"], reverse=True)
    return events[:MAX_EVENTS]


def _alarms(members: list[str], gaps: list) -> list[dict]:
    out = []
    pages = _safe(gaps, "cloudwatch alarms", lambda: list(_cw.get_paginator("describe_alarms").paginate(
        AlarmTypes=["MetricAlarm"])), []) or []
    wanted = set(members)
    for page in pages:
        for a in page.get("MetricAlarms", []):
            dims = {d["Value"] for d in a.get("Dimensions", [])}
            if dims & wanted:
                out.append({"name": a["AlarmName"], "state": a["StateValue"], "metric": a.get("MetricName"),
                            "since": _iso(a.get("StateUpdatedTimestamp")), "reason": a.get("StateReason", "")[:160]})
    return sorted(out, key=lambda x: (x["state"] != "ALARM", x["name"]))[:20]


# ───────────────────────────── 과거 조사 ─────────────────────────────

def _past_incidents(target_id: str, incident_id: str, gaps: list) -> list[dict]:
    since = (datetime.now(timezone.utc) - timedelta(days=PAST_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    items, kwargs = [], {"FilterExpression": Attr("sk").eq("META") & Attr("target.target_id").eq(target_id)
                         & Attr("started_at").gte(since)}
    try:
        while True:
            resp = table().scan(**kwargs)
            items += resp["Items"]
            if "LastEvaluatedKey" not in resp:
                break
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    except ClientError as e:
        gaps.append({"area": "past incidents", "reason": str(e)[:160]})
        return []
    out = []
    for m in sorted((i for i in items if i["pk"] != incident_id and i.get("finished_at")),
                    key=lambda i: i.get("started_at", ""), reverse=True)[:5]:
        rep = table().get_item(Key={"pk": m["pk"], "sk": "REPORT"}).get("Item") or {}
        out.append({"incident_id": m["pk"], "started_at": m.get("started_at"), "status": m.get("status"),
                    "symptom": ((m.get("signal") or {}).get("symptom") or "")[:120],
                    "findings": [{"case_id": f.get("case_id"), "summary": str(f.get("summary", ""))[:160]}
                                 for f in (rep.get("findings") or [])][:3]})
    return out


# ───────────────────────────── Lambda 진입점 ─────────────────────────────

def collect(event: dict) -> dict:
    if (event.get("target") or {}).get("engine") == "application":
        import app_service  # noqa: PLC0415  (애플리케이션 서비스 대상만. DB 대상 경로에서는 불러오지 않는다)
        return app_service.collect_context(event, _alarms, _past_incidents)
    started = time.time()
    incident_id, t = event["incident_id"], event["target"]
    gaps: list[dict] = []
    builder = {"aurora_cluster": _aurora_topology, "rds_instance": _instance_topology,
               "replication_group": _valkey_topology}
    kind = ("aurora_cluster" if t.get("cluster_id") else "rds_instance" if t.get("instance_id")
            else "replication_group")
    topo = _safe(gaps, "topology", lambda: builder[kind](t, gaps), {}) or {}
    members = _members(t, topo)
    ctx = {
        "topology": topo,
        "runtime_clients": _runtime_clients(t, gaps),
        "recent_changes": _recent_changes(t, topo, gaps),
        "alarms": _alarms(members, gaps),
        "past_incidents": _past_incidents(t["target_id"], incident_id, gaps),
        "gaps": gaps,
        "window": {"changes_hours": CHANGE_HOURS, "past_days": PAST_DAYS},
    }
    ref = s3_put_json(f"journal/{incident_id}/context.json", ctx)
    journal_put(incident_id, "CONTEXT", {**ctx, "raw_ref": ref})
    step_log(incident_id, "context", started, changes=len(ctx["recent_changes"]), alarms=len(ctx["alarms"]),
             past=len(ctx["past_incidents"]))
    return {"context": ctx}
