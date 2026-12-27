"""Shared games, replays and the proxy secret for the hosted web page.

Postgres when DATABASE_URL is set (Grok Build). Otherwise one in-process store, so tests
and a local run share state across Web instances in the same process.
"""
from __future__ import annotations

import datetime as dt
import importlib
import json
import logging
import os
import pathlib
import secrets
import subprocess
import sys
import tempfile
import threading
import time

from . import app, replays, hosted_telemetry as telemetry

# Optional: the published host sets DATABASE_URL. Local tests and a missing
# install must still boot, so this module never raises OSError for that.
try:
    import psycopg as _PSYCOPG
except ImportError:
    _PSYCOPG = None

_LOCK = threading.Lock()
_MEMORY = {'games': {}, 'replays': {}, 'meta': {}, 'telemetry': []}
_POOL = None
_MIGRATED = False
_PSYCOPG_CHECKED = False
_LOG = logging.getLogger(__name__)

MIGRATIONS = pathlib.Path(__file__).resolve().parent.parent / 'migrations'
# Function hosts may omit the migrations folder; keep the same schema in-module.
_BUNDLED = (
    ('001_sports_state.sql',
     'create table if not exists sports_games (\n'
     '  league text not null,\n'
     '  game_id text not null,\n'
     '  payload jsonb not null,\n'
     '  updated_at timestamptz not null default now(),\n'
     '  primary key (league, game_id)\n'
     ');\n'
     'create table if not exists sports_replays (\n'
     '  replay_id text primary key,\n'
     '  payload jsonb not null,\n'
     '  updated_at timestamptz not null default now()\n'
     ');\n'
     'create table if not exists sports_meta (\n'
     '  name text primary key,\n'
     '  value text not null\n'
     ');\n'),
    ('002_telemetry_events.sql',
     'create table if not exists telemetry_events (\n'
     '  id bigserial primary key,\n'
     '  created_at timestamptz not null default now(),\n'
     '  session_id text not null,\n'
     '  event text not null,\n'
     '  source text not null default \'client\',\n'
     '  browser text not null default \'other\',\n'
     '  net_type text,\n'
     '  downlink_mbps double precision,\n'
     '  rtt_ms integer,\n'
     '  save_data boolean,\n'
     '  online boolean,\n'
     '  provider text,\n'
     '  kind text,\n'
     '  quality text,\n'
     '  source_hash text,\n'
     '  label text,\n'
     '  data jsonb not null default \'{}\'::jsonb\n'
     ');\n'
     'create index if not exists idx_telemetry_events_created_at on telemetry_events (created_at desc);\n'
     'create index if not exists idx_telemetry_events_session_id on telemetry_events (session_id);\n'
     'create index if not exists idx_telemetry_events_event on telemetry_events (event, created_at desc);\n'),
)


def _published():
    return bool(os.environ.get('CURSOR_APP_ID', '').strip())


def _building():
    return (os.environ.get('npm_lifecycle_event') == 'build'
            or os.environ.get('NEXT_PHASE') == 'phase-production-build')


def _database_url():
    return (os.environ.get('DATABASE_URL') or '').strip()


def reset():
    """Drop cached connections. Tests call this between cases."""
    global _POOL, _MIGRATED, _PSYCOPG_CHECKED
    _POOL = None
    _MIGRATED = False
    _PSYCOPG_CHECKED = False


def _ensure_psycopg():
    """The driver, installing a wheel into /tmp when DATABASE_URL is set and it is missing."""
    global _PSYCOPG, _PSYCOPG_CHECKED
    if _PSYCOPG is not None:
        return _PSYCOPG
    if _PSYCOPG_CHECKED or not _database_url():
        return None
    _PSYCOPG_CHECKED = True
    target = pathlib.Path(tempfile.gettempdir()) / 'sports-psycopg'
    try:
        subprocess.run(
            [sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check',
             '--quiet', '--target', str(target), 'psycopg[binary]>=3.1,<4'],
            check=True, timeout=90)
        if str(target) not in sys.path:
            sys.path.insert(0, str(target))
        _PSYCOPG = importlib.import_module('psycopg')
        return _PSYCOPG
    except Exception:
        _LOG.warning('psycopg is not installed; using in-process store')
        return None


