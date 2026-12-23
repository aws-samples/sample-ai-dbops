"""Explicit operator-controlled live runner. No arbitrary argv or default execution."""
from pathlib import Path
import re
import functools
import os
import subprocess
from .errors import ConsoleError
ENGINES={"mysql","postgresql","sqlserver","oracle","redis","all"}
TIERS={"realtime","standard","deep","all"}
VERSION_RE=re.compile(r"console-[0-9a-f]{32}")
CENTRAL_CMS={"prometheus-server","mysql-collectors","mssql-collectors","redis-custom-lua","oracle-custom-metrics"}
CENTRAL_CMS.update(engine+"-custom-queries-"+tier for engine in ENGINES-{"all"} for tier in TIERS-{"all"})
CENTRAL_CMS.update("postgresql-custom-queries-"+grade for grade in ("gold","silver","bronze","none"))
CENTRAL_CMS.update(engine+"-exporter-params" for engine in ENGINES-{"all"})

def _run(argv,**kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv,(list,tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run,**kwargs)(list(argv))

class Runner:
    def __init__(self,repo):self.repo=Path(repo).resolve()
    def __call__(self,argv,*,cwd,timeout):
        if Path(cwd).resolve()!=self.repo or not isinstance(argv,list) or not argv or not all(isinstance(x,str) and "\x00" not in x for x in argv):
            raise ConsoleError("runner_refused","허용되지 않은 작업 실행입니다.")
        if type(timeout) is not int or not 1<=timeout<=600:raise ConsoleError("runner_refused","작업 시간 제한이 올바르지 않습니다.")
        allowed=False
        if argv[0]=="bash" and len(argv)>=3:
            script=Path(argv[1]);resolved=(self.repo/script).resolve() if not script.is_absolute() else script.resolve()
            central=self.repo/"scripts/central-sync.sh";custom=self.repo/"scripts/deploy-custom-metrics.sh"
            daily=self.repo/"ai-agent/setup/daily-reporting-sync.sh"
            if resolved==daily and len(argv)==5 and argv[2] in {"publish","verify"}:
                allowed=argv[3]=="--version" and VERSION_RE.fullmatch(argv[4]) is not None
            if resolved==central and argv[2] in {"publish","status"}:
                allowed=argv[2]=="status" and len(argv)==4 and argv[3] in ENGINES-{"all"}
                if argv[2]=="publish" and len(argv)==6:
                    allowed=argv[3] in ENGINES-{"all"} and argv[4]=="--version" and VERSION_RE.fullmatch(argv[5]) is not None
            if resolved==custom:
                if argv[2:]==["status"]:allowed=True
                elif len(argv)==7 and argv[2]=="update":
                    pairs=dict(zip(argv[3::2],argv[4::2]))
                    allowed=set(pairs)=={"--tier","--engine"} and pairs["--tier"] in TIERS and pairs["--engine"] in ENGINES
        if argv[0]=="python3":
            if len(argv)==10 and argv[1:3]==["scripts/dbops-manual-target.py","publish-saved"]:
                allowed=(argv[3]=="--id" and re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?",argv[4]) is not None
                    and argv[5]=="--digest" and re.fullmatch(r"[0-9a-f]{64}",argv[6]) is not None
                    and argv[7:]==["--approve","--enable-live","--enable-live-writes"])
            elif len(argv)==7 and argv[1] in {"scripts/central-target-sync.py","scripts/central-scrape-sync.py"}:
                operation="discovery" if argv[1]=="scripts/central-target-sync.py" else "publish"
                allowed=(argv[2]==operation and argv[3]=="--version" and VERSION_RE.fullmatch(argv[4]) is not None
                    and argv[5]=="--expected-sha256" and re.fullmatch(r"[0-9a-f]{64}",argv[6]) is not None)
        if argv[0]=="kubectl" and len(argv)==8:
            allowed=(argv[1]=="-n" and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}",argv[2]) is not None
                and argv[3:5]==["get","configmap"] and argv[5] in CENTRAL_CMS and argv[6]=="-o"
                and (argv[7]=="json" or argv[5]=="prometheus-server" and argv[7]=="jsonpath={.data.prometheus\\.yml}"))
        if not allowed:raise ConsoleError("runner_refused","허용되지 않은 실행 도구 또는 작업입니다.")
        from .settings import variant
        namespace="observability" if variant(self.repo)=="workshop" else "db-monitoring"
        if argv[0]=="kubectl" and argv[2]!=namespace:
            raise ConsoleError("runner_refused","프로젝트 외 네임스페이스 조회는 허용되지 않습니다.")
        if argv[0]=="bash" and resolved==daily:
            if namespace!="db-monitoring":
                raise ConsoleError("runner_refused","일일 수집기 게시가 허용되지 않습니다.")
            if os.environ.get("DBOPS_KUBE_PIN_REJECTED")=="1":
                raise ConsoleError("kube_pin_rejected","일일 수집기 게시에는 통합 바인딩 경로(--central-bind-installer)의 설치 pin 검증이 필요합니다.")
        if argv[0]=="bash" and resolved in {custom,daily}:
            from .collection import safe_repo_path
            import yaml
            try:
                config=yaml.safe_load(safe_repo_path(self.repo,"custom-metrics/monitoring-config.yaml").read_text(encoding="utf8"))
                configured=config["deployment"]["namespace"]
            except Exception as exc:
                raise ConsoleError("runner_refused","배포 네임스페이스를 확인할 수 없습니다.") from exc
            if configured!=namespace:
                raise ConsoleError("runner_refused","프로젝트와 배포 설정의 네임스페이스가 다릅니다.")
        env=dict(os.environ,NAMESPACE=namespace)
        for key in tuple(env):
            if key.startswith(("DBOPS_INTERVAL_","BASH_FUNC_","PG_")) or key in {"DBOPS_CUSTOM_METRICS_DIR","DBOPS_SCRIPTS_DIR"}:
                env.pop(key,None)
        for key in ("BASH_ENV","ENV"):
            env.pop(key,None)
        env["HISTORY_KEEP"]="10"
        proc=_run(argv,cwd=self.repo,env=env,capture_output=True,text=True,encoding="utf8",errors="replace",timeout=timeout,shell=False)
        return {"returncode":proc.returncode,"stdout":proc.stdout,"stderr":proc.stderr}
