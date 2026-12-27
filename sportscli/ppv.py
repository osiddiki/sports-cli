"""Pure-Python resolver and Chrome-TLS fetcher for PPV embed streams."""
from __future__ import annotations

import base64
import collections
import contextlib
import re
import struct
import types
import urllib.error
import urllib.parse
import urllib.request

try:
    from curl_cffi import requests as _cffi_requests
except ImportError:
    _cffi_requests = None

from . import providers, relay

USER_AGENT = (
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36'
)
_URL_RE = re.compile(rb'https://[a-z0-9.-]+/secure/[^\x00-\x1f\s"\']+?index\.m3u8')
_ROT94_SHIFT = 71
_SESSIONS = collections.deque()  # idle; append and pop are atomic
MAX_SESSIONS = 16


@contextlib.contextmanager
def _http_client():
    """Borrow a Chrome TLS session, or None without curl_cffi. Sessions are pooled across threads, since the web
    servers answer each request on a new one; reusing a connection saves its setup on every playlist and segment."""
    if _cffi_requests is None or not isinstance(_cffi_requests, types.ModuleType) or not hasattr(_cffi_requests, 'Session'):
        yield _cffi_requests  # absent, or a test's stand-in
        return
    try: session = _SESSIONS.pop()
    except IndexError: session = _cffi_requests.Session()
    try: yield session
    except urllib.error.HTTPError:
        _keep(session)
        raise
    except BaseException:
        session.close()  # its connection may be the problem
        raise
    else: _keep(session)


def _keep(session):
    if len(_SESSIONS) < MAX_SESSIONS: _SESSIONS.append(session)
    else: session.close()


def available() -> bool:
    """True when Chrome TLS impersonation is installed for PPV CDN requests."""
    return _cffi_requests is not None


def is_ppv_headers(headers: dict[str, str] | None) -> bool:
    if not headers:
        return False
    for key, value in headers.items():
        if key.lower() == 'referer' and '/embed/' in str(value):
            return True
    return False


def _rotl32(value: int, shift: int) -> int:
    value &= 0xFFFFFFFF
    return ((value << shift) | (value >> (32 - shift))) & 0xFFFFFFFF


def _quarter_round(state: list[int], a: int, b: int, c: int, d: int) -> None:
    state[a] = (state[a] + state[b]) & 0xFFFFFFFF
    state[d] = _rotl32(state[d] ^ state[a], 16)
    state[c] = (state[c] + state[d]) & 0xFFFFFFFF
    state[b] = _rotl32(state[b] ^ state[c], 12)
    state[a] = (state[a] + state[b]) & 0xFFFFFFFF
    state[d] = _rotl32(state[d] ^ state[a], 8)
    state[c] = (state[c] + state[d]) & 0xFFFFFFFF
    state[b] = _rotl32(state[b] ^ state[c], 7)


def _chacha20_block(key: bytes, counter: int, nonce: bytes) -> bytes:
    constants = (0x61707865, 0x3320646E, 0x79622D32, 0x6B206574)
    key_words = struct.unpack('<8I', key)
    nonce_words = struct.unpack('<3I', nonce)
    initial = [*constants, *key_words, counter & 0xFFFFFFFF, *nonce_words]
    working = list(initial)
    for _ in range(10):
        _quarter_round(working, 0, 4, 8, 12)
        _quarter_round(working, 1, 5, 9, 13)
        _quarter_round(working, 2, 6, 10, 14)
        _quarter_round(working, 3, 7, 11, 15)
        _quarter_round(working, 0, 5, 10, 15)
        _quarter_round(working, 1, 6, 11, 12)
        _quarter_round(working, 2, 7, 8, 13)
        _quarter_round(working, 3, 4, 9, 14)
    out = [(working[i] + initial[i]) & 0xFFFFFFFF for i in range(16)]
    return struct.pack('<16I', *out)


def chacha20_decrypt(key: bytes, nonce: bytes, data: bytes, counter: int = 1) -> bytes:
    """RFC 8439 ChaCha20 XOR stream cipher using only the standard library."""
    if len(key) != 32:
        raise ValueError('ChaCha20 key must be 32 bytes')
    if len(nonce) != 12:
        raise ValueError('ChaCha20 nonce must be 12 bytes')
    out = bytearray(len(data))
    block_count = (len(data) + 63) // 64
    for index in range(block_count):
        keystream = _chacha20_block(key, counter + index, nonce)
        start = index * 64
        end = min(start + 64, len(data))
        for offset in range(start, end):
            out[offset] = data[offset] ^ keystream[offset - start]
    return bytes(out)


def _encode_varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _read_varint(buf: bytes, offset: int) -> tuple[int, int]:
    value = 0
    shift = 0
    i = offset
    while i < len(buf):
        byte = buf[i]
        i += 1
        value |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return value, i
        shift += 7
    raise ValueError('truncated varint in PPV response')


def encode_fetch_body(path: str) -> bytes:
    raw = path.encode('utf-8')
    return b'\x0a' + _encode_varint(len(raw)) + raw


def decode_fetch_body(body: bytes) -> tuple[bytes, str | None]:
    cipher_field = b''
    slug = None
    i = 0
    while i < len(body):
        tag = body[i]
        i += 1
        field = tag >> 3
        wire = tag & 7
        if wire != 2:
            break
        length, i = _read_varint(body, i)
        if i + length > len(body):
            break
        value = body[i:i + length]
        i += length
        if field == 1 and not cipher_field:
            cipher_field = value
        elif field == 2 and value and not value.startswith(b'{'):
            slug = value.decode('utf-8', 'ignore')
    if not cipher_field:
        raise ValueError('PPV response missing encrypted stream payload')
    return cipher_field, slug


