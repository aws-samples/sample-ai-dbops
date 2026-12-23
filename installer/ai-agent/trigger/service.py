"""Long-lived Tier 1, no LLM polling. One process per persistent journal."""
import argparse
import json
import logging
import os
from pathlib import Path
import signal
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from .config import load
from .engine import Engine, prompt_summary, report_has_actionable  # [B1-S02] 요약 통지도 effective 기준 판정
from .runtime import PreDispatchError, PolicyBlockedError  # [FC-05]/[B1-S01] 전송 전 실패·영구거부 식별용(순수 예외 클래스)
from .store import Store

log = logging.getLogger(__name__)

# 규칙·대상 변경 뒤 관리자(hostd)가 재시작해 주기를 기다리는 시간. 넘으면 직접 재시작이 필요하다고 알린다.
RESTART_GRACE_SECONDS = 120


class Service:
    def __init__(self, cfg, exclusions, deep_dive, store, source, runtime, clock=time.time):
        self.cfg, self.store, self.source, self.runtime, self.clock = cfg, store, source, runtime, clock
        self.engine = Engine(store, cfg["targets"], exclusions, deep_dive, cfg.get("replay_seconds", 120),
                             cfg.get("late_data_notice_seconds", 1800))  # [S-08]
        self.pool = ThreadPoolExecutor(max_workers=cfg["max_workers"])
        self.running = {}
        self.offset = 0
        self.recovered = store.recover()

    def notify(self, notice):
        now = self.clock()
        if not self.engine.allowed(notice["server_id"], now)[1]:
            return False  # Maintenance suppresses SNS too; pending reports remain durable.
        notice = dict(notice, notice_id=f"{notice['server_id']}:{notice['kind']}:{now}")
        self.store.notice(notice["server_id"], now, notice["kind"], "attempt", notice)
        try:
            self.runtime.notify(notice)
            self.store.notice(notice["server_id"], now, notice["kind"], "sent", notice)
            return True
        except Exception as exc:
            self.store.notice(notice["server_id"], now, notice["kind"], "failed", {"error": str(exc), "notice": notice})
            log.exception("SNS notice failed; next eligible sample retries, no LLM retry")
            return False

    def warn(self, server, kind, message):
        if self.engine.reserve_notice(server, kind, self.clock()):
            self.notify({"server_id": server, "kind": kind, "message": message})

    # [N-02/R-02] 영속 발송 대기열 드레인. 발송 전에 저장된 알림을 재시도한다.
    #   notify 성공 → sent, 실패 → pending 유지 + attempts+1 + next_at 연기(보존).
    #   발행 실패 후 수치가 정상화돼도 여기 남은 과거 알림은 계속 재전송된다.
    #   유지보수 제외시간에는 notify 가 False 를 반환하므로 next_at 만 미뤄 보존한다.
    def drain_outbox(self, server):
        now = self.clock()
        retry_s = max(300, int(self.cfg.get("notify_retry_seconds", 300)))
        max_attempts = int(self.cfg.get("max_notify_attempts", 5))
        # [AI-R02] 점검시간 억제(maintenance)는 '전송 실패'가 아니다. 억제 중에는 전송을 시도하지 않고
        #   attempts 를 소모하지 않으며 next_at 만 연기해 보존한다. 과거엔 notify()가 억제·실패를
        #   모두 False 로 반환해, 억제가 반복되면 전송 한 번 없이 max_attempts 만에 exhausted 가 됐다.
        suppressed = not self.engine.allowed(server, now)[1]
        for row in self.store.pending_outbox(server, now):
            if suppressed:
                # 억제 중: attempts 불변, next_at 만 연기(보존). 다음 틱(점검 종료 후) 재시도.
                self.store.settle_outbox(row["id"], "pending", now, attempts=row["attempts"],
                                         next_at=now + retry_s)
                break
            body = dict(row["body"])
            body.setdefault("server_id", server)
            body.setdefault("kind", row["kind"])
            if self.notify(body):
                self.store.settle_outbox(row["id"], "sent", now, attempts=row["attempts"] + 1)
            else:
                attempts = row["attempts"] + 1
                # 실제 전송 실패만 attempts 소모. 소진 시 삭제하지 않고 'exhausted' 로 남겨
                #   requeue_outbox(운영자 재처리)로 다시 pending 전환 가능하게 보존한다.
                status = "exhausted" if attempts >= max_attempts else "pending"
                self.store.settle_outbox(row["id"], status, now, attempts=attempts,
                                         next_at=now + retry_s)
                # 순서 보존: 한 건이라도 실패하면 이번 틱에서 뒤 항목은 다음 기회로 미룬다.
                break

    def enqueue_notice(self, server, kind, body):
        """중요 알림을 영속 대기열에 적재한다(즉시 발송 대신). drain 이 전송·재시도한다."""
        now = self.clock()
        payload = dict(body)
        payload.setdefault("server_id", server)
        payload.setdefault("kind", kind)
        self.store.enqueue(server, kind, payload, now)

    def work(self, target):
        server = target["server_id"]
        # Timestamp/cooldown is reserved inside the worker, not when queued behind other servers.
        job = self.engine.begin(server, self.clock())
        if job is None:
            return
        try:
            result = self.runtime.analyze(target, prompt_summary(job, self.cfg["max_prompt_signals"]))
            self.engine.finish(server, self.clock(), report=result)
        except PolicyBlockedError as exc:
            # [FullScan3x B1-S01] 영구·결정론적 거부(ROLE_UNVERIFIED_BLOCKED / TARGET_MISMATCH /
            #   TARGET_UNRESOLVED): 재시도해도 같은 결과이므로 rollback_predispatch(재시도)로 처리하지
            #   않는다. active 만 해제하고 begin 이 선예약한 cooldown 을 유지해 다음 tick 핫루프를 막고,
            #   같은 사유 통지는 cooldown 간격당 1회로 제한한다(의도된 skip 을 장애 알림으로 오분류 방지).
            self.engine.skip_permanent(server, self.clock())
            if self.engine.reserve_notice(server, "analysis_skipped_policy", self.clock(),
                                          self.cfg.get("summary_seconds", 3600)):
                # 위에서 이미 예약했다. warn() 은 같은 종류를 다시 예약하려다 실패해 통지가 한 번도 나가지 않았다.
                self.notify({"server_id": server, "kind": "analysis_skipped_policy", "message":
                             "Analysis skipped by a permanent policy/target decision (not a transient failure; "
                             "will not retry until cooldown or config change): " + str(exc)})
            return
        except PreDispatchError as exc:
            # [FC-05] 전송 전(LLM 호출 전) 실패: 분석 결과가 생성되지 않은 것이 확실하므로 blocked 로
            #   잠그지 않는다. begin 이 예약한 active/cooldown 을 되돌려 재시도 가능 상태로 둔다.
            self.engine.rollback_predispatch(server, self.clock())
            self.warn(server, "analysis_predispatch_failed",
                      "Analysis could not be dispatched (pre-call failure: config/target/AgentCore init); "
                      "no result was produced. Not blocked — will retry. Check target/config: " + str(exc))
            return
        except Exception as exc:
            self.engine.finish(server, self.clock(), error=exc)
            self.warn(server, "analysis_uncertain", "Analysis failed or outcome unknown; server blocked pending operator reconciliation: " + str(exc))
            return
        fingerprint = result.get("fingerprint")
        if fingerprint is None:
            self.warn(server, "report_schema", "Analysis stored, but no structured findings for notification deduplication.")
            return
        self.flush_report_notice(server)
        _, allowed = self.engine.allowed(server, self.clock())
        # [FullScan3x B1-S02 / FC-06] 요약 통지는 1차 모델 원본(result["findings"])이 아니라 교차검토
        #   최종 결론(effective_findings)을 기준으로 한다. 교차검토가 '조치 불필요'로 합의하면 통지하지
        #   않고, 미합의(unsettled)면 '확정 권고 아님'을 명시한다. report_has_actionable 이 effective 기준
        #   판정을 담당한다.
        _review = result.get("review_outcome") or {}
        _eff = result.get("effective_findings", result.get("findings"))
        if (allowed and not self.engine.report_changed(server, fingerprint)
                and report_has_actionable(result)
                and self.engine.reserve_notice(server, "analysis_summary", self.clock(), self.cfg.get("summary_seconds", 3600))):
            # The first changed notice also starts the summary interval; no duplicate immediate summary.
            _msg = "Repeated unchanged results retained; latest findings below."
            if _review.get("unsettled"):
                _msg = "검토 미합의(확정 권고 아님). " + _msg
            self.notify({"server_id": server, "kind": "analysis_summary", "job_id": job["job_id"],
                         "message": _msg, "findings": _eff, "review_outcome": _review})

    def flush_report_notice(self, server):
        _, allowed = self.engine.allowed(server, self.clock())
        pending = self.store.read(server).get("report_notice")
        if not allowed or not pending:
            return
        if self.engine.reserve_notice(server, "analysis_changed", self.clock()):
            if self.notify({"server_id": server, "kind": "analysis_changed", **pending}):
                self.engine.acknowledge_report_notice(server, pending["fingerprint"])
                with self.store.transaction(server) as state:
                    state["notices"]["analysis_summary"] = self.clock() + self.cfg.get("summary_seconds", 3600)

    def tick(self):
        now = self.clock()
        # No silent deletion. Stop admitting work before the persistent journal fills the volume.
        low_disk = shutil.disk_usage(self.store.path.parent).free < 128 * 1024 * 1024
        for server, future in list(self.running.items()):
            if future.done():
                try:
                    future.result()
                except Exception as exc:
                    self.warn(server, "worker_failed", str(exc))
                del self.running[server]
        for target in self.cfg["targets"]:
            server = target["server_id"]
            self.flush_report_notice(server)
            # [N-02/R-02] 영속 대기열 재시도: 발행 실패로 남은 MAX·복구 알림을 매 틱 재전송.
            self.drain_outbox(server)
            if low_disk:
                self.warn(server, "state_capacity", "Less than 128 MiB journal disk free; collection/dispatch paused. Expand/archive storage; no automatic data deletion.")
                continue
            state = self.store.read(server)
            if state["blocked"]:
                self.warn(server, "analysis_blocked", "Unknown prior outcome; incoming data is retained, no overlapping analysis started.")
            after = state["cursor"]
            if after is None:
                after = now - self.cfg["ingestion_delay_seconds"] - 60
            end = min(now - self.cfg["ingestion_delay_seconds"], after + 60)
            try:
                frames = self.source.collect(target, after - self.cfg.get("replay_seconds", 120), end) if end > after else []
                for frame in frames:
                    for notice in self.engine.ingest(frame, now):
                        # [N-02] MAX 경보는 즉시 발송 대신 영속 대기열에 적재한다. 발행이 실패해도
                        #   보존돼 drain 이 재전송하므로, 수치가 정상화된 뒤에도 과거 MAX 장애가
                        #   유실되지 않는다. late_data 등 그 외 즉시성 알림은 기존대로 직접 발송.
                        if notice.get("kind") == "max":
                            self.enqueue_notice(server, "max", notice)
                        else:
                            self.notify(notice)
                # Page through missing periods too, preserving explicit data-gap notices.
                with self.store.transaction(server) as current:
                    if frames:
                        current["last_batch_at"] = max(current.get("last_batch_at", 0), max(f["timestamp"] for f in frames))
                    current.setdefault("monitoring_since", now)
                    # [AI-FC-02] 실제 수집 이력 유무를 구분한다. last_batch_at 이 아직 없으면(기동 후
                    #   한 건도 수집 안 됨) 판정 가능/불가가 아니라 '기동 대기' 상태다.
                    ever_collected = current.get("last_batch_at") is not None
                    last_batch = current.get("last_batch_at", current["monitoring_since"])
                max_age = max(m["max_age_seconds"] for m in target["metrics"])
                if now - last_batch > max_age:
                    self.warn(server, "data_gap", "No fresh AMP samples beyond target freshness limit; no zero imputation or LLM trigger.")
                elif ever_collected:
                    # [FC-03] 수집은 되지만(data_gap 아님) 판정 지표(rule 보유)가 모두 신선값을 못 받은
                    #   상태를 '분석 불가'로 구분해 경고한다. 과거엔 다른 context 지표만 신선하면 조용히
                    #   넘어가 판정이 멈춘 사실이 드러나지 않았다. 결측을 0으로 바꾸거나 LLM 을 강제
                    #   트리거하지 않는다 — 운영자가 설정/소스를 점검하도록 알리기만 한다.
                    #   [AI-FC-02] 단, 실제 수집 이력(ever_collected)이 있을 때만 — 기동 직후 수집 0건은
                    #   '수집은 되는데 판정불가'가 아니라 '기동 대기'이므로 judgability_gap 을 내지 않는다.
                    judged = self.store.read(server).get("metric_fresh_at", {})
                    rule_metrics = [m for m in target["metrics"] if m.get("rule")]
                    if rule_metrics:
                        stale = [m["id"] for m in rule_metrics
                                 if now - judged.get(m["id"], 0) > m["max_age_seconds"]]
                        if len(stale) == len(rule_metrics):
                            self.warn(server, "judgability_gap",
                                      "Samples arriving but all decision metrics are missing/stale; "
                                      "no judgment possible. Check metric queries/units and source freshness. "
                                      "No zero imputation or forced LLM trigger. (" + ",".join(stale) + ")")
                with self.store.transaction(server) as current:
                    current["cursor"] = max(current["cursor"] or after, end)
            except Exception as exc:
                self.warn(server, "collection_failed", str(exc))
                log.exception("Collection failed for %s; cursor unchanged for retry", server)
            state = self.store.read(server)
            p = state["pending"]
            if (p and now - p["start"] >= self.cfg["backlog_seconds"]) or (state["cursor"] is not None and now - state["cursor"] >= self.cfg["backlog_seconds"]):
                self.warn(server, "backlog", "Analysis/collection backlog; original AMP samples and merged interval retained.")
        if low_disk:
            return
        # Round-robin prevents a deep-dive server starving other servers. No unbounded executor queue.
        targets = self.cfg["targets"]
        order = targets[self.offset:] + targets[:self.offset]
        for target in order:
            if len(self.running) >= self.cfg["max_workers"]:
                break
            server = target["server_id"]
            state = self.store.read(server)
            if server not in self.running and state["pending"] and not state["blocked"]:
                self.running[server] = self.pool.submit(self.work, target)
        if targets:
            self.offset = (self.offset + 1) % len(targets)

    def close(self):
        self.pool.shutdown(wait=True)


