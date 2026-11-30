alter table public.setta_sparks_refresh_requests
    add column request_channel text not null default 'legacy_pin'
    check (request_channel in ('legacy_pin','public_monitor'));

create index setta_sparks_public_refresh_window
    on public.setta_sparks_refresh_requests (requested_at desc)
    where request_channel='public_monitor';

-- Entrada restrita à Edge Function. Nenhum cliente público recebe acesso à tabela/RPC.
create function public.setta_sparks_enqueue_public_refresh(p_source text)
returns text
language plpgsql security invoker set search_path = ''
as $body$
declare
    v_now timestamptz := pg_catalog.now();
begin
    if p_source is null or p_source not in ('mes_pre_notas','relatorio_geral','pmp') then
        return 'unsupported';
    end if;
    if not pg_catalog.pg_try_advisory_xact_lock(20261130, 2031) then
        return 'busy';
    end if;
    if exists (select 1 from public.setta_sparks_refresh_requests r
               where r.source_key=p_source and r.status in ('queued','running')) then
        return 'already_active';
    end if;
    if exists (select 1 from public.setta_sparks_refresh_requests r
               where r.source_key=p_source and r.request_channel='public_monitor'
                 and coalesce(r.finished_at,r.requested_at) > v_now - interval '30 minutes') then
        return 'cooldown';
    end if;
    if (select count(*) from public.setta_sparks_refresh_requests r
        where r.request_channel='public_monitor' and r.requested_at > v_now - interval '3 hours') >= 6 then
        return 'limit';
    end if;
    insert into public.setta_sparks_refresh_requests (source_key, requested_at, request_channel)
    values (p_source,v_now,'public_monitor');
    return 'queued';
end;
$body$;
revoke execute on function public.setta_sparks_enqueue_public_refresh(text) from public, anon, authenticated;
grant execute on function public.setta_sparks_enqueue_public_refresh(text) to service_role;

-- Consumidor separado por origem. Expiração é verificada pelo monitor antes do claim.
create function public.setta_sparks_claim_public_refresh()
returns table (id uuid, source_key text, requested_at timestamptz)
language plpgsql security invoker set search_path = ''
as $body$
declare
    v_now timestamptz := pg_catalog.now();
begin
    perform pg_catalog.pg_advisory_xact_lock(20261130, 2031);
    if exists (select 1 from public.setta_sparks_refresh_requests r where r.status='running') then
        return;
    end if;
    return query
    with next_request as (
        select r.id from public.setta_sparks_refresh_requests r
        where r.status='queued' and r.request_channel='public_monitor'
          and r.requested_at > v_now - interval '45 minutes'
        order by r.requested_at, r.id limit 1 for update skip locked
    )
    update public.setta_sparks_refresh_requests r
    set status='running', started_at=v_now
    from next_request n where r.id=n.id
    returning r.id, r.source_key, r.requested_at;
end;
$body$;
revoke execute on function public.setta_sparks_claim_public_refresh() from public, anon, authenticated;
grant execute on function public.setta_sparks_claim_public_refresh() to service_role;
