"""What the unified host connects around central by default (no AWS calls here).

Three things used to be left out of a single-stack deployment, so the central pages
showed reports_not_connected / approval unavailable / diagnosis not configured:

* post-action reports  - a report folder under the host state directory is always passed
  (``--action-report-dir``).  An S3 prefix (``DBOPS_ACTION_REPORT_S3``) replaces it when the
  operator names one; the executor must write the same prefix (``AIOPS_ACTION_REPORT_S3``).
* diagnosis            - ``<state>/diagnosis.json`` is passed only when it exists, passes the
  diagnosis contract and names the same metrics source as the live connection.
* approval table       - never guessed.  Taken from the operator's ``--execution-region`` +
  ``--approval-table``, or else from the exact CloudFormation export ``<EnvName>-ApprovalTable``
  of an AI stack deployed in this account (ListExports, already allowed for the host role).
  No such export => "미구성" with the reason; no table is created or assumed.

Every refusal returns a note instead of an option, and the notes are shown on the central
page (DBOPS_CENTRAL_CONNECTION_NOTE).  Nothing here marks a connection that does not exist
as working.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys

REPORT_DIR_NAME = "action-reports"
DIAGNOSIS_FILE = "diagnosis.json"
GENERATED_FILE = "diagnosis.generated.json"
STATUS_FILE = "diagnosis-status.json"
#: Engines the diagnosis contract covers (Valkey is the ``redis`` engine of the metrics contract).
SOURCES = ("mysql", "postgresql", "sqlserver", "redis", "oracle")
S3_ENV = "DBOPS_ACTION_REPORT_S3"
S3_URI = re.compile(r"^s3://([a-z0-9][a-z0-9.-]{1,61}[a-z0-9])/((?:[A-Za-z0-9._=@-]+/)*)$")
#: Options that do not depend on a live metrics source; they are applied even before the
#: installer has deployed anything (central_workspace.connection drops every other option then).
INDEPENDENT_FLAGS = ("--require-independent-approval",)
INDEPENDENT_VALUED = ("--action-report-dir",)


def split_explicit(explicit):
    """(options for the live connection, options that always apply)."""
    live, always, i = [], [], 0
    explicit = list(explicit or [])
    while i < len(explicit):
        item = explicit[i]
        if item in INDEPENDENT_FLAGS:
            always.append(item)
        elif item in INDEPENDENT_VALUED and i + 1 < len(explicit):
            always.extend(explicit[i:i + 2])
            i += 1
        else:
            live.append(item)
        i += 1
    return live, always


def extract_s3(explicit):
    """Take the launcher-only ``--action-report-s3 s3://bucket/prefix/`` out of the options.

    Returns (options without it, uri or "", error text or None).  Central reads the prefix
    from DBOPS_ACTION_REPORT_S3, which the launcher sets from this value.
    """
    explicit, uri, rest, i = list(explicit or []), "", [], 0
    while i < len(explicit):
        if explicit[i] == "--action-report-s3":
            if i + 1 >= len(explicit) or not S3_URI.fullmatch(explicit[i + 1]):
                return explicit, "", "--action-report-s3 에는 s3://버킷/접두사/ 형식의 값이 필요합니다."
            uri = explicit[i + 1]
            i += 2
            continue
        rest.append(explicit[i])
        i += 1
    return rest, uri, None


class ApprovalResolver:
    """Finds the approval table of the AI executor stack by its exact CloudFormation export.

    ``ai-agent/executor/template.yaml`` exports ``<EnvName>-ApprovalTable``.  Only that export
    name is read; an absent export is "not configured", never a guessed table name.
    """
    TTL = 300.0

    def __init__(self, env_name, region, client=None, clock=None):
        import time
        self.env_name, self.region, self._client = env_name or "", region or "", client
        self.clock = clock or time.monotonic
        self.table, self.note, self._due = "", "승인 테이블: AI 스택(<EnvName>-executor)을 확인하지 않았습니다.", 0.0

    def refresh(self):
        """Re-read at most every TTL seconds; returns the resolved table name ('' when none)."""
        if self.clock() < self._due:
            return self.table
        self._due = self.clock() + self.TTL
        if not (self.env_name and self.region):
            self.table, self.note = "", "승인 테이블: 환경 이름 또는 리전을 알 수 없어 AI 스택을 찾지 않았습니다."
            return self.table
        wanted = self.env_name + "-ApprovalTable"
        try:
            if self._client is None:
                import boto3
                from botocore.config import Config
                self._client = boto3.client("cloudformation", region_name=self.region, config=Config(
                    connect_timeout=3, read_timeout=5, retries={"max_attempts": 1}))
            token, found = None, ""
            while True:
                page = self._client.list_exports(**({"NextToken": token} if token else {}))
                for item in page.get("Exports") or []:
                    if item.get("Name") == wanted:
                        found = str(item.get("Value") or "")
                token = page.get("NextToken")
                if found or not token:
                    break
        except Exception as error:
            self.table, self.note = "", "승인 테이블: AI 스택 조회 실패(%s) — 미구성으로 표시합니다." % type(error).__name__
            return self.table
        if re.fullmatch(r"[A-Za-z0-9_.-]{3,255}", found):
            self.table, self.note = found, "승인 테이블: AI 스택 export %s 에서 확인했습니다." % wanted
        else:
            self.table, self.note = "", ("승인 테이블: 미구성 — export %s 가 없습니다(AI 실행기 스택이 이 계정에 배포되지 "
                                       "않았거나 EnvName 이 다릅니다)." % wanted)
        return self.table


def _value(options, name):
    for i, item in enumerate(options):
        if item == name and i + 1 < len(options):
            return options[i + 1]
    return None


def check_explicit(explicit):
    """Startup validation of operator-written options; returns an error text or None."""
    explicit = list(explicit or [])
    if "--approval-table" in explicit and "--execution-region" not in explicit:
        return ("--approval-table 에는 --execution-region 이 필요합니다. 리전 없이는 승인 테이블을 읽을 수 없는데 "
                "조용히 무시되어 '승인 없음' 으로 보이므로 시작하지 않습니다.")
    if "--journal-log-group" in explicit and "--execution-region" not in explicit:
        return "--journal-log-group 에는 --execution-region 이 필요합니다."
    return None


def diagnosis_problem(document, options):
    """Why a diagnosis document cannot be used with these live options, or None."""
    backend = document.get("metrics_backend") or "managed"
    region = _value(options, "--health-region")
    if region and document.get("region") != region:
        return "진단 설정의 리전이 운영 조회 리전과 다릅니다."
    if backend == "managed":
        if _value(options, "--health-workspace-id") != document.get("amp_workspace_id"):
            return "진단 설정의 AMP 워크스페이스가 운영 조회 출처와 다릅니다."
        return None
    namespace = _value(options, "--health-prometheus-namespace")
    if namespace != document.get("prometheus_namespace") or \
            (_value(options, "--health-prometheus-service") or "prometheus-server") != \
            document.get("prometheus_service", "prometheus-server") or \
            int(_value(options, "--health-prometheus-port") or 80) != int(document.get("prometheus_port", 80)):
        return "진단 설정의 Prometheus 네임스페이스/서비스/포트가 운영 조회 출처와 다릅니다."
    local = _value(options, "--health-prometheus-local-port")
    if local is None:
        return "클러스터 내 Prometheus 진단에는 포트 포워드(운영 조회의 로컬 포트)가 필요합니다."
    if document.get("prometheus_local_port") != int(local):
        return "진단 설정의 prometheus_local_port 가 운영 조회의 로컬 포트와 다릅니다."
    return None


def host_options(state, live_options, always, *, env=None, validate=None, approval=None, execution=None):
    """Options to add for central plus the notes to show.

    live_options  the options of the live connection the plan decided on ([] when none).
    always        the operator's INDEPENDENT options.
    execution     (region, approval_table, journal_log_group|"") the operator wrote in management.yaml
                  (automatic_analysis); used when no approval option was written on the command line.
    approval      an ApprovalResolver; used only when the operator wrote no approval options.
    validate      callable(document) raising ValueError when the diagnosis document is not usable
                  by the central diagnosis contract (None: skip the contract check).
    """
    env = os.environ if env is None else env
    state = Path(state)
    options, notes = [], []
    live = "--enable-live" in live_options
    explicit_all = list(always) + list(live_options)

    uri = (env.get(S3_ENV) or "").strip()
    if "--action-report-dir" in always:
        pass
    elif uri and S3_URI.fullmatch(uri):
        notes.append("실행·사후 리포트: S3 접두사에서 읽습니다. 실행기의 AIOPS_ACTION_REPORT_S3 가 같은 값이어야 합니다.")
    else:
        if uri:
            notes.append("실행·사후 리포트: DBOPS_ACTION_REPORT_S3 형식이 올바르지 않아 호스트 폴더만 읽습니다.")
        folder = state / REPORT_DIR_NAME
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        options += ["--action-report-dir", str(folder)]
        notes.append("실행·사후 리포트: 호스트 폴더만 읽습니다. 다른 곳에서 실행되는 실행기의 리포트는 "
                     "DBOPS_ACTION_REPORT_S3 를 연결해야 보입니다.")

    if "--execution-region" in explicit_all and "--approval-table" in explicit_all:
        if not live:
            notes.append("승인 테이블: 운영 조회가 연결되지 않아 읽지 않습니다.")
    elif execution and live:
        options += ["--execution-region", execution[0], "--approval-table", execution[1]]
        if execution[2]:
            options += ["--journal-log-group", execution[2]]
        notes.append("승인 테이블: management.yaml 에 명시된 %s 를 씁니다(%s)." % (execution[1], execution[0]))
    elif approval is not None and live and approval.refresh():
        options += ["--execution-region", _value(live_options, "--health-region") or approval.region,
                    "--approval-table", approval.table]
        notes.append(approval.note)
    elif approval is not None:
        notes.append(approval.note if live else "승인 테이블: 운영 조회가 연결되지 않아 AI 스택을 확인하지 않았습니다.")
    else:
        notes.append("승인 테이블: 미구성 — 연결된 AI 스택의 승인 테이블 이름이 없습니다"
                     "(CentralOptionsJson 에 --execution-region 과 --approval-table 을 함께 지정).")

    if "--diagnosis-config" in live_options:
        pass
    else:
        path = state / DIAGNOSIS_FILE
        if not path.is_file() and (state / GENERATED_FILE).is_file():
            path = state / GENERATED_FILE
        if not live:
            notes.append("진단: 운영 조회가 연결되지 않아 미구성입니다.")
        elif not path.is_file():
            notes.append("진단: 미구성 — %s 가 없습니다(대상·모델 설정은 추정하지 않습니다)." % path)
        else:
            problem = None
            try:
                if path.stat().st_size > 262144:
                    raise ValueError("size")
                document = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(document, dict):
                    raise ValueError("shape")
                problem = diagnosis_problem(document, live_options)
                if problem is None and validate is not None:
                    validate(document)
            except (OSError, ValueError, UnicodeError):
                problem = "형식·대상 설정이 진단 계약에 맞지 않습니다"
            if problem:
                notes.append("진단: 미구성 — %s 를 쓰지 않았습니다. %s" % (path, problem))
            else:
                options += ["--diagnosis-config", str(path)]
    return options, notes


def _stamp(path):
    try:
        info = Path(path).stat()
        return "%d:%d" % (info.st_size, info.st_mtime_ns)
    except OSError:
        return "-"


def diagnosis_fingerprint(state, repo=None):
    parts = [_stamp(Path(state) / DIAGNOSIS_FILE)]
    if repo is not None:
        parts.append(_stamp(Path(repo) / "management.yaml"))
        parts.append(_stamp(Path(repo) / "central-console/config/installation-binding.json"))
    return "|".join(parts)


def _write_status(state, status, reason, engines=None):
    document = {"state": status, "reason": reason,
                "sources": {name: ("configured" if name in (engines or ()) else "미구성") for name in SOURCES}}
    path = Path(state) / STATUS_FILE
    text = json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    try:
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            path.write_text(text, encoding="utf-8")
            os.chmod(path, 0o600)
    except OSError:
        pass
    return document


def _load_management(repo):
    """The operator's management.yaml as the installer's own Config, or None when unusable."""
    repo = Path(repo)
    path = repo / "management.yaml"
    if not path.is_file():
        return None
    lib = str(repo / "scripts/lib")
    if lib not in sys.path:
        sys.path.insert(0, lib)
    try:
        import yaml
        from dbops_management import config as management_config
        return management_config.load_file(path, yaml.safe_load)
    except Exception:
        return None


def management_execution(repo):
    """(region, approval_table, journal_log_group or "") the operator wrote, or None.

    Only explicitly written values count: the approval table has no default, and the journal log
    group is taken only when ``aiops_execution_journal_log_group`` is set (not the tool default).
    """
    config = _load_management(repo)
    if config is None or not config.execution_history_enabled:
        return None
    block = config.automatic_analysis
    return (config.execution_region, config.approval_table,
            str(block.get("aiops_execution_journal_log_group") or ""))


def generate_diagnosis(state, repo, live_options):
    """Build ``<state>/diagnosis.generated.json`` from the operator's trusted explicit configuration.

    Trusted inputs only: the workspace ``management.yaml`` (model, targets and metrics source the
    operator wrote and the installer's own ``dbops_management.config`` accepts) and the installer
    binding (account, region, cluster, backend, workspace).  Nothing is guessed: a missing model,
    no targets, a different account/region/cluster/source, or an unusable file all give
    ``("blocked", reason)`` and no file.  An operator-written ``<state>/diagnosis.json`` is never replaced.
    Returns (state, reason) with state in generated | provided | blocked | not_applicable.
    """
    state, repo = Path(state), Path(repo)
    generated = state / GENERATED_FILE
    if "--enable-live" not in live_options:
        return "not_applicable", "운영 조회가 연결되지 않아 진단 설정을 만들지 않았습니다."
    if (state / DIAGNOSIS_FILE).is_file():
        return "provided", "운영자가 둔 %s 를 사용합니다(자동 생성 안 함)." % DIAGNOSIS_FILE

    def blocked(reason):
        try:
            generated.unlink()
        except OSError:
            pass
        _write_status(state, "blocked", reason)
        return "blocked", reason

    try:
        binding = json.loads((repo / "central-console/config/installation-binding.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        binding = {}
    if not isinstance(binding, dict) or not binding.get("bound"):
        return blocked("설치 구성에 연결되지 않아 진단 대상·모델을 알 수 없습니다.")
    management = repo / "management.yaml"
    if not management.is_file():
        return blocked("management.yaml 이 없습니다. 진단 모델과 대상은 추정하지 않습니다.")
    lib = str(repo / "scripts/lib")
    if lib not in sys.path:
        sys.path.insert(0, lib)
    try:
        import yaml
        from dbops_management import config as management_config
        from dbops_management import render
        config = management_config.load_file(management, yaml.safe_load)
    except Exception as error:
        message = getattr(error, "message", None) or type(error).__name__
        return blocked("management.yaml 을 진단 설정으로 쓸 수 없습니다: %s" % message)
    if not config.manual_ai_enabled:
        return blocked("진단 모델이 선택되지 않았습니다(manual_ai.enabled=false).")
    for label, mine, theirs in (("계정", config["account_id"], binding.get("account_id")),
                                ("리전", config["region"], binding.get("region")),
                                ("지표 백엔드", config.metrics_backend, binding.get("backend"))):
        if mine != theirs:
            return blocked("management.yaml 의 %s(%s)이 설치 구성(%s)과 다릅니다." % (label, mine, theirs))
    if config.values.get("eks_cluster_name") and config.values["eks_cluster_name"] != binding.get("cluster"):
        return blocked("management.yaml 의 클러스터가 설치 구성과 다릅니다.")
    if config.metrics_backend == "managed" and config["amp_workspace_id"] != binding.get("amp_workspace_id"):
        return blocked("management.yaml 의 AMP 워크스페이스가 설치 구성과 다릅니다.")
    try:
        document = render.diagnosis_document(config)
    except Exception as error:
        return blocked("진단 설정을 만들지 못했습니다: %s" % (getattr(error, "message", None) or type(error).__name__))
    if config.metrics_backend == "eks":
        local = _value(live_options, "--health-prometheus-local-port")
        if not local:
            return blocked("클러스터 내 Prometheus 진단에는 운영 조회의 포트 포워드가 필요합니다.")
        document["prometheus_local_port"] = int(local)
    problem = diagnosis_problem(document, live_options)
    if problem:
        return blocked(problem)
    text = json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    try:
        if not generated.is_file() or generated.read_text(encoding="utf-8") != text:
            temporary = generated.with_suffix(".tmp")
            temporary.write_text(text, encoding="utf-8")
            os.chmod(temporary, 0o600)
            os.replace(temporary, generated)
    except OSError as error:
        return blocked("진단 설정 파일을 쓰지 못했습니다(%s)." % type(error).__name__)
    engines = {target["engine"] for target in document["targets"]}
    _write_status(state, "generated", "management.yaml 과 설치 구성에서 만들었습니다.", engines)
    return "generated", "management.yaml 과 설치 구성에서 만들었습니다."
