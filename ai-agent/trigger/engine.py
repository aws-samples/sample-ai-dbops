"""Policy/state machine. No AWS SDK or model call is made by this module."""
import hashlib
import json
import math
from datetime import datetime, timezone
from .rules import evaluate, is_deep_dive, is_excluded

# [FullScan3x F3] 정책 거부(skip_permanent) 후 재평가를 억제하는 '최소' 간격(초). 지표 cooldown 과 독립적인
#   양수 하한 — cooldown_seconds=0 같은 설정에서도 영구거부가 매 tick 재분석되는 핫루프를 막는다.
POLICY_MIN_REEVAL_SECONDS = 300

# [AI-FC-08] stat 당 중복 판정용 관측 원장(_obs)의 상한. 넘으면 _obs_truncated=True 로 표시하고
#   그 지표의 롤백 중복 판정을 '검증 불가(unverified)'로 간주한다(추정치를 정확값처럼 제시하지 않음).
_OBS_MAX = 10000


def valid(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def metric_revision(db_identifier, metric):
    """[FC-02] 지표의 '의미 revision'. 대상 정체성(db_identifier)과 지표 의미(query·comparison)가
    바뀌면 값이 달라지는 짧은 해시. history 저장 키에 이 revision 을 붙여, 단위·질의·대상이 바뀐
    뒤의 값이 이전 baseline 과 비교되지 않게 한다(거짓 급등·급감 방지). 임계값(rule)만 바뀌는
    경우는 과거 관측과 계속 비교해도 되므로 revision 에 포함하지 않는다."""
    norm_q = " ".join((metric.get("query") or "").split())
    sig = {"db": db_identifier or "", "query": norm_q,
           "comparison": metric.get("comparison", "previous_1m_average")}
    return hashlib.sha256(json.dumps(sig, sort_keys=True).encode()).hexdigest()[:12]


def history_key(revision, metric_id):
    """history 저장/조회 키. revision 이 바뀌면 자동으로 새 버킷이 되어 과거와 섞이지 않는다."""
    return f"{metric_id}@{revision}"


def report_has_actionable(report):
    """[FC-06] 리포트가 '통지해야 할 문제'를 담고 있는지 판정한다.

    교차검토가 수행된 경우 최종 결론(effective_findings)과 '검토 미완/불일치'(review_unsettled)만
    본다. 1차 모델 output 기반 findings 는 보지 않는다 — 교차검토가 '조치 불필요'로 합의하면
    1차의 권고는 통지 대상이 아니다. effective_findings 가 없는 (구버전/교차검토 미도입) 리포트는
    기존 규칙(findings 또는 cross_review 존재)으로 하위호환 판정한다.
    """
    if report is None:
        return False
    outcome = report.get("review_outcome")
    if "effective_findings" in report and outcome is not None:
        if outcome.get("unsettled"):
            return True
        return bool(report.get("effective_findings"))
    # 하위호환: effective_findings/review_outcome 이 없는 리포트
    return bool(report.get("findings")) or bool(report.get("cross_review"))


def merge(pending, frame, reasons, deep, replay_seconds=120):
    t = frame["timestamp"]
    if pending is None:
        pending = {"start": t, "end": t, "count": 0, "stats": {},
                   "reasons": {}, "deep": False, "raw_ref": frame["raw_ref"]}
    pending["start"] = min(pending["start"], t)
    pending["end"] = max(pending["end"], t)
    pending["count"] += 1
    pending["deep"] = pending["deep"] or deep
    pending["raw_ref"]["start"] = min(pending["raw_ref"]["start"], frame["raw_ref"]["start"])
    pending["raw_ref"]["end"] = max(pending["raw_ref"]["end"], t)
    pending["raw_ref"]["context_start"] = min(pending["raw_ref"].get("context_start", pending["raw_ref"]["start"]),
                                                 frame["raw_ref"].get("context_start", frame["raw_ref"]["start"]))
    for key, reason in reasons.items():
        prior = pending["reasons"].setdefault(key, {"first": t, "last": t, "count": 0, "types": []})
        prior["first"] = min(prior["first"], t)
        prior["last"] = max(prior["last"], t)
        prior["count"] += 1
        prior["types"] = sorted(set(prior["types"] + reason))
    signals = {"rule:" + k: {"value": v, "timestamp": frame.get("observed_at", {}).get(k, t)}
               for k, v in frame["values"].items()}
    signals.update(frame.get("context", {}))
    for key, signal in signals.items():
        value = signal["value"]
        if not isinstance(value, (int, float)) or not math.isfinite(value):
            continue
        observed = signal["timestamp"]
        if observed is None:
            continue
        if key not in pending["stats"] and len(pending["stats"]) >= 10000:
            raise ValueError("Merged context exceeds 10000 signals; interval retained; narrow selectors or reconcile cardinality")
        item = pending["stats"].get(key)
        if item is None:
            pending["stats"][key] = {"first": value, "last": value, "min": value, "max": value,
                "sum": value, "count": 1, "first_at": observed, "last_at": observed, "_recent": {str(observed): value},
                # [AI-FC-08] _obs: 롤백 병합의 중복 판정 전용 관측 원장(observed_at -> value). _recent 는
                #   replay_seconds 로 잘리는 캐시라 롤백 전 만료되면 중복 차감이 누락된다. _obs 는 자르지
                #   않고 보존하되, 상한(_OBS_MAX)을 넘으면 _obs_truncated=True 로 표시하고 더는 키를 늘리지
                #   않는다(그 지표의 중복 판정은 '검증 불가'로 간주 — 추정치를 정확값처럼 제시하지 않음).
                "_obs": {str(observed): value}, "_obs_truncated": False}
        elif observed >= item["last_at"] - replay_seconds:
            recent = item.setdefault("_recent", {})
            if str(observed) in recent:
                continue
            recent[str(observed)] = value
            item.update(min=min(item["min"], value), max=max(item["max"], value),
                        sum=item["sum"] + value, count=item["count"] + 1)
            if observed > item["last_at"]:
                item.update(last=value, last_at=observed)
            if observed < item["first_at"]:
                item.update(first=value, first_at=observed)
            item["_recent"] = {k: v for k, v in recent.items() if float(k) >= item["last_at"] - replay_seconds}
            # [AI-FC-08] _obs 는 자르지 않고 유지(중복 판정 원장). 상한 초과 시 truncated 표시.
            obs = item.setdefault("_obs", {})
            if str(observed) not in obs:
                if len(obs) >= _OBS_MAX:
                    item["_obs_truncated"] = True
                else:
                    obs[str(observed)] = value
    return pending


class Engine:
    def __init__(self, store, targets, exclusions, deep_dive, replay_seconds=120, late_data_notice_seconds=1800):
        self.store, self.targets = store, {t["server_id"]: t for t in targets}
        self.exclusions, self.deep_dive = exclusions, deep_dive
        self.replay_seconds = replay_seconds
        # [S-08] late_data 알림 최소 간격(기본 1800초). 직접 생성에서도 config 와 같은 300~86400 정수만 허용한다.
        if (isinstance(late_data_notice_seconds, bool) or not isinstance(late_data_notice_seconds, int)
                or not 300 <= late_data_notice_seconds <= 86400):
            raise ValueError(f"Invalid late_data_notice_seconds: {late_data_notice_seconds} (allowed 300..86400)")
        self.late_data_notice_seconds = late_data_notice_seconds

    def allowed(self, server, now):
        dt = datetime.fromtimestamp(now, timezone.utc)
        deep = is_deep_dive(server, dt, self.deep_dive)
        return deep, deep or not is_excluded(server, dt, self.exclusions)

    def ingest(self, frame, now):
        server, t = frame["server_id"], frame["timestamp"]
        target = self.targets[server]
        deep, allowed = self.allowed(server, now)
        event_deep, event_allowed = self.allowed(server, t)
        # Delayed maintenance samples must not trigger after the exclusion ended.
        allowed = allowed and (deep or event_allowed)
        deep = deep and event_deep
        notices = []
        with self.store.transaction(server) as state:
            # Replay catches late arrivals. Identity excludes the query window, which changes on replay.
            identity = hashlib.sha256(json.dumps({k: frame.get(k) for k in
                ("timestamp", "values", "observed_at", "context")}, sort_keys=True).encode()).hexdigest()
            seen = state.setdefault("seen_frames", {})
            if identity in seen:
                return []
            cursor = state["cursor"]
            if cursor is not None and t < cursor - self.replay_seconds:
                return []
            late = cursor is not None and t <= cursor
            seen[identity] = t
            reasons = {}
            for metric in target["metrics"]:
                key = metric["id"]
                # [FC-02] frame 조회는 metric id(key)로, baseline history 저장/조회는
                #   의미 revision 을 붙인 복합키(hkey)로 한다. 단위·질의·대상이 바뀌면 revision 이
                #   달라져 과거 history 와 비교되지 않는다(거짓 급등·급감 방지).
                hkey = history_key(metric_revision(target.get("db_identifier"), metric), key)
                rule = metric.get("rule", {})
                value = frame["values"].get(key)
                observed = frame.get("observed_at", {}).get(key)
                history = state["history"].get(hkey, [])
                previous = metric.get("comparison", "previous_1m_average") == "previous_sample"
                window = metric["max_age_seconds"] if previous else 60
                fresh = (observed is not None and 0 <= now - observed <= metric["max_age_seconds"])
                new_sample = observed is not None and not any(h[0] == observed for h in history)
                # Preserve overlap history; evaluate each unique source observation against earlier samples only.
                baseline_points = [h for h in history if observed is not None and observed - window <= h[0] < observed]
                baseline = (baseline_points[-1][1] if previous else sum(h[1] for h in baseline_points) / len(baseline_points)) if baseline_points else None
                if valid(value) and new_sample:
                    history.append([observed, value])
                    newest = max(h[0] for h in history)
                    state["history"][hkey] = sorted(h for h in history if h[0] >= newest - window - self.replay_seconds)
                # [FC-03] 판정 지표(rule 보유)의 신선·유효 관측 시각을 기록한다. tick 이 이 값으로
                #   '수집은 되지만 판정 지표가 모두 결측/만료' 상태를 구분해 경고할 수 있게 한다.
                #   data_gap(아무 frame 도 안 옴)과 다른, '분석 불가(판정 지표 없음)' 상태를 분리한다.
                if rule and fresh and valid(value):
                    state.setdefault("metric_fresh_at", {})[key] = max(state.get("metric_fresh_at", {}).get(key, 0), observed)
                if not allowed or not fresh or not valid(value) or not new_sample:
                    continue
                result = evaluate(rule, value, baseline)
                if result and now >= state["cooldowns"].get(key, 0):
                    reasons[key] = result
                maximum = rule.get("max")
                nk = "max:" + key
                if maximum is not None and value >= maximum and now >= state["notices"].get(nk, 0):
                    # Reserve before send. Failed attempts do not burst; retry on next still-high sample >=5m.
                    state["notices"][nk] = now + 300
                    notices.append({"kind": "max", "metric": key, "value": value, "max": maximum,
                                    "server_id": server, "timestamp": t})
            # [FC-02] 현재 설정에 해당하는 유효 history 버킷만 남기고, 이전 revision(단위·질의·대상이
            #   바뀌기 전) 버킷은 제거해 과거 baseline 재유입과 상태 누적을 막는다.
            valid_hkeys = {history_key(metric_revision(target.get("db_identifier"), m), m["id"])
                           for m in target["metrics"]}
            state["history"] = {k: v for k, v in state["history"].items() if k in valid_hkeys}
            # [AI-FC-07] 판정 지표 신선도 맵도 현재 설정의 metric id 로만 보존한다(제거/개명된 지표의
            #   fresh_at 잔류가 judgability_gap 등 후속 판정에 섞이지 않게).
            if "metric_fresh_at" in state:
                _active_ids = {m["id"] for m in target["metrics"]}
                state["metric_fresh_at"] = {k: v for k, v in state["metric_fresh_at"].items() if k in _active_ids}
            state["cursor"] = max(cursor if cursor is not None else t, t)
            state["seen_frames"] = {k: v for k, v in seen.items() if v >= state["cursor"] - self.replay_seconds}
            if late and now < state["notices"].get("late_data", 0):
                # [S-08] 억제 구간 안의 지연 샘플은 건수만 누적해 다음 알림에 합산 보고한다.
                state["late_data_suppressed"] = state.get("late_data_suppressed", 0) + 1
            elif late:
                state["notices"]["late_data"] = now + self.late_data_notice_seconds
                suppressed = state.get("late_data_suppressed", 0)
                state["late_data_suppressed"] = 0
                notices.append({"kind": "late_data", "server_id": server, "timestamp": t,
                    "suppressed_count": suppressed,
                    "message": "Late or amended AMP sample recovered within replay window; raw evidence retained. Older-than-freshness samples never trigger."})
            if allowed and (deep or reasons or state["active"] or state["pending"]):
                state["pending"] = merge(state["pending"], frame, reasons, deep, self.replay_seconds)
        return notices

    def begin(self, server, now):
        deep, allowed = self.allowed(server, now)
        with self.store.transaction(server) as state:
            p = state["pending"]
            if state["active"] or state["blocked"] or not p or not allowed:
                return None
            # [FullScan3x F3] 영구거부(skip_permanent)로 설정된 재평가 억제창 안에서는 reasons·deep 어느
            #   경로든 분석을 시작하지 않는다. (과거엔 deep=True 면 reasons 가 전부 cooldown 이어도 분석을
            #   시작했고, skip_permanent 가 deep 차단을 저장하지 않아 다음 ingest 가 pending.deep 을 다시 켜
            #   매 tick 재분석되는 백오프 없는 핫루프가 생겼다.)
            if now < state.get("policy_blocked_until", 0):
                return None
            # Pending deep-dive work remains analysis-worthy after the window expires.
            # [FC-02] 현재 설정에 존재하는 지표(metric id)의 reason 만 남긴다. 설정 변경으로 사라졌거나
            #   이름이 바뀐 이전 대상/지표의 pending 신호가 새 설정 아래에서 분석을 트리거하지 못하게 한다.
            current_metric_ids = {m["id"] for m in self.targets[server]["metrics"]}
            reasons = {k: v for k, v in p["reasons"].items()
                       if k in current_metric_ids and now >= state["cooldowns"].get(k, 0)}
            if not reasons and not p["deep"]:
                return None
            p["reasons"] = reasons
            p["started_at"] = now
            p["job_id"] = hashlib.sha256(f"{server}:{p['start']}:{p['end']}:{now}".encode()).hexdigest()
            state["active"], state["pending"] = p, None
            for metric in self.targets[server]["metrics"]:
                if metric["id"] in reasons:
                    state["cooldowns"][metric["id"]] = now + metric.get("rule", {}).get("cooldown_seconds", 3600)
            return json.loads(json.dumps(p))

    def skip_permanent(self, server, now):
        """[FullScan3x B1-S01] 전송 전 '영구·결정론적 거부'(정책/대상 식별)를 재시도 없이 종료한다.

        rollback_predispatch 와 달리: ① active 는 해제하되 ② pending 을 복원하지 않고(= 해당 job 소비)
        ③ begin 이 선예약한 cooldown 을 그대로 유지한다. 토폴로지·설정이 바뀌기 전까지 같은 신호로
        매 tick 재분석되는 백오프 없는 핫루프(제어면 재호출·API 스로틀·pending 누적)를 막는다.
        cooldown 이 만료되면(기본 cooldown_seconds 후) 자연히 재평가되므로, 설정 변경 후 재시도도 가능하다.
        """
        with self.store.transaction(server) as state:
            job = state.get("active")
            state["active"] = None
            # pending 은 복원하지 않는다(재시도 억제). begin 의 선예약 cooldown 은 유지한다.
            # [FullScan3x F3] deep-dive 경로까지 억제하려면 cooldown(지표별)만으로는 부족하다(deep 은 reason
            #   없이도 분석을 시작하므로). 서버 단위 policy_blocked_until 을 설정해 begin 이 reasons·deep 양쪽을
            #   막게 하고, pending.deep 도 내려 다음 ingest 의 즉시 재생성을 줄인다. 억제창 만료 후 자연 재평가.
            # [FullScan3x F3 재수정] 정책 거부의 최소 재평가 간격은 지표 cooldown 과 '별도로' 양수를 보장한다.
            #   cooldown_seconds=0 (허용값)이면 지표 cooldown 기반 억제창이 0 이 되어 다음 tick(수 초 뒤) 재분석
            #   핫루프가 재발한다. 지표 cooldown 의 최댓값과 하한(POLICY_MIN_REEVAL_SECONDS) 중 큰 값을 쓴다.
            _cooldowns = [m.get("rule", {}).get("cooldown_seconds", 3600)
                          for m in self.targets.get(server, {}).get("metrics", [])]
            _max_cd = max((c for c in _cooldowns if isinstance(c, (int, float))), default=3600)
            _interval = max(_max_cd, POLICY_MIN_REEVAL_SECONDS)
            state["policy_blocked_until"] = now + _interval
            # pending 이 이미 생겨 있으면 deep 플래그를 내려 즉시 재트리거를 줄인다(억제창이 주 방어).
            if state.get("pending") and isinstance(state["pending"], dict):
                state["pending"]["deep"] = False
            return job

    def rollback_predispatch(self, server, now):
        """[FC-05] 원격 분석이 '전송 전'에 실패했을 때, begin 이 예약한 상태를 되돌려 재시도 가능하게 한다.

        begin 은 active=job, pending=None 으로 바꾸고 reason 지표의 cooldown 을 선예약한다. 전송이
        일어나지 않은 것이 확실한 실패에서는 서버를 blocked 로 잠그는 대신: ① active 를 해제하고
        ② 그 작업을 pending 으로 복원(기존 pending 이 있으면 reasons 병합)하며 ③ 선예약된 cooldown 을
        제거해 다음 tick 에 같은 신호로 재시도할 수 있게 한다. 결과불명(전송 후)과 달리 수동 해제가
        필요 없다."""
        with self.store.transaction(server) as state:
            job = state.get("active")
            state["active"] = None
            if not job:
                return
            job.pop("started_at", None)
            job.pop("job_id", None)
            if state.get("pending") is None:
                state["pending"] = job
            else:
                # [AI-FC-08] 복원 중 새로 쌓인 pending 과 병합할 때 reasons 뿐 아니라 분석 근거 범위
                #   (start/end/count/stats/raw_ref)도 보존한다. reasons 만 합치면 복원된 job 의 수집
                #   구간·통계·원본 참조가 유실돼 진단 근거 범위가 축소될 수 있다.
                p = state["pending"]
                for k, v in (job.get("reasons") or {}).items():
                    pr = p.setdefault("reasons", {})
                    if k not in pr:
                        pr[k] = v
                    else:
                        pr[k]["first"] = min(pr[k].get("first", v["first"]), v["first"])
                        pr[k]["last"] = max(pr[k].get("last", v["last"]), v["last"])
                        pr[k]["count"] = pr[k].get("count", 0) + v.get("count", 0)
                        pr[k]["types"] = sorted(set(pr[k].get("types", []) + v.get("types", [])))
                if "start" in job:
                    p["start"] = min(p.get("start", job["start"]), job["start"])
                    p["end"] = max(p.get("end", job["end"]), job["end"])
                    p["count"] = p.get("count", 0) + job.get("count", 0)
                    p["deep"] = p.get("deep", False) or job.get("deep", False)
                # [AI-FC-08] 같은 지표 키가 양쪽에 있으면 통계를 병합한다. 핵심: 전체 구간 통계
                #   (sum/count/min/max/first/last)는 양쪽을 합산/비교로 보존하되, 동일 관측(같은
                #   observed_at)이 active 와 pending 양쪽에 있을 때의 이중 집계만 제거한다. 과거 '_recent
                #   합집합으로 전체 재계산'은 _recent 가 최근 ~replay_seconds(기본 120초) 캐시(전체 원장이
                #   아님)여서 그보다 오래된 관측의 통계를 통째로 유실시켰다(긴 구간 sum/count/min 축소,
                #   한쪽 캐시 없으면 그쪽 통계 소멸). 그래서 전체 통계는 합산/비교로 보존하고, 중복 보정은
                #   양쪽 _recent 에 공통으로 존재하는 동일 관측(observed_at, 같은 값)에 대해서만 sum/count
                #   에서 차감한다. 중복은 정의상 같은 값이므로 min/max/first/last 는 합산/비교로 두어도 정확.
                pstats = p.setdefault("stats", {})
                for k, st in (job.get("stats") or {}).items():
                    if k not in pstats:
                        pstats[k] = st
                        continue
                    cur = pstats[k]
                    # (1) 중복 판정은 _recent(만료 캐시)가 아니라 _obs(영속 관측 원장) 교집합으로 한다.
                    #     [AI-FC-08] _recent 는 replay_seconds 로 잘려 롤백 전 만료되면 공통 관측을 못 찾아
                    #     중복 차감이 누락됐다(135/2 가 190/3). _obs 는 자르지 않으므로 롤백까지 보존된다.
                    co, so = cur.get("_obs") or {}, st.get("_obs") or {}
                    dup_sum, dup_count = 0, 0
                    for at, v in so.items():
                        if at in co and co[at] == v:
                            dup_sum += v
                            dup_count += 1
                    # (2) 전체 구간 통계는 합산/비교로 보존하고 중복분만 차감.
                    cur["sum"] = cur.get("sum", 0) + st.get("sum", 0) - dup_sum
                    cur["count"] = cur.get("count", 0) + st.get("count", 0) - dup_count
                    cur["min"] = min(cur.get("min", st["min"]), st["min"])
                    cur["max"] = max(cur.get("max", st["max"]), st["max"])
                    if st.get("last_at", float("-inf")) > cur.get("last_at", float("-inf")):
                        cur["last"], cur["last_at"] = st.get("last"), st.get("last_at")
                    if st.get("first_at", float("inf")) < cur.get("first_at", float("inf")):
                        cur["first"], cur["first_at"] = st.get("first"), st.get("first_at")
                    # (3) _obs/_recent 를 양쪽 합집합(같은 observed_at 1건)으로 유지. _obs 는 상한까지만.
                    merged_obs = dict(co)
                    for at, v in so.items():
                        if at in merged_obs:
                            continue
                        if len(merged_obs) >= _OBS_MAX:
                            cur["_obs_truncated"] = True
                        else:
                            merged_obs[at] = v
                    if merged_obs:
                        cur["_obs"] = merged_obs
                    cur["_obs_truncated"] = bool(cur.get("_obs_truncated") or st.get("_obs_truncated"))
                    # 어느 한쪽 _obs 가 truncated 였으면 이 지표의 중복 판정은 '검증 불가'일 수 있다 →
                    #   job 수준 플래그로 올려 분석 입력이 추정 통계임을 표시(정확값처럼 제시 금지).
                    if cur.get("_obs_truncated"):
                        p["stats_overlap_unverified"] = True
                    mr = dict(cur.get("_recent") or {})
                    mr.update(st.get("_recent") or {})
                    if mr:
                        cur["_recent"] = mr
                jr, pr_ = job.get("raw_ref"), p.get("raw_ref")
                if jr and pr_:
                    pr_["start"] = min(pr_.get("start", jr["start"]), jr["start"])
                    pr_["end"] = max(pr_.get("end", jr["end"]), jr["end"])
                    if "context_start" in jr:
                        pr_["context_start"] = min(pr_.get("context_start", jr["context_start"]), jr["context_start"])
            # 선예약된 cooldown 제거 → 재시도 허용.
            for k in (job.get("reasons") or {}):
                state["cooldowns"].pop(k, None)

    def finish(self, server, now, report=None, error=None):
        # Store the result before releasing active work, including failure/unknown outcomes.
        # [R-02] 문제(findings 있음)→정상(findings 없음) 전환을 감지해 복구 알림을 outbox 에 적재한다.
        #   정상 결과는 기존처럼 report_notice 를 비우되, 직전이 '문제' 상태였다면 복구 사실을
        #   별도 알림으로 보존·전달한다(발행 실패해도 drain 이 재전송).
        recovery = None
        with self.store.transaction(server) as state:
            self.store.report(server, now, "uncertain" if error else "complete", report if error is None else {"error": str(error), "active": state["active"]})
            if error is not None:
                state["blocked"] = True
            else:
                if report is not None and report.get("fingerprint") is not None:
                    # [FC-06] 통지/정상 판정을 교차검토 최종 결론(effective_findings)으로 한다.
                    has_findings = report_has_actionable(report)
                    if not has_findings:
                        state["report_fingerprint"] = report["fingerprint"]
                        state["report_notice"] = None
                        # 직전이 문제 상태였고 지금 정상이면 복구 알림 1건 생성.
                        if state.get("last_had_findings"):
                            recovery = {"server_id": server, "kind": "analysis_recovered",
                                        "message": "이전 분석에서 보고된 문제가 현재 분석에서는 발견되지 않았습니다(정상 복구).",
                                        "fingerprint": report["fingerprint"], "timestamp": now}
                    elif state["report_fingerprint"] != report["fingerprint"]:
                        state["report_notice"] = report
                    # 현재 분석의 문제 유무를 다음 전환 판정을 위해 보존.
                    state["last_had_findings"] = has_findings
                state["active"] = None
                # A normal analysis does not self-perpetuate on untriggered incoming data.
                p = state["pending"]
                if p and not p["reasons"] and not p["deep"]:
                    self.store.report(server, now, "untriggered_interval", p)
                    state["pending"] = None
        # 트랜잭션 밖에서 outbox 적재(중첩 트랜잭션 회피). enqueue 는 자체 lock 사용.
        if recovery is not None:
            self.store.enqueue(server, "analysis_recovered", recovery, now)

    def reserve_notice(self, server, kind, now, interval=300):
        with self.store.transaction(server) as state:
            if now < state["notices"].get(kind, 0):
                return False
            state["notices"][kind] = now + max(300, interval)
            return True

    def queue_report_notice(self, server, result):
        with self.store.transaction(server) as state:
            # Every result is already in reports; notification backlog coalesces to the latest result.
            # [FC-06] 교차검토 최종 결론 기준으로 통지/정상 판정.
            if not report_has_actionable(result):
                state["report_fingerprint"] = result.get("fingerprint")
                state["report_notice"] = None
            elif state["report_fingerprint"] != result.get("fingerprint"):
                state["report_notice"] = result

    def acknowledge_report_notice(self, server, fingerprint):
        with self.store.transaction(server) as state:
            state["report_fingerprint"] = fingerprint
            pending = state.get("report_notice")
            if pending and pending.get("fingerprint") == fingerprint:
                state["report_notice"] = None

    def report_changed(self, server, fingerprint):
        with self.store.transaction(server) as state:
            changed = state["report_fingerprint"] != fingerprint
            return changed

    def mark_report_notified(self, server, fingerprint):
        with self.store.transaction(server) as state:
            state["report_fingerprint"] = fingerprint


def prompt_summary(job, max_signals=100):
    # [FC-07] 축약 우선순위: ① 실제 트리거된 reason 에 직접 대응하는 신호(rule:<reason>)는 절대
    #   생략하지 않는다 ② 그 외 rule: 신호 ③ 나머지 context 신호(이름순). 과거엔 rule: 접두만
    #   우선하고 64KB 초과 시 뒤에서부터 pop 해, 트리거 신호도 잘릴 수 있었다.
    triggered = {f"rule:{k}" for k in (job.get("reasons") or {})}
    def rank(k):
        if k in triggered:
            return (0, k)          # 트리거 신호: 최우선, 생략 금지 대상
        if k.startswith("rule:"):
            return (1, k)
        return (2, k)
    keys = sorted(job["stats"], key=rank)
    # [AI-FC-08] 내부 전용 필드(_recent 캐시, _obs 관측 원장, _obs_truncated)는 프롬프트 payload 에서
    #   제외한다. _obs 는 최대 _OBS_MAX(1만) 항목까지 커질 수 있어 64KB 예산을 조기 소진시키고,
    #   분석 입력에는 집계값(min/max/sum/count/average/first/last)만 필요하다.
    _INTERNAL = ("_recent", "_obs", "_obs_truncated")
    stats = {k: dict({n: v for n, v in job["stats"][k].items() if n not in _INTERNAL}, average=job["stats"][k]["sum"] / job["stats"][k]["count"])
             for k in keys[:max_signals]}
    # 트리거 신호가 max_signals 밖으로 밀렸더라도 반드시 포함한다.
    for k in triggered:
        if k in job["stats"] and k not in stats:
            stats[k] = dict({n: v for n, v in job["stats"][k].items() if n not in _INTERNAL},
                            average=job["stats"][k]["sum"] / job["stats"][k]["count"])
    summary = {k: v for k, v in job.items() if k != "stats"}
    raw = dict(summary["raw_ref"])
    raw_start = min(raw["start"], raw.get("context_start", raw["start"]))
    # Range vectors exclude the left boundary. Include the first/slow seed sample.
    span = max(1, math.ceil(raw["end"] - raw_start) + 1)
    raw["raw_query_promql"] = f'{raw["selector"]}[{span}s] @ {raw["end"]:.3f}'
    raw["tool"] = "query_amp (instant raw matrix, NOT query_amp_range resampling)"
    summary["raw_ref"] = raw
    # 64KB 예산 초과 시 뒤에서부터 pop 하되, 트리거 신호는 보존(마지막까지 남긴다).
    while len(json.dumps(summary | {"stats": stats}).encode("utf-8")) > 64000 and stats:
        popped = None
        for k in reversed(list(stats)):
            if k not in triggered:
                popped = k
                break
        if popped is None:
            break   # 남은 것이 전부 트리거 신호면 더 줄이지 않는다
        stats.pop(popped)
    omitted = len(keys) - len(stats)
    if len(json.dumps(summary).encode("utf-8")) > 64000:
        raise ValueError("Trigger metadata alone exceeds prompt byte budget; evidence retained")
    # [FC-07] 사용 근거 범위 메타: 보존/생략 신호 수와 트리거 신호 전부 포함 여부, 원본 재조회 필요성.
    # [AI-FC-05] 분모는 '원본 stats 에 존재한 트리거 신호'로 한다. job 에 애초에 수집되지 않은
    #   트리거 신호(triggered_absent)는 예산 때문에 잘린 것이 아니므로 포함률 분모에서 제외하고
    #   별도로 보고한다. (all_triggered_included 가 '수집은 됐는데 예산으로 생략'만 반영하도록)
    triggered_present = [k for k in triggered if k in job["stats"]]
    kept_triggered = [k for k in triggered_present if k in stats]
    triggered_absent = sorted(k for k in triggered if k not in job["stats"])
    return summary | {"stats": stats, "omitted_signal_count": omitted,
                      "raw_query_required_for_omitted": omitted > 0,
                      "evidence_scope": {
                          "total_signals": len(keys),
                          "included_signals": len(stats),
                          "omitted_signals": omitted,
                          "triggered_signals_total": len(triggered_present),
                          "triggered_signals_included": len(kept_triggered),
                          "all_triggered_included": len(kept_triggered) == len(triggered_present),
                          "triggered_signals_absent": triggered_absent,
                          # [AI-FC-08] 롤백 병합 중 어느 지표의 _obs 가 상한 초과로 잘렸으면(=중복 판정
                          #   원장이 불완전) 통계가 추정치일 수 있음을 분석기에 알린다(정확값처럼 제시 금지).
                          "stats_overlap_unverified": bool(job.get("stats_overlap_unverified")),
                          "note": "Omitted signals are not zero/healthy; retrieve originals via raw_ref if needed."}}
