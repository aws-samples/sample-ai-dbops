import importlib.util
import math
import os
from pathlib import Path
import re
import unittest

BASE = Path(__file__).resolve().parents[2]
LUA_PATH = BASE / 'custom-metrics/redis/redis-custom-metrics.lua'
FIXTURE_PATH = BASE / 'scripts/tests/test_redis_lua_metrics.py'
SANDBOX = r"""
return function(src, redis)
  local allowed = {
    assert=assert, error=error, ipairs=ipairs, next=next, pairs=pairs, pcall=pcall,
    select=select, tonumber=tonumber, tostring=tostring, type=type, unpack=unpack,
    rawget=rawget, rawset=rawset, rawequal=rawequal, setmetatable=setmetatable,
    getmetatable=getmetatable, string=string, table=table, math=math, redis=redis,
  }
  local env = setmetatable({}, {
    __index=function(_, k)
      local v = allowed[k]
      if v == nil then error("unknown global: " .. tostring(k), 2) end
      return v
    end,
    __newindex=function(_, k) error("global write: " .. tostring(k), 2) end,
  })
  local f, err = loadstring(src, '=redis-custom-metrics.lua')
  if not f then error(err, 0) end
  setfenv(f, env)
  return f()
end
"""


def fixture():
    spec = importlib.util.spec_from_file_location('redis_lua_existing_fixtures', FIXTURE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def without(info, key):
    result, count = re.subn(r'(?m)^' + re.escape(key) + r':[^\r\n]*\r?\n', '', info)
    assert count == 1, (key, count)
    return result


def replace(info, old, new):
    assert info.count(old) == 1, old
    return info.replace(old, new)


class RedisLuaMissingness(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from lupa import lua51
        except ImportError:
            if os.environ.get('DBOPS_REQUIRE_LUA') == '1':
                raise RuntimeError('Lua 5.1 runtime is required')
            raise unittest.SkipTest('Lua 5.1 runtime gate not run: lupa.lua51 unavailable')
        cls.lua51 = lua51
        cls.fx = fixture()
        cls.source = LUA_PATH.read_text(encoding='utf-8')
        cls.base = cls.fx.INFO_BASE.format(cluster='0', vkver='8.1.2', paused='none', paused_ms=0)

    def run_lua(self, info=None, *, info_result=None):
        rt = self.lua51.LuaRuntime(unpack_returned_tuples=False)
        self.assertEqual(rt.eval('_VERSION'), 'Lua 5.1')
        calls = []

        def table(value):
            if isinstance(value, (list, tuple)):
                return rt.table_from([table(item) for item in value])
            return value

        def command(*args):
            calls.append(tuple(args))
            name = ' '.join(str(arg) for arg in args[:2]).upper()
            if args[0] == 'INFO':
                return info if info_result is None else info_result(rt)
            if name == 'SLOWLOG GET':
                return table(self.fx.SLOWLOG[:int(args[2])])
            if name == 'MEMORY STATS':
                return table(self.fx.MEMORY_STATS)
            if name == 'COMMANDLOG GET':
                return table(self.fx.COMMANDLOG[args[3]])
            if name == 'CLUSTER INFO':
                return 'cluster_state:ok\r\ncluster_known_nodes:3\r\n'
            if name == 'CLUSTER NODES':
                return self.fx.CLUSTER_NODES
            self.fail('Unexpected Redis command: %r' % (args,))

        redis = rt.table_from({'pcall': command, 'call': lambda *args: self.fail('redis.call used')})
        result = rt.execute(SANDBOX)(self.source, redis)
        flat = [result[index] for index in range(1, len(result) + 1)]
        self.assertEqual(len(flat) % 2, 0)
        metrics = dict(zip(flat[::2], flat[1::2]))
        self.assertEqual(len(metrics) * 2, len(flat))
        for value in metrics.values():
            self.assertIsInstance(value, str)
            self.assertTrue(math.isfinite(float(value)), value)
        return metrics, flat, calls

    def test_root_installer_identical(self):
        root = BASE.parent if BASE.name == 'installer' else BASE
        left = (root / 'custom-metrics/redis/redis-custom-metrics.lua').read_bytes()
        right = (root / 'installer/custom-metrics/redis/redis-custom-metrics.lua').read_bytes()
        self.assertEqual(left, right)

    def test_real_zero_and_negative_lag_are_not_missing(self):
        normal, _, commands = self.run_lua(self.base)
        self.assertEqual(normal['repl_max_slave_lag_bytes'], '61000')
        self.assertEqual(normal['clients_paused_timeout_ms'], '0')
        self.assertEqual([item[0] for item in commands],
                         ['INFO', 'SLOWLOG', 'MEMORY', 'COMMANDLOG', 'COMMANDLOG'])
        zero = replace(replace(replace(self.base, 'master_repl_offset:1001000',
                                       'master_repl_offset:0'), 'offset=1000000', 'offset=0'),
                       'offset=940000', 'offset=0')
        negative = replace(self.base, 'master_repl_offset:1001000', 'master_repl_offset:900000')
        for info in (zero, negative):
            with self.subTest(info=info[info.index('master_repl_offset:'):][:30]):
                metrics, _, actual = self.run_lua(info)
                self.assertEqual(metrics['repl_max_slave_lag_bytes'], '0')
                self.assertEqual(metrics['repl_backlog_pressure_ratio'], '0.000000')
                self.assertEqual(actual, commands)

    def test_missing_master_offset_only_omits_derived_metrics(self):
        original, _, commands = self.run_lua(self.base)
        missing = {'repl_max_slave_lag_bytes', 'repl_backlog_pressure_ratio',
                   'repl_backlog_margin_bytes'}
        for info in (without(self.base, 'master_repl_offset'),
                     replace(self.base, 'master_repl_offset:1001000', 'master_repl_offset:UNKNOWN')):
            with self.subTest(info=info):
                metrics, _, actual = self.run_lua(info)
                self.assertTrue(missing.isdisjoint(metrics))
                self.assertEqual(metrics, {k: v for k, v in original.items() if k not in missing})
                self.assertEqual(actual, commands)

    def test_missing_pause_timeout_does_not_claim_zero(self):
        for action, code in (('none', '0'), ('write', '1'), ('all', '2')):
            info = without(replace(self.base, 'paused_actions:none', 'paused_actions:' + action),
                           'paused_timeout_milliseconds')
            with self.subTest(action=action):
                metrics, _, commands = self.run_lua(info)
                self.assertEqual(metrics['clients_paused_code'], code)
                self.assertNotIn('clients_paused_timeout_ms', metrics)
                self.assertEqual([item[0] for item in commands],
                                 ['INFO', 'SLOWLOG', 'MEMORY', 'COMMANDLOG', 'COMMANDLOG'])

    def test_info_failure_stops_before_any_other_command(self):
        variants = (lambda rt: rt.table_from({'err': 'denied'}), lambda rt: False,
                    lambda rt: None, lambda rt: rt.table_from({'ok': 'OK'}),
                    lambda rt: 42, lambda rt: rt.table_from([]))
        for variant in variants:
            with self.subTest(variant=variant):
                metrics, flat, calls = self.run_lua(self.base, info_result=variant)
                self.assertEqual(flat, ['script_info_ok', '0'])
                self.assertEqual(metrics, {'script_info_ok': '0'})
                self.assertEqual(calls, [('INFO',)])


if __name__ == '__main__':
    unittest.main()
