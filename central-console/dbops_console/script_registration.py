"""dbops_console.script_registration — 신규 커스텀 SQL 수집 블록 1개 등록(로컬 파일 변경안만).

경로는 서버가 정한다: engine/tier 의 기존 원본 tier 파일(scripts/lib/dbops_assignments.tier_source)에
블록 '한 개' 를 텍스트 삽입으로 덧붙이고(기존 주석·순서·서식 보존, safe_dump 재작성 금지), 삽입 전후를
파싱해 "기존 구조 + 새 블록" 과 정확히 같은지 확인한다.
  mysql      mysql/{tier}.yaml 최상위 키 추가 → convert-mysql-collectors.render_collector 로 생성물 동기화
  postgresql postgresql/{tier}.yaml 최상위 키 추가
  sqlserver  sqlserver/{tier}.yaml queries[] + metrics[](query_ref) 추가
  oracle     oracle/official/{tier}.yaml 과 oracle/{tier}.yaml(community) 양쪽에 같은 context 추가
enabled=false 는 custom-metrics/script-assignments.yaml 에 {tier, enabled:false} 를 더해 수집에서 뺀다.

검증만 한다: DB 접속·SQL 실행·파일 쓰기·네트워크·하위 프로세스 없음. 통과는 '형식/정책 검증 통과' 이지
안전성·성능·실제 컬럼 존재 보장이 아니다.
"""
from __future__ import annotations

import copy
import hashlib
import re
from collections import Counter

import yaml

from . import custom_scripts as CS
from . import script_assignments as SA
from .collection import ConfigError, file_change, load_repo_module, safe_repo_path, safe_yaml, sha256_text
from .errors import ConsoleError

RULES_VERSION = "script-registration/3"
TIERS = SA.TIERS
ENGINES = ("mysql", "postgresql", "sqlserver", "oracle")
USAGES = ("GAUGE", "COUNTER", "LABEL")
PAYLOAD_KEYS = {"engine", "tier", "name", "query", "metrics", "enabled", "source_hash"}
METRIC_KEYS = {"column", "usage", "description"}
NAME_MAX = 50
COLUMN_MAX = 64
METRICS_MAX = 16
NUMERIC_MIN = 1
LABELS_MAX = 5
DESCRIPTION_MAX = 200
QUERY_MAX = CS.MAX_SQL_CHARS
NAME_PATTERN = r"^[a-z][a-z0-9_]{0,%d}$" % (NAME_MAX - 1)
COLUMN_PATTERN = r"^[a-z_][a-z0-9_]{0,%d}$" % (COLUMN_MAX - 1)
_NAME_RE = re.compile(NAME_PATTERN[1:-1])
_COLUMN_RE = re.compile(COLUMN_PATTERN[1:-1])
EMITTED_FORMAT = {"mysql": "{name}_{column}", "postgresql": "{name}_{column}",
                  "sqlserver": "{name}_{column}", "oracle": "oracledb_{name}_{column}"}
ORACLE_DEFAULT_INTERVALS = {"realtime": ("10s", "10s"), "standard": ("60s", "10s"), "deep": ("3600s", "30s")}
VALIDATOR_MODULES = tuple("central-console/dbops_console/%s.py" % m
                          for m in ("script_registration", "custom_scripts", "script_assignments", "collection"))
GENERATORS = ("scripts/build-pg-queries.py", "scripts/lib/pg_publish_guard.py",
              "scripts/lib/pg_registered_sql.py",
              "custom-metrics/postgresql/publish-contract.json", "scripts/render-tier-intervals.py",
              "scripts/lib/dbops_intervals/render.py", "scripts/lib/dbops_intervals/config.py")
EXTRA_FILES = {
    "mysql": ["custom-metrics/mysql-nonaws-custom-queries.yaml"],
    "postgresql": ["custom-metrics/postgresql-custom-queries.yaml", "custom-metrics/postgresql-nonaws-custom-queries.yaml"],
    "sqlserver": ["custom-metrics/mssql-nonaws-custom-collectors.yaml"],
    "oracle": ["custom-metrics/oracle-nonaws-custom-metrics.yaml", "custom-metrics/oracle/official/nonaws.yaml"],
}
OPTIONAL_DIRS = {"mysql": None, "postgresql": "custom-metrics/postgresql",
                 "sqlserver": "custom-metrics/sqlserver", "oracle": "custom-metrics/oracle"}

WARNING = ("검증 통과는 형식·읽기 전용 정책 검사 결과일 뿐 SQL 안전성·성능·결과 컬럼 존재를 보장하지 않습니다. "
           "콘솔은 실제 DB 에서 SQL 을 실행하지 않았습니다 — 읽기 전용 DB 계정과 부하 검토 후 게시하세요.")
