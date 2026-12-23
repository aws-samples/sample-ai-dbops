#!/usr/bin/env python3
"""
convert-mysql-collectors.py — custom-metrics/mysql/{tier}.yaml (mysqld_exporter 형식 SSOT)
→ custom-metrics/mysql/sql-exporter/{tier}.yaml (burningalchemist/sql_exporter collector)

AUDIT C01: 공식 mysqld_exporter v0.16.0 은 커스텀 쿼리를 읽지 않으므로 sql_exporter 사이드카가 수집한다.
규칙: usage LABEL → key_labels, GAUGE/COUNTER → 값 컬럼별 단일 메트릭 <쿼리명>_<컬럼>,
      값이 2개 이상이면 queries/query_ref 로 SQL 1회 실행 공유. tier별 min_interval.
사용: python3 scripts/convert-mysql-collectors.py   (원본 수정 후 실행 → central-sync.sh publish mysql)
"""
import os
import yaml

MIN = {"realtime": "10s", "standard": "60s", "deep": "3600s", "nonaws": "30s"}
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "custom-metrics", "mysql")


class LS(str):
    pass


yaml.SafeDumper.add_representer(LS, lambda d, s: d.represent_scalar("tag:yaml.org,2002:str", s, style="|"))


def convert(tier: str) -> int:
    source = (os.path.join(ROOT, "..", "mysql-nonaws-custom-queries.yaml")
              if tier == "nonaws" else os.path.join(ROOT, f"{tier}.yaml"))
    with open(source, encoding="utf-8") as f:
        docs = list(yaml.safe_load_all(f))
    queries, metrics = [], []
    for d in docs:
        if not isinstance(d, dict):
            continue
        for qname, spec in d.items():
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
    coll = {"collector_name": f"mysql_{tier}", "min_interval": MIN[tier]}
    if queries:
        coll["queries"] = queries
    coll["metrics"] = metrics
    out = os.path.join(ROOT, "sql-exporter", f"{tier}.yaml")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    source_label = ("custom-metrics/mysql-nonaws-custom-queries.yaml"
                    if tier == "nonaws" else f"custom-metrics/mysql/{tier}.yaml")
    head = (f"# MySQL {tier} — sql_exporter collector (자동 생성: scripts/convert-mysql-collectors.py)\n"
            f"# 원본(SSOT): {source_label} — 이 파일을 직접 수정하지 말 것\n")
    if tier == "nonaws":
        head += "# Self-managed manual opt-in only; NOT loaded by default tier deployment.\n"
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        f.write(head + yaml.safe_dump(coll, sort_keys=False, allow_unicode=True, width=200))
    return len(metrics)


if __name__ == "__main__":
    for t in ("realtime", "standard", "deep", "nonaws"):
        print(t, convert(t))
