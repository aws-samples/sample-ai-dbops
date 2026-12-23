"""Daily parameter/schema collection and SNS recipient settings (section ``daily_reporting``).

The persisted document is ai-agent/config/daily-reporting.yaml and its only authority is the
runtime's pure validator ``daily.reporting_config.validate``, loaded by file path under a private
alias so neither ``sys.path`` nor an unrelated ``daily`` module is touched. Nothing here calls AWS,
SNS, a database or the runtime; a saved document is local configuration only.
"""
import hashlib
import importlib
import importlib.util
import json
import os
import re
import sys
import tempfile
import threading
from pathlib import Path

import yaml

from . import daily_binding as BINDING
from .errors import ConsoleError
from .store import safe_path, universal

SECTION = "daily_reporting"
RULES_VERSION = "daily-reporting/1"
CONFIG_REL = "ai-agent/config/daily-reporting.yaml"
PACKAGE_REL = "ai-agent/daily"
VALIDATOR_REL = PACKAGE_REL + "/reporting_config.py"
CONSOLE_REL = "central-console/dbops_console/daily_reporting.py"
BINDING_RULES_REL = "central-console/dbops_console/daily_binding.py"
INSTALL_CONFIG_REL = "config.yaml"
MONITORING_CONFIG_REL = "custom-metrics/monitoring-config.yaml"
LEGACY_REL = "ai-agent/config/ai-daily.yaml"
# Recorded even while absent, so a module appearing later invalidates drafts made before it.
EXPECTED_RUNTIME = ("reporting_config.py", "reporting_service.py", "reporting_store.py", "reporting_mail.py", "reporting_sns.py",
                    "scoped_capture.py", "collectors.py", "adapters.py")
MAX_BYTES = 1024 * 1024
# Distinct from collection.load_repo_module's "_dbops_console_<alias>_" names.
ALIAS_PREFIX = "_dbops_daily_reporting_pkg_"
HASH = re.compile(r"[0-9a-f]{64}")
KINDS = {
    "collection": ("enabled", "timezone", "collection_time", "report_time", "storage", "nodes", "schema_groups"),
    "recipients": ("recipient_groups",),
}
CAPABILITIES = {
    "engines": ["mysql", "postgresql", "sqlserver", "oracle", "valkey", "dynamodb"],
    "sql_schema_engines": ["mysql", "postgresql", "sqlserver", "oracle"],
    "default_engine": "mysql",
    "deployments": ["standalone", "self_managed", "aurora", "rds_sqlserver"],
    "schema_group_modes": ["standalone", "primary_only"],
    "replication": ["none", "physical"],
    "replication_by_mode": {"standalone": ["none"], "primary_only": ["physical"]},
    "target_ref_prefixes": ["node:", "schema:"],
    "payload_kinds": {kind: list(fields) for kind, fields in KINDS.items()},
    "sns_topic": "standard_only",
    "mail_preview": False,
    "subscription_observation": False,
    "live_supported": False,
}
NOTES = [
    "저장은 ai-agent/config/daily-reporting.yaml 로컬 파일만 변경합니다. 저장 자체는 AWS·SNS·DB 호출, 구독 생성, 메일 발송을 하지 않습니다. 수신 설정은 [운영 반영] 승인 시에만 운영 반영 실행자 본인의 검증된 이메일 구독 신청(및 이 콘솔이 만든 구독의 해지)을 수행합니다.",
    "운영 반영에는 승인된 설정 배포와 일일 리포트 실행기 재배포가 필요합니다. 로컬 저장은 실행 중인 런타임 상태를 뜻하지 않습니다.",
    "수신 이메일 목록은 원하는 구독 대상입니다. 실제 SNS 구독 상태(확인 대기 포함)는 이 설정의 사실이 아니며 조회하지 않습니다. 일일 수집기는 별도로 배포해야 하며 배포 전에는 예약 수집·보존 정리가 실행되지 않습니다.",
    "SNS는 표준 토픽만 사용합니다(FIFO 미지원). 표준 토픽은 중복 전달이 가능하며 발행 결과가 불명확하면 수동 확인이 필요합니다.",
    "수집 설정 저장(collection)은 수신 그룹을 바꾸지 않고, 수신 설정 저장(recipients)은 수집 설정을 바꾸지 않습니다. 저장 전 병합된 전체 문서를 런타임 검증기로 다시 검증합니다.",
    "설정 파일이나 검증기가 없거나 손상되면 기본값으로 대체하지 않고 조회와 저장을 거부합니다.",
    "기존 ai-daily.yaml 일일 수집과 같은 대상을 동시에 실행하지 않도록 별도로 확인하세요.",
    "source_hash 는 설정 파일과 검증기·콘솔 모듈 바이트 기준입니다. 콘솔 코드 변경 후에는 콘솔 재시작이 필요합니다.",
    "운영 반영은 설치 마법사가 남긴 설치 기록(.dbops-state/daily-reporting-binding.json)이 켜짐일 때만 합니다. 저장소·토픽·Secret 은 설치가 허용한 범위만 저장할 수 있습니다.",
]
FIRST_DAY = "첫 수집은 기준선으로만 저장하고 메일을 보내지 않습니다. 보고 메일은 다음 날짜 수집부터 발송됩니다."
WORKSHOP_REASON = ("워크샵 구성(네임스페이스 observability)은 설치형 일일 수집기의 운영 반영 범위 밖입니다. "
                   "저장은 로컬 파일만 바꾸고 수집기 게시는 하지 않습니다.")
_LOAD_LOCK = threading.Lock()
_LOADED = {}
_SECRETISH = re.compile(r"pass|secret|token|credential|private|auth", re.I)
_SAFE_REFERENCE_KEYS = {"secret_id", "kms_key_arn", "topic_arn"}
_KNOWN_KEYS = {"version", "enabled", "timezone", "collection_time", "report_time", "storage", "bucket", "prefix",
               "kms_key_arn", "retention_days", "nodes", "schema_groups", "recipient_groups", "id", "name", "engine",
               "region", "endpoint", "host", "port", "secret_id", "database", "options", "parameters_enabled",
               "accessible", "unavailable_reason", "deployment", "node_ids", "mode", "replication", "topic_arn",
               "emails", "target_ids", "kind", "source_hash"}


def _unavailable(code, message):
    return ConsoleError(code, message, 503)


def _source_changed():
    return ConsoleError("source_changed", "일일 리포트 설정 또는 검증기 파일이 바뀌었습니다. 새로고침 후 다시 작성하세요.", 409)


def _read(root, relative):
    path = safe_path(root, relative)
    if not path.exists():
        return None
    if not path.is_file():
        raise _unavailable("daily_reporting_unavailable", "일반 파일이 아닙니다: " + relative)
    raw = path.read_bytes()
    if len(raw) > MAX_BYTES:
        raise _unavailable("daily_reporting_unavailable", "허용 크기를 초과했습니다: " + relative)
    return raw


def _digest(raw):
    return None if raw is None else hashlib.sha256(raw).hexdigest()


def _package_files(root):
    """Every runtime file of the daily package (code, query assets, deployment), not only the
    validator: an approved plan must not run under different selection or redaction code."""
    folder = safe_path(root, PACKAGE_REL)
    files = {PACKAGE_REL + "/" + name: None for name in EXPECTED_RUNTIME}
    if not folder.is_dir():
        return files
    for path in sorted(folder.rglob("*")):
        relative = path.relative_to(folder).as_posix()
        if path.is_dir() or "__pycache__" in relative.split("/") or path.suffix in {".pyc", ".pyo"}:
            continue
        files[PACKAGE_REL + "/" + relative] = _read(root, PACKAGE_REL + "/" + relative)
    return files