def _close_pool():
    global _POOL
    conn, _POOL = _POOL, None
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


def _is_stale(conn):
    return bool(getattr(conn, 'closed', False) or getattr(conn, 'broken', False))


def _pool():
    global _POOL, _MIGRATED
    url = _database_url()
    if not url:
        if _published() and not _building():
            _LOG.warning('DATABASE_URL is not set; using in-process store')
        return None
    if _POOL is not None and _is_stale(_POOL):
        _close_pool()
    if _POOL is None:
        driver = _ensure_psycopg()
        if driver is None:
            return None
        try:
            _POOL = driver.Connection.connect(url, autocommit=True, connect_timeout=5)
        except TypeError:
            try:
                _POOL = driver.Connection.connect(url, autocommit=True)
            except Exception:
                _LOG.warning('could not connect to postgres; using in-process store')
                return None
        except Exception:
            _LOG.warning('could not connect to postgres; using in-process store')
            return None
    if not _MIGRATED:
        try:
            _apply(_POOL)
            _MIGRATED = True
        except Exception:
            _LOG.warning('could not apply sports migrations; using in-process store')
            _close_pool()
            return None
    return _POOL


def _run(op, fallback):
    """Run one DB operation under _LOCK, reconnecting once if an idle connection closed."""
    with _LOCK:
        conn = _pool()
        if conn is None:
            return fallback()
        try:
            return op(conn)
        except Exception:
            _close_pool()
            conn = _pool()
            if conn is not None:
                try:
                    return op(conn)
                except Exception:
                    _close_pool()
            _LOG.warning('postgres query failed after reconnect; using in-process store')
            return fallback()


def _migration_texts():
    if MIGRATIONS.is_dir():
        files = sorted(p for p in MIGRATIONS.glob('*.sql'))
        if files:
            return [(p.name, p.read_text()) for p in files]
    return list(_BUNDLED)


def _apply(conn):
    texts = _migration_texts()
    conn.execute(
        'create table if not exists schema_migrations '
        '(name text primary key, applied_at timestamptz not null default now())')
    done = {row[0] for row in conn.execute('select name from schema_migrations')}
    for name, sql in texts:
        if name in done:
            continue
        conn.execute(sql)
        conn.execute('insert into schema_migrations (name) values (%s)', (name,))


def encode_game(game):
    return {
        'id': game.id,
        'title': game.title,
        'start': game.start.isoformat(),
        'home': game.home,
        'away': game.away,
        'home_nickname': game.home_nickname,
        'away_nickname': game.away_nickname,
        'broadcasts': list(game.broadcasts),
        'league': game.league,
        'category': game.category,
        'home_aliases': list(game.home_aliases),
        'away_aliases': list(game.away_aliases),
        'state': game.state,
    }


def decode_game(data):
    start = dt.datetime.fromisoformat(data['start'])
    return app.Game(
        data['id'], data['title'], start, data['home'], data['away'],
        data['home_nickname'], data['away_nickname'], list(data.get('broadcasts') or []),
        data.get('league', 'nba'), data.get('category', 'basketball'),
        list(data.get('home_aliases') or []), list(data.get('away_aliases') or []),
        data.get('state', 'unknown'))


def encode_replay(game):
    identity = [item.isoformat() if isinstance(item, dt.date) else item for item in game.identity]
    return {
        'identity': identity,
        'league': game.league,
        'title': game.title,
        'date': game.date.isoformat() if game.date else None,
        'sources': [{'source': item.source, 'title': item.title, 'url': item.url} for item in game.sources],
    }


