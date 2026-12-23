"""Installer record of the daily collector (installer .generated/daily-reporting-binding.json).

Standard library only and free of package imports: the unified launcher loads this file by path to
decide whether the record is copied into the central workspace, and the console imports it to decide
what a daily_reporting document may name. One set of rules for both, so a copied record is one the
console accepts. A record that is malformed or names another installation is never used.
"""
import json
import re

SCHEMA = "dbops.daily-reporting.binding/v1"
GENERATED_NAME = "daily-reporting-binding.json"
COPY_REL = ".dbops-state/" + GENERATED_NAME
NAMESPACE = "db-monitoring"
# ai-agent/setup/daily-reporting-sync.sh publishes to exactly these objects.
DEPLOYMENT = "ai-daily-reporting"
CONFIGMAP = "ai-daily-reporting-config"
MAX_BYTES = 64 * 1024
IDENTITY = ("project", "region", "account_id", "cluster")
KEYS = frozenset(IDENTITY + ("schema", "namespace", "enabled", "image", "role_arn", "storage", "default_topic_arn",
                             "topic_name_prefix", "secret_name_prefixes", "secret_arns", "deployment", "configmap",
                             "written_at"))
STORAGE_KEYS = ("bucket", "prefix", "kms_key_arn")
MAX_LIST = 256

_ACCOUNT = re.compile(r"[0-9]{12}")
_REGION = re.compile(r"[a-z]{2}(?:-[a-z]+)+-[0-9]{1,2}")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}")
# The same formats daily.reporting_config.validate accepts for storage, so a record's storage can be saved.
_BUCKET = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
_PREFIX = re.compile(r"[A-Za-z0-9][A-Za-z0-9/_.-]{0,255}")
_KMS_KEY_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|mrk-[0-9a-f]{32}")
_TOPIC_NAME = re.compile(r"[A-Za-z0-9_-]{1,256}")
_SECRET_NAME = re.compile(r"[A-Za-z0-9/_+=.@-]{1,512}")
_SECRET_SUFFIX = re.compile(r"-[A-Za-z0-9]{6}")
_ROLE_PATH = re.compile(r"(?:[A-Za-z0-9+=,.@_-]{1,64}/){0,8}[A-Za-z0-9+=,.@_-]{1,64}")
_WRITTEN_AT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")

REFUSALS = {
    "daily_binding_absent": "설치 기록(일일 보고 바인딩)이 없습니다. 설치 마법사의 애드온에서 일일 보고 이미지를 준비하고 켠 뒤 적용하세요.",
    "daily_binding_disabled": "설치 마법사에서 일일 보고가 꺼져 있습니다(수집기 대기). 설치 마법사의 애드온에서 일일 보고를 켜고 적용하세요.",
    "daily_binding_invalid": "설치 기록(일일 보고 바인딩)의 형식이 올바르지 않아 사용하지 않습니다. 설치 마법사의 애드온에서 다시 적용하세요.",
    "daily_binding_other_installation": "설치 기록이 현재 설치(project·region·account·cluster)와 달라 사용하지 않습니다. 설치 마법사의 애드온에서 다시 적용하세요.",
    "daily_binding_namespace": "설치 기록의 네임스페이스가 db-monitoring 이 아니어서 사용하지 않습니다. 워크샵 구성(observability)은 일일 수집기 운영 반영 범위 밖입니다. 설치형 배포라면 설치 마법사의 애드온에서 다시 적용하세요.",
}


