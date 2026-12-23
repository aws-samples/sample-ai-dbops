"""Same-origin authenticated HTTP boundary. Loopback-only unless TLS is explicitly configured."""
import argparse
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import mimetypes
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import sys
import threading
from urllib.parse import urlsplit,parse_qs,unquote
from .auth import Auth,require
from .errors import ConsoleError
from .store import Store
MAX_BODY=1024*1024
CSP="default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; font-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
PEER_CSP=CSP.replace("style-src 'self'", "style-src 'self' 'unsafe-inline'").replace("img-src 'self'", "img-src 'self' data:").replace("font-src 'self'", "font-src 'self' data:")

class Server(ThreadingHTTPServer):
    daemon_threads=True
    allow_reuse_address=True
    request_queue_size=32
    def __init__(self,address,app,auth,web,origin,secure=False,federation=None):
        if federation is not None:
            from .federation import loopback_host
            if not loopback_host(address[0]):
                raise ConsoleError("federation_loopback_required","공통 인증 연결은 loopback 주소에서만 실행할 수 있습니다.")
        self.app,self.auth,self.web,self.origin,self.secure=app,auth,Path(web),origin,secure
        self.federation=federation
        self.slots=threading.BoundedSemaphore(24)
        super().__init__(address,Handler)
    def process_request(self,request,client_address):
        if not self.slots.acquire(blocking=False):request.close();return
        try:super().process_request(request,client_address)
        except BaseException:self.slots.release();raise
    def process_request_thread(self,request,address):
        try:super().process_request_thread(request,address)
        finally:self.slots.release()

