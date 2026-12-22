"""Anonymous, strictly-allowlisted playback telemetry validation, scrubbing and aggregation.

No IP addresses, cookies, auth headers, raw User-Agent strings, or raw stream URLs/tokens
are ever accepted or stored.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import math
import os
import re
import time

MAX_BODY_BYTES = 16384
MAX_BATCH_EVENTS = 30
RETENTION_DAYS = 7
MAX_DB_ROWS = 20000
MAX_MEMORY_ROWS = 2000

ALLOWED_EVENTS = frozenset({
    'play_start',
    'first_frame',
    'stall',
    'hls_error',
    'play_error',
    'failover',
    'network_change',
    'session_summary',
    'proxy_error',
    'proxy_fallback',
    'play_server_error',
})

ALLOWED_SOURCES = frozenset({'client', 'server'})

ALLOWED_BROWSERS = frozenset({
    'ios-safari',
    'android-chrome',
    'desktop-chrome',
    'desktop-safari',
    'desktop-firefox',
    'other',
})

ALLOWED_NET_TYPES = frozenset({'slow-2g', '2g', '3g', '4g', 'unknown'})

ALLOWED_RECOVERY_STEPS = frozenset({'nudge', 'restart', 'failover', 'recovered'})

SESSION_ID_RE = re.compile(r'^[A-Za-z0-9_-]{8,64}$')
HEX_HASH_RE = re.compile(r'^[0-9a-f]{6,16}$')
URL_RE = re.compile(r'(?i)(?:https?|rtmp|rtsp|ws|wss)://\S+|www\.\S+')
TOKEN_PARAM_RE = re.compile(r'(?i)(?:token|sig|signature|auth|key|cookie|bearer|jwt|secret|password|session)\s*[=:]\s*\S+')
LONG_OPAQUE_RE = re.compile(r'[A-Za-z0-9+/=_-]{36,}')
IP_RE = re.compile(r'\b(?:\d{1,3}\.){3}\d{1,3}\b')

DATA_INT_SPECS = {
    'ttff_ms': (0, 600000),
    'bandwidth_kbps': (0, 500000),
    'bitrate_kbps': (0, 500000),
    'ms': (0, 600000),
    'duration_ms': (0, 600000),
    'http_status': (0, 599),
    'from_index': (0, 999),
    'to_index': (0, 999),
    'source_index': (0, 999),
    'stall_count': (0, 10000),
    'stall_ms': (0, 86400000),
    'avg_kbps': (0, 500000),
    'min_kbps': (0, 500000),
    'failover_count': (0, 1000),
    'elapsed_ms': (0, 120000),
    'frag_bytes': (0, 50000000),
}

DATA_FLOAT_SPECS = {
    'buffered_ahead_s': (0.0, 600.0),
    'current_time_s': (0.0, 86400.0),
    'watch_s': (0.0, 86400.0),
}

DATA_BOOL_KEYS = frozenset({
    'fatal',
    'tls_fallback',
    'tls_fallback_ok',
    'backup',
    'is_live',
})

DATA_STR_SPECS = {
    'error_type': 40,
    'error_details': 64,
    'from_provider': 32,
    'to_provider': 32,
    'from_kind': 16,
    'to_kind': 16,
    'reason': 80,
}

SPEED_BUCKETS = ('<2 Mbps', '2-5 Mbps', '5-15 Mbps', '15+ Mbps', 'unknown')


def source_hash(url):
    """Short SHA-256 prefix for identifying a stream without storing its URL or token."""
    if not url or not isinstance(url, str):
        return ''
    return hashlib.sha256(url.encode('utf-8', 'ignore')).hexdigest()[:12]


def scrub_text(value, max_len):
    """Remove URLs, IP addresses, token-like params, and long opaque strings."""
    if not isinstance(value, str):
        return None
    text = URL_RE.sub('[url]', value)
    text = TOKEN_PARAM_RE.sub('[redacted]', text)
    text = IP_RE.sub('[ip]', text)
    text = LONG_OPAQUE_RE.sub('[tok]', text)
    text = ' '.join(text.split())
    if not text:
        return None
    return text[:max_len]


def _clamp_int(value, lo, hi):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    return max(lo, min(hi, int(round(value))))


def _clamp_float(value, lo, hi, digits=2):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    return round(max(lo, min(hi, float(value))), digits)


def _clean_source_hash(value):
    if not isinstance(value, str):
        return None
    cleaned = value.strip().lower()
    if HEX_HASH_RE.fullmatch(cleaned):
        return cleaned
    return None


def _clean_enum(value, allowed, default=None):
    if not isinstance(value, str):
        return default
    cleaned = value.strip().lower()
    return cleaned if cleaned in allowed else default


def _clean_data(raw):
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key, (lo, hi) in DATA_INT_SPECS.items():
        if key in raw:
            val = _clamp_int(raw[key], lo, hi)
            if val is not None:
                out[key] = val
    for key, (lo, hi) in DATA_FLOAT_SPECS.items():
        if key in raw:
            val = _clamp_float(raw[key], lo, hi, digits=2)
            if val is not None:
                out[key] = val
    for key in DATA_BOOL_KEYS:
        if key in raw and isinstance(raw[key], bool):
            out[key] = raw[key]
    for key, max_len in DATA_STR_SPECS.items():
        if key in raw:
            val = scrub_text(raw[key], max_len)
            if val is not None:
                out[key] = val
    if 'recovery_step' in raw:
        step = _clean_enum(raw['recovery_step'], ALLOWED_RECOVERY_STEPS)
        if step is not None:
            out['recovery_step'] = step
    return out


def sanitize_event(raw, *, source='client', default_session=None):
    """Validate and sanitize one telemetry event dict, or return None if invalid."""
    if not isinstance(raw, dict):
        return None
    event = _clean_enum(raw.get('event'), ALLOWED_EVENTS)
    if event is None:
        return None
    if source not in ALLOWED_SOURCES:
        source = 'client'
    # Clients cannot spoof server-only event names.
    if source == 'client' and event in ('proxy_error', 'proxy_fallback', 'play_server_error'):
        return None
    session_id = raw.get('session_id') or default_session
    if not isinstance(session_id, str) or not SESSION_ID_RE.fullmatch(session_id.strip()):
        return None
    session_id = session_id.strip()

    browser = _clean_enum(raw.get('browser'), ALLOWED_BROWSERS, 'other')
    net_type = _clean_enum(raw.get('net_type'), ALLOWED_NET_TYPES)
    downlink = _clamp_float(raw.get('downlink_mbps'), 0.0, 1000.0, digits=2)
    rtt = _clamp_int(raw.get('rtt_ms'), 0, 60000)
    save_data = raw.get('save_data') if isinstance(raw.get('save_data'), bool) else None
    online = raw.get('online') if isinstance(raw.get('online'), bool) else None

    provider = scrub_text(raw.get('provider'), 32)
    kind = scrub_text(raw.get('kind'), 16)
    quality = scrub_text(raw.get('quality'), 16)
    s_hash = _clean_source_hash(raw.get('source_hash'))
    label = scrub_text(raw.get('label'), 64)
    data = _clean_data(raw.get('data'))

    created_at = dt.datetime.now(dt.timezone.utc)
    return {
        'created_at': created_at,
        'session_id': session_id,
        'event': event,
        'source': source,
        'browser': browser,
        'net_type': net_type,
        'downlink_mbps': downlink,
        'rtt_ms': rtt,
        'save_data': save_data,
        'online': online,
        'provider': provider,
        'kind': kind,
        'quality': quality,
        'source_hash': s_hash,
        'label': label,
        'data': data,
    }


def parse_batch(payload):
    """Parse a JSON POST payload into sanitized client events.

    Returns (events, error_message).
    """
    if not isinstance(payload, dict):
        return [], 'expected JSON object'
    raw_events = payload.get('events')
    if not isinstance(raw_events, list):
        return [], 'events must be a list'
    if len(raw_events) > MAX_BATCH_EVENTS:
        return [], f'too many events (max {MAX_BATCH_EVENTS})'
    default_session = payload.get('session_id')
    default_browser = payload.get('browser')
    default_net = payload.get('net') if isinstance(payload.get('net'), dict) else {}
    events = []
    for item in raw_events:
        if not isinstance(item, dict):
            continue
        merged = dict(item)
        if 'session_id' not in merged and isinstance(default_session, str):
            merged['session_id'] = default_session
        if 'browser' not in merged and isinstance(default_browser, str):
            merged['browser'] = default_browser
        for key in ('net_type', 'downlink_mbps', 'rtt_ms', 'save_data', 'online'):
            if key not in merged and key in default_net:
                merged[key] = default_net[key]
        cleaned = sanitize_event(merged, source='client', default_session=default_session)
        if cleaned is not None:
            events.append(cleaned)
    return events, None


def check_telemetry_token(headers):
    """Constant-time bearer auth check for GET /api/telemetry.

    Returns (ok, status_code):
    - (False, 404) when TELEMETRY_TOKEN is unset or empty (fail closed).
    - (False, 403) when Authorization header is missing, malformed, or wrong.
    - (True, 200) when valid.
    """
    expected = (os.environ.get('TELEMETRY_TOKEN') or '').strip()
    if not expected:
        return False, 404
    auth = (headers.get('Authorization') or '').strip()
    scheme, _, token = auth.partition(' ')
    if scheme.lower() != 'bearer' or not token.strip():
        return False, 403
    if not hmac.compare_digest(token.strip().encode('utf-8'), expected.encode('utf-8')):
        return False, 403
    return True, 200


def speed_bucket(downlink_mbps):
    if downlink_mbps is None or not isinstance(downlink_mbps, (int, float)) or not math.isfinite(downlink_mbps):
        return 'unknown'
    if downlink_mbps < 2.0:
        return '<2 Mbps'
    if downlink_mbps < 5.0:
        return '2-5 Mbps'
    if downlink_mbps < 15.0:
        return '5-15 Mbps'
    return '15+ Mbps'


def _percentile(values, pct):
    if not values:
        return None
    ordered = sorted(values)
    idx = (len(ordered) - 1) * pct
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return round(ordered[lo], 1)
    frac = idx - lo
    return round(ordered[lo] * (1.0 - frac) + ordered[hi] * frac, 1)


def summarize_events(rows, hours=24):
    """Aggregate normalized telemetry rows into diagnostic summary metrics."""
    sessions = set()
    stall_sessions = set()
    failover_sessions = set()
    ttff_values = []
    total_stalls = 0
    total_failovers = 0

    causes = {
        'client_offline': 0,
        'client_low_downlink': 0,
        'server_proxy_403': 0,
        'server_proxy_5xx': 0,
        'server_proxy_timeout': 0,
        'hls_stall': 0,
        'other_error': 0,
    }

    provider_acc = {}
    speed_acc = {bucket: {'events': 0, 'sessions': set(), 'stall_sessions': set(), 'stalls': 0, 'errors': 0, 'failovers': 0, 'ttff': []} for bucket in SPEED_BUCKETS}

    for row in rows:
        event = row.get('event') or ''
        sid = row.get('session_id') or ''
        source = row.get('source') or 'client'
        data = row.get('data') if isinstance(row.get('data'), dict) else {}
        downlink = row.get('downlink_mbps')
        online = row.get('online')
        provider = row.get('provider') or 'unknown'
        kind = row.get('kind') or 'unknown'
        pkey = f'{provider}:{kind}'
        bucket = speed_bucket(downlink)

        if source == 'client' and sid:
            sessions.add(sid)

        p = provider_acc.setdefault(pkey, {
            'events': 0, 'sessions': set(), 'stalls': 0, 'errors': 0,
            'failovers': 0, 'proxy_errors': 0, 'ttff': [],
        })
        p['events'] += 1
        if source == 'client' and sid:
            p['sessions'].add(sid)

        sb = speed_acc[bucket]
        sb['events'] += 1
        if source == 'client' and sid:
            sb['sessions'].add(sid)

        status = data.get('http_status')
        details = str(data.get('error_details') or '').upper()
        reason = str(data.get('reason') or '').lower()

        if event == 'first_frame':
            ttff = data.get('ttff_ms')
            if isinstance(ttff, (int, float)) and math.isfinite(ttff):
                ttff_values.append(float(ttff))
                p['ttff'].append(float(ttff))
                sb['ttff'].append(float(ttff))

        if event == 'stall':
            total_stalls += 1
            p['stalls'] += 1
            sb['stalls'] += 1
            causes['hls_stall'] += 1
            if sid:
                stall_sessions.add(sid)
                sb['stall_sessions'].add(sid)

        if event == 'failover':
            total_failovers += 1
            p['failovers'] += 1
            sb['failovers'] += 1
            if sid:
                failover_sessions.add(sid)

        if event == 'network_change' and online is False:
            causes['client_offline'] += 1

        if isinstance(downlink, (int, float)) and math.isfinite(downlink) and downlink < 2.0:
            if event in ('stall', 'hls_error', 'play_error', 'failover', 'network_change'):
                causes['client_low_downlink'] += 1

        if event in ('proxy_error', 'proxy_fallback', 'play_server_error'):
            p['proxy_errors'] += 1
            p['errors'] += 1
            if status in (401, 403):
                causes['server_proxy_403'] += 1
            elif isinstance(status, (int, float)) and status >= 500:
                causes['server_proxy_5xx'] += 1
            elif 'timeout' in reason or 'timed out' in reason:
                causes['server_proxy_timeout'] += 1
            else:
                causes['other_error'] += 1
        elif event in ('hls_error', 'play_error'):
            p['errors'] += 1
            sb['errors'] += 1
            if status in (401, 403):
                causes['server_proxy_403'] += 1
            elif isinstance(status, (int, float)) and status >= 500:
                causes['server_proxy_5xx'] += 1
            elif 'TIMEOUT' in details or 'timeout' in reason or 'timed out' in reason:
                causes['server_proxy_timeout'] += 1
            else:
                causes['other_error'] += 1

    total_sessions = len(sessions)
    by_provider = {}
    for pkey, acc in sorted(provider_acc.items(), key=lambda kv: (-kv[1]['events'], kv[0])):
        by_provider[pkey] = {
            'events': acc['events'],
            'sessions': len(acc['sessions']),
            'stalls': acc['stalls'],
            'errors': acc['errors'],
            'failovers': acc['failovers'],
            'proxy_errors': acc['proxy_errors'],
            'ttff_median_ms': _percentile(acc['ttff'], 0.5),
        }

    by_speed = {}
    for bucket in SPEED_BUCKETS:
        acc = speed_acc[bucket]
        sc = len(acc['sessions'])
        by_speed[bucket] = {
            'events': acc['events'],
            'sessions': sc,
            'stalls': acc['stalls'],
            'stall_rate': round(len(acc['stall_sessions']) / sc, 4) if sc else 0.0,
            'errors': acc['errors'],
            'failovers': acc['failovers'],
            'ttff_median_ms': _percentile(acc['ttff'], 0.5),
        }

    return {
        'hours': hours,
        'total_events': len(rows),
        'total_sessions': total_sessions,
        'ttff_ms': {
            'count': len(ttff_values),
            'median': _percentile(ttff_values, 0.5),
            'p95': _percentile(ttff_values, 0.95),
        },
        'stall_rate': round(len(stall_sessions) / total_sessions, 4) if total_sessions else 0.0,
        'sessions_with_stall': len(stall_sessions),
        'total_stalls': total_stalls,
        'failover_rate': round(len(failover_sessions) / total_sessions, 4) if total_sessions else 0.0,
        'sessions_with_failover': len(failover_sessions),
        'total_failovers': total_failovers,
        'error_causes': causes,
        'by_provider': by_provider,
        'by_speed': by_speed,
    }


class RateLimiter:
    """Bounded sliding-window limiter for server-side telemetry writes."""

    def __init__(self, max_events=10, window_seconds=10.0):
        self.max_events = max_events
        self.window_seconds = window_seconds
        self._timestamps = []

    def allow(self, now=None):
        ts = time.monotonic() if now is None else now
        cutoff = ts - self.window_seconds
        if self._timestamps:
            self._timestamps = [t for t in self._timestamps if t >= cutoff]
        if len(self._timestamps) >= self.max_events:
            return False
        self._timestamps.append(ts)
        return True