def _forget(alias):
    for name in [n for n in sys.modules if n == alias or n.startswith(alias + ".")]:
        sys.modules.pop(name, None)


def _validator(root, files):
    """Load the package under an alias keyed by its bytes, so edited code is never served stale."""
    if files.get(VALIDATOR_REL) is None or files.get(PACKAGE_REL + "/__init__.py") is None:
        raise _unavailable("daily_reporting_validator_unavailable", "런타임 설정 검증기가 없습니다: " + VALIDATOR_REL)
    key = hashlib.sha256(str(root).encode("utf-8"))
    for relative, raw in sorted(files.items()):
        if not relative.endswith(".py"):
            continue
        key.update(relative.encode("utf-8") + b"\0" + (raw or b"") + b"\0")
    alias = ALIAS_PREFIX + key.hexdigest()[:16]
    with _LOAD_LOCK:
        module = sys.modules.get(alias + ".reporting_config")
        if module is None:
            _forget(alias)
            init = safe_path(root, PACKAGE_REL + "/__init__.py")
            try:
                spec = importlib.util.spec_from_file_location(alias, init, submodule_search_locations=[str(init.parent)])
                package = importlib.util.module_from_spec(spec)
                sys.modules[alias] = package
                spec.loader.exec_module(package)
                module = importlib.import_module(alias + ".reporting_config")
            except Exception:
                _forget(alias)
                raise _unavailable("daily_reporting_validator_unavailable", "런타임 설정 검증기를 불러오지 못했습니다.") from None
        previous = _LOADED.get(str(root))
        if previous and previous != alias:
            _forget(previous)
        _LOADED[str(root)] = alias
    if not callable(getattr(module, "validate", None)) or not callable(getattr(module, "default_document", None)):
        raise _unavailable("daily_reporting_validator_unavailable", "런타임 설정 검증기 계약(validate/default_document)이 없습니다.")
    return module


def _source_bytes(repo):
    root = Path(repo).resolve()
    config_raw = _read(root, CONFIG_REL)
    files = _package_files(root)
    legacy_raw = _read(root, LEGACY_REL)
    bindings = {CONFIG_REL: _digest(config_raw), CONSOLE_REL: _digest(_read(root, CONSOLE_REL)),
                LEGACY_REL: _digest(legacy_raw)}
    for relative, raw in files.items():
        bindings[relative] = _digest(raw)
    sync_raw = _read(root, SYNC_REL)
    if sync_raw is not None:
        bindings[SYNC_REL] = _digest(sync_raw)
    # The installer record decides what may be saved and published, so a new, changed or removed
    # record invalidates drafts and approvals made under the previous one.
    install_raw = _read(root, BINDING.COPY_REL)
    bindings[BINDING.COPY_REL] = _digest(install_raw)
    bindings[BINDING_RULES_REL] = _digest(_read(root, BINDING_RULES_REL))
    return {"bindings": bindings, "config_raw": config_raw, "legacy_raw": legacy_raw, "files": files,
            "install_raw": install_raw}


def _snapshot(repo):
    root = Path(repo).resolve()
    source = _source_bytes(root)
    module = _validator(root, source["files"])
    digest = hashlib.sha256(json.dumps({"rules": RULES_VERSION, "bindings": source["bindings"]}, sort_keys=True).encode()).hexdigest()
    return {"hash": digest, "bindings": source["bindings"], "config_raw": source["config_raw"],
            "legacy_raw": source["legacy_raw"], "install_raw": source["install_raw"], "module": module}


def current_hash(repo):
    return _snapshot(repo)["hash"]


class _StrictLoader(yaml.SafeLoader):
    pass


def _mapping(loader, node, deep=False):
    loader.flatten_mapping(node)
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, str):
            raise ValueError("non-string key")
        if key in result:
            raise ValueError("duplicate key")
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


_StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def _strict_load(text):
    """yaml.load(text, Loader=_StrictLoader) 와 동일: SafeLoader 기반 _StrictLoader 로 단일 문서를 읽는다."""
    loader = _StrictLoader(text)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def _parse(text):
    doc = _strict_load(text)
    if json.loads(json.dumps(doc, allow_nan=False)) != doc:
        raise ValueError("not JSON compatible")
    return doc


def _redactions(value, key=None, unsafe=False, out=None):
    out = set() if out is None else out
    if isinstance(value, dict):
        for k, v in value.items():
            flagged = unsafe or k == "options" or k not in _KNOWN_KEYS or (
                bool(_SECRETISH.search(str(k))) and k not in _SAFE_REFERENCE_KEYS)
            if not isinstance(k, str) or flagged:
                out.add(str(k))
            _redactions(v, k, flagged, out)
    elif isinstance(value, list):
        for v in value:
            _redactions(v, key, unsafe, out)
    elif unsafe and value is not None:
        out.add(str(value))
    return out


def _safe_message(exc, *documents):
    message = str(exc).replace("\n", " ")
    for secret in sorted(set().union(*[_redactions(d) for d in documents]), key=len, reverse=True):
        if len(secret) >= 3:
            message = message.replace(secret, "***")
    return message[:300] or "검증 실패"


def _validate(module, doc, *originals):
    try:
        normalized = module.validate(doc)
        if not isinstance(normalized, dict) or json.loads(json.dumps(normalized, allow_nan=False)) != normalized:
            raise ValueError("검증기 반환값이 JSON 객체가 아닙니다.")
        return normalized
    except ValueError as exc:
        raise ConsoleError("validation_failed", "일일 리포트 설정 검증 실패: " + _safe_message(exc, doc, *originals)) from None
    except Exception:
        raise _unavailable("daily_reporting_validator_unavailable", "런타임 설정 검증기가 예기치 않게 실패했습니다.") from None


def _current(snapshot):
    raw = snapshot["config_raw"]
    if raw is None:
        raise _unavailable("daily_reporting_unavailable",
                           "일일 리포트 설정 파일이 없습니다. 기본값으로 대체하지 않습니다: " + CONFIG_REL)
    try:
        text = universal(raw.decode("utf-8"))
        doc = _parse(text)
    except (ValueError, UnicodeDecodeError, yaml.YAMLError, RecursionError, TypeError):
        raise _unavailable("daily_reporting_invalid", "일일 리포트 설정 파일 형식이 올바르지 않습니다(YAML/중복 키/타입).") from None
    try:
        normalized = _validate(snapshot["module"], doc)
    except ConsoleError as exc:
        if exc.code != "validation_failed":
            raise
        raise _unavailable("daily_reporting_invalid", "저장된 일일 리포트 설정이 검증을 통과하지 못했습니다: " + exc.message) from None
    return text, normalized


def _confirm(repo, snapshot):
    if _snapshot(repo)["hash"] != snapshot["hash"]:
        raise _source_changed()


