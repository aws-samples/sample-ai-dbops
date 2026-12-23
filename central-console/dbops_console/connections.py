"""Explicitly configured links only. No guessed AWS resource URLs, credentials or redirects."""
import json
import re
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
from .errors import ConsoleError
from .store import safe_path
PATH="central-console/connections.json"
DEFAULT={"grafana_url":"","grafana_dashboards":[],"aws_region":"ap-northeast-2","agentcore_url":"","cloudwatch_url":"","prometheus_url":""}

def checked_url(value, aws=False):
    if not isinstance(value,str) or len(value)>2048 or any(ord(c)<=32 for c in value) or "\\" in value:
        raise ConsoleError("invalid_url","올바른 HTTPS URL을 입력하세요.")
    if not value:return ""
    try:parts=urlsplit(value);port=parts.port
    except ValueError:raise ConsoleError("invalid_url","잘못된 URL입니다.") from None
    if parts.scheme!="https" or not parts.hostname or parts.username or parts.password or port not in (None,443):
        raise ConsoleError("invalid_url","인증정보 없는 HTTPS 기본 포트 URL만 허용합니다.")
    if aws and not (parts.hostname=="console.aws.amazon.com" or parts.hostname.endswith(".console.aws.amazon.com")):
        raise ConsoleError("invalid_aws_url","AWS 콘솔 도메인의 URL이 필요합니다.")
    if any(k.lower() in {"token","apikey","api_key","password","secret","x-amz-signature","authorization"} for k,v in parse_qsl(parts.query)):
        raise ConsoleError("url_credentials","URL에 인증정보를 넣을 수 없습니다.")
    return value

def validate(payload):
    if not isinstance(payload,dict) or set(payload)-set(DEFAULT):raise ConsoleError("invalid_connections","지원하지 않는 연결 설정입니다.")
    result={**DEFAULT,**payload}
    for key in ("grafana_url","agentcore_url","cloudwatch_url","prometheus_url"):
        result[key]=checked_url(result[key],aws=key in {"agentcore_url","cloudwatch_url"})
    if not isinstance(result["aws_region"],str) or not re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-\d",result["aws_region"]):
        raise ConsoleError("invalid_region","AWS 리전 형식이 올바르지 않습니다.")
    if not isinstance(result["grafana_dashboards"],list) or len(result["grafana_dashboards"])>100:
        raise ConsoleError("invalid_dashboards","대시보드는 최대 100개입니다.")
    rows=[]
    for row in result["grafana_dashboards"]:
        if not isinstance(row,dict) or set(row)-{"title","url","db_variable"}:raise ConsoleError("invalid_dashboard","대시보드 형식이 올바르지 않습니다.")
        title=row.get("title");url=checked_url(row.get("url"));variable=row.get("db_variable","var-instance")
        if not isinstance(title,str) or not 1<=len(title)<=120 or not url:raise ConsoleError("invalid_dashboard","대시보드 이름과 URL이 필요합니다.")
        if not isinstance(variable,str) or not re.fullmatch(r"var-[A-Za-z0-9_]{1,64}",variable):raise ConsoleError("invalid_variable","대시보드 변수 이름이 올바르지 않습니다.")
        if result["grafana_url"] and urlsplit(url).netloc!=urlsplit(result["grafana_url"]).netloc:
            raise ConsoleError("dashboard_origin","등록한 Grafana와 같은 도메인이어야 합니다.")
        rows.append({"title":title,"url":url,"db_variable":variable})
    result["grafana_dashboards"]=rows
    return result

def read(repo):
    path=safe_path(repo,PATH)
    return validate(json.loads(path.read_text(encoding="utf8"))) if path.exists() else dict(DEFAULT)

def plan(repo,payload):
    result=validate(payload);path=safe_path(repo,PATH);before=path.read_text(encoding="utf8") if path.exists() else None
    after=json.dumps(result,ensure_ascii=False,indent=2)+"\n"
    return [] if before==after else [{"path":PATH,"before_text":before,"after_text":after}]

def dashboard_link(row,target="",start="now-1h",end="now"):
    url=checked_url(row["url"])
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{0,128}",target):raise ConsoleError("invalid_target","DB 식별자가 올바르지 않습니다.")
    for value in (start,end):
        if not re.fullmatch(r"now(?:-\d{1,5}[mhd])?|\d{10,13}",value):raise ConsoleError("invalid_time_range","조회 시간 범위가 올바르지 않습니다.")
    parts=urlsplit(url);query=dict(parse_qsl(parts.query));query.update({"from":start,"to":end})
    if target:query[row.get("db_variable","var-instance")]=target
    return urlunsplit((parts.scheme,parts.netloc,parts.path,urlencode(query),parts.fragment))
