"""Grouped daily parameter/schema runner (python -m daily.reporting_service).

Separate from the legacy per-server daily.service and refuses to run while ai-daily.yaml is
enabled. Each tick re-reads the persisted daily-reporting.yaml, so a console save is picked up
without a restart; an invalid, disabled or conflicting file pauses the runner before any AWS
client is created. ``run`` started in that state (or with a file that does not validate) waits
instead of exiting, because the installer deploys it disabled and the central console turns it on
later: it re-reads the files every POLL_SECONDS, keeps /state/heartbeat fresh and records why it
waits in /state/runner-status.json. ``once`` and ``validate`` keep their exit codes.

Per local date D (configured timezone):
  [collection_time, report_time)  units are created for every collected target and captured;
                                  failures retry with bounded backoff inside the window.
  report_time (deadline)          unfinished units become missed/failed with real times, one
                                  report per enabled recipient group is composed into the
                                  durable (group, date) outbox, then published.
Units: node:<id> = applied parameters of that node, keyed by the node's actual identity;
schema:<id> = schema of the group's verified primary (primary_only) or its one node
(standalone), keyed by group + engine + database + schema-shaping options.
Starting after the deadline does not capture late for D: the day is reported as missed.
"""
import argparse
import hashlib
import json
import logging
import os
import re
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import engine
from . import reporting_config as rc
from .config import DEFAULT_SENSITIVE_PATTERNS
from .reporting_mail import compose, group_fingerprint
from .reporting_sns import PublishRejected, PublishUncertain
from .reporting_store import UNIT_TERMINAL, Store

log = logging.getLogger(__name__)
MAX_CAPTURE_ATTEMPTS = 4
RETRY_SECONDS = 300
MAX_PUBLISH_ATTEMPTS = 3
PUBLISH_RETRY_SECONDS = 600
BLOCKED_RECHECK_SECONDS = 3600
MAX_DELETES_PER_TICK = 50
MAX_CHANGES_PER_SCOPE = 200
POLL_SECONDS = 60
LEGACY_FILENAME = "ai-daily.yaml"
STATUS_FILENAME = "runner-status.json"
NOT_COLLECTED_PREFIX = "not_collected: component="
PERMANENT_CAPTURE_ERRORS = ("ScopedCaptureUnsupported", "CaptureConfigError", "SnapshotError")
ATTENTION_STATES = {"incomplete_current", "incomplete_baseline", "missing_scope", "baseline_gap",
                    "baseline_unreadable", "new_scope"}


class _Deferred(RuntimeError):
    def __init__(self, reason, evidence):
        super().__init__(reason)
        self.evidence = evidence


def legacy_conflict(config_dir, legacy_path=None):
    """Fail closed: a missing or unreadable legacy file counts as possibly enabled."""
    base = Path(config_dir)
    if not base.is_dir():
        base = base.parent  # --config may name the YAML file itself
    path = Path(legacy_path) if legacy_path else base / LEGACY_FILENAME
    if not path.exists():
        return (f"{path.name} was not found; cannot prove the legacy daily runner is disabled "
                "(mount it with enabled: false, or pass --legacy-config)")
    try:
        document = rc.parse_yaml(path.read_text(encoding="utf-8"))
    except Exception:
        return f"{path.name} could not be read; cannot prove the legacy daily runner is disabled"
    if not isinstance(document, dict) or document.get("enabled") is not False:
        return f"{path.name} is enabled (or not explicitly disabled); disable daily.service first"
    return None


def _hhmm_epoch(day, hhmm, zone):
    return engine.due_epoch(day, hhmm, zone)


def _iso(epoch, zone):
    return datetime.fromtimestamp(epoch, timezone.utc).astimezone(zone).isoformat(timespec="seconds")


def history_key(kind, item, identity=None):
    if kind == "node":
        return f"param|{item['id']}|{item['engine']}|{identity}"
    shape = hashlib.sha256(json.dumps(item["_shape"], sort_keys=True).encode()).hexdigest()[:16]
    return f"schema|{item['id']}|{item['engine']}|{item['database']}|{shape}"


NODE_LABEL_KEYS = ("name", "unavailable_reason", "accessible", "parameters_enabled")
GROUP_LABEL_KEYS = ("name", "enabled", "_shape")
NOT_OBSERVABLE_PREFIX = "<not_observable:"


def _node_material(node):
    return {key: value for key, value in node.items() if key not in NODE_LABEL_KEYS}


def target_fingerprint(target):
    """What the collected data depends on (connection, engine, database, members, options), not labels."""
    if target is None:
        return None
    if target["kind"] == "node":
        material = _node_material(target["item"])
    else:
        material = {"group": {k: v for k, v in target["item"].items() if k not in GROUP_LABEL_KEYS},
                    "members": [_node_material(node) for node in target["members"]]}
    return hashlib.sha256(json.dumps(material, sort_keys=True, default=str).encode()).hexdigest()[:24]


def _local_time(text, zone):
    try:
        return datetime.fromisoformat(str(text)).astimezone(zone).isoformat(timespec="seconds")
    except (TypeError, ValueError):
        return None


