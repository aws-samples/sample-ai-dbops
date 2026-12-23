"""Oracle 확장 수집분을 **관측 보고 + 조건부 권고** 로 바꾸는 순수 모듈 (읽기 전용·무부작용).

설계 전제(2026-10-25 리드 의미검토 반영):
  - 이 모듈의 신호는 **단일 원인을 확정하지 못한다**. 모든 반환은 cause_confirmed=False 이며
    verdict(원인 확정)를 내지 않는다. 관측치(observation)와 비배타 후보(candidate_causes),
    조건부 권고(conditional_recommendation), 추가 확인(additional_checks)만 제공한다.
  - 필요 필드가 없으면 0 으로 치환하지 않고 판단을 거부한다(INSUFFICIENT_EVIDENCE).
    구성요소 부재는 "값 0" 이 아니라 missing_fields 다.
  - 음수/비수치 델타(카운터 리셋·인스턴스 재시작)는 무시하지 않고 거부 사유로 올린다.
  - 임계값은 전부 **운영 heuristic** 이며 Oracle 공식 기준이 아니다(THRESHOLDS 참조).
  - DB 접속·네트워크·AWS SDK 를 쓰지 않는다. 실행 권한을 부여하지 않는다
    (모든 반환은 execution_supported=False, mutation_performed=False).

소비 경로(모두 실제 호출부가 있다. helper 정의만으로는 배선으로 계상하지 않는다):
  - tools/oracle_readonly_evidence.py#_load_decisions  ← get_oracle_session_evidence
      time_model_decision / io_function_decision / cpu_attribution_decision /
      resource_limit_decision 을 **같은 접속·같은 스냅샷** 에서 호출한다.
  - tools/oracle_readonly_evidence.py#_archiver_decision ← get_oracle_storage_evidence
      archiver_block_decision 을 FRA 섹션과 목적지 섹션으로 호출한다.
  - 누적 카운터(V$SYS_TIME_MODEL/V$OSSTAT/V$IOSTAT_FUNCTION)는 기동 후 누적이므로 단일
    스냅샷이 '기동~현재' 구간 델타다. 관측창·인스턴스 동등성은 v$instance 키로 검증한다.
  - 주기 수집(custom-metrics/oracle/optional-expansion-20261025.yaml)은 기본 OFF 이며,
    기본 OFF 라는 사실을 배선 완료로 해석하지 않는다(명시 활성화 시에만 수집된다).
"""

from __future__ import annotations

INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
OK = "ok"

# ── 실제 조회 대상(읽기 전용, 상한 고정). 수집기 YAML 과 동일 의미를 쓴다. ──
TIME_MODEL_STATS = (
    "DB time", "DB CPU", "sql execute elapsed time", "parse time elapsed",
    "hard parse elapsed time", "PL/SQL execution elapsed time",
    "connection management call elapsed time", "failed parse elapsed time",
)
TIME_MODEL_SQL = (
    "SELECT stat_name, value FROM V$SYS_TIME_MODEL "
    "WHERE stat_name IN ('DB time','DB CPU','sql execute elapsed time',"
    "'parse time elapsed','hard parse elapsed time',"
    "'PL/SQL execution elapsed time',"
    "'connection management call elapsed time','failed parse elapsed time')"
)
IOSTAT_FUNCTION_SQL = (
    "SELECT function_name, small_read_reqs, large_read_reqs, small_write_reqs, "
    "large_write_reqs, wait_time FROM V$IOSTAT_FUNCTION"
)
RESOURCE_LIMIT_SQL = (
    "SELECT resource_name, current_utilization, max_utilization, "
    "CASE WHEN TRIM(limit_value)='UNLIMITED' THEN -1 "
    "ELSE TO_NUMBER(TRIM(limit_value)) END AS limit_num "
    "FROM V$RESOURCE_LIMIT WHERE resource_name IN "
    "('processes','sessions','transactions','enqueue_locks','enqueue_resources','dml_locks')"
)
# 수집기 YAML(comp_archive_dest_status)과 동일 파생: 오류 '전문' 은 반환하지 않고
# is_error(0/1) + ORA 코드만 노출한다(메시지에 경로/호스트가 섞여 들어오는 것을 막는다).
ARCHIVE_DEST_SQL = (
    "SELECT dest_name, NVL(target,'UNKNOWN') AS target, "
    "NVL(status,'UNKNOWN') AS dest_status, "
    "CASE WHEN NVL(error,'NONE')='NONE' THEN 0 ELSE 1 END AS is_error, "
    "NVL(REGEXP_SUBSTR(error,'ORA-[0-9]+'),'NONE') AS err_code, "
    "NVL(log_sequence,-1) AS log_seq FROM V$ARCHIVE_DEST_STATUS "
    "WHERE NVL(status,'UNKNOWN') <> 'INACTIVE'"
)
RECOVERY_FILE_DEST_SQL = (
    "SELECT name, space_limit, space_used, space_reclaimable, number_of_files "
    "FROM V$RECOVERY_FILE_DEST"
)
OSSTAT_SQL = (
    "SELECT stat_name, value FROM V$OSSTAT WHERE stat_name IN "
    "('NUM_CPUS','BUSY_TIME','IDLE_TIME','IOWAIT_TIME','LOAD',"
    "'PHYSICAL_MEMORY_BYTES','FREE_MEMORY_BYTES','VM_IN_BYTES','VM_OUT_BYTES')"
)

