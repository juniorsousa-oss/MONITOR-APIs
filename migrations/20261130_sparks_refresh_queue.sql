create table public.setta_sparks_refresh_requests (
    id uuid primary key default gen_random_uuid(),
    source_key text not null check (source_key in ('mes_pre_notas','relatorio_geral','pmp')),
    requested_at timestamptz not null default now(),
    status text not null default 'queued' check (status in ('queued','running','done','failed','expired')),
    started_at timestamptz,
    finished_at timestamptz,
    outcome text check (outcome is null or outcome in ('updated','unchanged','needs_login','source_error','unverified','expired'))
);
alter table public.setta_sparks_refresh_requests enable row level security;
revoke all on public.setta_sparks_refresh_requests from public, anon, authenticated;
grant select, insert, update on public.setta_sparks_refresh_requests to service_role;
create unique index setta_sparks_one_active_refresh_source
    on public.setta_sparks_refresh_requests (source_key) where status in ('queued','running');
create index setta_sparks_refresh_pickup
    on public.setta_sparks_refresh_requests (requested_at, id) where status='queued';

create table public.setta_sparks_pin_attempts (
    scope text primary key check (scope='refresh'),
    window_start timestamptz not null,
    rejected smallint not null check (rejected between 0 and 8)
);
alter table public.setta_sparks_pin_attempts enable row level security;
revoke all on public.setta_sparks_pin_attempts from public, anon, authenticated;
grant select, insert, update on public.setta_sparks_pin_attempts to service_role;

create function public.setta_sparks_enqueue_refresh(p_source text, p_pin_ok boolean)
returns table (result text, request_id uuid)
language plpgsql security invoker set search_path = ''
as $body$
declare
    v_scope public.setta_sparks_pin_attempts%rowtype;
    v_id uuid;
    v_now timestamptz := pg_catalog.now();
begin
    if p_source is null or p_source not in ('mes_pre_notas','relatorio_geral','pmp') then
        return query select 'unsupported'::text, null::uuid;
        return;
    end if;
    insert into public.setta_sparks_pin_attempts(scope, window_start, rejected)
    values ('refresh', v_now, 0) on conflict (scope) do nothing;
    select * into v_scope from public.setta_sparks_pin_attempts
    where scope='refresh' for update;
    if v_scope.window_start <= v_now - interval '5 minutes' then
        update public.setta_sparks_pin_attempts
        set window_start=v_now, rejected=0 where scope='refresh';
        v_scope.rejected := 0;
    end if;
    if v_scope.rejected >= 8 then
        return query select 'locked'::text, null::uuid;
        return;
    end if;
    if p_pin_ok is distinct from true then
        update public.setta_sparks_pin_attempts set rejected=rejected+1 where scope='refresh';
        return query select 'invalid_pin'::text, null::uuid;
        return;
    end if;

    -- An old queued request never starts hours later. Running rows are NOT
    -- silently retried; check receipts before marking an uncertain run failed.
    update public.setta_sparks_refresh_requests
    set status='expired', finished_at=v_now, outcome='expired'
    where status='queued' and requested_at <= v_now - interval '45 minutes';
    select id into v_id
    from public.setta_sparks_refresh_requests
    where source_key=p_source and status in ('queued','running');
    if v_id is not null then
        return query select 'already_active'::text, v_id;
        return;
    end if;
    if exists (select 1 from public.setta_sparks_refresh_requests
               where source_key=p_source and requested_at >= v_now - interval '2 minutes') then
        return query select 'cooldown'::text, null::uuid;
        return;
    end if;
    insert into public.setta_sparks_refresh_requests (source_key, requested_at)
    values (p_source,v_now) returning id into v_id;
    return query select 'queued'::text, v_id;
end;
$body$;

revoke execute on function public.setta_sparks_enqueue_refresh(text,boolean) from public, anon, authenticated;
grant execute on function public.setta_sparks_enqueue_refresh(text,boolean) to service_role;

create function public.setta_sparks_claim_refresh()
returns table (id uuid, source_key text, requested_at timestamptz)
language plpgsql security invoker set search_path = ''
as $body$
declare
    v_now timestamptz := pg_catalog.now();
begin
    perform pg_catalog.pg_advisory_xact_lock(20261130, 2031);
    if exists (select 1 from public.setta_sparks_refresh_requests r
               where r.status='running') then
        return;
    end if;
    update public.setta_sparks_refresh_requests r
    set status='expired', finished_at=v_now, outcome='expired'
    where r.status='queued' and r.requested_at <= v_now - interval '45 minutes';
    return query
    with next_request as (
        select r.id from public.setta_sparks_refresh_requests r
        where r.status='queued' and r.requested_at > v_now - interval '45 minutes'
        order by r.requested_at, r.id limit 1 for update skip locked
    )
    update public.setta_sparks_refresh_requests r
    set status='running', started_at=v_now
    from next_request n where r.id=n.id
    returning r.id, r.source_key, r.requested_at;
end;
$body$;
revoke execute on function public.setta_sparks_claim_refresh() from public, anon, authenticated;
grant execute on function public.setta_sparks_claim_refresh() to service_role;

create function public.setta_sparks_finish_refresh(p_id uuid, p_outcome text)
returns boolean
language plpgsql security invoker set search_path = ''
as $body$
begin
    if p_outcome is null or p_outcome not in ('updated','unchanged','needs_login','source_error','unverified') then
        return false;
    end if;
    update public.setta_sparks_refresh_requests r
    set status=case when p_outcome in ('updated','unchanged') then 'done' else 'failed' end,
        finished_at=pg_catalog.now(), outcome=p_outcome
    where r.id=p_id and r.status='running';
    return found;
end;
$body$;
revoke execute on function public.setta_sparks_finish_refresh(uuid,text) from public, anon, authenticated;
grant execute on function public.setta_sparks_finish_refresh(uuid,text) to service_role;