def _capabilities(module):
    runtime = {}
    if callable(getattr(module, "capabilities", None)):
        try:
            runtime = json.loads(json.dumps(module.capabilities(), allow_nan=False))
        except Exception:
            raise _unavailable("daily_reporting_validator_unavailable", "런타임 검증기 기능 목록을 읽지 못했습니다.") from None
        if not isinstance(runtime, dict):
            raise _unavailable("daily_reporting_validator_unavailable", "런타임 검증기 기능 목록 형식이 올바르지 않습니다.")
    # Runtime metadata is authoritative (supported engines, blockers); console keys only fill gaps.
    merged = {**json.loads(json.dumps(CAPABILITIES)), **runtime}
    if isinstance(runtime.get("schema_group_engines"), list):
        merged["sql_schema_engines"] = list(runtime["schema_group_engines"])
    if isinstance(runtime.get("default_ui_engine"), str):
        merged["default_engine"] = runtime["default_ui_engine"]
    merged.update(live_supported=False, mail_preview=False, subscription_observation=False,
                  payload_kinds=json.loads(json.dumps(CAPABILITIES["payload_kinds"])))
    # The node username field exists only once the runtime validator accepts it.
    node_keys = getattr(module, "NODE_KEYS", ())
    merged["node_username"] = isinstance(node_keys, (tuple, list, frozenset, set)) and "username" in node_keys
    return merged


# ─────────────────────────────────────────────────────────────────────────────
# Installer record: what the installation deployed and allows
# ─────────────────────────────────────────────────────────────────────────────
def _install_config(root):
    """The installation's config.yaml the launcher copied into the workspace, or None."""
    try:
        raw = _read(root, INSTALL_CONFIG_REL)
        config = yaml.safe_load(raw.decode("utf-8")) if raw is not None else None
    except (ConsoleError, UnicodeDecodeError, yaml.YAMLError, RecursionError):
        return None
    return config if isinstance(config, dict) else None


def _identity(config):
    eks = config.get("eks") if isinstance(config, dict) else None
    account = config.get("aws_account_id") if isinstance(config, dict) else None
    return {"project": config.get("project_name") if isinstance(config, dict) else None,
            "region": config.get("aws_region") if isinstance(config, dict) else None,
            "account_id": account if isinstance(account, str) else (
                str(account) if isinstance(account, int) and not isinstance(account, bool) else None),
            "cluster": eks.get("cluster_name") if isinstance(eks, dict) else None}


def _deployment_namespace(root):
    try:
        raw = _read(root, MONITORING_CONFIG_REL)
        doc = yaml.safe_load(raw.decode("utf-8")) if raw is not None else None
        return doc["deployment"]["namespace"]
    except (ConsoleError, UnicodeDecodeError, yaml.YAMLError, RecursionError, TypeError, KeyError):
        return None


def _installation(repo, raw):
    """State of the installer record ``raw`` (the bytes hashed into the snapshot) for this workspace.

    state: out_of_scope (workshop variant) | absent | invalid | disabled | enabled. ``record`` is the
    validated record (also while disabled), never a guessed one. ``publishable`` means the console may
    publish to the collector and change SNS subscriptions."""
    from .settings import variant
    root = Path(repo).resolve()
    if variant(root) != "production":
        return {"variant": "workshop", "state": "out_of_scope", "publishable": False,
                "code": "daily_workshop_out_of_scope", "reason": WORKSHOP_REASON, "record": None, "config": None}
    config = _install_config(root)
    if raw is None:
        return {"variant": "production", "state": "absent", "publishable": False, "code": "daily_binding_absent",
                "reason": BINDING.REFUSALS["daily_binding_absent"], "record": None, "config": config}
    record, code = BINDING.parse(raw, _identity(config))
    if record is None:
        return {"variant": "production", "state": "invalid", "publishable": False, "code": code,
                "reason": BINDING.REFUSALS[code], "record": None, "config": config}
    found = {"variant": "production", "state": "enabled" if record["enabled"] else "disabled", "publishable": False,
             "code": None, "reason": "", "record": record, "config": config}
    if not record["enabled"]:
        found.update(code="daily_binding_disabled", reason=BINDING.REFUSALS["daily_binding_disabled"])
    elif _deployment_namespace(root) != PUBLISH_NAMESPACE or record["namespace"] != PUBLISH_NAMESPACE:
        found.update(code="daily_namespace_mismatch",
                     reason="배포 설정(%s)의 네임스페이스가 설치 기록의 %s 와 달라 게시하지 않습니다. 워크샵 구성(observability)은 범위 밖입니다."
                            % (MONITORING_CONFIG_REL, record["namespace"]))
    else:
        found["publishable"] = True
    return found


def _scope_problems(record, document, kinds):
    """Values of ``document`` (sections ``kinds``) outside what the installation granted, as
    [(code, message)]. Only identifiers are named in messages, never a submitted value."""
    problems = []
    if "collection" in kinds:
        storage = document.get("storage") or {}
        used = document.get("enabled") is True or any(storage.get(key) for key in BINDING.STORAGE_KEYS)
        if used and not BINDING.storage_matches(record, storage):
            wanted = record["storage"]
            problems.append(("daily_binding_storage_mismatch",
                             "암호화 저장소는 설치가 만든 값과 정확히 같아야 합니다(버킷 %s, 접두사 %s, KMS 키 %s). [설치 기록 값으로 채우기]를 사용하세요."
                             % (wanted["bucket"], wanted["prefix"], wanted["kms_key_arn"])))
        outside = [str(node.get("id")) for node in document.get("nodes") or []
                   if node.get("secret_id") and not BINDING.secret_allowed(record, node["secret_id"], node.get("region"))]
        if outside:
            problems.append(("daily_binding_secret_out_of_scope",
                             "다음 서버의 Secret 참조는 설치가 허용한 범위 밖입니다: %s. 허용: 이름이 %s 로 시작(이름만 쓰면 서버 리전이 %s 일 때), "
                             "같은 계정·리전 ARN, 설치 구성 DB 의 Secret ARN. 설치 마법사에서 DB 를 추가하고 다시 배포하세요."
                             % (", ".join(outside)[:200], ", ".join(record["secret_name_prefixes"]) or "(없음)", record["region"])))
    if "recipients" in kinds:
        outside = [str(group.get("id")) for group in document.get("recipient_groups") or []
                   if group.get("enabled") and group.get("topic_arn") and not BINDING.topic_allowed(record, group["topic_arn"])]
        if outside:
            problems.append(("daily_binding_topic_out_of_scope",
                             "다음 활성 수신 그룹의 SNS 토픽은 설치 범위(계정 %s, 리전 %s, 이름 접두사 %s) 밖입니다: %s. "
                             "설치 기본 토픽(%s)을 쓰거나 설치 마법사에서 다시 배포하세요."
                             % (record["account_id"], record["region"], record["topic_name_prefix"],
                                ", ".join(outside)[:200], record["default_topic_arn"])))
    return problems


SQL_NODE_ENGINES = ("mysql", "postgresql", "sqlserver", "oracle")
TLS_NODE_ENGINES = SQL_NODE_ENGINES + ("valkey",)
MANAGED_TLS_SUFFIXES = (".rds.amazonaws.com", ".cache.amazonaws.com")


def _config_secrets(config):
    """Installer config databases[*][*] secret ARN -> username (empty for engines without one)."""
    out = {}
    databases = config.get("databases") if isinstance(config, dict) else None
    for entries in (databases.values() if isinstance(databases, dict) else ()):
        for entry in entries if isinstance(entries, list) else ():
            if not isinstance(entry, dict):
                continue
            for key in ("password_secret_arn", "auth_token_secret_arn"):
                if isinstance(entry.get(key), str) and entry[key]:
                    out[entry[key]] = entry.get("username") if isinstance(entry.get("username"), str) else ""
    return out


