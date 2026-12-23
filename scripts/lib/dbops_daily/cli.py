"""Local configuration commands and explicit Kubernetes deployment boundary."""
import argparse
import ipaddress
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import yaml
from .config import ENGINES, ConfigError, next_run, validate, resource_id, schedule
from .runtime import DailyError, OWNER, KubeAPI, check_target, run_once, cached_metrics, state_data
# The collector runs in its own pod and the in-cluster Service scrapes the pod IP, so it listens on
# every IPv4 interface of the container exactly as before ("0.0.0.0").
_POD_ALL_IPV4_INTERFACES=str(ipaddress.IPv4Address(0))

class Kubectl:
    def __init__(self,namespace): self.namespace=namespace;self.context=None
    def command(self,args,obj=None):
        if self.context is None:
            bound=subprocess.run(["kubectl","config","current-context"],text=True,capture_output=True,timeout=15)
            if bound.returncode or not bound.stdout.strip(): raise DailyError("explicit current Kubernetes context required")
            self.context=bound.stdout.strip()
        proc=subprocess.run(["kubectl","--context",self.context,"-n",self.namespace,*args],input=None if obj is None else json.dumps(obj),
                            text=True,capture_output=True,timeout=60)
        if proc.returncode: raise DailyError("kubectl failed; inspect cluster permissions/state (output redacted)")
        return json.loads(proc.stdout) if proc.stdout.strip() else None
    def get(self,kind,name): return self.command(["get",kind,name,"--ignore-not-found=true","-o","json"])
    def existing_jobs(self):
        result=self.command(["get","cronjobs","-l","managed-by="+OWNER,"-o","json"])
        return result.get("items",[])
    def create(self,obj): return self.command(["create","-f","-","-o","json"],obj)
    def replace(self,kind,name,obj): return self.command(["replace","-f","-","-o","json"],obj)

def owned(obj):
    if obj.get("metadata",{}).get("labels",{}).get("managed-by")!=OWNER:
        raise DailyError("resource ownership conflict; refusing adoption")
    if obj.get("metadata",{}).get("deletionTimestamp"): raise DailyError("resource is being deleted")

def suspend(api):
    jobs=api.existing_jobs()
    for job in jobs: owned(job)
    for job in jobs:
        if not job.get("spec",{}).get("suspend",False):
            job["spec"]["suspend"]=True
            api.replace("cronjobs",job["metadata"]["name"],job)
    # Re-read after all suspend writes, rather than trusting pre-suspend status.
    jobs=api.existing_jobs()
    for job in jobs: owned(job)
    if any(j.get("status",{}).get("active") for j in jobs):
        raise DailyError("daily schedules suspended; active jobs must finish before applying changes")
    return len(jobs)

