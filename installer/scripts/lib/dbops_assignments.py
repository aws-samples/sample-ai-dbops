"""dbops_assignments — 커스텀 스크립트(수집 블록)의 tier 배치/사용 여부 오버레이.

원본 tier 파일(custom-metrics/<engine>/<tier>.yaml)은 그대로 두고, 생성기가 exporter 입력을
만들 때 custom-metrics/script-assignments.yaml 을 읽어 블록을 다른 tier 로 옮기거나 제외한다.
script_id 는 "<원본 tier>/<블록명>" 이라 배치를 바꿔도 변하지 않는다.

배치가 없는(또는 어떤 블록도 들고 나지 않는) tier 는 원문 텍스트를 그대로 돌려준다 —
설정 파일이 비어 있으면 모든 생성물이 기존과 바이트 단위로 같다.

블록 단위(실제 exporter 스키마 기준):
  mysql      mysqld_exporter 형식 다중 YAML 문서의 최상위 키 (convert-mysql-collectors.py 가 변환)
  postgresql postgres_exporter 형식 dict 의 최상위 키 (build-pg-queries.py 가 병합)
  sqlserver  sql_exporter collector 의 query_name(공유 쿼리 + 그 query_ref 메트릭 전부) 또는
             인라인 query 를 가진 metric_name
  oracle     metrics[].context (공식 oracle/official 과 community 형식 모두 같은 단위)
  redis      미지원 — Lua 는 안전성 판정 경계가 없고, tier yaml 은 exporter 가 읽지 않는 문서다.
"""
import os
import re

import yaml

CONFIG_NAME = "script-assignments.yaml"
TIERS = ("realtime", "standard", "deep")
ENGINES = ("mysql", "postgresql", "sqlserver", "oracle")
UNSUPPORTED_ENGINES = {
    "redis": "Redis/Valkey 커스텀 수집은 Lua 스크립트(redis-custom-metrics.lua)이며 콘솔이 읽기 전용·금지 명령을 "
             "판정할 문법 경계가 없어 배치를 지원하지 않습니다. redis/{tier}.yaml 지표 목록은 redis_exporter 가 "
             "읽지 않는 문서(주기 권고)라 여기서 선택해도 실제 수집이 바뀌지 않으므로 노출하지 않습니다.",
    "dynamodb": "DynamoDB 는 SQL 커스텀 수집 스크립트가 없습니다(CloudWatch 지표 기반).",
}
VERSION = 1

_ID_RE = re.compile(r"^(realtime|standard|deep)/([A-Za-z_:][A-Za-z0-9_:]{0,127})$")
MAX_ENTRIES = 2000


class AssignmentError(ValueError):
    pass


