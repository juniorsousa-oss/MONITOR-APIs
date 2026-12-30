import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

import monitor_manual_auth as auth

ROOT = Path(__file__).resolve().parents[1]
OWNER_ID = "c5bcce19-5522-4b76-9420-eae8a718dd8a"
EVENT_ID = "1229204d-0ef0-4b42-b356-f4e6603c35e4"
TOKEN = "a" * 64
IDENTITY = {"user_id": OWNER_ID, "username": "example", "name": "Example", "role": "owner"}


class AuthTests(unittest.TestCase):
    def actor(self, transport, warning_sink=None):
        return auth.ManualAuthorizer("https://test.supabase.co", "anon", TOKEN,
                                     transport=transport, warning_sink=warning_sink)

    def test_password_login_validates_allowlist_on_server(self):
        send = Mock(side_effect=[{"token": TOKEN}, IDENTITY])
        actor = auth.ManualAuthorizer.sign_in("https://test.supabase.co", "anon",
                                               "example@setta.test", "password", transport=send)
        self.assertEqual(send.call_args_list[0].args[2], "/rest/v1/rpc/monitor_manual_login")
        self.assertEqual(send.call_args_list[1].args[2], "/rest/v1/rpc/monitor_manual_whoami")
        self.assertEqual(send.call_args_list[1].args[3], {"p_token": TOKEN})
        self.assertNotIn("password", vars(actor))
        self.assertNotIn("refresh_token", vars(actor))
        self.assertNotIn("do-not-store", str(vars(actor)))

    def test_individual_username_and_email_use_same_official_login(self):
        for login in ("junior.andrade", "example@setta.test"):
            send = Mock(side_effect=[{"token": TOKEN}, IDENTITY])
            auth.ManualAuthorizer.sign_in("https://test.supabase.co", "anon", login, "password", transport=send)
            self.assertEqual(send.call_args_list[0].args[3], {"p_login": login, "p_password": "password"})
            self.assertEqual(send.call_args_list[1].args[3], {"p_token": TOKEN})

    def test_invalid_login_and_missing_or_revoked_permission(self):
        for response in ({}, {"token": None}):
            send = Mock(return_value=response)
            with self.assertRaises(auth.ManualAuthorizationError):
                auth.ManualAuthorizer.sign_in("https://test.supabase.co", "anon",
                                                "example@setta.test", "password", transport=send)
        for whoami in (None, {"role":"unknown"}, auth.ManualAuthorizationError("denied")):
            send = Mock(side_effect=[{"token":TOKEN}, whoami])
            with self.assertRaises(auth.ManualAuthorizationError):
                auth.ManualAuthorizer.sign_in("https://test.supabase.co", "anon",
                                                "example@setta.test", "password", transport=send)

    def test_missing_session_fails_closed_no_write(self):
        send, write = Mock(), Mock()
        actor = auth.ManualAuthorizer("https://test.supabase.co", "anon", "", transport=send)
        with self.assertRaises(auth.ManualAuthorizationError):
            actor.mutate("save", "nf", write)
        send.assert_not_called()
        write.assert_not_called()

    def test_inactive_or_revoked_after_render_blocks_every_action(self):
        for action in auth.ACTIONS:
            with self.subTest(action=action):
                send = Mock(side_effect=[IDENTITY, auth.ManualAuthorizationError("revoked")])
                actor, write = self.actor(send), Mock()
                self.assertEqual(actor.identity()["role"], "owner")
                with self.assertRaises(auth.ManualAuthorizationError):
                    actor.mutate(action, "nf", write)
                write.assert_not_called()
                self.assertEqual(send.call_args_list[-1].args[2], "/rest/v1/rpc/monitor_manual_begin")

    def test_missing_start_audit_blocks_mutation(self):
        for receipt in ("", None, {"id": EVENT_ID}, "not-a-uuid"):
            send, write = Mock(return_value=receipt), Mock()
            with self.assertRaises(auth.ManualAuthorizationError):
                self.actor(send).mutate("touch", "nf", write)
            write.assert_not_called()

    def test_start_then_write_then_finish_every_manual_operation(self):
        for action in auth.ACTIONS:
            events = []
            def send(base, key, path, payload):
                events.append((path, payload))
                return EVENT_ID if path.endswith("begin") else True
            def write(*args, **kwargs):
                events.append(("write", (args, kwargs)))
                return {"version": 42}
            result = self.actor(send).mutate(action, "nf", write, "nf", extra=True)
            self.assertEqual(result, {"version": 42})
            self.assertEqual(events, [
                ("/rest/v1/rpc/monitor_manual_begin", {"p_action": action, "p_source_key": "nf", "p_token": TOKEN}),
                ("write", (("nf",), {"extra": True})),
                ("/rest/v1/rpc/monitor_manual_finish", {"p_event_id": EVENT_ID, "p_success": True, "p_result_version": 42, "p_token": TOKEN}),
            ])

    def test_store_exception_may_be_partial_and_is_not_masked(self):
        send = Mock(side_effect=[EVENT_ID, True])
        exc = RuntimeError("normalization failed after raw upload")
        write = Mock(side_effect=exc)
        with self.assertRaises(RuntimeError) as caught:
            self.actor(send).mutate("save", "nf", write)
        self.assertIs(caught.exception, exc)
        self.assertEqual(send.call_args_list[-1].args[3],
                         {"p_event_id": EVENT_ID, "p_success": False, "p_result_version": None, "p_token": TOKEN})
        write.assert_called_once()

    def test_finish_failure_returns_success_no_retry_and_warning(self):
        for response in (False, None, auth.ManualAuthorizationError("finish unavailable")):
            send, write, warn = Mock(side_effect=[EVENT_ID, response]), Mock(return_value={"source_version": 7}), Mock()
            actor = self.actor(send, warn)
            self.assertEqual(actor.mutate("backfill", "nf", write), {"source_version": 7})
            write.assert_called_once()
            self.assertEqual(len(actor.audit_warnings), 1)
            self.assertIn("Não repita", actor.audit_warnings[0])
            warn.assert_called_once()
            self.assertEqual(send.call_count, 2)

    def test_owner_manage_denied_by_rpc_no_fallback(self):
        send = Mock(side_effect=auth.ManualAuthorizationError("denied"))
        with self.assertRaises(auth.ManualAuthorizationError):
            self.actor(send).manage("other@setta.test", True)
        self.assertEqual(send.call_args.args[2], "/rest/v1/rpc/monitor_manual_set_permission")
        self.assertEqual(send.call_args.args[3], {"p_login":"other@setta.test", "p_active":True, "p_token":TOKEN})
        self.assertEqual(send.call_count, 1)

    def test_rotation_server_success_revokes_local_token(self):
        send = Mock(return_value=True)
        actor = self.actor(send)
        actor.rotate_password("current", "new-test-password-321")
        send.assert_called_once_with("https://test.supabase.co", "anon", "/rest/v1/rpc/monitor_manual_rotate_password",
            {"p_current_password":"current", "p_new_password":"new-test-password-321", "p_token":TOKEN})
        self.assertEqual(actor._token, "")
        self.assertNotIn("new-test-password-321", str(vars(actor)))

    def test_rotation_failures_never_claim_success(self):
        send = Mock(return_value=False)
        actor = self.actor(send)
        for new in ("short", "é" * 37, "same-same-same-same"):
            with self.assertRaises(auth.ManualAuthorizationError):
                actor.rotate_password("same-same-same-same", new)
        send.assert_not_called()
        with self.assertRaises(auth.ManualAuthorizationError):
            actor.rotate_password("current", "new-test-password-321")
        self.assertEqual(actor._token, TOKEN)

    def test_no_unknown_actions(self):
        send, write = Mock(), Mock()
        with self.assertRaises(auth.ManualAuthorizationError):
            self.actor(send).mutate("delete", "nf", write)
        send.assert_not_called()
        write.assert_not_called()

    def test_logout_clears_local_token_even_network_failure(self):
        send = Mock(side_effect=auth.ManualAuthorizationError("unavailable"))
        actor = self.actor(send)
        actor.log_out()
        with self.assertRaises(auth.ManualAuthorizationError):
            actor.identity()
        self.assertEqual(send.call_count, 1)
        self.assertTrue(send.call_args.args[2].endswith("monitor_manual_logout"))