class Handler(BaseHTTPRequestHandler):
    server_version="DBOpsConsole"
    sys_version=""
    protocol_version="HTTP/1.0"
    def setup(self):
        self.request.settimeout(15);super().setup()
    def log_message(self,*args):pass
    def send(self,status,body,content_type="application/json; charset=utf-8",cookie=None,location=None):
        if isinstance(body,(dict,list)):body=json.dumps(body,ensure_ascii=False,allow_nan=False).encode()
        elif isinstance(body,str):body=body.encode()
        self.send_response(status)
        for key,value in {"Content-Type":content_type,"Content-Length":str(len(body)),"Cache-Control":"no-store","X-Content-Type-Options":"nosniff","Referrer-Policy":"no-referrer","X-Frame-Options":"DENY","Content-Security-Policy":PEER_CSP if urlsplit(self.path).path.startswith("/peer") else CSP,"Permissions-Policy":"camera=(), microphone=(), geolocation=()"}.items():self.send_header(key,value)
        if self.server.secure:self.send_header("Strict-Transport-Security","max-age=31536000")
        if cookie:self.send_header("Set-Cookie",cookie)
        if location:self.send_header("Location",location)
        self.end_headers()
        if self.command!="HEAD":self.wfile.write(body)
    def error(self,exc):self.send(exc.status,{"error":{"code":exc.code,"message":exc.message}})
    def token(self):
        cookie=SimpleCookie()
        try:cookie.load(self.headers.get("Cookie",""))
        except Exception:return ""
        return cookie["dbops_session"].value if "dbops_session" in cookie else ""
    def cookie(self,token,clear=False):
        return "dbops_session="+token+"; Path=/; HttpOnly; SameSite=Strict; Max-Age="+("0" if clear else "3600")+("; Secure" if self.server.secure else "")
    def boundary(self,mutating=False):
        expected=urlsplit(self.server.origin)
        hosts=self.headers.get_all("Host",[])
        if len(hosts)!=1 or hosts[0].lower()!=expected.netloc.lower():raise ConsoleError("host_refused","등록된 관리 URL로 접속하세요.",403)
        if self.headers.get("Sec-Fetch-Site") in {"cross-site"}:raise ConsoleError("origin_refused","다른 사이트의 요청은 허용하지 않습니다.",403)
        origin=self.headers.get("Origin")
        if (mutating and origin!=self.server.origin) or (origin and origin!=self.server.origin):
            raise ConsoleError("origin_refused","요청 출처를 확인할 수 없습니다.",403)
        if self.server.federation is not None:
            self.federated_session=self.server.federation.session(self.headers,self.client_address)
    def session(self):
        if self.server.federation is not None:
            return self.federated_session
        return self.server.auth.session(self.token())
    def body(self):
        values=self.headers.get_all("Content-Length",[])
        if self.headers.get("Transfer-Encoding") or len(values)!=1 or not values[0].isdigit():
            raise ConsoleError("invalid_body","Content-Length가 지정된 JSON 요청이 필요합니다.",400)
        length=int(values[0])
        if length>MAX_BODY:raise ConsoleError("body_too_large","요청이 너무 큽니다.",413)
        if self.headers.get("Content-Type","").split(";")[0]!="application/json":raise ConsoleError("invalid_content_type","JSON 요청만 허용합니다.",415)
        raw=self.rfile.read(length)
        if len(raw)!=length:raise ConsoleError("invalid_body","요청이 중단되었습니다.")
        def unique(pairs):
            result={}
            for k,v in pairs:
                if k in result:raise ValueError("duplicate key")
                result[k]=v
            return result
        try:doc=json.loads(raw,object_pairs_hook=unique,parse_constant=lambda x:(_ for _ in ()).throw(ValueError()))
        except (ValueError,UnicodeDecodeError):raise ConsoleError("invalid_json","JSON 형식이 올바르지 않습니다.") from None
        if not isinstance(doc,dict):raise ConsoleError("invalid_json","JSON 객체가 필요합니다.")
        return doc
    def _get(self):
        self.boundary();parts=urlsplit(self.path);path=parts.path
        if path=="/peer" or path.startswith("/peer/"):
            root=self.server.app.repo/"central-console/peer-web/dist"
            relative=unquote(path[len("/peer/"):]) if path.startswith("/peer/") else ""
            relative=relative or "index.html"
            if "\\" in relative or ":" in relative or "\x00" in relative:
                raise ConsoleError("not_found","페이지를 찾을 수 없습니다.",404)
            target=(root/relative).resolve()
            if not target.is_relative_to(root.resolve()) or not target.is_file() or target.suffix not in {".html",".js",".css",".svg",".png",".ico",".woff",".woff2"}:
                raise ConsoleError("not_found","화면이 빌드되지 않았거나 없는 파일입니다.",404)
            kind={".js":"text/javascript; charset=utf-8",".css":"text/css; charset=utf-8",".html":"text/html; charset=utf-8"}.get(target.suffix,mimetypes.guess_type(target.name)[0] or "application/octet-stream")
            return self.send(200,target.read_bytes(),kind)
        if path in {"/","/index.html","/app.js","/styles.css"}:
            # 예전 기본 UI 는 쓰지 않는다. 중앙 관리 UI(peer-web, /peer/)로만 보낸다
            return self.send(302,b"",location="/peer/")
        session=self.session();user=session["user"];require(user,"read")
        if path=="/api/session":return self.send(200,{**session,"live_enabled":self.server.app.live_enabled})
        if path=="/api/state":return self.send(200,self.server.app.state(user))
        if path=="/api/action-reports" or path.startswith("/api/action-reports/"):
            if parts.query:raise ConsoleError("invalid_query","리포트 조회는 임의 질의를 받지 않습니다.")
            from .action_reports import ActionReports
            reports=getattr(self.server.app,"action_reports",None) or ActionReports()
            return self.send(200,reports.list() if path=="/api/action-reports" else reports.read(path[len("/api/action-reports/"):]))
        if path=="/api/settings-changes":
            if parts.query:raise ConsoleError("invalid_query","변경 이력은 임의 질의를 받지 않습니다.")
            return self.send(200,{"items":self.server.app.store.changes()})
        if path=="/api/audit":
            if parts.query:raise ConsoleError("invalid_query","감사 기록은 임의 질의를 받지 않습니다.")
            return self.send(200,{"items":self.server.app.store.audits()})
        if path=="/api/config":
            from .settings import variant
            from . import binding
            return self.send(200,{"account":self.server.app.repo.name,"region":"중앙 관리","caller":user["name"],"managed_source":{"name":self.server.app.repo.name,"variant":variant(self.server.app.repo),"scope":"configured_repository","note":"현재 관리 작업공간의 구성 파일을 조회·변경합니다. 설치 콘솔에서 생성한 모든 클러스터에 자동 적용하지 않습니다.",**binding.describe(self.server.app.repo)},"publish":{"enabled":self.server.app.live_writes_enabled,"workspace":str(self.server.app.repo),"kubeconfig":os.environ.get("KUBECONFIG") or None},"connection":{"source":os.environ.get("DBOPS_CENTRAL_CONNECTION_SOURCE") or None,"note":os.environ.get("DBOPS_CENTRAL_CONNECTION_NOTE") or None},"lab_enabled":False,"settings_enabled":True,"target_observation_enabled":self.server.app.live_enabled and getattr(self.server.app,"target_observer",None) is not None,"network_check_enabled":self.server.app.live_enabled and getattr(self.server.app,"network_probe_backend",None) is not None,"variant":variant(self.server.app.repo),"live_enabled":self.server.app.live_enabled,"live_writes_enabled":self.server.app.live_writes_enabled,"incidents_enabled":getattr(self.server.app,"peer_backend",None) is not None,"peer_status":self.server.app.peer_backend.status() if getattr(self.server.app,"peer_backend",None) else {"state":"disabled"}})
        if path in {"/api/environment","/api/policies","/api/scripts","/api/ai-thresholds","/api/script-registration","/api/redis-script-registration"}:
            if parts.query:raise ConsoleError("invalid_query","설정 조회는 임의 질의를 받지 않습니다.")
            from . import ai_bridge,custom_scripts
            with self.server.app.store.transaction() as db:
                revision=self.server.app.store.revision(db)
                if path=="/api/redis-script-registration":
                    from . import redis_registration
                    data=self.server.app.checked(redis_registration.read,self.server.app.repo)
                elif path=="/api/script-registration":
                    from . import script_registration
                    data=self.server.app.checked(script_registration.read,self.server.app.repo)
                elif path=="/api/ai-thresholds":
                    from . import ai_thresholds
                    data=self.server.app.checked(ai_thresholds.read,self.server.app.repo)
                    data["runtime"]=ai_thresholds.runtime_status(getattr(self.server.app,"ai_trigger_status_file",None))
                elif path=="/api/environment":
                    from . import environment,binding,engine_monitoring
                    data=self.server.app.checked(environment.read,self.server.app.repo)
                    data=self.server.app.checked(engine_monitoring.annotate,self.server.app.repo,data,observation=self.server.app._target_observation)
                    data=binding.annotate_environment(self.server.app.repo,data)
                elif path=="/api/policies":data={"items":self.server.app.checked(ai_bridge.policy_sections,self.server.app.repo),"runtime":ai_bridge.runtime_requirements(self.server.app.repo)}
                else:data={"items":self.server.app.checked(custom_scripts.catalog,self.server.app.repo)}
            return self.send(200,{"revision":revision,"data":data})
        if path=="/api/ai-thresholds/status":
            # 트리거 관리자가 쓴 상태 파일만 읽는다(AWS 호출 없음). 화면이 주기적으로 부른다.
            if parts.query:raise ConsoleError("invalid_query","상태 조회는 임의 질의를 받지 않습니다.")
            from . import ai_thresholds
            return self.send(200,{"runtime":ai_thresholds.runtime_status(getattr(self.server.app,"ai_trigger_status_file",None))})
        if path=="/api/activity-policies":
            if parts.query:raise ConsoleError("invalid_query","항목별 정책 조회는 임의 질의를 받지 않습니다.")
            return self.send(200,self.server.app.activity_policies(user))
        if path=="/api/daily-reporting":
            if parts.query:raise ConsoleError("invalid_query","일일 리포트 설정 조회는 임의 질의를 받지 않습니다.")
            return self.send(200,self.server.app.daily_reporting(user))
        if path=="/api/target-inventory":
            if parts.query:raise ConsoleError("invalid_query","대상 조회는 임의 질의를 받지 않습니다.")
            return self.send(200,self.server.app.target_inventory(user))
        if path=="/api/platform-health":
            if parts.query:raise ConsoleError("invalid_query","관리 상태 조회는 임의 질의를 받지 않습니다.")
            return self.send(200,self.server.app.platform_health(user))
        if path=="/api/activities":return self.send(200,self.server.app.activities(user))
        activity=re.fullmatch(r"/api/activities/([A-Za-z0-9_-]{1,100})",path)
        if activity:return self.send(200,self.server.app.activity(user,activity[1]))
        if path=="/api/diagnoses":return self.send(200,self.server.app.diagnosis_state(user))
        if path=="/api/execution-approvals":return self.send(200,self.server.app.execution_approvals(user))
        match=re.fullmatch(r"/api/changes/([0-9a-f]{32})",path)
        if match:return self.send(200,{"change":self.server.app.get_change(user,match[1])})
        if path=="/api/dashboard-link":
            query=parse_qs(parts.query)
            return self.send(200,self.server.app.dashboard_link(user,query))
        from .peer_incidents import PeerIncidents
        peer=getattr(self.server.app,"peer_backend",None) or PeerIncidents(self.server.app.repo)
        return self.send(200,peer.dispatch_get(path,parse_qs(parts.query,keep_blank_values=True),user))
    def _post(self):
        self.boundary(mutating=True);path=urlsplit(self.path).path;doc=self.body()
        if self.server.federation is not None and path in {"/api/login","/api/logout"}:
            raise ConsoleError("unified_login_required","공통 콘솔에서 로그인 또는 로그아웃하세요.",405)
        if path=="/api/login":
            if set(doc)!={"username","password"}:raise ConsoleError("invalid_login","사용자 이름과 비밀번호가 필요합니다.")
            token,result=self.server.auth.login(doc["username"],doc["password"],self.client_address[0])
            return self.send(200,{**result,"live_enabled":self.server.app.live_enabled},cookie=self.cookie(token))
        token=self.token();session=self.session();user=session["user"]
        csrf=self.headers.get_all("X-CSRF-Token",[])
        if len(csrf)!=1 or not secrets.compare_digest(csrf[0],session["csrf_token"]):raise ConsoleError("csrf_refused","요청 보안 토큰이 올바르지 않습니다.",403)
        if path=="/api/diagnoses":
            return self.send(200,{"diagnosis":self.server.app.diagnose(user,doc)})
        if path=="/api/logout":
            self.server.auth.logout(token);return self.send(200,{"status":"logged_out"},cookie=self.cookie("",True))
        if path=="/api/changes":
            require(user,"draft");return self.send(201,{"change":self.server.app.draft(user,doc)})
        match=re.fullmatch(r"/api/changes/([0-9a-f]{32})/(approve|apply|rollback|deploy)",path)
        if match:
            action=match[2];require(user,"draft" if action=="rollback" else "apply" if action=="deploy" else action)
            return self.send(200,{"change":getattr(self.server.app,action)(user,match[1],doc)})
        match=re.fullmatch(r"/api/execution-approvals/([^/]{1,600})/(approve|deny)",path)
        if match:
            require(user,"approve");identifier=unquote(match[1])
            if not re.fullmatch(r"[A-Za-z0-9_.:#@\-]{1,200}",identifier):raise ConsoleError("invalid_approval","승인 요청 ID 형식이 올바르지 않습니다.")
            return self.send(200,{"approval":self.server.app.execution_decision(user,identifier,match[2],doc)})
        if path=="/api/network-check":
            if urlsplit(self.path).query:raise ConsoleError("invalid_query","연결 점검은 임의 질의를 받지 않습니다.")
            return self.send(200,self.server.app.network_check(user,doc))
        if path=="/api/target-inventory/refresh":
            return self.send(200,self.server.app.refresh_targets(user,doc))
        if path=="/api/refresh":
            require(user,"refresh");return self.send(200,self.server.app.refresh(user,doc))
        from .peer_incidents import PeerIncidents,SseBody,POST_ROUTES
        permission=next((perm for _,pattern,perm,_,_ in POST_ROUTES if pattern.fullmatch(path)),None)
        if permission is None:raise ConsoleError("not_found","페이지를 찾을 수 없습니다.",404)
        require(user,permission)
        peer=getattr(self.server.app,"peer_backend",None) or PeerIncidents(self.server.app.repo)
        with self.server.app.store.transaction() as db:
            self.server.app.store.audit(db,user["name"],"peer_request_received",{"path":path,"submitted_fields":sorted(doc)})
        try:
            result=peer.dispatch_post(path,doc,user)
        except Exception:
            with self.server.app.store.transaction() as db:self.server.app.store.audit(db,user["name"],"peer_request_unconfirmed",{"path":path})
            raise
        with self.server.app.store.transaction() as db:self.server.app.store.audit(db,user["name"],"peer_request_returned",{"path":path,"note":"응답 수신은 DB 조치 완료 증거가 아닙니다."})
        if isinstance(result,SseBody):return self.send(200,result.data,result.content_type)
        return self.send(peer.status_for(path,"POST"),result)
    def execute(self,fn):
        try:fn()
        except ConsoleError as exc:self.error(exc)
        except (BrokenPipeError,ConnectionResetError,TimeoutError):pass
        except Exception:self.error(ConsoleError("operation_failed","요청 처리에 실패했습니다. 서버 상태와 설정을 확인하세요.",500))
    def do_GET(self):self.execute(self._get)
    def do_HEAD(self):self.execute(self._get)
    def do_POST(self):self.execute(self._post)
    def do_OPTIONS(self):self.error(ConsoleError("method_not_allowed","허용되지 않은 요청 방식입니다.",405))
    do_PUT=do_OPTIONS
    do_DELETE=do_OPTIONS
    do_PATCH=do_OPTIONS

