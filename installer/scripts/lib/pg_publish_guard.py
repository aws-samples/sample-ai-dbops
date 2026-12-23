"""Validate PostgreSQL query source names and guarded user registrations before publish."""
import glob
import hashlib
import json
import os
import re

import yaml

try:
    from . import pg_registered_sql
except ImportError:
    import importlib.util
    _path = os.path.join(os.path.dirname(__file__), "pg_registered_sql.py")
    _spec = importlib.util.spec_from_file_location("_pg_registered_sql", _path)
    pg_registered_sql = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(pg_registered_sql)


class _UniqueLoader(yaml.SafeLoader):
    pass


def _mapping(loader, node):
    loader.flatten_mapping(node)
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node)
        if key in result:
            raise ValueError("YAML 중복 키: %s" % key)
        result[key] = loader.construct_object(value_node)
    return result


_UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)
_COLUMN = re.compile(r"[a-z_][a-z0-9_]{0,63}\Z")
_PREFIX = "WITH _dbops_source AS MATERIALIZED (\n"
_SUFFIX = "\n),\n_dbops_rows AS MATERIALIZED"


# 게시 전 비교용 기대 wrapper 텍스트(실행하지 않는다). 채우는 값은 모두 위에서 검사한 것이다:
# raw 는 pg_registered_sql.validate 통과 SQL, 컬럼 이름은 _COLUMN 정규식 통과 식별자(큰따옴표로 감쌈)
_GUARD_WRAPPER = ("WITH _dbops_source AS MATERIALIZED (\n%s\n),\n"
                  "_dbops_rows AS MATERIALIZED (\n  SELECT %s FROM _dbops_source\n),\n"
                  "_dbops_guard AS MATERIALIZED (\n"
                  "  SELECT 1 / CASE WHEN EXISTS (\n"
                  "    SELECT 1 FROM _dbops_rows %sHAVING COUNT(*) > 1\n"
                  "  ) THEN 0 ELSE 1 END AS allowed\n)\n"
                  "SELECT %s FROM _dbops_rows r CROSS JOIN _dbops_guard g WHERE g.allowed = 1\n")


def _expected_wrapper(raw, projection, group, selected):
    """중복 시계열 방지 wrapper 의 기대 텍스트 (게시본과 바이트 단위로 비교한다)."""
    return _GUARD_WRAPPER % (raw, projection, group, selected)


def _check_registered(name, spec, source):
    if not re.fullmatch(r"aki_[a-z0-9_]{1,46}", name):
        raise ValueError("%s:%s: 등록 블록명은 aki_ 와 소문자 식별자(최대 50자)" % (source, name))
    if not isinstance(spec, dict) or set(spec) - {"query", "metrics", "master", "cache_seconds"}:
        raise ValueError("%s:%s: 등록 블록 필드가 올바르지 않음" % (source, name))
    metrics, query = spec.get("metrics"), spec.get("query")
    if spec.get("master") is not True or not isinstance(metrics, list) or not isinstance(query, str):
        raise ValueError("%s:%s: master:true 와 안전한 query/metrics 필수" % (source, name))
    if not query.startswith(_PREFIX) or query.count(_SUFFIX) != 1:
        raise ValueError("%s:%s: 중복 시계열 방지 wrapper 가 없음" % (source, name))
    columns, labels = [], []
    for item in metrics:
        if not isinstance(item, dict) or len(item) != 1:
            raise ValueError("%s:%s: 수집 컬럼 선언 형식 오류" % (source, name))
        col, meta = next(iter(item.items()))
        if (not isinstance(col, str) or not _COLUMN.fullmatch(col) or col in columns
                or not isinstance(meta, dict) or set(meta) != {"usage", "description"}
                or meta.get("usage") not in ("LABEL", "GAUGE", "COUNTER")
                or not isinstance(meta.get("description"), str) or not meta["description"].strip()
                or meta["usage"] == "LABEL" and (col == "server" or col.startswith("__"))):
            raise ValueError("%s:%s: 수집 컬럼/라벨 충돌" % (source, name))
        columns.append(col)
        if meta["usage"] == "LABEL":
            labels.append(col)
    if not columns or len(labels) == len(columns) or len(labels) > 5 or len(columns) > 16:
        raise ValueError("%s:%s: 숫자 컬럼 필수/컬럼 수 초과" % (source, name))
    raw = query[len(_PREFIX):].split(_SUFFIX, 1)[0]
    try:
        pg_registered_sql.validate(raw)
    except ValueError as exc:
        raise ValueError("%s:%s: %s" % (source, name, exc)) from exc
    projection = ["COALESCE(\"%s\"::text, '') AS \"%s\"" % (c, c) if c in labels else '"%s"' % c for c in columns]
    group = "GROUP BY " + ", ".join('"%s"' % c for c in labels) + " " if labels else ""
    selected = ", ".join('r."%s"' % c for c in columns)
    expected = _expected_wrapper(raw, ", ".join(projection), group, selected)
    if query != expected:
        raise ValueError("%s:%s: 중복 시계열 방지 wrapper 가 변경됨" % (source, name))


