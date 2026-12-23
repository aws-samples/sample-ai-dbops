"""SQLite journal for the grouped daily report. One process per state volume.

Holds per-day unit rows (one row per target and local date), per-history scope baselines,
the snapshot index and the group/date outbox. Snapshot bodies are never stored here: only the
SSE-KMS object key and digest, plus bounded redacted comparison summaries.
The outbox primary key (group_id, target_date) is what keeps a restart from composing or
publishing a second ordinary report for the same group and day.
"""
import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

UNIT_TERMINAL = ("done", "failed", "missed", "unavailable")
OUTBOX_OPEN = ("pending", "retry", "blocked")


def _dumps(body):
    return json.dumps(body, allow_nan=False, sort_keys=True, default=str)


def _sql(*fragments):
    """이 모듈의 고정 SQL 조각을 그대로 이어 붙인다. 조각에는 상수 · 허용 목록의 열 이름 · ? 자리 표시자만 있고
    값은 언제나 바인딩한다."""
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
        CREATE TABLE IF NOT EXISTS units (
          unit TEXT NOT NULL, target_date TEXT NOT NULL, kind TEXT NOT NULL, phase TEXT NOT NULL,
          attempts INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL DEFAULT 0,
          created REAL NOT NULL, updated REAL NOT NULL, body TEXT NOT NULL,
          PRIMARY KEY (unit, target_date));
        CREATE TABLE IF NOT EXISTS history (history_key TEXT PRIMARY KEY, body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS node_identity (node_id TEXT PRIMARY KEY, identity TEXT NOT NULL,
          updated REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS snapshots (key TEXT PRIMARY KEY, unit TEXT NOT NULL,
          target_date TEXT NOT NULL, digest TEXT NOT NULL, created REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS outbox (
          group_id TEXT NOT NULL, target_date TEXT NOT NULL, status TEXT NOT NULL,
          attempts INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL DEFAULT 0,
          fingerprint TEXT NOT NULL, subject TEXT NOT NULL, message TEXT NOT NULL,
          message_id TEXT, detail TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
          PRIMARY KEY (group_id, target_date));
        CREATE TABLE IF NOT EXISTS days (target_date TEXT PRIMARY KEY, audience TEXT NOT NULL,
          opened REAL NOT NULL, closed REAL);
        CREATE TABLE IF NOT EXISTS journal (id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL NOT NULL,
          kind TEXT NOT NULL, ref TEXT, body TEXT NOT NULL);
        """)

    @contextmanager
    def transaction(self):
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield self.db
                self.db.execute("COMMIT")
            except BaseException:
                try:
                    self.db.execute("ROLLBACK")
                except sqlite3.OperationalError:
                    pass
                raise

    @staticmethod
    def _unit(row):
        return None if row is None else dict(row, body=json.loads(row["body"]))

    # ------------------------------------------------------------------ units
    def unit(self, unit, target_date):
        with self.lock:
            return self._unit(self.db.execute("SELECT * FROM units WHERE unit=? AND target_date=?",
                                              (unit, target_date)).fetchone())

    def ensure_unit(self, unit, target_date, kind, now, phase="pending", body=None):
        with self.lock:
            self.db.execute("INSERT OR IGNORE INTO units(unit,target_date,kind,phase,attempts,next_at,created,"
                            "updated,body) VALUES (?,?,?,?,0,0,?,?,?)",
                            (unit, target_date, kind, phase, now, now, _dumps(body or {})))
        return self.unit(unit, target_date)

    def units_on(self, target_date):
        with self.lock:
            return [self._unit(row) for row in self.db.execute(
                "SELECT * FROM units WHERE target_date=? ORDER BY unit", (target_date,))]

    def open_dates(self):
        query = _sql("SELECT DISTINCT target_date FROM units WHERE phase NOT IN (", _placeholders(len(UNIT_TERMINAL)),
                     ") ORDER BY target_date")
        with self.lock:
            return [row[0] for row in self.db.execute(query, UNIT_TERMINAL)]

    def unit_dates(self):
        with self.lock:
            return [row[0] for row in self.db.execute("SELECT DISTINCT target_date FROM units ORDER BY 1")]

    def update_unit(self, unit, target_date, phase, now, body=None, attempts=None, next_at=None,
                    history=None, identity=None, snapshot=None, journal=()):
        """Atomic step: unit phase, baseline history, observed identity, snapshot index and audit."""
        with self.transaction() as db:
            row = db.execute("SELECT * FROM units WHERE unit=? AND target_date=?", (unit, target_date)).fetchone()
            if row is None:
                raise ValueError("unit row does not exist")
            merged = dict(json.loads(row["body"]), **(body or {}))
            db.execute("UPDATE units SET phase=?, updated=?, body=?, attempts=COALESCE(?,attempts), "
                       "next_at=COALESCE(?,next_at) WHERE unit=? AND target_date=?",
                       (phase, now, _dumps(merged), attempts, next_at, unit, target_date))
            if history is not None:
                key, value = history
                db.execute("INSERT OR REPLACE INTO history VALUES (?,?)", (key, _dumps(value)))
            if identity is not None:
                db.execute("INSERT OR REPLACE INTO node_identity VALUES (?,?,?)", (*identity, now))
            if snapshot is not None:
                db.execute("INSERT OR REPLACE INTO snapshots VALUES (?,?,?,?,?)",
                           (snapshot["key"], unit, target_date, snapshot["digest"], now))
            for kind, ref, entry in journal:
                db.execute("INSERT INTO journal(created,kind,ref,body) VALUES (?,?,?,?)",
                           (now, kind, ref, _dumps(entry)))
            return merged

    # ---------------------------------------------------------------- history
    def history(self, key):
        with self.lock:
            row = self.db.execute("SELECT body FROM history WHERE history_key=?", (key,)).fetchone()
        return json.loads(row["body"]) if row else None

    def histories(self):
        with self.lock:
            return {row[0]: json.loads(row[1]) for row in self.db.execute("SELECT history_key, body FROM history")}

    def put_history(self, key, value):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO history VALUES (?,?)", (key, _dumps(value)))

    def identity(self, node_id):
        with self.lock:
            row = self.db.execute("SELECT identity FROM node_identity WHERE node_id=?", (node_id,)).fetchone()
        return row[0] if row else None

    # -------------------------------------------------------------- snapshots
    def snapshots_before(self, cutoff_date, limit):
        with self.lock:
            return [dict(row) for row in self.db.execute(
                "SELECT * FROM snapshots WHERE target_date<? ORDER BY target_date, key LIMIT ?", (cutoff_date, limit))]

    def forget_snapshot(self, key, now, gaps):
        """Drop an expired object from the index and from every baseline that referenced it."""
        with self.transaction() as db:
            for history_key, body in gaps.items():
                db.execute("INSERT OR REPLACE INTO history VALUES (?,?)", (history_key, _dumps(body)))
            db.execute("DELETE FROM snapshots WHERE key=?", (key,))
            db.execute("INSERT INTO journal(created,kind,ref,body) VALUES (?,?,?,?)",
                       (now, "retention_deleted", key, _dumps({"histories": sorted(gaps)})))

    # ------------------------------------------------------------------- days
    def open_day(self, target_date, audience, now):
        """Day manifest, kept current only while the date's collection window is open."""
        with self.lock:
            self.db.execute("INSERT INTO days VALUES (?,?,?,NULL) ON CONFLICT(target_date) DO UPDATE SET "
                            "audience=excluded.audience WHERE days.closed IS NULL",
                            (target_date, _dumps(audience), now))

    def close_day(self, target_date, fallback, now):
        """Freeze the manifest. ``fallback`` is used only when the date never had an open window."""
        with self.transaction() as db:
            db.execute("INSERT OR IGNORE INTO days VALUES (?,?,?,NULL)", (target_date, _dumps(fallback), now))
            if db.execute("UPDATE days SET closed=? WHERE target_date=? AND closed IS NULL",
                          (now, target_date)).rowcount == 1:
                row = db.execute("SELECT audience FROM days WHERE target_date=?", (target_date,)).fetchone()
                db.execute("INSERT INTO journal(created,kind,ref,body) VALUES (?,?,?,?)",
                           (now, "day_closed", target_date, _dumps({"groups": sorted(json.loads(row[0]))})))
        return self.audience(target_date)

    def audience(self, target_date):
        with self.lock:
            row = self.db.execute("SELECT audience FROM days WHERE target_date=?", (target_date,)).fetchone()
        return json.loads(row[0]) if row else None

    # ----------------------------------------------------------------- outbox
    @staticmethod
    def _outbox(row):
        return None if row is None else dict(row, detail=json.loads(row["detail"]))

    def outbox(self, group_id, target_date):
        with self.lock:
            return self._outbox(self.db.execute("SELECT * FROM outbox WHERE group_id=? AND target_date=?",
                                                (group_id, target_date)).fetchone())

    def create_outbox(self, group_id, target_date, status, fingerprint, subject, message, detail, now):
        """INSERT OR IGNORE: the first composition for a group/day wins, forever."""
        with self.lock:
            cursor = self.db.execute(
                "INSERT OR IGNORE INTO outbox(group_id,target_date,status,attempts,next_at,fingerprint,subject,"
                "message,message_id,detail,created,updated) VALUES (?,?,?,0,0,?,?,?,NULL,?,?,?)",
                (group_id, target_date, status, fingerprint, subject, message, _dumps(detail), now, now))
            return cursor.rowcount == 1

    def set_outbox(self, group_id, target_date, status, now, expect=None, **fields):
        """Compare-and-set on status so two code paths cannot both move one row."""
        allowed = {"attempts", "next_at", "fingerprint", "subject", "message", "message_id", "detail"}
        if not set(fields) <= allowed:     # 열 이름은 이 허용 목록에서만 온다 (python -O 에서도 검사한다)
            raise AssertionError(sorted(set(fields) - allowed))
        values = {key: (_dumps(value) if key == "detail" else value) for key, value in fields.items()}
        fragments = ["UPDATE outbox SET status=?, updated=?"]
        fragments.extend(", " + key + "=?" for key in values)
        fragments.append(" WHERE group_id=? AND target_date=?")
        params = [status, now, *values.values(), group_id, target_date]
        if expect is not None:
            fragments.extend((" AND status IN (", _placeholders(len(expect)), ")"))
            params.extend(expect)
        query = _sql(*fragments)
        with self.transaction() as db:
            changed = db.execute(query, params).rowcount == 1
            if changed:
                db.execute("INSERT INTO journal(created,kind,ref,body) VALUES (?,?,?,?)",
                           (now, f"outbox_{status}", f"{group_id}/{target_date}",
                            _dumps({key: value for key, value in fields.items() if key not in ("message",)})))
            return changed

    def outbox_rows(self, statuses=None):
        fragments, params = ["SELECT * FROM outbox"], []
        if statuses:
            fragments.extend((" WHERE status IN (", _placeholders(len(statuses)), ")"))
            params = list(statuses)
        fragments.append(" ORDER BY target_date, group_id")
        query = _sql(*fragments)
        with self.lock:
            return [self._outbox(row) for row in self.db.execute(query, params)]

    # ---------------------------------------------------------------- journal
    def journal(self, kind, ref, body, now):
        with self.lock:
            self.db.execute("INSERT INTO journal(created,kind,ref,body) VALUES (?,?,?,?)",
                            (now, kind, ref, _dumps(body)))

    def journal_rows(self, kind=None):
        fragments, params = ["SELECT * FROM journal"], []
        if kind:
            fragments, params = fragments + [" WHERE kind=?"], [kind]
        fragments.append(" ORDER BY id")
        query = _sql(*fragments)
        with self.lock:
            return [dict(row, body=json.loads(row["body"])) for row in self.db.execute(query, params)]

    def close(self):
        self.db.close()
