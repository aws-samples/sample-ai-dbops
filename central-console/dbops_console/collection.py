"""dbops_console.collection — 수집 주기(3단계)·일일 수집 설정의 읽기/검증/변경안 생성.

이 모듈은 파일을 쓰지 않는다. `build_changes()` 는 변경안
`[{"path","before_text","after_text","before_sha256"}]` 만 돌려주고, 실제 기록은
store 가 트랜잭션으로 수행한다(저장 != 배포).

단일 진실 소스:
  주기 규격(realtime 초 1~60 / standard 분 1~60 / deep 시간 1~24)과 설정 파일의 min/max
  좁히기는 scripts/lib/dbops_intervals 와 동일한 규칙을 쓴다(테스트가 SPEC 동일성을 검증).
  일일 수집(enabled/time/timezone)은 scripts/lib/dbops_daily/config.py 의 validate 를
  그대로 호출해 판정한다 — 콘솔이 더 느슨한 두 번째 정책을 만들지 않는다.

주석 보존: YAML 을 safe_dump 으로 재작성하면 이 파일의 설명/티어 주석이 모두 사라지므로
  해당 키 '한 줄만' 치환한 뒤 전체를 다시 파싱해 검증한다.
"""
from __future__ import annotations

import hashlib
import importlib.util
import re
import sys
from pathlib import Path, PurePosixPath

import yaml

CONFIG_REL = "custom-metrics/monitoring-config.yaml"

TIERS = ("realtime", "standard", "deep")
TIER_SPEC = {
    "realtime": {"unit": "seconds", "min": 1, "max": 60, "default": 10},
    "standard": {"unit": "minutes", "min": 1, "max": 60, "default": 1},
    "deep": {"unit": "hours", "min": 1, "max": 24, "default": 1},
}
UNIT_SUFFIX = {"seconds": "s", "minutes": "m", "hours": "h"}
UNIT_SECONDS = {"seconds": 1, "minutes": 60, "hours": 3600}

DAILY_FIELDS = ("enabled", "time", "timezone")
_TIME_RE = re.compile(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
_TZ_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_+./-]{0,99}$")

MAX_FILE_BYTES = 1 << 20


class ConfigError(ValueError):
    """콘솔 설정 도메인 입력 오류(사용자에게 보여도 안전한 메시지만 담는다)."""


# ─────────────────────────────────────────────────────────────────────────────
# 공용 1차 유틸 — settings / custom_scripts / apply_config 가 이 구현만 쓴다.
# ─────────────────────────────────────────────────────────────────────────────
def repo_root(repo) -> Path:
    root = Path(repo).resolve()
    if not root.is_dir():
        raise ConfigError("repository path is not a directory")
    return root


def safe_repo_path(repo, relative: str) -> Path:
    """레포 안의 일반 파일 경로만 돌려준다(상위 경로 탈출·심볼릭 링크·NUL 거부)."""
    root = repo_root(repo)
    if not isinstance(relative, str) or not relative or len(relative) > 400:
        raise ConfigError("file path must be a non-empty relative path")
    if "\x00" in relative or "\\" in relative or ":" in relative or relative.startswith("/"):
        raise ConfigError("file path contains characters that are not allowed")
    parts = PurePosixPath(relative).parts
    if not parts or any(p in {"", ".", "..", ".git"} for p in parts):
        raise ConfigError("file path must not traverse directories")
    target = root.joinpath(*parts)
    for parent in [target, *target.parents]:
        if parent == root:
            break
        if parent.is_symlink():
            raise ConfigError("symbolic links are not managed by the console")
    if not target.resolve().is_relative_to(root):
        raise ConfigError("file path escapes the repository root")
    return target


def read_text(path: Path, *, limit: int = MAX_FILE_BYTES) -> str:
    size = path.stat().st_size
    if size > limit:
        raise ConfigError("file is larger than the console limit (%d bytes)" % limit)
    return path.read_text(encoding="utf-8")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def file_change(repo, relative: str, after_text: str) -> dict:
    """store 공통 변경안 한 건. 내용이 같으면 None(변경 없음)."""
    path = safe_repo_path(repo, relative)
    before = read_text(path) if path.is_file() else None
    if before == after_text:
        return None
    return {
        "path": relative,
        "before_text": before,
        "after_text": after_text,
        "before_sha256": sha256_text(before) if before is not None else None,
    }


