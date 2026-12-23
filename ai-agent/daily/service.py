"""Daily scheduler: one bounded serial pass per tick, resumable from the durable journal.

Deliberately serial as a policy choice, not as a throughput claim: one server at a time keeps DB
load, Secrets Manager calls and KMS requests predictable. Capture duration is not bounded by this
module (the collector deadline is cooperative and server-side queries are not cancelled), so a
pass can take arbitrarily long and must be sized from measured latency. The persistent lease, not
thread count, is what prevents a second process from repeating a day.

Pipeline phases, each committed atomically before the next AWS call:
  claimed -> captured (snapshot stored SSE-KMS) -> compared (baselines advanced + notices
  enqueued in the SAME transaction) -> done
Every notification - change report, partial-capture alert and failure alert alike - is written
to the durable outbox inside that transaction and published by a separate bounded drain, so an
SNS outage delays alerts instead of losing them, and a retry never re-reads the database.
Only today's local date is ever due: missed earlier days stay missed rather than being
fabricated from current values.
"""
import argparse
import hashlib
import json
import logging
import os
import shutil
import signal
import socket
import threading
import time
from pathlib import Path
from zoneinfo import ZoneInfo

from . import engine
from .config import active_servers, load, summary
from .store import TERMINAL_PHASES

log = logging.getLogger(__name__)
TARGET_FIELDS = ("server_id", "db_identifier", "engine", "region", "secret_id",
                 "endpoint", "timeout_seconds", "options")
WARN_INTERVAL = 3600
MIN_FREE_BYTES = 128 * 1024 * 1024
RECORDED_KINDS = ("daily_no_change", "daily_baseline")


def default_capture(target):
    from .collectors import capture_target  # Owned by the collectors module, imported late.
    return capture_target(target)


def owner_id():
    return f"{socket.gethostname()}:{os.getpid()}:{hashlib.sha256(os.urandom(16)).hexdigest()[:8]}"


