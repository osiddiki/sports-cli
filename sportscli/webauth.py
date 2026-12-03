"""Password login for the phone page: a scrypt hash, server-side sessions and a lockout.

Only a hash of the password is stored, in a 0600 file next to the app's settings. Sessions are random
ids; only their SHA-256 is kept on disk, so a copy of the state file cannot be replayed as a cookie.
"""
from __future__ import annotations
import base64
import getpass
import hashlib
import hmac
import ipaddress
import json
import os
import pathlib
import secrets
import sys
import tempfile
import threading
import time

SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 15, 8, 1
MIN_LENGTH = 8
MAX_LENGTH = 256
SESSION_SECONDS = 90 * 24 * 3600
REFRESH_AFTER = 3600           # slide the expiry at most once an hour
MAX_SESSIONS = 20
CLIENT_FREE_FAILURES = 5       # a client may fail this often before its first lockout
LOCK_STEPS = (60, 300, 900, 3600)
GLOBAL_LIMIT, GLOBAL_WINDOW, GLOBAL_LOCK = 20, 3600, 900
MAX_TRACKED_CLIENTS = 1000
SESSION_COOKIE = '__Host-sports_session'
CSRF_COOKIE = '__Host-sports_csrf'
PASSWORD_FILE = 'web-password.json'
STATE_FILE = 'web-sessions.json'


def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P,
                            maxmem=2 ** 27, dklen=32)
    return 'scrypt$%d$%d$%d$%s$%s' % (SCRYPT_N, SCRYPT_R, SCRYPT_P,
                                      base64.b64encode(salt).decode(), base64.b64encode(digest).decode())


def verify_password(password, stored):
    try:
        kind, n, r, p, salt, digest = stored.split('$')
        if kind != 'scrypt': return False
        n, r, p = int(n), int(r), int(p)
        if n > 2 ** 20 or r > 32 or p > 8: return False
        want = base64.b64decode(digest)
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=n, r=r, p=p,
                             maxmem=2 ** 28, dklen=len(want))
    except (ValueError, TypeError): return False
    return hmac.compare_digest(got, want)


def _write_private(path, text):
    """Write text to path atomically with owner-only permissions."""
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix='.tmp-')
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, 'w') as handle: handle.write(text)
        os.replace(temporary, path)
    except BaseException:
        try: os.unlink(temporary)
        except OSError: pass
        raise


def set_password(directory, password):
    """Store the hash of a new password and sign every session out."""
    if not isinstance(password, str) or not MIN_LENGTH <= len(password) <= MAX_LENGTH:
        raise ValueError(f'The password must be {MIN_LENGTH} to {MAX_LENGTH} characters.')
    directory = pathlib.Path(directory)
    _write_private(directory / PASSWORD_FILE, json.dumps({'hash': hash_password(password)}))
    try: (directory / STATE_FILE).unlink()
    except FileNotFoundError: pass


def cli_set_password(directory):
    """`sports --web-set-password`: read the password from a hidden prompt or, when piped, one line of stdin."""
    if sys.stdin.isatty():
        password = getpass.getpass('New phone page password: ')
        if getpass.getpass('Repeat it: ') != password:
            print('The two entries differ. Nothing was changed.'); return 2
    else:
        password = sys.stdin.readline().rstrip('\r\n')
    try: set_password(directory, password)
    except ValueError as exc:
        print(f'{exc} Nothing was changed.'); return 2
    print('Password saved (only its hash is stored). Every signed-in phone must sign in again.')
    return 0


def is_loopback(host):
    try: return ipaddress.ip_address(host).is_loopback
    except ValueError: return host == 'localhost'


