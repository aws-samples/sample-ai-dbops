import hashlib
import importlib.util
import json
from pathlib import Path
import unittest

BASE = Path(__file__).resolve().parents[2]
PHASE1 = BASE / 'scripts/tests' / (
    'test_redis_lua_missingness_installer.py' if BASE.name == 'installer'
    else 'test_redis_lua_missingness.py'
)


def existing_tests():
    spec = importlib.util.spec_from_file_location('redis_lua_phase1_fixtures', PHASE1)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RedisLuaMissingnessPhase2(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.phase1 = existing_tests()
        cls.phase1.RedisLuaMissingness.setUpClass()
        cls.harness_type = cls.phase1.RedisLuaMissingness

    def setUp(self):
        self.harness = self.harness_type()
        self.harness.fx = self.phase1.fixture()

    def run_lua(self, info=None):
        return self.harness.run_lua(self.harness.base if info is None else info)

    def test_normal_and_real_zero_preserve_flat_bytes_and_commands(self):
        expected = {
            'nominal': 'd7570dbeb68d9fc2d43f63a83e28346026a2d52f455af660480ebe286c23fca7',
            'write': '024884117a93ca7bfaf05022b2785fef26a12c38e5c2a9e1832380baef901395',
            'all': 'b94a71bccaaabb321ce4ba68ffd566fec772515a360715de691f3af2e81107c1',
            'timeout-missing': '80d372d811c27d506acc63bd95248c6bc7267fd3d1cfdf411bdf368d6549dd20',
        }
        base = self.harness.base
        variants = {
            'nominal': base,
            'write': self.phase1.replace(base, 'paused_actions:none', 'paused_actions:write'),
            'all': self.phase1.replace(base, 'paused_actions:none', 'paused_actions:all'),
            'timeout-missing': self.phase1.without(base, 'paused_timeout_milliseconds'),
        }
        commands = [('INFO',), ('SLOWLOG', 'GET', 32), ('MEMORY', 'STATS'),
                    ('COMMANDLOG', 'GET', 32, 'large-request'),
                    ('COMMANDLOG', 'GET', 32, 'large-reply')]
        for name, info in variants.items():
            with self.subTest(name=name):
                _, flat, calls = self.run_lua(info)
                keys = flat[::2]
                for marker in ('slowlog_invalid_entries',
                               'commandlog_large_request_invalid_entries',
                               'commandlog_large_reply_invalid_entries'):
                    self.assertIn(marker, keys)
                    self.assertEqual(flat[keys.index(marker) * 2 + 1], '0')
                original = [value for pos, value in enumerate(flat)
                            if flat[pos - pos % 2] not in (
                                'slowlog_invalid_entries',
                                'commandlog_large_request_invalid_entries',
                                'commandlog_large_reply_invalid_entries')]
                digest = hashlib.sha256(json.dumps(original, ensure_ascii=False,
                                                   separators=(',', ':')).encode('utf-8')).hexdigest()
                self.assertEqual(digest, expected[name])
                self.assertEqual(calls, commands)

    def test_slowlog_invalid_duration_does_not_invent_zero_or_attribute_command(self):
        self.harness.fx.SLOWLOG = [
            [11, 1, 0, ['GET', 'secret'], '10.0.1.1:9999', ''],
            [12, 2, 'bad', ['PRIVATE', 'secret'], '10.0.1.2:9999', ''],
            [13, 3, float('inf'), ['HIDDEN'], '10.0.1.3:9999', ''],
        ]
        metrics, _, calls = self.run_lua()
        self.assertEqual(metrics['slowlog_sampled_entries'], '1')
        self.assertEqual(metrics['slowlog_invalid_entries'], '2')
        self.assertEqual(metrics['slowlog_max_duration_usec'], '0')
        self.assertEqual(metrics['slowlog_sum_duration_usec'], '0')
        self.assertEqual(metrics['slowlog_cmd_entries_get'], '1')
        self.assertEqual(metrics['slowlog_distinct_cmds'], '1')
        self.assertEqual(metrics['slowlog_distinct_clients'], '1')
        self.assertFalse(any(k.startswith(('slowlog_cmd_entries_private',
                                           'slowlog_cmd_entries_hidden')) for k in metrics))
        self.assertEqual(len(calls), 5)

        self.harness.fx.SLOWLOG = self.harness.fx.SLOWLOG[1:]
        metrics, _, _ = self.run_lua()
        self.assertEqual(metrics['slowlog_sampled_entries'], '0')
        self.assertEqual(metrics['slowlog_invalid_entries'], '2')
        self.assertNotIn('slowlog_max_duration_usec', metrics)
        self.assertNotIn('slowlog_sum_duration_usec', metrics)
        self.assertEqual(metrics['slowlog_distinct_cmds'], '0')
        self.assertEqual(metrics['slowlog_distinct_clients'], '0')

    def test_empty_slowlog_keeps_existing_zero_aggregates(self):
        self.harness.fx.SLOWLOG = []
        metrics, _, _ = self.run_lua()
        self.assertEqual(metrics['slowlog_sampled_entries'], '0')
        self.assertEqual(metrics['slowlog_max_duration_usec'], '0')
        self.assertEqual(metrics['slowlog_sum_duration_usec'], '0')
        self.assertEqual(metrics['slowlog_invalid_entries'], '0')

    def test_commandlog_invalid_duration_is_scoped_to_each_type(self):
        self.harness.fx.COMMANDLOG = {
            'large-request': [[1, 2, 'bad', ['SECRET', 'arg'], '10.0.1.1:9000', '']],
            'large-reply': [[1, 2, 0, ['GET', 'secret'], '10.0.1.2:9000', ''],
                            [2, 3, float('nan'), ['HIDDEN'], '10.0.1.3:9000', '']],
        }
        metrics, _, calls = self.run_lua()
        self.assertEqual(metrics['cap_commandlog'], '1')
        self.assertEqual(metrics['commandlog_large_request_entries'], '0')
        self.assertEqual(metrics['commandlog_large_request_invalid_entries'], '1')
        self.assertNotIn('commandlog_large_request_max_bytes', metrics)
        self.assertNotIn('commandlog_large_request_sum_bytes', metrics)
        self.assertEqual(metrics['commandlog_large_request_distinct_cmds'], '0')
        self.assertEqual(metrics['commandlog_large_reply_entries'], '1')
        self.assertEqual(metrics['commandlog_large_reply_invalid_entries'], '1')
        self.assertEqual(metrics['commandlog_large_reply_max_bytes'], '0')
        self.assertEqual(metrics['commandlog_large_reply_sum_bytes'], '0')
        self.assertEqual(metrics['commandlog_large_reply_cmd_entries_get'], '1')
        self.assertEqual(metrics['commandlog_large_reply_distinct_clients'], '1')
        self.assertFalse(any('hidden' in k or 'secret' in k for k in metrics))
        self.assertEqual([c[0] for c in calls], ['INFO', 'SLOWLOG', 'MEMORY', 'COMMANDLOG', 'COMMANDLOG'])

    def test_empty_commandlogs_keep_existing_zero_aggregates(self):
        self.harness.fx.COMMANDLOG = {'large-request': [], 'large-reply': []}
        metrics, _, _ = self.run_lua()
        for prefix in ('commandlog_large_request', 'commandlog_large_reply'):
            self.assertEqual(metrics[prefix + '_entries'], '0')
            self.assertEqual(metrics[prefix + '_max_bytes'], '0')
            self.assertEqual(metrics[prefix + '_sum_bytes'], '0')
            self.assertEqual(metrics[prefix + '_invalid_entries'], '0')

    def test_rejected_queries_do_not_report_invalid_count(self):
        for denied in ('SLOWLOG', 'COMMANDLOG'):
            with self.subTest(denied=denied):
                def simulate(info):
                    rt = self.harness.lua51.LuaRuntime(unpack_returned_tuples=False)
                    calls = []
                    fixture = self.harness.fx

                    def table(value):
                        if isinstance(value, (list, tuple)):
                            return rt.table_from([table(item) for item in value])
                        return value

                    def command(*args):
                        calls.append(tuple(args))
                        if args[0] == denied:
                            return rt.table_from({'err': 'permission denied'})
                        if args[0] == 'INFO':
                            return info
                        head = ' '.join(str(arg) for arg in args[:2]).upper()
                        if head == 'SLOWLOG GET':
                            return table(fixture.SLOWLOG)
                        if head == 'MEMORY STATS':
                            return table(fixture.MEMORY_STATS)
                        if head == 'COMMANDLOG GET':
                            return table(fixture.COMMANDLOG[args[3]])
                        self.fail('unexpected command: %r' % (args,))

                    redis = rt.table_from({'pcall': command,
                                           'call': lambda *args: self.fail('redis.call used')})
                    result = rt.execute(self.phase1.SANDBOX)(self.harness.source, redis)
                    flat = [result[index] for index in range(1, len(result) + 1)]
                    self.assertEqual(len(flat) % 2, 0)
                    metrics = dict(zip(flat[::2], flat[1::2]))
                    self.assertEqual(len(metrics) * 2, len(flat))
                    return metrics, calls

                metrics, calls = simulate(self.harness.base)
                if denied == 'SLOWLOG':
                    self.assertEqual(metrics['cap_slowlog'], '0')
                    self.assertNotIn('slowlog_invalid_entries', metrics)
                    self.assertEqual(metrics['commandlog_large_request_invalid_entries'], '0')
                else:
                    self.assertEqual(metrics['cap_commandlog'], '0')
                    self.assertNotIn('commandlog_large_request_invalid_entries', metrics)
                    self.assertNotIn('commandlog_large_reply_invalid_entries', metrics)
                    self.assertEqual(metrics['slowlog_invalid_entries'], '0')
                self.assertEqual(len(calls), 5)

    def test_memory_missing_or_invalid_hashtable_omits_only_related_metrics(self):
        for memory in (
            ['total.allocated', 100, 'keys.bytes-per-key', 0],
            ['total.allocated', 100, 'db.0', ['overhead.hashtable.main', 'bad'],
             'keys.bytes-per-key', 0],
            ['total.allocated', 100, 'db.0', ['overhead.hashtable.main', float('nan')],
             'keys.bytes-per-key', 0],
        ):
            with self.subTest(memory=memory):
                self.harness.fx.MEMORY_STATS = memory
                metrics, _, _ = self.run_lua()
                self.assertEqual(metrics['cap_memory_stats'], '1')
                self.assertEqual(metrics['mem_bytes_per_key'], '0')
                self.assertNotIn('mem_overhead_hashtable_bytes', metrics)
                self.assertNotIn('mem_overhead_hashtable_share', metrics)

    def test_memory_real_zero_keeps_zero_and_share(self):
        self.harness.fx.MEMORY_STATS = [
            'total.allocated', 100, 'db.0', ['overhead.hashtable.main', 'bad',
                                            'overhead.hashtable.expires', 0],
            'keys.bytes-per-key', 3,
        ]
        metrics, _, _ = self.run_lua()
        self.assertEqual(metrics['mem_overhead_hashtable_bytes'], '0')
        self.assertEqual(metrics['mem_overhead_hashtable_share'], '0.000000')
        self.assertEqual(metrics['mem_bytes_per_key'], '3')

    def test_dispatched_tier_keys_match_new_invalid_metrics(self):
        root = BASE.parent if BASE.name == 'installer' else BASE
        names = ('slowlog_invalid_entries', 'commandlog_large_request_invalid_entries',
                 'commandlog_large_reply_invalid_entries')
        tiers = (root / 'custom-metrics/redis/standard.yaml',
                 root / 'installer/custom-metrics/redis/standard.yaml')
        metrics_sections = [tier.read_text(encoding='utf-8').split('metrics:\n', 1)[1]
                            for tier in tiers]
        self.assertEqual(*metrics_sections)
        for section in metrics_sections:
            for name in names:
                self.assertEqual(section.count('key="' + name + '"'), 1)
        metrics, _, _ = self.run_lua()
        self.assertEqual({name: metrics[name] for name in names},
                         dict.fromkeys(names, '0'))

    def test_unknown_pause_does_not_claim_none_or_timeout(self):
        for paused in ('unknown', 'paused', 'writeextra', 'write-unknown', 'all?', 'none,extra', ''):
            with self.subTest(paused=paused):
                info = self.phase1.replace(self.harness.base, 'paused_actions:none',
                                           'paused_actions:' + paused)
                metrics, _, calls = self.run_lua(info)
                self.assertNotIn('clients_paused_code', metrics)
                self.assertNotIn('clients_paused_timeout_ms', metrics)
                self.assertEqual(len(calls), 5)


if __name__ == '__main__':
    unittest.main()