def apply(cfg,api):
    if not cfg["enabled"]:
        return {"status":"disabled_no_cluster_changes","note":"To stop an existing deployment, explicitly run suspend --approve"}
    version=api.command(["version","-o","json"])
    server=version.get("serverVersion",{})
    try: supported=int(server["major"])>1 or (int(server["major"])==1 and int(server["minor"].rstrip("+"))>=27)
    except (KeyError,ValueError,TypeError): supported=False
    if not supported: raise DailyError("Kubernetes 1.27+ with CronJob timeZone required")
    cfg=deepcopy(cfg)
    for target in cfg["targets"]:
        dep=api.get("deployments",target["exporter_deployment"])
        if not dep: raise DailyError("bound exporter does not exist")
        actual=dep.get("metadata",{}).get("uid")
        if target.get("exporter_uid") and target["exporter_uid"]!=actual: raise DailyError("bound exporter UID changed")
        target["exporter_uid"]=actual
        check_target(api,cfg,target)
    from .manifests import render
    objects=render(cfg)
    existing={}
    states={resource_id(t)+"-state":t for t in cfg["targets"]}
    # Read/validate all ownership and immutable state BEFORE changing the cluster.
    for obj in objects:
        key=(obj["kind"],obj["metadata"]["name"])
        old=api.get(*key); existing[key]=old
        if old:
            owned(old)
            if key[1] in states and key[0]=="ConfigMap": state_data(old,states[key[1]])
    suspend(api)
    # CronJobs last: runtime/credentials/config must exist before any scheduling starts.
    objects.sort(key=lambda o:o["kind"]=="CronJob")
    for obj in objects:
        kind,name=obj["kind"],obj["metadata"]["name"]
        old=existing[(kind,name)]
        if kind=="ConfigMap" and name in states and old: continue
        if old:
            # Re-read after suspension; replace with resourceVersion to reject concurrent replacement.
            current=api.get(kind,name);owned(current)
            if current["metadata"]["uid"]!=old["metadata"]["uid"]: raise DailyError("resource replaced during apply")
            obj["metadata"].update(resourceVersion=current["metadata"]["resourceVersion"],uid=current["metadata"]["uid"])
            if kind=="Service":
                for field in ("clusterIP","clusterIPs","ipFamilies","ipFamilyPolicy"):
                    if field in current.get("spec",{}): obj["spec"][field]=current["spec"][field]
            api.replace(kind,name,obj)
        else: api.create(obj)
    return {"status":"applied","targets":len(cfg["targets"]),"time":cfg["time"],"timezone":cfg["timezone"],
            "schedules":{t["id"]:{k:schedule(cfg,t["engine"])[k] for k in ("time","timezone")} for t in cfg["targets"]}}

def next_runs(cfg,now):
    result={}
    for engine in ENGINES:
        slot=schedule(cfg,engine)
        result[engine]={"time":slot["time"],"timezone":slot["timezone"],"source":slot["source"],
                        "next_scheduled_utc":next_run(now,cfg,engine).isoformat()}
    return result

def credentials():
    root=Path("/credentials")
    result={}
    for key in ("username","password"):
        data=(root/key).read_bytes()
        if not data or len(data)>16384: raise DailyError("invalid credential file")
        result[key]=data.decode("utf-8")
    return result

def cache_response(path,current,now):
    # Target health is exported per target. Removing both cache pods from the
    # Service for one retired DB would hide every other healthy target.
    fresh=current["updated"]>0 and 0<=now-current["updated"]<=90
    if path=="/healthz": return 200,"ok\n"
    if path=="/readyz": return (200,"ready\n") if fresh else (503,"cache unavailable\n")
    if path=="/metrics":
        return (200,current["text"]) if fresh else (503,"dbops_daily_cache_ready 0\n")
    return 404,"not found\n"

def serve(cfg,api,port):
    cache={"text":"dbops_daily_cache_ready 0\n","ready":False,"updated":0.0}
    lock=threading.Lock();stop=threading.Event()
    def refresh():
        while not stop.is_set():
            try:
                text,ready=cached_metrics(cfg,api)
                text="dbops_daily_cache_ready 1\ndbops_daily_all_targets_healthy "+str(int(ready))+"\n"+text
                with lock: cache.update(text=text,ready=ready,updated=time.monotonic())
            except Exception:
                pass  # Preserve the last snapshot only until its 90-second expiry.
            stop.wait(30)
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            with lock: current=dict(cache)
            code,body=cache_response(self.path,current,time.monotonic())
            self.send_response(code);self.send_header("Content-Type","text/plain; version=0.0.4; charset=utf-8")
            self.end_headers();self.wfile.write(body.encode())
        def log_message(self,*args): pass
    threading.Thread(target=refresh,daemon=True).start()
    server=ThreadingHTTPServer((_POD_ALL_IPV4_INTERFACES,port),Handler)
    try: server.serve_forever()
    finally: stop.set();server.server_close()

def load(path):
    document=yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(document,dict): raise ConfigError("configuration must be a mapping")
    return document

