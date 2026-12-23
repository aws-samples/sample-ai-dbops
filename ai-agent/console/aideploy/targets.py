"""AI 조사 대상 목록 만들기 (aideploy): "모니터링 대상" → 대상 목록 파일 (dbops.ai.targets/v1).

AI 가 조사하는 대상은 설치 콘솔이 모니터링하는 DB 다. 이 모듈은
  1. 설치 설정(config.yaml 의 databases)에 등록한 DB 와, 클러스터에 붙어 있는 수집기(자동 발견)를 읽고,
  2. 등록한 주소를 이 계정 · 리전의 RDS / ElastiCache 리소스와 맞춰 식별자 · 종류 · 역할을 정하고,
  3. 대상 목록 문서를 만든다. 게시(S3)는 호출한 쪽이 한다 (publish).

AWS 를 직접 부르지 않는다: 리소스 요약은 discovery.Discovery.target_inventory() 가 준다. 그래서 여기의 규칙은
가짜 입력으로 그대로 시험할 수 있다. 읽는 쪽(진단 · 조사 흐름 Lambda)의 형식 검사는 security/target_registry.py 다.

대상이 되지 않는 것은 버리지 않고 이유와 함께 excluded 에 남긴다 (화면이 보여 준다).
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "dbops.ai.targets/v1"
OBJECT_KEY = "config/targets.json"
MAX_TARGETS = 200

# 설치 설정의 databases 키 → AI 엔진. 여기에 없는 키는 AI 가 조사하지 않는다
SECTION_ENGINE = {"aurora_mysql": "mysql", "aurora_postgresql": "postgresql", "rds_sqlserver": "sqlserver",
                  "elasticache_redis": "valkey"}
UNSUPPORTED_SECTIONS = {"rds_oracle": "Oracle", "dynamodb": "DynamoDB"}
# RDS API 의 엔진 이름 → AI 엔진 (Aurora 와 클러스터가 아닌 RDS 가 같은 엔진이다)
RDS_ENGINE = {"aurora-mysql": "mysql", "mysql": "mysql", "aurora-postgresql": "postgresql", "postgres": "postgresql"}
# 자동 발견 수집기의 db-engine 라벨 → AI 엔진 (installer/auto-discovery/discovery.sh 가 쓰는 이름)
COLLECTOR_ENGINE = {"aurora-mysql": "mysql", "mysql": "mysql", "aurora-postgresql": "postgresql", "postgresql": "postgresql",
                    "postgres": "postgresql", "sqlserver": "sqlserver", "redis": "valkey", "valkey": "valkey"}
ENGINE_LABEL = {"mysql": "MySQL", "postgresql": "PostgreSQL", "sqlserver": "SQL Server", "valkey": "Valkey"}
GRADES = ("gold", "silver", "bronze")
POSTGRESQL_ACTION_MIN_MAJOR = 17            # 조치 계정의 pg_maintain 은 PostgreSQL 17 부터 있다

_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_USER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,62}")
_SECRET_ARN_RE = re.compile(r"arn:(aws[a-z-]*):secretsmanager:([a-z0-9-]+):(\d{12}):secret:[A-Za-z0-9/_+=.@!-]{1,512}")

REASON = {
    "unsupported_engine": "AI 조사가 지원하지 않는 엔진입니다 ({label}).",
    "not_found": "이 계정 · 리전의 RDS · ElastiCache 에서 이 주소를 찾지 못했습니다 (다른 계정의 DB, 프록시, 직접 정한 DNS 이름일 수 있습니다).",
    "not_found_id": "이 계정 · 리전의 RDS · ElastiCache 에 이 식별자의 리소스가 없습니다 (지워진 DB 의 수집기가 남아 있을 수 있습니다).",
    "multi_az_cluster": "Aurora 가 아닌 다중 AZ DB 클러스터는 아직 지원하지 않습니다.",
    "engine_mismatch": "모니터링에 등록한 엔진({registered})과 실제 엔진({actual})이 다릅니다.",
    "other_account": "다른 계정 또는 리전의 DB 입니다 ({where}). AI 스택은 이 계정 · 리전의 DB 만 조사합니다.",
    "bad_entry": "모니터링 설정의 항목을 읽지 못했습니다 (이름 또는 주소가 없습니다).",
}
_JSON_FORMAT = "json"      # 시크릿 문자열의 형식 이름 (값이 JSON 객체)
_WARN_LOGIN_ELSEWHERE = "모니터링 계정 시크릿이 다른 계정 또는 리전에 있어 DB 에 직접 접속하지 않습니다."
WARNING = {
    "no_login": "모니터링 계정 정보가 없어 DB 에 직접 접속하지 않습니다. AWS 지표 · 로그로만 조사합니다.",
    "secret_elsewhere": _WARN_LOGIN_ELSEWHERE,
    "replica": "읽기 복제본입니다 (원본 {source}). 진단만 하고 조치는 하지 않습니다.",
    "status": "DB 상태가 available 이 아닙니다 ({status}).",
    "reader_endpoint": "reader 엔드포인트로 등록돼 있습니다. AI 는 클러스터의 writer 엔드포인트로 조회합니다.",
    "instance_endpoint": "클러스터의 인스턴스 주소로 등록돼 있습니다. AI 는 클러스터 단위로 조사합니다.",
    "other_vpc": "DB 가 AI Lambda 와 다른 VPC 에 있습니다 ({vpc}). 네트워크가 연결돼 있지 않으면 DB 직접 조회는 실패합니다.",
    "sqlserver": "SQL Server 는 AWS 지표 · 로그 · Performance Insights 로 조사합니다 (DB 직접 조회 도구 없음).",
}


def _major(version) -> int | None:
    match = re.match(r"(\d+)", str(version or ""))
    return int(match.group(1)) if match else None


# ───────────────────────────── 설치 설정 읽기 ─────────────────────────────

def read_installation(workspace) -> dict:
    """중앙 관리 작업공간의 config.yaml (이 콘솔의 설치 마법사가 만든 설치 설정) → 모니터링에 등록한 DB.

    → {"status": "ok" | "absent" | "unreadable", "reason", "account_id", "region", "rows": [...], "unsupported": [...],
       "secret_name_pattern": 자동 발견의 모니터링 계정 시크릿 이름 규칙 (설정에 없으면 None)}
    rows 의 항목: {"section", "engine", "name", "endpoint", "port", "username", "secret_arn", "grade"}
    """
    out = {"status": "absent", "reason": None, "account_id": None, "region": None, "rows": [], "unsupported": []}
    out["secret_name_pattern"] = None
    if not workspace:
        out["reason"] = "이 콘솔에 연결된 모니터링 설치가 없습니다."
        return out
    path = Path(workspace) / "config.yaml"
    if not path.is_file():
        out["reason"] = "모니터링 설치 설정(config.yaml)이 아직 없습니다."
        return out
    try:
        import yaml

        body = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as error:            # 문장을 옮기지 않는다 (경로 · 값이 들어 있을 수 있다)
        out.update(status="unreadable", reason=f"모니터링 설치 설정을 읽지 못했습니다 ({type(error).__name__}).")
        return out
    discovery = ((body.get("monitoring") or {}).get("auto_discovery") if isinstance(body, dict) and
                 isinstance(body.get("monitoring"), dict) else None)
    if isinstance(discovery, dict) and isinstance(discovery.get("secret_name_pattern"), str):
        out["secret_name_pattern"] = discovery["secret_name_pattern"]
    databases = body.get("databases") if isinstance(body, dict) else None
    if not isinstance(databases, dict):
        out.update(status="ok", reason="모니터링 설치 설정에 등록한 DB 가 없습니다.")
        return out
    out.update(status="ok", account_id=str(body.get("aws_account_id") or "") or None,
               region=str(body.get("aws_region") or "") or None)
    for section, entries in databases.items():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if section in UNSUPPORTED_SECTIONS:
                name = entry.get("name") or entry.get("table_name")
                if isinstance(name, str) and name != "*":
                    out["unsupported"].append({"name": name[:128], "label": UNSUPPORTED_SECTIONS[section]})
                continue
            if section not in SECTION_ENGINE:
                continue
            port = entry.get("port")
            out["rows"].append({
                "section": section, "engine": SECTION_ENGINE[section],
                "name": entry.get("name") if isinstance(entry.get("name"), str) else None,
                "endpoint": str(entry.get("endpoint") or "").strip().lower() or None,
                "port": port if isinstance(port, int) and not isinstance(port, bool) else None,
                "username": entry.get("username") if isinstance(entry.get("username"), str) else None,
                "secret_arn": entry.get("password_secret_arn") if isinstance(entry.get("password_secret_arn"), str) else None,
                "grade": entry.get("grade") if entry.get("grade") in GRADES else None,
            })
    return out


# ───────────────────────────── 주소 → AWS 리소스 ─────────────────────────────

def index_inventory(inventory: dict) -> dict:
    """주소(소문자) → 그 주소가 가리키는 리소스. 값: {"type": "cluster"|"cluster_reader"|"cluster_member"|"instance"|"cache", "row"}"""
    by_endpoint, clusters = {}, {c["identifier"]: c for c in inventory.get("clusters") or []}
    for cluster in clusters.values():
        if cluster.get("endpoint"):
            by_endpoint[cluster["endpoint"]] = {"type": "cluster", "row": cluster}
        if cluster.get("reader_endpoint"):
            by_endpoint.setdefault(cluster["reader_endpoint"], {"type": "cluster_reader", "row": cluster})
    for instance in inventory.get("instances") or []:
        if not instance.get("endpoint"):
            continue
        owner = clusters.get(instance.get("cluster") or "")
        if owner is not None:
            by_endpoint.setdefault(instance["endpoint"], {"type": "cluster_member", "row": owner, "member": instance})
        else:
            by_endpoint[instance["endpoint"]] = {"type": "instance", "row": instance}
    for group in inventory.get("replication_groups") or []:
        for endpoint in group.get("endpoints") or []:
            by_endpoint.setdefault(endpoint, {"type": "cache", "row": group})
    return by_endpoint


def index_identifiers(inventory: dict) -> dict:
    """식별자 → 그 식별자가 가리키는 리소스 (index_inventory 와 같은 모양). 자동 발견 수집기는 주소가 아니라 식별자를 안다.

    클러스터에 속한 인스턴스의 식별자는 그 클러스터를 가리킨다 (AI 는 클러스터 단위로 조사한다).
    """
    by_id, clusters = {}, {c["identifier"]: c for c in inventory.get("clusters") or []}
    for group in inventory.get("replication_groups") or []:
        for name in (group["identifier"], *(group.get("nodes") or [])):
            by_id.setdefault(name, {"type": "cache", "row": group})
    for instance in inventory.get("instances") or []:
        owner = clusters.get(instance.get("cluster") or "")
        if owner is not None:
            by_id[instance["identifier"]] = {"type": "cluster_member_id", "row": owner, "member": instance}
        else:
            by_id[instance["identifier"]] = {"type": "instance", "row": instance}
    for cluster in clusters.values():           # 클러스터 식별자가 인스턴스 식별자와 같으면 클러스터가 이긴다
        by_id[cluster["identifier"]] = {"type": "cluster", "row": cluster}
    return by_id


def _login(row: dict, account_id: str, region: str, fmt: str = "password") -> tuple[dict | None, str | None]:
    """모니터링 계정 → (목록에 넣을 접속 정보, 경고 키)."""
    arn = row.get("secret_arn")
    match = _SECRET_ARN_RE.fullmatch(arn or "")
    username = row.get("username") if _USER_RE.fullmatch(row.get("username") or "") else None
    if not match or (fmt == "password" and not username):
        return None, "no_login"
    if match.group(3) != account_id or match.group(2) != region:
        return None, "secret_elsewhere"
    return {"username": username, "secret_arn": arn, "format": fmt}, None


def _grade(row: dict, tags: dict) -> tuple[str, str]:
    """등급: 모니터링에 등록한 등급 → DB 의 monitoring:grade 태그 → gold (가장 조심스러운 쪽)."""
    if row.get("grade") in GRADES:
        return row["grade"], "모니터링에 등록한 등급"
    tagged = str((tags or {}).get("monitoring:grade") or "").lower()
    mapped = {"gold": "gold", "full": "gold", "silver": "silver", "standard": "silver", "bronze": "bronze",
              "basic": "bronze"}.get(tagged)
    if mapped:
        return mapped, "DB 의 monitoring:grade 태그"
    return "gold", "기본값 (등록한 등급과 태그가 없음)"


def _resolve(row: dict, found: dict, inventory: dict, account_id: str, region: str, lambda_vpc: str | None):
    """등록한 항목 하나 + 주소가 가리키는 리소스 → (대상 id, 항목) 또는 (None, 이유 키, 이유 인자)."""
    engine, resource, warnings = row["engine"], found["row"], []
    if found["type"] == "cache":
        if engine != "valkey":
            return None, "engine_mismatch", {"registered": ENGINE_LABEL[engine], "actual": "Valkey"}
        entry = {"engine": "valkey", "kind": "replication_group",
                 "endpoint": row.get("endpoint") or next(iter(resource.get("endpoints") or []), None),
                 "port": row.get("port") or resource.get("port"),
                 "engine_version": None, "role": "single", "resource_ids": [resource["identifier"], *resource.get("nodes", [])],
                 "monitoring": None}
        status, tags, vpc = resource.get("status"), {}, None
    else:
        raw_engine = str(resource.get("engine") or "")
        actual = "sqlserver" if raw_engine.startswith("sqlserver") else RDS_ENGINE.get(raw_engine)
        if actual != engine:
            return None, "engine_mismatch", {"registered": ENGINE_LABEL.get(engine, engine), "actual": raw_engine or "알 수 없음"}
        if found["type"] != "instance" and not raw_engine.startswith("aurora-"):
            return None, "multi_az_cluster", {}
        members = {i["identifier"]: i for i in inventory.get("instances") or [] if i.get("cluster") == resource["identifier"]}
        if found["type"] == "instance":
            kind, role = "rds_instance", "replica" if resource.get("replica_of") else "single"
            ids = [resource["identifier"], resource.get("resource_id")]
            if role == "replica":
                warnings.append(WARNING["replica"].format(source=resource["replica_of"]))
        else:
            kind, role = "aurora_cluster", "writer"
            ids = [resource["identifier"], *members, *[m.get("resource_id") for m in members.values()]]
            if found["type"] == "cluster_reader":
                warnings.append(WARNING["reader_endpoint"])
            elif found["type"] == "cluster_member":
                warnings.append(WARNING["instance_endpoint"])
        entry = {"engine": engine, "kind": kind, "endpoint": resource.get("endpoint") or None, "port": resource.get("port") or row.get("port"),
                 "engine_version": resource.get("engine_version") or None, "role": role,
                 "resource_ids": [item for item in ids if item], "monitoring": None}
        status, tags, vpc = resource.get("status"), resource.get("tags") or {}, resource.get("vpc_id")
        if engine == "sqlserver":
            warnings.append(WARNING["sqlserver"])
        else:
            login, problem = _login(row, account_id, region, row.get("secret_format") or "password")
            entry["monitoring"] = login
            if problem:
                warnings.append(WARNING[problem])
        if lambda_vpc and vpc and vpc != lambda_vpc and engine != "sqlserver":
            warnings.append(WARNING["other_vpc"].format(vpc=vpc))
    if status and status != "available":
        warnings.append(WARNING["status"].format(status=status))
    grade, basis = _grade(row, tags)
    if row.get("identifier"):           # 자동 발견: 이름은 대상의 식별자 (클러스터 구성 인스턴스의 수집기도 클러스터 이름으로 보인다)
        name = resource["identifier"]
    else:
        name = row["name"] if _NAME_RE.fullmatch(row.get("name") or "") else resource["identifier"]
    entry.update(name=name, metric_label=row.get("metric_label") or name, grade=grade, grade_basis=basis,
                 warnings=warnings, sources=[row.get("source") or "installer"], vpc_id=vpc,
                 security_group_ids=list(resource.get("security_group_ids") or []),
                 actions_possible=bool(entry["kind"] != "replication_group" and engine != "sqlserver" and entry["role"] != "replica"
                                       and (engine != "postgresql" or (_major(entry["engine_version"]) or 0) >= POSTGRESQL_ACTION_MIN_MAJOR)))
    return resource["identifier"], entry, None


def build(*, env_name: str, account_id: str, region: str, installation: dict, inventory: dict, collectors=(),
          lambda_vpc: str | None = None, now: datetime | None = None) -> dict:
    """모니터링 대상 → 대상 목록. → {"doc": 파일 내용, "excluded": [{"name", "engine", "reason"}], "digest"}

    installation: read_installation() 의 결과. collectors: 클러스터에 붙어 있는 수집기 (자동 발견, collectors.read 의 rows 에
    모니터링 계정 시크릿의 ARN 을 더한 것) — [{"identifier", "engine", "account_id", "region", "grade", "secret_arn"}].
    같은 리소스를 가리키는 항목이 여럿이면 하나로 합친다 (설치 설정의 것이 이름 · 계정 정보의 기준이다).
    """
    by_endpoint, by_identifier = index_inventory(inventory), index_identifiers(inventory)
    targets, excluded = {}, []
    for item in installation.get("unsupported") or []:
        excluded.append({"name": item["name"], "engine": item["label"],
                         "reason": REASON["unsupported_engine"].format(label=item["label"])})
    rows = [dict(row, source="installer") for row in installation.get("rows") or []]
    for collector in collectors or ():
        engine = COLLECTOR_ENGINE.get(str(collector.get("engine") or ""))
        identifier = str(collector.get("identifier") or "")
        if not engine or not identifier:
            continue
        where = f"{collector.get('account_id') or '?'} / {collector.get('region') or '?'}"
        if (collector.get("account_id") and collector["account_id"] != account_id) or \
                (collector.get("region") and collector["region"] != region):
            excluded.append({"name": identifier, "engine": ENGINE_LABEL[engine], "reason": REASON["other_account"].format(where=where)})
            continue
        rows.append({"section": "collector", "engine": engine, "name": identifier, "identifier": identifier,
                     "endpoint": None, "port": None, "username": None, "secret_arn": collector.get("secret_arn"),
                     "secret_format": _JSON_FORMAT,
                     "grade": collector.get("grade") if collector.get("grade") in GRADES else None, "source": "collector"})
    for row in rows:
        label = ENGINE_LABEL.get(row["engine"], row["engine"])
        if not row.get("name") or not (row.get("endpoint") or row.get("identifier")):
            excluded.append({"name": row.get("name") or "(이름 없음)", "engine": label, "reason": REASON["bad_entry"]})
            continue
        # 설치 설정의 DB 는 등록한 주소로, 자동 발견 수집기는 라벨의 식별자로 리소스를 찾는다
        found = by_identifier.get(row["identifier"]) if row.get("identifier") else by_endpoint.get(row["endpoint"])
        if found is None:
            excluded.append({"name": row["name"], "engine": label,
                             "reason": REASON["not_found_id" if row.get("identifier") else "not_found"]})
            continue
        target_id, entry, detail = _resolve(row, found, inventory, account_id, region, lambda_vpc)
        if target_id is None:
            excluded.append({"name": row["name"], "engine": label, "reason": REASON[entry].format(**detail)})
            continue
        known = targets.get(target_id)
        if known is None:
            targets[target_id] = entry
        else:                       # 같은 리소스의 두 번째 항목: 출처를 더하고, 없던 계정 정보만 채운다
            known["sources"] = sorted(set(known["sources"]) | set(entry["sources"]))
            if known.get("monitoring") is None and entry.get("monitoring") is not None:
                known["monitoring"] = entry["monitoring"]
                known["warnings"] = [w for w in known["warnings"] if w not in (WARNING["no_login"], WARNING["secret_elsewhere"])]
    if len(targets) > MAX_TARGETS:
        raise ValueError(f"조사 대상이 너무 많습니다 ({len(targets)}개, 최대 {MAX_TARGETS}개)")
    moment = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ordered = {key: targets[key] for key in sorted(targets)}
    doc = {"schema": SCHEMA, "generated_at": moment, "env_name": env_name, "targets": ordered}
    return {"doc": doc, "excluded": sorted(excluded, key=lambda item: (item["engine"], item["name"])),
            "digest": digest(doc)}


def lambda_vpc(doc: dict) -> str | None:
    """Lambda 를 둘 VPC 의 기본값: DB 에 직접 접속하는 대상(MySQL · PostgreSQL)이 가장 많은 VPC."""
    counts = {}
    for entry in doc["targets"].values():
        if entry["engine"] in ("mysql", "postgresql") and entry.get("vpc_id"):
            counts[entry["vpc_id"]] = counts.get(entry["vpc_id"], 0) + 1
    return sorted(counts, key=lambda vpc: (-counts[vpc], vpc))[0] if counts else None


def default_subnets(doc: dict, vpc_id: str | None, subnets, security_groups, admits, limit: int = 3) -> list[str]:
    """Lambda 를 둘 서브넷의 기본값: 그 VPC 의, NAT 기본 경로가 있는 프라이빗 서브넷 (최대 limit 개).

    DB 에 직접 접속하는 대상의 보안 그룹이 이미 받아 주는 서브넷을 먼저 고른다: 콘솔은 보안 그룹을 바꾸지 않으므로,
    받아 주지 않는 서브넷을 고르면 그 DB 는 직접 조회가 안 되고 조치 계정을 만들 DB 라면 사전 확인이 배포를 막는다.
    모든 대상이 이미 허용하는 서브넷만 고른다. 그런 서브넷이 하나도 없을 때만 기존의
    허용 대상 수 순서로 돌아가며, 받지 않는 DB 는 사전 확인에서 계속 알려 준다.
    """
    private = [s for s in subnets or [] if isinstance(s, dict) and s.get("vpc_id") == vpc_id and s.get("route") == "nat" and s.get("id")]
    groups = security_groups or {}
    direct = [entry for entry in doc["targets"].values()
              if entry.get("monitoring") and entry.get("port") and entry.get("vpc_id") == vpc_id]

    def admitted(subnet: dict) -> int:
        count = 0
        for entry in direct:
            rules = [rule for group in entry.get("security_group_ids") or [] for rule in ((groups.get(group) or {}).get("ingress") or [])]
            count += bool(rules and admits(rules, entry["port"], subnet.get("cidr")))
        return count

    preferred = [s for s in private if direct and admitted(s) == len(direct)]
    if limit >= 2 and preferred:
        second = next((s for s in preferred[1:] if s.get("az") and s.get("az") != preferred[0].get("az")), None)
        if preferred[0].get("az") and second:
            chosen = [preferred[0], second]
            return [s["id"] for s in (chosen + [s for s in preferred if s not in chosen])[:limit]]
    if preferred:
        return [s["id"] for s in preferred[:limit]]
    return [s["id"] for s in sorted(private, key=lambda s: (-admitted(s), s["id"]))][:limit]


def unconventional_secrets(doc: dict) -> list[str]:
    """이름 규약(db-monitoring/…, /db-monitoring/…) 밖의 모니터링 계정 시크릿 ARN: 진단 Lambda 의 권한에 따로 넣어야 한다."""
    out = []
    for entry in doc["targets"].values():
        arn = (entry.get("monitoring") or {}).get("secret_arn")
        name = arn.split(":secret:", 1)[1] if arn and ":secret:" in arn else ""
        if arn and not name.startswith(("db-monitoring/", "/db-monitoring/")) and arn not in out:
            out.append(arn)
    return sorted(out)


def digest(doc: dict) -> str:
    """만든 시각을 뺀 내용의 지문. 내용이 같으면 다시 올리지 않는다."""
    body = {key: value for key, value in doc.items() if key != "generated_at"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def summary(result: dict) -> dict:
    """화면 · 계획에 보여 줄 요약 (주소와 시크릿 ARN 은 넣지 않는다)."""
    rows = []
    for target_id, entry in result["doc"]["targets"].items():
        rows.append({"id": target_id, "name": entry["name"], "engine": entry["engine"], "kind": entry["kind"],
                     "role": entry["role"], "engine_version": entry.get("engine_version"),
                     "direct_sql": entry.get("monitoring") is not None, "actions_possible": bool(entry.get("actions_possible")),
                     "warnings": list(entry.get("warnings") or []), "sources": list(entry.get("sources") or []),
                     "grade": entry.get("grade")})
    return {"targets": rows, "excluded": list(result["excluded"]), "digest": result["digest"],
            "generated_at": result["doc"]["generated_at"]}


def publish(s3, bucket: str, doc: dict, key: str = OBJECT_KEY) -> None:
    """대상 목록을 AI 스택의 버킷에 올린다 (Lambda 가 실행 중에 읽는다)."""
    s3.put_object(Bucket=bucket, Key=key, Body=json.dumps(doc, ensure_ascii=False, indent=1).encode("utf-8"),
                  ContentType="application/json")
