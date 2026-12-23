"""Single-process SQLite journal on a persistent volume. Never use an ephemeral DB.
Network I/O is deliberately outside transactions. Unknown runtime outcomes are blocked
until an operator reconciles them; they are never retried automatically.
"""
import json
import sqlite3
import threading
from pathlib import Path
from contextlib import contextmanager


def _requeue_ids_sql(count):
    """고정 UPDATE 문 + IN 의 ? 자리 표시자 count 개. id 값은 실행할 때 바인딩한다."""
    marks = ",".join("?" for _ in range(int(count)))
    return "".join(("UPDATE outbox SET status='pending', attempts=0, next_at=? ",
                    "WHERE server=? AND status='exhausted' AND id IN (", marks, ")"))


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS state (server TEXT PRIMARY KEY, body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS reports (
          id INTEGER PRIMARY KEY AUTOINCREMENT, server TEXT NOT NULL,
          created REAL NOT NULL, status TEXT NOT NULL, body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS notices (
          id INTEGER PRIMARY KEY AUTOINCREMENT, server TEXT NOT NULL,
          created REAL NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL, body TEXT NOT NULL);
        -- [N-02/R-02] 영속 발송 대기열(outbox). 중요 알림(MAX 경보·분석 변경·복구)을 발송 전에
        --   먼저 저장하고, drain 이 재시도한다. 발송 성공 전까지 보존되므로, 발행 실패 후 수치가
        --   정상화돼도 과거 알림이 유실되지 않고 재전송된다. notices 테이블은 감사 로그(기록 전용),
        --   outbox 는 실제 재전송 큐로 역할을 분리한다.
        CREATE TABLE IF NOT EXISTS outbox (
          id INTEGER PRIMARY KEY AUTOINCREMENT, server TEXT NOT NULL,
          kind TEXT NOT NULL, created REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
          next_at REAL NOT NULL, status TEXT NOT NULL DEFAULT 'pending', body TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS outbox_pending ON outbox (server, status, next_at);
        """)

    @contextmanager
    def transaction(self, server):
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                row = self.db.execute("SELECT body FROM state WHERE server=?", (server,)).fetchone()
                state = json.loads(row[0]) if row else {
                    "cursor": None, "history": {}, "cooldowns": {}, "notices": {},
                    "pending": None, "active": None, "blocked": False,
                    "report_fingerprint": None,
                    # [FullScan3x F3] 영구·결정론적 거부(정책/대상/설정)로 skip 된 뒤 재분석을 억제할 시각(epoch).
                    #   begin 이 reasons·deep 양 경로 모두에서 이 값을 검사해 deep 핫루프를 막는다.
                    "policy_blocked_until": 0,
                    # [R-02] 직전 분석에 findings 가 있었는지. 문제→정상 전환 시 복구 알림 트리거.
                    "last_had_findings": False}
                yield state
                self.db.execute("INSERT OR REPLACE INTO state VALUES (?,?)",
                                (server, json.dumps(state, allow_nan=False)))
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    def read(self, server):
        with self.transaction(server) as state:
            return json.loads(json.dumps(state))

    def report(self, server, now, status, body):
        with self.lock:
            self.db.execute("INSERT INTO reports(server,created,status,body) VALUES (?,?,?,?)",
                            (server, now, status, json.dumps(body, allow_nan=False)))

    def notice(self, server, now, kind, status, body):
        with self.lock:
            self.db.execute("INSERT INTO notices(server,created,kind,status,body) VALUES (?,?,?,?,?)",
                            (server, now, kind, status, json.dumps(body, allow_nan=False)))

    # ------------------------------------------------------------- outbox (N-02/R-02)
    def enqueue(self, server, kind, body, now):
        """중요 알림을 영속 대기열에 저장한다. 발송은 drain 이 담당한다."""
        with self.lock:
            self.db.execute(
                "INSERT INTO outbox(server,kind,created,attempts,next_at,status,body) "
                "VALUES (?,?,?,?,?, 'pending', ?)",
                (server, kind, now, 0, now, json.dumps(body, allow_nan=False)))

    def pending_outbox(self, server, now, limit=20):
        """발송 시각이 된 pending 알림을 오래된 순으로 반환한다."""
        with self.lock:
            rows = self.db.execute(
                "SELECT id,server,kind,created,attempts,next_at,status,body FROM outbox "
                "WHERE server=? AND status='pending' AND next_at<=? ORDER BY id LIMIT ?",
                (server, now, limit)).fetchall()
        return [{"id": r[0], "server": r[1], "kind": r[2], "created": r[3],
                 "attempts": r[4], "next_at": r[5], "status": r[6], "body": json.loads(r[7])}
                for r in rows]

    def settle_outbox(self, outbox_id, status, now, attempts=None, next_at=None):
        """발송 결과를 반영한다. 실패면 pending 유지(재시도), 성공/소진이면 종료 상태."""
        with self.lock:
            self.db.execute(
                "UPDATE outbox SET status=?, attempts=COALESCE(?,attempts), next_at=COALESCE(?,next_at) WHERE id=?",
                (status, attempts, next_at, outbox_id))

    def outbox_rows(self, server, status=None):
        with self.lock:
            if status:
                return self.db.execute("SELECT id,kind,status,attempts FROM outbox WHERE server=? AND status=? ORDER BY id",
                                       (server, status)).fetchall()
            return self.db.execute("SELECT id,kind,status,attempts FROM outbox WHERE server=? ORDER BY id", (server,)).fetchall()

    def requeue_outbox(self, server, now, ids=None):
        """[AI-R02] 소진(exhausted)된 알림을 운영자가 재처리하도록 pending 으로 되돌린다.
        attempts 를 0 으로 리셋하고 즉시 발송 대상(next_at=now)으로 만든다. ids 가 주어지면 그 건만,
        없으면 해당 서버의 모든 exhausted 를 재활성화한다. 재활성된 건수를 반환한다."""
        with self.lock:
            if ids:
                q = _requeue_ids_sql(len(ids))
                cur = self.db.execute(q, (now, server, *ids))
            else:
                cur = self.db.execute(
                    "UPDATE outbox SET status='pending', attempts=0, next_at=? WHERE server=? AND status='exhausted'",
                    (now, server))
            return cur.rowcount

    def recover(self):
        with self.lock:
            servers = [r[0] for r in self.db.execute("SELECT server FROM state")]
        recovered = []
        for server in servers:
            with self.transaction(server) as state:
                if state["active"]:
                    state["blocked"] = True
                    recovered.append(server)
        return recovered

    def close(self):
        self.db.close()