# ─────────────────────────────────────────────────────────────────────────────
# 설정 파일
# ─────────────────────────────────────────────────────────────────────────────
def parse_config(text, source=CONFIG_NAME):
    """{engine: {script_id: {"tier": t, "enabled": b}}} — 기본값과 같은 항목은 버린다."""
    if text is None or not text.strip():
        return {}
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise AssignmentError("%s: YAML 파싱 실패: %s" % (source, str(exc).replace("\n", " ")[:160]))
    if doc is None:
        return {}
    if not isinstance(doc, dict):
        raise AssignmentError("%s: 최상위는 mapping 이어야 합니다" % source)
    unknown = set(doc) - {"version", "engines"}
    if unknown:
        raise AssignmentError("%s: 알 수 없는 키 %s" % (source, ", ".join(sorted(map(str, unknown)))))
    if doc.get("version") != VERSION:
        raise AssignmentError("%s: version 은 %d 이어야 합니다" % (source, VERSION))
    engines = doc.get("engines") or {}
    if not isinstance(engines, dict):
        raise AssignmentError("%s: engines 는 mapping 이어야 합니다" % source)
    out, total = {}, 0
    for engine, entries in engines.items():
        if engine not in ENGINES:
            reason = UNSUPPORTED_ENGINES.get(engine, "지원하지 않는 엔진")
            raise AssignmentError("%s: %s 엔진 배치는 지원하지 않습니다 — %s" % (source, engine, reason))
        if not isinstance(entries, dict):
            raise AssignmentError("%s: engines.%s 는 mapping 이어야 합니다" % (source, engine))
        for script_id, spec in entries.items():
            total += 1
            if total > MAX_ENTRIES:
                raise AssignmentError("%s: 항목이 너무 많습니다(최대 %d)" % (source, MAX_ENTRIES))
            source_tier, _ = split_id(script_id)
            if not isinstance(spec, dict) or set(spec) - {"tier", "enabled"}:
                raise AssignmentError("%s: %s/%s 는 {tier, enabled} 만 허용합니다" % (source, engine, script_id))
            tier = spec.get("tier", source_tier)
            enabled = spec.get("enabled", True)
            if tier not in TIERS:
                raise AssignmentError("%s: %s/%s tier 는 %s 중 하나" % (source, engine, script_id, "|".join(TIERS)))
            if not isinstance(enabled, bool):
                raise AssignmentError("%s: %s/%s enabled 는 true/false" % (source, engine, script_id))
            if tier != source_tier or not enabled:
                out.setdefault(engine, {})[script_id] = {"tier": tier, "enabled": enabled}
    return out


def dump_config(assignments):
    engines = {}
    for engine in ENGINES:
        entries = assignments.get(engine) or {}
        kept = {}
        for script_id in sorted(entries):
            spec = entries[script_id]
            if spec["tier"] != split_id(script_id)[0] or not spec["enabled"]:
                kept[script_id] = {"tier": spec["tier"], "enabled": bool(spec["enabled"])}
        if kept:
            engines[engine] = kept
    head = ("# 커스텀 스크립트 tier 배치/사용 여부 (콘솔 DB 환경설정이 관리, 생성기가 소비)\n"
            "# script_id = <원본 tier>/<블록명>. 기본값(원본 tier·사용)과 같은 항목은 기록하지 않는다.\n"
            "# 소비: convert-mysql-collectors.py, build-pg-queries.py, render-tier-intervals.py,\n"
            "#       dbops_intervals render_file(sqlserver/oracle). 원본 tier 파일은 수정하지 않는다.\n")
    body = yaml.safe_dump({"version": VERSION, "engines": engines}, sort_keys=False,
                          allow_unicode=True, default_flow_style=False, width=200)
    return head + body


def split_id(script_id):
    found = _ID_RE.match(script_id) if isinstance(script_id, str) else None
    if not found:
        raise AssignmentError("script_id 형식은 <realtime|standard|deep>/<블록명>: %r" % (str(script_id)[:80],))
    return found.group(1), found.group(2)


def custom_metrics_dir_of(path):
    """src 경로에서 custom-metrics 디렉터리를 찾는다(없으면 None)."""
    current = os.path.dirname(os.path.abspath(path))
    for _ in range(4):
        if os.path.basename(current) == "custom-metrics":
            return current
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return None


def load_config(custom_metrics_dir):
    path = os.path.join(custom_metrics_dir, CONFIG_NAME)
    if not os.path.isfile(path):
        return {}
    with open(path, encoding="utf-8") as fh:
        return parse_config(fh.read(), path)


# ─────────────────────────────────────────────────────────────────────────────
# 블록 단위 추출
# ─────────────────────────────────────────────────────────────────────────────
FMT_MYSQLD = "mysqld_exporter"
FMT_PG = "postgres_exporter"
FMT_SQL_EXPORTER = "sql_exporter"
FMT_ORACLE = "oracle_exporter"


