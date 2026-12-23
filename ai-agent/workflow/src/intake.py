"""
Intake 단계 (FR-IN-01/04/05).

  0. 진입점별 입력을 대상 ID 로 바꾼다
       - 콘솔/CLI      : target_id
       - T1 (FR-IN-03) : db_identifier (+ server_id, collection_interval, mode)  인스턴스 ID 면 소속 클러스터로
       - CloudWatch 알람 (FR-IN-02): alarm (EventBridge detail) 의 지표 차원에서 DB 식별자를 꺼낸다
  1. 입력 대상을 Workshop 대상 목록과 대조하고, 실제 리소스를 조회해 현재 writer 와 상태를 확인한다.
     server_id(account/region/identifier)가 주어지면 실제 값과 다를 때 TARGET_MISMATCH 로 끝낸다.
  2. 같은 대상에 진행 중인 인시던트가 있으면 새 신호를 기존 인시던트에 병합하고 이 실행은 끝낸다.
  3. META 를 기록하고 Health Check 목록(엔진별)을 돌려준다.
  4. 조사 시간창(window.py)을 정해 META·Health Check·조사 입력에 같은 값으로 넘긴다.
"""

import os
import json
import re
import time
import uuid

import boto3
from botocore.exceptions import ClientError

from checks import CHECKS, for_target
from common import journal_put, load_targets, now_iso, output_language, step_log, table
from window import build_window

_rds = boto3.client("rds")
_ec = boto3.client("elasticache")
_sts = boto3.client("sts")
_sfn = boto3.client("stepfunctions")

ACCOUNT_ID = os.environ.get("ACCOUNT_ID") or _sts.get_caller_identity()["Account"]
REGION = os.environ["AWS_REGION"]
_SYMPTOM_MAX = 2000


class IntakeError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _resolve(target_id: str, spec: dict) -> dict:
    """실제 리소스 조회 → 현재 역할(writer)·상태."""
    kind = spec["kind"]
    if kind == "aurora_cluster":
        c = _rds.describe_db_clusters(DBClusterIdentifier=target_id)["DBClusters"][0]
        writer = next((m["DBInstanceIdentifier"] for m in c["DBClusterMembers"] if m["IsClusterWriter"]), None)
        readers = [m["DBInstanceIdentifier"] for m in c["DBClusterMembers"] if not m["IsClusterWriter"]]
        if not writer:
            raise IntakeError("NO_WRITER", f"{target_id} 에 writer 인스턴스가 없습니다")
        dbi = _rds.describe_db_instances(DBInstanceIdentifier=writer)["DBInstances"][0]["DbiResourceId"]
        return {"cluster_id": target_id, "writer_instance": writer, "reader_instances": readers,
                "status": c["Status"], "engine_version": c["EngineVersion"], "dbi_resource_id": dbi,
                "role": "writer"}
    if kind == "rds_instance":
        d = _rds.describe_db_instances(DBInstanceIdentifier=target_id)["DBInstances"][0]
        live = {"instance_id": target_id, "writer_instance": target_id, "status": d["DBInstanceStatus"],
                "engine_version": d["EngineVersion"], "dbi_resource_id": d["DbiResourceId"], "role": "single"}
        # 읽기 복제본은 조사만 한다: role 이 writer/single 이 아니면 조치 단계가 막힌다 (mitigation.py)
        source = d.get("ReadReplicaSourceDBInstanceIdentifier") or d.get("ReadReplicaSourceDBClusterIdentifier")
        if source:
            live.update(role="replica", replica_of=str(source))
        replicas = [str(x) for x in d.get("ReadReplicaDBInstanceIdentifiers") or []]
        if replicas:
            live["reader_instances"] = replicas
        return live
    if kind == "replication_group":
        rg = _ec.describe_replication_groups(ReplicationGroupId=target_id)["ReplicationGroups"][0]
        primary = next((m["CacheClusterId"] for ng in rg["NodeGroups"] for m in ng["NodeGroupMembers"]
                        if m.get("CurrentRole") == "primary"), None)
        return {"replication_group_id": target_id, "primary_node": primary, "nodes": rg["MemberClusters"],
                "status": rg["Status"], "role": "replication_group"}
    if kind == "app_service":   # 애플리케이션 서비스: 빌드가 정한 고정 값만 쓴다 (AWS 조회 없음)
        import app_service  # noqa: PLC0415  (DB 대상 경로에서는 불러오지 않는다)
        return app_service.resolve(spec)
    raise IntakeError("UNSUPPORTED_TARGET", f"지원하지 않는 대상 종류: {kind}")