NOTES = [
    "저장은 원본 tier 파일(+MySQL 생성물, 사용 안 함이면 script-assignments.yaml) 로컬 변경안이며 배포가 아닙니다 — "
    "반영은 엔진별 중앙 게시(central-sync publish) 또는 재배포가 필요합니다.",
    "신규 등록은 실DB SQL 검증·수집 활성화 확인·AI 진단/조치 자동 등록을 하지 않습니다.",
    "파일 경로는 서버가 engine/tier 로 정합니다. 사용자 경로·업로드·명령 실행은 받지 않습니다.",
    "중복 검사는 같은 엔진의 tier 원본(사용 안 함 포함)·Oracle 두 형식·legacy/nonaws/optional 파일의 블록명·노출 "
    "메트릭명 기준입니다. PostgreSQL 은 신규 등록명 접두 제한으로 기본 지표 영역과 분리하지만 "
    "다른 엔진의 exporter 내장 지표명과의 충돌은 검사하지 않습니다.",
    "Oracle 은 공식(oracle/official) 과 community(oracle/) 원본에 같은 context 를 함께 추가합니다.",
    "PostgreSQL 신규 등록은 master DB 에서 한 번 실행하고 선언한 컬럼만 노출합니다. LABEL 조합이 중복되면 "
    "해당 블록은 지표를 내보내지 않습니다(기존 PG 지표의 중복 시계열 장애 방지). exporter v0.16 은 "
    "결과 행 오류를 보고하지 않을 수 있어 지표 누락을 별도 감시해야 합니다. 등록명은 aki_ 접두만 "
    "허용합니다(기본 지표 영역과 분리). PG 12 미만은 MATERIALIZED 구문을 지원하지 않으므로 신규 등록을 게시하기 전에 대상 버전을 확인해야 합니다. DB별 SQL 도 별도 검토가 필요합니다.",
]


# ─────────────────────────────────────────────────────────────────────────────
# YAML: 중복 키 거부 로더 / 별칭 없는 덤퍼
# ─────────────────────────────────────────────────────────────────────────────
class _UniqueLoader(yaml.SafeLoader):
    pass


def _unique_mapping(loader, node, deep=False):
    seen = set()
    for key_node, _ in node.value:
        if key_node.tag == "tag:yaml.org,2002:merge":
            continue
        key = loader.construct_object(key_node, deep=True)
        try:
            duplicate = key in seen
        except TypeError:
            raise ConfigError("YAML mapping key must be hashable")
        if duplicate:
            raise ConfigError("YAML 중복 키가 있습니다: %s" % str(key)[:80])
        seen.add(key)
    return yaml.SafeLoader.construct_mapping(loader, node, deep=deep)


_UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_mapping)


def _load_all(text, source):
    if len(text.encode("utf-8")) > CS.MAX_SCRIPT_BYTES * 4:
        raise ConfigError("%s: file is too large" % source)
    try:
        return [d for d in yaml.load_all(text, Loader=_UniqueLoader) if d is not None]
    except yaml.YAMLError as exc:
        raise ConfigError("%s: invalid YAML (%s)" % (source, str(exc).replace("\n", " ")[:160]))


class _Dumper(yaml.SafeDumper):
    def ignore_aliases(self, data):
        return True


_Dumper.add_representer(str, lambda d, v: d.represent_scalar(
    "tag:yaml.org,2002:str", v, style="|" if "\n" in v else None))


def _dump(obj):
    return yaml.dump(obj, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=200,
                     default_flow_style=False)


# ─────────────────────────────────────────────────────────────────────────────
# 소스/바인딩
# ─────────────────────────────────────────────────────────────────────────────
def _variants(engine):
    return ("official", "community") if engine == "oracle" else ("official",)


def _optional_files(repo, engine):
    directory = OPTIONAL_DIRS[engine]
    if directory is None:
        return []
    path = safe_repo_path(repo, directory)
    if not path.is_dir():
        return []
    return sorted("%s/%s" % (directory, p.name) for p in path.iterdir()
                  if p.name.startswith("optional-") and p.name.endswith(".yaml"))


def _extra_files(repo, engine):
    return list(EXTRA_FILES[engine]) + _optional_files(repo, engine)


def _bindings(repo, gen):
    paths = [SA.CONFIG_REL, SA.GENERATOR_REL, SA.CONVERT_REL] + list(GENERATORS) + list(VALIDATOR_MODULES)
    paths += [SA.MYSQL_GENERATED % t for t in TIERS]
    for engine in ENGINES:
        for tier in TIERS:
            for variant in _variants(engine):
                paths.append(gen.tier_source(engine, tier, variant)[0])
        paths += _extra_files(repo, engine)
    out = {}
    for relative in sorted(set(paths)):
        text = SA._text(repo, relative)
        out[relative] = sha256_text(text) if text is not None else None
    return out


