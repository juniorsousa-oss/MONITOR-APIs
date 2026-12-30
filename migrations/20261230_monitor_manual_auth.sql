-- Monitor de APIs: autorização individual apenas para o Envio Manual.
-- Migração aditiva, sem alterar a API central compartilhada ou outras fontes.
begin;
create schema if not exists monitor_manual_private;
revoke all on schema monitor_manual_private from public, anon, authenticated;

create table if not exists monitor_manual_private.permissions (
    user_id uuid primary key references public.operahub_users(id) on delete cascade,
    role text not null check (role in ('owner','uploader')),
    active boolean not null default true,
    changed_by uuid,
    changed_at timestamptz not null default pg_catalog.now()
);
create unique index if not exists monitor_manual_one_owner
    on monitor_manual_private.permissions (role) where role = 'owner';
alter table monitor_manual_private.permissions enable row level security;
revoke all on monitor_manual_private.permissions from public, anon, authenticated;

-- O histórico preserva a identificação do ator mesmo se sua conta for excluída.
create table if not exists monitor_manual_private.audit (
    id uuid primary key default pg_catalog.gen_random_uuid(),
    actor_id uuid not null,
    actor_email text not null,
    action text not null check (action in ('save','touch','backfill')),
    source_key text not null,
    version_before bigint,
    result_version bigint,
    observed_version bigint,
    status text not null default 'started' check (status in ('started','succeeded','failed_or_partial')),
    started_at timestamptz not null default pg_catalog.now(),
    finished_at timestamptz
);
create index if not exists monitor_manual_audit_recent_idx
    on monitor_manual_private.audit (started_at desc);
alter table monitor_manual_private.audit enable row level security;
revoke all on monitor_manual_private.audit from public, anon, authenticated;

-- Uma única conta individual existente no cadastro OperaHub/Setta.
-- Não publicar e-mails nem UUIDs pessoais no repositório.
do $bootstrap$
declare
    v_count integer;
    v_owner uuid;
begin
    select pg_catalog.count(*)::integer, pg_catalog.min(u.id::text)::uuid
    into v_count, v_owner
    from public.operahub_users u
    where pg_catalog.lower(pg_catalog.btrim(u.username)) = 'junior.andrade'
      and u.is_active is true and pg_catalog.lower(u.role) = 'admin';
    if v_count <> 1 or v_owner is null then
        raise exception 'Bootstrap Monitor: conta proprietária ativa ausente ou ambígua.';
    end if;
    if exists (select 1 from monitor_manual_private.permissions p where p.role = 'owner' and p.user_id <> v_owner) then
        raise exception 'Bootstrap Monitor: proprietário existente incompatível.';
    end if;
    insert into monitor_manual_private.permissions (user_id, role, active, changed_by)
    values (v_owner, 'owner', true, v_owner)
    on conflict (user_id) do nothing;
    if not exists (select 1 from monitor_manual_private.permissions p
                   where p.user_id = v_owner and p.role = 'owner' and p.active) then
        raise exception 'Bootstrap Monitor: proprietário existente não autorizado.';
    end if;
end;
$bootstrap$;

-- Sessões exclusivas do Monitor: token aleatório de 256 bits, só o hash fica no banco.
create table if not exists monitor_manual_private.sessions (
    token_hash bytea primary key,
    user_id uuid not null references public.operahub_users(id) on delete cascade,
    created_at timestamptz not null default pg_catalog.now(),
    expires_at timestamptz not null
);
create index if not exists monitor_manual_sessions_user
    on monitor_manual_private.sessions (user_id);
alter table monitor_manual_private.sessions enable row level security;
revoke all on monitor_manual_private.sessions from public, anon, authenticated;

-- Limite de tentativas por conta já autorizada; não registra login/senha nem
-- enumera contas não autorizadas. A autenticação compartilhada não é alterada.
create table if not exists monitor_manual_private.login_attempts (
    user_id uuid primary key references public.operahub_users(id) on delete cascade,
    window_start timestamptz not null,
    attempts integer not null check (attempts >= 0)
);
alter table monitor_manual_private.login_attempts enable row level security;
revoke all on monitor_manual_private.login_attempts from public, anon, authenticated;

create or replace function public.monitor_manual_login(p_login text, p_password text)
returns jsonb
language plpgsql security definer set search_path = ''
as $body$
declare
    v_count integer;
    v_id uuid;
    v_verified uuid;
    v_attempts integer;
    v_token text;
