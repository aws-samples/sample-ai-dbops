"""Single-process SQLite journal on a persistent volume. Never an ephemeral filesystem.

Ownership is durable: ``(server, target_date)`` is a primary key, so one local day can only
ever have one run row. A restart resumes that row from the phase it reached instead of
capturing again, and a crashed owner is taken over only after its lease expires.

``commit`` is the only state-changing entry point used by the pipeline: the run phase, the
server state (per-scope baselines), the snapshot index, the notice outbox and the audit report
all move in ONE ``BEGIN IMMEDIATE`` transaction. A crash therefore cannot advance a baseline
without also recording the phase and the notices that belong to it.

Snapshot bodies are never stored here; only the encrypted object key and its digest are.
"""
import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

ACTIVE_PHASES = ("claimed", "captured", "compared")
TERMINAL_PHASES = ("done", "failed")
DEFAULT_STATE = {"scope_baselines": {}, "last_success_date": None, "last_capture_date": None,
                 "notices": {}, "baseline_gap": {}}


def _sql(*fragments):
    """이 모듈의 고정 SQL 조각을 그대로 이어 붙인다. 조각에는 상수와 ? 자리 표시자만 있고 값은 언제나 바인딩한다."""
    return "".join(fragments)


def _placeholders(count):
    """IN (...) 에 넣을 ? 자리 표시자 count 개 ("?,?,?")."""
    return ",".join("?" for _ in range(int(count)))


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS state (server TEXT PRIMARY KEY, body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS runs (
          server TEXT NOT NULL, target_date TEXT NOT NULL, job_id TEXT NOT NULL,
          owner TEXT NOT NULL, lease_expires REAL NOT NULL, phase TEXT NOT NULL,
          created REAL NOT NULL, updated REAL NOT NULL, body TEXT NOT NULL,
          PRIMARY KEY (server, target_date));
        CREATE TABLE IF NOT EXISTS snapshots (
          server TEXT NOT NULL, target_date TEXT NOT NULL, key TEXT NOT NULL,
          digest TEXT NOT NULL, created REAL NOT NULL, PRIMARY KEY (server, target_date));
        CREATE TABLE IF NOT EXISTS outbox (
          id INTEGER PRIMARY KEY AUTOINCREMENT, server TEXT NOT NULL, target_date TEXT,
          kind TEXT NOT NULL, created REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
          next_at REAL NOT NULL DEFAULT 0, status TEXT NOT NULL, body TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS outbox_pending ON outbox (server, status, next_at);
        CREATE TABLE IF NOT EXISTS reports (
          id INTEGER PRIMARY KEY AUTOINCREMENT, server TEXT NOT NULL, target_date TEXT,
          created REAL NOT NULL, status TEXT NOT NULL, body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS notices (
          id INTEGER PRIMARY KEY AUTOINCREMENT, server TEXT NOT NULL, created REAL NOT NULL,
          kind TEXT NOT NULL, status TEXT NOT NULL, body TEXT NOT NULL);
        """)

    # ------------------------------------------------------------- primitives
    @staticmethod
    def _dumps(body):
        return json.dumps(body, allow_nan=False, default=str)

    def _read_state(self, server):
        row = self.db.execute("SELECT body FROM state WHERE server=?", (server,)).fetchone()
        state = json.loads(row["body"]) if row else {}
        for key, value in DEFAULT_STATE.items():
            state.setdefault(key, json.loads(json.dumps(value)))
        return state

    @contextmanager
    def transaction(self, server):
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                state = self._read_state(server)
                yield state
                self.db.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (server, self._dumps(state)))
                self.db.execute("COMMIT")
            except BaseException:
                self._rollback()
                raise

    def _rollback(self):
        try:
            self.db.execute("ROLLBACK")
        except sqlite3.OperationalError:
            pass

    def read(self, server):
        # [FullScan3x B2-D22] 조회는 쓰기 트랜잭션(BEGIN IMMEDIATE + INSERT OR REPLACE)을 쓰지 않는다.
        #   과거 read 가 transaction 을 써서 조회만으로 쓰기 락·WAL·state 재기록이 발생했고(do_compare 진입마다,
        #   admin.inspect 조회마다) 서비스 가동 중 SQLITE_BUSY 위험이 있었다. 순수 읽기로 분리한다.
        with self.lock:
            state = self._read_state(server)
        return json.loads(json.dumps(state))

    @staticmethod
    def _run(row):
        if row is None:
            return None
        run = dict(row)
        run["body"] = json.loads(run["body"])
        return run

    def get_run(self, server, target_date):
        with self.lock:
            return self._run(self.db.execute(
                "SELECT * FROM runs WHERE server=? AND target_date=?", (server, target_date)).fetchone())

    # ------------------------------------------------------------- ownership
    def claim(self, server, target_date, job_id, owner, now, lease_seconds):
        """Exactly one run per server and local day; a lease takeover never restarts a phase."""
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                row = self.db.execute("SELECT * FROM runs WHERE server=? AND target_date=?",
                                      (server, target_date)).fetchone()
                if row is None:
                    self.db.execute(
                        "INSERT INTO runs(server,target_date,job_id,owner,lease_expires,phase,created,updated,body)"
                        " VALUES (?,?,?,?,?,?,?,?,?)",
                        (server, target_date, job_id, owner, now + lease_seconds, "claimed", now, now, "{}"))
                elif row["phase"] in TERMINAL_PHASES or (row["owner"] != owner and row["lease_expires"] > now):
                    self.db.execute("COMMIT")  # Completed, operator-visible failure, or owned elsewhere.
                    return None
                else:
                    self.db.execute("UPDATE runs SET owner=?, lease_expires=?, updated=? "
                                    "WHERE server=? AND target_date=?",
                                    (owner, now + lease_seconds, now, server, target_date))
                claimed = self._run(self.db.execute("SELECT * FROM runs WHERE server=? AND target_date=?",
                                                    (server, target_date)).fetchone())
                self.db.execute("COMMIT")
                return claimed
            except BaseException:
                self._rollback()
                raise

    def commit(self, server, target_date, owner, phase, now, body=None, state_mutator=None,
               snapshot_record=None, outbox=(), reports=(), notices=(), lease_seconds=None):
        """Atomic pipeline step: phase, state, snapshot index, outbox and reports move together."""
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                row = self.db.execute("SELECT * FROM runs WHERE server=? AND target_date=?",
                                      (server, target_date)).fetchone()
                if row is None or row["owner"] != owner:
                    raise ValueError(f"run {server}/{target_date} is not owned by {owner}")
                merged = dict(json.loads(row["body"]), **(body or {}))
                self.db.execute("UPDATE runs SET phase=?, updated=?, body=?, lease_expires=? "
                                "WHERE server=? AND target_date=?",
                                (phase, now, self._dumps(merged),
                                 now + lease_seconds if lease_seconds else row["lease_expires"],
                                 server, target_date))
                if state_mutator is not None:
                    state = self._read_state(server)
                    state_mutator(state)
                    self.db.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (server, self._dumps(state)))
                if snapshot_record is not None:
                    self.db.execute("INSERT OR REPLACE INTO snapshots(server,target_date,key,digest,created) "
                                    "VALUES (?,?,?,?,?)",
                                    (server, target_date, snapshot_record["key"], snapshot_record["digest"], now))
                for notice in outbox:
                    self.db.execute("INSERT INTO outbox(server,target_date,kind,created,attempts,next_at,status,body)"
                                    " VALUES (?,?,?,?,0,0,'pending',?)",
                                    (server, target_date, notice["kind"], now, self._dumps(notice)))
                for kind, status, notice in notices:
                    self.db.execute("INSERT INTO notices(server,created,kind,status,body) VALUES (?,?,?,?,?)",
                                    (server, now, kind, status, self._dumps(notice)))
                for status, report in reports:
                    self.db.execute("INSERT INTO reports(server,target_date,created,status,body) VALUES (?,?,?,?,?)",
                                    (server, target_date, now, status, self._dumps(report)))
                self.db.execute("COMMIT")
                return merged
            except BaseException:
                self._rollback()
                raise

    def open_runs(self, server=None):
        fragments = ["SELECT * FROM runs WHERE phase IN (", _placeholders(len(ACTIVE_PHASES)), ")"]
        params = list(ACTIVE_PHASES)
        if server is not None:
            fragments.append(" AND server=?")
            params.append(server)
        fragments.append(" ORDER BY server, target_date")
        query = _sql(*fragments)
        with self.lock:
            return [self._run(row) for row in self.db.execute(query, params)]

    # ------------------------------------------------------------- outbox
    def enqueue(self, server, target_date, notice, now):
        """Durable notice, independent of the run phase: an SNS outage cannot lose an alert."""
        with self.lock:
            self.db.execute("INSERT INTO outbox(server,target_date,kind,created,attempts,next_at,status,body) "
                            "VALUES (?,?,?,?,0,0,'pending',?)",
                            (server, target_date, notice["kind"], now, self._dumps(notice)))

    def pending_notices(self, server, now, limit=20):
        with self.lock:
            rows = self.db.execute("SELECT * FROM outbox WHERE server=? AND status='pending' AND next_at<=? "
                                   "ORDER BY id LIMIT ?", (server, now, limit)).fetchall()
        return [dict(row, body=json.loads(row["body"])) for row in rows]

    def settle_notice(self, notice_id, status, now, attempts=None, next_at=None):
        with self.lock:
            self.db.execute("UPDATE outbox SET status=?, attempts=COALESCE(?,attempts), "
                            "next_at=COALESCE(?,next_at) WHERE id=?", (status, attempts, next_at, notice_id))
            self.db.execute("UPDATE outbox SET created=created WHERE id=?", (notice_id,))
        return status

    def outbox_rows(self, server, status=None):
        fragments, params = ["SELECT * FROM outbox WHERE server=?"], [server]
        if status:
            fragments.append(" AND status=?")
            params.append(status)
        fragments.append(" ORDER BY id")
        query = _sql(*fragments)
        with self.lock:
            return [dict(row, body=json.loads(row["body"]))
                    for row in self.db.execute(query, params)]

    # ------------------------------------------------------------- index/audit
    def list_snapshots(self, server):
        with self.lock:
            return [dict(row) for row in self.db.execute(
                "SELECT server,target_date,key,digest,created FROM snapshots WHERE server=? "
                "ORDER BY target_date", (server,))]

    def delete_snapshot(self, server, target_date):
        with self.lock:
            self.db.execute("DELETE FROM snapshots WHERE server=? AND target_date=?", (server, target_date))

    def report(self, server, target_date, now, status, body):
        with self.lock:
            self.db.execute("INSERT INTO reports(server,target_date,created,status,body) VALUES (?,?,?,?,?)",
                            (server, target_date, now, status, self._dumps(body)))

    def reports_of(self, server, status=None):
        fragments, params = ["SELECT * FROM reports WHERE server=?"], [server]
        if status:
            fragments.append(" AND status=?")
            params.append(status)
        fragments.append(" ORDER BY id")
        query = _sql(*fragments)
        with self.lock:
            return [dict(row, body=json.loads(row["body"]))
                    for row in self.db.execute(query, params)]

    def notice(self, server, now, kind, status, body):
        with self.lock:
            self.db.execute("INSERT INTO notices(server,created,kind,status,body) VALUES (?,?,?,?,?)",
                            (server, now, kind, status, self._dumps(body)))

    def notices_of(self, server, kind=None):
        fragments, params = ["SELECT * FROM notices WHERE server=?"], [server]
        if kind:
            fragments.append(" AND kind=?")
            params.append(kind)
        fragments.append(" ORDER BY id")
        query = _sql(*fragments)
        with self.lock:
            return [dict(row, body=json.loads(row["body"]))
                    for row in self.db.execute(query, params)]

    def reserve_notice(self, server, kind, now, interval):
        """Bounded repetition for operational warnings; never a per-tick publish loop."""
        with self.transaction(server) as state:
            if now < state["notices"].get(kind, 0):
                return False
            state["notices"][kind] = now + interval
            return True

    def enqueue_throttled(self, server, target_date, notice, now, interval):
        """[FullScan3x B2-D15] 중복방지 예약(notices)과 outbox 적재를 하나의 BEGIN IMMEDIATE 안에서 원자적으로.

        과거 service.warn 은 reserve_notice(커밋) 후 별개 트랜잭션으로 enqueue 해, 그 사이 크래시/예외 시
        '중복방지 창만 예약되고 통지는 유실'됐다(daily_state_capacity 등 자동복구 없는 경보에 치명적).
        예약 키는 kind 단독이 아니라 'kind:target_date' 로 두어 날짜가 다른 같은 종류 경보가 서로 억제되지 않게 한다.
        반환: 예약·적재했으면 True, 억제 창 안이면 False(적재 안 함).
        """
        rkey = f"{notice['kind']}:{target_date or '-'}"
        with self.transaction(server) as state:
            if now < state["notices"].get(rkey, 0):
                return False
            state["notices"][rkey] = now + interval
            self.db.execute(
                "INSERT INTO outbox(server,target_date,kind,created,attempts,next_at,status,body) "
                "VALUES (?,?,?,?,0,0,'pending',?)",
                (server, target_date, notice["kind"], now, self._dumps(notice)))
            return True

    def operator_reset(self, server, target_date, phase, now):
        """Explicit operator action only (daily.admin). Ownership is cleared so the next pass re-leases."""
        if phase != "claimed":
            raise ValueError("operator reset only re-opens a recorded day for recapture ('claimed')")
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                row = self.db.execute("SELECT * FROM runs WHERE server=? AND target_date=?",
                                      (server, target_date)).fetchone()
                if row is None:
                    raise ValueError(f"no run recorded for {server}/{target_date}")
                self.db.execute("UPDATE runs SET phase=?, owner='', lease_expires=0, updated=? "
                                "WHERE server=? AND target_date=?", (phase, now, server, target_date))
                self.db.execute("INSERT INTO reports(server,target_date,created,status,body) VALUES (?,?,?,?,?)",
                                (server, target_date, now, "operator_reset",
                                 self._dumps({"previous_phase": row["phase"], "phase": phase})))
                self.db.execute("COMMIT")
            except BaseException:
                self._rollback()
                raise

    def retry_notices(self, server, now):
        """Operator-initiated: re-arm exhausted notices after the SNS cause is fixed."""
        with self.lock:
            cursor = self.db.execute("UPDATE outbox SET status='pending', attempts=0, next_at=? "
                                     "WHERE server=? AND status='exhausted'", (now, server))
            return cursor.rowcount

    def close(self):
        self.db.close()