def _source_changed():
    raise ConsoleError("source_changed", "읽은 뒤 원본/배치/생성기/검증기 파일이 바뀌었습니다. 다시 읽고 작성하세요.", 409)


def _hash(bindings):
    return sha256_text(RULES_VERSION + "\n" + SA._hash(bindings))


# ─────────────────────────────────────────────────────────────────────────────
# 기존 이름/노출 메트릭 인벤토리(사용 안 함 포함)
# ─────────────────────────────────────────────────────────────────────────────
def _pg_sql_hash(query):
    # build-pg-queries.py _sql_hash 와 같은 정규화: 같은 SQL 은 생성기가 조용히 건너뛴다.
    prefix = "WITH _dbops_source AS MATERIALIZED (\n"
    suffix = "\n),\n_dbops_rows AS MATERIALIZED"
    if query.startswith(prefix) and suffix in query:
        query = query[len(prefix):].split(suffix, 1)[0]
    norm = re.sub(r"--[^\n]*", "", query)
    norm = re.sub(r"\s+", " ", norm).strip().lower()
    return hashlib.sha1(norm.encode(), usedforsecurity=False).hexdigest()


def _query_map_names(name, spec, names, emitted):
    names.add(str(name).lower())
    for item in (spec.get("metrics") or []) if isinstance(spec, dict) else []:
        if not isinstance(item, dict):
            continue
        for column, mspec in item.items():
            mspec = mspec if isinstance(mspec, dict) else {}
            if mspec.get("usage") not in ("LABEL", "DISCARD"):
                emitted.add(("%s_%s" % (name, column)).lower())
            if isinstance(mspec.get("metric_name"), str):
                emitted.add(mspec["metric_name"].lower())


def _walk(obj):
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            yield cur
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)


def _oracle_names(metric, names, emitted):
    context = metric.get("context")
    if not isinstance(context, str):
        return
    names.add(context.lower())
    for column in (metric.get("metricsdesc") or {}) if isinstance(metric.get("metricsdesc"), dict) else {}:
        emitted.add(("oracledb_%s_%s" % (context, column)).lower())


def _inventory(repo, gen, engine):
    names, emitted, sql_hashes = set(), set(), set()
    for tier in TIERS:
        for variant in _variants(engine):
            relative, fmt = gen.tier_source(engine, tier, variant)
            text = SA._text(repo, relative)
            if text is None:
                raise ConfigError("%s: 원본 tier 파일이 없어 등록할 수 없습니다" % relative)
            try:
                units = gen.units(fmt, text, relative)
            except gen.AssignmentError as exc:
                raise ConfigError(str(exc))
            for name, payload in units:
                if fmt in (gen.FMT_MYSQLD, gen.FMT_PG):
                    _query_map_names(name, payload, names, emitted)
                    if fmt == gen.FMT_PG and isinstance(payload, dict) and isinstance(payload.get("query"), str):
                        sql_hashes.add(_pg_sql_hash(payload["query"]))
                elif fmt == gen.FMT_SQL_EXPORTER:
                    names.add(name.lower())
                    for metric in payload["metrics"]:
                        if isinstance(metric.get("metric_name"), str):
                            emitted.add(metric["metric_name"].lower())
                else:
                    _oracle_names(payload, names, emitted)
    for relative in _extra_files(repo, engine):
        text = SA._text(repo, relative)
        if text is None:
            continue
        docs = _load_all(text, relative)
        if engine in ("mysql", "postgresql"):
            for doc in docs:
                if not isinstance(doc, dict):
                    raise ConfigError("%s: 각 문서는 mapping 이어야 합니다" % relative)
                for name, spec in doc.items():
                    _query_map_names(name, spec, names, emitted)
                    if engine == "postgresql" and isinstance(spec, dict) and isinstance(spec.get("query"), str):
                        sql_hashes.add(_pg_sql_hash(spec["query"]))
        elif engine == "sqlserver":
            for node in _walk(docs):
                for key, bucket in (("metric_name", emitted), ("query_name", names), ("collector_name", names)):
                    if isinstance(node.get(key), str):
                        bucket.add(node[key].lower())
        else:
            for node in _walk(docs):
                if "context" in node:
                    _oracle_names(node, names, emitted)
    return names, emitted, sql_hashes


# ─────────────────────────────────────────────────────────────────────────────
# 읽기
# ─────────────────────────────────────────────────────────────────────────────
def _limits():
    return {"name_max_length": NAME_MAX, "name_pattern": NAME_PATTERN,
            "column_max_length": COLUMN_MAX, "column_pattern": COLUMN_PATTERN,
            "metrics_max": METRICS_MAX, "numeric_min": NUMERIC_MIN, "labels_max": LABELS_MAX,
            "description_max_length": DESCRIPTION_MAX, "query_max_chars": QUERY_MAX,
            "usages": list(USAGES), "tiers": list(TIERS), "default_tier": "standard", "default_enabled": False,
            "query_leading_tokens": ["SELECT", "WITH"], "single_statement": True}