def tier_source(engine, tier, oracle_variant="official"):
    """(repo 상대 경로, 포맷) — 배치가 적용되는 원본 tier 파일."""
    if engine == "mysql":
        return "custom-metrics/mysql/%s.yaml" % tier, FMT_MYSQLD
    if engine == "postgresql":
        return "custom-metrics/postgresql/%s.yaml" % tier, FMT_PG
    if engine == "sqlserver":
        return "custom-metrics/sqlserver/%s.yaml" % tier, FMT_SQL_EXPORTER
    if engine == "oracle":
        if oracle_variant == "official":
            return "custom-metrics/oracle/official/%s.yaml" % tier, FMT_ORACLE
        return "custom-metrics/oracle/%s.yaml" % tier, FMT_ORACLE
    raise AssignmentError("배치를 지원하지 않는 엔진: %s" % engine)


def _docs(text, source):
    try:
        return [d for d in yaml.safe_load_all(text) if d is not None]
    except yaml.YAMLError as exc:
        raise AssignmentError("%s: YAML 파싱 실패: %s" % (source, str(exc).replace("\n", " ")[:160]))


def units(fmt, text, source="?"):
    """[(name, payload)] 원본 순서. payload 는 포맷별 조합에 필요한 구조."""
    out = []
    if fmt in (FMT_MYSQLD, FMT_PG):
        for doc in _docs(text, source):
            if not isinstance(doc, dict):
                raise AssignmentError("%s: 각 문서는 mapping 이어야 합니다" % source)
            for name, spec in doc.items():
                out.append((str(name), spec))
    elif fmt == FMT_SQL_EXPORTER:
        docs = _docs(text, source)
        if len(docs) != 1 or not isinstance(docs[0], dict):
            raise AssignmentError("%s: sql_exporter collector 문서 1개가 필요합니다" % source)
        doc = docs[0]
        queries = {}
        for item in doc.get("queries") or []:
            queries[item["query_name"]] = {"query": item, "metrics": []}
        order = list(queries)
        for metric in doc.get("metrics") or []:
            ref = metric.get("query_ref")
            if ref is not None:
                if ref not in queries:
                    raise AssignmentError("%s: query_ref %s 가 선언되지 않았습니다" % (source, ref))
                queries[ref]["metrics"].append(metric)
            else:
                name = metric.get("metric_name")
                queries[name] = {"query": None, "metrics": [metric]}
                order.append(name)
        for name in order:
            if queries[name]["query"] is not None and not queries[name]["metrics"]:
                raise AssignmentError("%s: query %s 를 참조하는 metric 이 없습니다" % (source, name))
            out.append((name, queries[name]))
    elif fmt == FMT_ORACLE:
        docs = _docs(text, source)
        if len(docs) != 1 or not isinstance(docs[0], dict):
            raise AssignmentError("%s: oracle metrics 문서 1개가 필요합니다" % source)
        for metric in docs[0].get("metrics") or []:
            out.append((str(metric.get("context")), metric))
    else:
        raise AssignmentError("unknown format %r" % fmt)
    seen = set()
    for name, _ in out:
        if name in seen:
            raise AssignmentError("%s: 블록명 중복 %s" % (source, name))
        seen.add(name)
    return out


def _effective(engine, source_tier, name, assignments):
    spec = (assignments.get(engine) or {}).get("%s/%s" % (source_tier, name))
    if spec is None:
        return source_tier, True
    return spec["tier"], spec["enabled"]


def check_known(engine, units_by_tier, assignments):
    known = set("%s/%s" % (tier, name) for tier, rows in units_by_tier.items() for name, _ in rows)
    stale = sorted(set(assignments.get(engine) or {}) - known)
    if stale:
        raise AssignmentError("%s: 원본에 없는 script_id 배치가 남아 있습니다: %s — 콘솔에서 다시 저장해 정리하세요"
                              % (engine, ", ".join(stale[:5])))


def select(engine, target, units_by_tier, assignments):
    """target tier 에 들어갈 [(source_tier, name, payload)] — 남는 블록(원본 순서) 뒤에 들어온 블록."""
    chosen = []
    for source_tier in [target] + [t for t in TIERS if t != target]:
        for name, payload in units_by_tier.get(source_tier, []):
            tier, enabled = _effective(engine, source_tier, name, assignments)
            if enabled and tier == target:
                chosen.append((source_tier, name, payload))
    return chosen