class Service:
    def __init__(self, cfg, store, snapshots, notifier, capture=None, clock=time.time, owner=None):
        self.cfg, self.store, self.snapshots, self.notifier = cfg, store, snapshots, notifier
        self.capture = capture or default_capture
        self.clock = clock
        self.owner = owner or owner_id()
        self.redactor = engine.Redactor(cfg["redaction"]["_sensitive"], cfg["redaction"]["_allowlist"],
                                        cfg["redaction"]["max_value_chars"])

    # ---------------------------------------------------------------- notices
    def drain(self, server):
        """Bounded publish loop over the durable outbox: no busy retry, no silent drop."""
        server_id = server["server_id"]
        published = 0
        for row in self.store.pending_notices(server_id, self.clock()):
            notice = row["body"]
            try:
                self.notifier.publish(notice)
            except Exception as exc:
                detail = engine.classify_error(exc)
                attempts = row["attempts"] + 1
                exhausted = attempts >= self.cfg["max_notify_attempts"]
                self.store.settle_notice(row["id"], "exhausted" if exhausted else "pending", self.clock(),
                                         attempts=attempts,
                                         next_at=self.clock() + self.cfg["notify_retry_seconds"])
                self.store.notice(server_id, self.clock(), notice["kind"],
                                  "exhausted" if exhausted else "failed",
                                  {"notice_kind": notice["kind"], "target_date": row["target_date"],
                                   "attempts": attempts, **detail})
                if exhausted:
                    # Retained for daily.admin --retry-notices; the journal keeps the bounded notice body
                    # and a summary, while the encrypted snapshots remain the complete record.
                    log.error("daily notice %s for %s exhausted after %s attempts (%s)",
                              notice["kind"], server_id, attempts, detail["class"])
                break  # Keep ordering: a failing topic is not retried per-notice within one tick.
            self.store.settle_notice(row["id"], "sent", self.clock(), attempts=row["attempts"] + 1)
            self.store.notice(server_id, self.clock(), notice["kind"], "sent", notice)
            published += 1
        return published

    def warn(self, server, kind, message, target_date=None):
        # [FullScan3x B2-D15] 예약과 적재를 한 트랜잭션에서(enqueue_throttled) — 중간 크래시로 '예약만 되고
        #   통지 유실' 방지. 예약 키는 kind:target_date 라 날짜 다른 같은 kind 는 서로 억제하지 않는다.
        notice = {"kind": kind, "server_id": server["server_id"],
                  "db_identifier": server["db_identifier"], "engine": server["engine"],
                  "target_date": target_date, "message": message}
        self.store.enqueue_throttled(server["server_id"], target_date, notice, self.clock(), WARN_INTERVAL)

    # ---------------------------------------------------------------- phases
    def target_of(self, server):
        return {field: server[field] for field in TARGET_FIELDS}

    def fail(self, server, target_date, stage, exc, kind):
        detail = engine.classify_error(exc)
        self.store.commit(server["server_id"], target_date, self.owner, "failed", self.clock(),
                          body={"failure": detail, "stage": stage},
                          outbox=[engine.failure_notice(kind, server, target_date, exc, {"stage": stage})],
                          reports=[(f"{stage}_failed", detail)])
        return False

    def do_capture(self, server, run):
        target_date = run["target_date"]
        try:
            raw = self.capture(self.target_of(server))
            snapshot = engine.validate_snapshot(raw, server["engine"])
        except Exception as exc:
            # A failed capture is never a deletion and never advances a baseline.
            return self.fail(server, target_date, "capture", exc, "daily_capture_failed")
        try:
            stored = self.snapshots.put(server["server_id"], target_date, run["job_id"], snapshot)
        except Exception as exc:
            return self.fail(server, target_date, "storage", exc, "daily_storage_failed")
        # Only the encrypted object key, digest and coverage flags are journalled; never the payload.
        self.store.commit(server["server_id"], target_date, self.owner, "captured", self.clock(),
                          body={"snapshot": stored, "captured_at": snapshot["captured_at"],
                                "coverage": {scope: item["complete"] for scope, item in snapshot["coverage"].items()},
                                "incomplete_scopes": engine.incomplete_scopes(snapshot)},
                          snapshot_record=stored,
                          reports=[("captured", {"snapshot_key": stored["key"], "bytes": stored["bytes"]})])
        return True

    def load_baselines(self, server, state, scopes):
        """Per-scope references: a scope that failed keeps its last fully successful snapshot."""
        baselines, unreadable, cache = {}, {}, {}
        for scope in scopes:
            reference = state["scope_baselines"].get(scope)
            if not reference:
                continue
            key = reference["key"]
            if key not in cache:
                try:
                    cache[key] = engine.validate_snapshot(
                        self.snapshots.get(key, reference.get("digest")), server["engine"])
                except Exception as exc:
                    cache[key] = None
                    unreadable[key] = engine.classify_error(exc)
            if cache[key] is None:
                continue
            baselines[scope] = {"date": reference["date"], "snapshot": cache[key]}
        return baselines, unreadable

    def do_compare(self, server, run):
        target_date = run["target_date"]
        state = self.store.read(server["server_id"])
        # [AI-FC-03] 비교 재시도 간 backoff. 일시 장애 중 tick 주기(poll_seconds)마다 즉시 재시도하면
        #   짧은 시간에 max_compare_retries 를 소진한다. 직전 실패가 기록한 compare_retry_not_before
        #   이전이면 이번 tick 에는 재시도하지 않고(상태 'captured' 유지) 다음 기회로 넘긴다.
        not_before = run.get("body", {}).get("compare_retry_not_before")
        if not_before is not None and self.clock() < not_before:
            return False
        try:
            snapshot = engine.validate_snapshot(
                self.snapshots.get(run["body"]["snapshot"]["key"], run["body"]["snapshot"]["digest"]),
                server["engine"])
            baselines, unreadable = self.load_baselines(server, state, list(snapshot["coverage"]))
            result = engine.compare(snapshot, baselines, self.redactor, self.cfg["max_changes_per_notice"])
        except Exception as exc:
            # [FC-08] 스냅샷은 이미 저장(captured)됐으므로, 비교만 실패했으면 재수집 없이 '저장된 원본으로
            #   비교만 재개'한다. run 을 'failed'(terminal)로 종료하지 않고 'captured' 에 유지하면 다음 tick
            #   의 advance_run 이 저장된 스냅샷으로 do_compare 를 다시 수행한다. 무한 재시도를 막기 위해
            #   compare_attempts 를 run body 에 누적하고, 상한(max_compare_retries) 초과 시에만 fail 로
            #   종료한다(그때 admin reopen 의 recapture 로 넘어감). 재수집(recapture)과는 분리된 경로다.
            attempts = int(run["body"].get("compare_attempts", 0)) + 1
            limit = int(self.cfg.get("max_compare_retries", 5))
            detail = engine.classify_error(exc)
            if attempts >= limit:
                return self.fail(server, target_date, "compare", exc, "daily_compare_failed")
            # [AI-FC-03] 지수적이지 않은 선형 backoff: 다음 재시도는 compare_retry_seconds × attempts
            #   (상한 3600초) 이후로 미룬다. 일시 장애 중 횟수 급속 소진 방지.
            backoff = min(int(self.cfg.get("compare_retry_seconds", 300)) * attempts, 3600)
            # 'captured' 유지 + 재시도 카운터 기록. 저장된 snapshot 참조(body)는 보존한다.
            self.store.commit(
                server["server_id"], target_date, self.owner, "captured", self.clock(),
                body=dict(run["body"], compare_attempts=attempts,
                          compare_retry_not_before=self.clock() + backoff,
                          last_compare_error={"detail": detail, "attempt": attempts}),
                reports=[("compare_retry", {"attempt": attempts, "limit": limit, "detail": detail})])
            self.warn(server, "daily_compare_retry",
                      f"Comparison failed but the stored snapshot is intact; retrying comparison from the "
                      f"saved snapshot (attempt {attempts}/{limit}, next in ~{backoff}s). No recapture.", target_date)
            return False
        notices = self.build_notices(server, run, snapshot, result, state, unreadable)
        complete = engine.complete_scopes(snapshot)
        reference = {"date": target_date, "key": run["body"]["snapshot"]["key"],
                     "digest": run["body"]["snapshot"]["digest"]}

        def advance_baselines(current):
            # Per scope on purpose: an incomplete scope keeps its last fully successful reference.
            for scope in complete:
                current["scope_baselines"][scope] = dict(reference)
                current["baseline_gap"].pop(scope, None)
            current["last_capture_date"] = target_date
            if not engine.incomplete_scopes(snapshot):
                current["last_success_date"] = target_date

        # One transaction: phase, baselines, outbox and audit records are all-or-nothing.
        self.store.commit(
            server["server_id"], target_date, self.owner, "compared", self.clock(),
            body={"compared_scopes": result["compared"], "skipped_scopes": result["skipped"],
                  "changed": result["changed"], "notice_kinds": [notice["kind"] for notice in notices]},
            state_mutator=advance_baselines,
            outbox=[notice for notice in notices if notice["kind"] not in RECORDED_KINDS],
            notices=[(notice["kind"], "recorded", notice) for notice in notices
                     if notice["kind"] in RECORDED_KINDS],
            reports=[("compared", {"compared": result["compared"], "skipped": result["skipped"],
                                   "changed": result["changed"],
                                   "notice_kinds": [notice["kind"] for notice in notices]})])
        return True

    @staticmethod
    def object_references(run, result, state):
        """Encrypted-object identifiers for the notice: the complete record lives only in S3.

        Keys and digests are already journalled, so nothing is fetched here. They are not secrets,
        and without them an oversize notice gives the operator no way to find the two objects.
        """
        current = run["body"].get("snapshot", {})
        refs, index = [], {}
        for item in result["compared"]:
            reference = state["scope_baselines"].get(item["scope"])
            if not reference:
                continue
            # Baselines are per scope: scopes can sit on different dates, so the reference list is
            # keyed by object and carries the scopes it actually served.
            entry = index.get(reference["key"])
            if entry is None:
                entry = {"date": reference["date"], "key": reference["key"],
                         "digest": reference.get("digest"), "scopes": []}
                index[reference["key"]] = entry
                refs.append(entry)
            entry["scopes"].append(item["scope"])
        omitted = sum(section.get("omitted_count", 0) for section in result["scopes"].values())
        return {"snapshot_key": current.get("key"), "snapshot_digest": current.get("digest"),
                "baseline_refs": refs, "omitted": omitted}

    def build_notices(self, server, run, snapshot, result, state, unreadable):
        target_date = run["target_date"]
        # [FullScan3x B2-D03] 모든 scope 의 기준선이 만료되면 scope_baselines 가 비어 had_baseline 이
        #   False 가 되고, lost 가 있어도 daily_baseline_gap(SNS 발송) 이 생성되지 않아 '비교 기준점 소실'을
        #   운영자가 통지받지 못했다. baseline_gap(만료 이유 기록)도 함께 본다. 최초 수집일엔 둘 다 비어
        #   lost 도 비므로 오발송 없음.
        had_baseline = bool(state["scope_baselines"] or state["baseline_gap"])
        lost = [item for item in result["skipped"]
                if item["reason"] == "no_baseline" and item["scope"] in state["baseline_gap"]]
        previous_day = (engine.date.fromisoformat(target_date) - engine.timedelta(days=1)).isoformat()
        context = {"expected_baseline_date": previous_day,
                   "baseline_gaps": {item["scope"]: state["baseline_gap"][item["scope"]] for item in lost},
                   "unreadable_baselines": sorted(unreadable.values(), key=lambda item: item["class"]),
                   "last_success_date": state["last_success_date"],
                   **self.object_references(run, result, state)}
        notices = []
        if result["compared"] and result["changed"]:
            notices.append(engine.changes_notice(server, target_date, snapshot, result, context))
        elif result["compared"]:
            notices.append(engine.changes_notice(server, target_date, snapshot, result,
                                                 dict(context, kind="daily_no_change")))
        else:
            # [FullScan3x B2-D23] 최초 수집일에만 'daily_baseline'(첫 기준선 저장). 그 외에 비교가 하나도
            #   못 일어난 날(모든 scope incomplete/absent)은 'daily_no_comparison' 으로 분리해 감사 시 '첫
            #   기준선'으로 오인되지 않게 한다(동반 daily_capture_incomplete 는 그대로 발송).
            if state.get("last_capture_date") is None:
                notices.append(engine.changes_notice(server, target_date, snapshot, result,
                                                     dict(context, kind="daily_baseline")))
            else:
                notices.append(engine.changes_notice(server, target_date, snapshot, result,
                                                     dict(context, kind="daily_no_comparison",
                                                          reason="all_scopes_skipped")))
        if engine.incomplete_scopes(snapshot) or snapshot["errors"]:
            # Required even when other scopes compared cleanly: partial coverage must stay visible.
            notices.append(engine.failure_notice(
                "daily_capture_incomplete", server, target_date,
                "; ".join(f"{scope}: {snapshot['coverage'][scope].get('error', 'incomplete')}"
                          for scope in engine.incomplete_scopes(snapshot)) or "capture reported errors",
                {"incomplete_scopes": engine.incomplete_scopes(snapshot),
                 "capture_errors": [engine.sanitize_text(item) for item in snapshot["errors"]],
                 "compared_scopes": result["compared"]}))
        if (lost or unreadable) and had_baseline:
            notices.append(engine.failure_notice(
                "daily_baseline_gap", server, target_date,
                "retention or an unreadable object removed the comparison baseline; a new baseline starts now "
                "and the missing period is not reconstructed",
                {"gaps": context["baseline_gaps"], "unreadable_baselines": context["unreadable_baselines"]}))
        return notices

    def do_cleanup(self, server, run):
        """Explicit bounded deletes after the current snapshot is safely stored and compared."""
        now = self.clock()
        cutoff = engine.retention_cutoff(now, ZoneInfo(server["timezone"]), server["retention_days"])
        protected = {run["body"].get("snapshot", {}).get("key")}
        candidates = engine.cleanup_candidates(self.store.list_snapshots(server["server_id"]), cutoff,
                                               self.cfg["storage"]["max_deletes_per_run"], protected)
        deleted, versioned = [], False
        for record in candidates:
            try:
                outcome = self.snapshots.delete(record["key"])
            except Exception as exc:
                self.warn(server, "daily_retention_failed",
                          f"retention delete failed ({engine.classify_error(exc)['class']}); "
                          "no index entry removed, nothing expired silently", run["target_date"])
                break
            versioned = versioned or bool(outcome["version_id"] or outcome["delete_marker"])
            deleted.append({"target_date": record["target_date"], "key": record["key"]})
            with self.store.transaction(server["server_id"]) as current:
                for scope, reference in list(current["scope_baselines"].items()):
                    if reference["key"] == record["key"]:
                        # Expiry wins over convenience: the next comparison explains the gap instead
                        # of reusing an object that no longer exists.
                        current["scope_baselines"].pop(scope, None)
                        current["baseline_gap"][scope] = {"reason": "retention_expired",
                                                          "baseline_date": record["target_date"],
                                                          "retention_days": server["retention_days"]}
            self.store.delete_snapshot(record["server"], record["target_date"])
        if deleted:
            self.store.report(server["server_id"], run["target_date"], now, "retention_deleted",
                              {"cutoff_date": cutoff, "deleted": deleted})
        if versioned:
            self.warn(server, "daily_retention_versioned",
                      "Snapshot bucket appears versioned: DeleteObject only added delete markers, so noncurrent "
                      "snapshot versions persist beyond the configured retention. The bucket owner must remove "
                      "noncurrent versions; no lifecycle rule is created from here.", run["target_date"])
        return deleted

    # ---------------------------------------------------------------- pass
    def advance_run(self, server, run):
        """Re-read the committed phase between steps: the journal, not memory, drives the pipeline."""
        target_date = run["target_date"]
        while True:
            run = self.store.get_run(server["server_id"], target_date)
            if run is None or run["phase"] in TERMINAL_PHASES:
                return
            if run["phase"] == "claimed":
                if not self.do_capture(server, run):
                    return
            elif run["phase"] == "captured":
                if not self.do_compare(server, run):
                    return
            elif run["phase"] == "compared":
                self.do_cleanup(server, run)
                self.store.commit(server["server_id"], target_date, self.owner, "done", self.clock())
                return
            else:
                return

    def abandon(self, server, run, today):
        """A day that crashed before its capture is recorded as missed.

        Capturing now would file today's live values under an older date, which is exactly the
        fabricated history the policy forbids. Only an operator (daily.admin --reopen-recapture)
        may re-open it, and then the capture is explicitly theirs.
        """
        target_date = run["target_date"]
        detail = {"class": "missed", "detail": f"no capture was taken on {target_date} (local day already ended)"}
        self.store.commit(
            server["server_id"], target_date, self.owner, "failed", self.clock(),
            body={"failure": detail, "stage": "missed"},
            outbox=[engine.failure_notice("daily_run_missed", server, target_date, detail["detail"],
                                          {"stage": "missed", "current_local_date": today})],
            reports=[("missed", detail)])

    def process(self, server, now):
        zone = ZoneInfo(server["timezone"])
        today = engine.local_date(now, zone).isoformat()
        open_runs = {run["target_date"]: run for run in self.store.open_runs(server["server_id"])}
        try:
            due = engine.due_target_date(server, now, zone)
        except engine.ScheduleError as exc:
            self.warn(server, "daily_schedule_invalid", engine.sanitize_text(exc))
            due = None
        dates = sorted(set(open_runs) | ({due} if due else set()))
        for target_date in dates:
            job_id = hashlib.sha256(f"{server['server_id']}:{target_date}".encode()).hexdigest()[:32]
            run = self.store.claim(server["server_id"], target_date, job_id, self.owner, self.clock(),
                                   self.cfg["lease_seconds"])
            if run is None:
                continue
            if run["phase"] == "claimed" and target_date != today:
                self.abandon(server, run, today)
                continue
            self.advance_run(server, run)

    def tick(self):
        now = self.clock()
        low_disk = shutil.disk_usage(self.store.path.parent).free < MIN_FREE_BYTES
        for server in active_servers(self.cfg):
            try:
                if low_disk:
                    # Stop admitting work rather than discarding journal history.
                    self.warn(server, "daily_state_capacity",
                              "Less than 128 MiB free on the daily journal volume; capture paused. "
                              "Expand the volume; nothing is deleted automatically.")
                else:
                    self.process(server, now)
            except Exception as exc:
                # Type only: an exception message may carry credentials and no pattern scrub can
                # promise otherwise, so neither the message nor the traceback is logged.
                log.error("daily pass failed for %s (%s)", server["server_id"], type(exc).__name__)
                # Catch-all: the exception can come from anywhere (driver, botocore, sqlite, a
                # replacement capture implementation), so the notice carries the type only. Pattern
                # scrubbing cannot promise that an unknown message holds no secret.
                self.warn(server, "daily_pass_failed",
                          f"daily pass failed ({type(exc).__name__}); see the journal and the stage "
                          f"specific failure notice for the classified cause")
            # Drain last so notices enqueued by this pass leave in the same tick when SNS is healthy.
            try:
                self.drain(server)
            except Exception as exc:
                log.error("daily outbox drain failed for %s (%s)", server["server_id"], type(exc).__name__)