class Auth:
    def __init__(self, directory, clock=time.time):
        self.directory, self.clock = pathlib.Path(directory), clock
        self.lock = threading.Lock()
        self.sessions = {}                 # sha256(session id) -> [expires, refreshed]
        self.failures = {}                 # client -> [count, locked_until, last_failure]
        self.recent = []                   # timestamps of recent failures from anyone
        self.locked_until = 0.0
        self._load()

    @property
    def enabled(self):
        return (self.directory / PASSWORD_FILE).exists()

    def _stored_hash(self):
        try: return json.loads((self.directory / PASSWORD_FILE).read_text()).get('hash', '')
        except (OSError, ValueError): return ''

    def _load(self):
        try: data = json.loads((self.directory / STATE_FILE).read_text())
        except (OSError, ValueError): return
        now = self.clock()
        self.sessions = {k: v for k, v in data.get('sessions', {}).items()
                         if isinstance(v, list) and len(v) == 2 and v[0] > now}
        self.failures = {k: v for k, v in data.get('failures', {}).items() if isinstance(v, list) and len(v) == 3}
        self.recent = [t for t in data.get('recent', []) if isinstance(t, (int, float))]
        self.locked_until = float(data.get('locked_until', 0))

    def _save(self):
        _write_private(self.directory / STATE_FILE, json.dumps(
            {'sessions': self.sessions, 'failures': self.failures, 'recent': self.recent,
             'locked_until': self.locked_until}))

    def attempt(self, client, password):
        """Return ('ok'|'bad'|'locked', seconds to wait)."""
        now = self.clock()
        with self.lock:
            if self.locked_until > now: return 'locked', int(self.locked_until - now) + 1
            record = self.failures.get(client)
            if record and record[1] > now: return 'locked', int(record[1] - now) + 1
        good = isinstance(password, str) and len(password) <= MAX_LENGTH and verify_password(password, self._stored_hash())
        with self.lock:
            if good:
                self.failures.pop(client, None); self._save()
                return 'ok', 0
            now = self.clock()
            record = self.failures.get(client)
            if not record or now - record[2] > 24 * 3600: record = [0, 0.0, now]
            record[0] += 1; record[2] = now
            if record[0] >= CLIENT_FREE_FAILURES:
                record[1] = now + LOCK_STEPS[min(record[0] - CLIENT_FREE_FAILURES, len(LOCK_STEPS) - 1)]
            self.failures[client] = record
            if len(self.failures) > MAX_TRACKED_CLIENTS:
                for stale in sorted(self.failures, key=lambda k: self.failures[k][2])[:len(self.failures) - MAX_TRACKED_CLIENTS]:
                    del self.failures[stale]
            self.recent = [t for t in self.recent if now - t < GLOBAL_WINDOW] + [now]
            if len(self.recent) >= GLOBAL_LIMIT:
                self.locked_until = now + GLOBAL_LOCK; self.recent = []
            self._save()
            return 'bad', 0

    @staticmethod
    def _key(session_id):
        return hashlib.sha256(session_id.encode()).hexdigest()

    def new_session(self):
        session_id = secrets.token_urlsafe(32)
        now = self.clock()
        with self.lock:
            self.sessions = {k: v for k, v in self.sessions.items() if v[0] > now}
            while len(self.sessions) >= MAX_SESSIONS:
                del self.sessions[min(self.sessions, key=lambda k: self.sessions[k][1])]
            self.sessions[self._key(session_id)] = [now + SESSION_SECONDS, now]
            self._save()
        return session_id

    def check_session(self, session_id):
        """Return (valid, renewed). A valid session's expiry slides forward at most once an hour."""
        if not session_id or len(session_id) > 128: return False, False
        now = self.clock(); key = self._key(session_id)
        with self.lock:
            record = self.sessions.get(key)
            if not record or record[0] <= now:
                if record: del self.sessions[key]; self._save()
                return False, False
            if now - record[1] >= REFRESH_AFTER:
                record[0], record[1] = now + SESSION_SECONDS, now
                self._save()
                return True, True
            return True, False

    def end_session(self, session_id):
        with self.lock:
            if self.sessions.pop(self._key(session_id), None) is not None: self._save()

    @staticmethod
    def csrf_for(session_id):
        return hashlib.sha256(b'sports-csrf\0' + session_id.encode()).hexdigest()[:32]
