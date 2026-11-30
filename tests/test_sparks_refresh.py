import ast
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import sparks_refresh

ROOT = Path(__file__).resolve().parents[1]
FAKE_PIN = "073492385612"


class SparksRefreshTests(unittest.TestCase):
    def setUp(self):
        self.client = MagicMock()
        self.client.rpc.return_value.execute.return_value = SimpleNamespace(
            data=[{"result": "queued", "request_id": "stub"}]
        )

    def test_sends_one_allowed_source_without_sending_the_pin(self):
        for source in sparks_refresh.SOURCE_KEYS:
            with self.subTest(source=source):
                result = sparks_refresh.enqueue(self.client, source, FAKE_PIN, FAKE_PIN)
                self.assertEqual(result["result"], "queued")
                self.client.rpc.assert_called_with("setta_sparks_enqueue_refresh",
                    {"p_source": source, "p_pin_ok": True})
                self.assertNotIn(FAKE_PIN, repr(self.client.rpc.call_args))

    def test_invalid_pin_is_rejected_without_recording_secret(self):
        self.client.rpc.return_value.execute.return_value.data = [{"result": "invalid_pin"}]
        result = sparks_refresh.enqueue(self.client, "pmp", "0" * 12, FAKE_PIN)
        self.assertEqual(result["result"], "invalid_pin")
        self.client.rpc.assert_called_once_with("setta_sparks_enqueue_refresh",
            {"p_source": "pmp", "p_pin_ok": False})

    def test_disallowed_source_and_missing_configuration_never_call_rpc(self):
        self.assertEqual(sparks_refresh.enqueue(self.client, "analitico", FAKE_PIN, FAKE_PIN)["result"],
                         "unsupported")
        self.assertEqual(sparks_refresh.enqueue(self.client, "pmp", "1234", "1234")["result"],
                         "unavailable")
        self.client.rpc.assert_not_called()

    def test_bad_receipt_is_not_reported_as_success(self):
        self.client.rpc.return_value.execute.return_value.data = []
        with self.assertRaises(RuntimeError):
            sparks_refresh.enqueue(self.client, "pmp", FAKE_PIN, FAKE_PIN)

    def test_ui_preserves_manual_and_pre_note_fallback(self):
        tree = ast.parse((ROOT / "streamlit_app.py").read_text())
        funcs = {node.name: ast.unparse(node) for node in tree.body if isinstance(node, ast.FunctionDef)}
        self.assertIn("['APIs', 'ENVIO MANUAL']", funcs["_render_feeding"])
        self.assertIn("Envio de contingência", funcs["_render_feeding"])
        self.assertIn('enter_to_submit=False', funcs["_render_api_sources"])
        self.assertIn('clear_on_submit=True', funcs["_render_api_sources"])


if __name__ == "__main__":
    unittest.main()