begin
    -- Mesmo resultado para conta ausente, não autorizada ou senha incorreta.
    if p_login is null or pg_catalog.length(p_login) > 320 or pg_catalog.btrim(p_login) = ''
       or p_password is null or pg_catalog.length(p_password) > 1024 or p_password = '' then
        return null;
    end if;
    select pg_catalog.count(*)::integer, pg_catalog.min(u.id::text)::uuid
    into v_count, v_id
    from public.operahub_users u where u.is_active is true
      and (pg_catalog.lower(u.username) = pg_catalog.lower(pg_catalog.btrim(p_login))
           or pg_catalog.lower(u.email) = pg_catalog.lower(pg_catalog.btrim(p_login)));
    if v_count <> 1 or not exists (
        select 1 from monitor_manual_private.permissions p where p.user_id = v_id and p.active
    ) then
        return null;
    end if;
    -- A atualização serializa as tentativas simultâneas para uma mesma conta.
    insert into monitor_manual_private.login_attempts (user_id, window_start, attempts)
    values (v_id, pg_catalog.now(), 1)
    on conflict (user_id) do update set
        window_start = case when monitor_manual_private.login_attempts.window_start < pg_catalog.now() - interval '5 minutes'
                       then pg_catalog.now() else monitor_manual_private.login_attempts.window_start end,
        attempts = case when monitor_manual_private.login_attempts.window_start < pg_catalog.now() - interval '5 minutes'
                   then 1 else least(monitor_manual_private.login_attempts.attempts + 1, 11) end
    returning attempts into v_attempts;
    if v_attempts > 10 then return null; end if;

    -- Verificador de credenciais oficial já utilizado pelos apps Setta.
    -- Não lemos nem manipulamos o hash de senha do usuário.
    select a.id into v_verified from public.operahub_auth_user(p_login, p_password) a;
    if v_verified is distinct from v_id then return null; end if;
    perform 1 from monitor_manual_private.permissions p where p.user_id = v_id and p.active for share;
    if not found then return null; end if;
    delete from monitor_manual_private.login_attempts where user_id = v_id;
    delete from monitor_manual_private.sessions where user_id = v_id and expires_at <= pg_catalog.now();
    v_token := pg_catalog.encode(extensions.gen_random_bytes(32), 'hex');
    insert into monitor_manual_private.sessions (token_hash, user_id, expires_at)
    values (extensions.digest(v_token, 'sha256'), v_id, pg_catalog.now() + interval '8 hours');
    return pg_catalog.jsonb_build_object('token', v_token);
end;
$body$;
revoke all on function public.monitor_manual_login(text,text) from public, anon, authenticated;
grant execute on function public.monitor_manual_login(text,text) to anon, authenticated;

-- Helpers privados. A identidade só pode vir de sessão emitida pelo Monitor,
-- válida e associada a um usuário individual Setta ainda ativo.
create or replace function monitor_manual_private.session_actor(p_token text)
returns uuid
language plpgsql security definer set search_path = ''
as $body$
declare
    v_id uuid;
begin
    if p_token is null or pg_catalog.length(p_token) <> 64 or p_token !~ '^[0-9a-f]{64}$' then
        raise exception 'Sessão não autorizada.' using errcode = '42501';
    end if;
    select s.user_id into v_id
    from monitor_manual_private.sessions s join public.operahub_users u on u.id = s.user_id
    where s.token_hash = extensions.digest(p_token, 'sha256') and s.expires_at > pg_catalog.now()
      and u.is_active is true;
    if v_id is null then
        raise exception 'Sessão não autorizada.' using errcode = '42501';
    end if;
    return v_id;
end;
$body$;
revoke all on function monitor_manual_private.session_actor(text) from public, anon, authenticated;

create or replace function monitor_manual_private.authorized_actor(p_token text, p_owner_only boolean default false)
returns uuid
language plpgsql security definer set search_path = ''
as $body$
declare
    v_id uuid := monitor_manual_private.session_actor(p_token);
begin
    if not exists (
        select 1 from monitor_manual_private.permissions p where p.user_id = v_id and p.active
        and (not p_owner_only or p.role = 'owner')
    ) then
        raise exception 'Acesso não autorizado.' using errcode = '42501';
    end if;
    return v_id;
