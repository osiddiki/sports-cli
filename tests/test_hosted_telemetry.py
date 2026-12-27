"""Unit tests for anonymous playback telemetry ingestion, scrubbing, auth, storage and summary."""
import datetime as dt
import io
import json
import os
import tempfile
import time
import unittest
import urllib.error
from unittest import mock

from sportscli import app, hosteddb, hosted_telemetry as telemetry, web

SECRET = 'telemetry-test-secret'
TOKEN = 'teletok123'
READ_TOKEN = 'read-secret-token-xyz'


def wsgi_call(handler, method, path, headers=None, body=b'', scheme='https'):
    path, _, query = path.partition('?')
    environ = {
        'REQUEST_METHOD': method,
        'PATH_INFO': path or '/',
        'QUERY_STRING': query,
        'SERVER_NAME': 'sports.example',
        'SERVER_PORT': '443',
        'SERVER_PROTOCOL': 'HTTP/1.1',
        'wsgi.version': (1, 0),
        'wsgi.url_scheme': scheme,
        'wsgi.input': io.BytesIO(body),
        'wsgi.errors': io.StringIO(),
        'wsgi.multithread': False,
        'wsgi.multiprocess': False,
        'wsgi.run_once': False,
        'REMOTE_ADDR': '203.0.113.9',
        'CONTENT_LENGTH': str(len(body)),
    }
    for name, value in (headers or {}).items():
        key = 'HTTP_' + name.upper().replace('-', '_')
        if name.lower() == 'content-type':
            environ['CONTENT_TYPE'] = value
        else:
            environ[key] = value
    captured = {}

    def start_response(status, response_headers, exc_info=None):
        captured['status'] = status
        captured['headers'] = response_headers

    chunks = handler(environ, start_response)
    return int(captured['status'].split()[0]), captured['headers'], b''.join(chunks)


class SanitizeAndScrubTests(unittest.TestCase):
    def test_strips_unknown_pii_fields_and_scrubs_urls_and_tokens(self):
        raw = {
            'session_id': '11111111-2222-4333-8444-555555555555',
            'event': 'play_error',
            'browser': 'Mozilla/5.0 iPhone raw UA',
            'ip': '192.0.2.44',
            'cookie': 'session=secret',
            'url': 'https://secret.example/live.m3u8?token=abc',
            'net_type': '4g',
            'downlink_mbps': 9999.0,
            'rtt_ms': -5,
            'provider': 'PPV https://evil.example/x',
            'kind': 'ppv',
            'quality': '1080p',
            'source_hash': 'https://not-a-hash.example/',
            'label': 'Lakers at Celtics token=supersecret123 10.0.0.1',
            'data': {
                'reason': 'failed fetching https://cdn.example/a.m3u8?sig=12345 ' + ('A' * 60),
                'http_status': 403,
                'secret_key': 'drop-me',
                'recovery_step': 'invalid_step',
            },
        }
        cleaned = telemetry.sanitize_event(raw, source='client')
        self.assertIsNotNone(cleaned)
        self.assertEqual(cleaned['browser'], 'other')
        self.assertNotIn('ip', cleaned)
        self.assertNotIn('cookie', cleaned)
        self.assertNotIn('url', cleaned)
        self.assertIsNone(cleaned['source_hash'])
        self.assertEqual(cleaned['downlink_mbps'], 1000.0)
        self.assertEqual(cleaned['rtt_ms'], 0)
        self.assertNotIn('https://', cleaned['provider'])
        self.assertNotIn('supersecret123', cleaned['label'])
        self.assertNotIn('10.0.0.1', cleaned['label'])
        self.assertNotIn('https://', cleaned['data']['reason'])
        self.assertNotIn('A' * 40, cleaned['data']['reason'])
        self.assertNotIn('secret_key', cleaned['data'])
        self.assertNotIn('recovery_step', cleaned['data'])
        self.assertEqual(cleaned['data']['http_status'], 403)

    def test_client_cannot_spoof_server_only_events(self):
        for name in ('proxy_error', 'proxy_fallback', 'play_server_error'):
            self.assertIsNone(telemetry.sanitize_event({
                'session_id': '11111111-2222-4333-8444-555555555555',
                'event': name,
            }, source='client'))
            self.assertIsNotNone(telemetry.sanitize_event({
                'session_id': 'server-proxy',
                'event': name,
            }, source='server'))

    def test_rejects_invalid_session_id_and_oversized_batches(self):
        self.assertIsNone(telemetry.sanitize_event({'session_id': 'bad id!', 'event': 'play_start'}))
        self.assertIsNone(telemetry.sanitize_event({'session_id': 'short', 'event': 'play_start'}))
        events, err = telemetry.parse_batch({
            'session_id': '11111111-2222-4333-8444-555555555555',
            'events': [{'event': 'play_start'}] * (telemetry.MAX_BATCH_EVENTS + 1),
        })
        self.assertEqual(events, [])
        self.assertIsNotNone(err)

    def test_rate_limiter_bounds_server_events(self):
        limiter = telemetry.RateLimiter(max_events=2, window_seconds=10.0)
        self.assertTrue(limiter.allow(now=1.0))
        self.assertTrue(limiter.allow(now=2.0))
        self.assertFalse(limiter.allow(now=3.0))
        self.assertTrue(limiter.allow(now=12.0))


