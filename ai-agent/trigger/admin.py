"""Offline reconciliation. Stop the service; verify remote runtime completion first."""
import argparse
import json
from pathlib import Path
import time
from .store import Store


def reconcile(store, server, job_id, acknowledged):
    if not acknowledged:
        raise ValueError("Remote runtime must be verified stopped before releasing a server")
    with store.transaction(server) as state:
        active = state["active"]
        if not state["blocked"] or not active or active["job_id"] != job_id:
            raise ValueError("Blocked job ID does not match; refusing to release")
        # Preserve evidence in reports within the same SQLite transaction.
        store.report(server, time.time(), "operator_reconciled", active)
        state["active"] = None
        state["blocked"] = False
        # Cooldowns and incoming pending work intentionally remain unchanged.


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--state", default="/state")
    p.add_argument("--server", required=True)
    p.add_argument("--job-id")
    p.add_argument("--ack-runtime-stopped", action="store_true")
    # [AI-R02] 소진(exhausted)된 알림을 운영자가 재처리하도록 pending 으로 되돌린다.
    #   점검시간 억제는 더 이상 attempts 를 소모하지 않지만, 실제 전송 실패로 소진된 건을 다시
    #   보내려면 이 명령을 쓴다. ids 미지정 시 해당 서버의 모든 exhausted 재활성.
    p.add_argument("--requeue-notices", action="store_true")
    p.add_argument("--notice-ids", help="comma-separated outbox ids; 생략 시 전체 exhausted")
    args = p.parse_args()
    import fcntl
    lock = (Path(args.state) / "process.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    store = Store(Path(args.state) / "trigger.db")
    try:
        if args.job_id:
            reconcile(store, args.server, args.job_id, args.ack_runtime_stopped)
        if args.requeue_notices:
            ids = [int(x) for x in args.notice_ids.split(",")] if args.notice_ids else None
            n = store.requeue_outbox(args.server, time.time(), ids)
            print(json.dumps({"requeued": n}))
        print(json.dumps(store.read(args.server), indent=2))
    finally:
        store.close()
        lock.close()


if __name__ == "__main__":
    main()