end;
$body$;
revoke all on function monitor_manual_private.authorized_actor(text,boolean) from public, anon, authenticated;

create or replace function public.monitor_manual_logout(p_token text)
returns boolean
language plpgsql security definer set search_path = ''
as $body$
declare
    v_id uuid := monitor_manual_private.session_actor(p_token);
begin
    delete from monitor_manual_private.sessions s
    where s.user_id = v_id and s.token_hash = extensions.digest(p_token, 'sha256');
    return found;
end;
$body$;
revoke all on function public.monitor_manual_logout(text) from public, anon, authenticated;
grant execute on function public.monitor_manual_logout(text) to anon, authenticated;

-- RPCs públicos apenas no roteamento PostgREST; cada RPC exige token válido.
-- Nenhum aceita a identidade ou o role declarados pelo cliente.
create or replace function public.monitor_manual_whoami(p_token text)
returns jsonb
language plpgsql security definer set search_path = ''
as $body$
declare
    v_id uuid := monitor_manual_private.authorized_actor(p_token, false);
    v_result jsonb;
begin
    select pg_catalog.jsonb_build_object('user_id', u.id, 'username', u.username, 'role', p.role,
           'name', coalesce(u.full_name, u.username))
      into v_result
      from public.operahub_users u join monitor_manual_private.permissions p on p.user_id = u.id
      where u.id = v_id and p.active;
    return v_result;
end;
$body$;
revoke all on function public.monitor_manual_whoami(text) from public, anon, authenticated;
grant execute on function public.monitor_manual_whoami(text) to anon, authenticated;

create or replace function public.monitor_manual_begin(p_token text, p_action text, p_source_key text)
returns uuid
language plpgsql security definer set search_path = ''
as $body$
declare
    v_id uuid := monitor_manual_private.authorized_actor(p_token, false);
    v_email text;
    v_version bigint;
    v_event uuid;
begin
    if p_action is null or p_action not in ('save','touch','backfill')
       or p_source_key is null or p_source_key = 'movimentacao' then
        raise exception 'Operação manual inválida.' using errcode = '22023';
    end if;
    select s.version into v_version from public.data_sources s where s.source_key = p_source_key;
    if not found then
        raise exception 'Fonte não reconhecida.' using errcode = '22023';
    end if;
    select coalesce(u.email, u.username) into v_email from public.operahub_users u where u.id = v_id;
    -- Segura a autorização até o registro START ser confirmado.
    perform 1 from monitor_manual_private.permissions p
        where p.user_id = v_id and p.active for share;
    if not found then
        raise exception 'Acesso não autorizado.' using errcode = '42501';
    end if;
    insert into monitor_manual_private.audit (actor_id, actor_email, action, source_key, version_before)
    values (v_id, v_email, p_action, p_source_key, v_version)
    returning id into v_event;
    return v_event;
end;
$body$;
revoke all on function public.monitor_manual_begin(text,text,text) from public, anon, authenticated;
grant execute on function public.monitor_manual_begin(text,text,text) to anon, authenticated;

create or replace function public.monitor_manual_finish(p_token text, p_event_id uuid, p_success boolean, p_result_version bigint default null)
returns boolean
language plpgsql security definer set search_path = ''
as $body$
declare
    -- Se a sessão expirar ou for revogada durante o envio, o START permanece
    -- para conferência. O erro de finalização não é motivo para repetir carga.
    v_id uuid := monitor_manual_private.session_actor(p_token);
    v_key text;
    v_observed bigint;
begin
    if p_success is null or (p_result_version is not null and p_result_version < 0)
       or (p_success is false and p_result_version is not null) then
        raise exception 'Resultado de auditoria inválido.' using errcode = '22023';
    end if;
    select a.source_key into v_key
    from monitor_manual_private.audit a where a.id = p_event_id and a.actor_id = v_id and a.status = 'started'
    for update;
    if not found then
        raise exception 'Registro de auditoria não autorizado.' using errcode = '42501';
    end if;
    select s.version into v_observed from public.data_sources s where s.source_key = v_key;
    update monitor_manual_private.audit a set
        status = case when p_success then 'succeeded' else 'failed_or_partial' end,
        result_version = p_result_version,
        observed_version = v_observed,
        finished_at = pg_catalog.now()
    where a.id = p_event_id and a.actor_id = v_id and a.status = 'started';
    return found;
