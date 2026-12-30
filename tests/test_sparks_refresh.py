import ast
import unittest
from pathlib import Path
from unittest.mock import patch

import sparks_refresh

ROOT = Path(__file__).resolve().parents[1]


class SparksRefreshTests(unittest.TestCase):
    def test_three_sources_use_only_public_queue(self):
        for source in sparks_refresh.SOURCE_KEYS:
            with self.subTest(source=source), patch("sparks_refresh._post_queue") as send:
                send.return_value = {"result": "queued"}
                self.assertEqual(sparks_refresh.request_update(source, "https://example.test/", "anon"), "queued")
                send.assert_called_once_with(
                    "https://example.test/functions/v1/setta-sparks-public-refresh",
                    {"apikey": "anon", "Authorization": "Bearer anon"},
                    source,
                )

    @patch("sparks_refresh._post_queue")
    def test_unknown_source_and_empty_config_do_not_call_queue(self, send):
        self.assertEqual(sparks_refresh.request_update("analitico", "x", "anon"), "unsupported")
        self.assertEqual(sparks_refresh.request_update("pmp", "x", ""), "unavailable")
        send.assert_not_called()

    @patch("sparks_refresh._post_queue")
    def test_only_known_receipts_count_and_no_retry(self, send):
        for result in ("already_active", "cooldown", "limit", "busy"):
            send.return_value = {"result": result}
            self.assertEqual(sparks_refresh.request_update("pmp", "x", "anon"), result)
        send.return_value = {"result": ["queued"]}
        self.assertEqual(sparks_refresh.request_update("pmp", "x", "anon"), "unavailable")
        send.reset_mock(side_effect=True)
        send.side_effect = TimeoutError
        self.assertEqual(sparks_refresh.request_update("pmp", "x", "anon"), "unavailable")
        send.assert_called_once()

    def test_ui_preserves_manual_and_pre_note_fallback(self):
        tree = ast.parse((ROOT / "streamlit_app.py").read_text())
        funcs = {node.name: ast.unparse(node) for node in tree.body if isinstance(node, ast.FunctionDef)}
        feeding = funcs["_render_manual_feeding"]
        self.assertIn("list(source_map)", feeding)
        self.assertIn("Última conferência:", funcs["_render_pre_notes_report"])
        self.assertNotIn("Exporte Conferência", funcs["_render_pre_notes_report"])
        self.assertIn("publish_manual_mes_upload", funcs["_render_pre_notes_report"])
        helper = (ROOT / "mes_nf_report.py").read_text(encoding="utf-8")
        self.assertIn("PUBLICADO_PRE_NOTAS_LEGADO", helper)
        self.assertIn("save_public_nf_report", helper)
        self.assertIn("'mes_pre_notas'", feeding)
        self.assertIn("'xlsx'", feeding)
        public_ui = funcs["_render_api_sources"]
        self.assertIn("central_api_feed_compact", public_ui)
        self.assertIn("request_update(", public_ui)
        self.assertNotIn("text_input(", public_ui)
        self.assertNotIn("get_client(", public_ui)
        self.assertNotIn("SERVICE_ROLE", public_ui)
        self.assertIn("source_keys={'relatorio_geral', 'pmp', 'mes_pre_notas'}", funcs["_render_api_view"])
        self.assertNotIn("_render_api_sources(", funcs["_render_pre_notes_view"])
        self.assertIn("_render_manual_feeding(store.list_sources(), actor)", funcs["render_database"])



if __name__ == "__main__":
    unittest.main()