def assert_health_matches_diagnosis(health,diagnosis):
    """상태 화면과 수동 진단이 같은 저장소를 보는지 확인한다(둘 다 구성된 경우만).

    설치기가 만드는 조합은 이미 한 선택에서 나오지만, 콘솔을 직접 실행하는 경로에는 검증이
    없었다. 같은 화면의 두 숫자가 다른 백엔드/워크스페이스/Prometheus 에서 오면 비교가
    거짓이 되므로 기동을 멈춘다(추측으로 한쪽을 맞추지 않는다).
    """
    if health is None or diagnosis is None:return
    config=getattr(diagnosis,"config",None)
    backend=getattr(config,"metrics_backend",None)
    if backend is None:return
    if backend=="managed":
        if health.endpoint_kind!="amp_query":
            raise ConsoleError("health_backend_mismatch","진단은 AMP(managed) 인데 상태 조회는 클러스터 내 Prometheus 로 지정됐습니다.")
        if (str(config.amp_workspace_id or ""),str(config.region or ""))!=(str(health.workspace_id or ""),str(health.region or "")):
            raise ConsoleError("health_backend_mismatch","진단과 상태 조회의 AMP 워크스페이스/리전이 다릅니다(같은 계정이어도 다른 저장소입니다).")
        return
    if health.endpoint_kind!="eks_prometheus":
        raise ConsoleError("health_backend_mismatch","진단은 클러스터 내 Prometheus(eks) 인데 상태 조회는 AMP 워크스페이스로 지정됐습니다.")
    if (str(config.prometheus_namespace or ""),str(config.prometheus_service or ""),int(config.prometheus_port or 0))!=(
            str(health.prometheus_namespace or ""),str(health.prometheus_service or ""),int(health.prometheus_port or 0)):
        raise ConsoleError("health_backend_mismatch","진단과 상태 조회의 Prometheus 네임스페이스/서비스/포트가 다릅니다.")


