"""redis_registration(Redis INFO_FIELD 등록) 시험.

*** 계약 기준: STUB 렌더러를 쓰지 않는다. 실제 렌더러(scripts/lib/dbops_redis_scripts.py,
    scripts/render-redis-lua.py, 기본 빈 custom-metrics/redis/console-scripts.yaml)와 CM 의 apply_config.py(Redis 게시 입력 포함본)가 같은 작업 사본에
    올라와 있어야 한다(없으면 setUpClass 가 실패한다 — SKIP 하지 않는다). 이 파일은 그 파일들을 *구현하지 않고* 사용만 한다. ***

시험 범위(콘솔 계약): 엄격한 payload 스키마, create/enable/disable/delete, pre/after/post-save 해시 분리, 렌더러 bytes API 직접 사용
(parse_registry(bytes) 한 곳 · dump_registry · render · decode 1회 · 자체 JSON 미사용), fail-closed(레지스트리/렌더러/CLI/원본 Lua 부재·손상),
승인 뒤 입력 드리프트, SQL 계약 불변, 게시 연결, 그리고 '같은 fixture 로 콘솔 저장 → 렌더러 lib/CLI → CM 4경로 입력 → mock CM readback'
해시 일치.
시험하지 않는 것: 실제 Lua 실행(Lua 5.1/Valkey EVAL), INFO 필드 실재, exporter 적재·수집, 실제 kubectl/클러스터/AWS/DB(모두 mock·접근 0),
bash 로 shell 4경로를 실제 실행하는 시험(CM 하니스 담당 — 여기서는 shell 이 쓰는 CLI 호출 형태만 같은 인자로 재현).
임시 저장소 사본에서만 실행하고 제품 트리에는 쓰지 않는다.
"""
import sys
sys.dont_write_bytecode = True
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

CONSOLE = Path(__file__).resolve().parents[1]
REPO = CONSOLE.parent
sys.path.insert(0, str(CONSOLE))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from dbops_console import apply_config, publication  # noqa: E402
from dbops_console import redis_registration as RR  # noqa: E402
from dbops_console import script_registration as SR  # noqa: E402
from dbops_console.collection import ConfigError, sha256_text  # noqa: E402
from dbops_console.errors import ConsoleError  # noqa: E402
from dbops_console.service import Service  # noqa: E402
from dbops_console.store import Store  # noqa: E402

ADMIN = {"name": "fixture-admin", "role": "admin"}
TMP_BASE = os.environ.get("DBOPS_TEST_TMP", str(Path.home() / ".aki/tmp"))
COPY = ("custom-metrics", "scripts")
IGNORE = shutil.ignore_patterns("node_modules", ".git", "__pycache__", ".pytest_cache", "private-state", "dist")
REGISTRY = "custom-metrics/redis/console-scripts.yaml"
BASE_LUA = "custom-metrics/redis/redis-custom-metrics.lua"
LIB = "scripts/lib/dbops_redis_scripts.py"
CLI = "scripts/render-redis-lua.py"
#: root/installer 상대경로 동일 · 쌍 바이트 동일(계약). installer 쪽은 시험 fixture 에서만 만든다.
PARITY = (REGISTRY, BASE_LUA, LIB, CLI)
SCHEMA = "dbops.redis.console-scripts/v1"
LUA_CM = {"name": "redis-custom-lua", "key": "redis-custom-metrics.lua"}


import functools