def _engine_paths(gen, engine, tier):
    return [gen.tier_source(engine, tier, v)[0] for v in _variants(engine)]


def read(repo) -> dict:
    gen = SA._gen(repo)
    bindings = _bindings(repo, gen)
    engines = []
    for engine in ENGINES:
        row = {"engine": engine, "supported": True, "reason": "", "emitted_name_format": EMITTED_FORMAT[engine],
               "sources": {t: _engine_paths(gen, engine, t) for t in TIERS}}
        try:
            _inventory(repo, gen, engine)
            _assignments_ready(repo, gen, engine)
        except ConfigError as exc:
            row.update(supported=False, reason="원본/배치 파일을 검증할 수 없어 등록을 막았습니다: %s" % str(exc)[:240])
        engines.append(row)
    for engine, reason in gen.UNSUPPORTED_ENGINES.items():
        engines.append({"engine": engine, "supported": False, "reason": reason,
                        "emitted_name_format": None, "sources": {}})
    if _bindings(repo, gen) != bindings:
        _source_changed()
    return {"source_hash": _hash(bindings), "source_bindings": bindings, "engines": engines,
            "notes": list(NOTES), "warnings": [WARNING], "limits": _limits(), **_limits()}


# ─────────────────────────────────────────────────────────────────────────────
# 입력 검증
# ─────────────────────────────────────────────────────────────────────────────
def _clean_query(raw, engine, warnings):
    if not isinstance(raw, str):
        raise ConfigError("query 는 문자열이어야 합니다")
    if len(raw) > QUERY_MAX:
        raise ConfigError("query 는 %d자 이하여야 합니다" % QUERY_MAX)
    if any((ord(c) < 32 and c not in "\n\t") or ord(c) == 127 for c in raw):
        raise ConfigError("query 에 제어 문자(CR/NUL 등)를 넣을 수 없습니다")
    query = "\n".join(line.rstrip() for line in raw.strip().split("\n"))
    if not query:
        raise ConfigError("query 가 필요합니다")
    CS.validate_sql(query, engine, "query", warnings)
    masked = CS.mask_sql(query)
    if ";" in masked:
        raise ConfigError("query 는 세미콜론 없는 단일 구문이어야 합니다")
    statements = CS.split_statements(masked)
    if len(statements) != 1 or CS._leading_token(statements[0]) not in ("SELECT", "WITH"):
        raise ConfigError("query 는 SELECT 또는 WITH 로 시작하는 단일 읽기 전용 구문만 허용합니다")
    return query, masked


def _clean_metrics(raw, masked):
    if not isinstance(raw, list) or not raw:
        raise ConfigError("metrics 는 비어 있지 않은 목록이어야 합니다")
    if len(raw) > METRICS_MAX:
        raise ConfigError("metrics 는 최대 %d개입니다" % METRICS_MAX)
    out, seen = [], set()
    for item in raw:
        if not isinstance(item, dict) or set(item) != METRIC_KEYS:
            raise ConfigError("metrics 항목은 column, usage, description 만 가져야 합니다")
        column, usage, description = item["column"], item["usage"], item["description"]
        if not isinstance(column, str) or not _COLUMN_RE.fullmatch(column):
            raise ConfigError("column 은 소문자 또는 _ 로 시작하고 소문자·숫자·_ 만 쓰는 식별자(%d자 이하)여야 합니다" % COLUMN_MAX)
        if column in seen:
            raise ConfigError("column 중복: %s" % column)
        seen.add(column)
        if usage not in USAGES:
            raise ConfigError("%s: usage 는 %s 중 하나" % (column, "|".join(USAGES)))
        if not isinstance(description, str) or not description.strip() or len(description) > DESCRIPTION_MAX:
            raise ConfigError("%s: description 은 1~%d자 문자열이어야 합니다" % (column, DESCRIPTION_MAX))
        if any(ord(c) < 32 or ord(c) == 127 or c in "\u2028\u2029" for c in description):
            raise ConfigError("%s: description 에 줄바꿈/제어 문자를 넣을 수 없습니다" % column)
        if not re.search(r"(?<![A-Za-z0-9_$])%s(?![A-Za-z0-9_$])" % re.escape(column), masked, re.IGNORECASE):
            raise ConfigError("%s: query 에 이 컬럼명(별칭)이 보이지 않습니다 — SELECT * 대신 명시적 별칭을 쓰세요" % column)
        out.append({"column": column, "usage": usage, "description": description.strip()})
    numeric = [m for m in out if m["usage"] != "LABEL"]
    labels = [m for m in out if m["usage"] == "LABEL"]
    if len(numeric) < NUMERIC_MIN:
        raise ConfigError("GAUGE/COUNTER 수치 컬럼이 %d개 이상 필요합니다" % NUMERIC_MIN)
    if len(labels) > LABELS_MAX:
        raise ConfigError("LABEL 컬럼은 최대 %d개입니다" % LABELS_MAX)
    return out