class TelemetryEndpointTests(unittest.TestCase):
    def setUp(self):
        hosteddb._MEMORY['games'] = {}
        hosteddb._MEMORY['replays'] = {}
        hosteddb._MEMORY['meta'] = {}
        hosteddb._MEMORY['telemetry'] = []
        self.store = hosteddb.Store()
        self.wsgi, self.page, _links = web.start(
            {'web_token': TOKEN}, host='127.0.0.1', port=0, directory=tempfile.mkdtemp(),
            behind_proxy=True, stateless=True, proxy_secret=SECRET, bind=False,
            public_host=True, store=self.store)
        self.addCleanup(self.page.close)

    def https(self, extra=None):
        headers = {'Host': 'sports.example', 'X-Forwarded-Proto': 'https'}
        if extra:
            headers.update(extra)
        return headers

    def test_get_fails_closed_when_token_unset_or_wrong(self):
        with mock.patch.dict(os.environ, {'TELEMETRY_TOKEN': ''}, clear=False):
            status, _h, body = wsgi_call(self.wsgi, 'GET', '/api/telemetry', self.https())
            self.assertEqual(status, 404)
            self.assertNotIn(b'summary', body)

        with mock.patch.dict(os.environ, {'TELEMETRY_TOKEN': READ_TOKEN}, clear=False):
            status, _h, _b = wsgi_call(self.wsgi, 'GET', '/api/telemetry', self.https())
            self.assertEqual(status, 403)
            status, _h, _b = wsgi_call(
                self.wsgi, 'GET', '/api/telemetry',
                self.https({'Authorization': 'Bearer wrong-token'}))
            self.assertEqual(status, 403)
            status, _h, _b = wsgi_call(
                self.wsgi, 'GET', '/api/telemetry',
                self.https({'Authorization': f'Basic {READ_TOKEN}'}))
            self.assertEqual(status, 403)

    def test_post_csrf_body_cap_and_batch_cap(self):
        body = json.dumps({
            'session_id': '11111111-2222-4333-8444-555555555555',
            'events': [{'event': 'play_start'}],
        }).encode()
        status, _h, _b = wsgi_call(
            self.wsgi, 'POST', '/api/telemetry',
            self.https({'Origin': 'https://evil.example', 'Sec-Fetch-Site': 'cross-site',
                        'Content-Type': 'application/json'}),
            body)
        self.assertEqual(status, 403)

        big = b'{"x":"' + b'a' * (telemetry.MAX_BODY_BYTES + 10) + b'"}'
        status, _h, _b = wsgi_call(
            self.wsgi, 'POST', '/api/telemetry',
            self.https({'Sec-Fetch-Site': 'same-origin', 'Content-Type': 'application/json'}),
            big)
        self.assertEqual(status, 413)

        too_many = json.dumps({
            'session_id': '11111111-2222-4333-8444-555555555555',
            'events': [{'event': 'stall'}] * 31,
        }).encode()
        status, _h, _b = wsgi_call(
            self.wsgi, 'POST', '/api/telemetry',
            self.https({'Sec-Fetch-Site': 'same-origin', 'Content-Type': 'application/json'}),
            too_many)
        self.assertEqual(status, 400)

    def test_post_ingest_and_authorized_get_summary_and_filters(self):
        sid1 = '11111111-2222-4333-8444-555555555555'
        sid2 = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'
        payload1 = {
            'session_id': sid1,
            'browser': 'ios-safari',
            'net': {'net_type': '4g', 'downlink_mbps': 1.2, 'rtt_ms': 140, 'online': True},
            'events': [
                {'event': 'play_start', 'provider': 'PPV', 'kind': 'ppv', 'quality': '1080p', 'source_hash': 'abcdef012345'},
                {'event': 'first_frame', 'provider': 'PPV', 'kind': 'ppv', 'data': {'ttff_ms': 1200, 'bandwidth_kbps': 2500}},
                {'event': 'stall', 'provider': 'PPV', 'kind': 'ppv', 'data': {'ms': 4500, 'buffered_ahead_s': 0.2, 'current_time_s': 12.5, 'recovery_step': 'nudge'}},
                {'event': 'failover', 'provider': 'PPV', 'kind': 'ppv', 'data': {'from_index': 0, 'to_index': 1, 'reason': 'Stream stalled.'}},
                {'event': 'network_change', 'online': False, 'data': {}},
                {'event': 'hls_error', 'provider': 'PPV', 'kind': 'ppv', 'data': {'http_status': 403, 'error_type': 'networkError', 'error_details': 'fragLoadError', 'fatal': True}},
            ],
        }
        payload2 = {
            'session_id': sid2,
            'browser': 'desktop-chrome',
            'net': {'net_type': '4g', 'downlink_mbps': 25.0, 'rtt_ms': 25, 'online': True},
            'events': [
                {'event': 'play_start', 'provider': 'Monster', 'kind': 'direct', 'quality': '720p', 'source_hash': '999999abcdef'},
                {'event': 'first_frame', 'provider': 'Monster', 'kind': 'direct', 'data': {'ttff_ms': 4000}},
                {'event': 'hls_error', 'provider': 'Monster', 'kind': 'direct', 'data': {'http_status': 502, 'error_details': 'FRAG_LOAD_ERROR', 'fatal': False}},
                {'event': 'session_summary', 'provider': 'Monster', 'kind': 'direct', 'data': {'watch_s': 120.5, 'stall_count': 0, 'stall_ms': 0, 'avg_kbps': 4500, 'min_kbps': 2100, 'failover_count': 0}},
            ],
        }
        for payload in (payload1, payload2):
            status, _h, resp = wsgi_call(
                self.wsgi, 'POST', '/api/telemetry',
                self.https({'Sec-Fetch-Site': 'same-origin', 'Content-Type': 'application/json'}),
                json.dumps(payload).encode())
            self.assertEqual(status, 202)
            self.assertEqual(json.loads(resp)['accepted'], len(payload['events']))

        with mock.patch.dict(os.environ, {'TELEMETRY_TOKEN': READ_TOKEN}, clear=False):
            status, _h, resp = wsgi_call(
                self.wsgi, 'GET', f'/api/telemetry?hours=24&event=stall&session_id={sid1}&limit=10',
                self.https({'Authorization': f'Bearer {READ_TOKEN}'}))
        self.assertEqual(status, 200)
        data = json.loads(resp)
        self.assertEqual(len(data['events']), 1)
        self.assertEqual(data['events'][0]['event'], 'stall')
        self.assertEqual(data['events'][0]['session_id'], sid1)

        summary = data['summary']
        self.assertEqual(summary['total_sessions'], 2)
        self.assertEqual(summary['total_events'], 10)
        self.assertEqual(summary['ttff_ms']['count'], 2)
        self.assertEqual(summary['ttff_ms']['median'], 2600.0)
        self.assertEqual(summary['stall_rate'], 0.5)
        self.assertEqual(summary['failover_rate'], 0.5)
        self.assertEqual(summary['error_causes']['client_offline'], 1)
        self.assertGreaterEqual(summary['error_causes']['client_low_downlink'], 1)
        self.assertEqual(summary['error_causes']['server_proxy_403'], 1)
        self.assertEqual(summary['error_causes']['server_proxy_5xx'], 1)
        self.assertEqual(summary['error_causes']['hls_stall'], 1)
        self.assertIn('PPV:ppv', summary['by_provider'])
        self.assertIn('Monster:direct', summary['by_provider'])
        self.assertEqual(summary['by_speed']['<2 Mbps']['sessions'], 1)
        self.assertEqual(summary['by_speed']['15+ Mbps']['sessions'], 1)

    def test_memory_retention_pruning(self):
        old_event = telemetry.sanitize_event({
            'session_id': 'old-session-1234',
            'event': 'play_start',
        })
        old_event['created_at'] = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=8)
        hosteddb._MEMORY['telemetry'] = [old_event]
        batch = [
            telemetry.sanitize_event({'session_id': f'sess-{i:06d}-abcd', 'event': 'play_start'})
            for i in range(telemetry.MAX_MEMORY_ROWS + 50)
        ]
        self.store.record_telemetry(batch)
        self.assertEqual(len(hosteddb._MEMORY['telemetry']), telemetry.MAX_MEMORY_ROWS)
        self.assertNotIn('old-session-1234', [r['session_id'] for r in hosteddb._MEMORY['telemetry']])

    def test_postgres_retention_queries_run(self):
        executed = []

        class FakeCursor:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def executemany(self, sql, params):
                executed.append(('many', sql, len(params)))

        class FakeConn:
            closed = False
            broken = False

            def cursor(self):
                return FakeCursor()

            def execute(self, sql, params=()):
                executed.append(('one', sql, params))
                return self

            def fetchall(self):
                return []

        ev = telemetry.sanitize_event({'session_id': 'pg-session-12345', 'event': 'play_start'})
        with mock.patch.object(hosteddb, '_pool', return_value=FakeConn()):
            count = self.store.record_telemetry([ev])
        self.assertEqual(count, 1)
        sqls = [sql for _kind, sql, _p in executed]
        self.assertTrue(any('insert into telemetry_events' in s for s in sqls))
        self.assertTrue(any("interval '7 days'" in s for s in sqls))
        self.assertTrue(any('offset %s' in s for s in sqls))