def load_repo_module(repo, relative: str, alias: str):
    """레포의 기존 검증 모듈을 '파일 경로로' 적재한다(sys.path 를 건드리지 않는다)."""
    path = safe_repo_path(repo, relative)
    if not path.is_file():
        raise ConfigError("required repository module is missing: %s" % relative)
    name = "_dbops_console_%s_%s" % (alias, sha256_text(str(path))[:12])
    cached = sys.modules.get(name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        raise ConfigError("cannot load repository module %s" % relative)
    return module


def safe_yaml(text: str, source: str):
    """SafeLoader 전용 파싱(임의 태그/객체 생성 금지)."""
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError("%s: invalid YAML (%s)" % (source, _short(exc)))


def safe_yaml_all(text: str, source: str):
    try:
        return [d for d in yaml.safe_load_all(text) if d is not None]
    except yaml.YAMLError as exc:
        raise ConfigError("%s: invalid YAML (%s)" % (source, _short(exc)))


def _short(exc, limit: int = 200) -> str:
    return str(exc).replace("\n", " ")[:limit]


# ─────────────────────────────────────────────────────────────────────────────
# 설정 파일 읽기
# ─────────────────────────────────────────────────────────────────────────────
def _config_path(repo) -> Path:
    path = safe_repo_path(repo, CONFIG_REL)
    if not path.is_file():
        raise ConfigError("%s not found in this repository" % CONFIG_REL)
    return path


def _document(repo):
    text = read_text(_config_path(repo))
    doc = safe_yaml(text, CONFIG_REL)
    if not isinstance(doc, dict):
        raise ConfigError("%s: top level must be a mapping" % CONFIG_REL)
    return text, doc


def _as_int(raw, label) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        if not isinstance(raw, str) or not re.fullmatch(r"[0-9]{1,6}", raw.strip()):
            raise ConfigError("%s must be a non-negative integer" % label)
        return int(raw.strip())
    return raw


def _tier_node(doc, tier):
    tiers = doc.get("tiers")
    if not isinstance(tiers, dict):
        raise ConfigError("%s: tiers section is missing" % CONFIG_REL)
    node = tiers.get(tier)
    if not isinstance(node, dict):
        raise ConfigError("%s: tiers.%s is missing" % (CONFIG_REL, tier))
    return node


def _effective_range(node, tier):
    """규격 범위 ∩ 설정 파일의 min/max. 설정은 범위를 좁힐 수만 있다."""
    spec = TIER_SPEC[tier]
    lo, hi = spec["min"], spec["max"]
    unit = node.get("unit", spec["unit"])
    if unit != spec["unit"]:
        raise ConfigError("tier %s: unit must be %s" % (tier, spec["unit"]))
    for key in ("min", "max"):
        if node.get(key) is None:
            continue
        got = _as_int(node[key], "tier %s %s" % (tier, key))
        if got < spec["min"] or got > spec["max"]:
            raise ConfigError(
                "tier %s: %s=%d is outside the supported range %d-%d %s"
                % (tier, key, got, spec["min"], spec["max"], spec["unit"])
            )
        lo, hi = (got, hi) if key == "min" else (lo, got)
    if lo > hi:
        raise ConfigError("tier %s: min %d > max %d" % (tier, lo, hi))
    return lo, hi


def _tier_value(doc, tier) -> int:
    node = _tier_node(doc, tier)
    lo, hi = _effective_range(node, tier)
    if "interval" not in node:
        raise ConfigError("%s: tiers.%s.interval is required" % (CONFIG_REL, tier))
    value = _as_int(node["interval"], "tier %s interval" % tier)
    if value < lo or value > hi:
        raise ConfigError(
            "tier %s: interval %d is out of range %d-%d %s"
            % (tier, value, lo, hi, TIER_SPEC[tier]["unit"])
        )
    return value


def prom_duration(tier: str, value: int) -> str:
    return "%d%s" % (value, UNIT_SUFFIX[TIER_SPEC[tier]["unit"]])


def tier_seconds(tier: str, value: int) -> int:
    return value * UNIT_SECONDS[TIER_SPEC[tier]["unit"]]


def _daily_policy(repo):
    return load_repo_module(repo, "scripts/lib/dbops_daily/config.py", "daily")


def _daily_view(repo, doc):
    """일일 수집 현재값 + 활성화 선행조건(이미지 digest/대상)의 사실 상태."""
    policy = _daily_policy(repo)
    raw = doc.get("daily")
    if not isinstance(raw, dict):
        raise ConfigError("%s: daily section is missing" % CONFIG_REL)
    try:
        cfg = policy.validate(doc)
    except policy.ConfigError as exc:
        raise ConfigError("%s: daily section is invalid (%s)" % (CONFIG_REL, _short(exc)))
    blockers = []
    if not cfg["image"]:
        blockers.append("검증된 이미지 digest(daily.image)가 비어 있습니다 — 콘솔에서 설정할 수 없습니다.")
    if not cfg["targets"]:
        blockers.append("명시적 수집 대상(daily.targets)이 없습니다 — 콘솔에서 설정할 수 없습니다.")
    return (
        {"enabled": cfg["enabled"], "time": cfg["time"], "timezone": cfg["timezone"]},
        not blockers,
        blockers,
    )


# 엔진별 '표본 저장 간격(scrape)'과 'SQL 실행(캐시) 간격'은 서로 다른 값이다.
#   scrape: installer/deploy.sh 의 Prometheus job 소스 기준 '명목값'(mysql-sqlexporter·mssql-sqlexporter·oracle
#           30s 고정, postgresql 은 config prometheus.scrape_interval 기본 15s). 실제 배포된 값은 읽지 않았다.
#   cache : 수집 주기 값(+ engine_tiers.<engine>.<tier> 덮어쓰기)이 주입되는 엔진 쪽 캐시 키.
# 아래 계산은 소스 기준 '명목 기대값/관측 범위'이며 실측이 아니다. 캐시는 다음 scrape 에서 만료 여부를
#   확인하므로 갱신 간격은 대략 설정 ~ 설정+scrape 이다. PostgreSQL(postgres_exporter)은 만료 판정이
#   '경과 > cache_seconds'(엄격 부등호)라 설정이 scrape 의 정확한 배수면 1 scrape 더 늦을 수 있다.
# SQL 수집기 사이드카 readiness 는 /healthz(SQL 미실행, sql_exporter 0.14.3 소스 확인)를 쓴다.
# kind: collector = collector(파일) 단위 단일 min_interval → 명목 계산 가능
#       per-block = PostgreSQL 쿼리 블록마다 cache_seconds 가 다름(파일값 유지 규칙) → 단일 명목값 금지
#       per-metric = Oracle 공식 형식은 지표(context)마다 scrapeinterval, job 30s 는 하한 → 단일 명목값 금지
ENGINE_COLLECTION = (
    ("mysql", "MySQL", "sql_exporter min_interval(collector 단위)", 30, False, "collector"),
    ("postgresql", "PostgreSQL", "postgres_exporter cache_seconds(쿼리 블록 단위)", 15, True, "per-block"),
    ("sqlserver", "SQL Server", "sql_exporter min_interval(collector 단위)", 30, False, "collector"),
    ("oracle", "Oracle", "oracledb_exporter scrapeinterval(지표 단위, 공식 형식만)", 30, False, "per-metric"),
)
PG_TIER_FILES = {"realtime": "custom-metrics/postgresql/realtime.yaml",
                 "standard": "custom-metrics/postgresql/standard.yaml",
                 "deep": "custom-metrics/postgresql/deep.yaml"}


def effective_seconds(setting_seconds: int, scrape_seconds: int, strict: bool = False) -> int:
    """명목 기대 갱신 간격(초): 설정을 scrape 배수로 올림(strict 면 정확한 배수일 때 1 scrape 추가)."""
    s, k = int(setting_seconds), int(scrape_seconds)
    n = (s // k + 1) if strict else -(-s // k)
    return max(1, n) * k


def _engine_override(doc, engine, tier):
    node = (doc.get("engine_tiers") or {}).get(engine) if isinstance(doc.get("engine_tiers"), dict) else None
    ov = node.get(tier) if isinstance(node, dict) else None
    if ov is None or isinstance(ov, bool) or not isinstance(ov, int) or ov < 1:
        return None
    return ov


def pg_source_cache_values(repo, tier):
    """원본 tier 파일에 적힌 블록별 cache_seconds 의 서로 다른 값(오름차순)과 값 없는 블록 수.
    실제 소비 합본(build-pg-queries.py: 파일값 유지/주기 변경 시 상향 규칙)은 재현하지 않는다."""
    if repo is None:
        return None
    try:
        path = safe_repo_path(repo, PG_TIER_FILES[tier])
        doc = safe_yaml(read_text(path), PG_TIER_FILES[tier])
    except (ConfigError, OSError):
        return None
    if not isinstance(doc, dict):
        return None
    values, without = set(), 0
    for spec in doc.values():
        if not isinstance(spec, dict) or "query" not in spec:
            continue
        raw = spec.get("cache_seconds")
        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
            values.add(raw)
        else:
            without += 1
    return {"values": sorted(values), "blocks_without_cache": without}


def engine_effective(values: dict, doc=None, repo=None) -> list:
    doc = doc if isinstance(doc, dict) else {}
    rows = []
    for key, label, mechanism, scrape, strict, kind in ENGINE_COLLECTION:
        tiers = {}
        for tier in TIERS:
            ov = _engine_override(doc, key, tier)
            setting = tier_seconds(tier, ov if ov is not None else values[tier])
            entry = {"setting_seconds": setting, "engine_override": ov is not None, "kind": kind}
            if kind == "collector":
                eff = effective_seconds(setting, scrape, strict)
                entry.update({
                    "nominal_seconds": eff, "effective_seconds": eff,
                    "min_seconds": max(setting, scrape), "max_seconds": max(eff, setting + scrape),
                    "rounded_up": eff != setting,
                })
            else:
                entry.update({"nominal_seconds": None, "effective_seconds": None,
                              "min_seconds": None, "max_seconds": None, "rounded_up": None})
                if kind == "per-block":
                    entry["source_block_cache"] = pg_source_cache_values(repo, tier)
                    entry["reason"] = ("PostgreSQL 은 쿼리 블록마다 cache_seconds 가 다르고 파일에 값이 있으면 유지되어 "
                                       "tier 설정과 실제 합본 값이 같지 않을 수 있습니다 — 단일 갱신 주기를 확인할 수 없습니다.")
                else:
                    entry["reason"] = ("Oracle 은 지표(context)마다 scrapeinterval 이 다르고 job scrape(30초)는 하한일 뿐이라 "
                                       "단일 갱신 주기를 확인할 수 없습니다.")
            tiers[tier] = entry
        rows.append({
            "engine": key, "label": label, "cache_mechanism": mechanism, "kind": kind,
            "scrape_seconds": scrape, "scrape_source": "nominal-source-default",
            "verified_on_deployment": False, "tiers": tiers,
        })
    return rows


def read(repo) -> dict:
    """현재 수집 주기/일일 수집 설정(API sections.intervals + 사실 메타)."""
    _, doc = _document(repo)
    values = dict((tier, _tier_value(doc, tier)) for tier in TIERS)
    daily, ready, blockers = _daily_view(repo, doc)
    realtime_prom = prom_duration("realtime", values["realtime"])
    return {
        "realtime": values["realtime"],
        "standard": values["standard"],
        "deep": values["deep"],
        "daily": daily,
        "daily_ready": ready,
        "daily_blockers": blockers,
        "prometheus_db_scrape_interval": realtime_prom,
        "engines": engine_effective(values, doc, repo),
        "source": CONFIG_REL,
        "notes": [
            "설정값은 'SQL 실행(캐시) 간격'입니다. AMP 에 표본이 저장되는 간격(scrape)은 이 값과 다르며, 소스 기준 명목값은 MySQL·SQL Server·Oracle 30초, PostgreSQL 기본 15초입니다(실제 배포값은 조회하지 않음).",
            "값이 갱신되는 간격의 명목 기대값은 설정값을 scrape 간격의 배수로 올림한 값이며 관측 범위는 대략 설정 ~ 설정+scrape 입니다(실측 아님, 잔여 지터 있음). PostgreSQL 은 설정이 scrape 의 정확한 배수면 1 scrape 더 늦을 수 있습니다. 설정이 scrape 보다 짧으면 scrape 간격으로만 관측됩니다. 이 명목값은 collector 단위 엔진(MySQL·SQL Server)에만 적용하며, PostgreSQL(쿼리 블록별 cache_seconds)·Oracle(지표별 scrapeinterval)은 단일 값을 확인할 수 없어 표시하지 않습니다.",
            "단일 실행 시각을 정확히 맞추는 기능은 아닙니다 — 정확한 SQL 실행 시각·횟수는 수집기 자체 지표로 따로 확인해야 합니다.",
            "저장은 로컬 파일 변경안일 뿐이며 배포가 아닙니다 — 반영 단계는 Collection 적용 계획을 확인하세요.",
        ],
    }


# ─────────────────────────────────────────────────────────────────────────────
# 검증
# ─────────────────────────────────────────────────────────────────────────────
def validate(repo, payload) -> dict:
    """payload(= sections.intervals 전체 객체)를 정규화한다. 위반은 ConfigError."""
    if not isinstance(payload, dict):
        raise ConfigError("intervals payload must be an object")
    unknown = set(payload) - {"realtime", "standard", "deep", "daily"}
    if unknown:
        raise ConfigError("unknown interval settings: %s" % ", ".join(sorted(unknown)))
    _, doc = _document(repo)
    current = dict((tier, _tier_value(doc, tier)) for tier in TIERS)
    daily_now, ready, _blockers = _daily_view(repo, doc)

    result = {}
    for tier in TIERS:
        if tier not in payload:
            result[tier] = current[tier]
            continue
        value = _as_int(payload[tier], "tiers.%s.interval" % tier)
        lo, hi = _effective_range(_tier_node(doc, tier), tier)
        if value < lo or value > hi:
            raise ConfigError(
                "tier %s: %d 은 허용 범위 %d-%d %s 를 벗어납니다"
                % (tier, value, lo, hi, TIER_SPEC[tier]["unit"])
            )
        result[tier] = value

    raw_daily = payload.get("daily", {})
    if not isinstance(raw_daily, dict):
        raise ConfigError("daily payload must be an object")
    unknown = set(raw_daily) - set(DAILY_FIELDS)
    if unknown:
        raise ConfigError("unknown daily settings: %s" % ", ".join(sorted(unknown)))
    daily = dict(daily_now)
    if "enabled" in raw_daily:
        if not isinstance(raw_daily["enabled"], bool):
            raise ConfigError("daily.enabled must be a boolean")
        daily["enabled"] = raw_daily["enabled"]
    if "time" in raw_daily:
        value = raw_daily["time"]
        if not isinstance(value, str) or not _TIME_RE.match(value):
            raise ConfigError("daily.time must be HH:MM between 00:00 and 23:59")
        daily["time"] = value
    if "timezone" in raw_daily:
        value = raw_daily["timezone"]
        if not isinstance(value, str) or not _TZ_RE.match(value):
            raise ConfigError("daily.timezone must be an IANA timezone name")
        daily["timezone"] = value

    # 권위 있는 판정은 레포의 기존 정책 모듈이 한다(시간대 실존 여부, enabled 선행조건 포함).
    candidate = dict(doc)
    candidate["daily"] = dict(doc.get("daily") or {}, **daily)
    policy = _daily_policy(repo)
    try:
        policy.validate(candidate)
    except policy.ConfigError as exc:
        raise ConfigError("daily: %s" % _short(exc))
    if daily["enabled"] and not daily_now["enabled"] and not ready:
        raise ConfigError(
            "daily.enabled=true 는 검증된 이미지 digest 와 명시적 대상이 설정된 뒤에만 가능합니다"
        )
    result["daily"] = daily
    return result


# ─────────────────────────────────────────────────────────────────────────────
# 한 줄 치환(주석 보존)
# ─────────────────────────────────────────────────────────────────────────────
def _replace_tier_interval(text: str, tier: str, value: int) -> str:
    lines = text.split("\n")
    in_tiers = in_tier = replaced = False
    for idx, line in enumerate(lines):
        if re.match(r"^tiers\s*:\s*$", line):
            in_tiers, in_tier = True, False
            continue
        if in_tiers and re.match(r"^\S", line):
            break
        if in_tiers and re.match(r"^\s{2}%s\s*:\s*$" % re.escape(tier), line):
            in_tier = True
            continue
        if in_tier and re.match(r"^\s{2}\S", line):
            break
        if in_tier:
            m = re.match(r"^(\s+)interval(\s*:\s*)(\S+)(.*)$", line)
            if m:
                lines[idx] = "%sinterval%s%d%s" % (m.group(1), m.group(2), value, m.group(4))
                replaced = True
                break
    if not replaced:
        raise ConfigError("tiers.%s.interval line not found in %s" % (tier, CONFIG_REL))
    return "\n".join(lines)


def _render_daily(field: str, value) -> str:
    if field == "enabled":
        return "true" if value else "false"
    if field == "time":
        return '"%s"' % value
    return value


def _replace_daily_field(text: str, field: str, value) -> str:
    lines = text.split("\n")
    in_daily = replaced = False
    for idx, line in enumerate(lines):
        if re.match(r"^daily\s*:\s*$", line):
            in_daily = True
            continue
        if in_daily and re.match(r"^\S", line):
            break
        if in_daily:
            m = re.match(r"^(\s+)%s(\s*:\s*)(\S+)(.*)$" % re.escape(field), line)
            if m:
                lines[idx] = "%s%s%s%s%s" % (
                    m.group(1), field, m.group(2), _render_daily(field, value), m.group(4)
                )
                replaced = True
                break
    if not replaced:
        raise ConfigError("daily.%s line not found in %s" % (field, CONFIG_REL))
    return "\n".join(lines)


def build_changes(repo, payload) -> list:
    """검증을 통과한 변경안 목록(최대 1건). 파일은 쓰지 않는다."""
    normalized = validate(repo, payload)
    text, doc = _document(repo)
    candidate = text
    for tier in TIERS:
        if normalized[tier] != _tier_value(doc, tier):
            candidate = _replace_tier_interval(candidate, tier, normalized[tier])
    daily_now = dict((f, (doc.get("daily") or {}).get(f)) for f in DAILY_FIELDS)
    for field in DAILY_FIELDS:
        if normalized["daily"][field] != daily_now[field]:
            candidate = _replace_daily_field(candidate, field, normalized["daily"][field])
    if candidate == text:
        return []

    # 쓰기 전 재검증: 치환 결과가 (a) 유효한 YAML 이고 (b) 의도한 값이며
    #   (c) 다른 섹션(grades/instances/deployment/daily.image/targets …)을 건드리지 않았는지.
    parsed = safe_yaml(candidate, CONFIG_REL)
    if not isinstance(parsed, dict):
        raise ConfigError("rewrite would not produce a mapping for %s" % CONFIG_REL)
    for tier in TIERS:
        if _tier_value(parsed, tier) != normalized[tier]:
            raise ConfigError("rewrite verification failed for tiers.%s.interval" % tier)
    for field in DAILY_FIELDS:
        if (parsed.get("daily") or {}).get(field) != normalized["daily"][field]:
            raise ConfigError("rewrite verification failed for daily.%s" % field)
    expected = dict(doc)
    expected["tiers"] = dict(
        (name, dict(node, interval=normalized[name]) if name in TIERS else node)
        for name, node in (doc.get("tiers") or {}).items()
    )
    expected["daily"] = dict(doc.get("daily") or {}, **normalized["daily"])
    if parsed != expected:
        raise ConfigError("rewrite changed unrelated configuration in %s" % CONFIG_REL)

    change = file_change(repo, CONFIG_REL, candidate)
    return [change] if change else []
