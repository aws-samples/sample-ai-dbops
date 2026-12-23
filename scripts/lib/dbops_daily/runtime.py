"""Durable daily claim, bounded collection and read-only cache HTTP endpoint."""
from datetime import datetime, timezone, timedelta
import hashlib
import json
import math
import os
from pathlib import Path
import re
import ssl
from urllib.error import HTTPError
from urllib.request import (HTTPDefaultErrorHandler, HTTPErrorProcessor, HTTPRedirectHandler, HTTPSHandler,
                            OpenerDirector, ProxyHandler, Request, UnknownHandler)
from .config import due_date, fingerprint, resource_id, next_run

OWNER="dbops-daily-collection"

def _https_only_opener(context):
    """urlopen(..., context=context) minus the non-HTTPS handlers: no file:, ftp:, data: or plain http:."""
    opener=OpenerDirector()
    for handler in (ProxyHandler(),UnknownHandler(),HTTPDefaultErrorHandler(),HTTPRedirectHandler(),
                    HTTPErrorProcessor(),HTTPSHandler(context=context)):
        opener.add_handler(handler)
    return opener

class DailyError(RuntimeError): pass
class Conflict(DailyError): pass

class KubeAPI:
    def __init__(self,namespace):
        self.namespace=namespace
        host=os.environ["KUBERNETES_SERVICE_HOST"]
        if ":" in host and not host.startswith("["): host="["+host+"]"
        self.base="https://"+host+":"+os.environ.get("KUBERNETES_SERVICE_PORT_HTTPS","443")
        root=Path("/var/run/secrets/kubernetes.io/serviceaccount")
        self.token=root/"token"
        self.context=ssl.create_default_context(cafile=str(root/"ca.crt"))
        self.opener=_https_only_opener(self.context)
    def request(self,method,kind,name,payload=None):
        prefix="/apis/apps/v1" if kind=="deployments" else "/api/v1"
        path=f"{prefix}/namespaces/{self.namespace}/{kind}/{name}"
        headers={"Authorization":"Bearer "+self.token.read_text().strip(),"Content-Type":"application/json"}
        url=self.base+path
        if not url.startswith("https://"): raise DailyError("Kubernetes API request failed")
        request=Request(url,data=None if payload is None else json.dumps(payload).encode(),headers=headers,method=method)
        try:
            with self.opener.open(request,timeout=10) as response:
                data=response.read(2*1024*1024+1)
                if len(data)>2*1024*1024: raise DailyError("API response too large")
                return json.loads(data)
        except HTTPError as exc:
            if exc.code==404 and method=="GET": return None
            if exc.code==409: raise Conflict("state changed concurrently") from None
            raise DailyError("Kubernetes API request rejected") from None
        except (OSError,ValueError):
            raise DailyError("Kubernetes API request failed") from None
    def get(self,kind,name): return self.request("GET",kind,name)
    def replace(self,kind,name,obj): return self.request("PUT",kind,name,obj)

def check_target(api,cfg,target):
    dep=api.get("deployments",target["exporter_deployment"])
    if not dep: raise DailyError("bound_exporter_missing")
    meta=dep.get("metadata",{})
    if not target.get("exporter_uid") or meta.get("uid")!=target["exporter_uid"]:
        raise DailyError("bound_exporter_replaced")
    if meta.get("deletionTimestamp"): raise DailyError("bound_exporter_deleting")
    labels=dep.get("spec",{}).get("template",{}).get("metadata",{}).get("labels",{})
    if labels.get("managed-by") not in {"deploy-sh","deploy-all","auto-discovery"}:
        raise DailyError("bound_exporter_ownership_unknown")
    if labels.get("exporter-type")!=target["engine"] or labels.get("db-instance")!=target["id"]:
        raise DailyError("bound_exporter_identity_mismatch")
    digest=hashlib.sha256((cfg["namespace"]+"/"+target["exporter_deployment"]).encode()).hexdigest()[:12]
    if api.get("configmaps","dbops-retire-"+digest) is not None:
        # Candidate/invalid marker also blocks NEW daily queries; never mutate retirement state.
        raise DailyError("bound_exporter_retirement_marker_present")
    return dep

def state_data(state,target):
    if not isinstance(state,dict): raise DailyError("daily_state_missing")
    meta=state.get("metadata",{});data=state.get("data",{})
    if meta.get("labels",{}).get("managed-by")!=OWNER or not meta.get("resourceVersion"):
        raise DailyError("daily_state_ownership_unknown")
    if data.get("schema_version")!="1" or data.get("fingerprint")!=fingerprint(target):
        raise DailyError("daily_state_identity_changed")
    if data.get("exporter_uid")!=target.get("exporter_uid") or not target.get("exporter_uid"):
        raise DailyError("daily_state_exporter_changed")
    if data.get("phase") not in {"never","running","success","failed"}:
        raise DailyError("daily_state_phase_invalid")
    date=data.get("last_date","")
    if date:
        try:
            if datetime.strptime(date,"%Y-%m-%d").date().isoformat()!=date: raise ValueError()
        except ValueError: raise DailyError("daily_state_date_invalid") from None
    if (data["phase"]=="never") != (date==""):
        raise DailyError("daily_state_phase_date_mismatch")
    for key in ("last_success","last_attempt"):
        try:
            val=float(data[key])
            if not math.isfinite(val) or val<0: raise ValueError()
        except (ValueError,TypeError,KeyError): raise DailyError("daily_state_timestamp_invalid") from None
    if not isinstance(data.get("metrics"),str) or len(data["metrics"].encode())>65536:
        raise DailyError("daily_state_metrics_invalid")
    return data

