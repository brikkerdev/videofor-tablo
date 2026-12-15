create table if not exists events (
    id          bigserial primary key,
    event_type  text        not null,
    event_time  timestamptz not null,
    source      text        not null,
    object_type text,
    checkpoint  text,
    value       integer     not null,
    payload     jsonb       not null,
    received_at timestamptz not null default now()
);

create table if not exists indicators (
    key          text primary key,
    display_name text    not null,
    kind         text    not null check (kind in ('daily', 'gauge')),
    sort_order   integer not null default 0,
    enabled      boolean not null default true
);

-- A camera can run several scenarios and each scenario may run several analytics.
create table if not exists videofor_sources (
    id bigserial primary key,
    camera_id uuid not null,
    configuration_id uuid,
    configuration_name text,
    event_type text,
    indicator_key text references indicators(key) on delete set null,
    op text not null default 'inc' check (op in ('inc', 'dec', 'set')),
    unique nulls not distinct (camera_id, configuration_id, event_type)
);

-- Snapshot the binding at receipt so a later edit cannot redirect queued events.
create table if not exists videofor_inbox (
    id bigserial primary key,
    event_id uuid unique,
    source_id bigint not null references videofor_sources(id),
    payload jsonb not null,
    received_at timestamptz not null default now(),
    event_time timestamptz,
    object_count integer,
    indicator_key text,
    op text,
    status text not null check (status in (
        'pending', 'unmapped', 'applied', 'incomplete', 'missing_count',
        'disabled', 'stale', 'error'
    ))
);
create index if not exists vf_pending on videofor_inbox(id) where status = 'pending';
create index if not exists vf_recent on videofor_inbox(source_id, id desc);

create table if not exists counter_values (
    day           date not null,
    indicator_key text not null references indicators(key),
    value         integer not null default 0,
    updated_at    timestamptz not null default now(),
    primary key (day, indicator_key)
);

create table if not exists push_state (
    id        smallint primary key default 1 check (id = 1),
    pushed_at timestamptz
);

create table if not exists config (
    key        text primary key,
    value      text not null,
    updated_at timestamptz not null default now()
);

-- Seed once. Later restarts must not restore rules removed by an operator or import.
do $$
begin
    if not exists (select 1 from config where key='indicators_seeded') then
        insert into indicators (key, display_name, kind, sort_order) values
            ('violations_day',       'Нарушения за день',     'daily', 10),
            ('transport_day',        'Транспорт за день',      'daily', 15),
            ('students_on_track',    'Ученики на треке',      'gauge', 20),
            ('instructors_on_track', 'Инструкторы на треке',  'gauge', 30)
        on conflict (key) do nothing;

        insert into config (key,value) values ('indicators_seeded','1');
    end if;
end $$;

insert into push_state (id, pushed_at) values (1, null)
on conflict (id) do nothing;

-- Ordered alternatives. Preserve a v2.4 installation's single binding on upgrade.
create table if not exists videofor_rules (
    source_id bigint not null references videofor_sources(id) on delete cascade,
    position integer not null,
    indicator_key text not null references indicators(key) on delete cascade,
    op text not null check (op in ('inc','dec','set')),
    name text not null,
    conditions jsonb not null,
    value_path text,
    amount integer not null,
    primary key (source_id,position)
);

alter table videofor_rules add column if not exists enabled boolean not null default true;

insert into videofor_rules (source_id, position, indicator_key, op, name, conditions, value_path, amount)
select id, 1, indicator_key, op, '', '[]'::jsonb,
       case when op='set' then 'object_count' end, 1
from videofor_sources where indicator_key is not null
on conflict do nothing;
update videofor_sources set indicator_key=null where indicator_key is not null;

-- Keep previous calculations as history only. Even unfinished and unbound
-- records from the old isolated sessions must never affect a counter.
alter table videofor_inbox
    add column if not exists submitted_by_operator boolean not null default false,
    add column if not exists matched_rule jsonb,
    add column if not exists amount integer,
    add column if not exists before_value integer,
    add column if not exists after_value integer,
    add column if not exists reason text,
    add column if not exists processed_at timestamptz;

do $$
begin
    if not exists (select 1 from pg_constraint where conrelid='videofor_inbox'::regclass
                   and conname='vf_status_v2') then
        alter table videofor_inbox
            drop constraint if exists videofor_inbox_status_check,
            drop constraint if exists videofor_inbox_event_id_key,
            drop constraint if exists vf_status,
            alter column source_id drop not null,
            alter column event_id type text using event_id::text;
        if exists (select 1 from pg_attribute where attrelid='videofor_inbox'::regclass
                   and attname='test_run' and not attisdropped) then
            drop index if exists vf_identity;
            drop index if exists vf_counted;
            update videofor_inbox set
                reason=concat_ws(' · ', 'Архив пробных событий', status, reason), status='archived'
                where test_run is not null;
            alter table videofor_inbox drop column test_run;
            update config set value=(value::jsonb - 'test_run')::text
                where key='videofor_settings';
        end if;
        alter table videofor_inbox add constraint vf_status_v2 check (status in (
            'pending','unmapped','applied','incomplete','missing_count','disabled','stale',
            'error','archived','duplicate','filtered','invalid'
        ));
        update videofor_inbox set amount=case when op='set' then object_count else 1 end
            where status='pending' and amount is null;
    end if;
end $$;

create unique index if not exists vf_identity on videofor_inbox(event_id)
    where event_id is not null and status not in ('duplicate','archived');
create index if not exists vf_counted on videofor_inbox(indicator_key, event_time desc)
    where status='applied';

-- The Videofor inbox already has its own immutable snapshots. Keep the other
-- changes separate so they can never enter its worker or deduplication.
create table if not exists counter_activity (
    id bigserial primary key,
    received_at timestamptz not null default now(),
    origin text not null check (origin in ('api','manual')),
    event_id bigint references events(id) on delete set null,
    indicator_key text,
    op text,
    amount bigint,
    before_value integer,
    after_value integer,
    unmatched jsonb
);
create index if not exists activity_latest on counter_activity(received_at desc, id desc);
create index if not exists activity_indicator on counter_activity(indicator_key, received_at desc);
create index if not exists vf_received on videofor_inbox(received_at desc, id desc);
create index if not exists vf_history on videofor_inbox(indicator_key, received_at desc);

-- Retire the old input without deleting operator data or keeping foreign keys
-- from archived rules to the live indicator list. Older builds logged only events.
do $$
begin
    if to_regclass('event_rules') is not null then
        alter table event_rules drop constraint if exists event_rules_indicator_key_fkey;
        alter table event_rules rename to archived_event_rules;
        insert into counter_activity (origin, received_at, event_id, amount)
        select 'api', e.received_at, e.id, e.value from events e
        where not (e.payload ? 'videofor_inbox_id')
          and not exists (select 1 from counter_activity a where a.event_id=e.id);
    end if;
    alter table if exists observed_events rename to archived_observed_events;
    alter table if exists unmatched_events rename to archived_unmatched_events;
end $$;
