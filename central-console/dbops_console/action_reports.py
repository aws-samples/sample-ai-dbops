"""Bounded read-only access to explicitly configured local action reports."""
import json
import os
from pathlib import Path
import re
from .errors import ConsoleError

SCHEMA = "aiops.action_report/v1"
MAX_BYTES = 262144
MAX_FILES = 1000
ID = re.compile(r"^[0-9a-f]{32}$")
SECRET = re.compile(r"(secret|password|passwd|token|credential|api.?key)",re.I)

def redact(value,depth=0):
    if depth>6:return "<depth-limit>"
    if isinstance(value,dict):return {str(k)[:100]:"<redacted>" if SECRET.search(str(k)) else redact(v,depth+1) for k,v in list(value.items())[:100]}
    if isinstance(value,list):return [redact(v,depth+1) for v in value[:100]]
    if isinstance(value,str):
        value=re.sub(r"(?:AKIA|ASIA)[A-Z0-9]{16}","<redacted-access-key>",value)
        value=re.sub(r"(?i)(password|passwd|secret|token|credential|api[_-]?key)\s*[=:]\s*[^\s,;]+",r"\1=<redacted>",value)
        value=re.sub(r"(://)[^/@\s]+:[^/@\s]+@",r"\1<redacted>@",value)
        return value[:2000]
    if isinstance(value,(bool,int)) or value is None:return value
    if isinstance(value,float):
        import math
        return value if math.isfinite(value) else None
    return "<unsupported>"

S3_ENV="DBOPS_ACTION_REPORT_S3"
S3_URI=re.compile(r"^s3://([a-z0-9][a-z0-9.-]{1,61}[a-z0-9])/((?:[A-Za-z0-9._=@-]+/)*)$")