def _validate_payload(payload, warnings):
    if not isinstance(payload, dict):
        raise ConfigError("script_registration payload 는 객체여야 합니다")
    if set(payload) != PAYLOAD_KEYS:
        missing = sorted(PAYLOAD_KEYS - set(payload))
        extra = sorted(map(str, set(payload) - PAYLOAD_KEYS))
        raise ConfigError("payload 필드가 올바르지 않습니다(누락: %s, 허용 안 됨: %s)"
                          % (", ".join(missing) or "-", ", ".join(extra)[:120] or "-"))
    engine = payload["engine"]
    if engine not in ENGINES:
        raise ConfigError("등록을 지원하지 않는 엔진입니다: %s" % str(engine)[:20])
    if payload["tier"] not in TIERS:
        raise ConfigError("tier 는 %s 중 하나" % "|".join(TIERS))
    name = payload["name"]
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise ConfigError("name 은 소문자로 시작하고 소문자·숫자·_ 만 쓰는 식별자(%d자 이하)여야 합니다" % NAME_MAX)
    if not isinstance(payload["enabled"], bool):
        raise ConfigError("enabled 는 true/false 여야 합니다")
    if not isinstance(payload["source_hash"], str) or not payload["source_hash"]:
        raise ConfigError("source_hash 가 필요합니다(GET /api/script-registration 결과)")
    query, masked = _clean_query(payload["query"], engine, warnings)
    metrics = _clean_metrics(payload["metrics"], masked)
    if engine == "postgresql":
        if not name.startswith("aki_"):
            raise ConfigError("PostgreSQL 등록 이름은 aki_ 로 시작해야 합니다(기본 지표명 충돌 차단)")
        if len(name) < 5 or not name[4:].strip("_"):
            raise ConfigError("PostgreSQL 등록 이름은 aki_ 뒤에 식별자가 필요합니다")
        if any(m["usage"] == "LABEL" and
               (m["column"] == "server" or m["column"].startswith("__")) for m in metrics):
            raise ConfigError("PostgreSQL LABEL 은 exporter 상수 라벨 server 또는 예약 접두사 __ 를 쓸 수 없습니다")
    return {"engine": engine, "tier": payload["tier"], "name": name, "query": query,
            "metrics": metrics, "enabled": payload["enabled"]}


# ─────────────────────────────────────────────────────────────────────────────
# 블록 생성 + 텍스트 삽입
# ─────────────────────────────────────────────────────────────────────────────
def _emitted(spec):
    fmt = EMITTED_FORMAT[spec["engine"]]
    return [fmt.format(name=spec["name"], column=m["column"]) for m in spec["metrics"] if m["usage"] != "LABEL"]


def _comment(spec):
    return "# 콘솔 등록(script_registration): %s" % spec["name"]


def _oracle_intervals(doc, tier):
    metrics = doc.get("metrics") if isinstance(doc, dict) else None
    rows = [m for m in metrics or [] if isinstance(m, dict)]
    found = []
    for key, default in zip(("scrapeinterval", "querytimeout"), ORACLE_DEFAULT_INTERVALS[tier]):
        values = Counter(m[key] for m in rows if isinstance(m.get(key), str))
        # Counter.most_common 은 동률에서 첫 등장 순서를 따른다(결정적).
        found.append(values.most_common(1)[0][0] if values else default)
    return found


# One global guard rejects every row before any duplicate series can escape; no silent row loss or aggregation.
# 슬롯: (검증된 원본 쿼리, 투영 목록, GROUP BY 절, 선택 목록) — 식별자는 모두 _pg_ident 를 거친다.
_PG_GUARD_TEMPLATE = ("WITH _dbops_source AS MATERIALIZED (\n%s\n),\n"
                      "_dbops_rows AS MATERIALIZED (\n  SELECT %s FROM _dbops_source\n),\n"
                      "_dbops_guard AS MATERIALIZED (\n"
                      "  SELECT 1 / CASE WHEN EXISTS (\n"
                      "    SELECT 1 FROM _dbops_rows %sHAVING COUNT(*) > 1\n"
                      "  ) THEN 0 ELSE 1 END AS allowed\n)\n"
                      "SELECT %s FROM _dbops_rows r CROSS JOIN _dbops_guard g WHERE g.allowed = 1\n")


def _pg_ident(column):
    """COLUMN_PATTERN 으로 검증된 컬럼명만 큰따옴표 식별자로 감싼다(검증된 값은 따옴표를 포함할 수 없다)."""
    if not isinstance(column, str) or not _COLUMN_RE.fullmatch(column):
        raise ConfigError("column name is not allowed")
    return '"%s"' % column