def build(cfg, state_dir, capture=None, clock=time.time):
    from .runtime import Notifier, SnapshotStore
    from .store import Store
    # [FullScan3x B2-D10] S3/SNS 는 전역 리소스 1개인데 과거엔 '첫 활성 서버의 region' 으로 클라이언트를
    #   만들어, 서로 다른 리전 서버가 섞이면 토픽 ARN·버킷과 다른 리전 엔드포인트로 생성됐다(SNS publish 실패).
    #   리소스의 ARN 4번째 필드에서 리전을 파싱해 각 클라이언트에 쓴다(없으면 서버/환경 리전으로 폴백).
    def _region_from_arn(arn):
        parts = str(arn or "").split(":")
        return parts[3] if len(parts) >= 4 and parts[0] == "arn" and parts[3] else None
    fallback_region = next((server["region"] for server in active_servers(cfg)), None) or os.environ.get("AWS_REGION")
    topic_arn = cfg["notifications"]["topic_arn"]
    kms_arn = cfg["storage"]["kms_key_arn"]
    storage_region = _region_from_arn(kms_arn) or fallback_region
    topic_region = _region_from_arn(topic_arn) or fallback_region
    snapshots = SnapshotStore(cfg["storage"]["bucket"], cfg["storage"]["prefix"], kms_arn, storage_region)
    notifier = Notifier(topic_arn, topic_region)
    store = Store(Path(state_dir) / "daily.db")
    return Service(cfg, store, snapshots, notifier, capture=capture, clock=clock), store