def _read_blocks(path):
    result = {}
    with open(path, encoding="utf-8") as stream:
        for doc in yaml.load_all(stream, Loader=_UniqueLoader):
            if not isinstance(doc, dict):
                raise ValueError("YAML 문서는 mapping 이어야 함: %s" % path)
            for name, spec in doc.items():
                if name in result:
                    raise ValueError("동일 파일의 블록명 중복: %s" % name)
                result[name] = spec
    return result


def _spec_hash(spec):
    if not isinstance(spec, dict):
        raise ValueError("쿼리 블록은 mapping 이어야 함")
    payload = {key: value for key, value in spec.items() if key != "cache_seconds"}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def check_sources(root, check_cache):
    contract_path = os.path.join(root, "postgresql", "publish-contract.json")
    with open(contract_path, encoding="utf-8") as stream:
        contract = json.load(stream)
    approved = contract["spec_hashes"]
    sources = contract["source_files"]
    opt = ["postgresql/" + os.path.basename(p) for p in glob.glob(
        os.path.join(root, "postgresql", "optional-*.yaml"))]
    if sorted(p for p in sources if p.startswith("postgresql/optional-")) != sorted(opt):
        raise ValueError("optional PG 원본 파일 추가/삭제는 코드 리뷰와 계약 갱신 필요")
    approved_sources = contract["source_of"]
    if set(approved_sources) != set(approved):
        raise ValueError("PG 승인 원본 소속 계약이 불완전함")
    observed, emitted, snapshots = set(), set(), {}
    for source in sources:
        path = os.path.join(root, source)
        if not os.path.isfile(path):
            raise ValueError("PG 승인 원본 파일이 없음: %s" % source)
        blocks = _read_blocks(path)
        snapshots[source] = blocks
        for name, spec in blocks.items():
            if name in observed:
                raise ValueError("PG 원본 블록명 중복: %s" % name)
            observed.add(name)
            check_cache(spec, name, source)
            if name in approved:
                if (approved_sources[name] != source or _spec_hash(spec) != approved[name]
                        or pg_registered_sql.normalized_hash(spec.get("query")) != contract["sql_hashes"][name]):
                    raise ValueError("PG 기본/선택 원본 변조는 코드 리뷰 필요: %s (%s)" % (name, source))
            else:
                _check_registered(name, spec, source)
            for item in spec["metrics"]:
                for column, meta in item.items():
                    if meta.get("usage") in ("LABEL", "DISCARD"):
                        continue
                    metric = "%s_%s" % (name, column)
                    if metric in emitted:
                        raise ValueError("PG 메트릭 합성명 충돌: %s" % metric)
                    emitted.add(metric)
    if not set(approved).issubset(observed):
        raise ValueError("승인된 PG 기본/선택 원본 블록이 삭제됨: %s" % sorted(set(approved)-observed)[:5])
    return snapshots