def _warnings(document, kind, config, username_supported):
    """Collection-time outcomes the plan can foresee without reading a secret or a database."""
    if kind != "collection":
        return []
    warnings, installer = [], _config_secrets(config)
    for node in document.get("nodes") or []:
        if not isinstance(node, dict) or node.get("accessible") is False:
            continue
        ident, engine = str(node.get("id")), node.get("engine")
        options = node.get("options") if isinstance(node.get("options"), dict) else {}
        host = str((node.get("endpoint") or {}).get("host") or "") if isinstance(node.get("endpoint"), dict) else ""
        if engine in SQL_NODE_ENGINES and node.get("secret_id") and not node.get("username"):
            message = ("서버 %s: username 이 비어 있습니다. Secret 값은 읽지 않으므로 형식은 확인하지 않았습니다. "
                       "설치기가 만든 Secret 처럼 평문 비밀번호만 담겨 있으면 수집 시 secret_invalid 가 되니, "
                       "JSON {username, password} 형식이 아니면 username 을 입력하세요." % ident)
            if node["secret_id"] in installer and installer[node["secret_id"]]:
                message += " 설치 구성에 이 Secret 의 username 이 있습니다([설치 구성 username 채우기])."
            if not username_supported:
                message += " 현재 런타임 검증기는 username 을 받지 않아 JSON {username, password} Secret 만 사용할 수 있습니다."
            warnings.append(message)
        if engine not in TLS_NODE_ENGINES or (engine == "valkey" and options.get("valkey_source") == "elasticache") or not host:
            continue
        if options.get("tls_required") is False:
            warnings.append("서버 %s: TLS 를 끄고 접속합니다(전송 구간 암호화 없음). ElastiCache 전송 암호화 미사용처럼 서버가 TLS 를 지원하지 않을 때만 끄세요." % ident)
        elif not str(options.get("tls_ca_bundle") or "").strip() and not host.lower().endswith(MANAGED_TLS_SUFFIXES):
            warnings.append("서버 %s: RDS·ElastiCache 엔드포인트가 아닌데 TLS 필수이고 CA 번들(tls_ca_bundle)이 비어 있어 수집 시 tls_ca_missing 이 됩니다. "
                            "번들 경로를 입력하거나, 서버가 TLS 를 지원하지 않으면 TLS 필수를 끄세요." % ident)
    return warnings


CONFIG_ENGINES = (("aurora_mysql", "mysql", "aurora"), ("aurora_postgresql", "postgresql", "aurora"),
                  ("rds_sqlserver", "sqlserver", "rds_sqlserver"), ("rds_oracle", "oracle", None),
                  ("elasticache_redis", "valkey", None))
NODE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
RDS_HOST = re.compile(r"[A-Za-z0-9.-]+\.([a-z]{2}(?:-[a-z]+)+-\d{1,2})\.rds\.amazonaws\.com")


def _config_nodes(config, record):
    """Node drafts for the databases the installation monitors. Values the installer config does not
    hold are left empty and listed in ``needs``. Prefilled values that still need a look are listed there
    too: the installation region for an endpoint that names none, standalone for an unknown deployment."""
    out = []
    databases = config.get("databases") if isinstance(config, dict) else None
    if not isinstance(databases, dict):
        return out
    for key, engine, known_deployment in CONFIG_ENGINES:
        entries = databases.get(key)
        for index, entry in enumerate(entries if isinstance(entries, list) else ()):
            name = entry.get("name") if isinstance(entry, dict) else None
            if not isinstance(name, str) or not NODE_ID.fullmatch(name):
                continue
            host = entry.get("endpoint") if isinstance(entry.get("endpoint"), str) else ""
            port = entry.get("port") if isinstance(entry.get("port"), int) and not isinstance(entry.get("port"), bool) else None
            secret = entry.get("auth_token_secret_arn" if engine == "valkey" else "password_secret_arn")
            secret = secret if isinstance(secret, str) else ""
            needs, options = [], {}
            matched = RDS_HOST.fullmatch(host)
            region = matched.group(1) if matched else (config.get("aws_region") if isinstance(config.get("aws_region"), str) else "")
            if not matched:
                needs.append("region")
            if port is None:
                needs.append("port")
            database = entry.get("database") if engine in SQL_NODE_ENGINES and isinstance(entry.get("database"), str) else ""
            if engine in SQL_NODE_ENGINES and not database:
                needs.append("database")
            if engine == "oracle" and isinstance(entry.get("service_name"), str) and entry["service_name"]:
                options["service_name"] = entry["service_name"]
            if engine == "valkey" and entry.get("tls_enabled") is False:
                options["tls_required"] = False
            deployment = known_deployment
            if deployment is None:
                deployment = "standalone"
                needs.append("deployment")
            if not secret:
                # A Valkey node without an AUTH token needs a secret or valkey_source=elasticache.
                needs.append("secret_id")
            node = {"id": name, "name": name, "engine": engine, "region": region, "endpoint": {"host": host, "port": port},
                    "secret_id": secret, "database": database, "options": options, "parameters_enabled": True,
                    "accessible": True, "unavailable_reason": "", "deployment": deployment}
            username = entry.get("username") if isinstance(entry.get("username"), str) else ""
            out.append({"source": "config.yaml databases.%s[%d]" % (key, index), "node": node, "username": username,
                        "needs": needs,
                        "secret_in_scope": None if record is None or not secret else BINDING.secret_allowed(record, secret, region)})
    return out


def _installation_view(install, document):
    record = install["record"]
    view = {key: install[key] for key in ("variant", "state", "publishable", "code", "reason")}
    view.update(binding=record, first_day=FIRST_DAY,
                problems=[{"code": code, "message": message} for code, message in _scope_problems(record, document, set(KINDS))]
                if record else [])
    return view


def _suggested(install, document):
    record = install["record"]
    return {"storage": dict(record["storage"]) if record else None,
            "topic_arn": record["default_topic_arn"] if record else None,
            "nodes": _config_nodes(install["config"], record) if install["variant"] == "production" else []}


def read(repo):
    snapshot = _snapshot(repo)
    _, document = _current(snapshot)
    install = _installation(repo, snapshot["install_raw"])
    _confirm(repo, snapshot)
    return {"status": "ok", "document": document, "source_hash": snapshot["hash"], "source": {"path": CONFIG_REL},
            "live_supported": False, "runtime_status": "config_only", "runtime_observation": "not_observed",
            "requires_redeploy": True, "capabilities": _capabilities(snapshot["module"]), "notes": list(NOTES),
            "installation": _installation_view(install, document), "suggested": _suggested(install, document)}


def _legacy_guard(snapshot):
    """The legacy per-server runner must not run beside this one, and the runner itself refuses to
    start without an explicitly disabled ai-daily.yaml. Enabling is refused unless that file is
    present with enabled: false."""
    raw = snapshot["legacy_raw"]
    if raw is None:
        raise ConsoleError("legacy_daily_enabled",
                           "기존 ai-daily.yaml 파일이 없어 비활성 여부를 확인할 수 없으므로 새 일일 리포트를 활성화할 수 없습니다.", 409)
    try:
        legacy = _parse(universal(raw.decode("utf-8")))
    except (ValueError, TypeError, UnicodeDecodeError, yaml.YAMLError, RecursionError):
        legacy = None
    if not isinstance(legacy, dict) or legacy.get("enabled") is not False:
        raise ConsoleError("legacy_daily_enabled",
                           "기존 ai-daily.yaml 일일 수집이 비활성(enabled: false)으로 확인되지 않아 새 일일 리포트를 활성화할 수 없습니다.", 409)


