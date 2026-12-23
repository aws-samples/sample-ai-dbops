"""Strict daily collection configuration and local-calendar scheduling."""
from datetime import datetime, timedelta, timezone
import hashlib
import ipaddress
import json
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

class ConfigError(ValueError):
    pass

ENGINES=("mysql","postgresql","sqlserver","oracle","redis")

def integer(value, low, high, label):
    if type(value) is not int or not low <= value <= high:
        raise ConfigError(f"{label}: integer {low}..{high} required")
    return value

def name(value, label):
    if not isinstance(value,str) or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?",value):
        raise ConfigError(f"{label}: DNS label required (max 63)")
    return value

def timing(clock, zone, label="daily"):
    if not isinstance(clock,str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]",clock):
        raise ConfigError(label+".time: HH:MM from 00:00 to 23:59 required")
    if not isinstance(zone,str) or not zone or len(zone)>100:
        raise ConfigError(label+".timezone: IANA timezone required")
    try:
        return tuple(map(int,clock.split(":"))), ZoneInfo(zone)
    except (ZoneInfoNotFoundError,ValueError):
        raise ConfigError(label+".timezone: unknown IANA timezone") from None

def engine_schedules(raw, clock, zone):
    # Only time/timezone may differ per engine; enabled and deadlines stay common.
    if raw is None: raw={}
    if not isinstance(raw,dict) or set(raw)-set(ENGINES):
        raise ConfigError("daily.engine_schedules: mapping keyed by supported engine required")
    result={}
    for engine in sorted(raw):
        entry=raw[engine]
        if entry is None: entry={}
        if not isinstance(entry,dict) or set(entry)-{"time","timezone"}:
            raise ConfigError("daily.engine_schedules."+engine+": only time/timezone may be overridden")
        timing(entry.get("time",clock),entry.get("timezone",zone),"daily.engine_schedules."+engine)
        if entry: result[engine]=dict(entry)
    return result

def schedule(cfg, engine):
    entry=cfg.get("engine_schedules",{}).get(engine,{})
    return {"time":entry.get("time",cfg["time"]),"timezone":entry.get("timezone",cfg["timezone"]),
            "source":{k:("engine" if k in entry else "common") for k in ("time","timezone")}}

