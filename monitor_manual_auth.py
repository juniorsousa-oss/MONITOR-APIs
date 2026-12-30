"""Individual authorization for the Monitor's manual upload channel.

Authentication and every mutation's authorization are checked by Supabase on
the server. No password is retained; only an opaque Monitor session token stays in the current session. This gate does not
change the legacy shared central-data API used by machine integrations.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from uuid import UUID


TOKEN_KEY = "_monitor_manual_access_token"
WARNING_KEY = "_monitor_manual_audit_warnings"
ACTIONS = frozenset({"save", "touch", "backfill"})


class ManualAuthorizationError(RuntimeError):
    """Deliberately generic message: no backend response, secret or token."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _request_json(base_url, anon_key, path, payload=None, token=None, *, method="POST"):
    # All paths are fixed by this module; no credential can be redirected.
    target = urllib.parse.urlsplit(base_url)
    if target.scheme != "https" or not target.netloc or target.path.rstrip("/") or target.query or target.fragment:
        raise ManualAuthorizationError("Serviço de autorização indisponível.")
    if not anon_key:
        raise ManualAuthorizationError("Serviço de autorização indisponível.")
    headers = {
        "apikey": anon_key,
        "Authorization": f"Bearer {token or anon_key}",
        "Content-Type": "application/json",
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(base_url.rstrip("/") + path, data=body, headers=headers, method=method)
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=20) as response:
            raw = response.read()
        return json.loads(raw.decode("utf-8")) if raw else None
    except (OSError, ValueError, urllib.error.HTTPError, urllib.error.URLError):
        raise ManualAuthorizationError("Não foi possível confirmar a autorização.") from None


def _result_version(result):
    """Read only an explicitly returned version, never infer it from a guess."""
    if not isinstance(result, Mapping):
        return None
    for payload in (result, result.get("normalized")):
        if not isinstance(payload, Mapping):
            continue
        for key in ("version", "source_version"):
            value = payload.get(key)
            if isinstance(value, bool):
                continue
            if isinstance(value, int) and value >= 0:
                return value
            if isinstance(value, str) and value.isdecimal():
                return int(value)
    return None