def check_env(cfg):
    """Deploy injects these; a mismatch means config drift, so refuse rather than guess."""
    expected = {"DAILY_SNAPSHOT_BUCKET": cfg["storage"]["bucket"],
                "DAILY_SNAPSHOT_PREFIX": cfg["storage"]["prefix"],
                "DAILY_SNAPSHOT_KMS_KEY_ARN": cfg["storage"]["kms_key_arn"],
                "REPORT_TOPIC_ARN": cfg["notifications"]["topic_arn"]}
    for name, value in expected.items():
        actual = os.environ.get(name)
        if actual is not None and actual != value:
            raise SystemExit(f"{name} does not match ai-daily.yaml; refusing to run with ambiguous configuration")


def check_collector_options(cfg):
    """Deploy-time cross-check of per-server ``options`` against the collector allowlist.

    Config validation only proves the shape; the option *names* belong to the collectors. Without
    this, an unknown option would surface as a capture failure at the scheduled minute instead of
    at ``validate-config``. If the collector module cannot be imported (dependency-less image),
    the check is reported as skipped rather than silently treated as a pass.
    """
    try:
        from . import collectors
    except Exception as exc:  # pragma: no cover - exercised with a stubbed import in tests
        return {"options_checked": False, "options_skip_reason": engine.sanitize_text(exc)[:200]}
    validator = getattr(collectors, "validate_options", None) or getattr(collectors, "_options", None)
    if validator is None:
        return {"options_checked": False, "options_skip_reason": "collectors exposes no option validator"}
    problems = []
    for server in cfg["servers"]:
        try:
            validator(server["engine"], dict(server["options"]))
        except Exception as exc:
            problems.append({"server_id": server["server_id"], "error": engine.sanitize_text(exc)[:200]})
        # [FullScan3x B2-D09] 수집 옵션 max_bytes 가 스냅샷 저장 상한을 넘으면 수집은 성공해도 저장 단계에서
        #   매일 StorageError 로 실패해 기준선을 영구히 못 얻는다. 배포 전(validate-config)에 드러낸다.
        try:
            from .runtime import MAX_SNAPSHOT_BYTES
            _mb = (server.get("options") or {}).get("max_bytes")
            if isinstance(_mb, int) and _mb > MAX_SNAPSHOT_BYTES:
                problems.append({"server_id": server["server_id"],
                                 "error": f"options.max_bytes({_mb}) exceeds snapshot store limit "
                                          f"({MAX_SNAPSHOT_BYTES}); capture would succeed but storage fails daily"})
        except Exception:
            pass
    out = {"options_checked": True, "option_errors": problems}
    if problems:
        out["valid"] = False
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m daily.service")
    parser.add_argument("command", nargs="?", default="run", choices=("run", "validate-config"))
    parser.add_argument("--config", default="/config")
    parser.add_argument("--validate", action="store_true")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    validating = args.validate or args.command == "validate-config"
    try:
        cfg = load(args.config)
    except Exception as exc:
        if validating:
            # Explicit local operator action: the detail (including the offending YAML line) is the
            # point of the command and stays on that operator's terminal.
            raise
        # Service start-up: a parser error quotes the offending source line, so only the type leaves.
        raise SystemExit(f"ai-daily.yaml could not be loaded ({type(exc).__name__}); "
                         f"run 'validate-config' locally to see the detail") from None
    if validating:
        report = summary(cfg)
        report.update(check_collector_options(cfg))
        print(json.dumps(report, ensure_ascii=False))
        return 0 if report["valid"] else 2
    if not cfg["enabled"] or not active_servers(cfg):
        raise SystemExit("ai-daily.yaml is disabled or has no enabled server; set explicit targets, "
                         "run_at and timezone first")
    check_env(cfg)
    state_dir = Path(os.environ.get("DAILY_STATE_DIR", "/state"))
    import fcntl
    lockfile = (state_dir / "process.lock").open("a")
    fcntl.flock(lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
    service, store = build(cfg, state_dir)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    try:
        while not stop.is_set():
            # [FullScan3x B2-D18] 설정 '변경 감지'(정상 — 통제된 재시작 유도)와 '리로드 실패'(YAML/검증 오류)를
            #   분리한다. 과거엔 변경 감지의 ValueError 가 아래 generic except 에 잡혀 daily_config_invalid
            #   (원인과 다른 오보)로 통지되고 validate-config 를 돌려도 유효해 원인 파악이 지체됐다.
            config_changed = False
            try:
                reloaded = load(args.config)
                config_changed = (reloaded != cfg)
            except Exception as exc:
                log.error("daily config reload failed; capture paused (%s)", type(exc).__name__)
                for server in active_servers(cfg):
                    # Type only: a YAML parser error quotes the offending source line, which can be
                    # any value an operator put in the file. No pattern scrub can promise otherwise.
                    service.warn(server, "daily_config_invalid",
                                 f"configuration reload failed ({type(exc).__name__}); "
                                 f"capture paused, run validate-config to see the detail locally")
                    # Drain anyway: the alert about the broken config must leave while capture is paused.
                    try:
                        service.drain(server)
                    except Exception as exc:
                        log.error("daily outbox drain failed for %s (%s)",
                                  server["server_id"], type(exc).__name__)
                stop.wait(cfg["poll_seconds"])
                continue
            if config_changed:
                # 정상적인 설정 변경: 통제된 재시작을 유도하는 별도 kind 로 통지(오류 아님).
                for server in active_servers(cfg):
                    service.warn(server, "daily_config_changed",
                                 "daily configuration changed on disk; a controlled restart is required to apply it")
                    try:
                        service.drain(server)
                    except Exception as exc:
                        log.error("daily outbox drain failed for %s (%s)", server["server_id"], type(exc).__name__)
                stop.set()
                break
            service.tick()
            (state_dir / "heartbeat").write_text(str(time.time()), encoding="utf-8")
            if args.once:
                break
            stop.wait(cfg["poll_seconds"])
    finally:
        store.close()
        lockfile.close()
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    raise SystemExit(main())