def _object(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


def _constant(_name):
    raise ValueError("non-finite number")


def parse(raw, expected):
    """(record, "") when ``raw`` is a well-formed record of the installation ``expected`` names
    ({project, region, account_id, cluster}); otherwise (None, refusal code)."""
    if not isinstance(raw, (bytes, bytearray)) or not 0 < len(raw) <= MAX_BYTES:
        return None, "daily_binding_invalid"
    try:
        doc = json.loads(bytes(raw).decode("utf-8"), object_pairs_hook=_object, parse_constant=_constant)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None, "daily_binding_invalid"
    return check(doc, expected)


def _strings(value, pattern, limit=MAX_LIST):
    return isinstance(value, list) and len(value) <= limit and all(
        isinstance(item, str) and pattern.fullmatch(item) for item in value) and len(set(value)) == len(value)


def check(doc, expected):
    if not isinstance(doc, dict) or set(doc) != KEYS or doc.get("schema") != SCHEMA:
        return None, "daily_binding_invalid"
    if not isinstance(expected, dict) or any(not isinstance(expected.get(key), str) or doc.get(key) != expected[key]
                                             for key in IDENTITY):
        return None, "daily_binding_other_installation"
    project, region, account = doc["project"], doc["region"], doc["account_id"]
    if not _ACCOUNT.fullmatch(account) or not _REGION.fullmatch(region) or not _NAME.fullmatch(project) \
            or not _NAME.fullmatch(doc["cluster"]):
        return None, "daily_binding_invalid"
    if doc["namespace"] != NAMESPACE:
        return None, "daily_binding_namespace"
    if doc["deployment"] != DEPLOYMENT or doc["configmap"] != CONFIGMAP or not isinstance(doc["enabled"], bool):
        return None, "daily_binding_invalid"
    image = re.escape("%s.dkr.ecr.%s.amazonaws.com/%s/daily-reporting@sha256:" % (account, region, project))
    role = "arn:aws:iam::%s:role/" % account
    if not isinstance(doc["image"], str) or not re.fullmatch(image + r"[0-9a-f]{64}", doc["image"]) \
            or not isinstance(doc["role_arn"], str) or not doc["role_arn"].startswith(role) \
            or not _ROLE_PATH.fullmatch(doc["role_arn"][len(role):]):
        return None, "daily_binding_invalid"
    storage = doc["storage"]
    if not isinstance(storage, dict) or set(storage) != set(STORAGE_KEYS) \
            or not all(isinstance(storage[key], str) for key in STORAGE_KEYS):
        return None, "daily_binding_invalid"
    prefix, kms = storage["prefix"], "arn:aws:kms:%s:%s:key/" % (region, account)
    if not _BUCKET.fullmatch(storage["bucket"]) or not _PREFIX.fullmatch(prefix) \
            or prefix.endswith("/") or "//" in prefix or ".." in prefix \
            or not storage["kms_key_arn"].startswith(kms) or not _KMS_KEY_ID.fullmatch(storage["kms_key_arn"][len(kms):]):
        return None, "daily_binding_invalid"
    topic_prefix = doc["topic_name_prefix"]
    if topic_prefix != project + "-daily-" or not isinstance(doc["default_topic_arn"], str) \
            or not topic_allowed(doc, doc["default_topic_arn"]):
        return None, "daily_binding_invalid"
    secret_head = "arn:aws:secretsmanager:%s:%s:secret:" % (region, account)
    if not _strings(doc["secret_name_prefixes"], _SECRET_NAME, 32) \
            or not _strings(doc["secret_arns"], re.compile(re.escape(secret_head) + _SECRET_NAME.pattern)):
        return None, "daily_binding_invalid"
    if not isinstance(doc["written_at"], str) or not _WRITTEN_AT.fullmatch(doc["written_at"]):
        return None, "daily_binding_invalid"
    return doc, ""


def topic_allowed(record, arn):
    """A standard topic of the record's account and region whose name starts with its topic prefix."""
    head = "arn:aws:sns:%s:%s:" % (record["region"], record["account_id"])
    if not isinstance(arn, str) or not arn.startswith(head):
        return False
    name = arn[len(head):]
    return bool(_TOPIC_NAME.fullmatch(name)) and name.startswith(record["topic_name_prefix"])


def _same_secret(left, right):
    """Equal ARNs, or one is the other plus the six-character suffix Secrets Manager appends."""
    if left == right:
        return True
    longer, shorter = (left, right) if len(left) > len(right) else (right, left)
    return longer.startswith(shorter) and bool(_SECRET_SUFFIX.fullmatch(longer[len(shorter):]))


def _under_prefix(name, prefixes):
    """``name`` starts with an allowed prefix and has no empty, "." or ".." segment, so it cannot only
    look as if it sat under that prefix."""
    segments = name.split("/")
    return "" not in segments and not {".", ".."} & set(segments) and any(name.startswith(p) for p in prefixes)


def secret_allowed(record, secret_id, node_region):
    """Whether the collector role the installer granted can read ``secret_id``:
    (a) a secret name starting with an allowed prefix, read in the record's region,
    (b) an ARN of the record's account and region whose name starts with an allowed prefix, or
    (c) one of the record's secret ARNs (installer config databases[*][*].password_secret_arn or
    auth_token_secret_arn, the ElastiCache AUTH token)."""
    if not isinstance(secret_id, str) or not secret_id:
        return False
    prefixes = record["secret_name_prefixes"]
    if secret_id.startswith("arn:"):
        head = "arn:aws:secretsmanager:%s:%s:secret:" % (record["region"], record["account_id"])
        name = secret_id[len(head):] if secret_id.startswith(head) else ""
        if not _SECRET_NAME.fullmatch(name):
            return False
        return _under_prefix(name, prefixes) or any(_same_secret(secret_id, arn) for arn in record["secret_arns"])
    return bool(_SECRET_NAME.fullmatch(secret_id)) and node_region == record["region"] and _under_prefix(secret_id, prefixes)


def storage_matches(record, storage):
    return isinstance(storage, dict) and all(storage.get(key) == record["storage"][key] for key in STORAGE_KEYS)