def _payload(payload):
    if not isinstance(payload, dict) or payload.get("kind") not in KINDS:
        raise ConsoleError("invalid_daily_reporting", "kind 는 collection 또는 recipients 여야 합니다.")
    expected = {"kind", "source_hash", *KINDS[payload["kind"]]}
    if set(payload) != expected:
        raise ConsoleError("invalid_daily_reporting", "%s 저장에는 %s 만 입력하세요." % (payload["kind"], ", ".join(sorted(expected))))
    if not isinstance(payload["source_hash"], str) or not HASH.fullmatch(payload["source_hash"]):
        raise ConsoleError("invalid_daily_reporting", "source_hash 형식이 올바르지 않습니다.")
    return payload


def _header(text):
    lines = []
    for line in text.split("\n"):
        if not line.startswith("#"):
            break
        lines.append(line)
    return "\n".join(lines) + "\n" if lines else ""


SNS_MAX_NEW_PER_CHANGE = 5
SNS_TOPIC = re.compile(r"arn:aws:sns:([a-z]{2}(?:-[a-z]+)+-\d{1,2}):(\d{12}):[A-Za-z0-9_-]{1,256}")


def _norm_email(address):
    return str(address).strip().lower()


# Only a topic inside the installation's daily scope is known to be dedicated to daily reports. Any other
# topic may be shared with alarms, so leaving it must never be explained as "unsubscribe these people".
MANUAL_SCOPES = {"install": "설치 범위 안", "outside": "설치 범위 밖", "unknown": "설치 기록이 없어 범위 확인 불가"}
DEDICATED_MANUAL_NOTE = ("일일 보고 전용 토픽(설치 범위 안)에서 빠진 수신자의 구독 중 이 콘솔이 만들지 않은 것은 자동 해지하지 않습니다. "
                         "운영자가 SNS 콘솔에서 직접 해지하세요: %s. 지운 이메일은 파일 변경 내역에 있습니다.")
SHARED_TOPIC_WARNING = ("다음 토픽은 일일 보고 전용 토픽이 아닐 수 있습니다(경보 등 다른 용도와 공유 가능). "
                        "일일 보고 수신 목록에서만 빠졌으며, 구독은 해지하지 마세요. 필요하면 토픽 소유자와 확인하세요: %s.")


def _manual_item(group_id, topic, emails, record):
    scope = "unknown" if record is None else ("install" if BINDING.topic_allowed(record, topic) else "outside")
    return {"group_id": group_id, "topic_arn": topic, "action": "unsubscribe_manually" if scope == "install" else "review_shared_topic",
            "topic_scope": scope, "emails": emails}


def _manual_list(items):
    return "; ".join("%s %s(%s, %d 명)" % (m["group_id"], m["topic_arn"], MANUAL_SCOPES[m["topic_scope"]], len(m["emails"]))
                     for m in items)


LEDGER_REL = ".dbops-state/daily-sns-managed.json"


def read_ledger(repo):
    """Subscriptions this console created: {"entries": [{group_id, topic_arn, email, subscription_arn}]}.
    Only these may ever be unsubscribed by the console. A missing file means none were created."""
    path = safe_path(Path(repo).resolve(), LEDGER_REL)
    if not path.exists():
        return []
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))["entries"]
        keys = {"group_id", "topic_arn", "email", "subscription_arn"}
        if not isinstance(entries, list) or any(not isinstance(e, dict) or set(e) != keys
                                                 or any(not isinstance(value, str) for value in e.values()) for e in entries):
            raise ValueError
        return entries
    except (ValueError, KeyError, TypeError, OSError):
        raise _unavailable("daily_sns_ledger_invalid", "콘솔이 만든 SNS 구독 기록 파일이 손상되어 구독 변경을 거부합니다: " + LEDGER_REL) from None


