#!/usr/bin/env python3
"""
convert-mysql-collectors.py — custom-metrics/mysql/{tier}.yaml (mysqld_exporter 형식 SSOT)
→ custom-metrics/mysql/sql-exporter/{tier}.yaml (burningalchemist/sql_exporter collector)

AUDIT C01: 공식 mysqld_exporter v0.16.0 은 커스텀 쿼리를 읽지 않으므로 sql_exporter 사이드카가 수집한다.
규칙: usage LABEL → key_labels, GAUGE/COUNTER → 값 컬럼별 단일 메트릭 <쿼리명>_<컬럼>,
      값이 2개 이상이면 queries/query_ref 로 SQL 1회 실행 공유. tier별 min_interval.
사용: python3 scripts/convert-mysql-collectors.py   (원본 수정 후 실행 → central-sync.sh publish mysql)
배치: custom-metrics/script-assignments.yaml 의 mysql 항목대로 블록을 tier 간 이동/제외한다(dbops_assignments).
      설정이 없으면 원본 순서 그대로라 출력이 바이트 단위로 같다. nonaws 는 배치 대상이 아니다.
"""
import os
import yaml


def _load_assignments():
    # sys.path 를 바꾸지 않고 파일 경로로 적재한다(콘솔이 이 스크립트를 in-process 로 읽을 때도 안전).
    import importlib.util
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib", "dbops_assignments.py")
    spec = importlib.util.spec_from_file_location("_dbops_assignments_%x" % (hash(path) & 0xffffffff), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dbops_assignments = _load_assignments()

MIN = {"realtime": "10s", "standard": "60s", "deep": "3600s", "nonaws": "30s"}
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "custom-metrics", "mysql")


class LS(str):
    pass


yaml.SafeDumper.add_representer(LS, lambda d, s: d.represent_scalar("tag:yaml.org,2002:str", s, style="|"))


def render_collector(tier: str, assignments=None, texts=None):
    """(생성 텍스트, 메트릭 수) — 파일을 쓰지 않는다(콘솔이 저장 전 변경안의 같은 바이트를 계산하는 데 쓴다)."""
    if tier == "nonaws":
        source = os.path.join(ROOT, "..", "mysql-nonaws-custom-queries.yaml")
        with open(source, encoding="utf-8") as f:
            blocks = [item for d in yaml.safe_load_all(f) if isinstance(d, dict) for item in d.items()]
    else:
        try:
            blocks = dbops_assignments.mysql_blocks(os.path.join(ROOT, ".."), tier, assignments, texts)
        except dbops_assignments.AssignmentError as exc:
            raise SystemExit("ERROR: script-assignments: %s" % exc)
    queries, metrics = [], []
    for qname, spec in blocks:
        cols = [(list(m.keys())[0], list(m.values())[0]) for m in spec["metrics"]]
        labels = [c for c, s in cols if s.get("usage") == "LABEL"]
        vals = [(c, s) for c, s in cols if s.get("usage") in ("GAUGE", "COUNTER")]
        q = LS(spec["query"].rstrip() + "\n")
        if len(vals) > 1:
            queries.append({"query_name": qname, "query": q})
        for c, s in vals:
            m = {"metric_name": f"{qname}_{c}",
                 "type": "counter" if s["usage"] == "COUNTER" else "gauge",
                 "help": (s.get("description") or c).replace("\n", " ")}
            if labels:
                m["key_labels"] = labels
            m["values"] = [c]
            if len(vals) > 1:
                m["query_ref"] = qname
            else:
                m["query"] = q
            metrics.append(m)
    if not metrics:
        raise SystemExit(f"ERROR: mysql_{tier} collector 에 메트릭이 없다 — sql_exporter collector 는 1개 이상 필요"
                         " (script-assignments 로 전부 제외/이동했는지 확인)")
    coll = {"collector_name": f"mysql_{tier}", "min_interval": MIN[tier]}
    if queries:
        coll["queries"] = queries
    coll["metrics"] = metrics
    source_label = ("custom-metrics/mysql-nonaws-custom-queries.yaml"
                    if tier == "nonaws" else f"custom-metrics/mysql/{tier}.yaml")
    head = (f"# MySQL {tier} — sql_exporter collector (자동 생성: scripts/convert-mysql-collectors.py)\n"
            f"# 원본(SSOT): {source_label} — 이 파일을 직접 수정하지 말 것\n")
    if tier == "nonaws":
        head += "# Self-managed manual opt-in only; NOT loaded by default tier deployment.\n"
    return head + yaml.safe_dump(coll, sort_keys=False, allow_unicode=True, width=200), len(metrics)


def convert(tier: str) -> int:
    text, count = render_collector(tier)
    out = os.path.join(ROOT, "sql-exporter", f"{tier}.yaml")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    return count


if __name__ == "__main__":
    for t in ("realtime", "standard", "deep", "nonaws"):
        print(t, convert(t))