def _check_server_id(server_id: str, target_id: str) -> None:
    """server_id = account/region/identifier (FR-IN-04)."""
    parts = server_id.split("/")
    if len(parts) != 3 or parts != [ACCOUNT_ID, REGION, target_id]:
        raise IntakeError("TARGET_MISMATCH",
                          f"server_id '{server_id}' 가 실제 대상 '{ACCOUNT_ID}/{REGION}/{target_id}' 와 다릅니다")


def _execution_running(arn: str) -> bool:
    try:
        return _sfn.describe_execution(executionArn=arn)["status"] == "RUNNING"
    except ClientError:
        return False


def _acquire_or_merge(target_id: str, incident_id: str, execution_arn: str, signal: dict) -> str | None:
    """대상 잠금 획득. 이미 진행 중이면 기존 incident_id 반환 (병합)."""
    lock_key = {"pk": f"TARGET#{target_id}", "sk": "OPEN"}
    for _ in range(2):
        try:
            table().put_item(
                Item={**lock_key, "incident_id": incident_id, "execution_arn": execution_arn, "since": now_iso(),
                      "ttl": int(time.time()) + 6 * 3600},
                ConditionExpression="attribute_not_exists(pk)")
            return None
        except ClientError as e:
            if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
        current = table().get_item(Key=lock_key).get("Item") or {}
        if current and _execution_running(current.get("execution_arn", "")):
            journal_put(current["incident_id"], f"SIGNAL#{now_iso()}#{uuid.uuid4().hex[:6]}",
                        {**signal, "merged_from_execution": execution_arn})
            return current["incident_id"]
        # 잠금은 있지만 실행이 끝났다(비정상 종료로 해제 못 함) → 잠금을 지우고 다시 시도
        table().delete_item(Key=lock_key)
    raise IntakeError("LOCK_FAILED", "대상 잠금을 얻지 못했습니다")


_DIMENSIONS = ("DBClusterIdentifier", "DBInstanceIdentifier", "ReplicationGroupId", "CacheClusterId")


def _alarm_identifiers(alarm: dict) -> list[str]:
    """CloudWatch Alarm State Change detail → 지표 차원의 DB 식별자 목록."""
    ids = []
    for m in (alarm.get("configuration") or {}).get("metrics") or []:
        dims = ((m.get("metricStat") or {}).get("metric") or {}).get("dimensions") or {}
        ids += [str(dims[k]) for k in _DIMENSIONS if dims.get(k)]
    return ids


def _resolve_target_id(identifier: str, targets: dict) -> str:
    """인스턴스·노드 ID 를 관리 대상 ID(클러스터/복제 그룹)로 바꾼다. 못 찾으면 원래 값."""
    if identifier in targets:
        return identifier
    try:
        d = _rds.describe_db_instances(DBInstanceIdentifier=identifier)["DBInstances"][0]
        if d.get("DBClusterIdentifier") in targets:
            return d["DBClusterIdentifier"]
    except ClientError:
        pass
    try:
        c = _ec.describe_cache_clusters(CacheClusterId=identifier)["CacheClusters"][0]
        if c.get("ReplicationGroupId") in targets:
            return c["ReplicationGroupId"]
    except ClientError:
        pass
    return identifier