def build_backends(cfg, env=None):
    """수집 소스와 디스패치 런타임을 환경변수로 고른다. 변수를 주지 않으면 기존(AMP + AgentCore Runtime) 그대로다.

      PROMETHEUS_URL            서명 없는 Prometheus(콘솔 호스트의 로컬 포워드). 없으면 AMP_ENDPOINT(SigV4).
      TRIGGER_DISPATCH=workflow 임계치 충족 시 인시던트 워크플로를 시작한다(INCIDENT_STATE_MACHINE_ARN 필수).
    """
    env = os.environ if env is None else env
    region = env["AWS_REGION"]
    dispatch = (env.get("TRIGGER_DISPATCH") or "runtime").strip().lower()
    if dispatch not in ("runtime", "workflow"):
        raise SystemExit("TRIGGER_DISPATCH must be 'runtime' or 'workflow'")
    lookback = cfg["context_lookback_seconds"]
    if env.get("PROMETHEUS_URL"):
        from .prometheus import PrometheusSource
        source = PrometheusSource(env["PROMETHEUS_URL"], region, seed_lookback_seconds=lookback,
                                  allow_remote=(env.get("PROMETHEUS_ALLOW_REMOTE") or "").strip().lower() == "true")
    else:
        from .amp import AmpSource
        session = None
        if dispatch == "workflow":
            # 콘솔 호스트의 파이썬 환경에는 requests 가 없다. 서명은 그대로 두고 전송만 표준 라이브러리로 한다.
            from .prometheus import StdlibAwsSession
            session = StdlibAwsSession()
        source = AmpSource(env["AMP_ENDPOINT"], region, session=session, seed_lookback_seconds=lookback)
    if dispatch == "workflow":
        from .workflow_runtime import WorkflowRuntime
        runtime = WorkflowRuntime(env.get("INCIDENT_STATE_MACHINE_ARN"), region,
                                  topic_arn=env.get("REPORT_TOPIC_ARN", ""),
                                  state_dir=env.get("TRIGGER_STATE_DIR", "/state"))
    else:
        from .runtime import Runtime
        runtime = Runtime()
    return source, runtime


