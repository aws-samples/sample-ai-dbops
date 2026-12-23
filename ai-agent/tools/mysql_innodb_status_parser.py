"""
SHOW ENGINE INNODB STATUS -- bounded, redacting parser (pure functions, no I/O).

Why this module exists
----------------------
`get_innodb_status_summary()` reports only numeric status/counter values
(`Innodb_*` global_status, `innodb_metrics.lock_deadlocks`). A counter tells
you *how many* deadlocks or foreign key errors happened; it cannot tell you
*which* transaction was rolled back, what lock modes were involved, or which
table/index was contended. Per the MySQL 8.4 Reference Manual, that detail
exists in exactly one place:

  - "LATEST DETECTED DEADLOCK -- This section provides information about the
    most recent deadlock. It is not present if no deadlock has occurred. The
    contents show which transactions are involved, the statement each was
    attempting to execute, the locks they have and need, and which transaction
    InnoDB decided to roll back to break the deadlock."
    (MySQL 8.4 Reference Manual, 17.17.3 "InnoDB Standard Monitor and Lock
    Monitor Output", printed p.3284 / PDF p.3314)

  - "LATEST FOREIGN KEY ERROR -- This section provides information about the
    most recent foreign key constraint error. It is not present if no such
    error has occurred." (same section, printed p.3284)

This module converts that free-form text block into a *restricted*, structured
result. It deliberately does not return the monitor output itself.

Official facts this implementation relies on (all MySQL 8.4 manual)
-------------------------------------------------------------------
  - `SHOW ENGINE` "requires the PROCESS privilege."
    (15.7.7.16 "SHOW ENGINE Statement", printed p.2877 / PDF p.2907)
  - "Standard Monitor output is limited to 1MB when produced using the
    SHOW ENGINE INNODB STATUS statement."
    (17.17.3, printed p.3281 / PDF p.3311) -> MAX_INPUT_BYTES.
  - `Innodb_truncated_status_writes`: "The number of times output from the
    SHOW ENGINE INNODB STATUS statement has been truncated."
    (Server Status Variables, printed p.922 / PDF p.952)
  - Section names and their meanings: 17.17.3 "Standard Monitor Output
    Sections" (printed pp.3284-3285 / PDF pp.3314-3315).
  - Lock mode vocabulary (S, X, IS, IX, AUTO-INC, gap / next-key / insert
    intention / predicate): 17.7.1 "InnoDB Locking" (printed pp.3031-3034).
  - "Transactions that qualify as auto-commit, non-locking, and read-only
    (AC-NL-RO) are kept out of certain internal InnoDB data structures and are
    therefore not listed in SHOW ENGINE INNODB STATUS output."
    (10.5.3, printed p.1739 / PDF p.1769) -> a hard parser/source limit.

Redaction contract (enforced by tests)
--------------------------------------
Never returned: the raw monitor text, SQL statement text, SQL literals,
`LOCK_DATA`/`hex`/`asc` record column values, `PHYSICAL RECORD` dumps, user
accounts, host names, or anything resembling a credential. Statements are
represented only by length, a SHA-256 prefix, and a whitelisted leading
keyword. Schema/table/index/constraint names are returned only when they match
a strict MySQL identifier pattern; anything else is reported as rejected rather
than passed through, so arbitrary free text can never surface as an object
name.

Status taxonomy (per section, and overall)
------------------------------------------
  parsed       -- section header found and all required structural markers matched
  partial      -- section header found, some required markers matched
  unrecognized -- section header found, but the body did not match the known
                  format (e.g. a server/fork version whose layout changed)
  absent       -- section header not present in this snapshot

`absent` does NOT mean "no such error ever occurred": the monitor holds only
the most recent event, the section is cleared by a server restart, and the
snapshot may have been truncated by the 1MB server limit. `absent_meaning` in
the result states this explicitly.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# Bounds. Every one of these is enforced and reported in the result.
# ---------------------------------------------------------------------------

# Official server-side cap on SHOW ENGINE INNODB STATUS output (17.17.3).
MAX_INPUT_BYTES = 1_048_576
# The deadlock section of the documented format reports two transactions,
# "*** (1)" and "*** (2)". A small margin is allowed for forks, then bounded.
MAX_TRANSACTIONS = 4
MAX_LOCKS_PER_TRANSACTION = 10
MAX_PARSED_LINES = 20_000
MAX_IDENTIFIER_LEN = 64
# Latch waiters are only present while a stall is in progress; a handful is
# enough to identify the contended latch, so the list is bounded.
MAX_SEMAPHORE_WAITERS = 10

# 1.1.0 adds the parsed SEMAPHORES and LOG sections (additive keys only).
PARSER_CONTRACT_VERSION = "1.1.0"

# Official section headers, 17.17.3 "Standard Monitor Output Sections"
# (printed pp.3284-3285). Used as an allowlist: text is only ever split on
# these, never on arbitrary uppercase lines.
OFFICIAL_SECTIONS: Tuple[str, ...] = (
    "BACKGROUND THREAD",
    "SEMAPHORES",
    "LATEST FOREIGN KEY ERROR",
    "LATEST DETECTED DEADLOCK",
    "TRANSACTIONS",
    "FILE I/O",
    "INSERT BUFFER AND ADAPTIVE HASH INDEX",
    "LOG",
    "BUFFER POOL AND MEMORY",
    "INDIVIDUAL BUFFER POOL INFO",
    "ROW OPERATIONS",
    "END OF INNODB MONITOR OUTPUT",
)

# Sections this parser actually interprets. Declared once so the reported
# parsed/not-parsed split can never drift from the code below.
PARSED_SECTIONS: Tuple[str, ...] = (
    "SEMAPHORES",
    "LATEST FOREIGN KEY ERROR",
    "LATEST DETECTED DEADLOCK",
    "LOG",
)

_MONITOR_HEADER_MARKER = "INNODB MONITOR OUTPUT"
_FOOTER_MARKER = "END OF INNODB MONITOR OUTPUT"

# MySQL unquoted/quoted identifier charset subset that is safe to echo back.
_IDENT_RE = re.compile(r"^[A-Za-z0-9_$]{1,%d}$" % MAX_IDENTIFIER_LEN)

# Base lock modes, 17.7.1 "InnoDB Locking".
_LOCK_MODE_BASES = frozenset({"S", "X", "IS", "IX", "SX", "AUTO-INC", "AUTO_INC"})
# Documented lock-mode qualifiers that appear in monitor output.
_LOCK_MODE_FLAGS: Tuple[Tuple[str, str], ...] = (
    ("locks rec but not gap", "rec_not_gap"),
    ("locks gap before rec", "gap_before_rec"),
    ("insert intention", "insert_intention"),
    ("predicate", "predicate"),
    ("waiting", "waiting"),
)

# Leading SQL keywords we are willing to echo. Anything else -> None.
_SQL_VERBS = frozenset({
    "SELECT", "INSERT", "UPDATE", "DELETE", "REPLACE", "COMMIT", "ROLLBACK",
    "SET", "CALL", "LOCK", "UNLOCK", "ALTER", "CREATE", "DROP", "TRUNCATE",
    "LOAD", "DO", "HANDLER", "SAVEPOINT", "START", "BEGIN", "WITH", "TABLE",
    "VALUES", "ANALYZE", "OPTIMIZE", "CHECK", "REPAIR", "FLUSH",
})

# InnoDB internal transaction-state strings are lowercase prose; accept only
# that shape and a bounded length rather than echoing arbitrary text.
_TRX_STATE_RE = re.compile(r"^[a-z][a-z0-9 ._-]{0,47}$")

_ABSENT_MEANING = (
    "section header not present in this snapshot; per MySQL 8.4 manual 17.17.3 "
    "the section is omitted when the event has not occurred, but this is NOT "
    "proof that none ever occurred: the monitor retains only the most recent "
    "event, the section is cleared by a server restart, and output may have "
    "been truncated at the 1MB server limit"
)

# SEMAPHORES and LOG are always-on sections, unlike the two event sections
# above: if they are missing the output was cut, not the event absent.
_SECTION_ABSENT_MEANING = (
    "section header not present in this snapshot. Unlike the deadlock/foreign-key "
    "sections, SEMAPHORES and LOG are printed unconditionally by the Standard "
    "Monitor (MySQL 8.4 manual 17.17.3), so absence points to truncated output, a "
    "restricted/forked build or a failed capture -- not to an absent condition"
)

# ---------------------------------------------------------------------------
# Line patterns that must never be echoed, in any form.
# ---------------------------------------------------------------------------
_DROP_LINE_RES: Tuple[re.Pattern, ...] = (
    re.compile(r"^\s*\d+:\s*len\s"),            # " 0: len 7; hex ...; asc Buzzard;;"
    re.compile(r"\bhex\s+[0-9a-fA-F]*;"),
    re.compile(r"\basc\s"),
    re.compile(r"PHYSICAL RECORD"),
    re.compile(r"^\s*DATA TUPLE:"),
    re.compile(r"^\s*Record lock, heap no"),
)


def _is_value_bearing_line(line: str) -> bool:
    return any(rx.search(line) for rx in _DROP_LINE_RES)


# ---------------------------------------------------------------------------
# Small restricted extractors
# ---------------------------------------------------------------------------

def _safe_identifier(raw: Optional[str]) -> Tuple[Optional[str], str]:
    """Return (identifier, status). Anything not matching _IDENT_RE is rejected.

    status is one of: "ok", "absent", "rejected_unsafe".
    """
    if raw is None:
        return None, "absent"
    name = raw.strip().strip("`").strip()
    if not name:
        return None, "absent"
    if _IDENT_RE.match(name):
        return name, "ok"
    return None, "rejected_unsafe"


def _parse_qualified_name(raw: Optional[str]) -> Dict[str, Any]:
    """Parse `` `db`.`tbl` `` into validated parts without echoing free text."""
    out: Dict[str, Any] = {
        "schema": None, "schema_status": "absent",
        "table": None, "table_status": "absent",
    }
    if not raw:
        return out
    token = raw.strip()
    m = re.match(r"^`?([^`./\s]*)`?\.`?([^`./\s]*)`?$", token)
    if m:
        out["schema"], out["schema_status"] = _safe_identifier(m.group(1))
        out["table"], out["table_status"] = _safe_identifier(m.group(2))
        return out
    if "." in token:
        # Qualified in shape but not safe to echo (quoting, spaces, injection).
        out["schema_status"] = "rejected_unsafe"
        out["table_status"] = "rejected_unsafe"
        return out
    # Unqualified: validate what we have, reject the rest.
    out["table"], out["table_status"] = _safe_identifier(token)
    return out


def _parse_lock_mode(raw: Optional[str]) -> Dict[str, Any]:
    """Map monitor lock-mode text onto the official 17.7.1 vocabulary."""
    result: Dict[str, Any] = {
        "mode": None,
        "mode_status": "absent",
        "flags": [],
        "waiting": None,
    }
    if not raw:
        return result
    text = " ".join(raw.split())
    if not text:
        return result

    flags: List[str] = []
    rest = text
    for phrase, flag in _LOCK_MODE_FLAGS:
        if phrase in rest:
            if flag not in flags:
                flags.append(flag)
            rest = rest.replace(phrase, " ")
    base = rest.split()
    mode = base[0].upper() if base else None
    if mode in _LOCK_MODE_BASES:
        result["mode"] = "AUTO-INC" if mode in ("AUTO-INC", "AUTO_INC") else mode
        result["mode_status"] = "ok"
    else:
        # A truncated line or an unknown fork vocabulary: say so, do not echo.
        result["mode_status"] = "unrecognized"
    result["flags"] = flags
    result["waiting"] = "waiting" in flags
    return result


def _statement_fingerprint(line: Optional[str]) -> Dict[str, Any]:
    """Describe a SQL statement without returning any of its text."""
    if line is None:
        return {"present": False, "redacted": True}
    text = line.strip()
    if not text:
        return {"present": False, "redacted": True}
    first = re.match(r"^([A-Za-z]{1,12})\b", text)
    verb = first.group(1).upper() if first else None
    return {
        "present": True,
        "redacted": True,
        "length_bytes": len(text.encode("utf-8", "replace")),
        "sha256_prefix": hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16],
        "leading_keyword": verb if verb in _SQL_VERBS else None,
        "leading_keyword_status": "ok" if verb in _SQL_VERBS else "unrecognized",
    }


def _timestamp_field(raw: Optional[str]) -> Dict[str, Any]:
    """Monitor timestamps carry no timezone; never assume one (not even UTC)."""
    if not raw:
        return {"text": None, "status": "absent", "timezone": "unknown",
                "timezone_note": "no timezone is present in monitor output"}
    return {
        "text": raw.strip(),
        "status": "ok",
        "timezone": "unknown",
        "timezone_note": (
            "SHOW ENGINE INNODB STATUS prints a local wall-clock timestamp with no "
            "timezone or offset; it is reported verbatim and MUST NOT be assumed to "
            "be UTC. Correlate using the server's time_zone/system_time_zone"
        ),
    }


# ---------------------------------------------------------------------------
# Section splitting
# ---------------------------------------------------------------------------

def _split_sections(lines: List[str]) -> Dict[str, List[str]]:
    """Split on the official headers only (allowlist, never arbitrary text)."""
    sections: Dict[str, List[str]] = {}
    current: Optional[str] = None
    for line in lines:
        stripped = line.strip()
        if stripped in OFFICIAL_SECTIONS:
            current = stripped
            sections.setdefault(current, [])
            continue
        if current is not None:
            sections[current].append(line)
    return sections


_TRX_HEADER_RE = re.compile(r"^-*TRANSACTION\s+(\d+),\s+ACTIVE\s+(\d+)\s+sec\s*(.*)$")
_TRX_MARKER_RE = re.compile(r"^\*\*\*\s*\((\d+)\)\s+TRANSACTION:\s*$")
_HOLDS_RE = re.compile(r"^\*\*\*\s*\((\d+)\)\s+HOLDS THE LOCK\(S\):\s*$")
_WAITING_RE = re.compile(r"^\*\*\*\s*\((\d+)\)\s+WAITING FOR THIS LOCK TO BE GRANTED:\s*$")
_ROLLBACK_RE = re.compile(r"^\*\*\*\s*WE ROLL BACK TRANSACTION\s*\((\d+)\)\s*$")
_TABLES_IN_USE_RE = re.compile(r"^mysql tables in use\s+(\d+),\s+locked\s+(\d+)")
_LOCK_STRUCT_RE = re.compile(
    r"^(LOCK WAIT\s+)?(\d+)\s+lock struct\(s\),\s+heap size\s+(\d+),\s+(\d+)\s+row lock\(s\)"
    r"(?:,\s+undo log entries\s+(\d+))?"
)
_THREAD_RE = re.compile(
    r"^MySQL thread id\s+(\d+),\s+OS thread handle\s+(\d+),\s+query id\s+(\d+)\b"
)
# Object names are captured non-greedily on the fixed literals rather than as
# \S+: a backtick-quoted schema/table/index may legitimately contain spaces, and
# a hostile one certainly can. Whatever is captured is then validated by
# _safe_identifier, so an unsafe name is reported as rejected, never echoed.
_RECORD_LOCK_RE = re.compile(
    r"^RECORD LOCKS space id\s+(\d+)\s+page no\s+(\d+)\s+n bits\s+(\d+)\s+index\s+(.+?)"
    r"\s+of table\s+(.+?)\s+trx id\s+(\d+)\s+lock[_ ]mode\s*(.*)$"
)
_TABLE_LOCK_RE = re.compile(
    r"^TABLE LOCK table\s+(.+?)\s+trx id\s+(\d+)\s+lock mode\s*(.*)$"
)
_LOCK_LINE_PREFIXES = ("RECORD LOCKS ", "TABLE LOCK ")
_FK_TRX_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+(\S+)\s+Transaction:\s*$")
_DEADLOCK_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+(\S+)\s*$")
_FK_CONSTRAINT_RE = re.compile(r"CONSTRAINT\s+`?([^`\s(]+)`?\s+FOREIGN KEY")
_FK_FAILS_RE = re.compile(r"^Foreign key constraint fails for table\s+(\S+?):?\s*$")
_FK_CHILD_INDEX_RE = re.compile(r"^Trying to add in child table, in index\s+(\S+)\s+tuple:")
_FK_PARENT_RE = re.compile(r"^But in parent table\s+(.+?),\s+in index\s+([^\s,]+),?\s*$")


def _parse_lock_line(line: str) -> Optional[Dict[str, Any]]:
    m = _RECORD_LOCK_RE.match(line)
    if m:
        index_name, index_status = _safe_identifier(m.group(4))
        qualified = _parse_qualified_name(m.group(5))
        mode = _parse_lock_mode(m.group(7))
        return {
            "lock_type": "RECORD",
            "space_id": int(m.group(1)),
            "page_no": int(m.group(2)),
            "n_bits": int(m.group(3)),
            "index": index_name,
            "index_status": index_status,
            "schema": qualified["schema"],
            "schema_status": qualified["schema_status"],
            "table": qualified["table"],
            "table_status": qualified["table_status"],
            "trx_id": m.group(6),
            "lock_mode": mode["mode"],
            "lock_mode_status": mode["mode_status"],
            "lock_mode_flags": mode["flags"],
            "waiting": mode["waiting"],
        }
    m = _TABLE_LOCK_RE.match(line)
    if m:
        qualified = _parse_qualified_name(m.group(1))
        mode = _parse_lock_mode(m.group(3))
        return {
            "lock_type": "TABLE",
            "space_id": None,
            "page_no": None,
            "n_bits": None,
            "index": None,
            "index_status": "absent",
            "schema": qualified["schema"],
            "schema_status": qualified["schema_status"],
            "table": qualified["table"],
            "table_status": qualified["table_status"],
            "trx_id": m.group(2),
            "lock_mode": mode["mode"],
            "lock_mode_status": mode["mode_status"],
            "lock_mode_flags": mode["flags"],
            "waiting": mode["waiting"],
        }
    return None


def _new_transaction(index: Optional[int]) -> Dict[str, Any]:
    return {
        "marker_index": index,
        "trx_id": None,
        "active_seconds": None,
        "state": None,
        "state_status": "absent",
        "lock_wait": None,
        "tables_in_use": None,
        "tables_locked": None,
        "lock_structs": None,
        "heap_size_bytes": None,
        "row_locks": None,
        "undo_log_entries": None,
        "mysql_thread_id": None,
        "os_thread_handle": None,
        "query_id": None,
        "statement": {"present": False, "redacted": True},
        "holds_locks": [],
        "waiting_for_locks": [],
        "locks_truncated": False,
        "unparsed_lock_lines": 0,
    }


def _collect_transaction_block(lines: List[str], bounded: Dict[str, bool]) -> Dict[str, Any]:
    """Parse one deadlock/FK transaction block. `lines` excludes section headers."""
    trx = _new_transaction(None)
    bucket = "holds_locks"
    expect_statement_next = False

    for line in lines:
        if _is_value_bearing_line(line):
            expect_statement_next = False
            continue
        stripped = line.strip()

        if _HOLDS_RE.match(stripped):
            bucket = "holds_locks"
            expect_statement_next = False
            continue
        if _WAITING_RE.match(stripped):
            bucket = "waiting_for_locks"
            expect_statement_next = False
            continue
        if stripped.startswith("------- TRX HAS BEEN WAITING"):
            bucket = "waiting_for_locks"
            expect_statement_next = False
            continue

        m = _TRX_HEADER_RE.match(stripped)
        if m:
            trx["trx_id"] = m.group(1)
            trx["active_seconds"] = int(m.group(2))
            state, status = (m.group(3) or "").strip(), "absent"
            if state:
                if _TRX_STATE_RE.match(state):
                    trx["state"], status = state, "ok"
                else:
                    status = "rejected_unsafe"
            trx["state_status"] = status
            expect_statement_next = False
            continue

        m = _TABLES_IN_USE_RE.match(stripped)
        if m:
            trx["tables_in_use"] = int(m.group(1))
            trx["tables_locked"] = int(m.group(2))
            expect_statement_next = False
            continue

        m = _LOCK_STRUCT_RE.match(stripped)
        if m:
            trx["lock_wait"] = bool(m.group(1))
            trx["lock_structs"] = int(m.group(2))
            trx["heap_size_bytes"] = int(m.group(3))
            trx["row_locks"] = int(m.group(4))
            trx["undo_log_entries"] = int(m.group(5)) if m.group(5) else None
            expect_statement_next = False
            continue

        m = _THREAD_RE.match(stripped)
        if m:
            # Deliberately stops before the trailing "<host> <account> <state>"
            # fragment of this line -- that identity text is never captured.
            trx["mysql_thread_id"] = int(m.group(1))
            trx["os_thread_handle"] = m.group(2)
            trx["query_id"] = int(m.group(3))
            expect_statement_next = True
            continue

        lock = _parse_lock_line(stripped)
        if lock is not None:
            target = trx[bucket]
            if len(target) >= MAX_LOCKS_PER_TRANSACTION:
                trx["locks_truncated"] = True
                bounded["locks"] = True
            else:
                target.append(lock)
            expect_statement_next = False
            continue

        if stripped.startswith(_LOCK_LINE_PREFIXES):
            # Looks like a lock line but did not match the documented layout:
            # count it so a format change is visible, and echo nothing.
            trx["unparsed_lock_lines"] += 1
            expect_statement_next = False
            continue

        if expect_statement_next and stripped:
            trx["statement"] = _statement_fingerprint(stripped)
            expect_statement_next = False

    return trx


def _parse_deadlock_section(lines: List[str], bounded: Dict[str, bool]) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "status": "unrecognized",
        "timestamp": _timestamp_field(None),
        "thread_id_notation": "unknown",
        "transactions": [],
        "transactions_truncated": False,
        "rolled_back_transaction_index": None,
        "rolled_back_trx_id": None,
        "victim_determined": False,
    }

    # Leading timestamp line, e.g. "2022-11-25 15:58:22 139815661168384".
    for line in lines[:4]:
        m = _DEADLOCK_TS_RE.match(line.strip())
        if m:
            out["timestamp"] = _timestamp_field(m.group(1))
            out["thread_id_notation"] = (
                "hex" if m.group(2).lower().startswith("0x") else "decimal"
            )
            break

    # Split into "*** (N) TRANSACTION:" blocks.
    blocks: List[Tuple[int, List[str]]] = []
    current_index: Optional[int] = None
    current: List[str] = []
    rollback_index: Optional[int] = None

    for line in lines:
        stripped = line.strip()
        m = _ROLLBACK_RE.match(stripped)
        if m:
            rollback_index = int(m.group(1))
            continue
        m = _TRX_MARKER_RE.match(stripped)
        if m:
            if current_index is not None:
                blocks.append((current_index, current))
            current_index = int(m.group(1))
            current = []
            continue
        if current_index is not None:
            current.append(line)
    if current_index is not None:
        blocks.append((current_index, current))

    if not blocks:
        return out

    if len(blocks) > MAX_TRANSACTIONS:
        blocks = blocks[:MAX_TRANSACTIONS]
        out["transactions_truncated"] = True
        bounded["transactions"] = True

    for index, block in blocks:
        trx = _collect_transaction_block(block, bounded)
        trx["marker_index"] = index
        out["transactions"].append(trx)

    out["rolled_back_transaction_index"] = rollback_index
    if rollback_index is not None:
        for trx in out["transactions"]:
            if trx["marker_index"] == rollback_index:
                out["rolled_back_trx_id"] = trx["trx_id"]
                out["victim_determined"] = True
                break

    required_ok = (
        len(out["transactions"]) >= 2
        and out["victim_determined"]
        and out["timestamp"]["status"] == "ok"
        and all(t["trx_id"] for t in out["transactions"])
    )
    any_ok = any(t["trx_id"] for t in out["transactions"])
    out["status"] = "parsed" if required_ok else ("partial" if any_ok else "unrecognized")
    return out


def _parse_fk_section(lines: List[str], bounded: Dict[str, bool]) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "status": "unrecognized",
        "timestamp": _timestamp_field(None),
        "thread_id_notation": "unknown",
        "transaction": None,
        "constraint_name": None,
        "constraint_name_status": "absent",
        "child_schema": None,
        "child_table": None,
        "child_table_status": "absent",
        "child_index": None,
        "child_index_status": "absent",
        "parent_schema": None,
        "parent_table": None,
        "parent_table_status": "absent",
        "parent_index": None,
        "parent_index_status": "absent",
    }

    for line in lines[:4]:
        m = _FK_TRX_TS_RE.match(line.strip())
        if m:
            out["timestamp"] = _timestamp_field(m.group(1))
            out["thread_id_notation"] = (
                "hex" if m.group(2).lower().startswith("0x") else "decimal"
            )
            break

    for line in lines:
        stripped = line.strip()
        m = _FK_CONSTRAINT_RE.search(stripped)
        if m and out["constraint_name_status"] == "absent":
            out["constraint_name"], out["constraint_name_status"] = _safe_identifier(m.group(1))
            continue
        m = _FK_FAILS_RE.match(stripped)
        if m:
            qualified = _parse_qualified_name(m.group(1))
            out["child_schema"] = qualified["schema"]
            out["child_table"] = qualified["table"]
            out["child_table_status"] = qualified["table_status"]
            continue
        m = _FK_CHILD_INDEX_RE.match(stripped)
        if m:
            out["child_index"], out["child_index_status"] = _safe_identifier(m.group(1))
            continue
        m = _FK_PARENT_RE.match(stripped)
        if m:
            qualified = _parse_qualified_name(m.group(1))
            out["parent_schema"] = qualified["schema"]
            out["parent_table"] = qualified["table"]
            out["parent_table_status"] = qualified["table_status"]
            out["parent_index"], out["parent_index_status"] = _safe_identifier(m.group(2))
            continue

    trx = _collect_transaction_block(lines, bounded)
    if trx["trx_id"] or trx["mysql_thread_id"] is not None:
        out["transaction"] = trx

    have_tables = out["child_table_status"] == "ok" or out["parent_table_status"] == "ok"
    required_ok = (
        out["timestamp"]["status"] == "ok"
        and out["constraint_name_status"] in ("ok", "rejected_unsafe")
        and have_tables
        and out["transaction"] is not None
    )
    any_ok = have_tables or out["transaction"] is not None or out["timestamp"]["status"] == "ok"
    out["status"] = "parsed" if required_ok else ("partial" if any_ok else "unrecognized")
    return out


# ---------------------------------------------------------------------------
# SEMAPHORES section (17.17.3, printed pp.3281-3282)
#
# Why this is parsed: the aggregate counters already collected elsewhere
# (Innodb_row_lock_waits and friends) cannot distinguish "waiting on a row
# lock" from "waiting on an internal latch/mutex". Latch contention shows up
# only here, as the OS WAIT ARRAY / RW-latch spin-round-os_wait triplets and,
# while a stall is in progress, as explicit per-thread waiter lines.
# ---------------------------------------------------------------------------
_SEM_RESERVATION_RE = re.compile(r"^OS WAIT ARRAY INFO:\s*reservation count\s+(\d+)")
_SEM_SIGNAL_RE = re.compile(r"^OS WAIT ARRAY INFO:\s*signal count\s+(\d+)")
_SEM_RW_RE = re.compile(
    r"^RW-(shared|excl|sx)\s+spins\s+(\d+),\s*rounds\s+(\d+),\s*OS waits\s+(\d+)"
)
_SEM_WAITER_RE = re.compile(
    r"^--Thread\s+(\d+)\s+has waited at\s+(\S{1,64})\s+line\s+(\d+)\s+for\s+"
    r"(\d+(?:\.\d+)?)\s+seconds? the semaphore:"
)
_SEM_WRITER_MODE_RE = re.compile(r"has reserved it in mode\s+(.+?)\s*$")
_SEM_READERS_RE = re.compile(r"^number of readers\s+(\d+),\s*waiters flag\s+(\d+)")
# Source file names printed by InnoDB are plain C/C++ file names.
_SOURCE_FILE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_LATCH_MODE_RE = re.compile(r"^[A-Za-z][A-Za-z \-]{0,23}$")


def _parse_semaphores_section(lines: List[str], bounded: Dict[str, bool]) -> Dict[str, Any]:
    """Parse the SEMAPHORES section into latch-contention evidence.

    Reports counters verbatim and, when present, the bounded list of threads
    currently waiting on a latch. A counter is cumulative since server start:
    a single snapshot cannot show a rate, so no rate is derived here.
    """
    result: Dict[str, Any] = {
        "status": "unrecognized",
        "os_wait_array": {"reservation_count": None, "signal_count": None},
        "rw_latches": {},
        "current_waiters": [],
        "current_waiter_count": 0,
        "waiters_truncated": False,
        "unrecognized_waiter_lines": 0,
        "unparsed_value_lines": 0,
        "interpretation_note": (
            "counters are cumulative since server start -- a single snapshot shows no "
            "rate; OS waits rising relative to spins indicates latch contention, which "
            "row-lock counters cannot show. current_waiters is a point-in-time sample: "
            "an empty list is not proof that no latch wait occurred"
        ),
    }

    matched = 0
    pending: Optional[Dict[str, Any]] = None

    def _flush(entry: Optional[Dict[str, Any]]) -> None:
        if entry is None:
            return
        if len(result["current_waiters"]) >= MAX_SEMAPHORE_WAITERS:
            result["waiters_truncated"] = True
            bounded["semaphore_waiters"] = True
            return
        result["current_waiters"].append(entry)

    for raw in lines:
        line = raw.strip()
        if not line:
            continue

        m = _SEM_RESERVATION_RE.match(line)
        if m:
            result["os_wait_array"]["reservation_count"] = int(m.group(1))
            matched += 1
            continue
        m = _SEM_SIGNAL_RE.match(line)
        if m:
            result["os_wait_array"]["signal_count"] = int(m.group(1))
            matched += 1
            continue
        m = _SEM_RW_RE.match(line)
        if m:
            spins, rounds, os_waits = int(m.group(2)), int(m.group(3)), int(m.group(4))
            result["rw_latches"]["rw_" + m.group(1)] = {
                "spins": spins,
                "rounds": rounds,
                "os_waits": os_waits,
                "rounds_per_os_wait": round(rounds / os_waits, 2) if os_waits else None,
            }
            matched += 1
            continue
        m = _SEM_WAITER_RE.match(line)
        if m:
            _flush(pending)
            source_file = m.group(2).strip()
            file_ok = bool(_SOURCE_FILE_RE.match(source_file))
            pending = {
                "os_thread_id": int(m.group(1)),
                "source_file": source_file if file_ok else None,
                "source_file_status": "ok" if file_ok else "rejected_unsafe",
                "source_line": int(m.group(3)),
                "waited_seconds": float(m.group(4)),
                "latch_mode": None,
                "latch_mode_status": "absent",
                "readers": None,
                "waiters_flag": None,
                "source_location_note": (
                    "source_file/source_line identify InnoDB internal code, not user "
                    "objects; they are not a stable API across versions"
                ),
            }
            matched += 1
            continue
        if pending is not None:
            m = _SEM_WRITER_MODE_RE.search(line)
            if m:
                mode = " ".join(m.group(1).split())
                if _LATCH_MODE_RE.match(mode):
                    pending["latch_mode"] = mode
                    pending["latch_mode_status"] = "ok"
                else:
                    pending["latch_mode_status"] = "unrecognized"
                matched += 1
                continue
            m = _SEM_READERS_RE.match(line)
            if m:
                pending["readers"] = int(m.group(1))
                pending["waiters_flag"] = int(m.group(2))
                matched += 1
                continue
        if line.startswith("--Thread"):
            # A waiter line whose layout does not match: counted, never guessed.
            result["unrecognized_waiter_lines"] += 1
            continue
        if _is_value_bearing_line(line):
            result["unparsed_value_lines"] += 1

    _flush(pending)
    result["current_waiter_count"] = len(result["current_waiters"])

    counters_seen = (
        result["os_wait_array"]["reservation_count"] is not None
        or result["os_wait_array"]["signal_count"] is not None
        or bool(result["rw_latches"])
    )
    if counters_seen and matched:
        result["status"] = "parsed"
    elif matched:
        result["status"] = "partial"
    return result


# ---------------------------------------------------------------------------
# LOG section (17.17.3, printed p.3283)
#
# Why this is parsed: redo-log pressure is what turns a write spike into a
# stall (checkpoint age approaching the async flush limit, pending log flushes
# queueing). The LSN/checkpoint pair needed to compute checkpoint age is not
# exposed as a status variable, so it is only available here.
# ---------------------------------------------------------------------------
_LOG_FIELD_RES: Tuple[Tuple[str, "re.Pattern"], ...] = (
    ("log_sequence_number", re.compile(r"^Log sequence number\s+(\d+)")),
    ("log_buffer_assigned_up_to", re.compile(r"^Log buffer assigned up to\s+(\d+)")),
    ("log_buffer_completed_up_to", re.compile(r"^Log buffer completed up to\s+(\d+)")),
    ("log_written_up_to", re.compile(r"^Log written up to\s+(\d+)")),
    ("log_flushed_up_to", re.compile(r"^Log flushed up to\s+(\d+)")),
    ("added_dirty_pages_up_to", re.compile(r"^Added dirty pages up to\s+(\d+)")),
    ("pages_flushed_up_to", re.compile(r"^Pages flushed up to\s+(\d+)")),
    ("last_checkpoint_at", re.compile(r"^Last checkpoint at\s+(\d+)")),
    ("log_minimum_file_id", re.compile(r"^Log minimum file id is\s+(\d+)")),
    ("log_maximum_file_id", re.compile(r"^Log maximum file id is\s+(\d+)")),
)
_LOG_PENDING_RE = re.compile(r"^(\d+) pending log (?:flushes|writes), (\d+) pending chkp writes")
_LOG_IO_RE = re.compile(r"^(\d+) log i/o's done, (\d+(?:\.\d+)?) log i/o's/second")


def _parse_log_section(lines: List[str], bounded: Dict[str, bool]) -> Dict[str, Any]:
    """Parse the LOG section and derive checkpoint age.

    checkpoint_age_bytes = LSN - last checkpoint LSN. It is reported only when
    both values are present and the difference is non-negative; a negative
    difference means the two lines came from different internal samples or an
    unrecognized layout, and is reported as such rather than clamped to zero.
    """
    result: Dict[str, Any] = {
        "status": "unrecognized",
        "fields": {name: None for name, _ in _LOG_FIELD_RES},
        "pending_log_flushes": None,
        "pending_checkpoint_writes": None,
        "log_io_done": None,
        "log_io_per_second": None,
        "checkpoint_age_bytes": None,
        "checkpoint_age_status": "absent",
        "interpretation_note": (
            "checkpoint age is a byte distance in the redo log, not a time. Judge it "
            "against the configured redo capacity (innodb_redo_log_capacity, or "
            "innodb_log_file_size * innodb_log_files_in_group before 8.0.30), which "
            "this section does not print. log i/o's/second is the server's own "
            "since-last-call average, not an instantaneous rate"
        ),
    }

    matched = 0
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        hit = False
        for name, pattern in _LOG_FIELD_RES:
            m = pattern.match(line)
            if m:
                result["fields"][name] = int(m.group(1))
                matched += 1
                hit = True
                break
        if hit:
            continue
        m = _LOG_PENDING_RE.match(line)
        if m:
            result["pending_log_flushes"] = int(m.group(1))
            result["pending_checkpoint_writes"] = int(m.group(2))
            matched += 1
            continue
        m = _LOG_IO_RE.match(line)
        if m:
            result["log_io_done"] = int(m.group(1))
            result["log_io_per_second"] = float(m.group(2))
            matched += 1

    lsn = result["fields"]["log_sequence_number"]
    checkpoint = result["fields"]["last_checkpoint_at"]
    if lsn is not None and checkpoint is not None:
        age = lsn - checkpoint
        if age >= 0:
            result["checkpoint_age_bytes"] = age
            result["checkpoint_age_status"] = "ok"
        else:
            result["checkpoint_age_status"] = "unrecognized"
    elif lsn is not None or checkpoint is not None:
        result["checkpoint_age_status"] = "insufficient_fields"

    if lsn is not None and matched:
        result["status"] = "parsed"
    elif matched:
        result["status"] = "partial"
    return result


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def parser_limits() -> List[str]:
    """Limits a reader must know before acting on this parser's output."""
    return [
        "source retains only the MOST RECENT deadlock and the MOST RECENT foreign key "
        "error; earlier events are unrecoverable from this command (MySQL 8.4 manual 17.17.3)",
        "both sections are cleared by a server restart, so 'absent' is never proof that "
        "no such event ever occurred",
        "server truncates SHOW ENGINE INNODB STATUS output at 1MB; when truncated, "
        "sections may be missing or cut mid-block (17.17.3). The server-side count is "
        "the Innodb_truncated_status_writes status variable",
        "auto-commit, non-locking, read-only (AC-NL-RO) transactions are not listed in "
        "this output at all (MySQL 8.4 manual 10.5.3)",
        "output format is not a stable API and varies by version/fork: for example the "
        "post-timestamp thread identifier is hexadecimal (0x...) in earlier 8.0 releases "
        "and decimal in later ones. Unmatched layouts are reported as 'unrecognized', "
        "never guessed",
        "timestamps carry no timezone and are returned verbatim; they must not be read as UTC",
        "SQL statement text, SQL literals, record column values (hex/asc), accounts and "
        "host names are intentionally not returned -- statements appear only as length, "
        "SHA-256 prefix and a whitelisted leading keyword",
        "schema/table/index/constraint names are returned only if they match a strict "
        "identifier pattern; otherwise the field is null with status 'rejected_unsafe'",
        "a snapshot is a point-in-time sample, not a time series: deadlock frequency must "
        "come from the innodb_metrics.lock_deadlocks counter, not from this section",
        "this parser is read-only and executes nothing; it never reproduces the raw text",
        "SEMAPHORES counters (OS WAIT ARRAY reservation/signal counts, RW-latch "
        "spins/rounds/OS waits) are cumulative since server start, so one snapshot "
        "yields no rate: two snapshots are required to show latch contention growing",
        "the SEMAPHORES waiter lines exist only while threads are blocked at that "
        "instant; an empty current_waiters list is not proof that no latch wait "
        "occurred, and the source_file/source_line pairs are InnoDB internals whose "
        "names change between versions",
        "LOG checkpoint_age_bytes is a byte distance in the redo log, not a duration, "
        "and this section does not print the redo capacity it must be compared "
        "against (innodb_redo_log_capacity, or innodb_log_file_size * "
        "innodb_log_files_in_group before 8.0.30)",
        "the LOG section layout changed in 8.0.30 (the pre-8.0.30 'pending log "
        "flushes' line and the newer 'Log buffer assigned/completed up to' lines do "
        "not coexist); fields absent in a given version are reported as null, never "
        "as zero",
    ]