def _not_observable(value):
    return isinstance(value, str) and value.startswith(NOT_OBSERVABLE_PREFIX)


def _error_name(exc):
    return type(exc).__name__


def _attention(code, detail, current=None):
    return {"status": "attention", "scopes": [], "current": current or {},
            "flags": [{"code": code, "detail": detail}]}


def default_capture(node, component, *, require_primary=False):
    from .scoped_capture import capture_component
    return capture_component(node, component, require_primary=require_primary)


def default_probe(node):
    from .scoped_capture import probe_node
    return probe_node(node)


class Service:
    """Injection points: store, snapshots (SnapshotStore-like), sns (SnsGateway-like), capture, probe, clock."""

    def __init__(self, store, snapshots, sns, capture=None, probe=None, clock=time.time):
        self.store, self.snapshots, self.sns = store, snapshots, sns
        self.capture, self.probe = capture or default_capture, probe or default_probe
        self.clock = clock
        self.zone = timezone.utc
        self.redactor = engine.Redactor([re.compile(p) for p in DEFAULT_SENSITIVE_PATTERNS], [], 256)

    @staticmethod
    def targets(cfg):
        nodes = {node["id"]: node for node in cfg["nodes"]}
        out = {}
        for node in cfg["nodes"]:
            if node["parameters_enabled"]:
                out[f"node:{node['id']}"] = {"kind": "node", "item": node, "label": node["name"]}
        for group in cfg["schema_groups"]:
            if group["enabled"]:
                members = [nodes[node_id] for node_id in group["node_ids"]]
                shape = {key: members[0]["options"].get(key) for key in rc.SCHEMA_SHAPING_OPTIONS}
                out[f"schema:{group['id']}"] = {"kind": "schema", "label": group["name"],
                                                "item": dict(group, _shape=shape), "members": members}
        return out

    # ------------------------------------------------------------------ capture
    def _elect(self, target):
        """Unique verified primary among accessible members, or a reason to defer."""
        candidates = [node for node in target["members"] if node["accessible"]]
        probes = []
        for node in candidates:
            try:
                result = self.probe(node) or {}
            except Exception as exc:
                result = {"role": "unknown", "identity": None, "limitations": [f"probe failed ({_error_name(exc)})"]}
            probes.append({"node_id": node["id"], "role": result.get("role") or "unknown",
                           "identity": result.get("identity"),
                           "limitations": [engine.sanitize_text(x) for x in (result.get("limitations") or [])][:5]})
        evidence = {"probes": probes,
                    "not_probed_inaccessible": [n["id"] for n in target["members"] if not n["accessible"]]}
        primaries = [item for item in probes if item["role"] == "primary"]
        unclear = [item for item in probes if item["role"] not in ("primary", "secondary") or not item["identity"]]
        if len(primaries) != 1 or unclear:
            return None, evidence, (f"primary election ambiguous: {len(primaries)} primary, "
                                    f"{len(unclear)} unknown/failed probe(s)")
        identities = [item["identity"] for item in probes]
        if len(set(identities)) != len(identities):
            return None, evidence, "two members reported the same identity; topology is ambiguous"
        chosen = next(node for node in candidates if node["id"] == primaries[0]["node_id"])
        return (chosen, primaries[0]["identity"]), evidence, None

    def _capture(self, target):
        if target["kind"] == "node":
            result = self.capture(target["item"], "parameters", require_primary=False)
            if not result.get("identity"):
                raise RuntimeError("identity_unknown: the node did not report a stable identity")
            return dict(result, node_id=target["item"]["id"]), {}
        group = target["item"]
        if group["mode"] == "standalone":
            node = target["members"][0]
            return dict(self.capture(node, "schema", require_primary=False), node_id=node["id"]), {}
        elected, evidence, reason = self._elect(target)
        if elected is None:
            raise _Deferred(reason, evidence)
        node, identity = elected
        result = self.capture(node, "schema", require_primary=True)
        if result.get("role") != "primary" or result.get("identity") != identity:
            raise _Deferred("primary identity changed between election and capture", evidence)
        return dict(result, node_id=node["id"]), evidence

    @staticmethod
    def _filtered(snapshot, kind):
        """Keep only this component's scopes; an intentional 'not_collected: component=' is not a failure."""
        coverage = {}
        for scope, item in snapshot["coverage"].items():
            if (scope == engine.PARAMETER_SCOPE) != (kind == "node"):
                continue
            if not item["complete"] and str(item.get("error", "")).startswith(NOT_COLLECTED_PREFIX):
                continue
            coverage[scope] = item
        objects = {} if kind == "node" else {key: entry for key, entry in snapshot["objects"].items()
                                             if entry["scope"] in coverage}
        return {**snapshot, "coverage": coverage, "objects": objects,
                "parameters": snapshot["parameters"] if kind == "node" else {}}

    def run_capture(self, unit, target_date, target, row, deadline):
        now = self.clock()
        if now >= deadline:
            return False  # an earlier capture in this tick ran past the deadline; closure reports it
        attempts = row["attempts"] + 1
        try:
            result, evidence = self._capture(target)
            snapshot = engine.validate_snapshot(result.get("snapshot"), target["item"]["engine"])
            stored = self.snapshots.put(unit.replace(":", "-"), target_date, f"{unit}-{attempts}-{uuid.uuid4().hex}", snapshot)
        except Exception as exc:
            name = _error_name(exc)
            if isinstance(exc, _Deferred):
                detail = {"class": "deferred", "detail": engine.sanitize_text(exc)}
            else:
                detail = engine.classify_error(exc)
            retry_at = now + RETRY_SECONDS * attempts
            final = name in PERMANENT_CAPTURE_ERRORS or attempts >= MAX_CAPTURE_ATTEMPTS or retry_at >= deadline
            self.store.update_unit(
                unit, target_date, "failed" if final else "pending", now, attempts=attempts, next_at=retry_at,
                body={"last_error": dict(detail, type=name, attempt=attempts, at=now),
                      "election": getattr(exc, "evidence", {})},
                journal=[("capture_failed", unit, {"date": target_date, "attempt": attempts,
                                                   "class": detail["class"], "type": name})])
            return False
        current = {"key": stored["key"], "digest": stored["digest"], "captured_at": snapshot["captured_at"],
                   "captured_at_local": _local_time(snapshot["captured_at"], self.zone),
                   "identity": result.get("identity"), "role": result.get("role"), "node_id": result.get("node_id"),
                   "limitations": [engine.sanitize_text(x) for x in (result.get("limitations") or [])][:10]}
        finished = self.clock()
        if finished >= deadline:
            # Indexed for retention only: a capture that ends after the report deadline is neither a
            # baseline nor a result for this date.
            self.store.update_unit(unit, target_date, "failed", finished, attempts=attempts, snapshot=stored,
                                   body={"current": current, "election": evidence, "result": _attention(
                                       "captured_after_deadline",
                                       f"capture finished at {_iso(finished, self.zone)}, after the report deadline "
                                       f"{_iso(deadline, self.zone)}; not used as a baseline", current)},
                                   journal=[("captured_after_deadline", unit, {"date": target_date})])
            return False
        self.store.update_unit(unit, target_date, "captured", now, attempts=attempts,
                               body={"current": current, "election": evidence}, snapshot=stored,
                               journal=[("captured", unit, {"date": target_date, "key": stored["key"]})])
        return True

    # ------------------------------------------------------------------ compare
    def _scope_rows(self, result, history, unreadable, established):
        scopes = []
        for item in result["compared"]:
            ref = history["scopes"][item["scope"]]
            section = result["scopes"][item["scope"]]
            scopes.append({"scope": item["scope"], "state": "compared", "baseline_date": ref["date"],
                           "baseline_captured_at": ref.get("captured_at"),
                           "baseline_captured_at_local": ref.get("captured_at_local"),
                           "changes": {k: section[k] for k in ("added", "removed", "changed", "omitted_count")}})
        for item in result["skipped"]:
            scope, reason = item["scope"], item["reason"]
            if reason == "no_baseline":
                if scope in unreadable:
                    state, detail = "baseline_unreadable", "baseline object unreadable; a new baseline starts"
                elif scope in history["gaps"]:
                    gap = history["gaps"][scope]
                    state = "baseline_gap"
                    detail = f"baseline {gap.get('baseline_date')} {gap.get('reason')}; a new baseline starts"
                elif established:
                    state, detail = "new_scope", "scope appeared on an established target; baseline started"
                else:
                    state, detail = "first_baseline", "first capture stored as baseline"
            elif reason == "scope_absent_from_current":
                state = "missing_scope"
                detail = f"absent from today's capture; baseline {item.get('baseline_date')} kept (not a deletion)"
            else:
                state, detail = reason, item.get("error") or f"baseline {item.get('baseline_date')}"
            scopes.append({"scope": scope, "state": state, "detail": detail})
        return scopes

    def _observability(self, result, snapshot, baselines):
        """A '<not_observable:...>' placeholder is not an applied value: never report it as a change."""
        section = result["scopes"].get(engine.PARAMETER_SCOPE)
        reference = baselines.get(engine.PARAMETER_SCOPE)
        if not section or not reference:
            return []
        before, after = reference["snapshot"]["parameters"], snapshot["parameters"]
        moved = []
        for label in ("added", "removed", "changed"):
            kept = []
            for entry in section.get(label) or []:
                name = entry.get("name")
                if _not_observable(before.get(name)) or _not_observable(after.get(name)):
                    moved.append(name)
                else:
                    kept.append(entry)
            section[label] = kept
        if not moved:
            return []
        section["has_changes"] = bool(section["added"] or section["removed"] or section["changed"]
                                      or section.get("omitted_count"))
        names = ", ".join(engine.sanitize_text(name, 80) for name in sorted(moved)[:20])
        return [{"code": "parameter_observability_changed",
                 "detail": f"{len(moved)} parameter(s) switched between an observed value and a "
                           f"not-observable placeholder; no value change is claimed and the new capture "
                           f"becomes the baseline: {names}"}]

    def run_compare(self, unit, target_date, target, row):
        now = self.clock()
        current, kind, item = row["body"]["current"], target["kind"], target["item"]
        fingerprint = target_fingerprint(target)
        hkey = history_key(kind, item, current.get("identity"))
        history = self.store.history(hkey) or {"scopes": {}, "gaps": {}, "created": target_date}
        try:
            snapshot = self._filtered(engine.validate_snapshot(
                self.snapshots.get(current["key"], current["digest"]), item["engine"]), kind)
        except Exception as exc:
            detail = engine.classify_error(exc)
            self.store.update_unit(unit, target_date, "failed", now,
                                   body={"result": _attention("stored_snapshot_unreadable", detail["detail"], current)},
                                   journal=[("compare_failed", unit, {"date": target_date, "class": detail["class"]})])
            return
        flags, baselines, unreadable = [], {}, set()
        if history.get("target_fp") not in (None, fingerprint) and history["scopes"]:
            # Connection/engine/database/membership changed: the old baseline may be another server.
            for scope, ref in history["scopes"].items():
                history["gaps"][scope] = {"reason": "target_config_changed", "baseline_date": ref["date"]}
            history["scopes"] = {}
            flags.append({"code": "target_config_changed",
                          "detail": "target connection/engine/database/membership changed since the baseline; "
                                    "not compared, a new baseline starts"})
        history["target_fp"] = fingerprint
        parameters = snapshot["coverage"].get(engine.PARAMETER_SCOPE)
        if kind == "node" and parameters and parameters["complete"] and not snapshot["parameters"]:
            # Decided before comparison: an empty set would otherwise read as every parameter removed.
            snapshot["coverage"][engine.PARAMETER_SCOPE] = {
                "complete": False, "error": "empty_parameters: an empty parameter set cannot be proven complete"}
            flags.append({"code": "empty_parameters", "detail": "an empty parameter set cannot be proven complete"})
        for scope, ref in history["scopes"].items():
            try:
                baselines[scope] = {"date": ref["date"], "snapshot": engine.validate_snapshot(
                    self.snapshots.get(ref["key"], ref["digest"]), item["engine"])}
            except Exception as exc:
                unreadable.add(scope)
                flags.append({"code": "baseline_unreadable",
                              "detail": f"{scope}: {engine.classify_error(exc)['class']}"})
        # An unreadable baseline is neither compared nor counted as absent from today's capture.
        result = engine.compare(snapshot, baselines, self.redactor, MAX_CHANGES_PER_SCOPE)
        from .reporting_schema import detail_changes
        result = detail_changes(result, snapshot, baselines, self.redactor, MAX_CHANGES_PER_SCOPE)
        if kind == "node":
            flags.extend(self._observability(result, snapshot, baselines))
        result["skipped"] = [s if s["scope"] not in unreadable else dict(s, reason="no_baseline")
                             for s in result["skipped"]]
        for scope in unreadable - set(snapshot["coverage"]):
            result["skipped"].append({"scope": scope, "reason": "scope_absent_from_current"})
        established = bool(history["scopes"]) or bool(history["gaps"])
        scopes = self._scope_rows(result, history, unreadable, established)
        if not snapshot["coverage"]:
            flags.append({"code": "no_scope_reported", "detail": "the capture reported no scope for this component"})
        complete = [s for s, entry in snapshot["coverage"].items() if entry["complete"]]
        if kind == "node":
            previous = self.store.identity(item["id"])
            if previous and previous != current["identity"]:
                flags.append({"code": "identity_changed",
                              "detail": "node identity differs from the previous capture; compared only with "
                                        "this identity's own history"})
        changed = any(any((s.get("changes") or {}).get(k) for k in ("added", "removed", "changed", "omitted_count"))
                      for s in scopes)
        if flags or any(s["state"] in ATTENTION_STATES for s in scopes) or not scopes:
            status = "attention"
        elif changed:
            status = "changed"
        elif all(s["state"] == "first_baseline" for s in scopes):
            status = "first_baseline"
        elif all(s["state"] in ("compared", "first_baseline") for s in scopes):
            status = "no_change"
        else:
            status = "attention"
        reference = {"date": target_date, "key": current["key"], "digest": current["digest"],
                     "captured_at": current["captured_at"], "captured_at_local": current.get("captured_at_local")}
        for scope in complete:
            history["scopes"][scope] = reference
            history["gaps"].pop(scope, None)
        outcome = {"status": status, "flags": flags, "scopes": scopes, "current": current,
                   "history_key": hkey, "limitations": current.get("limitations", [])}
        self.store.update_unit(unit, target_date, "done", now, body={"result": outcome}, history=(hkey, history),
                               identity=(item["id"], current["identity"]) if kind == "node" else None,
                               journal=[("compared", unit, {"date": target_date, "status": status,
                                                            "baselines_advanced": complete})])

    # ------------------------------------------------------------------ days
    def _close_pending(self, unit, target_date, row, reason):
        last = row["body"].get("last_error")
        if last:
            code, phase = "capture_failed_at_deadline", "failed"
            detail = f"{last['class']}: {last['detail']} (after {row['attempts']} attempt(s))"
        else:
            code, phase, detail = "missed", "missed", reason
        self.store.update_unit(unit, target_date, phase, self.clock(), body={"result": _attention(code, detail)},
                               journal=[(code, unit, {"date": target_date})])

    def _finish_failed(self, unit, target_date, row):
        """A failed unit always carries a result so the report can never show it as healthy."""
        if row["phase"] == "failed" and not row["body"].get("result"):
            last = row["body"].get("last_error") or {}
            self.store.update_unit(unit, target_date, "failed", self.clock(), body={"result": _attention(
                "capture_failed", f"{last.get('class')}: {last.get('detail')} (type {last.get('type')}, "
                                  f"{row['attempts']} attempt(s))")})

    def process_date(self, cfg, target_date, zone, now, today):
        day = datetime.fromisoformat(target_date).date()
        start = _hhmm_epoch(day, cfg["collection_time"], zone)
        deadline = _hhmm_epoch(day, cfg["report_time"], zone)
        if target_date == today and now < start:
            return
        targets = self.targets(cfg)
        in_window = target_date == today and now < deadline
        audience = {g["id"]: list(g["target_ids"]) for g in cfg["recipient_groups"] if g["enabled"]}
        if in_window:
            self.store.open_day(target_date, audience, now)
        for unit, target in targets.items():
            fingerprint = target_fingerprint(target)
            row = self.store.unit(unit, target_date)
            if row is None:
                if target_date != today:
                    continue
                row = self.store.ensure_unit(unit, target_date, target["kind"], now, body={"target_fp": fingerprint})
                if not in_window:
                    self._close_pending(unit, target_date, row,
                                        f"runner was not active during the collection window "
                                        f"{cfg['collection_time']}-{cfg['report_time']}; no late capture is "
                                        "filed under this date")
                    continue
            if row["body"].get("target_fp") != fingerprint:
                if not in_window:
                    # Too late to recollect: the old result is never shown under the new configuration.
                    self.store.update_unit(unit, target_date, row["phase"], now, body={
                        "target_fp": fingerprint, "superseded": {"target_fp": row["body"].get("target_fp"),
                                                                 "result": row["body"].get("result")},
                        "result": _attention("target_config_changed",
                                             "this target's connection/engine/database/membership changed after "
                                             "the capture and outside the collection window; the earlier result "
                                             "is not reported under the new configuration")},
                        journal=[("target_config_changed", unit, {"date": target_date, "recollect": False})])
                    continue
                self.store.update_unit(unit, target_date, "pending", now, attempts=0, next_at=0, body={
                    "target_fp": fingerprint, "current": None, "result": None, "last_error": None,
                    "superseded": {"phase": row["phase"], "target_fp": row["body"].get("target_fp")}},
                    journal=[("target_config_changed", unit, {"date": target_date, "recollect": True})])
                row = self.store.unit(unit, target_date)
            if row["phase"] == "pending" and target["kind"] == "node" and not target["item"]["accessible"]:
                self.store.update_unit(unit, target_date, "unavailable", now, body={"result": _attention(
                    "declared_unavailable", engine.sanitize_text(target["item"]["unavailable_reason"]))})
                continue
            if row["phase"] == "pending" and in_window and row["next_at"] <= now:
                self.run_capture(unit, target_date, target, row, deadline)
                row = self.store.unit(unit, target_date)
            if row["phase"] == "captured":
                self.run_compare(unit, target_date, target, row)
                row = self.store.unit(unit, target_date)
            if row["phase"] == "failed":
                self._finish_failed(unit, target_date, row)
        if in_window:
            return
        for row in self.store.units_on(target_date):
            if row["phase"] == "pending":
                self._close_pending(row["unit"], target_date, row, "collection deadline passed")
            elif row["phase"] == "captured":
                self.store.update_unit(row["unit"], target_date, "failed", self.clock(), body={"result": _attention(
                    "target_removed", "target removed from configuration before comparison",
                    row["body"].get("current"))})
        # A date that had an open window keeps the audience recorded then; a past date never had one
        # widened by today's configuration.
        audience = self.store.close_day(target_date, audience if target_date == today else {}, self.clock())
        self.compose_reports(cfg, target_date, zone, audience)

    def settled(self, target_date):
        """Closed day whose every audience group already has its outbox row: nothing left to do."""
        audience = self.store.audience(target_date)
        if audience is None or any(row["phase"] not in UNIT_TERMINAL for row in self.store.units_on(target_date)):
            return False
        return all(self.store.outbox(group_id, target_date) for group_id in audience)

    # ------------------------------------------------------------------ reports
    @staticmethod
    def scoped_group(group, audience):
        """The group as it may be reported for a closed date: never wider than at closure."""
        allowed = (audience or {}).get(group["id"])
        if allowed is None:
            return None
        return dict(group, target_ids=[t for t in group["target_ids"] if t in allowed])

    def entries_for(self, cfg, group, target_date):
        targets = self.targets(cfg)
        entries = []
        for target_id in group["target_ids"]:
            row = self.store.unit(target_id, target_date)
            target = targets.get(target_id)
            if row is None or row["phase"] not in UNIT_TERMINAL or not row["body"].get("result"):
                result = _attention("not_collected", "no completed result for this date (target added after the "
                                                     "collection window, or not collected)")
            elif row["body"].get("target_fp") != target_fingerprint(target):
                result = _attention("target_config_changed",
                                    "this target's connection/engine/database/membership was changed after the "
                                    "capture; the earlier result is not shown under the new configuration")
            else:
                result = row["body"]["result"]
            entries.append({"target": target_id, "label": (target or {}).get("label", target_id),
                            "result": result})
        return entries

    def composition_fingerprint(self, cfg, group):
        targets = self.targets(cfg)
        material = [group_fingerprint(group)] + [[t, target_fingerprint(targets.get(t))] for t in group["target_ids"]]
        return hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()

    def _composition(self, cfg, group, target_date, zone):
        entries = self.entries_for(cfg, group, target_date)
        mail = compose(group, target_date, entries, cfg["timezone"], _iso(self.clock(), zone))
        detail = {"counts": mail["counts"], "bytes": mail["bytes"], "targets_omitted": mail["targets_omitted"],
                  "targets": [{"target": e["target"], "status": e["result"].get("status")} for e in entries]}
        return mail, detail

    def compose_reports(self, cfg, target_date, zone, audience):
        for group in cfg["recipient_groups"]:
            if not group["enabled"] or self.store.outbox(group["id"], target_date):
                continue
            scoped = self.scoped_group(group, audience)
            if scoped is None:
                continue  # not a recipient of this date when it closed; no historical report
            mail, detail = self._composition(cfg, scoped, target_date, zone)
            self.store.create_outbox(group["id"], target_date, "pending" if mail["send"] else "suppressed",
                                     self.composition_fingerprint(cfg, scoped), mail["subject"],
                                     mail["message"] if mail["send"] else "", detail, self.clock())

    def publish(self, cfg, zone):
        now = self.clock()
        groups = {group["id"]: group for group in cfg["recipient_groups"]}
        for row in self.store.outbox_rows(("publishing",)):
            # Only a crash leaves this state: the request may have reached SNS.
            self.store.set_outbox(row["group_id"], row["target_date"], "uncertain", now, expect=("publishing",),
                                  detail=dict(row["detail"], uncertain="process stopped during publish"))
        open_states = ("pending", "retry", "blocked")
        for row in self.store.outbox_rows(open_states):
            if row["next_at"] > now:
                continue
            key = (row["group_id"], row["target_date"])
            group = groups.get(row["group_id"])
            if group is None or not group["enabled"]:
                self.store.set_outbox(*key, "cancelled", now, expect=open_states,
                                      detail=dict(row["detail"], cancelled="recipient group removed or disabled"))
                continue
            scoped = self.scoped_group(group, self.store.audience(row["target_date"]))
            if scoped is None:
                self.store.set_outbox(*key, "cancelled", now, expect=open_states,
                                      detail=dict(row["detail"], cancelled="no recorded audience for this date"))
                continue
            fingerprint = self.composition_fingerprint(cfg, scoped)
            if fingerprint != row["fingerprint"]:
                # Recipient/target/connection edit before delivery: rebuild within the audience recorded
                # at closure, so earlier content never reaches a changed audience or a relabelled target.
                mail, detail = self._composition(cfg, scoped, row["target_date"], zone)
                detail["recomposed"] = True
                if not mail["send"]:
                    self.store.set_outbox(*key, "suppressed", now, expect=open_states, fingerprint=fingerprint,
                                          subject=mail["subject"], message="", detail=detail)
                    continue
                self.store.set_outbox(*key, row["status"], now, expect=(row["status"],), fingerprint=fingerprint,
                                      subject=mail["subject"], message=mail["message"], detail=detail)
                row = self.store.outbox(*key)
            try:
                check = self.sns.verify(group)
            except Exception as exc:
                check = {"ok": False, "problems": [f"verification_failed:{_error_name(exc)}"]}
            if not check.get("ok"):
                self.store.set_outbox(*key, "blocked", now, expect=open_states, next_at=now + BLOCKED_RECHECK_SECONDS,
                                      detail=dict(row["detail"], blocked=check.get("problems")))
                continue
            if not self.store.set_outbox(*key, "publishing", now, expect=open_states):
                continue
            attempts = row["attempts"] + 1
            try:
                message_id = self.sns.publish(group["topic_arn"], row["subject"], row["message"])
            except PublishRejected as exc:
                final = attempts >= MAX_PUBLISH_ATTEMPTS
                self.store.set_outbox(*key, "failed" if final else "retry", self.clock(), expect=("publishing",),
                                      attempts=attempts, next_at=self.clock() + PUBLISH_RETRY_SECONDS * attempts,
                                      detail=dict(row["detail"], rejected=exc.code))
                continue
            except Exception as exc:
                cause = exc.cause if isinstance(exc, PublishUncertain) else _error_name(exc)
                self.store.set_outbox(*key, "uncertain", self.clock(), expect=("publishing",), attempts=attempts,
                                      detail=dict(row["detail"], uncertain=cause))
                continue
            self.store.set_outbox(*key, "sent", self.clock(), expect=("publishing",), attempts=attempts,
                                  message_id=message_id)

    # ------------------------------------------------------------------ retention
    def retention(self, cfg, zone):
        """Bounded DeleteObject of indexed snapshots older than retention_days; baselines lost become gaps."""
        now = self.clock()
        cutoff = engine.retention_cutoff(now, zone, cfg["storage"]["retention_days"])
        candidates = self.store.snapshots_before(cutoff, MAX_DELETES_PER_TICK)
        histories = self.store.histories() if candidates else {}
        deleted = 0
        for record in candidates:
            try:
                self.snapshots.delete(record["key"])
            except Exception as exc:
                self.store.journal("retention_failed", record["key"], engine.classify_error(exc), now)
                break
            gaps = {}
            for key, body in histories.items():
                for scope, ref in list(body["scopes"].items()):
                    if ref["key"] == record["key"]:
                        body["scopes"].pop(scope)
                        body["gaps"][scope] = {"reason": "retention_expired", "baseline_date": ref["date"]}
                        gaps[key] = body
            self.store.forget_snapshot(record["key"], now, gaps)
            deleted += 1
        return deleted

    # ------------------------------------------------------------------ tick
    def tick(self, cfg):
        if not cfg["enabled"]:
            raise ValueError("daily reporting is disabled")
        zone = ZoneInfo(cfg["timezone"])
        now = self.clock()
        today = engine.local_date(now, zone).isoformat()
        self.zone = zone
        for target_date in self.store.unit_dates():
            if target_date < today and not self.settled(target_date):
                self.process_date(cfg, target_date, zone, now, today)
        self.process_date(cfg, today, zone, now, today)
        self.publish(cfg, zone)
        self.retention(cfg, zone)