end;
$body$;
revoke all on function public.monitor_manual_finish(text,uuid,boolean,bigint) from public, anon, authenticated;
grant execute on function public.monitor_manual_finish(text,uuid,boolean,bigint) to anon, authenticated;

create or replace function public.monitor_manual_set_permission(p_token text, p_login text, p_active boolean)
returns boolean
language plpgsql security definer set search_path = ''
as $body$
declare
    v_owner uuid := monitor_manual_private.authorized_actor(p_token, true);
    v_target uuid;
    v_count integer;
begin
    if p_login is null or pg_catalog.btrim(p_login) = '' or p_active is null then
        raise exception 'Conta inválida.' using errcode = '22023';
    end if;
    -- Só procura a conta exata explicitamente informada pelo proprietário.
    -- É possível revogar mesmo uma conta inativa.
    select pg_catalog.count(*)::integer, pg_catalog.min(u.id::text)::uuid
    into v_count, v_target
    from public.operahub_users u
    where (pg_catalog.lower(u.username) = pg_catalog.lower(pg_catalog.btrim(p_login))
           or pg_catalog.lower(u.email) = pg_catalog.lower(pg_catalog.btrim(p_login)))
      and (p_active is false or u.is_active is true);
    if v_count <> 1 or v_target is null or v_target = v_owner then
        raise exception 'Conta não elegível ou não autorizada.' using errcode = '42501';
    end if;
    perform 1 from monitor_manual_private.permissions p where p.user_id = v_owner and p.role = 'owner' and p.active for share;
    if not found then
        raise exception 'Acesso não autorizado.' using errcode = '42501';
    end if;
    if p_active then
        insert into monitor_manual_private.permissions (user_id, role, active, changed_by)
        values (v_target, 'uploader', true, v_owner)
        on conflict (user_id) do update set active = true, changed_by = excluded.changed_by, changed_at = pg_catalog.now()
        where monitor_manual_private.permissions.role = 'uploader';
        return found;
    else
        update monitor_manual_private.permissions p set active = false, changed_by = v_owner, changed_at = pg_catalog.now()
        where p.user_id = v_target and p.role = 'uploader';
        if not found then return false; end if;
        -- Invalida todos os tokens dessa conta imediatamente, sem impactar
        -- os logins da conta em outros apps.
        delete from monitor_manual_private.sessions s where s.user_id = v_target;
        return true;
    end if;
end;
$body$;
revoke all on function public.monitor_manual_set_permission(text,text,boolean) from public, anon, authenticated;
grant execute on function public.monitor_manual_set_permission(text,text,boolean) to anon, authenticated;

create or replace function public.monitor_manual_list_authorized(p_token text)
returns jsonb
language plpgsql security definer set search_path = ''
as $body$
begin
    perform monitor_manual_private.authorized_actor(p_token, true);
    return coalesce((
        select pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object('usuario', u.username,
               'email', u.email, 'perfil', p.role, 'ativo', p.active, 'alterado_em', p.changed_at)
               order by p.role, u.username)
        from monitor_manual_private.permissions p join public.operahub_users u on u.id = p.user_id
    ), '[]'::jsonb);
end;
$body$;
revoke all on function public.monitor_manual_list_authorized(text) from public, anon, authenticated;
grant execute on function public.monitor_manual_list_authorized(text) to anon, authenticated;

create or replace function public.monitor_manual_audit_recent(p_token text)
returns jsonb
language plpgsql security definer set search_path = ''
as $body$
begin
    perform monitor_manual_private.authorized_actor(p_token, true);
    return coalesce((
        select pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
            'id', a.id, 'usuario', a.actor_email, 'fonte', a.source_key,
            'acao', a.action, 'resultado', a.status, 'inicio', a.started_at, 'fim', a.finished_at,
            'versao_antes', a.version_before, 'versao_retornada', a.result_version,
            'versao_observada', a.observed_version
        ) order by a.started_at desc)
        from (select * from monitor_manual_private.audit order by started_at desc limit 50) a
    ), '[]'::jsonb);
end;
$body$;
revoke all on function public.monitor_manual_audit_recent(text) from public, anon, authenticated;
grant execute on function public.monitor_manual_audit_recent(text) to anon, authenticated;

commit;