def reload_step(config_dir, cfg, service, pending_since, now):
    """한 주기의 설정 재적재 판정. → (tick 을 돌려도 되는가, 재시작 대기 시작 시각).

    - 스케줄(제외 시간·심층 분석)만 바뀌면 즉시 반영한다.
    - 파일이 유효하지 않으면 config_invalid 를 알리고 멈춘다(오래된 정책으로 새 호출을 하지 않는다).
    - 규칙·대상이 바뀐 유효한 설정은 '통제된 재시작'을 기다리는 정상 상태다. 관리자(hostd)가 곧 재시작하므로
      config_invalid 를 내지 않는다. 유예 시간 안에 재시작되지 않을 때만(관리자 없는 단독 실행) 별도 종류로 알린다.
    """
    try:
        updated, ex, dd = load(config_dir)
    except Exception as exc:
        log.exception("Config reload failed; dispatch paused")
        for target in cfg["targets"]:
            service.warn(target["server_id"], "config_invalid", str(exc))
        return False, pending_since
    if updated != cfg:
        if pending_since is None:
            pending_since = now
            log.warning("Rule/target changes detected; dispatch paused until the controlled restart")
        if now - pending_since >= RESTART_GRACE_SECONDS:
            for target in cfg["targets"]:
                service.warn(target["server_id"], "config_restart_required",
                             "Rule/target changes require a controlled restart; dispatch is paused "
                             "under the old policy until the trigger is restarted.")
        return False, pending_since
    service.engine.exclusions, service.engine.deep_dive = ex, dd
    return True, None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="/config")
    parser.add_argument("--validate", action="store_true")
    args = parser.parse_args()
    cfg, exclusions, deep = load(args.config)
    if args.validate:
        print(json.dumps({"valid": True, "enabled": cfg["enabled"], "targets": len(cfg["targets"])}))
        return
    if not cfg["enabled"]:
        raise SystemExit("Trigger service disabled: set explicit targets/thresholds and enabled:true first")
    # Kubernetes Recreate + RWO are supplemented with a local OS lock; do not share over NFS.
    import fcntl
    state_dir = Path(os.environ.get("TRIGGER_STATE_DIR", "/state"))
    lockfile = (state_dir / "process.lock").open("a")
    fcntl.flock(lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
    source, runtime = build_backends(cfg)
    store = Store(state_dir / "trigger.db")
    service = Service(cfg, exclusions, deep, store, source, runtime)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    pending_since = None
    try:
        while not stop.is_set():
            proceed, pending_since = reload_step(args.config, cfg, service, pending_since, time.time())
            if not proceed:
                stop.wait(cfg["poll_seconds"])
                continue
            service.tick()
            (state_dir / "heartbeat").write_text(str(time.time()), encoding="utf-8")
            stop.wait(cfg["poll_seconds"])
    finally:
        service.close()
        store.close()
        lockfile.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