def main(argv=None):
    parser=argparse.ArgumentParser(description="Daily DB collection: local validate/set-time/next-run, explicit apply/suspend, cluster run/serve")
    parser.add_argument("command",choices=["validate","set-time","next-run","scrape-config","render","apply","suspend","status","run","serve"])
    parser.add_argument("--config",required=True)
    parser.add_argument("--time");parser.add_argument("--timezone")
    parser.add_argument("--engine",choices=ENGINES)
    parser.add_argument("--target");parser.add_argument("--port",type=int,default=9398)
    parser.add_argument("--approve",action="store_true")
    args=parser.parse_args(argv)
    try:
        document=load(args.config)
        if args.command=="set-time":
            if not args.time or not args.timezone: raise ConfigError("--time and --timezone required")
            daily=document.setdefault("daily",{})
            if args.engine:
                if not isinstance(daily.get("engine_schedules") or {},dict): raise ConfigError("daily.engine_schedules must be a mapping")
                daily["engine_schedules"]=dict(daily.get("engine_schedules") or {})
                daily["engine_schedules"][args.engine]={"time":args.time,"timezone":args.timezone}
            else: daily.update(time=args.time,timezone=args.timezone)
        cfg=validate(document)
        if args.command in {"apply","suspend"} and not args.approve:
            raise ConfigError("cluster mutation requires --approve")
        if args.command=="set-time":
            dest=Path(args.config)
            fd,tmp=tempfile.mkstemp(prefix=dest.name+".",suffix=".tmp",dir=dest.parent)
            try:
                with os.fdopen(fd,"w",encoding="utf-8",newline="\n") as f: yaml.safe_dump(document,f,sort_keys=False,allow_unicode=True)
                os.replace(tmp,dest)
            finally:
                if Path(tmp).exists(): Path(tmp).unlink()
            result={"status":"local_config_updated","enabled":cfg["enabled"],"time":cfg["time"],"timezone":cfg["timezone"],
                    "engine_schedules":cfg["engine_schedules"],"note":"Not deployed. No collection was executed."}
        elif args.command=="validate": result={"status":"valid","enabled":cfg["enabled"],"targets":len(cfg["targets"])}
        elif args.command=="next-run":
            now=datetime.now(timezone.utc)
            result={"enabled":cfg["enabled"],"next_scheduled_utc":next_run(now,cfg).isoformat(),"timezone":cfg["timezone"],"engines":next_runs(cfg,now)}
        elif args.command=="scrape-config":
            from .manifests import scrape_config
            jobs=scrape_config(cfg)
            if jobs: print(yaml.safe_dump(jobs,sort_keys=False),end="")
            return 0
        elif args.command=="render":
            from .manifests import render
            print(yaml.safe_dump_all(render(cfg),sort_keys=False));return 0
        elif args.command=="apply": result=apply(cfg,Kubectl(cfg["namespace"]))
        elif args.command=="suspend": result={"status":"suspended","jobs":suspend(Kubectl(cfg["namespace"]))}
        elif args.command=="status":
            api=Kubectl(cfg["namespace"])
            result={"jobs":[{"name":j["metadata"]["name"],"suspend":j["spec"].get("suspend",False),"schedule":j["spec"].get("schedule"),"timezone":j["spec"].get("timeZone"),"status":j.get("status",{})} for j in api.existing_jobs()]}
        elif args.command=="run":
            from .adapters import collect
            target=next((t for t in cfg["targets"] if t["id"]==args.target),None)
            if target is None: raise ConfigError("unknown target")
            result=run_once(cfg,target,KubeAPI(cfg["namespace"]),collect,credentials)
        else:
            if not cfg["enabled"]: raise ConfigError("cache server requires enabled config")
            if not 1<=args.port<=65535: raise ConfigError("invalid server port")
            serve(cfg,KubeAPI(cfg["namespace"]),args.port);return 0
        print(json.dumps(result,ensure_ascii=False));return 0
    except (DailyError,ConfigError) as exc:
        print(json.dumps({"status":"error","reason":str(exc)}),file=sys.stderr);return 2
    except Exception:
        print('{"status":"error","reason":"operation_failed_details_redacted"}',file=sys.stderr);return 2

if __name__=="__main__": sys.exit(main())
