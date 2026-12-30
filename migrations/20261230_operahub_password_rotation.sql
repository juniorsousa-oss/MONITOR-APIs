-- Individual, atomic rotation for the linked Setta owner account.
-- No credential or hash is returned to the caller.
create table if not exists monitor_manual_private.password_epochs (
    user_id uuid primary key,
    epoch bigint not null default 0 check (epoch >= 0),
    changed_at timestamptz not null default pg_catalog.now()
);
alter table monitor_manual_private.password_epochs enable row level security;
revoke all on monitor_manual_private.password_epochs from public, anon, authenticated;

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

    -- Lock the account before verifying credentials, serializing with rotation.
    perform 1 from public.operahub_users u where u.id = v_id and u.is_active for update;
    if not found then return null; end if;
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

-- The owner token identifies the account, never an arbitrary client-supplied id.
create or replace function public.monitor_manual_rotate_password(
    p_token text, p_current_password text, p_new_password text)
returns boolean
language plpgsql security definer set search_path = ''
as $body$
declare
    v_id uuid := monitor_manual_private.authorized_actor(p_token, true);
    v_attempts integer;
    v_legacy_hash text;
    v_tenant_hash text;
    v_hash text;
begin
    if p_current_password is null or pg_catalog.octet_length(p_current_password) > 1024
       or p_new_password is null or pg_catalog.length(p_new_password) < 14
       or pg_catalog.octet_length(p_new_password) > 72
       or p_new_password = p_current_password then return false; end if;
    -- Same order as Monitor login: attempts then legacy account.
    insert into monitor_manual_private.login_attempts (user_id, window_start, attempts)
    values (v_id, pg_catalog.now(), 1)
    on conflict (user_id) do update set
        window_start = case when monitor_manual_private.login_attempts.window_start < pg_catalog.now() - interval '5 minutes'
                       then pg_catalog.now() else monitor_manual_private.login_attempts.window_start end,
        attempts = case when monitor_manual_private.login_attempts.window_start < pg_catalog.now() - interval '5 minutes'
                   then 1 else least(monitor_manual_private.login_attempts.attempts + 1, 11) end
    returning attempts into v_attempts;
    if v_attempts > 10 then return false; end if;
    select u.password_hash into v_legacy_hash from public.operahub_users u
      where u.id=v_id and u.is_active for update;
    -- The tenant record must be the same immutable user ID, Setta only.
    select t.password_hash into v_tenant_hash from public.operahub_tenant_users t
      join public.operahub_organizations o on o.id=t.organization_id
      where t.id=v_id and t.is_active and o.active and o.slug='setta' for update of t;
    if v_legacy_hash is null or v_tenant_hash is null
       or extensions.crypt(p_current_password,v_legacy_hash) is distinct from v_legacy_hash
       or extensions.crypt(p_current_password,v_tenant_hash) is distinct from v_tenant_hash
       or extensions.crypt(p_new_password,v_legacy_hash) is not distinct from v_legacy_hash
       or extensions.crypt(p_new_password,v_tenant_hash) is not distinct from v_tenant_hash then return false; end if;
    perform 1 from monitor_manual_private.permissions p where p.user_id=v_id and p.active and p.role='owner' for share;
    if not found or monitor_manual_private.authorized_actor(p_token,true) is distinct from v_id then return false; end if;
    v_hash := extensions.crypt(p_new_password,extensions.gen_salt('bf',12));
    update public.operahub_users set password_hash=v_hash,updated_at=pg_catalog.now() where id=v_id;
    update public.operahub_tenant_users t set password_hash=v_hash,updated_at=pg_catalog.now()
      from public.operahub_organizations o where t.id=v_id and t.organization_id=o.id and o.slug='setta';
    insert into monitor_manual_private.password_epochs(user_id,epoch) values(v_id,1)
      on conflict(user_id) do update set epoch=monitor_manual_private.password_epochs.epoch+1,changed_at=pg_catalog.now();
    delete from monitor_manual_private.sessions where user_id=v_id;
    delete from monitor_manual_private.login_attempts where user_id=v_id;
    return true;
end;
$body$;
revoke all on function public.monitor_manual_rotate_password(text,text,text) from public, anon, authenticated;
grant execute on function public.monitor_manual_rotate_password(text,text,text) to anon, authenticated;

-- OperaHub login returns an opaque generation atomically with verified identity.
-- v3 remains available to other clients; the published Flask app uses v4.
create or replace function public.operahub_auth_user_v4(
    p_token text,p_organization_slug text,p_login text,p_password text)
returns table(id uuid,username text,full_name text,email text,role text,has_avatar boolean,
              organization_id bigint,organization_slug text,organization_name text,organization_mode text,
              session_epoch bigint)
language plpgsql security definer set search_path = ''
as $body$
begin
    if not public.operahub_token_ok(p_token) then raise exception 'unauthorized'; end if;
    -- Lock before v3 reads the password; a concurrent rotation cannot issue an old-password cookie.
    perform 1 from public.operahub_tenant_users t join public.operahub_organizations o on o.id=t.organization_id
      where o.slug=pg_catalog.btrim(p_organization_slug) and o.active and t.is_active
      and (pg_catalog.lower(t.username)=pg_catalog.lower(pg_catalog.btrim(p_login))
        or (o.mode<>'demo' and t.email is not null and pg_catalog.lower(t.email)=pg_catalog.lower(pg_catalog.btrim(p_login))))
      order by t.id for update of t;
    return query select a.id,a.username,a.full_name,a.email,a.role,a.has_avatar,
       a.organization_id,a.organization_slug,a.organization_name,a.organization_mode,coalesce(e.epoch,0)
       from public.operahub_auth_user_v3(p_token,p_organization_slug,p_login,p_password) a
       left join monitor_manual_private.password_epochs e on e.user_id=a.id;
end;
$body$;
revoke all on function public.operahub_auth_user_v4(text,text,text,text) from public, anon, authenticated;
grant execute on function public.operahub_auth_user_v4(text,text,text,text) to anon, authenticated;

-- Called only by the OperaHub backend with its existing server-only write token.
-- A missing/deactivated/mismatched account fails validation.
create or replace function public.operahub_session_epoch_v1(
    p_token text,p_user_id uuid,p_organization_slug text)
returns bigint
language plpgsql security definer set search_path = ''
as $body$
declare v_epoch bigint;
begin
    if not public.operahub_token_ok(p_token) then raise exception 'unauthorized'; end if;
    select coalesce(e.epoch,0) into v_epoch
      from public.operahub_tenant_users t
      join public.operahub_organizations o on o.id=t.organization_id
      left join monitor_manual_private.password_epochs e on e.user_id=t.id
      where t.id=p_user_id and t.is_active and o.active and o.slug=p_organization_slug;
    return v_epoch;
end;
$body$;
revoke all on function public.operahub_session_epoch_v1(text,uuid,text) from public, anon, authenticated;
grant execute on function public.operahub_session_epoch_v1(text,uuid,text) to anon, authenticated;
