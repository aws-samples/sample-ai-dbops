"""Prove the boundary assertion cannot turn transport errors or unrelated errors into passes."""
from pathlib import Path
import http.client
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from http_boundary_assertions import assert_header_refused


class HeaderAssertionTests(unittest.TestCase):
    def setUp(self):
        self.port = 12345
        self.origin = 'http://127.0.0.1:12345'
        self.cookie, self.csrf = 'test-session', 'test-csrf'
        self.store = MagicMock()
        self.store.revision.return_value = 7
        self.store.changes.return_value = []
        self.store.audits.return_value = []
        self.conn = MagicMock()
        self.response = self.conn.getresponse.return_value
        self.response.status = 403
        self.response.read.return_value = b'{"error":{"code":"origin_refused"}}'
        patcher = patch('http_boundary_assertions.http.client.HTTPConnection', return_value=self.conn)
        self.factory = patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, overrides=None, **kwargs):
        return assert_header_refused(self, '/api/changes', {'reason': '한글 본문'},
                                     {'Origin': 'http://evil.invalid'} if overrides is None else overrides, **kwargs)

    def test_sends_headers_but_no_body_and_closes(self):
        self.call()
        self.factory.assert_called_once_with('127.0.0.1', self.port, timeout=5)
        self.conn.putrequest.assert_called_once_with('POST', '/api/changes', skip_host=False)
        self.conn.putheader.assert_any_call('Content-Length', str(len(json.dumps({'reason': '한글 본문'}).encode('utf-8'))))
        self.conn.endheaders.assert_called_once_with()
        self.conn.request.assert_not_called()
        self.conn.send.assert_not_called()
        self.conn.close.assert_called_once_with()

    def test_missing_origin_and_cross_site(self):
        for overrides in ({'Origin': None}, {'Sec-Fetch-Site': 'cross-site'}):
            with self.subTest(overrides=overrides):
                self.conn.reset_mock()
                self.call(overrides)
                sent = dict(c.args for c in self.conn.putheader.call_args_list)
                if 'Origin' in overrides:
                    self.assertNotIn('Origin', sent)
                self.conn.close.assert_called_once_with()

    def test_host_override_does_not_add_duplicate_host(self):
        self.response.read.return_value = b'{"error":{"code":"host_refused"}}'
        self.call({'Host': 'evil.invalid'}, error_code='host_refused')
        self.conn.putrequest.assert_called_once_with('POST', '/api/changes', skip_host=True)
        self.assertEqual([c.args for c in self.conn.putheader.call_args_list if c.args[0] == 'Host'], [('Host', 'evil.invalid')])

    def test_refuses_csrf_auth_or_valid_boundary_without_connecting(self):
        for overrides in ({}, {'Origin': self.origin}, {'X-CSRF-Token': 'wrong'}, {'Cookie': ''}, {'Origin': 'http://evil.invalid', 'Cookie': ''}):
            with self.subTest(overrides=overrides), self.assertRaises(AssertionError):
                self.call(overrides)
        self.factory.assert_not_called()

    def test_transport_errors_propagate_and_always_close(self):
        for exc in (ConnectionAbortedError(10053, 'test'), ConnectionResetError('test'), TimeoutError('test'), http.client.RemoteDisconnected('test')):
            with self.subTest(error=type(exc).__name__):
                self.conn.reset_mock()
                self.conn.getresponse.side_effect = exc
                with self.assertRaises(type(exc)):
                    self.call()
                self.conn.close.assert_called_once_with()

    def test_wrong_status_is_not_a_pass(self):
        for code in (200, 401, 500):
            with self.subTest(status=code):
                self.response.status = code
                with self.assertRaises(AssertionError):
                    self.call()

    def test_wrong_error_or_non_json_is_not_a_pass(self):
        for body, error in ((b'{"error":{"code":"csrf_refused"}}', AssertionError), (b'{}', KeyError), (b'not JSON', ValueError)):
            with self.subTest(body=body):
                self.response.read.return_value = body
                with self.assertRaises(error):
                    self.call()

    def test_revision_changes_or_audits_mutation_is_detected(self):
        for field, values in (('revision', [7, 8]), ('changes', [[], [{'id': 'unexpected'}]]), ('audits', [[], [{'event': 'unexpected'}]])):
            with self.subTest(field=field):
                method = getattr(self.store, field)
                method.side_effect = values
                with self.assertRaises(AssertionError):
                    self.call()
                method.side_effect = None

    def test_created_or_modified_file_is_detected(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('DBOPS_TEST_TMP')) as temp:
            path = Path(temp) / 'config.yaml'
            for initial in (None, b'enabled: false\n'):
                if path.exists():
                    path.unlink()
                if initial is not None:
                    path.write_bytes(initial)
                def read():
                    path.write_bytes(b'enabled: true\n')
                    return b'{"error":{"code":"origin_refused"}}'
                self.response.read.side_effect = read
                with self.assertRaises(AssertionError):
                    self.call(unchanged_paths=(path,))


if __name__ == '__main__':
    unittest.main()
