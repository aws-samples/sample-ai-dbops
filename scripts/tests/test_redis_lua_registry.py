#!/usr/bin/env python3
"""Offline tests for dbops_redis_scripts (registry validation, byte identity, CLI, static Lua whitelist).

stdlib unittest only (pytest also collects it). No Lua runtime needed here: Lua execution is
tested separately in test_redis_lua_registry_exec.py (lupa lua51). PyYAML is used by ONE optional
compatibility test only; the renderer itself never imports it.

Product root for the base Lua: $DBOPS_PRODUCT_ROOT, else this file's repo root.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[1]
ROOT = Path(__file__).resolve().parents[2]
PRODUCT = Path(os.environ.get("DBOPS_PRODUCT_ROOT", str(ROOT)))
sys.path.insert(0, str(SCRIPTS / "lib"))
import dbops_redis_scripts as M  # noqa: E402

BASE_PATH = PRODUCT / "custom-metrics/redis/redis-custom-metrics.lua"
BASE = BASE_PATH.read_bytes()
BASE_SHA = hashlib.sha256(BASE).hexdigest()
FIELDS = list(M.INFO_FIELDS)
DESC = "Valkey \uc5f0\uacb0 \uc218 (UNIQUE-DESC-MARKER)"


_UNSET = object()


def _load_single(loader_cls, stream):
    """Same steps as yaml.load(stream, Loader=loader_cls); only called with yaml.SafeLoader."""
    loader = loader_cls(stream)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def _run_argv(argv, **kwargs):
    """Run a test-built argv list via subprocess.run (list form only, never a shell string).

    Every argv in this file is assembled from fixed test values and repository paths.
    """
    if isinstance(argv, (str, bytes)):
        raise TypeError("argv must be a sequence of arguments, not a command string")
    positional = [argv]
    return subprocess.run(*positional, **kwargs)



def item(i="console_a", field="connected_clients", enabled=True, desc=DESC, command="INFO_FIELD", args=_UNSET):
    return {"id": i, "command": command, "args": {"field": field} if args is _UNSET else args,
            "enabled": enabled, "description": desc}


def doc(items, **extra):
    d = {"schema": M.SCHEMA, "items": items}
    d.update(extra)
    return d


def canon(items):
    return M.dump_registry(items)


def raw(document):
    """Non-canonical-safe serialization used to feed malformed documents."""
    return json.dumps(document, indent=2, sort_keys=True).encode("utf-8") + b"\n"


def twenty():
    return [item("console_m%02d" % n, FIELDS[n]) for n in range(20)]


def peer_tree():
    """The sibling tree that carries the other copy of the CLI: installer/ below a root tree, or the
    root tree above an installer/ tree (product layout). None for a standalone copy."""
    if (ROOT / "installer" / "scripts" / "render-redis-lua.py").exists():
        return ROOT / "installer"
    if ROOT.name == "installer" and (ROOT.parent / "scripts" / "render-redis-lua.py").exists():
        return ROOT.parent
    return None


def sha(data):
    return hashlib.sha256(data).hexdigest()


def run_cli(cli, *args):
    return _run_argv([sys.executable, "-I", str(cli), *args], capture_output=True)


class ZeroItemByteIdentityTest(unittest.TestCase):
    def test_absent_registry_is_rejected_never_zero_items(self):
        for missing in (None, "", "{}", bytearray(canon([])), memoryview(canon([]))):
            with self.assertRaises(M.RegistryError, msg=repr(missing)) as caught:
                M.render(BASE, missing)
            self.assertIn(caught.exception.code, ("registry_missing", "registry_not_bytes"))
        self.assertEqual(M.render(BASE, canon([])), BASE, "only the shipped empty registry FILE means 0 items")

    def test_zero_items_still_require_a_usable_base(self):
        for label, base in (("empty", b""), ("nul", BASE + b"\x00"), ("non-utf8", BASE + b"\xff"),
                            ("too big", b"-" * (M.MAX_PUBLISH_BYTES + 1)), ("not bytes", "text")):
            with self.assertRaises(M.RegistryError, msg=label):
                M.render(base, canon([]))
        edge = b"-- " + b"x" * (M.MAX_PUBLISH_BYTES - 4) + b"\n"
        self.assertEqual(len(edge), M.MAX_PUBLISH_BYTES)
        self.assertEqual(M.render(edge, canon([])), edge)

    def test_rendered_output_is_capped_at_the_shared_publish_limit(self):
        reg = canon([item()])
        delta = len(M.render(BASE, reg)) - len(BASE)
        pad = M.MAX_PUBLISH_BYTES - len(BASE) - delta
        self.assertGreater(pad, 8)
        fits = b"--" + b"x" * (pad - 3) + b"\n" + BASE
        self.assertEqual(len(fits) + delta, M.MAX_PUBLISH_BYTES)
        self.assertEqual(len(M.render(fits, reg)), M.MAX_PUBLISH_BYTES)
        over = b"-" + fits
        with self.assertRaises(M.RegistryError) as caught:
            M.render(over, reg)
        self.assertEqual(caught.exception.code, "rendered_too_large")
        self.assertEqual(M.render(over, canon([])), over, "0 items = identity while the base itself is within the cap")

    def test_empty_and_disabled_registries_return_base_bytes(self):
        for items in ([], [item(enabled=False)], [item("console_a", enabled=False), item("console_b", FIELDS[2], False)]):
            out = M.render(BASE, canon(items))
            self.assertEqual(out, BASE)
            self.assertEqual(sha(out), BASE_SHA)

    def test_zero_items_pass_through_even_crlf_or_unspliceable_base(self):
        for base in (BASE.replace(b"\n", b"\r\n"), b"print('x')\n", b"-- anything"):
            self.assertEqual(M.render(base, canon([])), base)

    def test_corrupt_registry_never_degrades_to_zero_items(self):
        for data in (b"", b"   ", b"items: []\n", b"{}", b"null\n", raw(doc([item(command="DBSIZE", args={})]))):
            with self.assertRaises(M.RegistryError, msg=data[:30]):
                M.render(BASE, data)

    def test_shipped_empty_registry_is_canonical_and_parses_to_zero(self):
        for path in (PRODUCT / M.REGISTRY_REL, ROOT / M.REGISTRY_REL, ROOT / "installer" / M.REGISTRY_REL):
            if path.exists():
                data = path.read_bytes()
                self.assertEqual(M.parse_registry(data), [])
                self.assertEqual(data, canon([]))
                self.assertEqual(M.render(BASE, data), BASE)


class RegistryValidationTest(unittest.TestCase):
    def reject(self, data, msg=""):
        with self.assertRaises(M.RegistryError, msg=msg):
            M.parse_registry(data)

    def test_valid_roundtrip_and_limits(self):
        one = canon([item()])
        self.assertEqual(M.parse_registry(one)[0]["id"], "console_a")
        self.assertEqual(len(M.parse_registry(canon(twenty()))), 20)
        self.reject(raw(doc(twenty() + [item("console_extra", FIELDS[20])])), "21 items")
        self.reject(raw(doc([item("console_m%02d" % n, FIELDS[n], enabled=(n == 0)) for n in range(21)])),
                    "21 incl. disabled")

    def test_top_level_and_item_shape(self):
        bad = [doc([], extra=1), {"items": []}, {"schema": M.SCHEMA}, doc([], schema="x"), {"schema": M.SCHEMA, "items": {}},
               {"schema": M.SCHEMA, "items": "x"}, [], "s", None, 1, {"schema": 1, "items": []}]
        bad[3] = {"schema": "dbops.redis.console-scripts/v2", "items": []}
        for document in bad:
            self.reject(raw(document), repr(document)[:40])
        for broken in ({**item(), "lua": "os.exit()"}, {k: v for k, v in item().items() if k != "args"}, "x", None, 5, [item()],
                       {**item(), "<<": {}}):
            self.reject(raw(doc([broken])), repr(broken)[:40])

    def test_ids(self):
        for ident in ("a", "console_", "Console_x", "console_A", "console_1a", "console_" + "a" * 49, "console-a", "console_a-b",
                      "console_a\n", " console_a", "console_a ", "console_\u00e9", "", None, 1, ["console_a"], "CONSOLE_A",
                      "console_a.b", "console_a\x00", "console__x" + "\u0430"):
            self.reject(raw(doc([item(ident)])), repr(ident))
        self.assertEqual(M.parse_registry(canon([item("console_" + "a" * 48)]))[0]["id"], "console_" + "a" * 48)
        self.reject(raw(doc([item("console_a"), item("console_a", FIELDS[2])])), "duplicate id")
        self.reject(raw(doc([item("console_a", "connected_clients"), item("console_b", "connected_clients")])), "duplicate field")

    def test_command_allowlist_rejects_held_and_dangerous(self):
        for command in ("DBSIZE", "SLOWLOG_LEN", "SLOWLOG LEN", "INFO", "LLEN", "SCARD", "ZCARD", "HLEN", "XLEN", "STRLEN", "EXISTS",
                        "PTTL", "MEMORY USAGE", "KEYS", "SCAN", "EVAL", "EVALSHA", "SCRIPT", "SET", "DEL", "FLUSHALL", "FLUSHDB",
                        "CONFIG", "CLIENT", "DEBUG", "SHUTDOWN", "MODULE", "ACL", "info_field", "INFO_FIELD ", "", None, 1, ["INFO_FIELD"]):
            self.reject(raw(doc([item(command=command, args={"field": "connected_clients"})])), repr(command))

    def test_args_shape_and_field_enum(self):
        for args in ({}, [], None, "x", {"field": "connected_clients", "extra": 1}, {"key": "x"}, {"Field": "connected_clients"},
                     [["field", "connected_clients"]]):
            self.reject(raw(doc([item(args=args)])), repr(args))
        for field in ("used_memory_human", "role", "master_host", "used_memory_peak_perc", 'x"]]--', "db0", "CONNECTED_CLIENTS",
                      "connected_clients ", "connected_clients\n", "", " ", 1, None, ["connected_clients"], {"a": 1},
                      "redis_version", "cmdstat_get", "KEYS *", "x;os.exit()", "\u0441onnected_clients"):
            self.reject(raw(doc([item(field=field)])), repr(field))

    def test_enabled_is_strict_bool(self):
        for flag in ("yes", "true", 1, 0, None, [], {}, 1.0):
            self.reject(raw(doc([item(enabled=flag)])), repr(flag))

    def test_descriptions_block_controls_c1_bidi_zero_width_and_spoofs(self):
        bad = {
            "empty": "", "too long": "a" * 201, "NUL": "a\x00b", "ESC": "a\x1bb", "TAB": "a\tb", "LF": "a\nb", "CR": "a\rb",
            "DEL": "a\x7fb", "C1 NEL": "a\x85b", "C1 low": "a\x80b", "C1 high": "a\x9fb",
            "bidi RLO": "a\u202eb", "bidi LRE": "a\u202ab", "bidi PDF": "a\u202cb", "bidi LRI": "a\u2066b", "bidi PDI": "a\u2069b",
            "bidi LRM": "a\u200eb", "bidi RLM": "a\u200fb", "bidi ALM": "a\u061cb",
            "ZWSP": "a\u200bb", "ZWNJ": "a\u200cb", "ZWJ": "a\u200db", "word joiner": "a\u2060b", "BOM/ZWNBSP": "a\ufeffb",
            "line sep": "a\u2028b", "para sep": "a\u2029b", "NBSP": "a\u00a0b", "ideographic space": "a\u3000b",
            "soft hyphen": "a\u00adb", "astral": "a\U0001F600b", "tag char": "a\U000E0041b", "private use": "a\ue000b",
            "not NFC": "e\u0301", "leading space": " a", "trailing space": "a ", "double space": "a  b", "unassigned": "a\u0378b",
            "non-str int": 1, "non-str none": None, "non-str list": ["a"],
        }
        for label, text in bad.items():
            self.reject(raw(doc([item(desc=text)])), label)
        self.reject(raw(doc([item(desc="a")])).replace(b'"a"', b'"\\ud800"'), "lone surrogate escape")
        for good in ("a", "x" * 200, "Hangul \ud55c\uae00 ok", 'quote " and \\ backslash', "slash / ok", "<b>&amp;</b> text"):
            self.assertEqual(M.parse_registry(canon([item(desc=good)]))[0]["description"], good)

    def test_description_is_never_rendered_into_lua(self):
        out = M.render(BASE, canon([item(desc="ZZZ-secret-desc"), item("console_b", FIELDS[2], desc="QQQ-other")]))
        self.assertNotIn(b"ZZZ-secret-desc", out)
        self.assertNotIn(b"QQQ-other", out)

    def test_json_level_attacks(self):
        good = canon([item()]).decode()
        attacks = {
            "duplicate top key": '{"items": [], "items": [], "schema": "%s"}\n' % M.SCHEMA,
            "duplicate item key": good.replace('"enabled": true', '"enabled": true,\n      "enabled": false'),
            "duplicate args key": good.replace('"field": "connected_clients"', '"field": "connected_clients", "field": "used_memory"'),
            "NaN": good.replace("true", "NaN"), "Infinity": good.replace("true", "Infinity"), "-Infinity": good.replace("true", "-Infinity"),
            "trailing comma": good.replace("}\n  ],", "},\n  ],"), "leading comma": good.replace('"items": [\n', '"items": [\n,'),
            "comment": "// c\n" + good, "yaml comment": "# c\n" + good,
            "yaml anchor": 'x: &a {id: console_a}\nitems:\n  - *a\n',
            "yaml merge key": 'base: &b {id: console_a}\nitems:\n  - <<: *b\n',
            "yaml tag": 'schema: !!python/object/apply:os.system ["echo"]\nitems: []\n',
            "yaml block style": "schema: %s\nitems: []\n" % M.SCHEMA,
            "BOM": "\ufeff" + good, "empty": "", "whitespace": " \n", "null": "null\n", "array": "[]\n",
            "single quotes": good.replace('"', "'"), "tab indent": good.replace("  ", "\t"),
            "compact": json.dumps(json.loads(good), sort_keys=True), "unsorted keys": json.dumps({"schema": M.SCHEMA, "items": [item()]}, indent=2) + "\n",
            "raw non-ascii": canon([item(desc="\ud55c")]).decode().replace("\\ud55c", "\ud55c"),
            "slash escape": canon([item(desc="a/b")]).decode().replace("a/b", "a\\/b"),
            "no trailing newline": good.rstrip("\n"), "two trailing newlines": good + "\n", "lone CR": good.replace("\n", "\r"),
            "leading blank line": "\n" + good, "extra space": good.replace('"id": "console_a"', '"id":  "console_a"'),
            "huge int": good.replace("true", "9" * 5000), "big exp": good.replace("true", "1e999"),
            "deep nesting": "[" * 100000, "unicode escape key": good.replace('"enabled"', '"\\u0065nabled"'),
        }
        for label, text in attacks.items():
            self.reject(text.encode("utf-8"), label)
        self.reject(b"\xff\xfe{}", "non-utf8")
        self.reject(b"{\x00}", "NUL byte")
        self.reject(b"x" * (M.MAX_REGISTRY_BYTES + 1), "oversize")
        self.assertEqual(len(M.parse_registry(good.replace("\n", "\r\n").encode())), 1)

    def test_info_fields_table_is_narrow_and_numeric_only(self):
        self.assertGreaterEqual(len(M.INFO_FIELDS), M.MAX_ITEMS)
        for name, kind in M.INFO_FIELDS.items():
            self.assertRegex(name, r"^[a-z][a-z0-9_]{1,63}$")
            self.assertIn(kind, ("int", "float"))
            self.assertFalse(name.endswith(("_human", "_perc")), name)
        self.assertEqual(set(M.COMMANDS), {"INFO_FIELD"})
        self.assertEqual(Path(M.REGISTRY_REL).stem, "console-scripts")
        self.assertNotIn(Path(M.REGISTRY_REL).stem, ("realtime", "standard", "deep"))


class RenderStructureAndStaticWhitelistTest(unittest.TestCase):
    CALL_RE = re.compile(rb"""(?:redis\s*\.\s*p?call|safecall)\s*\(\s*(['"])([A-Za-z_]+)\1(?:\s*,\s*(['"])([A-Za-z_]+)\3)?""")
    ALLOWED_IDENT = {"do", "end", "local", "nil", "if", "then", "return", "function", "and", "or", "type", "string", "match", "len",
                     "pcall", "tonumber", "math", "huge", "putnum", "info", "src", "key", "name", "kind", "tok", "num", "n",
                     "console_info"}

    def render(self, items):
        return M.render(BASE, canon(items))

    def split(self, out):
        begin, end = out.index(M.MARK_BEGIN), out.index(M.MARK_END) + len(M.MARK_END)
        return out[:begin], out[begin:end], out[end:]

    def test_prefix_suffix_and_single_toplevel_return(self):
        out = self.render(twenty())
        head, block, tail = self.split(out)
        self.assertEqual(head, BASE[:-len(b"return r\n")])
        self.assertEqual(tail, b"return r\n")
        self.assertEqual(out.count(b"\nreturn r\n"), 1)
        self.assertEqual(out, self.render(twenty()))
        self.assertTrue(block.isascii())

    def test_block_vocabulary_and_literals_are_closed(self):
        items = twenty()
        _, block, _ = self.split(self.render(items))
        text = block.decode("ascii")
        literals = re.findall(r'"((?:[^"\\\n]|\\.)*)"', text)
        self.assertNotIn("'", text)
        expected = {"\\n", "\\n", ":([^\\r\\n]*)[\\r\\n]", "^%-?%d+$", "float", "^%-?%d+%.%d+$", "%.15g", "%.0f", "string"}
        for it in items:
            expected |= {it["id"], it["args"]["field"], M.INFO_FIELDS[it["args"]["field"]]}
        self.assertLessEqual(set(literals), expected)
        code = re.sub(r'"(?:[^"\\\n]|\\.)*"', '""', "\n".join(l for l in text.splitlines() if not l.startswith("--")))
        uncommented = "\n".join(l for l in text.splitlines() if not l.startswith("--")).encode("ascii")
        identifiers = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", code))
        self.assertLessEqual(identifiers, self.ALLOWED_IDENT)
        for banned in (b"redis", b"safecall", b"KEYS", b"ARGV", b"EVAL", b"loadstring", b"load(", b"dofile", b"require", b"os.", b"io.",
                       b"debug", b"_G", b"setfenv", b"getfenv", b"string.rep", b"string.format", b"..." ):
            self.assertNotIn(banned, uncommented, banned)
        self.assertEqual(block.count(b"console_info("), 20 + 1)  # 20 calls + the helper definition

    def test_redis_command_set_is_exactly_the_base_set_both_quote_styles(self):
        base_calls = {m.groups() for m in self.CALL_RE.finditer(BASE)}
        for items in ([item()], twenty()):
            out = self.render(items)
            self.assertEqual({m.groups() for m in self.CALL_RE.finditer(out)}, base_calls)
            self.assertEqual(len(self.CALL_RE.findall(out)), len(self.CALL_RE.findall(BASE)))
            self.assertEqual(out.count(b"redis."), BASE.count(b"redis."))
        allowed = {(b'"', b"INFO", None, None), (b'"', b"SLOWLOG", b'"', b"GET"), (b'"', b"MEMORY", b'"', b"STATS"),
                   (b'"', b"CLUSTER", b'"', b"INFO"), (b'"', b"CLUSTER", b'"', b"NODES"), (b'"', b"COMMANDLOG", b'"', b"GET")}
        self.assertLessEqual({(a, b, c if c else None, d if d else None) for a, b, c, d in base_calls}, allowed)
        # the detector must see single-quoted calls too (the old T8 regex did not)
        self.assertTrue(self.CALL_RE.search(b"redis.pcall('KEYS', '*')"))
        self.assertTrue(self.CALL_RE.search(b'safecall("DEBUG")'))

    def test_only_enabled_items_are_emitted_in_order(self):
        items = [item("console_c", FIELDS[2]), item("console_a", FIELDS[0], enabled=False), item("console_b", FIELDS[1])]
        out = self.render(items)
        self.assertNotIn(b"console_a", out)
        self.assertLess(out.index(b'"console_c"'), out.index(b'"console_b"'))
        self.assertIn(('"%s", "%s"' % ("console_b", FIELDS[1])).encode(), out)

    def test_base_contract_is_fail_closed_when_splicing(self):
        reg = canon([item()])
        bad_bases = {
            "no tail": BASE.rstrip(b"\n").rsplit(b"return r", 1)[0] + b"print(1)\n",
            "two tails": BASE + b"\nreturn r\n",
            "no trailing newline": BASE.rstrip(b"\n"),
            "console_ present": BASE.replace(b"local r = {}", b"local r = {} -- console_x", 1),
            "crlf": BASE.replace(b"\n", b"\r\n"),
            "early return changed": BASE.replace(b'  put("script_info_ok", 0)\n  return r\n', b'  put("script_info_ok", 0)\n', 1),
            "putnum signature changed": BASE.replace(b"local function putnum(k, v, fmt)", b"local function putnum(k, v)", 1),
            "empty": b"", "binary": BASE + b"\x00", "non-utf8": BASE + b"\xff",
        }
        for label, base in bad_bases.items():
            with self.assertRaises(M.RegistryError, msg=label):
                M.render(base, reg)
        self.assertIn(b"console_info", M.render(BASE, reg))


class ContractConformanceTest(unittest.TestCase):
    """F2_CONTRACT_ko.md public surface (constants, canonical bytes, error shape, base pin)."""

    def test_public_constants_match_the_contract(self):
        self.assertEqual(M.SCHEMA, "dbops.redis.console-scripts/v1")
        self.assertEqual(M.REGISTRY_REL, "custom-metrics/redis/console-scripts.yaml")
        self.assertEqual(M.BASE_REL, "custom-metrics/redis/redis-custom-metrics.lua")
        self.assertEqual((M.MAX_ITEMS, M.MAX_REGISTRY_BYTES, M.MAX_PUBLISH_BYTES), (20, 65536, 900000))
        self.assertTrue(issubclass(M.RegistryError, ValueError))

    def test_canonical_bytes_are_exactly_the_contract_formula(self):
        for items in ([], [item()], twenty()):
            formula = (json.dumps({"schema": M.SCHEMA, "items": items}, ensure_ascii=True, indent=2, sort_keys=True,
                                  separators=(",", ": "), allow_nan=False) + "\n").encode("ascii")
            self.assertEqual(M.dump_registry(items), formula)
            self.assertEqual(M.parse_registry(formula), items)
        self.assertEqual(M.dump_registry([]), b'{\n  "items": [],\n  "schema": "dbops.redis.console-scripts/v1"\n}\n')

    def test_console_roundtrip_one_decode_then_parse_equals_input(self):
        items = twenty()
        text = M.dump_registry(items).decode("utf-8")
        self.assertEqual(M.parse_registry(text.encode("utf-8")), items)
        with self.assertRaises(M.RegistryError) as caught:
            M.parse_registry(text)
        self.assertEqual(caught.exception.code, "registry_not_bytes")

    def test_item_shape_is_exactly_the_contract_five_keys(self):
        parsed = M.parse_registry(canon([item()]))
        self.assertEqual(set(parsed[0]), {"id", "command", "args", "enabled", "description"})
        self.assertEqual(parsed[0]["command"], "INFO_FIELD")
        self.assertEqual(set(parsed[0]["args"]), {"field"})

    def test_errors_carry_stable_code_and_path(self):
        too_many = M.dump_registry([]).replace(b"[]", b"[" + b",".join([b"1"] * 21) + b"]")
        cases = ((raw(doc([item("BAD")])), "item_id_invalid", "items[0].id"),
                 (raw(doc([item(), item("console_b")])), "item_binding_duplicate", "items[1].args.field"),
                 (too_many, "registry_too_many_items", "items"))
        for data, code, path in cases:
            with self.assertRaises(M.RegistryError, msg=code) as caught:
                M.parse_registry(data)
            self.assertEqual((caught.exception.code, caught.exception.path), (code, path))

    def test_base_sha_pin_when_the_lead_supplies_the_expected_new_base(self):
        pinned = os.environ.get("DBOPS_EXPECT_BASE_SHA", "").strip().lower()
        if pinned:
            self.assertEqual(BASE_SHA, pinned, "zero-item identity is compared against a different base than the lead pinned")
        self.assertEqual(sha(M.render(BASE, canon([]))), BASE_SHA)


class CliLayoutTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="redis-lua-reg-")
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def layout(self, name, cli_dir, cm_dir=None):
        """root-like layout: <name>/scripts/{render-redis-lua.py,lib/..}, <name>/custom-metrics/redis/{base,registry}."""
        top = self.dir / name
        for rel in ("render-redis-lua.py", "lib/dbops_redis_scripts.py"):
            target = top / "scripts" / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((cli_dir / rel).read_bytes())
        cm = top / "custom-metrics" / "redis"
        cm.mkdir(parents=True, exist_ok=True)
        (cm / "redis-custom-metrics.lua").write_bytes(BASE)
        (cm / "console-scripts.yaml").write_bytes(canon([]))
        return top

    def layouts(self):
        out = {"root": self.layout("root", SCRIPTS), "workspace": self.layout("work space \ud55c\uae00 1", SCRIPTS)}
        peer = peer_tree()
        if peer is not None:
            out["peer"] = self.layout("peer", peer / "scripts")
        return out

    def test_default_paths_zero_items_identical_bytes_no_stdout_in_every_layout(self):
        for name, top in self.layouts().items():
            out = top / "out.lua"
            proc = run_cli(top / "scripts" / "render-redis-lua.py", "--out", str(out))
            self.assertEqual((proc.returncode, proc.stdout), (0, b""), (name, proc.stderr))
            self.assertEqual(sha(out.read_bytes()), BASE_SHA, name)
            self.assertIn(BASE_SHA.encode(), proc.stderr)
            self.assertEqual([p.name for p in top.iterdir()].count("out.lua"), 1)
            self.assertFalse([p for p in top.iterdir() if p.name.startswith(".render-redis-lua-")], name)

    def test_items_render_identically_in_every_layout_and_match_library(self):
        expected = M.render(BASE, canon(twenty()))
        shas = {}
        for name, top in self.layouts().items():
            (top / "custom-metrics/redis/console-scripts.yaml").write_bytes(canon(twenty()))
            out = top / "out.lua"
            proc = run_cli(top / "scripts" / "render-redis-lua.py", "--out", str(out))
            self.assertEqual((proc.returncode, proc.stdout), (0, b""), (name, proc.stderr))
            shas[name] = sha(out.read_bytes())
            self.assertEqual(out.read_bytes(), expected, name)
        self.assertEqual(len(set(shas.values())), 1)

    def test_installer_and_root_copies_are_byte_identical(self):
        if peer_tree() is None:
            self.skipTest("neither installer/ below nor a root tree above this test")
        root_tree, installer_tree = (ROOT, ROOT / "installer") if (ROOT / "installer" / "scripts").is_dir() else (ROOT.parent, ROOT)
        for rel in ("scripts/render-redis-lua.py", "scripts/lib/dbops_redis_scripts.py", "custom-metrics/redis/console-scripts.yaml"):
            left, right = root_tree / rel, installer_tree / rel
            self.assertTrue(left.exists() and right.exists(), rel)
            self.assertEqual(left.read_bytes(), right.read_bytes(), rel)

    def test_stderr_report_format_is_sha256_and_bytes_for_out_and_check(self):
        top = self.layout("fmt", SCRIPTS)
        out, cli = top / "out.lua", top / "scripts" / "render-redis-lua.py"
        (top / "custom-metrics/redis/console-scripts.yaml").write_bytes(canon(twenty()))
        expected = M.render(BASE, canon(twenty()))
        for args in (("--out", str(out)), ("--check",)):
            proc = run_cli(cli, *args)
            self.assertEqual((proc.returncode, proc.stdout), (0, b""), proc.stderr)
            match = re.search(rb"sha256=([0-9a-f]{64}) bytes=(\d+)\r?\n$", proc.stderr)
            self.assertIsNotNone(match, proc.stderr)
            self.assertEqual((match.group(1).decode(), int(match.group(2))), (sha(expected), len(expected)))
        self.assertEqual(out.read_bytes(), expected)

    def test_missing_registry_policy_is_explicit(self):
        top = self.layout("opt", SCRIPTS)
        registry = top / "custom-metrics/redis/console-scripts.yaml"
        registry.unlink()
        out, cli = top / "out.lua", top / "scripts" / "render-redis-lua.py"
        proc = run_cli(cli, "--out", str(out))
        self.assertEqual((proc.returncode, proc.stdout, out.exists()), (3, b"", False))
        proc = run_cli(cli, "--registry-optional", "--out", str(out))
        self.assertEqual((proc.returncode, proc.stdout, sha(out.read_bytes())), (0, b"", BASE_SHA))
        registry.write_bytes(b"not json")
        proc = run_cli(cli, "--registry-optional", "--out", str(out))
        self.assertEqual((proc.returncode, out.exists()), (2, False), "present-but-invalid must still fail")

    def test_failure_removes_stale_out_and_prints_nothing_to_stdout(self):
        top = self.layout("fail", SCRIPTS)
        registry, out, cli = top / "custom-metrics/redis/console-scripts.yaml", top / "out.lua", top / "scripts/render-redis-lua.py"
        for payload in (b"{}", raw(doc([item(command="DBSIZE", args={})])), b"\xff", b"", b"x: &a 1\ny: *a\n"):
            registry.write_bytes(payload)
            out.write_bytes(b"STALE-GOOD-OUTPUT")
            proc = run_cli(cli, "--out", str(out))
            self.assertEqual((proc.returncode, proc.stdout, out.exists()), (2, b"", False), payload[:20])
            self.assertTrue(proc.stderr.startswith(b"render-redis-lua: "))

    def test_exit_codes_for_usage_and_io(self):
        top = self.layout("codes", SCRIPTS)
        cli, out = top / "scripts/render-redis-lua.py", top / "out.lua"
        base = top / "custom-metrics/redis/redis-custom-metrics.lua"
        for args in ([], ["--check", "--out", str(out)], ["--bogus"], ["--out", str(base)], ["--out"], ["--ou", str(out)]):
            proc = run_cli(cli, *args)
            self.assertEqual((proc.returncode, proc.stdout), (64, b""), args)
        proc = run_cli(cli, "--out", str(top / "no-such-dir" / "out.lua"))
        self.assertEqual((proc.returncode, proc.stdout), (4, b""))
        proc = run_cli(cli, "--base", str(top / "missing.lua"), "--out", str(out))
        self.assertEqual((proc.returncode, proc.stdout, out.exists()), (3, b"", False))
        before = sorted(p.name for p in top.rglob("*"))
        proc = run_cli(cli, "--check")
        self.assertEqual((proc.returncode, proc.stdout), (0, b""))
        self.assertEqual(sorted(p.name for p in top.rglob("*")), before)
        self.assertEqual(sha(base.read_bytes()), BASE_SHA)

    def test_cli_does_not_need_pyyaml(self):
        top = self.layout("noyaml", SCRIPTS)
        (top / "custom-metrics/redis/console-scripts.yaml").write_bytes(canon(twenty()))
        code = ("import sys, runpy; sys.modules['yaml'] = None; sys.argv = sys.argv[1:]; "
                "runpy.run_path(sys.argv[0], run_name='__main__')")
        proc = _run_argv([sys.executable, "-I", "-c", code, str(top / "scripts/render-redis-lua.py"),
                               "--out", str(top / "out.lua")], capture_output=True)
        self.assertEqual((proc.returncode, proc.stdout), (0, b""), proc.stderr)
        self.assertEqual((top / "out.lua").read_bytes(), M.render(BASE, canon(twenty())))

    def test_crlf_registry_checkout_still_accepted_and_binary_safe(self):
        top = self.layout("crlf", SCRIPTS)
        (top / "custom-metrics/redis/console-scripts.yaml").write_bytes(canon([item()]).replace(b"\n", b"\r\n"))
        proc = run_cli(top / "scripts/render-redis-lua.py", "--out", str(top / "out.lua"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = (top / "out.lua").read_bytes()
        self.assertEqual(out, M.render(BASE, canon([item()])))
        self.assertNotIn(b"\r", out)

    def test_crlf_base_with_zero_items_is_passed_through_byte_for_byte(self):
        top = self.layout("crlfbase", SCRIPTS)
        crlf = BASE.replace(b"\n", b"\r\n")
        (top / "custom-metrics/redis/redis-custom-metrics.lua").write_bytes(crlf)
        proc = run_cli(top / "scripts/render-redis-lua.py", "--out", str(top / "out.lua"))
        self.assertEqual((proc.returncode, (top / "out.lua").read_bytes()), (0, crlf))


class YamlCompatibilityTest(unittest.TestCase):
    """Optional: proves the .yaml content means the same thing to a YAML 1.1 parser (PyYAML), test-only use."""

    def test_pyyaml_reads_canonical_registry_like_json(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML not installed in this interpreter (run under wsvenv)")
        samples = [[], [item()], twenty(), [item(desc='quote " back\\slash \ud55c\uae00 <b>&')]]
        for items in samples:
            data = canon(items)
            self.assertEqual(yaml.safe_load(data), json.loads(data))
            self.assertEqual(list(yaml.safe_load_all(data)), [json.loads(data)])
            for loader in (yaml.SafeLoader, yaml.BaseLoader):
                self.assertEqual(_load_single(loader, data) if loader is yaml.SafeLoader else json.loads(data), json.loads(data))


if __name__ == "__main__":
    unittest.main()