def _render_pg_guard(query, projection, group, selected):
    return _PG_GUARD_TEMPLATE % (query, projection, group, selected)


def _pg_query(spec):
    columns = [m["column"] for m in spec["metrics"]]
    labels = [m["column"] for m in spec["metrics"] if m["usage"] == "LABEL"]
    projection = []
    for column in columns:
        quoted = _pg_ident(column)
        projection.append("COALESCE(%s::text, '') AS %s" % (quoted, quoted) if column in labels else quoted)
    group = "GROUP BY " + ", ".join(_pg_ident(c) for c in labels) + " " if labels else ""
    selected = ", ".join("r." + _pg_ident(c) for c in columns)
    # spec["query"] 는 _validate_payload 가 CS.validate_sql 로 검증한 등록 대상 쿼리 자체다.
    return _render_pg_guard(spec["query"], ", ".join(projection), group, selected)


def _block(spec, variant=None, original_doc=None):
    query = spec["query"] + "\n"
    labels = [m["column"] for m in spec["metrics"] if m["usage"] == "LABEL"]
    numeric = [m for m in spec["metrics"] if m["usage"] != "LABEL"]
    engine, name = spec["engine"], spec["name"]
    if engine in ("mysql", "postgresql"):
        block = {"query": _pg_query(spec) if engine == "postgresql" else query, "metrics": [
            {m["column"]: {"usage": m["usage"], "description": m["description"]}} for m in spec["metrics"]]}
        if engine == "postgresql":
            block["master"] = True
        return {name: block}
    if engine == "sqlserver":
        metrics = []
        for m in numeric:
            item = {"metric_name": "%s_%s" % (name, m["column"]),
                    "type": "counter" if m["usage"] == "COUNTER" else "gauge", "help": m["description"]}
            if labels:
                item["key_labels"] = list(labels)
            item["values"] = [m["column"]]
            item["query_ref"] = name
            metrics.append(item)
        return {"queries": [{"query_name": name, "query": query}], "metrics": metrics}
    item = {"context": name}
    if labels:
        item["labels"] = list(labels)
    item["metricsdesc"] = {m["column"]: m["description"] for m in numeric}
    counters = {m["column"]: "counter" for m in numeric if m["usage"] == "COUNTER"}
    if counters:
        item["metricstype"] = counters
    item["request"] = query
    if variant == "official":
        item["scrapeinterval"], item["querytimeout"] = _oracle_intervals(original_doc, spec["tier"])
    return {"metrics": [item]}


_TOP_KEY = re.compile(r"^[A-Za-z_][\w]*\s*:(\s|$)")


def _append_mapping(text, chunk, comment):
    base = text if text.endswith("\n") else text + "\n"
    return base + "\n" + comment + "\n" + chunk


def _append_list(text, key, items, comment, relative):
    lines = text.split("\n")
    starts = [i for i, line in enumerate(lines) if re.match(r"^%s\s*:\s*(#.*)?$" % re.escape(key), line)]
    if len(starts) != 1:
        raise ConfigError("%s: 최상위 %s 목록을 하나만 찾아야 삽입할 수 있습니다" % (relative, key))
    start, end = starts[0], len(lines)
    for j in range(start + 1, len(lines)):
        if _TOP_KEY.match(lines[j]) or lines[j].startswith(("---", "...")):
            end = j
            break
    indent = None
    for j in range(start + 1, end):
        stripped = lines[j].strip()
        if not stripped or stripped.startswith("#"):
            continue
        found = re.match(r"^( *)- ", lines[j])
        if not found:
            raise ConfigError("%s: %s 는 블록 형식 목록이어야 삽입할 수 있습니다" % (relative, key))
        indent = found.group(1)
        break
    if indent is None:
        raise ConfigError("%s: %s 목록이 비어 있어 삽입 위치를 정할 수 없습니다" % (relative, key))
    insert = end
    if end < len(lines):
        while insert - 1 > start and (not lines[insert - 1].strip() or lines[insert - 1].startswith("#")):
            insert -= 1
    else:
        while insert - 1 > start and lines[insert - 1] == "":
            insert -= 1
    chunk = [indent + comment] + [indent + line if line else line
                                  for line in _dump(items).rstrip("\n").split("\n")]
    result = lines[:insert] + chunk + lines[insert:]
    out = "\n".join(result)
    return out if out.endswith("\n") else out + "\n"


def _flat_units(docs):
    out = []
    for doc in docs:
        if not isinstance(doc, dict):
            raise ConfigError("각 문서는 mapping 이어야 합니다")
        out.extend(doc.items())
    return out


