#!/usr/bin/env python3
"""Lua 5.1 EXECUTION tests for the generated console-registry block (mock redis; NOT a real Redis/Valkey).

Runtime: ``from lupa import lua51; lua51.LuaRuntime()`` only (never the default lupa runtime, which may
be Lua 5.5 or LuaJIT). Syntax gate = ``loadstring`` (Lua 5.1 ``load`` takes a function, not a string) and
is a SEPARATE test class from behaviour tests. Scripts run inside a Redis-like global sandbox
(undefined-global reads / global writes raise; os, io, load*, dofile, require removed; `debug` stays because lupa itself reads it, and is excluded statically).

Evidence grade: B (Lua 5.1 + mock). Real Valkey/Redis EVAL, ElastiCache NOSCRIPT/ACL and the
exporter scrape are NOT covered here.

SKIP IS NOT COMPLETION EVIDENCE: run with DBOPS_REQUIRE_LUA=1 to turn a missing lupa.lua51 into an error.
Product root (original Lua + fixtures): $DBOPS_PRODUCT_ROOT (default: this file's repo root).
"""
import hashlib
import importlib.util
import math
import os
from pathlib import Path
import random
import re
import subprocess
import sys
import tempfile
import time
import unittest

sys.dont_write_bytecode = True  # never write __pycache__ into the frozen product tree

SCRIPTS = Path(__file__).resolve().parents[1]
ROOT = Path(__file__).resolve().parents[2]


def _product_root():
    """Product root holding the original Lua + fixtures: $DBOPS_PRODUCT_ROOT, default this repo root."""
    return Path(os.environ.get("DBOPS_PRODUCT_ROOT", str(ROOT)))


def _run_command(argv, **kwargs):
    """Run a test command from a list-form argv (never a shell string) with subprocess.run's own semantics."""
    if not isinstance(argv, list):
        raise TypeError("argv must be a list")
    call = [argv]
    return subprocess.run(*call, **kwargs)


PRODUCT = _product_root()
sys.path.insert(0, str(SCRIPTS / "lib"))
import dbops_redis_scripts as M  # noqa: E402

REQUIRE_LUA = os.environ.get("DBOPS_REQUIRE_LUA") == "1"
try:
    from lupa import lua51 as LUA
    LUA_ERR = ""
except Exception as exc:  # pragma: no cover - depends on interpreter
    LUA = None
    LUA_ERR = repr(exc)


def setUpModule():
    if LUA is None and REQUIRE_LUA:
        raise RuntimeError("DBOPS_REQUIRE_LUA=1 but lupa.lua51 is unavailable: %s" % LUA_ERR)


needs_lua = unittest.skipIf(LUA is None, "lupa.lua51 unavailable (SKIP is NOT completion evidence)")

BASE_PATH = PRODUCT / "custom-metrics/redis/redis-custom-metrics.lua"
BASE = BASE_PATH.read_bytes()
FIELDS = list(M.INFO_FIELDS)
INT_FIELDS = [f for f, k in M.INFO_FIELDS.items() if k == "int"]
FLOAT_FIELDS = [f for f, k in M.INFO_FIELDS.items() if k == "float"]