def parse_engine_details(
    raw_status_text: Optional[str],
    *,
    max_input_bytes: int = MAX_INPUT_BYTES,
) -> Dict[str, Any]:
    """Parse SHOW ENGINE INNODB STATUS text into a bounded, redacted structure.

    Pure function: no DB, no network, no filesystem, no environment access.
    Never raises on malformed input -- unparseable content is reported through
    the parsed/partial/unrecognized/absent status taxonomy instead.
    """
    bounded = {"input": False, "lines": False, "transactions": False, "locks": False,
               "semaphore_waiters": False}

    if raw_status_text is None:
        text = ""
        input_status = "absent"
    elif not isinstance(raw_status_text, str):
        text = ""
        input_status = "unrecognized"
    else:
        text = raw_status_text
        input_status = "ok"

    encoded = text.encode("utf-8", "replace")
    input_bytes = len(encoded)
    if input_bytes > max_input_bytes:
        text = encoded[:max_input_bytes].decode("utf-8", "replace")
        bounded["input"] = True

    lines = text.splitlines()
    if len(lines) > MAX_PARSED_LINES:
        lines = lines[:MAX_PARSED_LINES]
        bounded["lines"] = True

    header_present = any(_MONITOR_HEADER_MARKER in ln for ln in lines[:20])
    footer_present = any(ln.strip() == _FOOTER_MARKER for ln in lines)
    sections = _split_sections(lines)
    recognized_sections = sorted(k for k in sections if k != _FOOTER_MARKER)
    truncation_suspected = bool(lines) and not footer_present

    if input_status == "unrecognized":
        snapshot_status = "unrecognized"
    elif not lines:
        # No output at all: nothing to report, as opposed to an unreadable format.
        snapshot_status = "absent"
    elif header_present and recognized_sections:
        snapshot_status = "parsed"
    elif recognized_sections or header_present:
        snapshot_status = "partial"
    else:
        snapshot_status = "unrecognized"

    if "LATEST DETECTED DEADLOCK" in sections:
        deadlock = _parse_deadlock_section(sections["LATEST DETECTED DEADLOCK"], bounded)
    else:
        deadlock = {"status": "absent", "absent_meaning": _ABSENT_MEANING}

    if "LATEST FOREIGN KEY ERROR" in sections:
        fk_error = _parse_fk_section(sections["LATEST FOREIGN KEY ERROR"], bounded)
    else:
        fk_error = {"status": "absent", "absent_meaning": _ABSENT_MEANING}

    if "SEMAPHORES" in sections:
        semaphores = _parse_semaphores_section(sections["SEMAPHORES"], bounded)
    else:
        semaphores = {"status": "absent", "absent_meaning": _SECTION_ABSENT_MEANING}

    if "LOG" in sections:
        log = _parse_log_section(sections["LOG"], bounded)
    else:
        log = {"status": "absent", "absent_meaning": _SECTION_ABSENT_MEANING}

    return {
        "parser_contract_version": PARSER_CONTRACT_VERSION,
        "snapshot": {
            "status": snapshot_status,
            "monitor_header_present": header_present,
            "end_marker_present": footer_present,
            "server_truncation_suspected": truncation_suspected,
            "server_truncation_note": (
                "END OF INNODB MONITOR OUTPUT was not found. The server truncates this "
                "output at 1MB (MySQL 8.4 manual 17.17.3); check the "
                "Innodb_truncated_status_writes status variable to confirm"
            ) if truncation_suspected else None,
            "point_in_time_only": True,
        },
        "input_bounds": {
            "input_status": input_status,
            "input_bytes": input_bytes,
            "max_input_bytes": max_input_bytes,
            "truncated_by_parser": bounded["input"],
            "lines_considered": len(lines),
            "max_lines": MAX_PARSED_LINES,
            "lines_truncated_by_parser": bounded["lines"],
        },
        "result_bounds": {
            "max_transactions": MAX_TRANSACTIONS,
            "max_locks_per_transaction": MAX_LOCKS_PER_TRANSACTION,
            "transactions_truncated": bounded["transactions"],
            "locks_truncated": bounded["locks"],
            "max_semaphore_waiters": MAX_SEMAPHORE_WAITERS,
            "semaphore_waiters_truncated": bounded["semaphore_waiters"],
        },
        "sections": {
            "official_section_names": list(OFFICIAL_SECTIONS),
            "recognized_in_snapshot": recognized_sections,
            "parsed_by_this_tool": list(PARSED_SECTIONS),
            "present_but_not_parsed": [
                name for name in recognized_sections
                if name not in PARSED_SECTIONS
            ],
        },
        "latest_detected_deadlock": deadlock,
        "latest_foreign_key_error": fk_error,
        "semaphores": semaphores,
        "log": log,
        "redaction": {
            "raw_output_returned": False,
            "sql_text_returned": False,
            "row_values_returned": False,
            "account_or_host_returned": False,
            "statement_representation": "length + sha256 prefix + whitelisted leading keyword",
        },
        "parser_limits": parser_limits(),
        "official_references": [
            "MySQL 8.4 Reference Manual 17.17.3 InnoDB Standard Monitor and Lock Monitor "
            "Output (printed pp.3281-3285)",
            "MySQL 8.4 Reference Manual 15.7.7.16 SHOW ENGINE Statement -- requires the "
            "PROCESS privilege (printed p.2877)",
            "MySQL 8.4 Reference Manual 17.7.1 InnoDB Locking -- lock modes (printed pp.3031-3034)",
            "MySQL 8.4 Reference Manual 17.7.5 Deadlocks in InnoDB (printed pp.3050-3051)",
            "MySQL 8.4 Reference Manual Server Status Variables -- "
            "Innodb_truncated_status_writes (printed p.922)",
        ],
    }