def _insert(engine, variant, relative, text, spec):
    """(after_text) — 텍스트 삽입 후 '원래 구조 + 새 블록' 과 파싱 결과가 정확히 같은지 확인한다."""
    before = _load_all(text, relative)
    comment = _comment(spec)
    if engine in ("mysql", "postgresql"):
        block = _block(spec)
        after_text = _append_mapping(text, _dump(block), comment)
        after = _load_all(after_text, relative)
        expected = _flat_units(before) + list(block.items())
        if _flat_units(after) != expected or len(after) != len(before):
            raise ConfigError("%s: 삽입 결과가 기존 내용+새 블록과 다릅니다(파일 끝 형식 확인)" % relative)
        return after_text
    if len(before) != 1 or not isinstance(before[0], dict):
        raise ConfigError("%s: 문서 1개(mapping)가 필요합니다" % relative)
    block = _block(spec, variant, before[0])
    after_text = text
    expected = copy.deepcopy(before[0])
    for key in ("queries", "metrics"):
        if key not in block:
            continue
        if not isinstance(expected.get(key), list):
            raise ConfigError("%s: %s 목록이 없어 삽입할 수 없습니다" % (relative, key))
        after_text = _append_list(after_text, key, block[key], comment, relative)
        expected[key] = expected[key] + copy.deepcopy(block[key])
    after = _load_all(after_text, relative)
    if after != [expected]:
        raise ConfigError("%s: 삽입 결과가 기존 내용+새 블록과 다릅니다" % relative)
    return after_text


# ─────────────────────────────────────────────────────────────────────────────
# 배치 오버레이 / 생성물
# ─────────────────────────────────────────────────────────────────────────────
def _assignments_ready(repo, gen, engine):
    text = SA._text(repo, SA.CONFIG_REL)
    current = SA._config(repo, gen, text)
    known = set()
    for tier in TIERS:
        relative, fmt = gen.tier_source(engine, tier)
        source = SA._text(repo, relative)
        if source is not None:
            try:
                known |= {"%s/%s" % (tier, name) for name, _ in gen.units(fmt, source, relative)}
            except gen.AssignmentError as exc:
                raise ConfigError(str(exc))
    stale = sorted(set(current.get(engine) or {}) - known)
    if stale:
        raise ConfigError("%s: script-assignments.yaml 에 원본에 없는 항목이 있습니다(%s) — 자동 정리하지 않습니다. "
                          "스크립트 배치 화면에서 먼저 정리하세요." % (engine, ", ".join(stale[:5])))
    return text, current


def _assignment_text(repo, gen, engine, spec, text, current):
    if spec["enabled"]:
        return None, current
    if text is not None and text.strip() and text != gen.dump_config(current):
        raise ConfigError("script-assignments.yaml 이 콘솔 형식과 달라(수동 편집/주석) 기존 내용을 보존하며 갱신할 수 "
                          "없습니다. 사용 안 함 등록을 거부합니다.")
    after = copy.deepcopy(current)
    after.setdefault(engine, {})["%s/%s" % (spec["tier"], spec["name"])] = {"tier": spec["tier"], "enabled": False}
    new_text = gen.dump_config(after)
    _load_all(new_text, SA.CONFIG_REL)
    reparsed = SA._config(repo, gen, new_text)
    if reparsed != {e: v for e, v in after.items() if v}:
        raise ConfigError("script-assignments.yaml 재작성 검증 실패")
    return new_text, reparsed


def _check_composed(repo, gen, spec, assignments, proposed, warnings):
    engine, tier, name = spec["engine"], spec["tier"], spec["name"]
    for variant in _variants(engine):
        outputs, sources = SA.composed(repo, engine, assignments, proposed, variant, strict=variant == "official")
        for t in TIERS:
            relative, fmt, original = sources[t]
            output = outputs[t]
            if output is None:
                raise ConfigError("%s: 생성기 입력을 만들 수 없습니다" % relative)
            before_text = SA._text(repo, relative)
            if output != original:
                SA._validate_composed(engine, t, fmt, output, before_text, relative, warnings)
            present = name in [n for n, _ in gen.units(fmt, output, relative)]
            if present != (spec["enabled"] and t == tier):
                raise ConfigError("%s: 생성기 소비 결과에서 새 블록 포함 여부가 기대와 다릅니다" % relative)