def main(argv=None):
    parser=argparse.ArgumentParser(description="DBOps central console, loopback and local-only by default")
    parser.add_argument("command",choices=["serve","init-user","recover","acknowledge-deploy"])
    parser.add_argument("--repo",type=Path,default=Path(__file__).resolve().parents[2])
    parser.add_argument("--state-dir",type=Path,required=True)
    parser.add_argument("--host",default="127.0.0.1");parser.add_argument("--port",type=int,default=8765)
    parser.add_argument("--origin");parser.add_argument("--tls-cert");parser.add_argument("--tls-key")
    parser.add_argument("--username");parser.add_argument("--password-env",default="DBOPS_CONSOLE_INIT_PASSWORD")
    parser.add_argument("--role",choices=["viewer","editor","approver","admin"],default="admin")
    parser.add_argument("--reason");parser.add_argument("--change-id");parser.add_argument("--enable-live",action="store_true")
    parser.add_argument("--require-independent-approval",action="store_true",help="구성 변경 작성자와 승인자 분리 강제(기본값: 동일인 승인 경고·감사 기록)")
    parser.add_argument("--metrics-origin")
    parser.add_argument("--health-region");parser.add_argument("--health-workspace-id");parser.add_argument("--health-cluster-name")
    parser.add_argument("--health-prometheus-namespace",help="클러스터 안 Prometheus 로 상태를 읽을 때의 네임스페이스(워크스페이스 ID 와 동시 지정 불가)")
    # 기본값을 argparse 에 두지 않는다 — '명시했는지' 를 구분해야 부분 지정을 거부할 수 있다.
    parser.add_argument("--health-prometheus-service",help="클러스터 안 Prometheus Service 이름(네임스페이스와 함께만, 기본 prometheus-server)")
    parser.add_argument("--health-prometheus-port",type=int,help="클러스터 안 Prometheus Service 포트(네임스페이스와 함께만, 기본 80)")
    parser.add_argument("--health-prometheus-local-port",type=int,help="관리자가 같은 Service로 연 127.0.0.1 포트 포워드의 포트(1024~65535, 네임스페이스와 함께만)")
    parser.add_argument("--health-prometheus-single-cluster",action="store_true",help="확인된 단일 클러스터 로컬 연결에서 cluster 라벨 없는 계열만 조회(로컬 포트 필수)")
    parser.add_argument("--diagnosis-config",type=Path,help="서버 관리자가 지정한 AMP/Bedrock/대상 설정 JSON")
    parser.add_argument("--execution-region");parser.add_argument("--approval-table");parser.add_argument("--journal-log-group")
    parser.add_argument("--enable-live-writes",action="store_true")
    parser.add_argument("--peer-incidents",action="store_true",help="기존 피어 인시던트 백엔드 연결. --enable-live 필수, 첫 요청까지 AWS 연결하지 않음")
    parser.add_argument("--action-report-dir",type=Path,help="실행기와 명시적으로 공유한 로컬 사후 리포트 폴더(읽기 전용)")
    parser.add_argument("--ai-trigger-status-file",type=Path,help="콘솔 호스트의 임계치 트리거 관리자가 쓰는 상태 파일(읽기 전용)")
    parser.add_argument("--federation-secret-file",type=Path,help="공통 콘솔 BFF와 공유하는 실행 사용자 소유 0600 파일. 명시적 loopback 주소만 허용")
    args=parser.parse_args(argv)
    try:
        repo=args.repo.resolve()
        if not (repo/"custom-metrics/monitoring-config.yaml").is_file():raise ConsoleError("invalid_repo","플랫폼 저장소를 지정하세요.")
        store=Store(args.state_dir/"console.sqlite3",repo,require_independent_approval=args.require_independent_approval);auth=Auth(store)
        if args.command=="init-user":
            password=os.environ.get(args.password_env)
            if not password:raise ConsoleError("missing_password","지정한 환경변수에 초기 비밀번호를 설정하세요.")
            auth.add_user(args.username,password,args.role);print(json.dumps({"status":"user_created","username":args.username}));return 0
        if args.command=="acknowledge-deploy":
            print(json.dumps(store.acknowledge_deploy(args.change_id,"local-operator",args.reason),ensure_ascii=False));return 0
        if args.command=="recover":
            print(json.dumps(store.recover(args.change_id,"local-operator"),ensure_ascii=False));return 0
        try:loopback=ipaddress.ip_address(args.host).is_loopback
        except ValueError:loopback=args.host=="localhost"
        secure=bool(args.tls_cert and args.tls_key)
        federation=None
        if args.federation_secret_file is not None:
            from .federation import Federation,loopback_host
            if not loopback_host(args.host):
                raise ConsoleError("federation_loopback_required","공통 인증 연결은 loopback 주소에서만 실행할 수 있습니다.")
            federation=Federation(args.federation_secret_file)
        if not loopback and not secure:raise ConsoleError("tls_required","외부 접속에는 TLS 인증서와 개인 키가 필요합니다.")
        if bool(args.tls_cert)!=bool(args.tls_key):raise ConsoleError("tls_required","인증서와 개인 키를 함께 지정하세요.")
        origin=args.origin or ("https" if secure else "http")+"://"+args.host+":"+str(args.port)
        parts=urlsplit(origin)
        if parts.scheme!=("https" if secure else "http") or not parts.hostname or parts.username or parts.password or parts.path or parts.query or parts.fragment:
            raise ConsoleError("invalid_origin","스킴·호스트·포트만 포함한 관리 URL이 필요합니다.")
        if federation is None:
            with store.transaction() as db:
                if not db.execute("SELECT 1 FROM users WHERE role='admin'").fetchone():raise ConsoleError("no_admin","init-user로 관리자 계정을 먼저 생성하세요.")
        from .service import Service
        if args.enable_live_writes and not args.enable_live:raise ConsoleError("live_option_required","운영 반영에는 --enable-live 와 --enable-live-writes 가 모두 필요합니다.")
        runner=None
        if args.enable_live_writes:
            from .worker import Runner
            runner=Runner(repo)
        execution_reader=None;reader=None
        if args.execution_region:
            if not args.enable_live:raise ConsoleError("live_option_required","실행 기록 조회에는 --enable-live 가 필요합니다.")
            from .ai_bridge import create_execution_reader
            reader=create_execution_reader(repo,enable_live=True,region=args.execution_region,approval_table=args.approval_table,journal_log_group=args.journal_log_group)
            execution_reader=reader.executions
        diagnosis_backend=None
        if args.diagnosis_config:
            if not args.enable_live:raise ConsoleError("live_option_required","진단 연결에는 --enable-live가 필요합니다.")
            from .diagnosis import DiagnosisService,DiagnosisError
            try:
                if args.diagnosis_config.stat().st_size>262144:raise ValueError("config size")
                diagnosis_backend=DiagnosisService(json.loads(args.diagnosis_config.read_text(encoding="utf-8")))
            except (OSError,ValueError,DiagnosisError):
                raise ConsoleError("invalid_diagnosis_config","진단 설정 파일의 형식과 대상을 확인하세요.") from None
        health_backend=None
        if args.health_workspace_id and args.health_prometheus_namespace:
            raise ConsoleError("invalid_health_config","상태 조회 출처는 워크스페이스 ID 와 클러스터 내 Prometheus 중 하나만 지정하세요.")
        # 부분 지정 거부: 네임스페이스 없이 service/port 만 주면 이전 판은 조용히 무시했다.
        if not args.health_prometheus_namespace and (args.health_prometheus_service or args.health_prometheus_port is not None or args.health_prometheus_local_port is not None):
            raise ConsoleError("invalid_health_config","--health-prometheus-service/--health-prometheus-port/--health-prometheus-local-port 는 --health-prometheus-namespace 와 함께만 지정할 수 있습니다.")
        if args.health_prometheus_local_port is not None and not 1024<=args.health_prometheus_local_port<=65535:
            raise ConsoleError("invalid_health_config","--health-prometheus-local-port 는 1024~65535 정수여야 합니다.")
        if args.health_prometheus_single_cluster and (not args.health_prometheus_namespace or args.health_prometheus_local_port is None):
            raise ConsoleError("invalid_health_config","--health-prometheus-single-cluster 는 명시적인 Prometheus 네임스페이스와 로컬 포트가 필요합니다.")
        health_source=args.health_workspace_id or args.health_prometheus_namespace
        health_values=(args.health_region,health_source,args.health_cluster_name)
        if any(health_values):
            if not all(health_values):raise ConsoleError("invalid_health_config","상태 조회 리전·클러스터와 출처(워크스페이스 ID 또는 Prometheus 네임스페이스)를 모두 지정하세요.")
            if not args.enable_live:raise ConsoleError("live_option_required","관리 상태 조회에는 --enable-live가 필요합니다.")
            from .platform_health import Health
            health_backend=Health(region=args.health_region,workspace_id=args.health_workspace_id,cluster_name=args.health_cluster_name,
                                  prometheus_namespace=args.health_prometheus_namespace,
                                  prometheus_service=args.health_prometheus_service or "prometheus-server",
                                  prometheus_port=args.health_prometheus_port if args.health_prometheus_port is not None else 80,
                                  prometheus_local_port=args.health_prometheus_local_port,
                                  prometheus_single_cluster=args.health_prometheus_single_cluster,
                                  enabled=True)
        assert_health_matches_diagnosis(health_backend,diagnosis_backend)
        app=Service(repo,store,health_backend=health_backend,diagnosis_backend=diagnosis_backend,live_enabled=args.enable_live,metrics_origin=args.metrics_origin,execution_reader=execution_reader,live_writes_enabled=args.enable_live_writes,runner=runner,execution_backend=reader)
        from .action_reports import ActionReports
        app.action_reports=ActionReports(args.action_report_dir)
        app.ai_trigger_status_file=args.ai_trigger_status_file
        if health_backend is not None:
            from .target_inventory import Observer
            app.target_observer=Observer(health_backend)
        if args.peer_incidents:
            if not args.enable_live:raise ConsoleError("live_option_required","피어 인시던트 연결에는 --enable-live가 필요합니다.")
            from .peer_incidents import PeerIncidents
            app.peer_backend=PeerIncidents(repo,enable_live=True,enable_live_writes=args.enable_live_writes)
        server=Server((args.host,args.port),app,auth,repo/"central-console/web",origin,secure,federation=federation)
        if secure:
            ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);ctx.minimum_version=ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(args.tls_cert,args.tls_key);server.socket=ctx.wrap_socket(server.socket,server_side=True)
        print(json.dumps({"status":"listening","url":origin,"live_enabled":args.enable_live}),flush=True)
        try:server.serve_forever()
        except KeyboardInterrupt:pass
        finally:server.server_close()
        return 0
    except ConsoleError as exc:
        print(json.dumps({"error":{"code":exc.code,"message":exc.message}},ensure_ascii=False),file=sys.stderr);return 2

if __name__=="__main__":sys.exit(main())
