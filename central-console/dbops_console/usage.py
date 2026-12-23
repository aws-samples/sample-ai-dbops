"""Read-only, bounded usage queries. All network access must be explicitly enabled at startup."""
from datetime import datetime,timezone
import json
import math
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode,urlsplit
from urllib.request import Request,build_opener,HTTPSHandler,HTTPRedirectHandler
import ssl
from .errors import ConsoleError
QUERIES={
 "nodes_ready":("준비된 EKS 노드","대",'sum(kube_node_status_condition{condition="Ready",status="true"})'),
 "pods_running":("실행 중 Pod","개",'sum(kube_pod_status_phase{phase="Running"})'),
 "pods_pending":("대기 중 Pod","개",'sum(kube_pod_status_phase{phase="Pending"})'),
 "cpu_cores":("컨테이너 CPU 사용량","cores",'sum(rate(container_cpu_usage_seconds_total{container!="",container!="POD"}[5m]))'),
 "memory_bytes":("컨테이너 메모리 사용량","bytes",'sum(container_memory_working_set_bytes{container!="",container!="POD"})'),
 "scrape_failures":("수집 실패 대상","개",'sum(up == bool 0)'),
 "active_series":("Prometheus 활성 시계열","series",'sum(prometheus_tsdb_head_series)'),
 "remote_write_pending":("전송 대기 샘플","samples",'sum(prometheus_remote_storage_samples_pending)')}
COMPONENTS={"prometheus":("Prometheus",".*prometheus-server.*"),
            "grafana":("Grafana",".*grafana.*"),"adot":("ADOT 전송기",".*adot.*|.*otel.*"),
            "exporters":("DB Exporter",".*exporter.*"),"aiops":("AI DBOps 실행부",".*aiops.*|.*ai-agent.*"),
            "daily":("일 수집 작업",".*dbops-daily.*")}
for component,(label,pods) in COMPONENTS.items():
    QUERIES[component+"_cpu_cores"]=(label+" CPU","cores",'sum(rate(container_cpu_usage_seconds_total{container!="",container!="POD",pod=~"'+pods+'"}[5m]))')
    QUERIES[component+"_memory_bytes"]=(label+" 메모리","bytes",'sum(container_memory_working_set_bytes{container!="",container!="POD",pod=~"'+pods+'"})')

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):raise ConsoleError("redirect_refused","모니터링 URL 리디렉션은 허용하지 않습니다.")

def unavailable(note="운영 메트릭 연결 전입니다."):
    return {"status":"unavailable","updated_at":None,"note":note,"items":[]}

class Usage:
    def __init__(self,origin=None,enabled=False,transport=None):
        self.origin=origin;self.enabled=enabled;self.transport=transport
        if origin:
            p=urlsplit(origin)
            if p.scheme!="https" or not p.hostname or p.username or p.password or p.query or p.fragment:
                raise ConsoleError("invalid_metrics_origin","시작 옵션의 메트릭 주소는 인증정보 없는 HTTPS URL이어야 합니다.")
    def _fetch(self,query):
        if self.transport:return self.transport(query)
        opener=build_opener(NoRedirect(),HTTPSHandler(context=ssl.create_default_context()))
        request=Request(self.origin.rstrip("/")+"/api/v1/query?"+urlencode({"query":query,"timeout":"5s"}),headers={"Accept":"application/json"})
        with opener.open(request,timeout=8) as response:
            data=response.read(1024*1024+1)
            if len(data)>1024*1024:raise ValueError("too large")
            return json.loads(data)
    def read(self):
        if not self.enabled or not self.origin:return unavailable()
        timestamp=datetime.now(timezone.utc).isoformat()
        def one(entry):
            key,(label,unit,query)=entry
            row={"key":key,"label":label,"unit":unit,"source":"prometheus","updated_at":timestamp,"status":"unavailable","value":None}
            try:
                doc=self._fetch(query)
                if doc.get("status")!="success":raise ValueError()
                result=doc["data"]["result"]
                if len(result)!=1:raise ValueError()
                stamp,value=result[0]["value"];value=float(value);stamp=float(stamp)
                current=datetime.now(timezone.utc).timestamp()
                if not math.isfinite(value) or value<0 or not math.isfinite(stamp) or not -30<=current-stamp<=180:raise ValueError()
                row.update(status="ok",value=value)
            except Exception:row["note"]="미수집·오래된 값 또는 조회 실패"
            return row
        with ThreadPoolExecutor(max_workers=4) as pool:items=list(pool.map(one,QUERIES.items()))
        count=sum(x["status"]=="ok" for x in items)
        return {"status":"ok" if count==len(items) else "partial" if count else "unavailable","updated_at":timestamp,"items":items,
                "note":"관측한 모니터링 클러스터 범위. AWS 청구금액·Bedrock 토큰 사용량은 별도 비용 데이터 연결이 필요합니다."}
