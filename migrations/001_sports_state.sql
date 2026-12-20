create table if not exists sports_games (
  league text not null,
  game_id text not null,
  payload jsonb not null,
  updated_at timestamptz not null default now(),
  primary key (league, game_id)
);

create table if not exists sports_replays (
  replay_id text primary key,
  payload jsonb not null,
  updated_at timestamptz not null default now()
);

create table if not exists sports_meta (
  name text primary key,
  value text not null
);