def _load_product_fixtures():
    path = PRODUCT / "scripts/tests/test_redis_lua_metrics.py"
    spec = importlib.util.spec_from_file_location("product_lua_fixtures", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


PF = _load_product_fixtures()  # read-only: INFO_BASE/SLOWLOG/MEMORY_STATS/COMMANDLOG/CLUSTER_NODES fixtures
ALLOWED_HEADS = {"INFO", "SLOWLOG GET", "MEMORY STATS", "CLUSTER INFO", "CLUSTER NODES", "COMMANDLOG GET"}
INFO_FAIL_MODES = ("err", "false", "nil", "status", "number", "empty_table")

# ------------------------------------------------------------------------------------------ helpers


def mk_registry(fields, enabled=None):
    items = [{"id": "console_f%02d" % i, "command": "INFO_FIELD", "args": {"field": f},
              "enabled": True if enabled is None else enabled[i], "description": "t%d" % i}
             for i, f in enumerate(fields)]
    return M.dump_registry(items)


def render_fields(fields, enabled=None):
    return M.render(BASE, mk_registry(fields, enabled))


def base_info(vkver="8.1.2", cluster="0"):
    return PF.INFO_BASE.format(cluster=cluster, vkver=vkver, paused="none", paused_ms=0)


def set_field(text, name, value, eol="\r\n"):
    text = re.sub(r"(?m)^%s:[^\r\n]*(\r\n|\n|$)" % re.escape(name), "", text)
    return text if value is None else text + "%s:%s%s" % (name, value, eol)


def to_lua(rt, value):
    if isinstance(value, (list, tuple)):
        return rt.table_from([to_lua(rt, v) for v in value])
    return value


STRICT_SANDBOX = """
os = nil; io = nil; load = nil; loadfile = nil; dofile = nil; require = nil; package = nil
loadstring = nil; module = nil
setmetatable(_G, {
  __index = function(_, k) error("Script attempted to access nonexistent global variable '" .. tostring(k) .. "'", 2) end,
  __newindex = function(_, k) error("Attempt to modify global '" .. tostring(k) .. "'", 2) end,
})
"""


class Run:
    def __init__(self, flat, calls, unexpected):
        self.flat, self.calls, self.unexpected = flat, calls, unexpected

    @property
    def pairs(self):
        return list(zip(self.flat[0::2], self.flat[1::2]))

    @property
    def map(self):
        return dict(self.pairs)

    @property
    def heads(self):
        out = []
        for _, argv in self.calls:
            cmd = argv[0].upper()
            out.append(" ".join(argv[:2]).upper() if cmd in ("SLOWLOG", "MEMORY", "CLUSTER", "COMMANDLOG") else cmd)
        return out


def _info_reply(rt, mode, text):
    if mode == "ok":
        return text
    if mode == "err":
        return rt.table_from({"err": "ERR info denied"})
    if mode == "false":
        return False  # RESP2 nil bulk reply
    if mode == "nil":
        return None
    if mode == "status":
        return rt.table_from({"ok": "OK"})
    if mode == "number":
        return 7
    if mode == "empty_table":
        return rt.table_from({})
    raise AssertionError(mode)


def run_lua(src, info=None, info_mode="ok", vkver="8.1.2", cluster="0", deny=(), prelude="", strict=True):
    rt = LUA.LuaRuntime(unpack_returned_tuples=False)
    calls, unexpected = [], []
    info_text = base_info(vkver, cluster) if info is None else info

    def make(kind):
        def dispatch(*args):
            argv = [str(a) for a in args]
            calls.append((kind, argv))
            cmd = argv[0].upper()
            head = " ".join(argv[:2]).upper()
            if cmd in deny or head in deny:
                return rt.table_from({"err": "ERR command not allowed (mock)"})
            if cmd == "INFO":
                return _info_reply(rt, info_mode, info_text)
            if head == "SLOWLOG GET":
                return to_lua(rt, PF.SLOWLOG[: int(float(argv[2]))])
            if head == "MEMORY STATS":
                return to_lua(rt, PF.MEMORY_STATS)
            if head == "COMMANDLOG GET":
                return to_lua(rt, PF.COMMANDLOG.get(argv[3], []))
            if head == "CLUSTER INFO":
                return "cluster_state:ok\r\ncluster_slots_ok:16384\r\ncluster_known_nodes:3\r\n"
            if head == "CLUSTER NODES":
                return PF.CLUSTER_NODES
            unexpected.append(argv)
            return rt.table_from({"err": "ERR unexpected command in mock: %s" % head})
        return dispatch

    g = rt.globals()
    g.redis = rt.table_from({"call": make("call"), "pcall": make("pcall")})
    g.KEYS = rt.table_from([])
    g.ARGV = rt.table_from([])
    loader = rt.eval("function(s) local f, e = loadstring(s, '=script'); if not f then error(e) end; return f end")
    if prelude:
        rt.execute(prelude)
    fn = loader(src)
    if strict:
        rt.execute(STRICT_SANDBOX)
    result = fn()
    flat = [result[i] for i in range(1, len(result) + 1)]
    return Run(flat, calls, unexpected)


def syntax_gate(src):
    rt = LUA.LuaRuntime(unpack_returned_tuples=False)
    fn = rt.eval("function(s) local f, e = loadstring(s, '=gate'); if f then return 'OK' end return 'ERR:' .. tostring(e) end")
    return fn(src)


def model_extract(raw_info, name):
    s = "\n" + raw_info + "\n"
    i = s.find("\n" + name + ":")
    if i < 0:
        return None
    return re.match(r"[^\r\n]*", s[i + len(name) + 2:]).group(0)


def model_value(kind, tok):
    if tok is None or len(tok.encode("utf-8")) > 24:
        return None
    ok = re.fullmatch(r"-?[0-9]+", tok) is not None
    if not ok and kind == "float":
        ok = re.fullmatch(r"-?[0-9]+\.[0-9]+", tok) is not None
    if not ok:
        return None
    v = float(tok)
    if math.isnan(v) or math.isinf(v):
        return None
    return ("%.15g" if kind == "float" else "%.0f") % v


def contract(case, run):
    case.assertEqual(len(run.flat) % 2, 0, "odd-length return")
    keys = run.flat[0::2]
    case.assertEqual(len(keys), len(set(keys)), "duplicate keys")
    for k, v in run.pairs:
        case.assertIsInstance(k, str)
        case.assertIsInstance(v, str)
        f = float(v)
        case.assertFalse(math.isnan(f) or math.isinf(f), (k, v))
    case.assertEqual(run.unexpected, [])


# ------------------------------------------------------------------------------ Lua lexer
_ID = re.compile(rb"[A-Za-z_][A-Za-z0-9_]*")
_NUM = re.compile(rb"0[xX][0-9a-fA-F]+|[0-9]+(?:\.[0-9]*)?(?:[eE][+-]?[0-9]+)?|\.[0-9]+(?:[eE][+-]?[0-9]+)?")
_LONG_OPEN = re.compile(rb"\[(=*)\[")
_ESC = {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"\\": b"\\", b'"': b'"', b"'": b"'", b"a": b"\a", b"b": b"\b",
        b"f": b"\f", b"v": b"\v", b"\n": b"\n"}
_MULTI = (b"...", b"..", b"==", b"~=", b"<=", b">=")


def _unescape(raw):
    out, i = bytearray(), 0
    while i < len(raw):
        c = raw[i:i + 1]
        if c != b"\\":
            out += c
            i += 1
            continue
        d = raw[i + 1:i + 2]
        if d.isdigit():
            j = i + 1
            while j < len(raw) and j < i + 4 and raw[j:j + 1].isdigit():
                j += 1
            out.append(int(raw[i + 1:j]) & 0xFF)
            i = j
        else:
            out += _ESC.get(d, d)
            i += 2
    return bytes(out)


def lex(src):
    """Tokens (kind, text): comments/whitespace dropped, strings unescaped, long brackets handled."""
    i, n, out = 0, len(src), []
    while i < n:
        c = src[i:i + 1]
        if c in (b" ", b"\t", b"\r", b"\n", b"\f", b"\v"):
            i += 1
            continue
        if src.startswith(b"--", i):
            m = _LONG_OPEN.match(src, i + 2)
            if m:
                close = b"]" + m.group(1) + b"]"
                j = src.find(close, m.end())
                if j < 0:
                    raise ValueError("unterminated long comment")
                i = j + len(close)
            else:
                j = src.find(b"\n", i)
                i = n if j < 0 else j + 1
            continue
        if c in (b'"', b"'"):
            j = i + 1
            while True:
                if j >= n or src[j:j + 1] == b"\n":
                    raise ValueError("unterminated string at %d" % i)
                ch = src[j:j + 1]
                if ch == b"\\":
                    j += 2
                    continue
                if ch == c:
                    break
                j += 1
            out.append(("str", _unescape(src[i + 1:j]).decode("utf-8", "replace")))
            i = j + 1
            continue
        m = _LONG_OPEN.match(src, i) if c == b"[" else None
        if m:
            close = b"]" + m.group(1) + b"]"
            j = src.find(close, m.end())
            if j < 0:
                raise ValueError("unterminated long string")
            out.append(("str", src[m.end():j].decode("utf-8", "replace")))
            i = j + len(close)
            continue
        m = _ID.match(src, i)
        if m:
            out.append(("id", m.group(0).decode()))
            i = m.end()
            continue
        m = _NUM.match(src, i)
        if m:
            out.append(("num", m.group(0).decode()))
            i = m.end()
            continue
        for op in _MULTI:
            if src.startswith(op, i):
                out.append(("op", op.decode()))
                i += len(op)
                break
        else:
            out.append(("op", c.decode("latin-1")))
            i += 1
    return out


def call_sites(src):
    """Every use of ``redis`` / ``safecall`` as a lexical call site. Anything that is not a plain call
    (alias, indexing, passing as value, table/vararg/non-literal args) is reported explicitly."""
    t = lex(src)
    sites, i = [], 0
    while i < len(t):
        kind, val = t[i]
        if kind == "id" and val in ("redis", "safecall"):
            if val == "safecall" and i and t[i - 1] == ("id", "function"):
                i += 1
                continue
            if i and t[i - 1] == ("op", "."):
                sites.append(("ALIAS", "." + val))
                i += 1
                continue
            j, name = i + 1, val
            if val == "redis":
                if j + 1 < len(t) and t[j] == ("op", ".") and t[j + 1][0] == "id" and t[j + 1][1] in ("call", "pcall"):
                    name, j = "redis." + t[j + 1][1], j + 2
                else:
                    sites.append(("ALIAS", "redis"))
                    i += 1
                    continue
            if j < len(t) and t[j] == ("op", "("):
                depth, args, cur, k = 0, [], [], j
                while k < len(t):
                    tk = t[k]
                    if tk[0] == "op" and tk[1] in "([{":
                        depth += 1
                        if depth > 1:
                            cur.append(tk)
                    elif tk[0] == "op" and tk[1] in ")]}":
                        depth -= 1
                        if depth == 0:
                            break
                        cur.append(tk)
                    elif tk == ("op", ",") and depth == 1:
                        args.append(cur)
                        cur = []
                    else:
                        cur.append(tk)
                    k += 1
                else:
                    raise ValueError("unbalanced call")
                if cur or args:
                    args.append(cur)
                norm = tuple(("S", a[0][1]) if len(a) == 1 and a[0][0] == "str" else ("X", " ".join(x[1] for x in a)) for a in args)
                sites.append((name, norm))
                i = k + 1
                continue
            if j < len(t) and t[j][0] == "str":
                sites.append((name, (("S", t[j][1]),)))
            elif j < len(t) and t[j] == ("op", "{"):
                sites.append((name, (("X", "{table}"),)))
            else:
                sites.append(("REF", name))
        i += 1
    return sites


def block_of(rendered):
    b = rendered.index(M.MARK_BEGIN)
    e = rendered.index(M.MARK_END) + len(M.MARK_END)
    return rendered[:b], rendered[b:e], rendered[e:]


# =============================================================================== A. syntax gate (separate class)
@needs_lua
class LuaRuntimeAndSyntaxGateTest(unittest.TestCase):
    def test_runtime_is_lua51_not_luajit_or_newer(self):
        rt = LUA.LuaRuntime(unpack_returned_tuples=False)
        self.assertEqual(rt.eval("_VERSION"), "Lua 5.1")
        self.assertIsNone(rt.eval("jit"))
        self.assertTrue(rt.eval("function() local ok = pcall(load, 'return 1'); return not ok end")(),
                        "5.1 load() must reject a string (the product test's load(src) is NOT a 5.1 gate)")

    def test_syntax_gate_negative_controls_are_rejected(self):
        good = render_fields(FIELDS[:2])
        for label, src in (("5.2 goto", b"goto x ::x::"), ("5.3 floor div", b"local x = 1 // 2"), ("5.3 bitand", b"local x = 1 & 2"),
                           ("missing end", b"if true then"), ("rendered truncated inside a call", good[: good.index(b'console_info("console_f01"') + 15]),
                           ("rendered with block end removed", good.replace(b"\nend\n-- <<<", b"\n-- <<<"))):
            self.assertTrue(syntax_gate(src).startswith("ERR:"), label)

    def test_base_zero_one_twenty_and_all_fields_compile(self):
        self.assertEqual(syntax_gate(BASE), "OK")
        self.assertEqual(syntax_gate(M.render(BASE, M.dump_registry([]))), "OK")
        self.assertEqual(syntax_gate(render_fields(FIELDS[:1])), "OK")
        self.assertEqual(syntax_gate(render_fields(FIELDS[:20])), "OK")
        self.assertEqual(syntax_gate(render_fields(FIELDS[:20], enabled=[i % 2 == 0 for i in range(20)])), "OK")
        for lo in range(0, len(FIELDS), 20):
            self.assertEqual(syntax_gate(render_fields(FIELDS[lo:lo + 20])), "OK", lo)

    def test_each_field_renders_a_compilable_one_item_script(self):
        for f in FIELDS:
            self.assertEqual(syntax_gate(render_fields([f])), "OK", f)


# =============================================================================== B. zero-item identity
@needs_lua
class ZeroItemIdentityTest(unittest.TestCase):
    SCENARIOS = (dict(), dict(cluster="1"), dict(vkver="8.0.9"), dict(vkver=None), dict(vkver="7.2.4", cluster="1"))

    @staticmethod
    def info_for(sc):
        vk = sc.get("vkver", "8.1.2")
        text = base_info(vk or "8.1.2", sc.get("cluster", "0"))
        return set_field(text, "valkey_version", None) if vk is None else text

    def test_zero_and_all_disabled_registries_are_byte_identical(self):
        for reg in (M.dump_registry([]), mk_registry(FIELDS[:3], enabled=[False] * 3), mk_registry(FIELDS[:20], enabled=[False] * 20)):
            self.assertEqual(M.render(BASE, reg), BASE)
        with self.assertRaises(M.RegistryError):
            M.render(BASE, None)
        self.assertEqual(hashlib.sha256(M.render(BASE, M.dump_registry([]))).hexdigest(), hashlib.sha256(BASE).hexdigest())

    def test_execution_is_identical_to_original_across_scenarios(self):
        zero = M.render(BASE, M.dump_registry([]))
        for sc in self.SCENARIOS:
            a = run_lua(BASE, info=self.info_for(sc), cluster=sc.get("cluster", "0"))
            b = run_lua(zero, info=self.info_for(sc), cluster=sc.get("cluster", "0"))
            self.assertEqual((a.flat, a.calls), (b.flat, b.calls), sc)
            contract(self, a)
            self.assertFalse([k for k in a.flat[0::2] if k.startswith("console_")], "base must not emit console_ keys")


# =============================================================================== C. INFO failure
@needs_lua
class InfoFailureTest(unittest.TestCase):
    def test_exactly_two_elements_and_no_further_calls_for_every_failure_shape(self):
        for mode in INFO_FAIL_MODES:
            for label, src in (("base", BASE), ("1 item", render_fields(FIELDS[:1])), ("20 items", render_fields(FIELDS[:20]))):
                r = run_lua(src, info_mode=mode)
                self.assertEqual(r.flat, ["script_info_ok", "0"], (mode, label))
                self.assertEqual(r.calls, [("pcall", ["INFO"])], (mode, label))
                self.assertEqual(r.unexpected, [])

    def test_empty_info_string_is_not_a_failure_and_forges_no_console_key(self):
        r = run_lua(render_fields(FIELDS[:20]), info="")
        self.assertEqual(r.map.get("script_info_ok"), "1")
        self.assertFalse([k for k in r.map if k.startswith("console_")])
        contract(self, r)


# =============================================================================== D. zero extra commands
@needs_lua
class NoExtraCommandsTest(unittest.TestCase):
    @staticmethod
    def info(vkver, cluster="0"):
        text = base_info(vkver or "8.1.2", cluster)
        return set_field(text, "valkey_version", None) if vkver is None else text

    def test_call_log_of_registered_items_equals_original_for_every_version_and_mode(self):
        r20, r1 = render_fields(FIELDS[:20]), render_fields(FIELDS[:1])
        expected_cl = {"8.1.2": 2, "8.1.0": 2, "8.10.0": 2, "9.0.0": 2, "8.0.9": 0, "7.2.4": 0, "8.0.99": 0, None: 0}
        for vk, n_cl in expected_cl.items():
            for cluster in ("0", "1"):
                info = self.info(vk, cluster)
                base = run_lua(BASE, info=info, cluster=cluster)
                for label, src in (("20", r20), ("1", r1)):
                    got = run_lua(src, info=info, cluster=cluster)
                    self.assertEqual(got.calls, base.calls, (vk, cluster, label))
                self.assertEqual(base.heads.count("COMMANDLOG GET"), n_cl, (vk, cluster))
                self.assertEqual(base.heads.count("INFO"), 1)
                self.assertEqual(base.heads.count("CLUSTER INFO"), 1 if cluster == "1" else 0, (vk, cluster))
                self.assertTrue(set(base.heads) <= ALLOWED_HEADS, base.heads)
                self.assertEqual({k for k, _ in base.calls}, {"pcall"}, "no redis.call anywhere")

    def test_exact_original_call_sequence_is_preserved(self):
        got = run_lua(render_fields(FIELDS[:20]))
        self.assertEqual(got.heads, ["INFO", "SLOWLOG GET", "MEMORY STATS", "COMMANDLOG GET", "COMMANDLOG GET"])
        self.assertEqual([int(float(got.calls[i][1][2])) for i in (1, 3, 4)], [32, 32, 32])
        self.assertEqual([got.calls[i][1][3] for i in (3, 4)], ["large-request", "large-reply"])

    def test_twenty_registered_items_add_zero_commands_even_when_every_other_command_fails(self):
        deny = ("SLOWLOG GET", "MEMORY STATS", "COMMANDLOG GET")
        info = base_info()
        for f in FIELDS[:20]:
            info = set_field(info, f, "3" if M.INFO_FIELDS[f] == "int" else "3.5")
        base = run_lua(BASE, info=info, deny=deny)
        got = run_lua(render_fields(FIELDS[:20]), info=info, deny=deny)
        self.assertEqual(got.calls, base.calls)
        self.assertEqual(got.flat[: len(base.flat)], base.flat)
        self.assertEqual(len([k for k in got.map if k.startswith("console_")]), 20)

    def test_info_is_read_once_and_block_never_references_redis(self):
        rendered = render_fields(FIELDS[:20])
        self.assertEqual(run_lua(rendered).heads.count("INFO"), 1)
        ids = {v for k, v in lex(block_of(rendered)[1]) if k == "id"}
        self.assertFalse(ids & {"redis", "safecall", "KEYS", "ARGV"})


# =============================================================================== D2. base-edit interaction
@needs_lua
class BaseEditInteractionTest(unittest.TestCase):
    """The F2-missingness base edit (replication lag guard, clients_paused_timeout_ms without `or 0`) runs
    BEFORE the splice point. Whatever the base emits there, the rendered script must emit the identical
    prefix, the identical call log, and then ONLY console_ keys (no zero forged for an absent INFO line)."""

    WATCH = ["master_repl_offset", "repl_backlog_size", "repl_backlog_histlen", "connected_slaves", "connected_clients",
             "maxclients", "used_memory", "mem_fragmentation_ratio", "uptime_in_seconds", "loading"]

    @staticmethod
    def info(paused="none", paused_ms=0, drop=()):
        text = PF.INFO_BASE.format(cluster="0", vkver="8.1.2", paused=paused, paused_ms=paused_ms)
        for name in drop:
            text = set_field(text, name, None)
        return text

    def check(self, info, label):
        base = run_lua(BASE, info=info)
        got = run_lua(render_fields(self.WATCH), info=info)
        self.assertEqual(got.calls, base.calls, label)
        self.assertEqual(got.flat[: len(base.flat)], base.flat, label)
        tail = got.pairs[len(base.pairs):]
        self.assertTrue(all(k.startswith("console_") for k, _ in tail), (label, tail))
        self.assertEqual(sorted(k for k, _ in tail),
                         sorted("console_f%02d" % i for i, f in enumerate(self.WATCH)
                                if model_value(M.INFO_FIELDS[f], model_extract(info, f)) is not None), label)
        for i, f in enumerate(self.WATCH):
            want = model_value(M.INFO_FIELDS[f], model_extract(info, f))
            self.assertEqual(got.map.get("console_f%02d" % i), want, (label, f))
        contract(self, got)
        return base, got

    def test_replication_without_master_repl_offset_adds_only_present_console_keys(self):
        base, got = self.check(self.info(drop=("master_repl_offset",)), "no master_repl_offset")
        self.assertNotIn("console_f00", got.map, "absent INFO line must stay absent, never 0")

    def test_replication_with_master_repl_offset(self):
        base, got = self.check(self.info(), "full replication")
        self.assertEqual(got.map["console_f00"], "1001000")

    def test_replication_without_any_replication_section_values(self):
        self.check(self.info(drop=("master_repl_offset", "repl_backlog_histlen", "repl_backlog_size", "connected_slaves")), "no replication fields")

    def test_paused_actions_without_timeout_field(self):
        text = self.info(paused="write")
        self.check(set_field(text, "paused_timeout_milliseconds", None), "paused write, no timeout line")

    def test_paused_actions_with_timeout_field_and_all_pause(self):
        self.check(self.info(paused="write", paused_ms=5000), "paused write 5000")
        self.check(self.info(paused="all", paused_ms=0), "paused all 0")

    def test_every_watch_field_missing_leaves_the_base_output_untouched(self):
        base, got = self.check(self.info(drop=tuple(self.WATCH)), "all watched fields absent")
        self.assertEqual(got.flat, base.flat)


# =============================================================================== E. values / boundaries / isolation
@needs_lua
class ValueSemanticsTest(unittest.TestCase):
    def one(self, field, token, eol="\r\n"):
        info = set_field(base_info(), field, token, eol)
        run = run_lua(render_fields([field]), info=info)
        contract(self, run)
        return run.map.get("console_f00")

    def test_present_values_and_placement_after_unchanged_base_output(self):
        fields = ["connected_clients", "maxclients", "mem_fragmentation_ratio"]
        info = set_field(set_field(set_field(base_info(), "connected_clients", "120"), "maxclients", "-5"), "mem_fragmentation_ratio", "1.50")
        base = run_lua(BASE, info=info)
        got = run_lua(render_fields(fields), info=info)
        self.assertEqual(got.flat[: len(base.flat)], base.flat, "original keys/values/order unchanged")
        self.assertEqual(got.flat[len(base.flat):], ["console_f00", "120", "console_f01", "-5", "console_f02", "1.5"])
        contract(self, got)

    def test_absent_field_is_missing_never_zero(self):
        info = set_field(base_info(), "connected_clients", None)
        got = run_lua(render_fields(["connected_clients", "maxclients"]), info=info)
        self.assertNotIn("console_f00", got.map)
        self.assertIn("console_f01", got.map)

    def test_boundary_tokens_exact_expectations(self):
        cases = [
            ("int", "0", "0"), ("int", "-5", "-5"), ("int", "007", "7"), ("int", "2147483648", "2147483648"),
            ("int", "3000000000", "3000000000"), ("int", "9007199254740993", "9007199254740992"),
            ("int", "9" * 24, "%.0f" % float("9" * 24)), ("int", "9" * 25, None), ("int", "-" + "9" * 23, "%.0f" % float("-" + "9" * 23)),
            ("int", "-" + "9" * 24, None), ("int", "1" * 400, None),
            ("int", "1.5", None), ("int", "1e5", None), ("int", "+5", None), ("int", "0x10", None), ("int", "", None), ("int", " 5", None),
            ("int", "5 ", None), ("int", "1.2G", None), ("int", "96%", None), ("int", "-", None), ("int", "--5", None),
            ("int", "nan", None), ("int", "NaN", None), ("int", "inf", None), ("int", "-inf", None), ("int", "Infinity", None),
            ("int", "\uff15", None), ("int", "\u0663", None),
            ("float", "1.50", "1.5"), ("float", "0.00", "0"), ("float", "-1.25", "-1.25"), ("float", "7", "7"),
            ("float", "123456789.123456789", "123456789.123457"), ("float", "0." + "1" * 22, "%.15g" % float("0." + "1" * 22)),
            ("float", "0." + "1" * 23, None), ("float", "1.", None), ("float", ".5", None), ("float", "1e5", None), ("float", "1.2.3", None),
            ("float", "1.5e3", None), ("float", "inf", None), ("float", "nan", None), ("float", "96%", None),
        ]
        for kind, tok, expected in cases:
            field = INT_FIELDS[1] if kind == "int" else FLOAT_FIELDS[0]
            self.assertEqual(self.one(field, tok), expected, (kind, tok))

    def test_nan_inf_and_strings_never_become_zero_or_a_key(self):
        for tok in ("nan", "-nan", "inf", "-inf", "Infinity", "1e999", "0x7ff", "ok", "yes", "none", "N/A", "1.2G", "96%"):
            for field in (INT_FIELDS[1], FLOAT_FIELDS[0]):
                self.assertIsNone(self.one(field, tok), (field, tok))

    def test_negative_zero_is_a_parseable_number(self):
        v = self.one("connected_clients", "-0")
        self.assertIn(v, ("-0", "0"))
        self.assertEqual(float(v), 0.0)

    def test_line_ending_and_position_variants(self):
        name = "connected_clients"
        self.assertEqual(self.one(name, "7", eol="\n"), "7")
        self.assertEqual(self.one(name, "7", eol="\r"), "7")
        self.assertEqual(self.one(name, "7", eol=""), "7", "last line without terminator")
        first = run_lua(render_fields([name]), info=name + ":9\r\nused_memory:1\r\n").map.get("console_f00")
        self.assertEqual(first, "9", "first line (no preceding newline in INFO)")
        self.assertEqual(run_lua(render_fields([name]), info=name + ":11").map.get("console_f00"), "11", "sole line, no terminator")

    def test_name_prefix_suffix_and_duplicate_semantics(self):
        info = set_field(set_field(set_field(base_info(), "used_memory", None), "used_memory_rss", "100"), "xused_memory", "55")
        self.assertNotIn("console_f00", run_lua(render_fields(["used_memory"]), info=info).map,
                         "used_memory must not match used_memory_rss / xused_memory")
        dup = set_field(base_info(), "connected_clients", "1") + "connected_clients:2\r\n"
        self.assertEqual(run_lua(render_fields(["connected_clients"]), info=dup).map["console_f00"], "1", "first line wins")
        noisy = set_field(base_info(), "connected_clients", None) + "# connected_clients:5\r\nX:connected_clients:5\r\n"
        self.assertNotIn("console_f00", run_lua(render_fields(["connected_clients"]), info=noisy).map)

    def test_expected_value_model_agrees_with_lua_for_corpus_and_seeded_fuzz(self):
        rng = random.Random(20261201)
        alphabet = "0123456789" * 3 + ".-+eExXnaifNIG% \t,"
        corpus = ["", "0", "-0", "5", "-5", "+5", "00", "007", "-", "--5", "5-", "1.5", "1.50", "-1.25", "1.", "1.2.3", ".5", "-.5", "0.0",
                  "1e5", "1E5", "1e-5", "0x10", "nan", "NaN", "inf", "-inf", "Infinity", "1.2G", "96%", "12k", "1,5", "1 5", " 5", "5 ", "\t5",
                  "9" * 23, "9" * 24, "9" * 25, "1" * 24, "-" + "9" * 23, "-" + "9" * 24, "1" * 400, "2147483647", "2147483648",
                  "-2147483649", "4294967296", "9007199254740993", "9223372036854775807", "\uff15", "\u0663", "1.5\u00e9"]
        corpus += ["".join(rng.choice(alphabet) for _ in range(rng.randint(0, 28))) for _ in range(350)]
        fi, ff = INT_FIELDS[1], FLOAT_FIELDS[0]
        src = render_fields([fi, ff])
        checked = 0
        for tok in corpus:
            info = set_field(set_field(base_info(), fi, tok), ff, tok)
            got = run_lua(src, info=info)
            contract(self, got)
            self.assertEqual(got.map.get("console_f00"), model_value("int", model_extract(info, fi)), ("int", tok))
            self.assertEqual(got.map.get("console_f01"), model_value("float", model_extract(info, ff)), ("float", tok))
            checked += 1
        self.assertGreaterEqual(checked, 380)

    def test_sweep_all_fields_with_valid_tokens_in_batches_of_twenty(self):
        for lo in range(0, len(FIELDS), 20):
            batch = FIELDS[lo:lo + 20]
            info = base_info()
            for f in batch:
                info = set_field(info, f, "42" if M.INFO_FIELDS[f] == "int" else "1.25")
            got = run_lua(render_fields(batch), info=info)
            contract(self, got)
            for i, f in enumerate(batch):
                self.assertEqual(got.map.get("console_f%02d" % i), "42" if M.INFO_FIELDS[f] == "int" else "1.25", f)

    def test_item_level_error_isolation_via_injected_faults(self):
        fields = ["connected_clients", "maxclients", "blocked_clients", "used_memory"]
        info = base_info()
        for f, v in zip(fields, ("10", "20", "13131313", "40")):
            info = set_field(info, f, v)
        fault_match = r'''local orig = string.match
string.match = function(s, p, ...)
  if p == "\n" .. "maxclients" .. ":([^\r\n]*)[\r\n]" then error("injected string.match fault") end
  return orig(s, p, ...)
end'''
        fault_tonum = r'''local orig_tn = tonumber
tonumber = function(v, ...)
  if v == "13131313" then error("injected tonumber fault") end
  return orig_tn(v, ...)
end'''
        values = ("10", "20", "13131313", "40")
        for prelude, missing in ((fault_match, "console_f01"), (fault_tonum, "console_f02")):
            base = run_lua(BASE, info=info, prelude=prelude)
            got = run_lua(render_fields(fields), info=info, prelude=prelude)
            self.assertEqual(got.flat[: len(base.flat)], base.flat, "original output unaffected by the item fault")
            self.assertNotIn(missing, got.map)
            self.assertEqual({k: v for k, v in got.map.items() if k.startswith("console_")},
                             {"console_f%02d" % i: v for i, v in enumerate(values) if "console_f%02d" % i != missing})
            self.assertEqual(got.calls, base.calls)
            contract(self, got)

    def test_cpu_sanity_on_large_info_is_not_catastrophic(self):
        info = base_info() + "".join("filler_key_%d:%d\r\n" % (i, i) for i in range(40000))
        r20 = render_fields(FIELDS[:20])
        t0 = time.perf_counter()
        base = run_lua(BASE, info=info)
        t1 = time.perf_counter()
        got = run_lua(r20, info=info)
        t2 = time.perf_counter()
        sys.stderr.write("PERF info=%d bytes base=%.3fs 20items=%.3fs (mock, single run, informational)\n" % (len(info), t1 - t0, t2 - t1))
        self.assertLess(t2 - t1, 10.0)
        self.assertEqual(got.flat[: len(base.flat)], base.flat)


# =============================================================================== F. static lexical whitelist
@needs_lua
class StaticLexicalWhitelistTest(unittest.TestCase):
    BLOCK_IDS = {"do", "local", "src", "nil", "if", "type", "info", "then", "end", "console_info", "function", "key", "name", "kind",
                 "pcall", "return", "string", "match", "len", "tok", "or", "num", "and", "tonumber", "n", "math", "huge", "putnum"}

    def test_base_call_sites_are_plain_literals_and_allowlisted(self):
        sites = call_sites(BASE)
        self.assertFalse([s for s in sites if s[0] in ("ALIAS", "REF")], sites)
        for name, args in sites:
            if args and args[0][0] == "S":
                self.assertIn(args[0][1], {"INFO", "SLOWLOG", "MEMORY", "CLUSTER", "COMMANDLOG"}, (name, args))
            else:
                self.assertEqual((name, args), ("redis.pcall", (("X", "..."),)), "only the vararg forward inside safecall")
        self.assertGreaterEqual(len(sites), 7)

    def test_rendered_call_sites_equal_original_for_one_twenty_and_all_fields(self):
        want = call_sites(BASE)
        for fields in (FIELDS[:1], FIELDS[:20], FIELDS[20:40], FIELDS[40:56]):
            self.assertEqual(call_sites(render_fields(fields)), want, fields[:2])

    def test_generated_block_has_closed_vocabulary_and_no_call_sites(self):
        items = FIELDS[:20]
        pre, blk, post = block_of(render_fields(items))
        self.assertEqual(call_sites(blk), [])
        toks = lex(blk)
        self.assertLessEqual({v for k, v in toks if k == "id"}, self.BLOCK_IDS)
        allowed = {"\n", ":([^\r\n]*)[\r\n]", "^%-?%d+$", "float", "^%-?%d+%.%d+$", "%.15g", "%.0f", "string"}
        for i, f in enumerate(items):
            allowed |= {"console_f%02d" % i, f, M.INFO_FIELDS[f]}
        self.assertLessEqual({v for k, v in toks if k == "str"}, allowed)
        self.assertFalse([v for k, v in toks if k == "op" and v in ("[", "{")], "no indexing/table constructors in the block")
        self.assertNotIn(b"'", blk)

    def test_outside_the_block_is_exactly_the_original(self):
        pre, blk, post = block_of(render_fields(FIELDS[:5]))
        self.assertEqual(pre + b"return r\n", BASE)
        self.assertEqual(post, b"return r\n")

    def test_lexer_catches_mutations_that_a_quote_and_case_bound_regex_misses(self):
        base_sites = call_sites(BASE)
        body, tail = BASE[:-len(b"\nreturn r\n")], b"\nreturn r\n"
        dangerous = {
            "single-quoted FLUSHALL": b"\nredis.call('FLUSHALL')",
            "lowercase keys": b'\nredis.call("keys", "*")',
            "space before paren": b'\nsafecall ("KEYS")',
            "variable argument": b'\nlocal c = "KEYS"; redis.call(c)',
            "alias of call": b"\nlocal c = redis.call",
            "alias of redis": b"\nlocal rr = redis",
            "long bracket": b"\nredis.call([[KEYS]])",
            "decimal escape": b'\nredis.call("K\\069YS")',
            "string-call form": b'\nsafecall"KEYS"',
            "indexed call": b'\nredis["call"]("KEYS")',
            "table-call form": b"\nredis.call{1}",
            "pass safecall as value": b"\nlocal f = safecall",
            "pcall CONFIG": b'\nredis.pcall("CONFIG", "GET", "*")',
        }
        for label, add in dangerous.items():
            self.assertNotEqual(call_sites(body + add + tail), base_sites, label)
        harmless = {
            "line comment": b'\n-- redis.call("KEYS")',
            "block comment": b'\n--[[ redis.call("KEYS") ]]',
            "leveled block comment": b'\n--[==[ redis.call("KEYS") ]==]',
            "string content": b'\nlocal s = "redis.call(\\"KEYS\\")"',
            "long string content": b"\nlocal s = [[redis.call('KEYS')]]",
        }
        for label, add in harmless.items():
            self.assertEqual(call_sites(body + add + tail), base_sites, label)

    def test_dynamic_call_log_is_within_allowlist_for_many_scenarios(self):
        seen = set()
        src = render_fields(FIELDS[:20])
        for vk in ("8.1.2", "8.0.9", None):
            for cluster in ("0", "1"):
                info = base_info(vk or "8.1.2", cluster)
                if vk is None:
                    info = set_field(info, "valkey_version", None)
                r = run_lua(src, info=info, cluster=cluster)
                seen |= set(r.heads)
                self.assertEqual(r.unexpected, [])
        self.assertTrue(seen <= ALLOWED_HEADS, seen)


# =============================================================================== G. CLI -> bytes -> Lua
@needs_lua
class CliToLuaEndToEndTest(unittest.TestCase):
    @staticmethod
    def cli(reg):
        with tempfile.TemporaryDirectory() as d:
            regp, out = Path(d) / "console-scripts.yaml", Path(d) / "out.lua"
            regp.write_bytes(reg)
            p = _run_command([sys.executable, "-B", str(SCRIPTS / "render-redis-lua.py"), "--base", str(BASE_PATH),
                                "--registry", str(regp), "--out", str(out)], capture_output=True, timeout=60)
            return p, (out.read_bytes() if out.exists() else None)

    def test_cli_out_file_executes_on_lua51_and_matches_in_process_render(self):
        reg = mk_registry(FIELDS[:20])
        p, data = self.cli(reg)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, b"")
        self.assertEqual(data, M.render(BASE, reg))
        self.assertEqual(syntax_gate(data), "OK")
        info = base_info()
        for f in FIELDS[:20]:
            info = set_field(info, f, "5" if M.INFO_FIELDS[f] == "int" else "2.50")
        got = run_lua(data, info=info)
        contract(self, got)
        self.assertEqual(sum(1 for k in got.map if k.startswith("console_")), 20)

    def test_cli_zero_item_out_sha_equals_original(self):
        p, data = self.cli(M.dump_registry([]))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, b"")
        self.assertEqual(hashlib.sha256(data).hexdigest(), hashlib.sha256(BASE).hexdigest())


if __name__ == "__main__":
    unittest.main(verbosity=2)