class ManualAuthorizer:
    def __init__(self, base_url, anon_key, token, *, transport=None, warning_sink=None):
        self._base_url = base_url
        self._anon_key = anon_key
        self._token = token
        self._transport = transport or _request_json
        self._warning_sink = warning_sink
        self.audit_warnings = []

    @classmethod
    def sign_in(cls, base_url, anon_key, identifier, password, *, transport=None, warning_sink=None):
        login = str(identifier or "").strip()
        if not login or not password:
            raise ManualAuthorizationError("Informe o usuário ou e-mail e a senha.")
        send = transport or _request_json
        response = send(base_url, anon_key, "/rest/v1/rpc/monitor_manual_login",
                        {"p_login": login, "p_password": password})
        token = response.get("token") if isinstance(response, Mapping) else None
        if not isinstance(token, str) or len(token) != 64 or any(c not in "0123456789abcdef" for c in token):
            raise ManualAuthorizationError("Acesso não autorizado.")
        # The SQL login verifies the existing OperaHub credentials and creates
        # a dedicated opaque session. Recheck current authorization on render.
        actor = cls(base_url, anon_key, token, transport=transport, warning_sink=warning_sink)
        actor.identity()
        return actor

    def _rpc(self, rpc, payload=None):
        if not self._token:
            raise ManualAuthorizationError("Faça o login para continuar.")
        return self._transport(
            self._base_url, self._anon_key, "/rest/v1/rpc/" + rpc,
            {**(payload or {}), "p_token": self._token},
        )

    def identity(self):
        # The SQL function checks the opaque token digest, current unexpired
        # Monitor session, active account and fresh allowlist.
        identity = self._rpc("monitor_manual_whoami")
        if not isinstance(identity, Mapping) or identity.get("role") not in ("owner", "uploader"):
            raise ManualAuthorizationError("Acesso não autorizado.")
        try:
            UUID(str(identity["user_id"]))
        except (KeyError, ValueError, TypeError, AttributeError):
            raise ManualAuthorizationError("Acesso não autorizado.") from None
        if not isinstance(identity.get("username"), str) or not identity["username"]:
            raise ManualAuthorizationError("Acesso não autorizado.")
        return dict(identity)

    def log_out(self):
        if self._token:
            try:
                self._rpc("monitor_manual_logout")
            except Exception:
                # Local session is always cleared; do not log token or response.
                pass
            finally:
                self._token = ""

    def _warn_audit(self, event_id):
        warning = (
            f"Auditoria iniciada ({event_id}), mas a confirmação final ficou pendente. "
            "Não repita a carga só por este aviso; consulte a versão recebida."
        )
        self.audit_warnings.append(warning)
        if self._warning_sink:
            try:
                self._warning_sink(warning)
            except Exception:
                pass

    def _finish(self, event_id, success, version=None):
        try:
            result = self._rpc("monitor_manual_finish", {
                "p_event_id": event_id, "p_success": success, "p_result_version": version,
            })
            if result is not True:
                raise ManualAuthorizationError("Confirmação da auditoria não recebida.")
        except Exception:
            # The callback may already have written data. Never change its
            # outcome or retry the mutation because receipt logging failed.
            self._warn_audit(event_id)

    def mutate(self, action, source_key, callback, *args, **kwargs):
        if action not in ACTIONS or not isinstance(source_key, str) or not source_key:
            raise ManualAuthorizationError("Operação manual inválida.")
        # This RPC both validates current permissions and creates the audit
        # START record in one transaction. Failure prevents all source writes.
        event_id = self._rpc("monitor_manual_begin", {"p_action": action, "p_source_key": source_key})
        try:
            event_id = str(UUID(str(event_id)))
        except (ValueError, TypeError, AttributeError):
            raise ManualAuthorizationError("Não foi possível registrar a auditoria do envio.") from None
        try:
            result = callback(*args, **kwargs)
        except Exception:
            self._finish(event_id, False)
            raise
        self._finish(event_id, True, _result_version(result))
        return result

    def rotate_password(self, current_password, new_password):
        # The server verifies ownership and the current password in both linked
        # accounts, updates both hashes atomically, and revokes prior sessions.
        if not current_password or not isinstance(new_password, str) or len(new_password) < 14 or len(new_password.encode("utf-8")) > 72 or new_password == current_password:
            raise ManualAuthorizationError("Escolha uma senha nova com pelo menos 14 caracteres e até 72 bytes.")
        if self._rpc("monitor_manual_rotate_password", {
            "p_current_password": current_password, "p_new_password": new_password,
        }) is not True:
            raise ManualAuthorizationError("Não foi possível alterar a senha.")
        self._token = ""

    def manage(self, login, active):
        # SQL requires the current active owner role and resolves only the
        # exact existing account. No public user enumeration or signup.
        if not isinstance(login, str) or not login.strip() or type(active) is not bool:
            raise ManualAuthorizationError("Informe o usuário ou e-mail de uma conta Setta existente.")
        result = self._rpc("monitor_manual_set_permission", {
            "p_login": login.strip(), "p_active": active,
        })
        if result is not True:
            raise ManualAuthorizationError("Não foi possível confirmar a alteração de acesso.")

    def list_authorized(self):
        result = self._rpc("monitor_manual_list_authorized")
        if not isinstance(result, list):
            raise ManualAuthorizationError("Não foi possível consultar autorizações.")
        return result

    def audit(self):
        result = self._rpc("monitor_manual_audit_recent")
        if not isinstance(result, list):
            raise ManualAuthorizationError("Não foi possível consultar auditoria.")
        return result


def _clear_manual_state(state):
    for key in tuple(state.keys()):
        if key in (TOKEN_KEY, WARNING_KEY, "_central_layout_checks_v2", "_central_batch_done_hashes",
                   "_central_feed_receipt", "central_feed_manual_sources", "save_selected_sources") or key.startswith("central_batch_upload_"):
            state.pop(key, None)