def _entry(event: dict, targets: dict) -> tuple[str, str, str]:
    """→ (target_id, symptom, source)"""
    if isinstance(event.get("alarm"), dict):
        alarm = event["alarm"]
        ids = _alarm_identifiers(alarm)
        target = next((t for t in (_resolve_target_id(i, targets) for i in ids) if t in targets), ids[0] if ids else "")
        state = alarm.get("state") or {}
        symptom = f"CloudWatch 알람 {alarm.get('alarmName', '')} ALARM: {str(state.get('reason', ''))[:400]}"
        return target, symptom, "cloudwatch_alarm"
    if event.get("db_identifier") and not event.get("target_id"):
        symptom = event.get("symptom") or f"T1 규칙 진단 요청 (mode={event.get('mode', '')}, interval={event.get('collection_interval', '')})"
        return _resolve_target_id(str(event["db_identifier"]).strip(), targets), symptom, event.get("source") or "t1"
    return (event.get("target_id") or "").strip(), event.get("symptom") or "", event.get("source", "manual")


def wizard_label(identifier: str) -> str:
    """설치 마법사가 식별자에서 만드는 수집기 이름 = db_instance 라벨 (installer/console/lib/inventory.py suggest_name 과 같은 규칙).

    소문자·숫자·하이픈만 남기고, 40자를 넘으면 단어 경계에서 자른다. 운영자가 마법사에서 이름을 직접 바꿨다면 맞지 않는다.
    """
    if not identifier:
        return ""
    s = re.sub(r"[^a-z0-9-]+", "-", identifier.lower()).strip("-")
    if len(s) > 40:
        s = s[:41].rsplit("-", 1)[0]
    return s.rstrip("-") or "db"


def metric_scope(spec: dict, live: dict) -> tuple[str, str]:
    """Choose the actual exporter topology; a role change does not rename an instance."""
    mode = os.environ.get("AMP_LABEL_MODE", "cluster_endpoint")
    per_instance = mode == "per_instance"
    if spec.get("registry") and spec.get("metric_label"):
        # 실행 중에 읽는 대상 목록의 대상: 수집기가 붙이는 db_instance 값(모니터링에 등록한 이름)을 목록이 그대로 준다.
        #   라벨 방식(AMP_LABEL_MODE)으로 추측하지 않는다.
        label = spec["metric_label"]
        if spec.get("kind") != "replication_group":
            return label, f"db_instance={json.dumps(label)}"
        names = [re.escape(name) for name in [label, *(live.get("nodes") or [])] if name]
        return "", (f"job={json.dumps(os.environ.get('REDIS_JOB', 'redis'))},"
                    f"db_instance=~{json.dumps('|'.join(names))}")
    if mode == "target_id" and spec.get("kind") in ("aurora_cluster", "rds_instance"):
        # 설치 마법사의 수집기는 등록한 식별자(Aurora 는 클러스터 식별자)에서 만든 이름을 db_instance 라벨로 붙인다
        label = wizard_label(live.get("cluster_id") or live.get("instance_id") or "")
    else:
        label = (live.get("writer_instance", "") if per_instance and spec.get("kind") == "aurora_cluster"
                 else spec.get("amp_label", ""))
    if label:
        return label, f"db_instance={json.dumps(label)}"
    selector = f"job={json.dumps(os.environ.get('REDIS_JOB', 'redis'))}"
    if mode == "target_id" and spec.get("kind") == "replication_group":
        # 마법사로 등록한 Valkey 는 db_instance = 등록 이름, 자동 발견으로 올린 것은 노드 ID 다 — 둘 다 받는다.
        #   job 만으로 고르면 같은 EKS 가 수집하는 다른 복제 그룹의 값이 섞인다.
        names = [wizard_label(live.get("replication_group_id", "")), *(live.get("nodes") or [])]
        names = [re.escape(name) for name in names if name]
        if names:
            selector += f",db_instance=~{json.dumps('|'.join(names))}"
        return label, selector
    if per_instance and live.get("nodes"):
        selector += f",db_instance=~{json.dumps('|'.join(re.escape(node) for node in live['nodes']))}"
    return label, selector