def validate(document):
    raw=document.get("daily",{})
    if not isinstance(raw,dict): raise ConfigError("daily must be an object")
    known={"enabled","time","timezone","engine_schedules","image","targets","starting_deadline_seconds","active_deadline_seconds"}
    if set(raw)-known: raise ConfigError("unknown daily setting")
    cfg={"enabled":False,"time":"03:00","timezone":"Asia/Seoul","image":"","targets":[],
         "starting_deadline_seconds":300,"active_deadline_seconds":180,**raw}
    if type(cfg["enabled"]) is not bool: raise ConfigError("daily.enabled must be boolean")
    timing(cfg["time"],cfg["timezone"])
    cfg["engine_schedules"]=engine_schedules(cfg.get("engine_schedules"),cfg["time"],cfg["timezone"])
    integer(cfg["starting_deadline_seconds"],10,1800,"starting_deadline_seconds")
    integer(cfg["active_deadline_seconds"],30,900,"active_deadline_seconds")
    ns=document.get("deployment",{}).get("namespace","db-monitoring")
    cfg["namespace"]=name(ns,"namespace")
    if not isinstance(cfg["image"],str): raise ConfigError("daily.image must be a string")
    if cfg["image"] and not re.fullmatch(r"[a-zA-Z0-9./_:-]+@sha256:[0-9a-f]{64}",cfg["image"]):
        raise ConfigError("daily.image must be an immutable sha256 image digest")
    if not isinstance(cfg["targets"],list) or len(cfg["targets"])>100:
        raise ConfigError("daily.targets must be a list with at most 100 entries")
    ids=set(); endpoints=set(); targets=[]
    for raw_target in cfg["targets"]:
        if not isinstance(raw_target,dict): raise ConfigError("target must be an object")
        allowed={"id","engine","host","port","database","secret_name","exporter_deployment","timeout_seconds","tls","exporter_uid"}
        if set(raw_target)-allowed: raise ConfigError("unknown daily target setting")
        t=dict(raw_target)
        if "exporter_uid" in t and not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}",str(t["exporter_uid"])):
            raise ConfigError("exporter_uid must be a Kubernetes UID")
        for k in ("id","secret_name","exporter_deployment"): name(t.get(k),"target."+k)
        if t["id"] in ids: raise ConfigError("duplicate daily target id")
        ids.add(t["id"])
        if t.get("engine") not in ENGINES:
            raise ConfigError("unsupported daily engine")
        host=t.get("host")
        if not isinstance(host,str) or len(host)>253 or not host or not re.fullmatch(r"[A-Za-z0-9.:-]+",host):
            raise ConfigError("target.host must be a DNS name or IP address")
        if ":" in host:
            try: ipaddress.ip_address(host)
            except ValueError: raise ConfigError("invalid IPv6 host") from None
        elif any(not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?",part) for part in host.split(".")):
            raise ConfigError("invalid DNS host")
        integer(t.get("port"),1,65535,"target.port")
        db=t.get("database","")
        if not isinstance(db,str) or len(db)>128 or any(ord(c)<32 or c in ';{}"' for c in db):
            raise ConfigError("invalid target.database")
        if t["engine"]!="redis" and not db: raise ConfigError("target.database required")
        if t["engine"]=="oracle" and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._$-]{0,127}",db):
            raise ConfigError("invalid Oracle service name")
        t["database"]=db
        key=(t["engine"],host.lower(),t["port"],db)
        if key in endpoints: raise ConfigError("duplicate daily DB endpoint")
        endpoints.add(key)
        t["timeout_seconds"]=integer(t.get("timeout_seconds",20),1,60,"target.timeout_seconds")
        tls=t.get("tls",{})
        if not isinstance(tls,dict) or set(tls)-{"ca_file"}: raise ConfigError("TLS verification cannot be disabled")
        if tls.get("ca_file") not in (None,"/credentials/ca.crt"):
            raise ConfigError("TLS CA must be mounted from credential Secret at /credentials/ca.crt")
        if t["engine"]=="sqlserver" and tls.get("ca_file"):
            raise ConfigError("SQL Server uses the image system CA store; per-target ca_file is unsupported")
        t["tls"]=tls
        targets.append(t)
    cfg["targets"]=targets
    if cfg["enabled"] and (not cfg["image"] or not targets):
        raise ConfigError("enabled daily collection requires image digest and explicit targets")
    return cfg

def resource_id(target):
    return "dbops-daily-"+hashlib.sha256(target["id"].encode()).hexdigest()[:20]

def fingerprint(target):
    identity={k:target[k] for k in ("id","engine","host","port","database","exporter_deployment")}
    return hashlib.sha256(json.dumps(identity,sort_keys=True).encode()).hexdigest()

def occurrence(local_date, clock, zone):
    (hour,minute),tz=timing(clock,zone)
    naive=datetime.combine(local_date,datetime.min.time()).replace(hour=hour,minute=minute)
    first=naive.replace(tzinfo=tz,fold=0)
    # Spring-forward nonexistent wall time is skipped; fall-back runs only first fold.
    if first.astimezone(timezone.utc).astimezone(tz).replace(tzinfo=None)!=naive: return None
    return first.astimezone(timezone.utc)

def due_date(now,cfg,engine=None):
    if now.tzinfo is None: raise ConfigError("aware datetime required")
    slot=schedule(cfg,engine)
    local=now.astimezone(ZoneInfo(slot["timezone"]))
    for date in (local.date(),local.date()-timedelta(days=1)):
        due=occurrence(date,slot["time"],slot["timezone"])
        if due is not None and 0 <= (now-due).total_seconds() <= cfg["starting_deadline_seconds"]:
            return date.isoformat()
    return None

def next_run(now,cfg,engine=None):
    if now.tzinfo is None: raise ConfigError("aware datetime required")
    slot=schedule(cfg,engine)
    local=now.astimezone(ZoneInfo(slot["timezone"]))
    for offset in range(370):
        candidate=occurrence(local.date()+timedelta(days=offset),slot["time"],slot["timezone"])
        if candidate is not None and candidate>now: return candidate
    raise ConfigError("could not resolve next daily occurrence")