def _run_fixed(argv, **kwargs):
    """Run a test child process without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def sha(data):
    return hashlib.sha256(data).hexdigest()


def load_lib(path, tag):
    """콘솔과 독립적으로 렌더러를 적재한다(기대값 계산용 — 콘솔이 적재한 모듈과 별개 객체)."""
    spec = importlib.util.spec_from_file_location("f2c_test_lib_" + tag, str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_cli(script, base, registry, out=None, check=False, extra=()):
    """shell 4경로가 부르는 것과 같은 인자 형태(--base --registry --out)로 렌더러 CLI 를 실행한다(오프라인 하위 프로세스)."""
    argv = [sys.executable, "-B", str(script), "--base", str(base), "--registry", str(registry)]
    argv += ["--check"] if check else ["--out", str(out)]
    argv += list(extra)
    done = _run_fixed(argv, capture_output=True, timeout=120, env=dict(os.environ, PYTHONUTF8="1"))
    return done.returncode, done.stdout, done.stderr


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(dir=TMP_BASE)
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.pristine = Path(cls._tmp.name) / "pristine"
        cls.pristine.mkdir()
        for rel in COPY:
            shutil.copytree(REPO / rel, cls.pristine / rel, ignore=IGNORE)
        for rel in PARITY:          # installer 쌍(시험 fixture 전용 복사 — 제품에 쓰지 않는다)
            source = REPO / "installer" / rel
            if not source.is_file():
                raise AssertionError("installer 쌍 입력이 없다: installer/%s (렌더러/CM 오버레이 필요)" % rel)
            target = cls.pristine / "installer" / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        # production 변형: config.yaml 이 있고 monitoring-config 의 네임스페이스가 db-monitoring 이어야 게시 계획을 만든다.
        (cls.pristine / "config.yaml").write_text(
            "databases:\n  elasticache_redis:\n    - name: fixture-redis\n", encoding="utf-8")
        conf = cls.pristine / "custom-metrics/monitoring-config.yaml"
        text = conf.read_text(encoding="utf-8")
        fixed, count = re.subn(r'(?m)^(deployment:\s*\n\s*namespace:\s*)"observability"', r'\1"db-monitoring"', text, count=1)
        assert count == 1, "namespace fixture"
        conf.write_text(fixed, encoding="utf-8", newline="")
        for rel in (REGISTRY, LIB, CLI, BASE_LUA):
            assert (cls.pristine / rel).is_file(), "필수 입력 없음: " + rel

    def setUp(self):
        folder = Path(tempfile.mkdtemp(dir=self._tmp.name))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        self.folder = folder
        self.repo = folder / "repo"
        shutil.copytree(self.pristine, self.repo)
        self.store = Store(folder / "state/console.sqlite3", self.repo)
        self.base = (self.repo / BASE_LUA).read_bytes()
        self.lib = load_lib(self.repo / LIB, "t%d" % id(self))

    # helpers -------------------------------------------------------------
    def service(self, runner=None, live=False):
        return Service(self.repo, self.store, live_enabled=live, live_writes_enabled=live, runner=runner)

    def hash(self):
        return RR.read(self.repo)["source_hash"]

    def item(self, ident="console_clients", field="connected_clients", enabled=True, description="연결 클라이언트 수"):
        return {"id": ident, "command": "INFO_FIELD", "args": {"field": field}, "enabled": enabled,
                "description": description}

    def create(self, **kw):
        return {"engine": "redis", "action": "create", "item": self.item(**kw), "source_hash": self.hash()}

    def act(self, action, ident):
        return {"engine": "redis", "action": action, "id": ident, "source_hash": self.hash()}

    def draft(self, svc, payload):
        return svc.draft(ADMIN, {"section": "script_registration", "payload": payload,
                                 "base_revision": self.store.revision(), "reason": "redis registration test"})

    def save(self, svc, payload):
        change = self.draft(svc, payload)
        svc.approve(ADMIN, change["id"], {"reason": "reviewed"})
        svc.apply(ADMIN, change["id"], {"reason": "save local"})
        return change

    def write(self, files):
        """plan 이 돌려준 파일 변경을 바이트 그대로 저장한다(콘솔 store.apply 대신 쓰는 시험용 저장)."""
        for entry in files:
            (self.repo / entry["path"]).write_bytes(entry["after_text"].encode("utf-8"))

    def registry_bytes(self, root=None):
        return ((root or self.repo) / REGISTRY).read_bytes()

    def registry_items(self):
        return self.lib.parse_registry(self.registry_bytes())

    def put_registry(self, data):
        (self.repo / REGISTRY).write_bytes(data)

    def put_items(self, items):
        self.put_registry(self.lib.dump_registry(items))

    def many(self, count):
        fields = sorted(self.lib.INFO_FIELDS)
        return [self.item("console_i%02d" % n, fields[n], True, "항목 %d" % n) for n in range(count)]

    def sync_installer(self):
        """installer 쌍을 root 와 같게 맞춘다(콘솔은 root 만 쓴다 — 쌍 동기화는 콘솔 밖 책임임을 시험에서 명시)."""
        for rel in PARITY:
            shutil.copyfile(self.repo / rel, self.repo / "installer" / rel)


# ─────────────────────────────────────────────────────────────────────────────
class PayloadStrictness(unittest.TestCase):
    """요청 모양·형·크기만(콘솔). id/field/description 내용 규칙의 최종 판정은 렌더러(RendererOwnsRules)."""
    H = "a" * 64

    def create(self, **override):
        doc = {"engine": "redis", "action": "create", "source_hash": self.H,
               "item": {"id": "console_a", "command": "INFO_FIELD", "args": {"field": "used_memory"},
                        "enabled": True, "description": "사용 메모리"}}
        doc.update(override)
        return doc

    def test_valid_shapes_pass(self):
        self.assertEqual(RR._validate_payload(self.create())["action"], "create")
        for action in ("enable", "disable", "delete"):
            spec = RR._validate_payload({"engine": "redis", "action": action, "id": "console_a", "source_hash": self.H})
            self.assertEqual((spec["action"], spec["id"]), (action, "console_a"))

    def test_unknown_or_missing_keys_refused(self):
        for bad in ({"extra": 1}, {"item": None}):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                RR._validate_payload(self.create(**bad))
        doc = self.create()
        del doc["source_hash"]
        with self.assertRaises(ConfigError):
            RR._validate_payload(doc)
        with self.assertRaises(ConfigError):   # enable/disable/delete 에 item 을 섞을 수 없다
            RR._validate_payload({"engine": "redis", "action": "enable", "id": "console_a", "source_hash": self.H,
                                  "item": {}})
        doc = self.create()
        doc["item"]["extra"] = "x"
        with self.assertRaises(ConfigError):
            RR._validate_payload(doc)

    def test_only_info_field_command_and_single_field_arg(self):
        for command in ("EVAL", "GET", "DBSIZE", "SLOWLOG", "info_field", "INFO_FIELD ", "", None, 7):
            doc = self.create()
            doc["item"]["command"] = command
            with self.subTest(command=command), self.assertRaises(ConfigError):
                RR._validate_payload(doc)
        for args in ({}, {"field": "x", "key": "y"}, {"key": "k"}, [], "field"):
            doc = self.create()
            doc["item"]["args"] = args
            with self.subTest(args=args), self.assertRaises(ConfigError):
                RR._validate_payload(doc)
        doc = self.create()
        doc["item"]["script"] = "return redis.call('GET','k')"      # 자유 Lua 필드 금지
        with self.assertRaises(ConfigError):
            RR._validate_payload(doc)

    def test_types_and_sizes(self):
        for ident in ("a" * 65, "", None, 5, ["console_a"]):
            doc = self.create()
            doc["item"]["id"] = ident
            with self.subTest(id=repr(ident)), self.assertRaises(ConfigError):
                RR._validate_payload(doc)
        for field in ("", "f" * 65, None, 3):
            doc = self.create()
            doc["item"]["args"] = {"field": field}
            with self.subTest(field=repr(field)), self.assertRaises(ConfigError):
                RR._validate_payload(doc)
        for description in ("", "x" * 201, None, 7):
            doc = self.create()
            doc["item"]["description"] = description
            with self.subTest(description=repr(description)), self.assertRaises(ConfigError):
                RR._validate_payload(doc)
        for enabled in ("true", 1, None):
            doc = self.create()
            doc["item"]["enabled"] = enabled
            with self.subTest(enabled=enabled), self.assertRaises(ConfigError):
                RR._validate_payload(doc)
        for override in ({"action": "update"}, {"action": ["create"]}, {"engine": "mysql"}, {"source_hash": "xyz"},
                         {"source_hash": "A" * 64}, {"source_hash": None}):
            with self.subTest(override=override), self.assertRaises(ConfigError):
                RR._validate_payload(self.create(**override))
        with self.assertRaises(ConfigError):
            RR._validate_payload([])


# ─────────────────────────────────────────────────────────────────────────────
class RegistrationFlow(_Base):
    PLAN_FIELDS = {"kind", "engine", "script_id", "registry_path", "source_hash", "after_source_hash", "rendered",
                   "requires_publish", "requires_redeploy", "live_supported", "notes", "warnings"}

    def test_read_catalog_uses_renderer_constants(self):
        row = RR.read(self.repo)
        self.assertTrue(row["supported"], row["reason"])
        self.assertEqual(row["items"], [])
        self.assertEqual(row["actions"], ["create", "enable", "disable", "delete"])
        self.assertEqual(row["registry_path"], REGISTRY)
        self.assertEqual(row["collection"]["cadence"], "every_scrape")
        self.assertIsNone(row["collection"]["tier"])
        self.assertEqual(row["collection"]["extra_redis_commands"], 0)
        self.assertEqual(row["limits"]["command"], "INFO_FIELD")
        self.assertEqual(row["limits"]["max_items"], self.lib.MAX_ITEMS)
        self.assertEqual(row["limits"]["id_pattern"], self.lib.ID_RE.pattern)
        self.assertEqual(row["fields"], sorted(self.lib.INFO_FIELDS))
        self.assertEqual(row["field_kinds"], dict(self.lib.INFO_FIELDS))
        self.assertIn("connected_clients", row["fields"])
        self.assertRegex(row["source_hash"], r"^[0-9a-f]{64}$")
        for rel in (REGISTRY, BASE_LUA, LIB, CLI):
            self.assertIn(rel, row["source_bindings"])

    def test_contract_constants_match(self):
        self.assertEqual(self.lib.SCHEMA, SCHEMA)
        self.assertEqual(self.lib.REGISTRY_REL, REGISTRY)
        self.assertEqual(self.lib.BASE_REL, BASE_LUA)
        self.assertEqual(self.lib.MAX_ITEMS, 20)
        self.assertEqual(self.lib.MAX_REGISTRY_BYTES, 65536)
        self.assertEqual((RR.REGISTRY_REL, RR.BASE_LUA_REL, RR.LIB_REL, RR.CLI_REL), (REGISTRY, BASE_LUA, LIB, CLI))
        self.assertEqual(self.registry_bytes(), self.lib.dump_registry([]))       # 기본 빈 레지스트리 = canonical
        self.assertEqual(json.loads(self.registry_bytes()), {"schema": SCHEMA, "items": []})

    def test_create_enabled_plan_distinguishes_hashes_and_rendered_lua(self):
        files, previous, plan = RR.plan(self.repo, self.create())
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]["path"], REGISTRY)
        after = files[0]["after_text"]
        self.assertIs(type(after), str)
        self.assertTrue(after.isascii())                                          # 렌더러 canonical 은 ASCII
        items = [self.item()]
        self.assertEqual(after.encode("utf-8"), self.lib.dump_registry(items))   # 콘솔 자체 직렬화 없음
        self.assertTrue(self.PLAN_FIELDS <= set(plan), self.PLAN_FIELDS - set(plan))
        self.assertEqual((plan["kind"], plan["engine"], plan["script_id"], plan["registry_path"]),
                         ("script_registration", "redis", "console_clients", REGISTRY))
        self.assertEqual(plan["source_hash"], self.hash())
        self.assertNotEqual(plan["after_source_hash"], plan["source_hash"])
        self.assertTrue(plan["rendered"]["changes_published_lua"])
        self.assertEqual(plan["rendered"]["before_sha256"], sha(self.base))
        self.assertEqual(plan["rendered"]["after_sha256"], sha(self.lib.render(self.base, after.encode("utf-8"))))
        self.assertEqual(plan["rendered"]["configmap"], LUA_CM["name"])
        self.assertEqual(plan["rendered"]["key"], LUA_CM["key"])
        self.assertTrue(plan["requires_redeploy"])
        self.assertFalse(plan["live_supported"])                                    # service 가 publish 를 붙이기 전
        self.assertEqual(plan["redis_commands_executed"], 0)
        self.assertFalse(plan["sql_executed"])
        self.assertEqual(previous["action"], "delete")
        self.assertEqual(previous["id"], "console_clients")

    def test_create_disabled_changes_source_hash_but_not_published_lua(self):
        files, _, plan = RR.plan(self.repo, self.create(enabled=False))
        self.assertNotEqual(plan["after_source_hash"], plan["source_hash"])
        self.assertFalse(plan["rendered"]["changes_published_lua"])
        self.assertEqual(plan["rendered"]["after_sha256"], sha(self.base))           # 활성 0건 = 원본 바이트 동일
        self.assertEqual(self.lib.render(self.base, files[0]["after_text"].encode("utf-8")), self.base)

    def test_plan_writes_nothing(self):
        before = {rel: (self.repo / rel).read_bytes() for rel in (REGISTRY, BASE_LUA, LIB, CLI)}
        RR.plan(self.repo, self.create())
        self.assertEqual(before, {rel: (self.repo / rel).read_bytes() for rel in before})

    def test_stale_or_wrong_source_hash_refused(self):
        payload = self.create()
        payload["source_hash"] = "0" * 64
        with self.assertRaises(ConsoleError) as ctx:
            RR.plan(self.repo, payload)
        self.assertEqual(ctx.exception.code, "source_changed")
        stale = self.create()
        self.write(RR.plan(self.repo, self.create(ident="console_other", field="used_memory"))[0])
        with self.assertRaises(ConsoleError) as ctx:            # 읽은 뒤 레지스트리가 바뀜
            RR.plan(self.repo, stale)
        self.assertEqual(ctx.exception.code, "source_changed")

    def test_refusals_for_duplicate_unknown_and_noop_states(self):
        self.write(RR.plan(self.repo, self.create())[0])
        for payload in (self.create(), self.act("enable", "console_clients"), self.act("disable", "console_nope"),
                        self.act("delete", "console_nope"), self.act("enable", "console_nope")):
            with self.subTest(action=payload["action"], id=payload.get("id")), self.assertRaises(ConfigError):
                RR.plan(self.repo, payload)
        with self.assertRaises(ConfigError):                       # 같은 INFO 필드를 다른 id 로 중복 등록(렌더러 규칙)
            RR.plan(self.repo, self.create(ident="console_again"))
        self.write(RR.plan(self.repo, self.act("disable", "console_clients"))[0])
        with self.assertRaises(ConfigError):
            RR.plan(self.repo, self.act("disable", "console_clients"))

    def test_max_items_boundary_counts_disabled_items(self):
        fields = sorted(self.lib.INFO_FIELDS)
        self.assertGreaterEqual(len(fields), 22, "INFO_FIELDS 가 21개 이상이어야 경계를 시험할 수 있다")
        self.put_items(self.many(19))
        self.write(RR.plan(self.repo, self.create(ident="console_last", field=fields[19], enabled=False))[0])
        self.assertEqual(len(self.registry_items()), 20)           # 비활성 포함 20 허용
        with self.assertRaises(ConfigError):                        # 21번째는 렌더러 registry_too_many_items
            RR.plan(self.repo, self.create(ident="console_i20", field=fields[20]))
        self.write(RR.plan(self.repo, self.act("delete", "console_i03"))[0])        # 하나 지우면 다시 만들 수 있다
        RR.plan(self.repo, self.create(ident="console_i20", field=fields[3]))

    def test_service_cycle_create_disable_enable_delete_and_rollback(self):
        svc = self.service()
        ch = self.save(svc, self.create())
        self.assertEqual(ch["plan"]["engine"], "redis")
        saved = self.registry_bytes()
        self.assertEqual(saved, self.lib.dump_registry([self.item()]))             # 저장 디스크 bytes = 렌더러 canonical
        self.assertTrue(saved.isascii() and saved.endswith(b"\n") and b"\r" not in saved and not saved.startswith(b"\xef\xbb\xbf"))
        enabled_lua = self.lib.render(self.base, saved)
        self.assertNotEqual(enabled_lua, self.base)
        self.assertIn(b"console_clients", enabled_lua)

        self.save(svc, self.act("disable", "console_clients"))
        self.assertFalse(self.registry_items()[0]["enabled"])                       # 비활성은 레지스트리에 남는다
        self.assertEqual(self.lib.render(self.base, self.registry_bytes()), self.base)      # 활성 0건 = 원본 바이트 동일

        self.save(svc, self.act("enable", "console_clients"))
        self.assertEqual(self.lib.render(self.base, self.registry_bytes()), enabled_lua)    # 결정론

        self.save(svc, self.create(ident="console_mem", field="used_memory", enabled=False))
        delete = self.save(svc, self.act("delete", "console_clients"))
        self.assertEqual([i["id"] for i in self.registry_items()], ["console_mem"])          # 해당 id 만 삭제
        self.assertEqual(self.lib.render(self.base, self.registry_bytes()), self.base)

        before = self.registry_bytes()
        back = svc.rollback(ADMIN, delete["id"], {"reason": "restore previous", "base_revision": self.store.revision()})
        self.assertEqual(back["status"], "draft")
        draft = self.store.get(back["id"])                                           # store.public 은 payload 를 숨긴다
        self.assertEqual(draft["payload"]["action"], "create")
        self.assertEqual(draft["payload"]["source_hash"], RR.current_hash(self.repo))
        self.assertEqual(self.registry_bytes(), before)                              # 초안은 쓰지 않는다
        svc.approve(ADMIN, back["id"], {"reason": "reviewed"})
        svc.apply(ADMIN, back["id"], {"reason": "restore local"})
        self.assertEqual(sorted(i["id"] for i in self.registry_items()), ["console_clients", "console_mem"])

    def test_non_ascii_description_is_stored_as_ascii_escapes_and_roundtrips(self):
        files = RR.plan(self.repo, self.create(description="연결 수 (개)"))[0]
        self.write(files)
        data = self.registry_bytes()
        self.assertTrue(data.isascii())
        self.assertIn(b"\\u", data)
        self.assertEqual(self.registry_items()[0]["description"], "연결 수 (개)")
        self.assertEqual(RR.read(self.repo)["items"][0]["description"], "연결 수 (개)")


# ─────────────────────────────────────────────────────────────────────────────
class RendererOwnsRules(_Base):
    """id·field·description 내용 규칙은 렌더러가 판정한다(콘솔은 요청 모양만). 코드는 렌더러 안정 code."""

    def refused(self, code, **kw):
        with self.assertRaises(ConfigError) as ctx:
            RR.plan(self.repo, self.create(**kw))
        self.assertIn(code, str(ctx.exception))

    def test_id_rule(self):
        for ident in ("Console_a", "console_", "console_A", "console_1a", "console-a", "script_info_ok", "console_é",
                      "console_" + "a" * 49, "a" * 8):
            with self.subTest(id=ident):
                self.refused("item_id_invalid", ident=ident)
        for ident in ("console_a", "console_" + "a" * 48, "console_a_1_b"):
            with self.subTest(ok=ident):
                RR.plan(self.repo, self.create(ident=ident))

    def test_field_allowlist(self):
        for field in ("not_a_real_info_field", "Connected_Clients", "connected_clients ", "KEYS", "a b"):
            with self.subTest(field=field):
                self.refused("info_field_unknown", field=field)
        for field in sorted(self.lib.INFO_FIELDS)[:3]:
            RR.plan(self.repo, self.create(field=field))

    def test_description_rule(self):
        for text in ("a\x00b", "a\nb", "a\u202eb", "a\u200bb", "a\u2028b", " pad", "pad ", "a  b", "e\u0301", "\U0001F600",
                     "x" * 201):
            with self.subTest(description=ascii(text)):
                if len(text) > 200:
                    with self.assertRaises(ConfigError):
                        RR.plan(self.repo, self.create(description=text))   # payload 크기 상한 또는 렌더러 상한
                else:
                    self.refused("item_description_invalid", description=text)
        RR.plan(self.repo, self.create(description="x" * 200))

    def test_enabled_item_with_unsplicable_base_is_refused_but_zero_active_is_not(self):
        with (self.repo / BASE_LUA).open("ab") as handle:
            handle.write(b"\n-- appended after the final return\n")
        with self.assertRaises(ConfigError) as ctx:
            RR.plan(self.repo, self.create())
        self.assertIn("base_contract_mismatch", str(ctx.exception))
        files, _, plan = RR.plan(self.repo, self.create(enabled=False))
        self.assertFalse(plan["rendered"]["changes_published_lua"])


# ─────────────────────────────────────────────────────────────────────────────
class _Proxy(types.SimpleNamespace):
    """렌더러 모듈을 감싸 호출 인자를 기록한다(실제 함수에 위임)."""


def proxy_of(real, **override):
    ns = _Proxy(**{name: getattr(real, name) for name in dir(real) if not name.startswith("__")})
    ns.calls = {"parse_registry": [], "dump_registry": [], "render": []}
    for name in ("parse_registry", "dump_registry", "render"):
        if name in override:
            setattr(ns, name, override[name])
            continue
        def make(fn, key):
            def wrapped(*args):
                ns.calls[key].append(args)
                return fn(*args)
            return wrapped
        setattr(ns, name, make(getattr(real, name), name))
    for name, value in override.items():
        if name not in ("parse_registry", "dump_registry", "render"):
            setattr(ns, name, value)
    return ns


class ContractUsage(_Base):
    """렌더러 bytes API 를 직접 쓰는지: parse_registry 는 bytes 만 받고, decode 는 한 번, 콘솔 자체 JSON 직렬화는 없다."""

    def test_parse_registry_only_receives_bytes_and_render_gets_bytes(self):
        proxy = proxy_of(RR._lib(self.repo))
        with mock.patch.object(RR, "_lib", return_value=proxy):
            RR.read(self.repo)
            for action_payload in (self.create(), self.create(enabled=False)):
                RR.plan(self.repo, action_payload)
        parses = proxy.calls["parse_registry"]
        self.assertGreaterEqual(len(parses), 4)
        self.assertTrue(all(len(args) == 1 and type(args[0]) is bytes for args in parses), parses)
        renders = proxy.calls["render"]
        self.assertTrue(renders)
        self.assertTrue(all(len(args) == 2 and type(args[0]) is bytes and type(args[1]) is bytes for args in renders))
        self.assertTrue(all(len(args) == 1 and type(args[0]) is list for args in proxy.calls["dump_registry"]))

    def test_store_text_is_one_decode_of_the_canonical_bytes_and_reparse_matches(self):
        proxy = proxy_of(RR._lib(self.repo))
        with mock.patch.object(RR, "_lib", return_value=proxy):
            files, _, _ = RR.plan(self.repo, self.create())
        dumped = proxy.calls["dump_registry"]
        self.assertEqual(len(dumped), 1)
        canonical = self.lib.dump_registry(dumped[0][0])
        self.assertEqual(files[0]["after_text"], canonical.decode("utf-8"))
        # 마지막 parse_registry 호출 인자는 그 문자열을 다시 encode 한 bytes 여야 한다(encode → parse_registry 검증).
        self.assertIn((canonical,), [tuple(args) for args in proxy.calls["parse_registry"]])

    def test_static_one_decode_one_encode_and_no_own_json_serializer(self):
        import ast
        source = (CONSOLE / "dbops_console" / "redis_registration.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        attrs = [n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)]
        self.assertEqual(attrs.count("decode"), 1)
        self.assertEqual(attrs.count("encode"), 1)
        imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        imported |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
        self.assertNotIn("json", imported)
        self.assertNotIn("yaml", imported)
        docs = {id(n.body[0].value) for n in ast.walk(tree)
                if isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef)) and n.body
                and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
        literals = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs]
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | set(attrs) \
            | {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        for token in ("dumps", "loads", "render_lua", "validate_registry", "parse_registry_text"):
            self.assertNotIn(token, names, token)             # 콘솔 자체 직렬화/구 API 이름 없음
        self.assertFalse([x for x in literals if "script-registry" in x], "구 레지스트리 이름(script-registry.yaml) 사용")
        self.assertFalse(hasattr(RR, "rendered_lua"))

    def test_registry_read_uses_bounded_binary_read_and_no_text_decode(self):
        big = b" " * (self.lib.MAX_REGISTRY_BYTES + 50000)
        self.put_registry(big)
        row = RR.read(self.repo)
        self.assertFalse(row["supported"])
        self.assertIn("registry_too_large", row["reason"])


# ─────────────────────────────────────────────────────────────────────────────
class FailClosed(_Base):
    def blocked(self, label):
        row = RR.read(self.repo)
        self.assertFalse(row["supported"], label)
        self.assertTrue(row["reason"], label)
        self.assertIsNone(row["source_hash"], label)
        return row

    def valid_payload(self):
        return {"engine": "redis", "action": "create", "source_hash": "0" * 64, "item": self.item()}

    def test_missing_registry_renderer_cli_or_base_lua_blocks_registration(self):
        for rel in (REGISTRY, LIB, CLI, BASE_LUA):
            with self.subTest(missing=rel):
                backup = (self.repo / rel).read_bytes()
                (self.repo / rel).unlink()
                try:
                    self.blocked(rel)
                    with self.assertRaises(ConfigError):
                        RR.plan(self.repo, self.valid_payload())
                    with self.assertRaises(ConfigError):
                        RR.current_hash(self.repo)
                    with self.assertRaises((ConfigError, ConsoleError)):
                        self.draft(self.service(), self.valid_payload())
                    if rel != CLI:       # apply_config 쪽 게시 계획도 0건으로 낮추지 않고 막는다
                        with self.assertRaises(ConfigError):
                            apply_config.plan(self.repo, "scripts", {"engine": "redis"})
                finally:
                    (self.repo / rel).write_bytes(backup)

    def test_apply_config_without_redis_registration_inputs_blocks(self):
        old = apply_config.ENGINE_SOURCES["redis"]
        legacy = tuple(path for path in old if path not in (REGISTRY, LIB, CLI))
        self.assertNotEqual(legacy, old)
        with mock.patch.dict(apply_config.ENGINE_SOURCES, {"redis": legacy}):
            row = self.blocked("ENGINE_SOURCES 에 등록 입력 없음")
            self.assertIn("바인딩", row["reason"])
            with self.assertRaises(ConfigError):
                RR.plan(self.repo, self.valid_payload())

    def test_apply_config_without_rendered_redis_lua_blocks(self):
        with mock.patch.object(apply_config, "rendered_redis_lua", None):
            self.blocked("rendered_redis_lua 없음")
            with self.assertRaises(ConfigError):
                RR.plan(self.repo, dict(self.valid_payload(), source_hash=RR.current_hash(self.repo)))

    def test_apply_config_render_mismatch_blocks(self):
        with mock.patch.object(apply_config, "rendered_redis_lua", return_value="-- different\n"):
            with self.assertRaises(ConfigError) as ctx:
                RR.plan(self.repo, self.create())
        self.assertIn("렌더 결과", str(ctx.exception))

    def corrupt_cases(self):
        good = self.lib.dump_registry([self.item()])
        item = self.item()

        def j(obj, compact=False):
            kw = dict(separators=(",", ":")) if compact else dict(indent=2, separators=(",", ": "))
            return (json.dumps(obj, sort_keys=True, ensure_ascii=True, **kw) + "\n").encode("ascii")

        def one(**change):
            data = dict(item, **change)
            return j({"schema": SCHEMA, "items": [data]})
        twenty_one = [self.item("console_i%02d" % n, sorted(self.lib.INFO_FIELDS)[n], True, "d") for n in range(21)]
        return {
            "invalid_utf8": b"\xff\xfe\x00",
            "bom": b"\xef\xbb\xbf" + good,
            "empty": b"",
            "null": b"null\n",
            "list_top": b"[]\n",
            "nan_constant": b'{"items": [], "schema": NaN}\n',
            "duplicate_key": b'{"items": [], "items": [], "schema": "' + SCHEMA.encode() + b'"}\n',
            "missing_items": j({"schema": SCHEMA}),
            "missing_schema": j({"items": []}),
            "other_schema": j({"schema": "dbops.redis.console-scripts/v2", "items": []}),
            "legacy_version_doc": j({"version": 1, "items": []}),
            "extra_top_key": j({"schema": SCHEMA, "items": [], "x": 1}),
            "item_missing_description": j({"schema": SCHEMA, "items": [{k: v for k, v in item.items() if k != "description"}]}),
            "item_extra_key": one(script="return 1"),
            "other_id": one(id="Bad-Id"),
            "other_field": one(args={"field": "not_a_real_info_field"}),
            "other_command": one(command="EVAL"),
            "enabled_string": one(enabled="true"),
            "duplicate_id": j({"schema": SCHEMA, "items": [item, dict(item, args={"field": "used_memory"})]}),
            "twenty_one_items": j({"schema": SCHEMA, "items": twenty_one}),
            "non_canonical_compact": j({"schema": SCHEMA, "items": [item]}, compact=True),
            "too_large": b" " * (self.lib.MAX_REGISTRY_BYTES + 1),
        }

    def test_corrupt_registry_blocks_read_plan_and_cli(self):
        for label, data in self.corrupt_cases().items():
            with self.subTest(case=label):
                self.put_registry(data)
                self.blocked(label)
                with self.assertRaises(ConfigError):
                    RR.plan(self.repo, dict(self.valid_payload(), source_hash=RR.current_hash(self.repo)))
                code, out, err = run_cli(self.repo / CLI, self.repo / BASE_LUA, self.repo / REGISTRY, check=True)
                self.assertEqual(code, 2, (label, err))                      # 검증 실패 rc 2
                self.assertEqual(out, b"")
        self.put_registry(self.lib.dump_registry([]))
        self.assertTrue(RR.read(self.repo)["supported"])

    def test_renderer_file_problems_block(self):
        source = (self.repo / LIB).read_text(encoding="utf-8")
        cases = {
            "syntax_error": "def (\n",
            "render_missing": source.replace("def render(", "def render_renamed(", 1),
            "dump_missing": source.replace("def dump_registry(", "def dump_renamed(", 1),
            "registry_path_changed": source.replace('REGISTRY_REL = "custom-metrics/redis/console-scripts.yaml"',
                                                   'REGISTRY_REL = "custom-metrics/redis/script-registry.yaml"', 1),
        }
        for label, text in cases.items():
            with self.subTest(case=label):
                if label != "syntax_error":
                    self.assertNotEqual(text, source, label)
                (self.repo / LIB).write_text(text, encoding="utf-8", newline="")
                self.blocked(label)
                with self.assertRaises(ConfigError):
                    RR.plan(self.repo, dict(self.valid_payload(), source_hash=RR.current_hash(self.repo)))

    def plan_with(self, **override):
        proxy = proxy_of(RR._lib(self.repo), **override)
        with mock.patch.object(RR, "_lib", return_value=proxy):
            return RR.plan(self.repo, self.create(**override.pop("_kw", {})))

    def test_renderer_misbehaviour_is_refused(self):
        real = self.lib
        base = self.base
        cases = {
            "render_returns_str": dict(render=lambda b, r: real.render(b, r).decode("utf-8")),
            "render_returns_empty": dict(render=lambda b, r: b""),
            "render_raises": dict(render=lambda b, r: (_ for _ in ()).throw(RuntimeError("boom"))),
            "render_oversize": dict(render=lambda b, r: b"x" * 900001),
            "render_none": dict(render=lambda b, r: None),
            "dump_returns_str": dict(dump_registry=lambda items: real.dump_registry(items).decode("ascii")),
            "dump_returns_empty": dict(dump_registry=lambda items: b""),
            "dump_returns_non_utf8": dict(dump_registry=lambda items: b"\xff\xfe"),
            "dump_returns_other_items": dict(dump_registry=lambda items: real.dump_registry([])),
            "parse_returns_non_list": dict(parse_registry=lambda data: ()),
            "parse_raises": dict(parse_registry=lambda data: (_ for _ in ()).throw(ValueError("x"))),
        }
        reasons = {"dump_returns_non_utf8": "UTF-8"}      # 다른 방어층(재인코딩 대조)이 같은 입력을 거절해도 이 규칙의 거절 사유를 구분한다
        for label, override in cases.items():
            with self.subTest(case=label):
                proxy = proxy_of(real, **override)
                with mock.patch.object(RR, "_lib", return_value=proxy):
                    with self.assertRaisesRegex(ConfigError, reasons.get(label, "")):
                        RR.plan(self.repo, dict(self.create(), source_hash=RR.current_hash(self.repo)))
        # 활성 0건인데 렌더 결과가 원본과 다르면 거절한다.
        zero_active = self.create(enabled=False)        # 렌더러 대체 전에 만든다(read() 도 대체 렌더러를 써서 안에서 만들면 source_hash 형식 오류로 먼저 거절됨)
        proxy = proxy_of(real, render=lambda b, r: b + b"-- extra\n")
        with mock.patch.object(RR, "_lib", return_value=proxy):
            with self.assertRaisesRegex(ConfigError, "0건인데"):
                RR.plan(self.repo, zero_active)
        self.assertEqual((self.repo / BASE_LUA).read_bytes(), base)

    def test_base_lua_problems_block(self):
        for label, data in (("empty", b""), ("non_utf8", b"\xff\xfe return r\n"), ("nul", b"a\x00b\nreturn r\n"),
                            ("oversize", b"-- x\n" + b"a" * 900001)):
            with self.subTest(case=label):
                (self.repo / BASE_LUA).write_bytes(data)
                self.blocked(label)

    def test_cli_exit_codes_and_streams(self):
        base, registry = self.repo / BASE_LUA, self.repo / REGISTRY
        out = self.folder / "out.lua"
        code, stdout, stderr = run_cli(self.repo / CLI, base, registry, out=out)
        self.assertEqual((code, stdout), (0, b""))
        self.assertEqual(out.read_bytes(), self.base)                             # 활성 0건 = 원본 바이트
        self.assertRegex(stderr.decode(), r"sha256=%s bytes=%d" % (sha(self.base), len(self.base)))
        code, stdout, stderr = run_cli(self.repo / CLI, base, self.repo / "custom-metrics/redis/none.yaml", out=out)
        self.assertEqual((code, stdout), (3, b""))                                # 레지스트리 부재 = 읽기 실패 rc 3
        self.assertFalse(out.exists())                                            # 실패 시 출력 파일을 남기지 않는다
        code, _, _ = run_cli(self.repo / CLI, self.repo / "custom-metrics/redis/none.lua", registry, out=out)
        self.assertEqual(code, 3)
        code, _, _ = run_cli(self.repo / CLI, base, registry, out=self.folder / "nodir" / "out.lua")
        self.assertEqual(code, 4)                                                 # 출력 실패 rc 4
        bad = _run_fixed([sys.executable, "-B", str(self.repo / CLI)], capture_output=True, timeout=60)
        self.assertEqual(bad.returncode, 64)                                      # 인자 오류 rc 64
        both = run_cli(self.repo / CLI, base, registry, out=out, check=False, extra=("--check",))
        self.assertEqual(both[0], 64)                                             # --out/--check 둘 다 금지


# ─────────────────────────────────────────────────────────────────────────────
class SqlContractUnchanged(_Base):
    def sql_payload(self):
        from test_script_registration import CASES      # 기존 SQL 등록 시험의 mysql 사례를 그대로 쓴다
        case = CASES["mysql"]
        return {"engine": "mysql", "tier": case["tier"], "name": case["name"], "query": case["query"],
                "metrics": [dict(x) for x in case["metrics"]], "enabled": True,
                "source_hash": SR.read(self.repo)["source_hash"]}

    def test_constants_and_redis_payload_still_rejected_by_sql_helper(self):
        self.assertEqual(SR.ENGINES, ("mysql", "postgresql", "sqlserver", "oracle"))
        self.assertEqual(SR.RULES_VERSION, "script-registration/3")   # SQL 규칙 판은 sqlcollect dc9c6f6 이 올렸다(Redis 등록은 바꾸지 않는다)
        self.assertNotIn("redis", SR.ENGINES)
        self.assertNotEqual(SR.RULES_VERSION, RR.RULES_VERSION)
        with self.assertRaises((ConfigError, ConsoleError)):
            SR.plan(self.repo, {"engine": "redis", "tier": "standard", "name": "x", "query": "SELECT 1",
                                "metrics": [], "enabled": True, "source_hash": "0" * 64})

    def test_sql_plan_has_no_publish_and_never_enters_redis_branch(self):
        svc = self.service()
        with mock.patch.object(RR, "plan", side_effect=AssertionError("redis helper must not run")), \
                mock.patch.object(publication, "attach_registration", side_effect=AssertionError("no attach")):
            files, previous, plan = svc.plan("script_registration", self.sql_payload())
        self.assertTrue(files)
        self.assertIsNone(previous)
        self.assertNotIn("publish", plan)
        self.assertFalse(plan["live_supported"])
        self.assertTrue(plan["requires_redeploy"])

    def test_sql_registration_deploy_is_still_refused_without_calling_runner(self):
        svc = self.service(runner=lambda *a, **k: self.fail("runner must not run"), live=True)
        change = self.save(svc, self.sql_payload())
        self.assertNotIn("publish", change["plan"])
        with self.assertRaises(ConsoleError) as ctx:
            svc.deploy(ADMIN, change["id"], {"reason": "deploy sql registration"})
        self.assertEqual(ctx.exception.code, "deployment_plan_required")

    def test_other_engine_scripts_plan_has_no_redis_inputs(self):
        for engine in ("mysql", "postgresql", "sqlserver", "oracle"):
            plan = apply_config.plan(self.repo, "scripts", {"engine": engine})
            for rel in (REGISTRY, LIB, CLI):
                self.assertNotIn(rel, plan["source_bindings"], (engine, rel))
            self.assertFalse([s for s in plan["steps"] if s["id"] == "content-redis-lua"], engine)

    def test_redis_scripts_plan_binds_registry_lib_cli_and_checks_lua_exactly(self):
        plan = apply_config.plan(self.repo, "scripts", {"engine": "redis"})
        for rel in (REGISTRY, LIB, CLI, BASE_LUA):
            self.assertIn(rel, plan["source_bindings"], rel)
        steps = {s["id"]: s for s in plan["steps"]}
        self.assertIn("publish-redis", steps)
        lua = steps["content-redis-lua"]
        self.assertEqual(lua["kind"], "readback")
        self.assertEqual(lua["expect"]["verifies"], "exact")
        self.assertEqual(lua["expect"]["configmap_data"]["name"], LUA_CM["name"])
        self.assertEqual(lua["expect"]["configmap_data"]["key"], LUA_CM["key"])
        self.assertEqual(lua["expect"]["configmap_data"]["sha256"], sha(self.base))        # 활성 0건 = 원본
        self.write(RR.plan(self.repo, self.create())[0])       # 레지스트리를 쓰면 step 해시·번들 해시·버전이 함께 바뀐다
        after = apply_config.plan(self.repo, "scripts", {"engine": "redis"})
        new_lua = next(s for s in after["steps"] if s["id"] == "content-redis-lua")
        self.assertNotEqual(new_lua["expect"]["configmap_data"]["sha256"], lua["expect"]["configmap_data"]["sha256"])
        self.assertNotEqual(after["version"], plan["version"])




# ─────────────────────────────────────────────────────────────────────────────
def deploy_result(result):
    return result.get("deploy_result") or (result.get("change") or {}).get("deploy_result") or result


class FakeCentral:
    """오프라인 모의 클러스터(runner). 실제 kubectl/bash/central-sync.sh 는 실행하지 않는다(클러스터 접근 0).

    publish : 4경로가 쓰는 것과 같은 인자 형태(--base --registry --out)로 *렌더러 CLI 하위 프로세스*를 실행하고, 그 출력 바이트만
              모의 ConfigMap 에 넣는다(rc≠0 이면 ConfigMap 을 건드리지 않는다 — 실제 경로의 '쓰기 전 중단'과 같은 모양).
    readback: `kubectl get configmap NAME -o json` 모양을 돌려준다. 호출은 모두 self.calls 에 기록한다.
    tier CM 은 이 시험의 대상이 아니라 apply_config.rendered_tier 결과를 그대로 낸다(Lua 판정에는 쓰지 않는다).
    """
    def __init__(self, repo, pair="root", namespace="db-monitoring", lua_override=None):
        self.repo = Path(repo)
        self.pair = pair
        self.ns = namespace
        self.lua_override = lua_override            # bytes: readback 에서 CM 내용을 바꿔 치기(변조 시험)
        self.calls = []
        self.version = "console-initial"
        self.lua_text = "-- previous central lua\n"
        self.publishes = []
        self.cli_runs = []

    def pair_paths(self):
        root = self.repo / "installer" if self.pair == "installer" else self.repo
        return root / CLI, root / BASE_LUA, root / REGISTRY

    def __call__(self, argv, cwd=None, timeout=None):
        self.calls.append(list(argv))
        if argv[:4] == ["bash", "scripts/central-sync.sh", "publish", "redis"] and len(argv) == 6 and argv[4] == "--version":
            script, base, registry = self.pair_paths()
            scratch = Path(tempfile.mkdtemp(dir=str(self.repo.parent)))
            try:
                rc, out, err = run_cli(script, base, registry, out=scratch / "out.lua")
                self.cli_runs.append(rc)
                if rc != 0:
                    return {"returncode": 1, "stdout": "", "stderr": "render failed rc=%d: %s" % (rc, err.decode("utf-8", "replace"))}
                self.lua_text = (scratch / "out.lua").read_bytes().decode("utf-8")
            finally:
                shutil.rmtree(scratch, ignore_errors=True)
            self.version = argv[5]
            self.publishes.append(argv[5])
            return {"returncode": 0, "stdout": "published", "stderr": ""}
        if argv == ["bash", "scripts/central-sync.sh", "status", "redis"]:
            return {"returncode": 0, "stdout": "# redis  (중앙 게시 버전: %s)\n" % self.version, "stderr": ""}
        if argv[:1] == ["kubectl"] and len(argv) == 8 and argv[1] == "-n" and argv[3:5] == ["get", "configmap"] and argv[6:] == ["-o", "json"]:
            data = self.configmap(argv[5])
            if data is None:
                return {"returncode": 1, "stdout": "", "stderr": "NotFound"}
            doc = {"metadata": {"name": argv[5], "namespace": argv[2]}, "data": data}
            return {"returncode": 0, "stdout": json.dumps(doc), "stderr": ""}
        return {"returncode": 97, "stdout": "", "stderr": "unsupported in fake: %s" % " ".join(argv[:4])}

    def configmap(self, name):
        if name == "redis-custom-lua":
            text = self.lua_text if self.lua_override is None else self.lua_override.decode("utf-8")
            return {"redis-custom-metrics.lua": text}
        if name == "redis-exporter-params":
            return {"SYNC_VERSION": self.version}
        for tier in ("realtime", "standard", "deep"):
            if name == "redis-custom-queries-%s" % tier:
                return {"%s.yaml" % tier: apply_config.rendered_tier(self.repo, "redis", tier)}
        return None


#: CM 하니스(f2cm_cases.py ITEM/ITEM_B)와 같은 공유 fixture. 같은 항목을 콘솔로 저장하면
#: CM 하니스 set_registry("two") 가 쓰는 lib.dump_registry([ITEM, ITEM_B]) 와 같은 bytes 여야 한다.
SHARED_A = {"id": "console_a", "command": "INFO_FIELD", "args": {"field": "connected_clients"}, "enabled": True,
            "description": "connected clients (fixture)"}
SHARED_B = {"id": "console_b", "command": "INFO_FIELD", "args": {"field": "maxclients"}, "enabled": False,
            "description": "maxclients (fixture, disabled)"}


class PublishWiring(_Base):
    @staticmethod
    def preflight_runner(calls):
        def runner(argv, cwd=None, timeout=None):
            calls.append(list(argv))
            return {"returncode": 0, "stdout": "{}", "stderr": ""}
        return runner

    deploy_result = staticmethod(deploy_result)

    def test_plan_attaches_redis_only_publish_with_approved_expectations(self):
        svc = self.service()
        files, previous, plan = svc.plan("script_registration", self.create())
        self.assertTrue(files)
        self.assertTrue(plan["live_supported"])
        self.assertEqual(plan["publish"]["engines"], ["redis"])
        self.assertEqual(plan["publish"]["namespace"], "db-monitoring")
        self.assertEqual(plan["publish"]["commands"], ["NAMESPACE=db-monitoring bash scripts/central-sync.sh publish redis"])
        expect = plan["publish"]["expect"]["redis"]
        self.assertEqual(set(expect), {"pre_source_hash", "after_source_hash", "version", "rendered_sha256"})
        self.assertEqual(expect["pre_source_hash"], plan["source_hash"])
        self.assertEqual(expect["after_source_hash"], plan["after_source_hash"])
        self.assertNotEqual(expect["pre_source_hash"], expect["after_source_hash"])
        self.assertEqual(expect["version"], plan["publish_version"])
        self.assertEqual(expect["rendered_sha256"], plan["rendered"]["after_sha256"])
        self.assertTrue(any("미검증" in note for note in plan["notes"]))
        self.assertTrue(plan["requires_redeploy"])

    def test_not_deployed_redis_adds_a_note_but_keeps_publish(self):
        (self.repo / "config.yaml").write_text("databases:\n  aurora_mysql:\n    - name: m\n", encoding="utf-8")
        _, _, plan = self.service().plan("script_registration", self.create())
        self.assertEqual(plan["publish"]["engines"], ["redis"])
        self.assertTrue(any("elasticache_redis" in note for note in plan["notes"]))

    def test_workshop_layout_has_no_publish_and_deploy_is_refused(self):
        (self.repo / "config.yaml").unlink()
        svc = self.service(runner=lambda *a, **k: self.fail("runner must not run"), live=True)
        ch = self.save(svc, self.create())
        self.assertNotIn("publish", ch["plan"])
        with self.assertRaises(ConsoleError) as ctx:
            svc.deploy(ADMIN, ch["id"], {"reason": "deploy redis registration"})
        self.assertEqual(ctx.exception.code, "deployment_plan_required")

    def test_deploy_reuses_apply_config_plan_and_reports_three_hashes(self):
        calls = []
        svc = self.service(runner=self.preflight_runner(calls), live=True)
        ch = self.save(svc, self.create())
        approved = ch["plan"]["publish"]["expect"]["redis"]
        pending = {"status": "published_pending", "steps": [], "readback": [], "bound_sources": ["x"]}
        with mock.patch.object(apply_config, "execute", return_value=pending) as execute:
            result = svc.deploy(ADMIN, ch["id"], {"reason": "deploy redis registration"})
        self.assertEqual(execute.call_count, 1)
        plan = execute.call_args.args[0]
        self.assertEqual(plan["engine"], "redis")
        publish_step = next(s for s in plan["steps"] if s["id"] == "publish-redis")
        self.assertEqual(publish_step["argv"],
                         ["bash", "scripts/central-sync.sh", "publish", "redis", "--version", approved["version"]])
        lua = next(s for s in plan["steps"] if s["id"] == "content-redis-lua")
        self.assertEqual(lua["expect"]["configmap_data"]["sha256"], approved["rendered_sha256"])
        self.assertTrue(execute.call_args.kwargs.get("confirm"))
        self.assertEqual(len(calls), 1)                                    # 사전 점검(중앙 CM 한 개 읽기)뿐
        self.assertIn("redis-exporter-params", " ".join(calls[0]))
        deploy = self.deploy_result(result)
        self.assertEqual(deploy["status"], "published_pending")           # '검증됨'이 아니다
        binding = deploy["post_save_binding"]["redis"]
        self.assertTrue(binding["match"], binding)
        self.assertEqual(binding["approved_pre_source_hash"], approved["pre_source_hash"])
        self.assertEqual(binding["approved_after_source_hash"], approved["after_source_hash"])
        self.assertEqual(binding["post_save_source_hash"], approved["after_source_hash"])
        self.assertNotEqual(binding["post_save_source_hash"], approved["pre_source_hash"])
        self.assertEqual(binding["post_save_rendered_sha256"], approved["rendered_sha256"])

    def assert_refused_before_cluster(self, svc, ch, calls, needle):
        with mock.patch.object(apply_config, "execute", side_effect=AssertionError("cluster step must not run")) as execute:
            result = svc.deploy(ADMIN, ch["id"], {"reason": "deploy redis registration"})
        self.assertEqual(execute.call_count, 0)
        self.assertEqual(calls, [], "preflight 포함 어떤 클러스터 명령도 실행되면 안 된다")
        deploy = self.deploy_result(result)
        self.assertEqual(deploy["status"], "not_executed")
        binding = deploy["post_save_binding"]["redis"]
        self.assertFalse(binding["match"])
        self.assertTrue(any(needle in problem for problem in binding["problems"]), binding["problems"])

    def saved(self):
        calls = []
        svc = self.service(runner=self.preflight_runner(calls), live=True)
        return svc, self.save(svc, self.create()), calls

    def test_post_save_drift_in_other_publish_input_is_refused_before_cluster(self):
        svc, ch, calls = self.saved()
        with (self.repo / "custom-metrics/redis/standard.yaml").open("a", encoding="utf-8", newline="") as handle:
            handle.write("\n# drift after approval\n")
        self.assert_refused_before_cluster(svc, ch, calls, "source_hash")

    def test_post_save_registry_rewrite_is_refused_before_cluster(self):
        svc, ch, calls = self.saved()
        items = self.registry_items()
        items[0]["enabled"] = False                  # 승인 뒤 다른 경로로 바뀐 레지스트리(렌더러 dump 로 정규형 유지)
        self.put_items(items)
        # 저장된 파일(registry)이 바뀌면 기존 store.begin_deploy 의 source_changed 가 post-save 바인딩보다 먼저 거절한다.
        with mock.patch.object(apply_config, "execute", side_effect=AssertionError("cluster step must not run")) as execute:
            with self.assertRaises(ConsoleError) as ctx:
                svc.deploy(ADMIN, ch["id"], {"reason": "deploy redis registration"})
        self.assertEqual(ctx.exception.code, "source_changed")
        self.assertEqual(execute.call_count, 0)
        self.assertEqual(calls, [], "클러스터 명령 0")

    def test_post_save_base_lua_change_is_refused_with_rendered_hash_mismatch(self):
        svc, ch, calls = self.saved()
        path = self.repo / BASE_LUA
        raw = path.read_bytes()
        self.assertTrue(raw.endswith(b"\nreturn r\n"))
        path.write_bytes(raw[:-len(b"return r\n")] + b"-- base lua edited after approval\nreturn r\n")   # 렌더 가능한 변경
        self.assert_refused_before_cluster(svc, ch, calls, "rendered_sha256")

    def test_post_save_base_lua_unrenderable_change_stops_at_plan_with_zero_cluster_access(self):
        svc, ch, calls = self.saved()
        with (self.repo / BASE_LUA).open("ab") as handle:
            handle.write(b"\n-- appended after the final return\n")            # 렌더러가 거절하는 변경(base_contract_mismatch)
        with mock.patch.object(apply_config, "execute", side_effect=AssertionError("cluster step must not run")) as execute:
            result = svc.deploy(ADMIN, ch["id"], {"reason": "deploy redis registration"})
        self.assertEqual(execute.call_count, 0)
        self.assertEqual(calls, [])
        deploy = self.deploy_result(result)
        self.assertEqual(deploy["status"], "not_executed")
        self.assertTrue(any("게시 계획을 만들지 못해" in note for note in deploy["notes"]), deploy["notes"])

    def test_post_save_renderer_lib_change_is_refused_before_cluster(self):
        svc, ch, calls = self.saved()
        with (self.repo / LIB).open("a", encoding="utf-8", newline="") as handle:
            handle.write("\n# renderer lib edited after approval\n")
        self.assert_refused_before_cluster(svc, ch, calls, "source_hash")

    def test_post_save_renderer_cli_change_is_refused_before_cluster(self):
        svc, ch, calls = self.saved()
        with (self.repo / CLI).open("a", encoding="utf-8", newline="") as handle:
            handle.write("\n# renderer cli edited after approval\n")
        self.assert_refused_before_cluster(svc, ch, calls, "source_hash")

    def test_post_save_binding_demands_the_approved_expect_of_a_registration_change(self):
        """저장된(승인된) 등록 변경안의 publish.expect 가 없거나 게시 엔진과 다르면 post-save 바인딩이 거절한다(클러스터 접근 전)."""
        svc, ch, calls = self.saved()
        change = self.store.get(ch["id"])
        plans = {"redis": apply_config.plan(self.repo, "scripts", {"engine": "redis"})}
        good = publication._post_save_binding(change, ["redis"], plans)
        self.assertTrue(good["redis"]["match"], good)

        def tampered(edit):
            copy = json.loads(json.dumps(change))
            edit(copy["plan"]["publish"])
            return copy

        cases = {
            "expect 없음": tampered(lambda p: p.pop("expect")),
            "expect 가 빈 객체": tampered(lambda p: p.update(expect={})),
            "expect 가 목록": tampered(lambda p: p.update(expect=[])),
            "엔진이 다른 expect": tampered(lambda p: p.update(expect={"mysql": p["expect"]["redis"]})),
            "엔진이 하나 더 있는 expect": tampered(lambda p: p.update(expect={"redis": p["expect"]["redis"], "mysql": p["expect"]["redis"]})),
        }
        for label, bad in cases.items():
            with self.subTest(case=label):
                with self.assertRaisesRegex(ConfigError, "post-save 바인딩"):
                    publication._post_save_binding(bad, ["redis"], plans)
        with self.subTest(case="게시 엔진이 redis 단독이 아님"):
            with self.assertRaisesRegex(ConfigError, "post-save 바인딩"):
                publication._post_save_binding(change, ["redis", "mysql"], plans)
        self.assertEqual(calls, [], "클러스터 명령 0")

    def test_verify_post_save_reports_each_mismatch(self):
        bindings = {path: "h" * 64 for path in RR.REQUIRED_SOURCES}
        want = {"pre_source_hash": "1" * 64, "after_source_hash": RR._hash(bindings), "version": "console-v",
                "rendered_sha256": "r" * 64}
        plan = {"source_bindings": bindings, "version": "console-v",
                "steps": [{"id": "content-redis-lua", "expect": {"configmap_data": {"sha256": "r" * 64}}}]}
        ok = RR.verify_post_save(plan, want)
        self.assertTrue(ok["match"], ok)
        self.assertEqual(ok["post_save_source_hash"], want["after_source_hash"])
        for key, value in (("source_bindings", dict(bindings, **{RR.REGISTRY_REL: "x" * 64})), ("version", "console-other")):
            bad = RR.verify_post_save(dict(plan, **{key: value}), want)
            self.assertFalse(bad["match"], key)
        no_step = RR.verify_post_save(dict(plan, steps=[]), want)
        self.assertFalse(no_step["match"])
        self.assertIsNone(no_step["post_save_rendered_sha256"])
        # 필수 게시 입력(레지스트리·lib·CLI·원본 Lua)이 바인딩에서 빠지면 source_missing 으로 막는다.
        for rel in RR.REQUIRED_SOURCES:
            short = {k: v for k, v in bindings.items() if k != rel}
            row = RR.verify_post_save(dict(plan, source_bindings=short), dict(want, after_source_hash=RR._hash(short)))
            self.assertFalse(row["match"], rel)
            self.assertTrue(any(p.startswith("source_missing") and rel in p for p in row["problems"]), (rel, row["problems"]))


# ─────────────────────────────────────────────────────────────────────────────
class EndToEndSameFixture(_Base):
    """합격 관문(계약): 같은 fixture 하나로

        콘솔 draft → approve → store.apply(저장) → 저장된 디스크 bytes 재읽기
          → lib.render · 렌더러 CLI --out(root 쌍·installer 쌍) · apply_config.rendered_redis_lua · apply_config.plan 의 기대 해시
          → deploy(모의 클러스터 publish; 렌더러 CLI 를 4경로와 같은 인자로 실행) → 모의 CM readback

    의 결과 SHA-256 이 전부 같아야 한다. 모의 클러스터는 FakeCentral(오프라인)이며 실제 bash 4경로 실행은 CM 담당 하니스(별도 결선 스크립트)가 한다."""

    def setUp(self):
        super().setUp()
        self.fake = FakeCentral(self.repo)
        self.svc = self.service(runner=self.fake, live=True)
        self.table = []

    def cli_sha(self, tag, pair="root"):
        root = self.repo / "installer" if pair == "installer" else self.repo
        out = self.folder / ("cli-%s-%s.lua" % (pair, tag))
        rc, so, se = run_cli(root / CLI, root / BASE_LUA, root / REGISTRY, out=out)
        self.assertEqual((rc, so), (0, b""), se)
        return sha(out.read_bytes()), out.read_bytes()

    def hashes(self, change):
        """저장 직후 디스크 bytes 에서 얻는 모든 경로의 렌더 결과 해시(저장·승인 기대값 포함)."""
        disk = self.registry_bytes()
        got = {"lib.render(disk)": sha(self.lib.render(self.base, disk))}
        got["cli root --out"] = self.cli_sha(change["id"], "root")[0]
        self.sync_installer()          # root=installer 쌍 동기화는 콘솔 밖 책임(계약) — 쌍이 같을 때의 결과를 본다
        self.assertEqual(self.registry_bytes(self.repo / "installer"), disk)
        got["cli installer --out"] = self.cli_sha(change["id"], "installer")[0]
        got["apply_config.rendered_redis_lua"] = sha(apply_config.rendered_redis_lua(self.repo).encode("utf-8"))
        plan = apply_config.plan(self.repo, "scripts", {"engine": "redis"})
        lua = next(s for s in plan["steps"] if s["id"] == "content-redis-lua")
        got["apply_config.plan content-redis-lua"] = lua["expect"]["configmap_data"]["sha256"]
        got["console plan rendered.after_sha256"] = change["plan"]["rendered"]["after_sha256"]
        got["console publish.expect rendered_sha256"] = change["plan"]["publish"]["expect"]["redis"]["rendered_sha256"]
        return got

    def step(self, label, payload, active_ids):
        change = self.store.get(self.save(self.svc, payload)["id"])   # draft → approve → store.apply 후 저장된 변경
        disk = self.registry_bytes()
        self.assertEqual(disk, change["files"][0]["after_text"].encode("utf-8"), label)   # 저장 bytes == 승인된 after_text
        items = self.lib.parse_registry(disk)
        self.assertEqual(sorted(i["id"] for i in items if i["enabled"]), sorted(active_ids), label)
        got = self.hashes(change)
        result = self.svc.deploy(ADMIN, change["id"], {"reason": "deploy redis registration"})
        deploy = deploy_result(result)
        self.assertEqual(deploy["status"], "published_pending", (label, deploy))
        self.assertNotEqual(deploy["status"], "verified")
        row = next(r for r in deploy["readback"] if r["id"] == "content-redis-lua")
        self.assertTrue(row["ok"], row)
        self.assertEqual(row["evidence"], "exact")
        got["mock CM readback (redis-custom-lua)"] = sha(self.fake.lua_text.encode("utf-8"))
        self.assertEqual(len(set(got.values())), 1, (label, got))
        rendered = self.fake.lua_text.encode("utf-8")
        for ident in ("console_a", "console_b"):                     # 활성 항목만 Lua 에 나타난다
            self.assertEqual(ident.encode() in rendered, ident in active_ids, (label, ident))
        if not active_ids:
            self.assertEqual(rendered, self.base, label)             # 활성 0건 = 원본 바이트 동일
        self.table.append({"step": label, "registry_sha256": sha(disk), "active": list(active_ids),
                           "rendered_sha256": next(iter(set(got.values()))), "paths_checked": sorted(got),
                           "deploy_status": deploy["status"], "published_version": self.fake.version})
        return change, disk

    def test_default_registry_is_canonical_empty_and_renders_the_original_lua_bytes(self):
        default = self.registry_bytes()
        self.assertEqual(default, self.lib.dump_registry([]))
        self.assertEqual(default, b'{\n  "items": [],\n  "schema": "%s"\n}\n' % SCHEMA.encode())
        for pair in ("root", "installer"):
            self.assertEqual(self.cli_sha("default", pair)[1], self.base, pair)
        self.assertEqual(self.lib.render(self.base, default), self.base)
        self.assertEqual(apply_config.rendered_redis_lua(self.repo).encode("utf-8"), self.base)

    def test_full_lifecycle_create_enable_disable_delete_hashes_agree_across_every_path(self):
        self.step("create b (disabled, zero active)", self.create(**{"ident": "console_b", "field": "maxclients", "enabled": False,
                                                                       "description": SHARED_B["description"]}), [])
        self.step("create a (enabled)", self.create(**{"ident": "console_a", "field": "connected_clients", "enabled": True,
                                                         "description": SHARED_A["description"]}), ["console_a"])
        self.step("enable b", self.act("enable", "console_b"), ["console_a", "console_b"])
        self.step("disable a", self.act("disable", "console_a"), ["console_b"])
        self.step("delete b", self.act("delete", "console_b"), [])
        self.step("delete a", self.act("delete", "console_a"), [])
        self.assertEqual(self.registry_bytes(), self.lib.dump_registry([]))            # 모두 지우면 기본(빈) 정규형으로 돌아온다
        self.assertEqual(self.fake.lua_text.encode("utf-8"), self.base)
        self.assertEqual(len(self.fake.publishes), 6)
        distinct = {row["rendered_sha256"] for row in self.table}
        self.assertEqual(len(distinct), 4, distinct)      # 원본 / a / a+b / b — 활성 집합이 같으면 Lua 도 같고, 다르면 다르다
        self.write_report()

    def test_console_saved_bytes_equal_the_cm_harness_fixture_registry(self):
        """CM 하니스 set_registry("two") 가 쓰는 dump_registry([ITEM, ITEM_B]) 와 콘솔이 저장한 bytes 가 같다."""
        self.save(self.svc, self.create(**{"ident": "console_a", "field": "connected_clients", "enabled": True,
                                           "description": SHARED_A["description"]}))
        self.save(self.svc, self.create(**{"ident": "console_b", "field": "maxclients", "enabled": False,
                                           "description": SHARED_B["description"]}))
        self.assertEqual(self.registry_bytes(), self.lib.dump_registry([SHARED_A, SHARED_B]))

    def test_mock_cm_content_mismatch_fails_closed_and_is_never_verified(self):
        self.fake.lua_override = b"-- tampered central lua\n"
        change = self.save(self.svc, self.create())
        result = self.svc.deploy(ADMIN, change["id"], {"reason": "deploy redis registration"})
        deploy = deploy_result(result)
        self.assertEqual(deploy["status"], "failed")
        self.assertNotIn("verified", json.dumps(deploy["status"]))
        row = next(r for r in deploy["readback"] if r["id"] == "content-redis-lua")
        self.assertFalse(row["ok"])
        self.assertIn("불일치", row["detail"])

    def test_installer_pair_not_synced_gives_a_different_cm_and_is_detected(self):
        """root 만 바꾸고 installer 쌍을 동기화하지 않으면 installer 경로가 올린 Lua 가 달라 readback 이 실패한다(쌍 parity 의 필요성)."""
        self.fake.pair = "installer"
        change = self.save(self.svc, self.create())
        self.assertNotEqual(self.registry_bytes(self.repo / "installer"), self.registry_bytes())
        result = self.svc.deploy(ADMIN, change["id"], {"reason": "deploy redis registration"})
        deploy = deploy_result(result)
        self.assertEqual(deploy["status"], "failed")
        row = next(r for r in deploy["readback"] if r["id"] == "content-redis-lua")
        self.assertFalse(row["ok"], row)

    def test_renderer_failure_on_the_publish_path_leaves_the_cm_untouched(self):
        change = self.save(self.svc, self.create())
        (self.repo / REGISTRY).write_bytes(b"{")               # 저장 뒤 손상: begin_deploy 가 source_changed 로 먼저 막는다
        with self.assertRaises(ConsoleError) as ctx:
            self.svc.deploy(ADMIN, change["id"], {"reason": "deploy redis registration"})
        self.assertEqual(ctx.exception.code, "source_changed")
        self.assertEqual(self.fake.calls, [], "클러스터 명령 0")
        self.assertEqual(self.fake.lua_text, "-- previous central lua\n")
        # 쌍 경로만 손상(root 는 정상)이면 publish 가 CM 쓰기 전에 실패해 이전 Lua 가 그대로 남고 단계는 failed 로 끝난다.
        self.fake.pair = "installer"
        (self.repo / REGISTRY).write_bytes(self.lib.dump_registry([]))
        self.sync_installer()
        (self.repo / "installer" / REGISTRY).write_bytes(b"{")
        plan = apply_config.plan(self.repo, "scripts", {"engine": "redis"})
        result = apply_config.execute(plan, self.fake, confirm=True)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.fake.lua_text, "-- previous central lua\n")
        self.assertEqual(self.fake.cli_runs[-1], 2)           # 렌더러 CLI rc=2(검증 실패) → CM 에 쓰지 않았다
        self.assertEqual(self.fake.publishes, [])

    def write_report(self):
        path = os.environ.get("F2_E2E_REPORT")
        if path:
            doc = {"base_lua_sha256": sha(self.base), "steps": self.table}
            Path(path).write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