class ActionReports:
    """로컬 폴더 또는 S3 접두사(실행기의 AIOPS_ACTION_REPORT_S3 미러)의 리포트를 읽기 전용으로 보여준다.

    S3 는 s3_uri 인자 또는 DBOPS_ACTION_REPORT_S3 가 있을 때만 쓴다. 둘 다 없으면 not_connected.
    """
    def __init__(self,directory=None,s3_uri=None,s3_client=None):
        self.directory=Path(directory).resolve() if directory else None
        uri=(s3_uri if s3_uri is not None else os.environ.get(S3_ENV) or "").strip()
        match=S3_URI.fullmatch(uri) if uri else None
        self.s3_invalid=bool(uri) and match is None
        self.bucket,self.prefix=(match.group(1),match.group(2)) if match else (None,None)
        self._s3=s3_client
    def s3_client(self):
        if self._s3 is None:
            import boto3
            from botocore.config import Config
            self._s3=boto3.client("s3",config=Config(connect_timeout=3,read_timeout=5,retries={"max_attempts":1}))
        return self._s3
    def status(self):
        if self.bucket:state,source="configured","s3_action_reports"
        elif self.s3_invalid:state,source="invalid","s3_action_reports"
        else:state,source=("configured" if self.directory else "not_connected"),"local_action_reports"
        note="실행기가 복사한 S3 리포트 경로의 기록만 읽습니다. 원격 실행기·DB 해결 상태는 추정하지 않습니다." if self.bucket else "실행기와 공유한 리포트 폴더의 기록만 읽습니다. 실행기가 이 폴더/S3 에 쓰지 않으면 목록은 비어 있으며 실행이 없었다는 뜻이 아닙니다. 원격 실행기·DB 해결 상태는 추정하지 않습니다."
        if self.s3_invalid:note="사후 리포트 저장소 주소 형식이 올바르지 않아 S3 리포트를 읽지 않습니다(s3://버킷/접두사/)."
        return {"state":state,"source":source,"runtime_verified":False,"note":note}
    def _s3_list(self):
        items=[];unreadable=0;token=None;seen=0
        try:
            while True:
                args={"Bucket":self.bucket,"Prefix":self.prefix,"MaxKeys":1000}
                if token:args["ContinuationToken"]=token
                page=self.s3_client().list_objects_v2(**args)
                for obj in page.get("Contents") or []:
                    name=str(obj.get("Key",""))[len(self.prefix):]
                    if not name.endswith(".json") or not ID.fullmatch(name[:-5]):continue
                    seen+=1
                    if seen>MAX_FILES:return items,unreadable,True
                    try:doc=self._s3_doc(name[:-5])
                    except ConsoleError:unreadable+=1;continue
                    items.append(doc)
                if not page.get("IsTruncated"):return items,unreadable,False
                token=page.get("NextContinuationToken")
        except ConsoleError:raise
        except Exception:raise ConsoleError("reports_unavailable","S3 리포트 목록에 접근할 수 없습니다(읽기 권한·버킷을 확인하세요).",503) from None
    def _s3_doc(self,identifier):
        try:
            body=self.s3_client().get_object(Bucket=self.bucket,Key=self.prefix+identifier+".json")["Body"].read(MAX_BYTES+1)
            if len(body)>MAX_BYTES:raise ValueError()
            doc=json.loads(body)
            if not isinstance(doc,dict) or doc.get("schema")!=SCHEMA or doc.get("report_id")!=identifier:raise ValueError()
            return redact(doc)
        except Exception as error:
            if getattr(error,"response",{}).get("Error",{}).get("Code") in ("NoSuchKey","404"):raise ConsoleError("report_not_found","리포트를 찾을 수 없습니다.",404) from None
            raise ConsoleError("report_unreadable","리포트 파일의 형식·크기·접근 권한을 확인하세요.",503) from None
    def root(self):
        if self.directory is None:raise ConsoleError("reports_not_connected","실행기의 리포트 폴더가 연결되지 않았습니다.",503)
        if not self.directory.is_dir():raise ConsoleError("reports_unavailable","설정한 리포트 폴더를 읽을 수 없습니다.",503)
        return self.directory
    def _read(self,path,identifier):
        try:
            if path.is_symlink() or path.resolve().parent!=self.root():raise ValueError()
            if path.stat().st_size>MAX_BYTES:raise ValueError()
            with path.open("rb") as f:raw=f.read(MAX_BYTES+1)
            if len(raw)>MAX_BYTES:raise ValueError()
            doc=json.loads(raw)
            if not isinstance(doc,dict) or doc.get("schema")!=SCHEMA or doc.get("report_id")!=identifier:raise ValueError()
            return redact(doc)
        except (OSError,ValueError,UnicodeError):raise ConsoleError("report_unreadable","리포트 파일의 형식·크기·접근 권한을 확인하세요.",503) from None
    def read(self,identifier):
        if not ID.fullmatch(identifier):raise ConsoleError("invalid_report_id","리포트 ID 형식이 올바르지 않습니다.",400)
        if self.bucket:return {"report":self._s3_doc(identifier),"source":self.status()}
        path=self.root()/(identifier+".json")
        if not path.exists():raise ConsoleError("report_not_found","리포트를 찾을 수 없습니다.",404)
        return {"report":self._read(path,identifier),"source":self.status()}
    def list(self):
        if self.s3_invalid and not self.directory:raise ConsoleError("reports_not_connected","S3 리포트 주소 형식이 올바르지 않습니다.",503)
        if self.bucket:
            docs,unreadable,truncated=self._s3_list()
            keys=("report_id","engine","action","target","status","complete","opened_at","closed_at","verification")
            items=[{k:d.get(k) for k in keys} for d in docs]
            items.sort(key=lambda r:str(r.get("opened_at") or ""),reverse=True)
            return {"items":items[:100],"unreadable":unreadable,"truncated":truncated or len(items)>100,"source":self.status()}
        root=self.root();items=[];unreadable=0;count=0;truncated=False
        try:
            for p in root.iterdir():
                if not p.name.endswith(".json") or not ID.fullmatch(p.stem):continue
                count+=1
                if count>MAX_FILES:truncated=True;break
                try:doc=self._read(p,p.stem)
                except ConsoleError:unreadable+=1;continue
                keys=("report_id","engine","action","target","status","complete","opened_at","closed_at","verification")
                items.append({k:doc.get(k) for k in keys})
        except OSError:raise ConsoleError("reports_unavailable","리포트 목록에 접근할 수 없습니다.",503) from None
        items.sort(key=lambda r:str(r.get("opened_at") or ""),reverse=True)
        return {"items":items[:100],"unreadable":unreadable,"truncated":truncated or len(items)>100,"source":self.status()}