def decrypt_stream_url(island: str, body: bytes) -> str:
    """Decrypt a PPV /fetch response into its signed index.m3u8 URL."""
    key = island.strip().encode('ascii')
    if len(key) != 32:
        raise ValueError('invalid PPV island key length')
    cipher_field, slug = decode_fetch_body(body)
    b64 = bytes(((b - 33 + _ROT94_SHIFT) % 94) + 33 if 33 <= b <= 126 else b for b in cipher_field)
    raw = base64.b64decode(b64)
    if len(raw) <= 12:
        raise ValueError('PPV encrypted payload too short')
    plaintext = chacha20_decrypt(key, raw[:12], raw[12:], counter=1)
    matches = [m.decode('ascii', 'ignore') for m in _URL_RE.findall(plaintext)]
    if slug:
        for url in matches:
            if f'/{slug}/' in url:
                return url
    if matches:
        return matches[-1]
    raise ValueError('PPV decrypt did not produce an m3u8 URL')


def _embed_parts(embed_url: str) -> tuple[str, str]:
    parsed = urllib.parse.urlsplit(str(embed_url).strip())
    if parsed.scheme not in ('http', 'https') or not parsed.netloc:
        raise ValueError('invalid PPV embed URL')
    if '/embed/' not in parsed.path:
        raise ValueError('PPV embed URL missing /embed/ path')
    origin = f'{parsed.scheme}://{parsed.netloc}'
    path = parsed.path.split('/embed/', 1)[1].lstrip('/')
    if not path:
        raise ValueError('PPV embed URL path is empty')
    return origin, path


def resolve_embed(embed_url: str, timeout: int = 15) -> tuple[str, dict[str, str]]:
    """Resolve a PPV embed URL directly to (m3u8_url, upstream_headers)."""
    if not providers.public_url(embed_url, any_port=True, require_dns=True):
        raise ValueError('non-public PPV embed URL rejected')
    origin, path = _embed_parts(embed_url)
    referer = f'{origin}/embed/{path}'
    payload = encode_fetch_body(path)
    req_headers = {
        'Content-Type': 'application/octet-stream',
        'Origin': origin,
        'Referer': referer,
        'User-Agent': USER_AGENT,
    }
    with _http_client() as client:
        if client is not None:
            response = client.post(
                f'{origin}/fetch',
                data=payload,
                headers=req_headers,
                impersonate='chrome',
                allow_redirects=False,
                timeout=timeout,
            )
            try:
                if response.status_code >= 400:
                    raise urllib.error.HTTPError(
                        f'{origin}/fetch', response.status_code,
                        f'upstream returned HTTP {response.status_code}', None, None)
                island = response.headers.get('island', '')
                body = bytes(response.content)[:65536]
            finally:
                response.close()
        else:
            req = urllib.request.Request(
                f'{origin}/fetch',
                data=payload,
                headers=req_headers,
                method='POST',
            )
            with urllib.request.urlopen(req, timeout=timeout) as response:
                island = response.headers.get('island', '')
                body = response.read(65536)
    stream_url = decrypt_stream_url(island, body)
    if not providers.public_url(stream_url, any_port=True, require_dns=True):
        raise ValueError('non-public PPV stream URL rejected')
    headers = {
        'Referer': referer,
        'Origin': origin,
        'User-Agent': USER_AGENT,
        'Accept': '*/*',
    }
    return stream_url, headers


def fetch(url: str, headers: dict[str, str] | None = None, timeout: int = 20, limit: int = relay.MAX_SEGMENT) -> bytes:
    """Fetch a PPV playlist or segment with Chrome TLS impersonation and SSRF checks."""
    with _http_client() as client:
        if client is None:
            return relay._download(url, headers=headers, timeout=timeout, limit=limit)
        return _fetch(client, url, headers, timeout, limit)


def _fetch(client, url, headers, timeout, limit):
    current = url
    req_headers = dict(headers or {})
    for _ in range(6):
        if not providers.public_url(current, any_port=True, require_dns=True):
            raise ValueError('non-public proxy target rejected')
        response = client.get(
            current,
            headers=req_headers,
            impersonate='chrome',
            allow_redirects=False,
            timeout=timeout,
            stream=True,
        )
        try:
            status = response.status_code
            if status in (301, 302, 303, 307, 308):
                location = response.headers.get('location')
                if not location:
                    raise ValueError(f'upstream redirect missing location (HTTP {status})')
                current = urllib.parse.urljoin(current, location)
                continue
            if status >= 400:
                raise urllib.error.HTTPError(
                    current, status, f'upstream returned HTTP {status}', None, None)
            chunks = bytearray()
            for chunk in response.iter_content(chunk_size=65536):
                chunks.extend(chunk)
                if len(chunks) > limit:
                    raise ValueError('response too large')
            return bytes(chunks)
        finally:
            response.close()
    raise ValueError('too many redirects')


def unwrap_segment(data: bytes) -> bytes:
    """Strip standard or truncated PNG wrappers prepended to PPV MPEG-TS segments."""
    try:
        return relay.unwrap_segment(data)
    except ValueError:
        pass
    if data[:8] == b'\x89PNG\r\n\x1a\n':
        limit = min(len(data) - 376, 4096)
        for offset in range(8, max(8, limit)):
            if data[offset] == 0x47 and data[offset + 188] == 0x47 and data[offset + 376] == 0x47:
                return data[offset:]
    raise ValueError('not a wrapped MPEG-TS segment')
