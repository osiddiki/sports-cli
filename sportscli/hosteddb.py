"""Shared games, replays and the proxy secret for the hosted web page.

Postgres when DATABASE_URL is set (Grok Build). Otherwise one in-process store, so tests
and a local run share state across Web instances in the same process.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import secrets
import threading

from . import app, replays

_LOCK = threading.Lock()
_MEMORY = {'games': {}, 'replays': {}, 'meta': {}}
_POOL = None
_MIGRATED = False

MIGRATIONS = pathlib.Path(__file__).resolve().parent.parent / 'migrations'


def _published():
    return bool(os.environ.get('CURSOR_APP_ID', '').strip())


def _building():
    return (os.environ.get('npm_lifecycle_event') == 'build'
            or os.environ.get('NEXT_PHASE') == 'phase-production-build')


def _database_url():
    return (os.environ.get('DATABASE_URL') or '').strip()


def _pool():
    global _POOL, _MIGRATED
    url = _database_url()
    if not url:
        if _published() and not _building():
            raise OSError('DATABASE_URL is not set: declare the database in cursor-app.json and publish again')
        return None
    if _POOL is None:
        try:
            import psycopg
        except ImportError as exc:
            raise OSError('psycopg is required when DATABASE_URL is set') from exc
        _POOL = psycopg.Connection.connect(url, autocommit=True)
    if not _MIGRATED:
        _apply(_POOL)
        _MIGRATED = True
    return _POOL


def _apply(conn):
    files = sorted(p for p in MIGRATIONS.glob('*.sql')) if MIGRATIONS.is_dir() else []
    conn.execute(
        'create table if not exists schema_migrations '
        '(name text primary key, applied_at timestamptz not null default now())')
    done = {row[0] for row in conn.execute('select name from schema_migrations')}
    for path in files:
        if path.name in done:
            continue
        conn.execute(path.read_text())
        conn.execute('insert into schema_migrations (name) values (%s)', (path.name,))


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
        conn = _pool()
        if conn is None:
            with _LOCK:
                _MEMORY['games'][f'{league}:{game.id}'] = payload
            return
        conn.execute(
            'insert into sports_games (league, game_id, payload) values (%s, %s, %s::jsonb) '
            'on conflict (league, game_id) do update set payload = excluded.payload, updated_at = now()',
            (league, game.id, json.dumps(payload)))

    def get_game(self, league, game_id):
        conn = _pool()
        if conn is None:
            with _LOCK:
                payload = _MEMORY['games'].get(f'{league}:{game_id}')
            return decode_game(payload) if payload else None
        row = conn.execute(
            'select payload from sports_games where league = %s and game_id = %s',
            (league, game_id)).fetchone()
        return decode_game(row[0]) if row else None

    def put_replay(self, replay_id, game):
        payload = encode_replay(game)
        conn = _pool()
        if conn is None:
            with _LOCK:
                _MEMORY['replays'][replay_id] = payload
                order = _MEMORY['meta'].setdefault('replay_order', [])
                if replay_id in order:
                    order.remove(replay_id)
                order.append(replay_id)
                while len(order) > 250:
                    old = order.pop(0)
                    _MEMORY['replays'].pop(old, None)
            return
        conn.execute(
            'insert into sports_replays (replay_id, payload) values (%s, %s::jsonb) '
            'on conflict (replay_id) do update set payload = excluded.payload, updated_at = now()',
            (replay_id, json.dumps(payload)))
        conn.execute(
            'delete from sports_replays where replay_id in ('
            'select replay_id from sports_replays order by updated_at desc offset 250)')

    def get_replay(self, replay_id):
        conn = _pool()
        if conn is None:
            with _LOCK:
                payload = _MEMORY['replays'].get(replay_id)
            return decode_replay(payload) if payload else None
        row = conn.execute(
            'select payload from sports_replays where replay_id = %s', (replay_id,)).fetchone()
        return decode_replay(row[0]) if row else None


def proxy_secret():
    """A stable sealing key. Generated once and kept in the database (or process memory)."""
    conn = _pool()
    if conn is None:
        with _LOCK:
            value = _MEMORY['meta'].get('proxy_secret')
            if not value:
                value = secrets.token_urlsafe(32)
                _MEMORY['meta']['proxy_secret'] = value
            return value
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