class GateTests(unittest.TestCase):
    class FakeStreamlit:
        def __init__(self, state):
            self.session_state = state
            self.password_inputs = []
        def caption(self, *args, **kwargs): pass
        def warning(self, *args, **kwargs): pass
        def error(self, *args, **kwargs): pass
        def form(self, *args, **kwargs): return nullcontext()
        def text_input(self, *args, **kwargs):
            if kwargs.get("type") == "password":
                self.password_inputs.append(kwargs)
            return ""
        def form_submit_button(self, *args, **kwargs): return False

    def test_unauthenticated_ui_returns_none(self):
        st = self.FakeStreamlit({})
        with patch.object(auth, "_request_json") as send:
            self.assertIsNone(auth.render_manual_authorization(st, "https://test.supabase.co", "anon"))
        send.assert_not_called()
        self.assertEqual(len(st.password_inputs), 1)

    def test_revoked_or_invalid_session_clears_manual_widgets(self):
        for response in (None, auth.ManualAuthorizationError("revoked")):
            st = self.FakeStreamlit({
                auth.TOKEN_KEY: TOKEN, "central_batch_upload_nf": b"previous upload",
                "central_feed_manual_sources": ["NF"], "_central_batch_done_hashes": {"nf":"old"},
            })
            with patch.object(auth, "_request_json", side_effect=[response]):
                self.assertIsNone(auth.render_manual_authorization(st, "https://test.supabase.co", "anon"))
            self.assertFalse(st.session_state)

    def test_invalid_url_prevents_transport(self):
        with self.assertRaises(auth.ManualAuthorizationError):
            auth._request_json("http://test.supabase.co", "anon", "/auth/v1/token", {"password":"not-for-http"})


