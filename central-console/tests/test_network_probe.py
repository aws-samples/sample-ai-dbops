"""Network probe contract with injected fake resolver/connector; real DNS/TCP is blocked."""
from pathlib import Path
from unittest import mock
import errno
import functools
import io
import json
import socket
import subprocess
import sys
import threading
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'central-console'))
from dbops_console import network_probe as probe_mod

SCRIPT = ROOT / 'central-console' / 'dbops_console' / 'network_probe.py'
CIDRS = ['10.20.0.0/16']
FIXED = '2026-11-11T00:00:00Z'
WILDCARD_V4 = '.'.join(['0'] * 4)   # unspecified IPv4 address the probe must refuse
# Result/exception types used by the fake runners below (same classes the real subprocess API returns/raises).
_CompletedProcess = subprocess.CompletedProcess
_TimeoutExpired = subprocess.TimeoutExpired


def _run_fixed(argv, **kwargs):
    """Run a test child process without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def answer(*ips):
    return [(socket.AF_INET6 if ':' in ip else socket.AF_INET, socket.SOCK_STREAM, 6, '',
             (ip, 5432) if ':' not in ip else (ip, 5432, 0, 0)) for ip in ips]


class Fake:
    def __init__(self, answers=None, dns_error=None, tcp_error=None):
        self.answers, self.dns_error, self.tcp_error = answers, dns_error, tcp_error
        self.resolved, self.connected = [], []

    def resolver(self, host, port):
        self.resolved.append((host, port))
        if self.dns_error:
            raise self.dns_error
        return self.answers

    def connector(self, address, port, timeout):
        self.connected.append((address, port, timeout))
        if self.tcp_error:
            raise self.tcp_error


def blocked(*_a, **_k):
    raise AssertionError('real network API must not be used in tests')


class NoNetwork(unittest.TestCase):
    def setUp(self):
        for name in ('getaddrinfo', 'socket', 'create_connection', 'gethostbyname'):
            patcher = mock.patch.object(socket, name, blocked)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_probe(self, fake, host='db1.corp.example', port=5432, cidrs=CIDRS, timeout=3.0):
        return probe_mod.probe(host, port, cidrs, timeout, resolver=fake.resolver,
                               connector=fake.connector, clock=lambda: FIXED)


class Validation(NoNetwork):
    def test_hosts(self):
        self.assertEqual(probe_mod.validate_host('DB1.Corp.Example'), 'db1.corp.example')
        self.assertEqual(probe_mod.validate_host('10.20.1.5'), '10.20.1.5')
        self.assertEqual(probe_mod.validate_host('fd12:0::1'), 'fd12::1')
        for bad in ('', ' db', 'db ', 'localhost', 'x.localhost', '10.1', '0x7f.1', '2130706433',
                    'fe80::1%eth0', '-a.example', 'a-.example', 'a_b.example', 'http://x',
                    'a..b', 'db;rm', 'a' * 64 + '.example', ('a.' * 127) + 'ab', None, 5, b'db'):
            with self.subTest(bad=bad), self.assertRaises(probe_mod.ProbeInputError):
                probe_mod.validate_host(bad)

    def test_ports_and_timeouts(self):
        self.assertEqual(probe_mod.validate_port(5432), 5432)
        for bad in (0, 65536, -1, True, '5432', 5432.0, None):
            with self.subTest(bad=bad), self.assertRaises(probe_mod.ProbeInputError):
                probe_mod.validate_port(bad)
        self.assertEqual(probe_mod.validate_timeout(3), 3.0)
        for bad in (0.4, 10.1, True, '3', None, float('nan')):
            with self.subTest(bad=bad), self.assertRaises(probe_mod.ProbeInputError):
                probe_mod.validate_timeout(bad)

    def test_cidrs(self):
        self.assertEqual(len(probe_mod.parse_allow_cidrs(['10.20.0.0/16', '192.168.10.0/24', 'fd12:3456::/48'])), 3)
        for bad in (['0.0.0.0/0'], ['8.8.8.0/24'], ['10.0.0.0/7'], ['10.0.0.1/16'], ['127.0.0.0/8'],
                    ['169.254.0.0/16'], ['169.254.169.254/32'], ['100.64.0.0/10'], ['224.0.0.0/4'],
                    ['::1/128'], ['fe80::/64'], ['fd00:ec2::/32'], ['fc00::/7'], ['10.0.0.5'],
                    [], '10.20.0.0/16', ['10.%d.0.0/16' % i for i in range(17)], [None]):
            with self.subTest(bad=bad), self.assertRaises(probe_mod.ProbeInputError):
                probe_mod.parse_allow_cidrs(bad)

    def test_address_scope(self):
        nets = probe_mod.parse_allow_cidrs(['10.20.0.0/16', 'fd12:3456::/48'])
        self.assertTrue(probe_mod.address_allowed('10.20.1.5', nets))
        self.assertTrue(probe_mod.address_allowed('::ffff:10.20.1.5', nets))
        self.assertTrue(probe_mod.address_allowed('fd12:3456::5', nets))
        for bad in ('10.21.0.1', '192.168.1.1', '127.0.0.1', '::ffff:127.0.0.1', '169.254.169.254',
                    '8.8.8.8', WILDCARD_V4, '::', 'fd00:ec2::254', 'fe80::1', '224.0.0.1', 'not-ip', '10.20.1.5%1'):
            with self.subTest(bad=bad):
                self.assertFalse(probe_mod.address_allowed(bad, nets))


class Probe(NoNetwork):
    def test_success_connects_only_selected_allowed_ip(self):
        fake = Fake(answer('10.20.1.5', '10.20.1.5', '10.20.1.6'))
        result = self.run_probe(fake)
        self.assertEqual(fake.resolved, [('db1.corp.example', 5432)])
        self.assertEqual(fake.connected, [('10.20.1.5', 5432, 3.0)])
        self.assertEqual(set(result), probe_mod.RESULT_KEYS)
        self.assertEqual((result['ok'], result['stage'], result['code'], result['address']),
                         (True, 'tcp', 'TCP_OK', '10.20.1.5'))
        self.assertEqual(result['checked_at'], FIXED)
        self.assertIn('TLS', result['unverified'])
        self.assertIn('SQL 실행', result['unverified'])

    def test_rebinding_mixed_answers_fail_closed(self):
        for extra in ('169.254.169.254', '127.0.0.1', '8.8.8.8', '10.99.0.1', '::1', 'fd00:ec2::254'):
            with self.subTest(extra=extra):
                fake = Fake(answer('10.20.1.5', extra))
                result = self.run_probe(fake)
                self.assertEqual(result['code'], 'ADDRESS_OUT_OF_SCOPE')
                self.assertIsNone(result['address'])
                self.assertEqual(fake.connected, [])

    def test_dns_answer_shapes(self):
        cases = [([], 'DNS_NO_ADDRESS'), (None, 'DNS_NO_ADDRESS'),
                 ([('bad',)], 'ADDRESS_OUT_OF_SCOPE'), ([(2, 1, 6, '', (167772161, 5432))], 'ADDRESS_OUT_OF_SCOPE')]
        for answers, code in cases:
            with self.subTest(answers=answers):
                fake = Fake(answers)
                self.assertEqual(self.run_probe(fake)['code'], code)
                self.assertEqual(fake.connected, [])

    def test_ip_literal_skips_dns(self):
        fake = Fake()
        self.assertEqual(self.run_probe(fake, host='10.20.3.4')['code'], 'TCP_OK')
        self.assertEqual(fake.resolved, [])
        self.assertEqual(fake.connected, [('10.20.3.4', 5432, 3.0)])
        for host in ('127.0.0.1', '169.254.169.254', '10.21.0.1', '8.8.8.8'):
            with self.subTest(host=host):
                fake = Fake()
                self.assertEqual(self.run_probe(fake, host=host)['code'], 'ADDRESS_OUT_OF_SCOPE')
                self.assertEqual((fake.resolved, fake.connected), ([], []))

    def test_invalid_input_touches_nothing(self):
        for kwargs in ({'host': 'localhost'}, {'port': 0}, {'cidrs': ['0.0.0.0/0']}, {'timeout': 60}):
            with self.subTest(kwargs=kwargs):
                fake = Fake(answer('10.20.1.5'))
                result = self.run_probe(fake, **kwargs)
                self.assertEqual((result['stage'], result['code']), ('input', 'INVALID_INPUT'))
                self.assertEqual((fake.resolved, fake.connected), ([], []))

    def test_dns_errors(self):
        cases = [(socket.gaierror(socket.EAI_NONAME, 'secret-detail'), 'DNS_NOT_FOUND'),
                 (socket.gaierror(socket.EAI_AGAIN, 'secret-detail'), 'DNS_TEMPORARY'),
                 (socket.gaierror(socket.EAI_FAIL, 'secret-detail'), 'DNS_ERROR'),
                 (RuntimeError('secret-detail'), 'DNS_ERROR')]
        for error, code in cases:
            with self.subTest(code=code):
                fake = Fake(dns_error=error)
                result = self.run_probe(fake)
                self.assertEqual((result['stage'], result['code']), ('dns', code))
                self.assertNotIn('secret-detail', json.dumps(result, ensure_ascii=False))
                self.assertEqual(fake.connected, [])

    def test_dns_hang_is_bounded(self):
        release = threading.Event()
        self.addCleanup(release.set)
        connected = []
        result = probe_mod.probe('db1.corp.example', 5432, CIDRS, 0.5,
                                 resolver=lambda h, p: release.wait(30) and answer('10.20.1.5'),
                                 connector=lambda *a: connected.append(a), clock=lambda: FIXED)
        self.assertEqual(result['code'], 'DNS_TIMEOUT')
        self.assertEqual(connected, [])

    def test_tcp_errors(self):
        cases = [(socket.timeout('secret-detail'), 'TCP_TIMEOUT'), (TimeoutError(), 'TCP_TIMEOUT'),
                 (ConnectionRefusedError(errno.ECONNREFUSED, 'secret-detail'), 'TCP_REFUSED'),
                 (OSError(errno.EHOSTUNREACH, 'secret-detail'), 'TCP_UNREACHABLE'),
                 (OSError(errno.ENETUNREACH, 'secret-detail'), 'TCP_UNREACHABLE'),
                 (OSError(10065, 'secret-detail'), 'TCP_UNREACHABLE'),
                 (OSError(errno.EACCES, 'secret-detail'), 'TCP_ERROR')]
        for error, code in cases:
            with self.subTest(code=code):
                result = self.run_probe(Fake(answer('10.20.1.5'), tcp_error=error))
                self.assertEqual((result['ok'], result['stage'], result['code'], result['address']),
                                 (False, 'tcp', code, '10.20.1.5'))
                self.assertEqual(result['guide'], probe_mod.GUIDES[code])
                self.assertNotIn('secret-detail', json.dumps(result, ensure_ascii=False))
                self.assertEqual(set(result), probe_mod.RESULT_KEYS)

    def test_guides_cover_required_sections(self):
        g = probe_mod.GUIDES
        for code, words in (('DNS_NOT_FOUND', ('회사 DNS', 'Private hosted zone', 'VPC 리졸버')),
                            ('TCP_TIMEOUT', ('라우팅', 'NACL', '보안 그룹', '방화벽', '포트')),
                            ('TCP_REFUSED', ('호스트', '포트', '리스너')),
                            ('ADDRESS_OUT_OF_SCOPE', ('DNS', '허용 CIDR', '등록 호스트')),
                            ('TCP_OK', ('TLS', '인증', 'SQL'))):
            for word in words:
                self.assertIn(word, g[code], (code, word))


class WorkerProtocol(NoNetwork):
    def call_main(self, argv, fake=None):
        fake = fake or Fake(answer('10.20.1.5'))
        out = io.StringIO()
        rc = probe_mod.main(argv, resolver=fake.resolver, connector=fake.connector,
                            stdout=out, clock=lambda: FIXED)
        return rc, out.getvalue(), fake

    def test_main_emits_single_contract_line(self):
        rc, text, fake = self.call_main(['--host', 'db1.corp.example', '--port', '5432',
                                         '--allow-cidr', '10.20.0.0/16', '--timeout', '2.5'])
        self.assertEqual(rc, 0)
        self.assertEqual(len(text.splitlines()), 1)
        self.assertNotIn('db1.corp.example', text)
        self.assertEqual(probe_mod.parse_worker_output(text, returncode=0, allow_cidrs=CIDRS), json.loads(text))
        self.assertEqual(fake.connected, [('10.20.1.5', 5432, 2.5)])
        rc, _, _ = self.call_main(['--host', 'db1.corp.example', '--port', '5432', '--allow-cidr', '10.20.0.0/16'],
                                  Fake(answer('10.20.1.5'), tcp_error=ConnectionRefusedError()))
        self.assertEqual(rc, 1)

    def test_main_rejects_anything_outside_fixed_flags(self):
        base = ['--host', 'db1.corp.example', '--port', '5432', '--allow-cidr', '10.20.0.0/16']
        for argv in (base + ['--command', 'id'], base + ['extra'], ['--help'], base[:2],
                     ['--host', 'db1.corp.example', '--port', '05432', '--allow-cidr', '10.20.0.0/16'],
                     ['--host', 'db1.corp.example', '--port', '5432 ', '--allow-cidr', '10.20.0.0/16'],
                     base + ['--timeout', '1e1'], ['--ho', 'db1.corp.example', '--port', '5432', '--allow-cidr', '10.20.0.0/16'],
                     ['--host', 'db1.corp.example', '--port', '5432']):
            with self.subTest(argv=argv):
                rc, text, fake = self.call_main(argv)
                self.assertEqual(rc, 2)
                data = json.loads(text)
                self.assertEqual((data['stage'], data['code']), ('input', 'INVALID_INPUT'))
                self.assertNotIn('db1.corp.example', text)
                self.assertEqual((fake.resolved, fake.connected), ([], []))

    def test_main_unexpected_failure_is_redacted(self):
        def boom(*_a):
            raise KeyError('secret-detail')
        with mock.patch.object(probe_mod, 'probe', boom):
            rc, text, _ = self.call_main(['--host', 'db1.corp.example', '--port', '5432', '--allow-cidr', '10.20.0.0/16'])
        self.assertEqual((rc, json.loads(text)['code']), (1, 'WORKER_ERROR'))
        self.assertNotIn('secret-detail', text)

    def parse(self, raw, rc=0, cidrs=CIDRS):
        return probe_mod.parse_worker_output(raw, returncode=rc, allow_cidrs=cidrs)

    def emitted(self, fake=None, host='10.20.1.5'):
        return json.loads(self.call_main(['--host', host, '--port', '5432', '--allow-cidr', '10.20.0.0/16'], fake)[1])

    def test_parse_worker_output_is_strict(self):
        good = self.emitted()
        tampered = [dict(good, extra=1), dict(good, guide='x'), dict(good, ok=False), dict(good, code='NOPE'),
                    dict(good, schema='v0'), dict(good, address='010.20.1.5'), dict(good, address=5),
                    dict(good, checked_at='now'), dict(good, unverified=[]), dict(good, stage='sql'),
                    dict(good, code=['TCP_OK'])]
        for value in tampered:
            with self.subTest(value=value):
                self.assertEqual(self.parse(json.dumps(value))['code'], 'WORKER_ERROR')
        for raw in ('', 'not json', json.dumps(good) + '\n' + json.dumps(good), b'\xff', None):
            with self.subTest(raw=raw):
                self.assertEqual(self.parse(raw)['code'], 'WORKER_ERROR')
        self.assertEqual(self.parse(json.dumps(good).encode()), good)

    def test_parse_rejects_forged_success(self):
        good = self.emitted()
        forged = [dict(good, stage='dns'), dict(good, stage='input'), dict(good, stage='worker'),
                  dict(good, address=None), dict(good, address='10.99.0.1'), dict(good, address='169.254.169.254'),
                  dict(good, address='127.0.0.1'), dict(good, address='8.8.8.8'), dict(good, address='::ffff:127.0.0.1'),
                  dict(good, code='WORKER_TIMEOUT', stage='worker', ok=False, address=None,
                       guide=probe_mod.GUIDES['WORKER_TIMEOUT'])]
        for value in forged:
            with self.subTest(value=value):
                self.assertEqual(self.parse(json.dumps(value))['code'], 'WORKER_ERROR')
        for cidrs in (None, [], ['0.0.0.0/0'], ['10.99.0.0/16'], '10.20.0.0/16'):
            with self.subTest(cidrs=cidrs):
                self.assertEqual(self.parse(json.dumps(good), cidrs=cidrs)['code'], 'WORKER_ERROR')

    def test_parse_requires_matching_returncode(self):
        ok = json.dumps(self.emitted())
        refused = json.dumps(self.emitted(Fake(tcp_error=ConnectionRefusedError())))
        dns = json.dumps(self.emitted(Fake(dns_error=socket.gaierror(socket.EAI_NONAME, 'x')), host='db1.corp.example'))
        invalid = json.dumps(self.emitted(host='localhost'))
        for raw, rc in ((ok, 0), (refused, 1), (dns, 1), (invalid, 2)):
            with self.subTest(raw=raw, rc=rc):
                self.assertEqual(self.parse(raw, rc)['code'], json.loads(raw)['code'])
        for raw, rc in ((ok, 1), (ok, 2), (ok, 3), (ok, -9), (ok, None), (ok, False), (refused, 0),
                        (refused, 2), (dns, 0), (invalid, 0), (invalid, 1)):
            with self.subTest(raw=raw, rc=rc):
                self.assertEqual(self.parse(raw, rc)['code'], 'WORKER_ERROR')

    def test_parse_rejects_address_outside_tcp_stage(self):
        refused = self.emitted(Fake(tcp_error=ConnectionRefusedError()))
        self.assertEqual(self.parse(json.dumps(dict(refused, address=None)), 1)['code'], 'WORKER_ERROR')
        dns = self.emitted(Fake(dns_error=socket.gaierror(socket.EAI_NONAME, 'x')), host='db1.corp.example')
        self.assertEqual(self.parse(json.dumps(dict(dns, address='10.20.1.5')), 1)['code'], 'WORKER_ERROR')

    def test_run_worker_uses_fixed_isolated_argv(self):
        good = self.call_main(['--host', '10.20.1.5', '--port', '5432', '--allow-cidr', '10.20.0.0/16'])[1]
        calls = []

        def runner(argv, **kwargs):
            calls.append((argv, kwargs))
            return _CompletedProcess(argv, 0, good.encode(), b'traceback secret-detail')
        result = probe_mod.run_worker('py', SCRIPT, 'db1.corp.example', 5432, ['10.20.0.0/16'], 2.0, runner=runner)
        self.assertEqual(result['code'], 'TCP_OK')
        argv, kwargs = calls[0]
        self.assertEqual(argv, ['py', '-I', '-S', str(SCRIPT), '--host', 'db1.corp.example', '--port', '5432',
                                '--timeout', '2.0', '--allow-cidr', '10.20.0.0/16'])
        self.assertEqual(kwargs['timeout'], 2 * 2.0 + probe_mod.SUBPROCESS_SLACK)
        self.assertIs(kwargs['shell'], False)
        self.assertLessEqual(set(kwargs['env']), {'SYSTEMROOT'})
        self.assertNotIn('secret-detail', json.dumps(result, ensure_ascii=False))

    def test_run_worker_failures(self):
        def timeout(argv, **kwargs):
            raise _TimeoutExpired(argv, kwargs['timeout'])
        self.assertEqual(probe_mod.run_worker('py', SCRIPT, 'db', 5432, CIDRS, 1.0, runner=timeout)['code'], 'WORKER_TIMEOUT')
        crashed = lambda argv, **k: _CompletedProcess(argv, 3, b'', b'')
        self.assertEqual(probe_mod.run_worker('py', SCRIPT, 'db', 5432, CIDRS, 1.0, runner=crashed)['code'], 'WORKER_ERROR')
        garbage = lambda argv, **k: _CompletedProcess(argv, 0, b'hello', b'')
        self.assertEqual(probe_mod.run_worker('py', SCRIPT, 'db', 5432, CIDRS, 1.0, runner=garbage)['code'], 'WORKER_ERROR')
        never = lambda *a, **k: self.fail('runner must not start for invalid input')
        for host, port, cidrs, timeout in (('db', 5432, CIDRS, 99), ('localhost', 5432, CIDRS, 1.0),
                                           ('db', 0, CIDRS, 1.0), ('db', 5432, ['0.0.0.0/0'], 1.0),
                                           ('--command', 5432, CIDRS, 1.0)):
            with self.subTest(host=host, port=port, cidrs=cidrs, timeout=timeout):
                result = probe_mod.run_worker('py', SCRIPT, host, port, cidrs, timeout, runner=never)
                self.assertEqual(result['code'], 'INVALID_INPUT')

    def test_run_worker_rejects_forged_child_output(self):
        good = self.emitted()
        for value, rc in ((dict(good, address='10.99.0.1'), 0), (dict(good, address='169.254.169.254'), 0),
                          (good, 1), (dict(good, stage='dns'), 0)):
            with self.subTest(value=value, rc=rc):
                forged = lambda argv, _v=value, _rc=rc, **k: _CompletedProcess(argv, _rc, json.dumps(_v).encode(), b'')
                result = probe_mod.run_worker('py', SCRIPT, 'db1.corp.example', 5432, CIDRS, 1.0, runner=forged)
                self.assertEqual((result['ok'], result['code'], result['address']), (False, 'WORKER_ERROR', None))


class RealSubprocessInputRejection(unittest.TestCase):
    """Child process rejects the public CIDR during validation, before any resolver/connector exists."""

    def test_child_rejects_before_network(self):
        done = _run_fixed([sys.executable, '-I', '-S', str(SCRIPT), '--host', 'db1.corp.example',
                               '--port', '5432', '--allow-cidr', '8.8.8.0/24', '--timeout', '1.0'],
                              capture_output=True, timeout=15, stdin=subprocess.DEVNULL,
                              env=probe_mod.worker_env(), check=False)
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual(done.stderr, b'')
        data = probe_mod.parse_worker_output(done.stdout, returncode=done.returncode, allow_cidrs=CIDRS)
        self.assertEqual((data['stage'], data['code']), ('input', 'INVALID_INPUT'))


if __name__ == '__main__':
    unittest.main()
