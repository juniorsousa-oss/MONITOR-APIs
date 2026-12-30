"""Regressões da navegação e das fronteiras de escrita do Banco de Dados."""
from __future__ import annotations

import ast
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, MagicMock

import sparks_refresh

ROOT = Path(__file__).resolve().parents[1]
TREE = ast.parse((ROOT / "streamlit_app.py").read_text(encoding="utf-8"))
FUNCS = {node.name: node for node in TREE.body if isinstance(node, ast.FunctionDef)}


def load_functions(names, **variables):
    """Executa as funções reais sem montar o Streamlit ou chamar APIs reais."""
    scope = dict(variables)
    nodes = [FUNCS[name] for name in names]
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(ROOT / "streamlit_app.py"), "exec"), scope)
    return scope


def sources():
    return [{"source_key": key, "name": label, "version": 1}
            for key, label in sparks_refresh.SOURCES]


class DatabaseNavigationTests(unittest.TestCase):
    def test_each_view_runs_only_its_own_renderer(self):
        routes = {
            "APIs": "_render_api_view",
            "PRÉ-NOTAS": "_render_pre_notes_view",
            "ENVIO MANUAL": "_render_manual_feeding",
            "CONSULTAS": "_render_data_consultations",
            "MANUTENÇÃO": "_render_database_maintenance",
        }
        data = sources()
        for view, expected in routes.items():
            with self.subTest(view=view):
                renderers = {name: Mock() for name in routes.values()}
                st = SimpleNamespace(segmented_control=Mock(return_value=view))
                actor = Mock()
                gate = Mock(return_value=actor)
                scope = load_functions(
                    ["render_database"], st=st,
                    store=SimpleNamespace(list_sources=Mock(return_value=data),
                                          CENTRAL_SUPABASE_URL="https://example.test",
                                          CENTRAL_SUPABASE_ANON_KEY="test"),
                    render_header=Mock(), render_manual_authorization=gate, **renderers,
                )
                scope["render_database"]()
                for name, renderer in renderers.items():
                    if name == expected:
                        if view == "ENVIO MANUAL":
                            renderer.assert_called_once_with(data, actor)
                        else:
                            renderer.assert_called_once_with(data)
                    else:
                        renderer.assert_not_called()
                if view == "ENVIO MANUAL":
                    gate.assert_called_once_with(st, "https://example.test", "test")
                else:
                    gate.assert_not_called()

    def test_unauthorized_manual_view_never_renders_upload_controls(self):
        renderer = Mock()
        st = MagicMock()
        st.segmented_control.return_value = "ENVIO MANUAL"
        gate = Mock(return_value=None)
        scope = load_functions(
            ["render_database"], st=st, render_header=Mock(), render_manual_authorization=gate,
            store=SimpleNamespace(list_sources=Mock(return_value=sources()),
                                  CENTRAL_SUPABASE_URL="https://example.test", CENTRAL_SUPABASE_ANON_KEY="test"),
            _render_manual_feeding=renderer,
        )
        scope["render_database"]()
        gate.assert_called_once_with(st, "https://example.test", "test")
        renderer.assert_not_called()
        st.file_uploader.assert_not_called()
        st.button.assert_not_called()

    def test_manual_mutations_are_all_wrapped_in_actor_authorization(self):
        manual = FUNCS["_render_manual_feeding"]
        mutations = {"touch_source": "touch", "backfill_normalized_source": "backfill", "save_report": "save"}
        writes = []
        for node in ast.walk(manual):
            if isinstance(node, ast.Call):
                call = ast.unparse(node.func)
                self.assertNotIn(call, {"store." + k for k in mutations}, "Escrita manual sem autorização")
                if call == "actor.mutate":
                    self.assertIsInstance(node.args[0], ast.Constant)
                    func = ast.unparse(node.args[2])
                    self.assertIn(func.removeprefix("store."), mutations)
                    self.assertEqual(node.args[0].value, mutations[func.removeprefix("store.")])
                    writes.append(node.args[0].value)
        self.assertCountEqual(writes, mutations.values())

    def test_apis_and_pre_notes_are_disjoint_and_preserve_direct_mes_action(self):
        data = sources()
        st = MagicMock()
        render = Mock()
        queue = Mock()
        scope = load_functions(
            ["_render_api_view", "_render_pre_notes_view"],
            st=st, section_band=Mock(), _render_api_sources=queue,
            _render_general_source_card=render,
            source_card=Mock(), _source_labels=Mock(side_effect=lambda x: x),
        )
        scope["_render_api_view"](data)
        queue.assert_called_once_with(data, source_keys={"relatorio_geral", "pmp"})
        render.assert_called_once_with(data[1], allow_reprocess=True)
        queue.reset_mock()
        render.reset_mock()
        scope["_render_pre_notes_view"](data)
        queue.assert_called_once_with(data, source_keys={"mes_pre_notas"})
        render.assert_not_called()

    def test_queue_only_runs_for_clicked_source_and_receipts_stay_in_their_view(self):
        st = MagicMock()
        st.session_state = {}
        st.container.return_value = nullcontext()
        buttons = []
        clicked = {"mes_pre_notas"}
        queue = Mock(return_value="queued")

        def columns(*args, **kwargs):
            action = Mock()
            def button(label, *, key, disabled, **kwargs):
                buttons.append(key)
                return not disabled and key.rsplit("central_sparks_public_", 1)[-1] in clicked
            action.button.side_effect = button
            return Mock(), Mock(), action

        st.columns.side_effect = columns
        store = SimpleNamespace(
            format_dt=Mock(return_value="—"),
            CENTRAL_SUPABASE_URL="https://example.test",
            CENTRAL_SUPABASE_ANON_KEY="test",
        )
        scope = load_functions(["_render_api_sources"], st=st, store=store,
                               sparks_refresh=SimpleNamespace(SOURCES=sparks_refresh.SOURCES, request_update=queue))
        render = scope["_render_api_sources"]
        render(sources(), source_keys={"relatorio_geral", "pmp"})
        self.assertEqual(buttons, ["central_sparks_public_relatorio_geral", "central_sparks_public_pmp"])
        queue.assert_not_called()
        buttons.clear()
        render(sources(), source_keys={"mes_pre_notas"})
        self.assertEqual(buttons, ["central_sparks_public_mes_pre_notas"])
        queue.assert_called_once_with("mes_pre_notas", "https://example.test", "test")
        st.success.assert_called_once()
        self.assertIn("Pré-notas MES", st.success.call_args.args[0])
        clicked.clear()
        st.success.reset_mock()
        queue.reset_mock()
        render(sources(), source_keys={"relatorio_geral", "pmp"})
        st.success.assert_not_called()
        queue.assert_not_called()
        render(sources(), source_keys={"mes_pre_notas"})
        st.success.assert_called_once()
        queue.assert_not_called()

    def test_legacy_receipt_is_preserved_in_matching_view(self):
        st = MagicMock()
        st.session_state = {"_central_sparks_public_receipt": ("Pré-notas MES", "queued")}
        st.container.return_value = nullcontext()
        action = Mock()
        action.button.return_value = False
        st.columns.return_value = Mock(), Mock(), action
        queue = Mock()
        scope = load_functions(
            ["_render_api_sources"], st=st,
            store=SimpleNamespace(format_dt=Mock(return_value="—"),
                                  CENTRAL_SUPABASE_URL="https://example.test", CENTRAL_SUPABASE_ANON_KEY="test"),
            sparks_refresh=SimpleNamespace(SOURCES=sparks_refresh.SOURCES, request_update=queue),
        )
        render = scope["_render_api_sources"]
        render(sources(), source_keys={"relatorio_geral", "pmp"})
        st.success.assert_not_called()
        self.assertNotIn("_central_sparks_public_receipt", st.session_state)
        self.assertEqual(st.session_state["_central_sparks_public_receipts"], {"mes_pre_notas": "queued"})
        render(sources(), source_keys={"mes_pre_notas"})
        st.success.assert_called_once()
        queue.assert_not_called()

    def test_consultation_card_never_invokes_or_schedules_mes_action(self):
        st = MagicMock()
        st.session_state = {}
        st.container.return_value = nullcontext()
        guard = Mock()
        poll = Mock()
        scope = load_functions(
            ["_render_mes_report_card"], st=st, _mes_manual_guard=guard,
            _mes_await_derived=poll,
            ui_components=SimpleNamespace(esc=str, mes_source_display=Mock(return_value={
                "health": "ONLINE", "mode": "API", "badge": "API CONFIGURADA",
                "connected": True, "published": True,
            })),
            estado_relatorio_tratado=Mock(return_value=("PROCESSANDO", 1)),
        )
        scope["_render_mes_report_card"]({"version": 2}, {}, {}, allow_reprocess=False)
        st.markdown.assert_called_once()
        st.warning.assert_called_once()
        st.button.assert_not_called()
        guard.assert_not_called()
        poll.assert_not_called()
        self.assertEqual(st.session_state, {})

    def test_consultations_only_list_sources_and_bases_and_select_read_only_card(self):
        source = ast.unparse(FUNCS["_render_data_consultations"])
        self.assertIn("['Fontes', 'Bases derivadas']", source)
        self.assertIn("_render_general_source_card(selected, allow_reprocess=False)", source)
        for forbidden in ("st.button(", "file_uploader(", "save_report(", "source_touch",
                          "backfill_normalized_source(", "request_update(", "_render_database_maintenance("):
            self.assertNotIn(forbidden, source)


if __name__ == "__main__":
    unittest.main()