def disabled(engine, units_by_tier, assignments):
    out = []
    for source_tier in TIERS:
        for name, payload in units_by_tier.get(source_tier, []):
            if not _effective(engine, source_tier, name, assignments)[1]:
                out.append((source_tier, name, payload))
    return out


def touches(engine, target, units_by_tier, assignments):
    """target 파일에서 빠지거나 들어오는 블록이 하나라도 있는가."""
    for source_tier in TIERS:
        for name, _ in units_by_tier.get(source_tier, []):
            tier, enabled = _effective(engine, source_tier, name, assignments)
            if source_tier == target and (tier != target or not enabled):
                return True
            if source_tier != target and enabled and tier == target:
                return True
    return False


# ─────────────────────────────────────────────────────────────────────────────
# 조합(생성기 입력 텍스트)
# ─────────────────────────────────────────────────────────────────────────────
class _Dumper(yaml.SafeDumper):
    pass


def _str(dumper, value):
    style = "|" if "\n" in value else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_Dumper.add_representer(str, _str)


def _dump(obj):
    return yaml.dump(obj, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=200,
                     default_flow_style=False)


def _header(engine, target, chosen, original_count):
    moved = sorted("%s/%s" % (s, n) for s, n, _ in chosen if s != target)
    return ("# script-assignments 적용본 (%s/%s) — 원본 %d블록 중 남은 것 + 이동해 온 %d블록: %s\n"
            % (engine, target, original_count, len(moved), ", ".join(moved) or "-"))


def compose_text(engine, target, texts_by_tier, assignments, fmt, sources=None, strict=True):
    """target tier 의 생성기 입력 텍스트. 배치 영향이 없으면 원문 그대로.

    strict=False 는 같은 id 체계를 공유하지만 블록 구성이 다를 수 있는 보조 사본(oracle community)용:
    그 사본에 없는 id 는 오류 대신 무시한다.
    """
    sources = sources or {}
    units_by_tier = {t: units(fmt, texts_by_tier[t], sources.get(t, t))
                     for t in TIERS if texts_by_tier.get(t) is not None}
    if strict:
        check_known(engine, units_by_tier, assignments)
    original = texts_by_tier.get(target)
    if not touches(engine, target, units_by_tier, assignments):
        return original
    chosen = select(engine, target, units_by_tier, assignments)
    head = _header(engine, target, chosen, len(units_by_tier.get(target, [])))
    if fmt in (FMT_MYSQLD, FMT_PG):
        if not chosen:
            return head + "{}\n"
        return head + _dump({name: payload for _, name, payload in chosen})
    if fmt == FMT_SQL_EXPORTER:
        if original is None:
            raise AssignmentError("%s/%s: collector 원본 파일이 없어 이동 대상이 될 수 없습니다" % (engine, target))
        base = _docs(original, sources.get(target, target))[0]
        metrics = [m for _, _, unit in chosen for m in unit["metrics"]]
        if not metrics:
            raise AssignmentError(
                "%s/%s: 모든 블록이 제외/이동되어 collector %s 가 비게 됩니다 — sql_exporter collector 는 "
                "메트릭이 1개 이상 필요하고 배포가 이 collector 이름을 참조하므로 거부합니다"
                % (engine, target, base.get("collector_name")))
        doc = {"collector_name": base["collector_name"]}
        if "min_interval" in base:
            doc["min_interval"] = base["min_interval"]
        queries = [unit["query"] for _, _, unit in chosen if unit["query"] is not None]
        if queries:
            doc["queries"] = queries
        doc["metrics"] = metrics
        return head + _dump(doc)
    if fmt == FMT_ORACLE:
        if not chosen:
            raise AssignmentError("%s/%s: 모든 context 가 제외/이동되어 metrics 가 비게 됩니다 — 거부합니다"
                                  % (engine, target))
        return head + _dump({"metrics": [payload for _, _, payload in chosen]})
    raise AssignmentError("unknown format %r" % fmt)