# ---------------------------------------------------------------------- CLI
def build(cfg, state_dir, capture=None, probe=None, clock=time.time, s3_client=None, sns_client=None):
    from .reporting_sns import SnsGateway
    from .runtime import SnapshotStore

    def region(arn):
        parts = str(arn or "").split(":")
        return parts[3] if len(parts) > 3 and parts[3] else None
    storage = cfg["storage"]
    topics = {region(g["topic_arn"]) for g in cfg["recipient_groups"] if g["enabled"]}
    if len(topics) > 1:
        raise SystemExit("enabled recipient topics span several regions; one runner uses one SNS region")
    snapshots = SnapshotStore(storage["bucket"], storage["prefix"], storage["kms_key_arn"],
                              region(storage["kms_key_arn"]), client=s3_client)
    sns = SnsGateway(sns_client, topics.pop() if topics else None)
    store = Store(Path(state_dir) / "daily-reporting.db")
    return Service(store, snapshots, sns, capture=capture, probe=probe, clock=clock), store


class _Lock:
    """Single runner per state directory (the journal and outbox are single-writer)."""

    def __init__(self, path):
        self.handle = open(path, "a+")
        try:
            try:
                import fcntl
                fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except ImportError:
                import msvcrt
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            self.handle.close()
            raise SystemExit("another daily reporting runner holds the state lock")

    def close(self):
        self.handle.close()


