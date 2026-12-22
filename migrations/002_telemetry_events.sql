create table if not exists telemetry_events (
  id bigserial primary key,
  created_at timestamptz not null default now(),
  session_id text not null,
  event text not null,
  source text not null default 'client',
  browser text not null default 'other',
  net_type text,
  downlink_mbps double precision,
  rtt_ms integer,
  save_data boolean,
  online boolean,
  provider text,
  kind text,
  quality text,
  source_hash text,
  label text,
  data jsonb not null default '{}'::jsonb
);

create index if not exists idx_telemetry_events_created_at on telemetry_events (created_at desc);
create index if not exists idx_telemetry_events_session_id on telemetry_events (session_id);
create index if not exists idx_telemetry_events_event on telemetry_events (event, created_at desc);