def _mysql_outputs(repo, gen, before_assign, after_assign, after_texts, warnings, spec):
    before_texts = {t: SA._text(repo, "custom-metrics/mysql/%s.yaml" % t) for t in TIERS}
    current = SA._mysql_generated(repo, before_assign, before_texts)
    stale = [rel for rel in sorted(current) if current[rel] != SA._text(repo, rel)]
    if stale:
        raise ConfigError("MySQL 생성물이 현재 원본+배치와 다릅니다(%s) — 조용히 덮어쓰지 않습니다. "
                          "convert-mysql-collectors.py 결과를 먼저 검토·반영하세요." % ", ".join(stale))
    rendered = SA._mysql_generated(repo, after_assign, after_texts)
    new_names = set(_emitted(spec))
    changes = []
    for relative in sorted(rendered):
        doc = _load_all(rendered[relative], relative)
        if len(doc) != 1:
            raise ConfigError("%s: 생성 결과 문서 수가 올바르지 않습니다" % relative)
        CS._validate_sql_exporter(doc[0], "mysql", safe_yaml(current[relative], relative), warnings)
        names = {m.get("metric_name") for m in doc[0].get("metrics") or []}
        tier = relative.rsplit("/", 1)[1][:-5]
        wanted = spec["enabled"] and tier == spec["tier"]
        if (wanted and not new_names <= names) or (not wanted and new_names & names):
            raise ConfigError("%s: 생성물의 새 메트릭 포함 여부가 기대와 다릅니다" % relative)
        change = file_change(repo, relative, rendered[relative])
        if change:
            change["generated"] = True
            changes.append(change)
    return changes


# ─────────────────────────────────────────────────────────────────────────────
# 변경안
# ─────────────────────────────────────────────────────────────────────────────
def plan(repo, payload):
    """-> (file_changes, None, plan_meta). 파일을 쓰지 않는다. 이전 payload 가 없어 자동 복원 초안은 없다."""
    warnings = [WARNING]
    spec = _validate_payload(payload, warnings)
    if spec["engine"] == "postgresql":
        validator = load_repo_module(repo, "scripts/lib/pg_registered_sql.py", "registered_pg_sql")
        try:
            validator.validate(spec["query"])
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc
    gen = SA._gen(repo)
    bindings = _bindings(repo, gen)
    current_hash = _hash(bindings)
    if payload["source_hash"] != current_hash:
        _source_changed()
    engine, tier, name = spec["engine"], spec["tier"], spec["name"]

    names, emitted, sql_hashes = _inventory(repo, gen, engine)
    new_emitted = _emitted(spec)
    clashes = sorted({n for n in [name] + new_emitted if n.lower() in names | emitted})
    if clashes:
        raise ConfigError("이미 있는 블록명/노출 메트릭명과 겹칩니다(사용 안 함·다른 tier·다른 형식 포함): %s"
                          % ", ".join(clashes[:8]))
    if engine == "postgresql" and _pg_sql_hash(spec["query"]) in sql_hashes:
        raise ConfigError("같은 SQL 이 이미 다른 이름으로 있습니다 — build-pg-queries.py 가 중복 SQL 을 조용히 건너뜁니다")

    config_text, current_assign = _assignments_ready(repo, gen, engine)
    proposed, changes, affected = {}, [], []
    for variant in _variants(engine):
        relative = gen.tier_source(engine, tier, variant)[0]
        before_text = SA._text(repo, relative)
        after_text = _insert(engine, variant, relative, before_text, spec)
        result = CS.validate_content(repo, relative, after_text)
        warnings.extend(w for w in result["warnings"] if w not in warnings)
        proposed[relative] = after_text
        change = file_change(repo, relative, after_text)
        if not change:
            raise ConfigError("%s: 변경안이 비어 있습니다" % relative)
        changes.append(change)
        affected.append(relative)

    new_config, after_assign = _assignment_text(repo, gen, engine, spec, config_text, current_assign)
    if new_config is not None:
        change = file_change(repo, SA.CONFIG_REL, new_config)
        if change:
            changes.append(change)
    _check_composed(repo, gen, spec, after_assign, proposed, warnings)
    generated = []
    if engine == "mysql":
        after_texts = {t: proposed.get("custom-metrics/mysql/%s.yaml" % t,
                                       SA._text(repo, "custom-metrics/mysql/%s.yaml" % t)) for t in TIERS}
        generated = _mysql_outputs(repo, gen, current_assign, after_assign, after_texts, warnings, spec)
        changes.extend(generated)

    if _bindings(repo, gen) != bindings:
        _source_changed()
    after_bindings = dict(bindings)
    for change in changes:
        after_bindings[change["path"]] = sha256_text(change["after_text"])
    meta = {"kind": "script_registration", "engine": engine, "tier": tier, "name": name,
            "enabled": spec["enabled"], "script_id": "%s/%s" % (tier, name),
            "emitted_metrics": new_emitted, "affected_sources": affected,
            "assignment_updated": new_config is not None,
            "generated_outputs": [c["path"] for c in generated],
            "notes": list(NOTES) + ([] if spec["enabled"] else
                                    ["사용 안 함(enabled=false)으로 등록합니다 — script-assignments.yaml 로 수집에서 제외됩니다."]),
            "warnings": warnings, "source_bindings": bindings, "source_hash": current_hash,
            "after_source_hash": _hash(after_bindings),
            "requires_publish": ["bash scripts/central-sync.sh publish %s --version <plan>" % engine],
            "sql_executed": False, "requires_redeploy": True, "live_supported": False}
    return changes, None, meta