def _load_checked(args):
    return rc.load(args.config), legacy_conflict(args.config, args.legacy_config)


def _mark(state_dir, state, reason=None):
    """Heartbeat plus a small status file; written atomically and never containing config values."""
    now = time.time()
    status = {"state": state, "reason": reason,
              "updated_at": datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    base = Path(state_dir)
    for name, text in ((STATUS_FILENAME, json.dumps(status, ensure_ascii=False) + "\n"), ("heartbeat", str(now))):
        partial = base / f".{name}.tmp"
        partial.write_text(text, encoding="utf-8")
        os.replace(partial, base / name)


def _wait_until_runnable(args, cfg, conflict, stop):
    """Wait without the state lock or any AWS client until the config is enabled and unopposed.

    The lock stays free so ``outbox resolve`` can still run while the runner is paused.
    Returns the loaded config, or None when stopped while waiting.
    """
    logged = None
    while True:
        if conflict is None and cfg is not None and cfg["enabled"]:
            return cfg
        reason = conflict or "daily-reporting.yaml is disabled"
        _mark(args.state, "waiting", reason)
        if reason != logged:
            log.info("daily reporting waiting: %s", reason)
            logged = reason
        if stop.wait(POLL_SECONDS):
            return None
        try:
            cfg, conflict = _load_checked(args)
        except ValueError as exc:
            cfg, conflict = None, f"daily-reporting.yaml is invalid: {str(exc)[:300]}"


def main(argv=None, *, factories=None):
    """``factories`` is for tests only: capture, probe, clock, s3_client, sns_client, stdout, stop."""
    factories = factories or {}
    parser = argparse.ArgumentParser(prog="python -m daily.reporting_service")
    parser.add_argument("command", choices=("validate", "once", "run", "subscriptions", "outbox"))
    parser.add_argument("action", nargs="?")
    parser.add_argument("--config", default=os.environ.get("DAILY_REPORTING_CONFIG", "/config"))
    parser.add_argument("--legacy-config", help="path of ai-daily.yaml when it is not beside --config")
    parser.add_argument("--state", default=os.environ.get("DAILY_REPORTING_STATE_DIR", "/state"))
    parser.add_argument("--group")
    parser.add_argument("--date")
    parser.add_argument("--resolution", choices=("sent", "retry", "abandon"))
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--ack-live-subscribe", action="store_true")
    parser.add_argument("--ack-manual-reconciliation", action="store_true")
    args = parser.parse_args(argv)
    out = factories.get("stdout", sys.stdout)

    def emit(payload):
        out.write(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n")

    if args.command == "outbox":
        return _outbox_command(args, emit)
    try:
        cfg, conflict = _load_checked(args)
    except ValueError as exc:
        if args.command != "run":
            emit({"valid": False, "error": str(exc)})
            return 2
        cfg, conflict = None, f"daily-reporting.yaml is invalid: {str(exc)[:300]}"
    if args.command == "validate":
        report = dict(rc.summary(cfg), legacy_conflict=conflict)
        if conflict and cfg["enabled"]:
            report["valid"] = False
        emit(report)
        return 0 if report["valid"] else 2
    waits = args.command == "run"
    if conflict and not waits:
        emit({"refused": conflict})
        return 3
    if args.command == "subscriptions":
        return _subscriptions_command(args, cfg, emit, factories)
    if not waits and not cfg["enabled"]:
        emit({"refused": "daily-reporting.yaml is disabled; nothing runs and no AWS client is created"})
        return 3
    Path(args.state).mkdir(parents=True, exist_ok=True)
    stop = factories.get("stop") or threading.Event()
    try:
        import signal
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
    except (ImportError, ValueError):
        pass
    if waits:
        cfg = _wait_until_runnable(args, cfg, conflict, stop)
        if cfg is None:
            return 0
    lock = _Lock(Path(args.state) / "daily-reporting.lock")
    service, store = build(cfg, args.state, factories.get("capture"), factories.get("probe"),
                           factories.get("clock", time.time), factories.get("s3_client"), factories.get("sns_client"))
    try:
        while True:
            service.tick(cfg)
            if args.command == "once":
                emit({"tick": "done", "outbox": [{k: r[k] for k in ("group_id", "target_date", "status")}
                                                for r in store.outbox_rows()]})
                return 0
            _mark(args.state, "running")
            while True:
                if stop.wait(POLL_SECONDS):
                    return 0
                try:
                    fresh, conflict = _load_checked(args)
                except ValueError:
                    log.error("daily-reporting.yaml reload failed; paused until it validates")
                    _mark(args.state, "paused", "daily-reporting.yaml is invalid")
                    continue
                if conflict or not fresh["enabled"]:
                    log.error("daily reporting paused (%s)", "legacy conflict" if conflict else "disabled")
                    _mark(args.state, "paused", conflict or "daily-reporting.yaml is disabled")
                    continue
                break
            def clients(c):
                return c["storage"], sorted(g["topic_arn"] for g in c["recipient_groups"] if g["enabled"])
            if clients(fresh) != clients(cfg):
                log.error("storage or topic set changed; exiting for a controlled restart with new clients")
                return 4
            cfg = fresh
    finally:
        store.close()
        lock.close()


def _subscriptions_command(args, cfg, emit, factories):
    from .reporting_sns import SnsGateway
    group = next((g for g in cfg["recipient_groups"] if g["id"] == args.group), None)
    if group is None or not group["topic_arn"] or args.action not in ("verify", "reconcile"):
        emit({"error": "usage: subscriptions verify|reconcile --group <id with a topic_arn>"})
        return 2
    gateway = SnsGateway(factories.get("sns_client"), group["topic_arn"].split(":")[3])
    if args.action == "verify":
        emit(gateway.verify(group))
        return 0
    try:
        emit(gateway.reconcile(group, execute=args.execute, acknowledged=args.ack_live_subscribe))
    except PermissionError as exc:
        emit({"refused": str(exc)})
        return 3
    return 0


def _outbox_command(args, emit):
    if args.action == "resolve":
        # Same lock as the runner: a manual resolution can never race a live publish.
        lock = _Lock(Path(args.state) / "daily-reporting.lock")
        try:
            return _outbox_rows(args, emit)
        finally:
            lock.close()
    return _outbox_rows(args, emit)


def _outbox_rows(args, emit):
    store = Store(Path(args.state) / "daily-reporting.db")
    try:
        if args.action in (None, "list"):
            emit([{k: row[k] for k in ("group_id", "target_date", "status", "attempts", "message_id", "detail")}
                  for row in store.outbox_rows()])
            return 0
        if args.action != "resolve" or not (args.group and args.date and args.resolution):
            emit({"error": "usage: outbox resolve --group G --date D --resolution sent|retry|abandon"})
            return 2
        if not args.ack_manual_reconciliation:
            emit({"refused": "stop the runner and check the SNS outcome first (--ack-manual-reconciliation)"})
            return 3
        status = {"sent": "sent", "retry": "retry", "abandon": "abandoned"}[args.resolution]
        changed = store.set_outbox(args.group, args.date, status, time.time(),
                                   expect=("uncertain", "failed", "blocked"), next_at=0)
        emit({"changed": changed, "status": status})
        return 0 if changed else 2
    finally:
        store.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    raise SystemExit(main())
