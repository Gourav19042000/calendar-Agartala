-- Utsav Agartala Calendar — Supabase Postgres Schema
-- Follows Supabase RLS & Postgres best practices:
--   * Explicit RLS on every table in `public`
--   * `TO anon` / `TO authenticated` clauses (never deprecated `auth.role()`)
--   * Public read ONLY on human-approved city events & verified public holidays
--   * Review queue, rejected audit logs, and watchdog runs stay private (`service_role` / admin only)
--   * Partial indexes tuned for public calendar reads

create table if not exists public.holidays (
  id bigint generated always as identity primary key,
  start_date date not null,
  end_date date not null,
  name text not null,
  tags text[] not null,
  icon text not null default '📅',
  tentative boolean not null default false,
  source_note text not null default '',
  created_at timestamptz not null default now(),
  constraint holidays_date_order check (end_date >= start_date),
  constraint holidays_unique_entry unique (start_date, end_date, name)
);

alter table public.holidays enable row level security;
alter table public.holidays force row level security;

create policy holidays_public_select on public.holidays
  for select
  to anon, authenticated
  using (true);

create index if not exists idx_holidays_dates on public.holidays (start_date, end_date);


create table if not exists public.events (
  id text primary key,
  title text not null,
  event_date date,
  end_date date,
  event_time text,
  venue text not null default '',
  locality text not null default 'Agartala',
  scope text not null default 'agartala' check (scope in ('agartala', 'tripura-state')),
  category text not null default 'community' check (category in ('festival', 'concert', 'cultural', 'fair', 'sports', 'youth', 'community')),
  status text not null check (status in ('confirmed', 'expected')),
  confidence text not null default 'medium' check (confidence in ('high', 'medium', 'pattern')),
  approved boolean not null default false,
  source_url text not null,
  source_domain text not null default '',
  sources jsonb not null default '[]'::jsonb,
  source_count integer not null default 1,
  basis text not null default '',
  poster_image text not null default '',
  notes text not null default '',
  year integer not null,
  verified_by text not null default '',
  approved_at timestamptz,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  constraint events_date_order check (end_date is null or event_date is null or end_date >= event_date)
);

alter table public.events enable row level security;
alter table public.events force row level security;

create policy events_public_approved_select on public.events
  for select
  to anon, authenticated
  using (approved = true and status in ('confirmed', 'expected'));

-- Partial index so public calendar queries only scan approved published rows
create index if not exists idx_events_published_year_date
  on public.events (year, event_date)
  where approved = true and status in ('confirmed', 'expected');


create table if not exists public.review_queue (
  id text primary key,
  title text not null,
  event_date date,
  end_date date,
  event_time text,
  venue text not null default '',
  source_url text not null,
  source_domain text not null default '',
  origin text not null default '',
  score integer not null default 0,
  queue_status text not null check (queue_status in ('pending_human_approval', 'needs_verification', 'approved', 'rejected')),
  reasons jsonb not null default '[]'::jsonb,
  payload jsonb not null default '{}'::jsonb,
  reviewed_at timestamptz,
  created_at timestamptz not null default now()
);

alter table public.review_queue enable row level security;
alter table public.review_queue force row level security;
-- No anon/authenticated policies on review_queue; accessed only via service_role in Job 5/6.

create index if not exists idx_review_queue_pending
  on public.review_queue (created_at desc)
  where queue_status in ('pending_human_approval', 'needs_verification');


create table if not exists public.event_reports (
  id bigint generated always as identity primary key,
  event_id text not null references public.events (id) on delete cascade,
  reason text not null check (char_length(trim(reason)) between 3 and 500),
  suggested_correction text not null default '' check (char_length(suggested_correction) <= 500),
  reporter_note text not null default '' check (char_length(reporter_note) <= 500),
  status text not null default 'open' check (status in ('open', 'resolved', 'dismissed')),
  created_at timestamptz not null default now()
);

alter table public.event_reports enable row level security;
alter table public.event_reports force row level security;

-- Public users may submit a correction report for an approved published event
create policy event_reports_public_insert on public.event_reports
  for insert
  to anon, authenticated
  with check (
    status = 'open'
    and exists (
      select 1 from public.events e
      where e.id = event_id and e.approved = true
    )
  );

create index if not exists idx_event_reports_open
  on public.event_reports (created_at desc)
  where status = 'open';


create table if not exists public.collector_runs (
  id bigint generated always as identity primary key,
  job_name text not null,
  status text not null check (status in ('ok', 'warning', 'failed')),
  summary jsonb not null default '{}'::jsonb,
  ran_at timestamptz not null default now()
);

alter table public.collector_runs enable row level security;
alter table public.collector_runs force row level security;
-- Accessed only via service_role in Job 7 watchdog.