READ_ONLY_STATEMENTS = (
    TIME_MODEL_SQL, IOSTAT_FUNCTION_SQL, RESOURCE_LIMIT_SQL,
    ARCHIVE_DEST_SQL, RECOVERY_FILE_DEST_SQL, OSSTAT_SQL,
)

# ── 임계값: 전부 운영 heuristic. "이 값을 넘으면 원인" 이 아니라 "이 값을 넘으면
#    관측 플래그를 세우고 추가 확인을 권고한다" 는 뜻이다. ──
HARD_PARSE_SHARE = 0.25
PLSQL_SHARE = 0.30
CONNECT_MGMT_SHARE = 0.15
SQL_EXEC_SHARE = 0.50
IO_CONCENTRATION_SHARE = 0.40
LIMIT_NEAR_CAPACITY_SHARE = 0.95
FRA_PRESSURE_SHARE = 0.95
DB_CPU_MAJOR_SHARE = 0.70
DB_CPU_MINOR_SHARE = 0.40
HOST_UTILIZATION_HIGH = 0.90
UNIT_SANITY_TOLERANCE = 1.05

THRESHOLD_NOTE = ("모든 임계값은 이 프로젝트의 운영 heuristic 이며 Oracle 공식 권고치가 아니다. "
                  "환경별로 타당성이 다르므로 임계 초과는 '관측 플래그'로만 쓰고 원인 확정에 쓰지 않는다.")
THRESHOLDS = {
    "HARD_PARSE_SHARE": (HARD_PARSE_SHARE, "DB time 대비 hard parse elapsed 비중 플래그"),
    "PLSQL_SHARE": (PLSQL_SHARE, "DB time 대비 PL/SQL execution elapsed 비중 플래그"),
    "CONNECT_MGMT_SHARE": (CONNECT_MGMT_SHARE, "DB time 대비 connection management 비중 플래그"),
    "SQL_EXEC_SHARE": (SQL_EXEC_SHARE, "DB time 대비 sql execute elapsed 비중 플래그"),
    "IO_CONCENTRATION_SHARE": (IO_CONCENTRATION_SHARE, "단일 IO function 집중도 플래그"),
    "LIMIT_NEAR_CAPACITY_SHARE": (LIMIT_NEAR_CAPACITY_SHARE,
                                  "V$RESOURCE_LIMIT 상한 근접 플래그(도달 아님)"),
    "FRA_PRESSURE_SHARE": (FRA_PRESSURE_SHARE, "회수가능 차감 후 FRA 사용률 압박 플래그"),
    "DB_CPU_MAJOR_SHARE": (DB_CPU_MAJOR_SHARE, "host busy 중 DB CPU 다수 기여 플래그"),
    "DB_CPU_MINOR_SHARE": (DB_CPU_MINOR_SHARE, "host busy 중 DB CPU 소수 기여 플래그"),
    "HOST_UTILIZATION_HIGH": (HOST_UTILIZATION_HIGH, "busy/(NUM_CPUS×구간초) 포화 근접 플래그"),
    "UNIT_SANITY_TOLERANCE": (UNIT_SANITY_TOLERANCE, "단위/구간 정합 위반 탐지 허용 오차"),
}

TIME_MODEL_OVERLAP_NOTE = (
    "V$SYS_TIME_MODEL 구성요소는 배타 분할이 아니다. hard parse elapsed ⊂ parse time elapsed ⊂ "
    "DB time 이고, PL/SQL execution elapsed 안의 재귀 SQL 은 sql execute elapsed 로도 계상된다. "
    "따라서 비중 합이 1 을 넘을 수 있고, 한 구성요소가 높아도 다른 원인을 배제하지 못한다.")
NEGATIVE_DELTA_NOTE = (
    "음수/비수치 델타는 0 으로 치환하지 않는다. 카운터 리셋·인스턴스 재시작·관측창 불일치 "
    "가능성이 있어 해당 관측 전체를 거부한다.")
NO_CAUSE_NOTE = "이 신호만으로는 원인을 확정하지 않는다(cause_confirmed=False)."

UNCONNECTED_HELPERS = ()
CONNECTED_HELPERS = ("time_model_decision", "io_function_decision",
                     "cpu_attribution_decision", "resource_limit_decision",
                     "archiver_block_decision")


def _base(status):
    return {"status": status, "cause_confirmed": False, "observation": {},
            "findings": [], "candidate_causes": [], "missing_fields": [],
            "thresholds_used": {}, "threshold_note": THRESHOLD_NOTE, "limits": [NO_CAUSE_NOTE],
            "execution_supported": False, "mutation_performed": False}


def _refuse(missing, limits=()):
    out = _base(INSUFFICIENT_EVIDENCE)
    out["missing_fields"] = sorted({str(m) for m in missing})
    out["limits"] = list(limits) + ["필요 필드가 없어 관측 보고와 권고를 모두 생략한다."]
    return out