class MigrationContractTests(unittest.TestCase):
    def test_private_tables_and_no_public_grants(self):
        sql = (ROOT / "migrations" / "20261230_monitor_manual_auth.sql").read_text().lower()
        self.assertIn("revoke all on schema monitor_manual_private from public, anon, authenticated", sql)
        for table in ("permissions", "audit", "sessions", "login_attempts"):
            self.assertIn(f"alter table monitor_manual_private.{table} enable row level security", sql)
            self.assertIn(f"revoke all on monitor_manual_private.{table} from public, anon, authenticated", sql)
        self.assertIn("pg_catalog.lower(pg_catalog.btrim(u.username)) = 'junior.andrade'", sql)
        self.assertIn("v_count <> 1", sql)
        self.assertIn("public.operahub_auth_user(p_login, p_password)", sql)
        self.assertIn("extensions.digest(p_token, 'sha256')", sql)
        self.assertIn("extensions.gen_random_bytes(32)", sql)
        self.assertIn("s.expires_at > pg_catalog.now()", sql)
        self.assertIn("v_attempts > 10", sql)
        self.assertIn("p.active", sql)
        self.assertIn("p.role = 'owner'", sql)
        self.assertNotIn("raw_user_meta_data", sql)
        self.assertNotIn("@gruposetta.com", sql)
        for signature in ("login(text,text)", "whoami(text)", "begin(text,text,text)", "finish(text,uuid,boolean,bigint)",
                          "set_permission(text,text,boolean)", "list_authorized(text)", "audit_recent(text)", "logout(text)"):
            self.assertIn(f"revoke all on function public.monitor_manual_{signature} from public, anon, authenticated", sql)
            self.assertIn(f"grant execute on function public.monitor_manual_{signature} to anon, authenticated", sql)


if __name__ == "__main__":
    unittest.main()
