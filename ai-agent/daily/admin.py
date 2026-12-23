"""Offline reconciliation for daily runs. Stop the service before changing a run's phase.

Nothing here reads a database, calls AWS, or deletes evidence: it shows the journal and, on an
explicit acknowledgement, re-opens one recorded day for recapture or for republishing the
notices that are already stored. Missed days are never fabricated from current values.
"""
import argparse
import json
import time
from pathlib import Path

from .store import Store


def inspect(store, server):
    return {"server_id": server, "state": store.read(server),
            "open_runs": [{key: run[key] for key in
                           ("target_date", "phase", "owner", "lease_expires", "updated")}
                          for run in store.open_runs(server)],
            "outbox": [{key: row[key] for key in
                        ("id", "target_date", "kind", "status", "attempts", "next_at")}
                       for row in store.outbox_rows(server)],
            "snapshots": store.list_snapshots(server)}


def reopen(store, server, target_date, acknowledged, now=None):
    if not acknowledged:
        raise ValueError("confirm the daily service is stopped (--ack-service-stopped) before reopening a run")
    store.operator_reset(server, target_date, "claimed", now if now is not None else time.time())


def retry_notices(store, server, acknowledged, now=None):
    """Re-arm exhausted notices so the running service republishes them. No recapture, no AWS call."""
    if not acknowledged:
        raise ValueError("confirm the daily service is stopped (--ack-service-stopped) before re-arming notices")
    return store.retry_notices(server, now if now is not None else time.time())


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m daily.admin")
    parser.add_argument("--state", default="/state")
    parser.add_argument("--server", required=True)
    parser.add_argument("--target-date")
    parser.add_argument("--reopen-recapture", action="store_true")
    parser.add_argument("--retry-notices", action="store_true")
    parser.add_argument("--ack-service-stopped", action="store_true")
    args = parser.parse_args(argv)
    import fcntl
    lock = (Path(args.state) / "process.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    store = Store(Path(args.state) / "daily.db")
    try:
        if args.reopen_recapture:
            if not args.target_date:
                raise SystemExit("--target-date is required with --reopen-recapture")
            reopen(store, args.server, args.target_date, args.ack_service_stopped)
        if args.retry_notices:
            retry_notices(store, args.server, args.ack_service_stopped)
        print(json.dumps(inspect(store, args.server), indent=2, ensure_ascii=False, default=str))
    finally:
        store.close()
        lock.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