class ServerHookTests(unittest.TestCase):
    def setUp(self):
        hosteddb._MEMORY['telemetry'] = []
        self.store = hosteddb.Store()
        self.page = web.Web({}, TOKEN, stateless=True, proxy_secret=SECRET, store=self.store, public_host=True)
        self.addCleanup(self.page.close)

    def test_proxy_records_tls_fallback_and_no_raw_url(self):
        url = 'https://cdn.example/live/secret.m3u8?token=topsecret999'
        ticket = web.seal_proxy(url, {'Referer': 'https://ref.example/'}, SECRET, int(time.time()) + 60)
        err_403 = urllib.error.HTTPError(url, 403, 'Forbidden', {}, None)
        with mock.patch.object(web.relay, '_download', side_effect=err_403), \
             mock.patch.object(web.ppv, 'available', return_value=True), \
             mock.patch.object(web.ppv, 'fetch', return_value=b'tsbytes'):
            body, kind = self.page.proxy(ticket)
        self.assertEqual(body, b'tsbytes')
        self.assertEqual(kind, 'application/octet-stream')
        events = self.store.query_telemetry(hours=24, limit=10)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['event'], 'proxy_fallback')
        self.assertTrue(events[0]['data']['tls_fallback'])
        self.assertTrue(events[0]['data']['tls_fallback_ok'])
        self.assertEqual(events[0]['data']['http_status'], 403)
        self.assertNotIn('topsecret999', json.dumps(events))
        self.assertNotIn('cdn.example', json.dumps(events))

    def test_play_includes_sanitized_meta_and_records_server_error(self):
        feed = app.Feed('Monster', 'HD 1080p', url='https://cdn.example/live.m3u8?sig=abc', kind='direct')
        self.page.listings['g:nba:1'] = web.Listing([feed], live=True)
        with mock.patch.object(self.page.player, 'resolve_feed', side_effect=RuntimeError('boom https://cdn.example/?sig=abc')):
            with self.assertRaises(RuntimeError):
                self.page.play({'league': 'nba', 'game': '1', 'i': '0'})
        events = self.store.query_telemetry(hours=24, limit=10)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['event'], 'play_server_error')
        self.assertNotIn('https://', json.dumps(events))
        self.assertNotIn('sig=abc', json.dumps(events))


class ClientJsTelemetryPresenceTests(unittest.TestCase):
    def test_page_contains_telemetry_hooks_and_no_raw_ua_field(self):
        for token in (
            'api/telemetry', 'sendBeacon', 'navigator.connection', 'effectiveType',
            'tBrowserBucket', "HOSTED) { tReport", 'play_start', 'first_frame', 'stall', 'hls_error',
            'play_error', 'failover', 'network_change', 'session_summary', 'pagehide',
        ):
            self.assertIn(token, web.PAGE)
        self.assertNotIn('user_agent:', web.PAGE)


if __name__ == '__main__':
    unittest.main()