def decorate(text,target):
    if not isinstance(text,str) or len(text.encode())>32768: raise DailyError("collector_output_size_invalid")
    rows=[];seen=set()
    engines={"mysql":"aurora_mysql","postgresql":"aurora_postgresql","sqlserver":"rds_sqlserver","oracle":"rds_oracle","redis":"elasticache_redis"}
    labels='db_instance="'+target["id"]+'",instance="'+target["id"]+'",db_engine="'+engines[target["engine"]]+'",collection_tier="daily"'
    for line in text.splitlines():
        if not line or line.startswith("#"): continue
        match=re.fullmatch(r"(dbops_daily_[a-zA-Z0-9_]+) ([^ ]+)",line)
        if not match or match[1] in seen: raise DailyError("collector_output_format_invalid")
        try:
            value=float(match[2])
            if not math.isfinite(value) or value<0: raise ValueError()
        except ValueError: raise DailyError("collector_output_value_invalid") from None
        seen.add(match[1]); rows.append(match[1]+"{"+labels+"} "+match[2])
    if not rows or len(rows)>100: raise DailyError("collector_output_count_invalid")
    return "\n".join(rows)+"\n"

def run_once(cfg,target,api,collect,credentials,now=None):
    now=now or datetime.now(timezone.utc)
    if not cfg["enabled"]: return {"status":"disabled"}
    # The calendar slot must use the same engine schedule that rendered this target's CronJob.
    date=due_date(now,cfg,target["engine"])
    if date is None: return {"status":"outside_start_window"}
    check_target(api,cfg,target)
    key=resource_id(target)+"-state"
    state=api.get("configmaps",key); data=state_data(state,target)
    if data["last_date"] and data["last_date"]>=date:
        return {"status":"already_claimed","date":date}
    data.update(last_date=date,phase="running",last_attempt=str(now.timestamp()))
    # resourceVersion CAS commits BEFORE contacting DB. An uncertain response aborts, no blind retry.
    try: state=api.replace("configmaps",key,state)
    except Conflict: return {"status":"claim_conflict","date":date}
    state_data(state,target)
    try:
        check_target(api,cfg,target)
        metrics=decorate(collect(target,credentials()),target)
        state["data"].update(phase="success",metrics=metrics,last_success=str(datetime.now(timezone.utc).timestamp()))
    except Exception:
        # Do not log SQL, credentials, connection exception messages, or unbounded output.
        state["data"]["phase"]="failed"
        try:
            api.replace("configmaps",key,state)
        except Exception:
            pass  # Initial durable claim remains; do not expose the original driver exception.
        raise DailyError("daily_collection_failed_no_same_day_retry") from None
    api.replace("configmaps",key,state)
    return {"status":"success","date":date}

def cached_metrics(cfg,api,now=None):
    now=now or datetime.now(timezone.utc)
    rows=[];healthy=True
    for target in cfg["targets"]:
        labels='db_instance="'+target["id"]+'",engine="'+target["engine"]+'"'
        try:
            check_target(api,cfg,target)
            data=state_data(api.get("configmaps",resource_id(target)+"-state"),target)
            success=float(data["last_success"]);age=now.timestamp()-success
            if age<0: raise DailyError("future_state_timestamp")
            # Next wall-clock occurrence handles 23/25-hour DST days correctly.
            deadline=next_run(datetime.fromtimestamp(success,timezone.utc),cfg,target["engine"])+timedelta(seconds=cfg["starting_deadline_seconds"]+cfg["active_deadline_seconds"])
            fresh=success>0 and now<=deadline
            if not fresh or data["phase"]!="success": healthy=False
            rows.append('dbops_daily_last_success_timestamp_seconds{'+labels+'} '+str(success))
            rows.append('dbops_daily_last_attempt_timestamp_seconds{'+labels+'} '+data["last_attempt"])
            rows.append('dbops_daily_result_fresh{'+labels+'} '+str(int(fresh)))
            rows.append('dbops_daily_last_attempt_success{'+labels+'} '+str(int(data["phase"]=="success")))
            if fresh:
                scalar=[]
                for line in data["metrics"].splitlines():
                    match=re.fullmatch(r"(dbops_daily_[A-Za-z0-9_]+)\{[^{}]*\} ([^ ]+)",line)
                    if not match: raise DailyError("cached_output_invalid")
                    scalar.append(match[1]+" "+match[2])
                rebuilt=decorate("\n".join(scalar),target)
                if rebuilt!=data["metrics"]: raise DailyError("cached_identity_invalid")
                rows.append(rebuilt.rstrip())
            rows.append('dbops_daily_cache_read_success{'+labels+'} 1')
        except Exception:
            healthy=False;rows.append('dbops_daily_cache_read_success{'+labels+'} 0')
    return "\n".join(rows)+"\n",healthy