def handler(event: dict) -> dict:
    started = time.time()
    targets = load_targets()
    target_id, symptom_in, source = _entry(event, targets)
    execution_arn = event["execution_arn"]
    incident_id = f"INC-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{uuid.uuid4().hex[:8]}"
    symptom = symptom_in[:_SYMPTOM_MAX]
    signal = {"source": source, "symptom": symptom,
              "requested_by": event.get("requested_by", ""), "received_at": now_iso()}
    if isinstance(event.get("alarm"), dict):
        signal["alarm_name"] = str(event["alarm"].get("alarmName", ""))[:255]
    if event.get("incident_time"):
        signal["incident_time"] = str(event["incident_time"])[:40]

    try:
        if not re.fullmatch(r"[A-Za-z0-9-]{1,63}", target_id) or target_id not in targets:
            raise IntakeError("UNKNOWN_TARGET", f"관리 대상이 아닙니다: '{target_id}'. 허용: {sorted(targets)}")
        if event.get("server_id"):
            _check_server_id(event["server_id"], target_id)
        spec = targets[target_id]
        live = _resolve(target_id, spec)
    except (IntakeError, ClientError) as e:
        code = getattr(e, "code", "TARGET_LOOKUP_FAILED")
        return {"outcome": "REJECTED", "error_code": code, "message": str(e)[:500]}

    merged_into = _acquire_or_merge(target_id, incident_id, execution_arn, signal)
    if merged_into:
        return {"outcome": "MERGED", "incident_id": merged_into}

    engine = spec["engine"]
    amp_label, selector = metric_scope(spec, live)
    target = {"target_id": target_id, "engine": engine, "server_id": f"{ACCOUNT_ID}/{REGION}/{target_id}",
              "amp_instance_label": amp_label,
              "grade": spec.get("grade", "gold"), "grade_basis": spec.get("grade_basis", ""), **live}
    window = build_window(event)
    if spec["kind"] == "app_service":   # 조사 구간을 anchor - 10분부터로 (app_service.app_window)
        import app_service  # noqa: PLC0415
        window = app_service.app_window(window)
    meta = {"incident_id": incident_id, "status": "INVESTIGATING", "target": target,
            "signal": signal, "execution_arn": execution_arn, "started_at": now_iso(), "window": window,
            # 조사 결과를 쓰는 언어: 요청의 language (콘솔은 화면 언어를 보낸다), 없으면 배포 기본값
            "language": output_language(event.get("language"))}
    # 랩 주입 정보는 채점용 메타데이터로만 남긴다. 아래 반환값(→ Investigator 입력)에는 넣지 않는다 (FR-CON-16)
    if isinstance(event.get("lab"), dict):
        meta["lab"] = {k: str(v)[:64] for k, v in event["lab"].items()
                       if k in ("scenario", "case", "started_at", "expires_at")}
    journal_put(incident_id, "META", meta)
    journal_put(incident_id, f"SIGNAL#{now_iso()}#first", signal)

    # Health Check 치환 값
    ctx = {"engine": engine, "grade": target["grade"], "C": target_id, "W": live.get("writer_instance", ""),
           "DBI": live.get("dbi_resource_id", ""), "C_PREFIX": target_id.removesuffix("-cluster"),
           "L": selector,
           "CACHE": "|".join(live.get("nodes", [])) or "none", "window": window}
    if spec["kind"] == "app_service":   # ApplicationSignals 차원 {SVC}, {ENV} (checks.APPLICATION)
        import app_service  # noqa: PLC0415
        ctx.update(app_service.check_ctx(target))
    ctx.update(kind=spec["kind"], role=live.get("role", ""))      # 점검 목록을 대상의 종류에 맞춘다 (checks.for_target)
    checks = [{"incident_id": incident_id, "check_id": c["id"], "ctx": ctx}
              for c in for_target(engine, spec["kind"], live.get("role"))]
    step_log(incident_id, "intake", started, checks=len(checks), anchor_source=window["anchor_source"])
    return {"outcome": "STARTED", "incident_id": incident_id, "target": target, "symptom": symptom,
            "window": window, "checks": checks, "language": meta["language"]}