def write_ledger(repo, entries):
    path = safe_path(Path(repo).resolve(), LEDGER_REL)
    path.parent.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=path.parent,
                                         prefix=path.name + ".", suffix=".tmp", delete=False) as handle:
            name = handle.name
            os.chmod(name, 0o600)
            json.dump({"entries": entries}, handle, indent=1, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


def sns_actions(before_doc, after_doc, ledger=(), record=None):
    """SNS steps implied by a recipients change.

    subscribe: enabled groups with a valid standard-topic ARN, e-mails new for that (group, topic)
    pair. Execution narrows this to the authenticated approver's own address.
    unsubscribe: only ledger entries (subscriptions this console created) that the new document no
    longer wants (e-mail removed, group disabled/removed, topic changed). Everything else that is
    removed is reported as manual work: arbitrary existing subscriptions are never deleted. Manual work
    on a topic inside the installer ``record``'s scope is unsubscribe_manually; on any other topic, or
    without a record, it is review_shared_topic and nobody is told to unsubscribe.
    """
    old = {g["id"]: g for g in (before_doc or {}).get("recipient_groups", [])}
    new = {g["id"]: g for g in after_doc.get("recipient_groups", [])}
    actions, manual, removals, total_added = [], [], [], 0
    managed = {(e["group_id"], e["topic_arn"], e["email"].lower()) for e in ledger}
    for entry in ledger:
        group = new.get(entry["group_id"])
        wanted = (group is not None and group.get("enabled") and group.get("topic_arn") == entry["topic_arn"]
                  and entry["email"].lower() in {_norm_email(e) for e in group["emails"]})
        if not wanted:
            removals.append({"group_id": entry["group_id"], "topic_arn": entry["topic_arn"], "email": entry["email"].lower(),
                             "subscription_arn": entry["subscription_arn"]})
    for group in after_doc.get("recipient_groups", []):
        prior = old.get(group["id"])
        same_topic = bool(prior) and prior.get("topic_arn") == group.get("topic_arn")
        known = {_norm_email(e) for e in prior["emails"]} if same_topic else set()
        if prior and prior.get("enabled") and prior.get("topic_arn"):
            kept = {_norm_email(x) for x in group["emails"]} if group.get("enabled") and same_topic else set()
            gone = sorted(e for e in prior["emails"]
                          if _norm_email(e) not in kept and (group["id"], prior["topic_arn"], _norm_email(e)) not in managed)
            if gone:
                manual.append(_manual_item(group["id"], prior["topic_arn"], gone, record))
        if not group.get("enabled") or not group.get("topic_arn"):
            continue
        if not SNS_TOPIC.fullmatch(group["topic_arn"]):
            raise ConsoleError("invalid_topic_arn", "활성 수신 그룹의 SNS 토픽은 표준 토픽 ARN(arn:aws:sns:리전:계정:이름, FIFO 불가)이어야 합니다: " + group["id"])
        added = sorted({_norm_email(e) for e in group["emails"]} - known)
        total_added += len(added)
        # A touched group lists every address as a candidate: the approver may already be saved in it
        # and still need to subscribe. Execution narrows this to the authenticated approver only.
        touched = prior is None or any(prior.get(k) != group.get(k) for k in set(prior) | set(group))
        candidates = sorted({_norm_email(e) for e in group["emails"]}) if touched else []
        if candidates:
            actions.append({"group_id": group["id"], "topic_arn": group["topic_arn"], "subscribe": candidates})
    for gid, prior in old.items():
        if gid in new or not (prior.get("enabled") and prior.get("topic_arn")):
            continue
        gone = sorted(e for e in prior["emails"] if (gid, prior["topic_arn"], _norm_email(e)) not in managed)
        if gone:
            manual.append(_manual_item(gid, prior["topic_arn"], gone, record))
    total = total_added
    if total > SNS_MAX_NEW_PER_CHANGE:
        raise ConsoleError("too_many_new_recipients", "한 번의 변경에서 새로 구독 신청할 수 있는 이메일은 최대 %d 개입니다(요청 %d). 나누어 승인하세요." % (SNS_MAX_NEW_PER_CHANGE, total))
    return actions, manual, removals


def _render(header, document):
    return header + yaml.safe_dump(document, sort_keys=False, allow_unicode=True, default_flow_style=False, width=4096)


def plan(repo, payload):
    payload = _payload(payload)
    snapshot = _snapshot(repo)
    if payload["source_hash"] != snapshot["hash"]:
        raise _source_changed()
    before, current = _current(snapshot)
    kind = payload["kind"]
    merged = {**current, **{field: payload[field] for field in KINDS[kind]}}
    normalized = _validate(snapshot["module"], merged, payload)
    if normalized == current:
        raise ConsoleError("no_change", "변경된 값이 없습니다.")
    if normalized.get("enabled") is True:
        _legacy_guard(snapshot)
    install = _installation(repo, snapshot["install_raw"])
    if install["record"] is not None:
        # Only the section being saved is refused, so either section can be corrected first.
        problems = _scope_problems(install["record"], normalized, {kind})
        if problems:
            raise ConsoleError(problems[0][0], " ".join(message for _, message in problems))
    after = _render(_header(before), normalized)
    try:
        reparsed = _parse(after)
    except (ValueError, TypeError, yaml.YAMLError):
        reparsed = None
    if reparsed != normalized or _validate(snapshot["module"], reparsed) != normalized:
        raise ConsoleError("render_mismatch", "렌더링한 설정이 검증 결과와 일치하지 않아 저장하지 않습니다.", 500)
    previous = {"kind": kind, **{field: current.get(field) for field in KINDS[kind]}}
    actions, manual, removals = (sns_actions(current, normalized, read_ledger(repo), install["record"])
                                 if kind == "recipients" else ([], [], []))
    _confirm(repo, snapshot)
    sns = {"subscribe": actions, "unsubscribe_managed": removals, "manual": manual, "max_new_per_change": SNS_MAX_NEW_PER_CHANGE,
           "unsubscribe": "console_managed_only"} if kind == "recipients" else None
    notes = ["로컬 설정 파일만 저장합니다. 운영 런타임·SNS 구독·메일 발송은 변경하지 않습니다.",
             "수집 설정 저장은 수신 그룹을, 수신 설정 저장은 수집 설정을 유지합니다."]
    blocked = install["variant"] == "production" and not install["publishable"]
    if removals and not blocked:
        notes.append("[운영 반영] 시 이 콘솔이 만든 구독 %d 건만 해지합니다. 그 외 기존 구독은 건드리지 않습니다." % len(removals))
    if actions and not blocked:
        notes.append("[운영 반영]을 승인하면 운영 반영 실행자 본인의 검증된 이메일(서버가 확인한 이메일, 로컬 로그인 사용자는 해당 없음)만 SNS 구독 신청합니다. "
                     "다른 수신자는 일괄 추가하지 않으며 본인이 직접 구독 신청해야 합니다(발송 없음). "
                     "수신자가 확인 메일에서 승인하기 전에는 '확인 대기'이며 보고 발송은 구독자 집합이 설정과 같아질 때까지 차단됩니다.")
    dedicated = [m for m in manual if m["action"] == "unsubscribe_manually"]
    shared = [m for m in manual if m["action"] == "review_shared_topic"]
    if dedicated:
        notes.append(DEDICATED_MANUAL_NOTE % _manual_list(dedicated))
    publish_plan = _publish_plan(install)
    refused = None
    if publish_plan:
        notes.append("[운영 반영]은 저장한 설정을 수집기 ConfigMap(ai-daily-reporting-config)에 게시하고 바이트 단위로 읽어 확인합니다. 수집기는 60초 주기로 다시 읽으며, 수집기가 배포돼 있지 않으면 게시하지 않습니다.")
        notes.append(FIRST_DAY)
    elif install["variant"] == "production":
        refused = {"code": install["code"], "reason": install["reason"]}
        notes.append("[운영 반영]은 하지 않습니다(수집기 게시·SNS 구독 변경 없음): " + install["reason"])
    else:
        notes.append(WORKSHOP_REASON)
    whole = _scope_problems(install["record"], normalized, set(KINDS) - {kind}) if install["record"] else []
    if whole:
        notes.append("다른 설정 영역에 설치 범위 밖 값이 있어 [운영 반영]이 거부됩니다. 먼저 고치세요: " + " ".join(m for _, m in whole))
    operational = install["variant"] == "workshop" or (install["publishable"] and not whole)
    plan = {
        "live_supported": operational and bool(actions or removals or publish_plan), "requires_redeploy": True,
        "runtime_status": "config_only", "runtime_observation": "not_observed", "kind": kind, "source": CONFIG_REL,
        "source_hash": snapshot["hash"], "bindings": snapshot["bindings"], "enabled": normalized.get("enabled"),
        "notes": notes}
    if sns is not None:
        plan["sns"] = sns
    if publish_plan:
        plan["publish"] = publish_plan
    if refused:
        plan["publish_refused"] = refused
    warnings = _warnings(normalized, kind, install["config"], _capabilities(snapshot["module"])["node_username"])
    if shared:
        warnings.insert(0, SHARED_TOPIC_WARNING % _manual_list(shared))
    if warnings:
        plan["warnings"] = warnings
    return [{"path": CONFIG_REL, "before_text": before, "after_text": after}], previous, plan


SYNC_REL = "ai-agent/setup/daily-reporting-sync.sh"
LEGACY_CONFIG_REL = "ai-agent/config/ai-daily.yaml"
PUBLISH_NAMESPACE = "db-monitoring"
PUBLISH_TIMEOUT = 120
VERSION_RE = re.compile(r"console-[0-9a-f]{32}")


def _publish_plan(install):
    """Publication of the saved files to the collector's ConfigMap exists only for a deployed
    (production) workspace whose installer record is turned on; a workshop/offline copy keeps the
    local-save-only behaviour."""
    if not install["publishable"]:
        return None
    record = install["record"]
    return {"namespace": record["namespace"], "configmap": record["configmap"], "deployment": record["deployment"],
            "image": record["image"],
            "commands": ["NAMESPACE=%s bash %s publish --version <saved-files-hash>" % (record["namespace"], SYNC_REL)],
            "verify": ["NAMESPACE=%s bash %s verify --version <saved-files-hash>" % (record["namespace"], SYNC_REL)],
            "requires": "설치 마법사 애드온이 배포한 일일 수집기(%s)가 실행 중이어야 합니다." % record["deployment"]}


def publish_version(repo):
    """Same digest the sync script computes: sha256(reporting bytes + NUL + legacy bytes + NUL)[:32]."""
    root = Path(repo).resolve()
    digest = hashlib.sha256()
    for rel in (CONFIG_REL, LEGACY_CONFIG_REL):
        raw = _read(root, rel)
        if raw is None:
            raise _unavailable("daily_reporting_unavailable", "게시할 설정 파일이 없습니다: " + rel)
        digest.update(raw + b"\0")
    return "console-" + digest.hexdigest()[:32]


def _run(runner, repo, argv):
    try:
        result = runner(argv, cwd=str(Path(repo).resolve()), timeout=PUBLISH_TIMEOUT)
    except ConsoleError as exc:
        if exc.code == "kube_pin_rejected":
            return {"returncode": 6, "stderr_tail": exc.code}
        return {"returncode": None, "stderr_tail": exc.code}
    except Exception as exc:
        return {"returncode": None, "stderr_tail": type(exc).__name__}
    return result if isinstance(result, dict) else {"returncode": None}


def _tail(result):
    return str(result.get("stderr") or result.get("stderr_tail") or result.get("stdout") or result.get("stdout_tail") or "").strip()[-400:]


def _binding_refusal(repo, approved_bindings):
    if not isinstance(approved_bindings, dict) or CONFIG_REL not in approved_bindings or not all(
            isinstance(key, str) for key in approved_bindings) or not all(
            value is None or isinstance(value, str) and HASH.fullmatch(value) for value in approved_bindings.values()):
        return {"status": "not_executed", "steps": [], "readback": [],
                "notes": ["승인된 소스 바인딩이 없어 SNS·클러스터를 변경하지 않았습니다."]}
    try:
        current = _source_bytes(repo)["bindings"]
    except (ConsoleError, OSError):
        return {"status": "not_executed", "steps": [], "readback": [],
                "notes": ["게시 소스 바이트를 확인할 수 없어 SNS·클러스터를 변경하지 않았습니다."]}
    drift = sorted(key for key in (set(approved_bindings) | set(current)) - {CONFIG_REL}
                   if key not in approved_bindings or key not in current or approved_bindings[key] != current[key])
    if drift:
        return {"status": "not_executed", "steps": [], "readback": [],
                "notes": ["승인 이후 게시 도구·검증 코드·기존 설정·설치 기록이 바뀌어 SNS·클러스터를 변경하지 않았습니다: " + ", ".join(drift)[:300]]}
    return None


def _installation_refusal(repo):
    """None when the saved document may reach SNS or the cluster, else a ``not_executed`` result.

    A production workspace needs an installer record that is turned on and a saved document inside
    its scope. The workshop variant has no collector publication (namespace observability) and keeps
    its SNS-only behaviour."""
    from .settings import variant
    if variant(repo) != "production":
        return None
    try:
        snapshot = _snapshot(repo)
        install = _installation(repo, snapshot["install_raw"])
        if not install["publishable"]:
            raise ConsoleError(install["code"], install["reason"])
        _, saved = _current(snapshot)
    except ConsoleError as exc:
        return {"status": "not_executed", "steps": [], "readback": [], "reason": exc.code,
                "notes": ["SNS·클러스터를 변경하지 않았습니다: " + exc.message]}
    problems = _scope_problems(install["record"], saved, set(KINDS))
    if problems:
        return {"status": "not_executed", "steps": [], "readback": [], "reason": problems[0][0],
                "notes": ["저장된 설정에 설치 범위 밖 값이 있어 SNS·클러스터를 변경하지 않았습니다."] + [m for _, m in problems]}
    return None


def publish(repo, runner, approved_bindings=None):
    """Publish + byte-exact readback of the saved files. ``not_executed`` means nothing was written."""
    refusal = _binding_refusal(repo, approved_bindings) or _installation_refusal(repo)
    if refusal:
        return refusal
    try:
        version = publish_version(repo)
    except ConsoleError as exc:
        return {"status": "not_executed", "steps": [], "readback": [], "notes": [exc.message]}
    script = ["bash", SYNC_REL]
    step = _run(runner, repo, script + ["publish", "--version", version])
    code = step.get("returncode")
    steps = [{"id": "publish-daily-reporting", "kind": "publish", "ok": code == 0, "returncode": code}]
    if code != 0:
        steps[0]["error_tail"] = _tail(step)
        refused = code in (2, 3, 4, 6)
        notes = ["게시하지 않았습니다. 클러스터는 바뀌지 않았습니다." if refused else
                 "게시 결과가 불명확합니다(failed_state_unknown). ConfigMap 실제 상태를 확인하기 전에는 자동으로 다시 시도하지 마세요."]
        if code == 6:
            steps[0]["reason"] = "kube_pin_rejected"
            notes.append("kube_pin_rejected: 통합 바인딩 경로(--central-bind-installer)의 설치 pin 검증이 필요합니다. pin이 없거나 현재 kubeconfig와 다르면 쓰기 전에 거부됩니다.")
        if code == 7:
            steps[0]["reason"] = "failed_state_unknown"
            notes.append("ConfigMap 적용 단계 실패 또는 적용 후 클러스터 pin 재확인 실패입니다. 게시 여부가 불명확하니 ConfigMap과 kubeconfig 컨텍스트를 확인하세요.")
        if code == 4:
            notes.append("일일 수집기 ConfigMap 존재를 확인할 수 없습니다. 배포 상태·접근 권한·연결을 확인하세요.")
        return {"status": "not_executed" if refused else "failed", "steps": steps, "readback": [], "notes": notes}
    back = _run(runner, repo, script + ["verify", "--version", version])
    ok = back.get("returncode") == 0
    readback = [{"id": "verify-daily-reporting", "kind": "readback", "ok": ok, "returncode": back.get("returncode")}]
    if not ok:
        readback[0]["error_tail"] = _tail(back)
    return {"status": "published_pending" if ok else "failed", "steps": steps, "readback": readback, "version": version,
            "notes": ["ConfigMap 게시와 바이트 읽기 확인을 마쳤습니다. 수집기는 마운트된 파일을 60초 주기로 다시 읽으므로 적용 완료는 '검증됨'이 아니라 '반영 대기'입니다."
                      if ok else "게시 후 읽기 확인에 실패했습니다. 실제 상태를 확인하세요."]}


def deploy(repo, change, runner, sns_client_factory=None, principal=None):
    """Operational apply of a saved daily_reporting change: SNS part (if planned), then ConfigMap publish."""
    plan = change.get("plan") or {}
    refusal = _binding_refusal(repo, plan.get("bindings")) or _installation_refusal(repo)
    if refusal:
        return refusal
    results = []
    sns = plan.get("sns") or {}
    if sns.get("subscribe") or sns.get("unsubscribe_managed"):
        results.append(execute(repo, change, sns_client_factory=sns_client_factory, principal=principal))
    if plan.get("publish"):
        results.append(publish(repo, runner, plan.get("bindings")))
    if not results:
        return {"status": "not_executed", "steps": [], "readback": [], "notes": ["승인된 계획에 운영 반영 항목이 없습니다."]}
    statuses = [r["status"] for r in results]
    if all(x == "not_executed" for x in statuses):
        status = "not_executed"
    elif any(x == "failed" for x in statuses):
        status = "partial" if "published_pending" in statuses else "failed"
    elif "not_executed" in statuses:
        status = "partial" if "published_pending" in statuses else "not_executed"
    else:
        status = "published_pending"
    merged = {"status": status, "steps": [], "readback": [], "notes": []}
    for r in results:
        merged["steps"] += r.get("steps", [])
        merged["readback"] += r.get("readback", [])
        merged["notes"] += r.get("notes", [])
    return merged


def _gateway_class(repo):
    snapshot = _snapshot(repo)
    alias = _LOADED.get(str(Path(repo).resolve()))
    if not alias or snapshot["bindings"].get(PACKAGE_REL + "/reporting_sns.py") is None:
        raise _unavailable("daily_reporting_validator_unavailable", "SNS 모듈(reporting_sns.py)이 없습니다.")
    return importlib.import_module(alias + ".reporting_sns").SnsGateway


def _default_sns_client(region):
    import boto3
    from botocore.config import Config
    return boto3.client("sns", region_name=region, config=Config(retries={"total_max_attempts": 1}))


def _mask(email):
    return email[:1] + "***@" + email.partition("@")[2]


def execute(repo, change, sns_client_factory=None, principal=None):
    """Apply the approved SNS part of a saved recipients change.

    * subscribe: only the authenticated principal's own address (``principal`` is the server-side
      login name, never a UI-supplied value) and only when the approved plan lists it for an active
      group with a real standard topic. Other recipients are never bulk-added; they subscribe themselves.
    * unsubscribe: only subscriptions recorded in this console's ledger, matched by endpoint and ARN.
    * never publishes. Result is ``published_pending`` (confirmations outstanding) or ``failed``.
    """
    sns = ((change.get("plan") or {}).get("sns")) or {}
    approved = sns.get("subscribe") or []
    removals = sns.get("unsubscribe_managed") or []
    if not approved and not removals:
        return {"status": "not_executed", "steps": [], "readback": [],
                "notes": ["승인된 계획에 SNS 구독 변경이 없어 SNS를 호출하지 않았습니다."]}
    refusal = _binding_refusal(repo, (change.get("plan") or {}).get("bindings")) or _installation_refusal(repo)
    if refusal:
        return refusal
    me = _norm_email(principal) if isinstance(principal, str) and "@" in principal else None
    factory = sns_client_factory or _default_sns_client
    snapshot = _snapshot(repo)
    _, saved = _current(snapshot)
    groups = {g["id"]: g for g in saved["recipient_groups"]}
    ledger = read_ledger(repo)
    for item in approved:
        group = groups.get(item["group_id"])
        if (group is None or not group["enabled"] or group["topic_arn"] != item["topic_arn"]
                or not SNS_TOPIC.fullmatch(group["topic_arn"])
                or not set(item["subscribe"]) <= {_norm_email(e) for e in group["emails"]}):
            return {"status": "not_executed", "steps": [], "readback": [],
                    "notes": ["저장된 수신 그룹이 승인된 계획과 달라 SNS를 호출하지 않았습니다: " + str(item.get("group_id"))[:64]]}
    for item in removals:
        if not any(e == item for e in ledger):
            return {"status": "not_executed", "steps": [], "readback": [],
                    "notes": ["콘솔이 만든 구독 기록과 달라 해지하지 않았습니다."]}
    Gateway = _gateway_class(repo)
    steps, readback, failed, skipped, orphan = [], [], False, [], False
    try:
        for item in removals:
            region = item["topic_arn"].split(":")[3]
            client = factory(region)
            live = [x for x in Gateway(client, region).subscriptions(item["topic_arn"])
                    if x.get("SubscriptionArn") in (item["subscription_arn"], "PendingConfirmation") and x.get("Protocol") == "email"
                    and _norm_email(x.get("Endpoint")) == item["email"]]
            if live:
                client.unsubscribe(SubscriptionArn=item["subscription_arn"])
                steps.append({"id": "unsubscribe-%s" % item["group_id"], "kind": "sns_unsubscribe", "ok": True,
                              "endpoint": _mask(item["email"])})
            else:
                steps.append({"id": "unsubscribe-%s" % item["group_id"], "kind": "sns_unsubscribe", "ok": True,
                              "endpoint": _mask(item["email"]), "detail": "이미 없음"})
            ledger = [e for e in ledger if e != item]
            try:
                write_ledger(repo, ledger)
            except Exception:
                orphan = True
                steps.append({"id": "ledger-%s" % item["group_id"], "kind": "ledger_write", "ok": False,
                              "detail": "구독 해지 후 기록 파일 쓰기 실패: SNS 상태 수동 확인 필요"})
                raise
        for item in approved:
            group = groups[item["group_id"]]
            topic = group["topic_arn"]
            region = topic.split(":")[3]
            mine = [e for e in item["subscribe"] if e == me]
            skipped += [{"group_id": item["group_id"], "endpoint": _mask(e)} for e in item["subscribe"] if e != me]
            gateway = Gateway(factory(region), region)
            before = gateway.verify(group) if mine else None
            for email in mine:
                if email in {m.lower() for m in before["missing"]}:
                    try:
                        response = gateway.client.subscribe(TopicArn=topic, Protocol="email", Endpoint=email,
                                                            ReturnSubscriptionArn=True)
                    except Exception:
                        orphan = True
                        raise
                    arn = str(response.get("SubscriptionArn", ""))
                    if arn.startswith(topic + ":") and len(arn) > len(topic) + 1:
                        ledger.append({"group_id": item["group_id"], "topic_arn": topic, "email": email, "subscription_arn": arn})
                        try:
                            write_ledger(repo, ledger)
                        except Exception as exc:
                            orphan = True
                            steps.append({"id": "ledger-%s" % item["group_id"], "kind": "ledger_write", "ok": False,
                                          "detail": "기록 파일 쓰기 실패: %s" % type(exc).__name__})
                            raise
                        steps.append({"id": "subscribe-%s" % item["group_id"], "kind": "sns_subscribe", "ok": True,
                                      "endpoint": _mask(email), "recorded": True})
                    else:
                        orphan = True
                        steps.append({"id": "subscribe-%s" % item["group_id"], "kind": "sns_subscribe", "ok": False,
                                      "endpoint": _mask(email), "detail": "SNS 응답 ARN 불명: 구독 상태 수동 확인 필요"})
                        raise ValueError("subscription ARN unavailable")
                else:
                    steps.append({"id": "skip-%s" % item["group_id"], "kind": "sns_subscribe", "ok": True,
                                  "endpoint": _mask(email), "detail": "이미 구독 또는 확인 대기"})
            if mine:
                after = gateway.verify(group)
                readback.append({"group_id": item["group_id"], "ok": after["ok"], "problems": after["problems"],
                                 "desired": after["desired"], "confirmed": after["confirmed"], "pending": after["pending"],
                                 "missing_count": len(after["missing"]), "extra_count": len(after["extra"])})
    except Exception as exc:
        failed = True
        steps.append({"id": "sns", "kind": "sns", "ok": False, "detail": "SNS 호출 실패: %s" % type(exc).__name__})
    notes = ["구독 신청·콘솔이 만든 구독 해지만 수행했습니다. 발송은 하지 않았습니다.",
             "수신자가 확인 메일을 승인하기 전에는 '확인 대기'이며, 실행기는 구독자 집합이 설정과 정확히 같아질 때까지 보고를 발송하지 않습니다."]
    if skipped:
        notes.append("운영 반영 실행자 본인의 검증된 이메일이 아니어서 구독 신청하지 않은 수신자 %d 명: 각자 직접 구독 신청해야 합니다." % len(skipped))
    if approved and me is None:
        notes.append("실행자의 검증된 이메일(Cognito email_verified)이 없어(로컬 로그인 사용자 포함) 본인 이메일을 확인할 수 없으므로 구독 신청을 하지 않았습니다.")
    if orphan:
        notes.append("구독 신청은 이미 SNS에 생성됐을 수 있으나 콘솔 기록(.dbops-state)에 남기지 못했습니다. 기록이 없으면 이 콘솔은 해당 구독을 해지하지 않으니 "
                     "SNS 콘솔에서 해당 토픽의 구독을 수동으로 확인하고 불필요하면 직접 해지하세요.")
    if failed:
        notes.append("일부 단계가 실패했습니다. SNS 실제 상태를 확인하기 전에는 자동으로 다시 시도하지 마세요.")
    status = "failed" if failed else ("published_pending" if steps else "not_executed")
    return {"status": status, "steps": steps, "readback": readback, "skipped": skipped, "notes": notes}