def _finding(code, observed, limitation, recommendation, checks):
    return {"code": code, "observed": observed, "interpretation_limits": limitation,
            "conditional_recommendation": recommendation,
            "additional_checks": list(checks), "cause_confirmed": False}


def _num(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return float(value)


def _delta_map(rows, key_field, value_field):
    """행 목록을 {key: 비음수 델타} 로 접는다. 음수/비수치는 bad 로 올리고 삼키지 않는다."""
    out, bad = {}, []
    if not isinstance(rows, (list, tuple)):
        return out, ["rows"]
    for row in rows:
        if not isinstance(row, dict):
            bad.append("row_not_mapping")
            continue
        key = row.get(key_field)
        val = _num(row.get(value_field))
        if not isinstance(key, str) or not key.strip():
            bad.append(key_field)
            continue
        if val is None or val < 0:
            bad.append("%s:%s" % (key, value_field))
            continue
        out[key] = out.get(key, 0.0) + val
    return out, bad


def time_model_decision(delta_rows, interval_seconds=None):
    """V$SYS_TIME_MODEL 관측창 델타로 DB time 구성을 **보고한다**(원인 확정 아님)."""
    values, bad = _delta_map(delta_rows, "stat_name", "value")
    if bad:
        return _refuse(bad, [NEGATIVE_DELTA_NOTE])
    total = values.get("DB time")
    if total is None:
        return _refuse(["DB time"])
    if total <= 0:
        return _refuse(["DB time>0"], ["DB time 델타가 0 이면 구성비를 계산할 수 없다."])

    components = [s for s in TIME_MODEL_STATS if s != "DB time"]
    present = {name: values[name] for name in components if name in values}
    absent = [name for name in components if name not in values]
    shares = {name: value / total for name, value in present.items()}

    out = _base(OK)
    out["missing_fields"] = list(absent)          # 부재는 0 이 아니다
    out["observation"] = {
        "db_time_delta": total, "component_delta": present,
        "component_share_of_db_time": shares, "components_absent": absent,
        "share_sum": sum(shares.values()), "interval_seconds": interval_seconds,
        "unit": "V$SYS_TIME_MODEL value 는 마이크로초 누적이며 여기서는 구간 델타 비율만 쓴다."}
    out["thresholds_used"] = {"HARD_PARSE_SHARE": HARD_PARSE_SHARE, "PLSQL_SHARE": PLSQL_SHARE,
                              "CONNECT_MGMT_SHARE": CONNECT_MGMT_SHARE,
                              "SQL_EXEC_SHARE": SQL_EXEC_SHARE}
    out["limits"] = [NO_CAUSE_NOTE, TIME_MODEL_OVERLAP_NOTE]
    if absent:
        out["limits"].append(
            "구성요소 %s 가 수집되지 않아 해당 점검은 건너뛴다(0 으로 간주하지 않는다)." %
            ", ".join(absent))

    checks = [
        ("hard parse elapsed time", HARD_PARSE_SHARE, "hard_parse_share_high",
         "리터럴 SQL 변종·커서 미공유 가능",
         "parse time elapsed 중 hard parse 비율과 V$SQLAREA 변종 수를 함께 본 뒤 바인드 변수 전환을 검토한다. "
         "hard parse 는 parse 전체의 부분집합이므로 shared_pool 크기만으로 단정하지 않는다.",
         ["parse time elapsed 대비 hard parse 비율", "gapc_literal_sql_variants 상위 문장",
          "V$LIBRARYCACHE reload/invalidation"]),
        ("PL/SQL execution elapsed time", PLSQL_SHARE, "plsql_share_high",
         "PL/SQL 호출 경로 비중이 큼",
         "PL/SQL 호출 경로를 먼저 확인한다. 단 PL/SQL 안의 재귀 SQL 이 sql execute elapsed 로도 "
         "계상되므로 SQL 튜닝 가능성을 배제하지 않는다.",
         ["PL/SQL 내 상위 SQL(Top SQL/PI sql_id)", "V$SQL 의 PL/SQL 호출 비중"]),
        ("connection management call elapsed time", CONNECT_MGMT_SHARE,
         "connection_management_share_high", "접속 생성·해제 비용 비중이 큼",
         "커넥션 풀 재사용률을 확인한 뒤 풀 설정을 검토한다. 세션 상한 증설은 접속 폭주를 "
         "해소하지 않을 수 있다.",
         ["접속/초 추이", "V$RESOURCE_LIMIT processes/sessions 사용률", "리스너 로그"]),
        ("sql execute elapsed time", SQL_EXEC_SHARE, "sql_execute_share_high",
         "SQL 실행 시간 비중이 큼",
         "상위 부하 SQL 을 PI/Top SQL 로 특정한 뒤 실행계획·인덱스를 검토한다.",
         ["Top SQL(sql_id) 와 대기 이벤트 분해", "V$IOSTAT_FUNCTION 집중도"]),
    ]
    for name, threshold, code, observed_text, recommendation, extra in checks:
        if name in absent:
            continue
        share = shares.get(name, 0.0)
        if share >= threshold:
            out["findings"].append(_finding(
                code, "%s 비중 %.3f (플래그 %.2f 이상)" % (name, share, threshold),
                "%s. 구성요소가 중첩되어 배타적 원인이 아니다." % observed_text,
                recommendation, extra))
            out["candidate_causes"].append(code)
    if not out["findings"]:
        out["findings"].append(_finding(
            "no_component_above_flag_threshold",
            "플래그 임계를 넘는 구성요소가 없다",
            "지배 구성요소 부재는 '문제 없음' 이 아니라 '이 신호로 좁혀지지 않음' 이다.",
            "대기 이벤트(OR-023)·Top SQL(OR-010) 경로로 분기해 추가 확인한다.",
            ["wait event 상위", "Top SQL 상위"]))
    return out


def io_function_decision(delta_rows):
    """V$IOSTAT_FUNCTION 델타로 요청 집중도와 대기시간 집중도를 **보고한다**."""
    if not isinstance(delta_rows, (list, tuple)) or not delta_rows:
        return _refuse(["rows"])
    req_fields = ("small_read_reqs", "large_read_reqs", "small_write_reqs", "large_write_reqs")
    requests, waits, missing, wait_missing = {}, {}, [], []
    for row in delta_rows:
        if not isinstance(row, dict):
            missing.append("row_not_mapping")
            continue
        name = row.get("function_name")
        if not isinstance(name, str) or not name.strip():
            missing.append("function_name")
            continue
        acc = 0.0
        for field in req_fields:
            val = _num(row.get(field)) if field in row else None
            if val is None or val < 0:
                missing.append("%s:%s" % (name, field))
                continue
            acc += val
        requests[name] = requests.get(name, 0.0) + acc
        wait = _num(row.get("wait_time")) if "wait_time" in row else None
        if wait is None or wait < 0:
            wait_missing.append("%s:wait_time" % name)
        else:
            waits[name] = waits.get(name, 0.0) + wait
    if missing:
        return _refuse(missing, [NEGATIVE_DELTA_NOTE])
    grand = sum(requests.values())
    if grand <= 0:
        return _refuse(["io_requests>0"])

    top_req = max(requests, key=lambda k: requests[k])
    req_share = requests[top_req] / grand
    out = _base(OK)
    out["missing_fields"] = sorted(set(wait_missing))
    out["thresholds_used"] = {"IO_CONCENTRATION_SHARE": IO_CONCENTRATION_SHARE}
    out["observation"] = {"requests_by_function": requests, "top_request_function": top_req,
                          "top_request_share": req_share,
                          "wait_time_by_function": waits or None,
                          "unit": "small/large read·write reqs 는 건수, wait_time 은 센티초 누적 델타다."}
    out["limits"] = [
        NO_CAUSE_NOTE,
        "요청 건수 비중은 지연 병목을 뜻하지 않는다. 소/대 IO 크기와 동기/비동기 성격이 달라 "
        "건수가 많은 기능이 대기시간을 지배한다고 단정할 수 없다.",
        "LGWR/DBWR 집중은 커밋 패턴·체크포인트·스토리지 지연이 함께 작용하므로 다른 조치가 "
        "무관하다고 말할 수 없다."]

    wait_grand = sum(waits.values()) if waits else 0.0
    top_wait = max(waits, key=lambda k: waits[k]) if wait_grand > 0 else None
    wait_share = (waits[top_wait] / wait_grand) if top_wait else None
    if top_wait is not None:
        out["observation"]["top_wait_function"] = top_wait
        out["observation"]["top_wait_share"] = wait_share
    else:
        out["limits"].append("wait_time 이 없어 대기시간 기준 평가를 건너뛴다(0 으로 간주하지 않는다).")

    hints = {
        "LGWR": ("redo 기록 경로(로그 파일/로그 디바이스)",
                 "커밋 빈도·log file sync 대기·로그 멤버 배치를 함께 확인한 뒤 조치를 고른다.",
                 ["log file sync / log file parallel write 대기", "redo 생성량(OR-029)"]),
        "DBWR": ("데이터파일 쓰기·체크포인트 경로",
                 "체크포인트 주기·버퍼캐시 크기·스토리지 쓰기 지연을 함께 확인한다.",
                 ["db file parallel write 대기", "buffer cache 적중률(OR-033)"]),
        "Buffer Cache Reads": ("물리 읽기를 유발하는 SQL",
                               "상위 물리읽기 SQL 의 계획·인덱스를 확인한다.",
                               ["db file sequential/scattered read 대기", "Top SQL 물리읽기"]),
        "Direct Reads": ("전체 스캔·직접 경로 읽기",
                         "스캔 SQL 의 계획과 파티션 프루닝을 확인한다.",
                         ["direct path read 대기", "PGA/temp 사용"]),
        "Archive Manager": ("아카이브 목적지 IO",
                            "FRA 여유와 목적지 상태(OR-EXT-004/005)를 함께 확인한다.",
                            ["V$ARCHIVE_DEST_STATUS", "V$RECOVERY_FILE_DEST"]),
        "Recovery": ("복구/백업 작업 IO", "백업·미디어복구 일정 중복을 확인한다.",
                     ["RMAN 작업 창", "백업 동시성"]),
    }
    if req_share >= IO_CONCENTRATION_SHARE:
        target, recommendation, extra = hints.get(
            top_req, ("해당 DB 기능 경로 (%s)" % top_req, "기능별 IO 경로를 점검한다.", []))
        if top_wait == top_req and wait_share is not None and wait_share >= IO_CONCENTRATION_SHARE:
            code = "io_requests_and_wait_concentrated"
            observed = ("요청 비중 %.3f, 대기시간 비중 %.3f 가 모두 %s 에 집중" %
                        (req_share, wait_share, top_req))
        else:
            code = "io_requests_concentrated_only"
            observed = ("요청 비중 %.3f 가 %s 에 집중(대기시간 집중은 %s)" %
                        (req_share, top_req,
                         "미수집" if top_wait is None else "%s" % top_wait))
        out["findings"].append(_finding(code, observed, "관측 대상: %s" % target,
                                        recommendation, extra))
        out["candidate_causes"].append(code)
    else:
        out["findings"].append(_finding(
            "no_dominant_io_function", "단일 기능 집중도 %.3f 미달" % req_share,
            "IO 주체가 분산되어 이 신호로 좁혀지지 않는다.",
            "대기 이벤트와 스토리지 지표(OR-073)로 분기해 추가 확인한다.",
            ["IO 관련 대기 이벤트", "EBS/스토리지 지연"]))
    return out


def resource_limit_decision(rows, resource_name, observed_error_code=None):
    """V$RESOURCE_LIMIT 현재/최고/상한을 **보고한다**. 95% 를 '도달' 로 말하지 않는다."""
    if not isinstance(resource_name, str) or not resource_name.strip():
        return _refuse(["resource_name"])
    if not isinstance(rows, (list, tuple)):
        return _refuse(["rows"])
    found = None
    for row in rows:
        if isinstance(row, dict) and row.get("resource_name") == resource_name:
            found = row
            break
    if found is None:
        return _refuse(["resource_name:%s" % resource_name])
    current = _num(found.get("current_utilization"))
    limit = _num(found.get("limit_num"))
    hwm = _num(found.get("max_utilization"))
    missing = [k for k, v in (("current_utilization", current), ("limit_num", limit))
               if v is None]
    if missing:
        return _refuse(missing)

    out = _base(OK)
    out["thresholds_used"] = {"LIMIT_NEAR_CAPACITY_SHARE": LIMIT_NEAR_CAPACITY_SHARE}
    out["observation"] = {"resource_name": resource_name, "current_utilization": current,
                          "limit_num": limit, "max_utilization": hwm,
                          "unit": "건수. limit_num=-1 은 UNLIMITED 이며 0 과 다르다."}
    if hwm is None:
        out["missing_fields"].append("max_utilization")
        out["limits"].append("max_utilization(기동 후 최고치)이 없어 과거 상한 도달 여부를 알 수 없다.")

    if limit < 0:
        out["findings"].append(_finding(
            "limit_unlimited", "%s 는 UNLIMITED" % resource_name,
            "상한 도달이 원인일 수 없다. 다만 OS/리스너/메모리 제약은 별도로 존재한다.",
            "접속 실패가 있었다면 리스너·네트워크·OS 프로세스 한계로 분기해 확인한다.",
            ["리스너 로그", "OS nproc/ulimit", "ORA-00020 발생 여부"]))
        out["candidate_causes"].append("limit_unlimited")
        return out
    if limit == 0:
        return _refuse(["limit_num>0"])

    share = current / limit
    out["observation"]["current_share_of_limit"] = share
    out["observation"]["headroom"] = limit - current
    if hwm is not None:
        out["observation"]["max_share_of_limit"] = hwm / limit

    if hwm is not None and hwm >= limit:
        out["findings"].append(_finding(
            "limit_reached_since_startup",
            "max_utilization %d = limit %d (기동 후 어느 시점에 상한 도달)" % (int(hwm), int(limit)),
            "기동 후 누적 최고치이며 '지금' 도달을 뜻하지 않는다. 시점은 복원되지 않는다.",
            "해당 자원 상한 상향 또는 접속 수 축소를 운영자 승인 아래 검토한다. 변경 전 접속 "
            "폭주 원인(풀 설정·배치 동시성)을 함께 확인한다.",
            ["ORA-00020/ORA-00018 발생 로그", "접속/초 추이", "커넥션 풀 설정"]))
        out["candidate_causes"].append("limit_reached_since_startup")
    if share >= LIMIT_NEAR_CAPACITY_SHARE:
        out["findings"].append(_finding(
            "limit_near_capacity",
            "현재 사용률 %.3f (플래그 %.2f 이상), 여유 %d" %
            (share, LIMIT_NEAR_CAPACITY_SHARE, int(limit - current)),
            "상한 '근접' 이며 도달이 아니다. 여유가 남아 있어 접속 실패 원인으로 확정할 수 없다.",
            "상한 도달을 확정하려면 ORA-00020/ORA-00018 발생 기록 또는 max_utilization=limit "
            "관측이 함께 필요하다. 그 전에는 모니터링 강화와 폭주 원인 확인을 권고한다.",
            ["알럿 로그 ORA-00020/00018", "max_utilization 추이", "접속 생성 패턴"]))
        out["candidate_causes"].append("limit_near_capacity")
    if isinstance(observed_error_code, str) and observed_error_code.strip():
        code = observed_error_code.strip().upper()
        out["observation"]["observed_error_code"] = code
        if code in ("ORA-00020", "ORA-00018") and share >= LIMIT_NEAR_CAPACITY_SHARE:
            out["findings"].append(_finding(
                "consistent_with_reported_error",
                "보고된 %s 와 사용률 %.3f 가 정합" % (code, share),
                "정합은 인과가 아니다. 같은 오류는 OS 프로세스 한계에서도 발생한다.",
                "상한 상향·접속 축소를 운영자 승인 아래 검토하고, 적용 후 재발 여부로 검증한다.",
                ["OS 프로세스 한계", "오류 발생 시각과 사용률 시각 일치"]))
            out["candidate_causes"].append("consistent_with_reported_error")
    if not out["findings"]:
        out["findings"].append(_finding(
            "limit_headroom_sufficient", "사용률 %.3f, 여유 %d" % (share, int(limit - current)),
            "상한 여유가 있어 이 신호로는 접속/락 실패를 설명하지 못한다.",
            "다른 경로(리스너·네트워크·OS 한계·DB 가동 상태)로 분기해 확인한다.",
            ["리스너 로그", "OS 한계", "V$INSTANCE status"]))
    return out


def archiver_block_decision(dest_rows, fra_row):
    """FRA 압박과 목적지 비정상을 **분리해 보고한다**. 사용률만으로 아카이빙 중단을 확정하지 않는다."""
    if not isinstance(dest_rows, (list, tuple)) or not isinstance(fra_row, dict):
        return _refuse(["dest_rows", "fra_row"])
    limit = _num(fra_row.get("space_limit"))
    used = _num(fra_row.get("space_used"))
    reclaimable = _num(fra_row.get("space_reclaimable"))
    missing = [k for k, v in (("space_limit", limit), ("space_used", used),
                              ("space_reclaimable", reclaimable)) if v is None]
    bad_dest = []
    for row in dest_rows:
        if not isinstance(row, dict):
            missing.append("dest_row_not_mapping")
            continue
        status = row.get("dest_status")
        is_error = _num(row.get("is_error"))
        if not isinstance(status, str) or is_error is None:
            missing.append("dest.dest_status/is_error")
            continue
        if status != "VALID" or is_error >= 1:
            bad_dest.append({"dest_name": row.get("dest_name"), "dest_status": status,
                             "is_error": int(is_error), "err_code": row.get("err_code")})
    if missing:
        return _refuse(missing)
    if limit <= 0:
        return _refuse(["space_limit>0"],
                       ["space_limit=0 은 FRA 미구성일 수 있어 사용률을 계산하지 않는다."])

    used_share = used / limit
    effective_used = max(0.0, used - reclaimable)
    effective_share = effective_used / limit
    out = _base(OK)
    out["thresholds_used"] = {"FRA_PRESSURE_SHARE": FRA_PRESSURE_SHARE}
    out["observation"] = {"space_limit": limit, "space_used": used,
                          "space_reclaimable": reclaimable,
                          "used_share": used_share, "effective_used": effective_used,
                          "effective_share": effective_share,
                          "invalid_destinations": bad_dest,
                          "unit": "바이트. effective 는 회수가능 공간을 차감한 값이다."}
    out["limits"] = [
        NO_CAUSE_NOTE,
        "FRA 사용률이 높다는 사실만으로 아카이빙 중단을 확정하지 않는다. 중단 확정에는 "
        "ORA-19809/ORA-00257 관측 또는 목적지 상태 비정상이 함께 필요하다.",
        "회수가능 공간은 RMAN 보존정책·백업 완료 여부에 따라 즉시 회수되지 않을 수 있다."]

    if effective_share >= FRA_PRESSURE_SHARE:
        out["findings"].append(_finding(
            "fra_effective_space_pressure",
            "회수가능 차감 후 사용률 %.3f (플래그 %.2f 이상), 회수가능 %d바이트" %
            (effective_share, FRA_PRESSURE_SHARE, int(reclaimable)),
            "압박 관측이며 아카이빙 중단 확정이 아니다.",
            "RMAN 으로 회수가능 백업/아카이브를 정리하거나 space_limit 상향을 운영자 승인 아래 "
            "검토한다. 적용 전 보존정책 위반 여부를 확인한다.",
            ["알럿 로그 ORA-19809/ORA-00257", "RMAN 보존정책", "아카이브 생성률(OR-052)"]))
        out["candidate_causes"].append("fra_effective_space_pressure")
    elif used_share >= FRA_PRESSURE_SHARE:
        out["findings"].append(_finding(
            "fra_high_but_reclaimable",
            "원시 사용률 %.3f 는 높지만 회수가능 차감 후 %.3f" % (used_share, effective_share),
            "회수가능 공간이 있어 공간 부족으로 보기 어렵다. 원시 사용률만 보면 오탐이다.",
            "즉시 조치보다 회수 동작(백업 완료·보존정책)이 정상인지 확인한다.",
            ["RMAN 백업 성공 여부", "회수가능 공간 추이"]))
        out["candidate_causes"].append("fra_high_but_reclaimable")
    if bad_dest:
        out["findings"].append(_finding(
            "archive_destination_not_valid",
            "비정상 목적지 %s" % ", ".join(
                "%s(status=%s,err=%s)" % (d.get("dest_name"), d.get("dest_status"),
                                          d.get("err_code")) for d in bad_dest),
            "목적지 비정상은 관측 사실이다. 다만 FRA 압박과 동시에 성립할 수 있어 배타적이지 않다.",
            "오류코드 기준으로 원격 인스턴스·네트워크·권한을 점검한다. FRA 정리는 이 목적지 "
            "오류를 해소하지 않을 수 있다.",
            ["알럿 로그의 해당 ORA 코드", "원격 목적지 도달성", "로그 전송 설정"]))
        out["candidate_causes"].append("archive_destination_not_valid")
    if not out["findings"]:
        out["findings"].append(_finding(
            "no_archiver_pressure_observed",
            "FRA 사용률 %.3f, 비정상 목적지 없음" % effective_share,
            "이 신호로는 아카이빙 문제가 관측되지 않는다(문제 없음 증명은 아니다).",
            "아카이빙 지연 의심이 계속되면 알럿 로그와 아카이브 생성률로 추가 확인한다.",
            ["알럿 로그", "아카이브 생성률(OR-052)"]))
    return out


def cpu_attribution_decision(osstat_busy_centiseconds, osstat_num_cpus, interval_seconds,
                             db_cpu_microseconds, osstat_instance_key=None,
                             time_model_instance_key=None, osstat_window_key=None,
                             time_model_window_key=None, load_average=None,
                             swap_in_bytes=None, swap_out_bytes=None):
    """호스트 busy 중 DB CPU 기여도를 **보고한다**. 단위·구간·인스턴스 동등성을 먼저 검증한다."""
    busy_cs = _num(osstat_busy_centiseconds)
    cpus = _num(osstat_num_cpus)
    interval = _num(interval_seconds)
    db_cpu_us = _num(db_cpu_microseconds)
    missing = [k for k, v in (("osstat_busy_centiseconds", busy_cs),
                              ("osstat_num_cpus", cpus), ("interval_seconds", interval),
                              ("db_cpu_microseconds", db_cpu_us)) if v is None]
    for key, value in (("osstat_instance_key", osstat_instance_key),
                       ("time_model_instance_key", time_model_instance_key),
                       ("osstat_window_key", osstat_window_key),
                       ("time_model_window_key", time_model_window_key)):
        if not isinstance(value, str) or not value.strip():
            missing.append(key)
    if missing:
        return _refuse(missing, [
            "인스턴스/관측창 식별자와 CPU 수·구간 길이가 없으면 두 출처의 값을 섞어 귀속하지 않는다."])
    if busy_cs < 0 or db_cpu_us < 0:
        return _refuse(["non_negative_counters"], [NEGATIVE_DELTA_NOTE])
    if cpus < 1 or interval <= 0:
        return _refuse(["osstat_num_cpus>=1", "interval_seconds>0"])
    if osstat_instance_key.strip() != time_model_instance_key.strip():
        return _refuse(["instance_identity_equivalence"], [
            "V$OSSTAT 과 V$SYS_TIME_MODEL 이 서로 다른 인스턴스 값이다. RAC 등에서 섞으면 귀속이 "
            "성립하지 않는다."])
    if osstat_window_key.strip() != time_model_window_key.strip():
        return _refuse(["observation_window_equivalence"], [
            "두 출처의 관측창이 다르다. 같은 구간 델타가 아니면 비중 계산이 성립하지 않는다."])

    busy_s = busy_cs / 100.0
    db_cpu_s = db_cpu_us / 1000000.0
    capacity_s = cpus * interval
    host_utilization = busy_s / capacity_s
    out = _base(OK)
    out["thresholds_used"] = {"DB_CPU_MAJOR_SHARE": DB_CPU_MAJOR_SHARE,
                              "DB_CPU_MINOR_SHARE": DB_CPU_MINOR_SHARE,
                              "HOST_UTILIZATION_HIGH": HOST_UTILIZATION_HIGH,
                              "UNIT_SANITY_TOLERANCE": UNIT_SANITY_TOLERANCE}
    out["observation"] = {
        "host_busy_seconds": busy_s, "db_cpu_seconds": db_cpu_s,
        "num_cpus": cpus, "interval_seconds": interval, "cpu_capacity_seconds": capacity_s,
        "host_utilization": host_utilization,
        "instance_key": osstat_instance_key.strip(), "window_key": osstat_window_key.strip(),
        "unit_conversion": "V$OSSTAT BUSY_TIME=센티초, V$SYS_TIME_MODEL DB CPU=마이크로초를 "
                           "각각 초로 환산해 비교한다."}
    if host_utilization > UNIT_SANITY_TOLERANCE:
        return _refuse(["unit_or_window_mismatch"], [
            "busy 시간이 CPU 용량(%0.1f초)을 초과했다(utilization %.3f). 단위 환산 또는 구간 "
            "길이가 틀렸을 가능성이 커서 귀속을 거부한다." % (capacity_s, host_utilization)])
    if busy_s <= 0:
        return _refuse(["host_busy_seconds>0"])

    db_share = db_cpu_s / busy_s
    out["observation"]["db_cpu_share_of_host_busy"] = db_share
    out["limits"] = [
        NO_CAUSE_NOTE,
        "db_cpu_share 는 기여도 관측이다. 나머지 busy 를 비-Oracle 프로세스로 귀속하려면 "
        "프로세스 단위 증거(get_oracle_os_process_list / Enhanced Monitoring)가 필요하다.",
        "V$SYS_TIME_MODEL DB CPU 는 전경 세션 중심이라 Oracle 백그라운드 프로세스 CPU 가 "
        "일부 빠질 수 있다. 차이를 곧바로 외부 프로세스로 돌리면 틀린다.",
        "host_utilization 은 구간 평균이다. 짧은 포화 구간은 평균에 묻힌다."]
    load = _num(load_average)
    if load is not None:
        out["observation"]["load_average"] = load
    else:
        out["missing_fields"].append("load_average")

    if host_utilization >= HOST_UTILIZATION_HIGH:
        out["findings"].append(_finding(
            "host_cpu_utilization_high",
            "host_utilization %.3f (플래그 %.2f 이상, CPU %d개×%.0f초 기준)" %
            (host_utilization, HOST_UTILIZATION_HIGH, int(cpus), interval),
            "구간 평균 포화 근접이다. 런큐(LOAD) 없이 '포화' 를 단정하지 않는다.",
            "LOAD/실행큐와 함께 확인한 뒤 사이징 또는 부하 분산을 검토한다.",
            ["V$OSSTAT LOAD", "CloudWatch CPUUtilization 동일 구간"]))
        out["candidate_causes"].append("host_cpu_utilization_high")
    if db_share >= DB_CPU_MAJOR_SHARE:
        out["findings"].append(_finding(
            "db_cpu_major_contributor",
            "DB CPU 가 host busy 의 %.3f (플래그 %.2f 이상)" % (db_share, DB_CPU_MAJOR_SHARE),
            "DB 내부 기여가 크다는 관측이다. 어떤 SQL/세션인지는 이 신호로 알 수 없다.",
            "Top SQL/PI 로 상위 CPU 소비 SQL 을 특정한 뒤 튜닝 또는 부하 분산을 검토한다. "
            "사이징 변경은 그 다음이다.",
            ["Top SQL CPU(OR-010)", "PI db.load.avg wait_event 분해"]))
        out["candidate_causes"].append("db_cpu_major_contributor")
    elif db_share <= DB_CPU_MINOR_SHARE:
        out["findings"].append(_finding(
            "db_cpu_minor_contributor",
            "DB CPU 가 host busy 의 %.3f (플래그 %.2f 이하)" % (db_share, DB_CPU_MINOR_SHARE),
            "DB 전경 세션 기여가 작다는 관측이다. 주체가 비-Oracle 이라는 확정이 아니다.",
            "프로세스 단위 증거로 주체를 확인한 뒤 호스트 상주 프로세스 정리/분리를 검토한다. "
            "DB 백그라운드 프로세스 가능성도 함께 배제해야 한다.",
            ["get_oracle_os_process_list(권한 필요)", "Enhanced Monitoring processList",
             "Oracle 백그라운드 프로세스 CPU"]))
        out["candidate_causes"].append("db_cpu_minor_contributor")
    else:
        out["findings"].append(_finding(
            "db_cpu_mixed_contribution",
            "DB CPU 기여 %.3f 가 중간 구간" % db_share,
            "단일 주체로 좁혀지지 않는다.",
            "프로세스 단위 증거와 Top SQL 을 모두 확인한 뒤 판단한다.",
            ["프로세스 목록", "Top SQL CPU"]))
    swap_in = _num(swap_in_bytes)
    swap_out = _num(swap_out_bytes)
    if swap_in is None or swap_out is None:
        out["missing_fields"].extend(
            [k for k, v in (("swap_in_bytes", swap_in), ("swap_out_bytes", swap_out))
             if v is None])
    else:
        out["observation"]["swap_bytes"] = {"in": swap_in, "out": swap_out}
        if swap_in > 0 or swap_out > 0:
            out["findings"].append(_finding(
                "swap_activity_observed", "swap in %d / out %d 바이트" % (int(swap_in), int(swap_out)),
                "스왑 발생은 메모리 압박 신호이며 CPU 귀속과 별개다.",
                "메모리 사용 주체를 확인한 뒤 SGA/PGA 또는 호스트 메모리를 검토한다.",
                ["V$OSSTAT FREE_MEMORY_BYTES", "호스트 메모리 사용 프로세스"]))
            out["candidate_causes"].append("swap_activity_observed")
    out["missing_fields"] = sorted(set(out["missing_fields"]))
    return out