def _read(path):
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _layout(custom_metrics_dir, path):
    """path 가 배치 대상 원본 tier 파일이면 (engine, tier, fmt, 형제 tier 경로 템플릿)."""
    rel = os.path.relpath(os.path.abspath(path), custom_metrics_dir).replace("\\", "/")
    parts = rel.split("/")
    if len(parts) == 2 and parts[1][:-5] in TIERS and parts[1].endswith(".yaml"):
        engine = parts[0]
        fmt = {"mysql": FMT_MYSQLD, "postgresql": FMT_PG, "sqlserver": FMT_SQL_EXPORTER,
               "oracle": FMT_ORACLE}.get(engine)
        if fmt:
            return engine, parts[1][:-5], fmt, os.path.join(custom_metrics_dir, engine, "%s.yaml")
    if len(parts) == 3 and parts[:2] == ["oracle", "official"] and parts[2][:-5] in TIERS \
            and parts[2].endswith(".yaml"):
        return "oracle", parts[2][:-5], FMT_ORACLE, os.path.join(custom_metrics_dir, "oracle", "official", "%s.yaml")
    return None


def compose_file(engine, tier, src, text=None):
    """렌더 훅: 원본 tier 파일을 읽어 배치를 적용한 텍스트. 대상이 아니면 원문(text) 그대로."""
    if text is None:
        text = _read(src)
    cm_dir = custom_metrics_dir_of(src)
    if cm_dir is None:
        return text
    layout = _layout(cm_dir, src)
    if layout is None:
        return text
    file_engine, file_tier, fmt, template = layout
    if file_engine != engine or file_tier != tier:
        return text
    assignments = load_config(cm_dir)
    if not assignments.get(engine):
        return text
    texts = {t: (text if t == tier else _read(template % t)) for t in TIERS}
    community = engine == "oracle" and os.sep + "official" + os.sep not in template
    return compose_text(engine, tier, texts, assignments, fmt,
                        sources={t: template % t for t in TIERS}, strict=not community)


def mysql_blocks(custom_metrics_dir, tier, assignments=None, texts=None):
    """convert-mysql-collectors.py 용: [(name, spec)] — 배치 반영(없으면 원본 순서 그대로).

    assignments/texts 를 주면 디스크 대신 그 값을 쓴다(콘솔이 저장 전 변경안의 생성물을 계산할 때).
    """
    texts = texts or {t: _read(os.path.join(custom_metrics_dir, "mysql", "%s.yaml" % t)) for t in TIERS}
    units_by_tier = {t: units(FMT_MYSQLD, texts[t], "mysql/%s.yaml" % t) for t in TIERS if texts.get(t) is not None}
    if assignments is None:
        assignments = load_config(custom_metrics_dir)
    check_known("mysql", units_by_tier, assignments)
    return [(name, spec) for _, name, spec in select("mysql", tier, units_by_tier, assignments)]


def pg_blocks(custom_metrics_dir, tier, assignments=None, blocks=None):
    """build-pg-queries.py 용: ([(name, spec, src_label)], [disabled spec]) — 배치 반영."""
    if blocks is None:
        texts = {t: _read(os.path.join(custom_metrics_dir, "postgresql", "%s.yaml" % t)) for t in TIERS}
        units_by_tier = {t: units(FMT_PG, texts[t], "postgresql/%s.yaml" % t) for t in TIERS if texts[t] is not None}
    else:
        units_by_tier = {t: list(blocks.get("postgresql/%s.yaml" % t, {}).items()) for t in TIERS}
    if assignments is None:
        assignments = load_config(custom_metrics_dir)
    check_known("postgresql", units_by_tier, assignments)
    chosen = [(name, spec, "postgresql/%s.yaml" % source)
              for source, name, spec in select("postgresql", tier, units_by_tier, assignments)]
    off = [spec for _, _, spec in disabled("postgresql", units_by_tier, assignments)]
    return chosen, off