def render_manual_authorization(st, base_url, anon_key):
    """Return a fresh authorized actor or None; caller must not render uploader on None."""
    def remember_warning(warning):
        st.session_state[WARNING_KEY] = (st.session_state.get(WARNING_KEY, []) + [warning])[-5:]

    if st.session_state.pop("_monitor_password_changed", False):
        st.success("Senha atualizada no OperaHub e no Monitor. Entre com a nova senha.")
    token = st.session_state.get(TOKEN_KEY)
    actor = None
    if isinstance(token, str) and token:
        try:
            actor = ManualAuthorizer(base_url, anon_key, token, warning_sink=remember_warning)
            identity = actor.identity()
        except ManualAuthorizationError:
            _clear_manual_state(st.session_state)
            actor = None
            st.warning("Sessão expirada, indisponível ou sem autorização. Faça o login novamente.")

    if actor is None:
        st.caption("Somente usuários autorizados podem enviar arquivos manualmente.")
        with st.form("monitor_manual_login", clear_on_submit=True):
            identifier = st.text_input("Usuário ou e-mail institucional", autocomplete="username")
            password = st.text_input("Senha", type="password", autocomplete="current-password")
            submitted = st.form_submit_button("Entrar", type="primary")
        if submitted:
            try:
                actor = ManualAuthorizer.sign_in(
                    base_url, anon_key, identifier, password, warning_sink=remember_warning,
                )
                _clear_manual_state(st.session_state)
                st.session_state[TOKEN_KEY] = actor._token
                st.rerun()
            except ManualAuthorizationError:
                st.error("Não foi possível entrar. Verifique as credenciais e a autorização.")
            finally:
                # The password is held only by the form during submission;
                # clear_on_submit resets both widgets and no key enters state.
                password = ""
        return None

    st.caption("Conectado: " + (identity.get("name") or identity["username"]))
    if st.button("Sair do envio manual", key="monitor_manual_logout"):
        actor.log_out()
        _clear_manual_state(st.session_state)
        st.rerun()
        return None
    for warning in st.session_state.get(WARNING_KEY, []):
        st.warning(warning)

    if identity["role"] == "owner":
        with st.expander("Alterar minha senha"):
            st.caption("A nova senha será usada no OperaHub e no Envio Manual. Sessões anteriores serão encerradas.")
            with st.form("monitor_password_rotation", clear_on_submit=True):
                current = st.text_input("Senha atual", type="password", autocomplete="current-password")
                new = st.text_input("Nova senha (mínimo de 14 caracteres)", type="password", autocomplete="new-password")
                repeat = st.text_input("Confirme a nova senha", type="password", autocomplete="new-password")
                change = st.form_submit_button("Alterar senha", type="primary")
            if change:
                try:
                    if new != repeat:
                        st.error("As novas senhas não coincidem.")
                    else:
                        actor.rotate_password(current, new)
                        _clear_manual_state(st.session_state)
                        st.session_state["_monitor_password_changed"] = True
                        st.rerun()
                        return None
                except ManualAuthorizationError:
                    st.error("Não foi possível confirmar a troca. Confira a senha atual e os requisitos da nova. Se a sessão expirou, entre novamente.")
                finally:
                    current = new = repeat = ""
        with st.expander("Gerenciar autorizados"):
            try:
                rows = actor.list_authorized()
                if rows:
                    st.dataframe(rows, hide_index=True, use_container_width=True)
            except ManualAuthorizationError:
                st.warning("Não foi possível consultar a lista de autorizados.")
            with st.form("monitor_manual_permissions", clear_on_submit=True):
                login = st.text_input("Usuário ou e-mail da conta existente")
                action = st.radio("Ação", ["Autorizar envio", "Revogar envio"], horizontal=True)
                confirm = st.checkbox("Confirmo a alteração para esta conta")
                save = st.form_submit_button("Aplicar autorização")
            if save:
                if not confirm:
                    st.warning("Confirme a alteração antes de aplicar.")
                else:
                    try:
                        actor.manage(login, action == "Autorizar envio")
                        st.success("Autorização atualizada.")
                    except ManualAuthorizationError:
                        st.error("Não foi possível alterar a autorização dessa conta.")
        with st.expander("Histórico de envios manuais"):
            try:
                rows = actor.audit()
                if rows:
                    st.dataframe(rows, hide_index=True, use_container_width=True)
                else:
                    st.caption("Nenhum envio manual registrado.")
            except ManualAuthorizationError:
                st.warning("Não foi possível consultar o histórico de envios.")
    return actor