def decode_replay(data):
    day = dt.date.fromisoformat(data['date']) if data.get('date') else None
    sources = tuple(replays.Replay(item['source'], item['title'], item['url']) for item in data.get('sources') or [])
    identity = tuple(data.get('identity') or ())
    return replays.ReplayGame(identity, data['league'], data['title'], day, sources)


class Store:
    """Games and replays that survive a process restart when Postgres is configured."""

    def put_game(self, league, game):
        payload = encode_game(game)

        def write_db(conn):
            conn.execute(
                'insert into sports_games (league, game_id, payload) values (%s, %s, %s::jsonb) '
                'on conflict (league, game_id) do update set payload = excluded.payload, updated_at = now()',
                (league, game.id, json.dumps(payload)))

        def write_mem():
            _MEMORY['games'][f'{league}:{game.id}'] = payload

        _run(write_db, write_mem)

    def get_game(self, league, game_id):
        def read_db(conn):
            row = conn.execute(
                'select payload from sports_games where league = %s and game_id = %s',
                (league, game_id)).fetchone()
            return decode_game(row[0]) if row else None

        def read_mem():
            payload = _MEMORY['games'].get(f'{league}:{game_id}')
            return decode_game(payload) if payload else None

        return _run(read_db, read_mem)

    def put_replay(self, replay_id, game):
        payload = encode_replay(game)

        def write_db(conn):
            conn.execute(
                'insert into sports_replays (replay_id, payload) values (%s, %s::jsonb) '
                'on conflict (replay_id) do update set payload = excluded.payload, updated_at = now()',
                (replay_id, json.dumps(payload)))
            conn.execute(
                'delete from sports_replays where replay_id in ('
                'select replay_id from sports_replays order by updated_at desc offset 250)')

        def write_mem():
            _MEMORY['replays'][replay_id] = payload
            order = _MEMORY['meta'].setdefault('replay_order', [])
            if replay_id in order:
                order.remove(replay_id)
            order.append(replay_id)
            while len(order) > 250:
                old = order.pop(0)
                _MEMORY['replays'].pop(old, None)

        _run(write_db, write_mem)

    def get_replay(self, replay_id):
        def read_db(conn):
            row = conn.execute(
                'select payload from sports_replays where replay_id = %s', (replay_id,)).fetchone()
            return decode_replay(row[0]) if row else None

        def read_mem():
            payload = _MEMORY['replays'].get(replay_id)
            return decode_replay(payload) if payload else None

        return _run(read_db, read_mem)

    def get_checks(self, keys, max_age=600):
        """Load recent check verdicts keyed by hashed feed key (no URLs stored)."""
        wanted = set(keys)
        if not wanted:
            return {}
        cutoff = time.time() - max_age

        def decode(raw):
            try:
                data = json.loads(raw) if isinstance(raw, str) else {}
            except (ValueError, TypeError):
                return {}
            out = {}
            for k in wanted:
                item = data.get(k)
                if (isinstance(item, list) and len(item) == 4
                        and isinstance(item[0], str)
                        and isinstance(item[3], (int, float))
                        and item[3] >= cutoff):
                    out[k] = (item[0], item[1], item[2])
            return out

        def read_db(conn):
            row = conn.execute("select value from sports_meta where name = 'source_checks'").fetchone()
            return decode(row[0]) if row and row[0] else {}

        def read_mem():
            raw = _MEMORY['meta'].get('source_checks')
            return decode(raw) if raw else {}

        return _run(read_db, read_mem)

    def put_checks(self, entries, max_age=600, max_entries=500):
        """Merge hashed check verdicts into shared state; never store URLs or tokens."""
        if not entries:
            return
        now = time.time()
        cutoff = now - max_age

        def merge(raw):
            try:
                data = json.loads(raw) if isinstance(raw, str) else {}
            except (ValueError, TypeError):
                data = {}
            if not isinstance(data, dict):
                data = {}
            cleaned = {
                k: v for k, v in data.items()
                if isinstance(v, list) and len(v) == 4 and isinstance(v[3], (int, float)) and v[3] >= cutoff
            }
            for k, verdict in entries.items():
                status, height, speed = verdict
                cleaned[k] = [status, height, speed, round(now, 1)]
            if len(cleaned) > max_entries:
                ordered = sorted(cleaned.items(), key=lambda pair: pair[1][3], reverse=True)[:max_entries]
                cleaned = dict(ordered)
            return json.dumps(cleaned, separators=(',', ':'))

        def write_db(conn):
            row = conn.execute("select value from sports_meta where name = 'source_checks'").fetchone()
            encoded = merge(row[0] if row and row[0] else '')
            conn.execute(
                "insert into sports_meta (name, value) values ('source_checks', %s) "
                "on conflict (name) do update set value = excluded.value",
                (encoded,))

        def write_mem():
            _MEMORY['meta']['source_checks'] = merge(_MEMORY['meta'].get('source_checks', ''))

        _run(write_db, write_mem)

    def record_telemetry(self, events):
        """Insert sanitized telemetry rows and enforce retention pruning."""
        if not events:
            return 0
        rows = []
        now = dt.datetime.now(dt.timezone.utc)
        for item in events:
            if not isinstance(item, dict) or not item.get('session_id') or not item.get('event'):
                continue
            created = item.get('created_at')
            if isinstance(created, str):
                try:
                    created = dt.datetime.fromisoformat(created.replace('Z', '+00:00'))
                except ValueError:
                    created = now
            if not isinstance(created, dt.datetime):
                created = now
            if created.tzinfo is None:
                created = created.replace(tzinfo=dt.timezone.utc)
            rows.append({
                'created_at': created,
                'session_id': item['session_id'],
                'event': item['event'],
                'source': item.get('source') or 'client',
                'browser': item.get('browser') or 'other',
                'net_type': item.get('net_type'),
                'downlink_mbps': item.get('downlink_mbps'),
                'rtt_ms': item.get('rtt_ms'),
                'save_data': item.get('save_data'),
                'online': item.get('online'),
                'provider': item.get('provider'),
                'kind': item.get('kind'),
                'quality': item.get('quality'),
                'source_hash': item.get('source_hash'),
                'label': item.get('label'),
                'data': item.get('data') if isinstance(item.get('data'), dict) else {},
            })
        if not rows:
            return 0

        def write_db(conn):
            with conn.cursor() as cur:
                cur.executemany(
                    'insert into telemetry_events '
                    '(created_at, session_id, event, source, browser, net_type, downlink_mbps, '
                    'rtt_ms, save_data, online, provider, kind, quality, source_hash, label, data) '
                    'values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)',
                    [
                        (
                            r['created_at'], r['session_id'], r['event'], r['source'],
                            r['browser'], r['net_type'], r['downlink_mbps'], r['rtt_ms'],
                            r['save_data'], r['online'], r['provider'], r['kind'],
                            r['quality'], r['source_hash'], r['label'],
                            json.dumps(r['data'], separators=(',', ':')),
                        )
                        for r in rows
                    ])
            conn.execute(
                "delete from telemetry_events where created_at < now() - interval '7 days'")
            conn.execute(
                'delete from telemetry_events where id in ('
                'select id from telemetry_events order by created_at desc, id desc offset %s)',
                (telemetry.MAX_DB_ROWS,))
            return len(rows)

        def write_mem():
            buf = _MEMORY.setdefault('telemetry', [])
            cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=telemetry.RETENTION_DAYS)
            if buf:
                buf[:] = [r for r in buf if r.get('created_at', now) >= cutoff]
            buf.extend(rows)
            if len(buf) > telemetry.MAX_MEMORY_ROWS:
                del buf[:-telemetry.MAX_MEMORY_ROWS]
            return len(rows)

        return _run(write_db, write_mem)

    def _query_telemetry_rows(self, hours=24, event=None, session_id=None, limit=200, *, max_limit=1000):
        hours = max(1, min(168, int(hours)))
        limit = max(1, min(max_limit, int(limit)))
        cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)

        def read_db(conn):
            clauses = ['created_at >= %s']
            params = [cutoff]
            if event:
                clauses.append('event = %s')
                params.append(event)
            if session_id:
                clauses.append('session_id = %s')
                params.append(session_id)
            params.append(limit)
            sql = (
                'select created_at, session_id, event, source, browser, net_type, downlink_mbps, '
                'rtt_ms, save_data, online, provider, kind, quality, source_hash, label, data '
                'from telemetry_events where ' + ' and '.join(clauses)
                + ' order by created_at desc, id desc limit %s'
            )
            out = []
            for row in conn.execute(sql, tuple(params)).fetchall():
                created = row[0]
                out.append({
                    'created_at': created.isoformat() if isinstance(created, dt.datetime) else str(created),
                    'session_id': row[1],
                    'event': row[2],
                    'source': row[3],
                    'browser': row[4],
                    'net_type': row[5],
                    'downlink_mbps': row[6],
                    'rtt_ms': row[7],
                    'save_data': row[8],
                    'online': row[9],
                    'provider': row[10],
                    'kind': row[11],
                    'quality': row[12],
                    'source_hash': row[13],
                    'label': row[14],
                    'data': row[15] if isinstance(row[15], dict) else {},
                })
            return out

        def read_mem():
            buf = _MEMORY.get('telemetry') or []
            out = []
            for row in reversed(buf):
                created = row.get('created_at')
                if not isinstance(created, dt.datetime) or created < cutoff:
                    continue
                if event and row.get('event') != event:
                    continue
                if session_id and row.get('session_id') != session_id:
                    continue
                item = dict(row)
                item['created_at'] = created.isoformat()
                out.append(item)
                if len(out) >= limit:
                    break
            return out

        return _run(read_db, read_mem)

    def query_telemetry(self, hours=24, event=None, session_id=None, limit=200):
        """Return recent telemetry events filtered by time window, event name, or session."""
        return self._query_telemetry_rows(hours=hours, event=event, session_id=session_id, limit=limit)

    def telemetry_summary(self, hours=24):
        """Aggregate diagnostic metrics over recent telemetry events."""
        hours = max(1, min(168, int(hours)))
        rows = self._query_telemetry_rows(hours=hours, limit=telemetry.MAX_DB_ROWS, max_limit=telemetry.MAX_DB_ROWS)
        return telemetry.summarize_events(rows, hours=hours)


