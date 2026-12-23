"""Strict localhost header-boundary assertions. Never convert transport errors into success."""
import http.client
import json
from urllib.parse import urlsplit


def assert_header_refused(case, path, doc, overrides, *, error_code='origin_refused', unchanged_paths=()):
    """Send headers only for checks that must reject before reading a declared JSON body.

    Normal, authentication and CSRF requests must use the test's full-body request method.
    A timeout, reset, malformed JSON or an unrelated error is a test failure, not a rejection.
    """
    case.assertTrue(set(overrides) <= {'Origin', 'Host', 'Sec-Fetch-Site'})
    expected_host = urlsplit(case.origin).netloc
    bad_host = 'Host' in overrides and (overrides['Host'] is None or overrides['Host'].lower() != expected_host.lower())
    bad_origin = 'Origin' in overrides and overrides['Origin'] != case.origin
    cross_site = overrides.get('Sec-Fetch-Site') == 'cross-site'
    case.assertTrue(bad_host or bad_origin or cross_site, 'Use full-body requests for CSRF/auth and valid origins')
    case.assertEqual(error_code, 'host_refused' if bad_host else 'origin_refused')
    before = (case.store.revision(), case.store.changes(), case.store.audits())
    def files():
        return {str(p): p.read_bytes() if p.is_file() else None for p in unchanged_paths}
    before_files = files()
    headers = {'Origin': case.origin, 'Content-Type': 'application/json',
               'Cookie': getattr(case, 'cookie', ''), 'X-CSRF-Token': getattr(case, 'csrf', ''),
               'Content-Length': str(len(json.dumps(doc).encode('utf-8')))}
    headers.update(overrides)
    conn = http.client.HTTPConnection('127.0.0.1', case.port, timeout=5)
    try:
        conn.putrequest('POST', path, skip_host='Host' in overrides)
        for key, value in headers.items():
            if value is not None:
                conn.putheader(key, value)
        conn.endheaders()
        response = conn.getresponse()
        body = json.loads(response.read())
        case.assertEqual(response.status, 403, body)
        case.assertEqual(body['error']['code'], error_code)
    finally:
        conn.close()
    case.assertEqual((case.store.revision(), case.store.changes(), case.store.audits()), before)
    case.assertEqual(files(), before_files)