def record_telemetry(events):
    """Module-level helper writing telemetry events to the shared Store."""
    return Store().record_telemetry(events)


def query_telemetry(hours=24, event=None, session_id=None, limit=200):
    """Module-level helper querying telemetry events from the shared Store."""
    return Store().query_telemetry(hours=hours, event=event, session_id=session_id, limit=limit)


def telemetry_summary(hours=24):
    """Module-level helper summarizing recent telemetry events from the shared Store."""
    return Store().telemetry_summary(hours=hours)


def proxy_secret():
    """A stable sealing key. Generated once and kept in the database (or process memory)."""
    def read_or_create_db(conn):
        row = conn.execute("select value from sports_meta where name = 'proxy_secret'").fetchone()
        if row and row[0]:
            return row[0]
        value = secrets.token_urlsafe(32)
        conn.execute(
            "insert into sports_meta (name, value) values ('proxy_secret', %s) "
            "on conflict (name) do nothing",
            (value,))
        row = conn.execute("select value from sports_meta where name = 'proxy_secret'").fetchone()
        return row[0]

    def read_or_create_mem():
        value = _MEMORY['meta'].get('proxy_secret')
        if not value:
            value = secrets.token_urlsafe(32)
            _MEMORY['meta']['proxy_secret'] = value
        return value

    return _run(read_or_create_db, read_or_create_mem)
