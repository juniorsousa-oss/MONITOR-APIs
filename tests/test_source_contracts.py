from datetime import date
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch

from openpyxl import Workbook
from openpyxl.utils import get_column_letter

import data_store as store
from source_contracts import ALL_SOURCES, FIXED, GENERAL, KARDEX_HEADER, KARDEX_KEYS, OPS, TYPED
from report_layout import _RULES


def report(source, *, edit=None, data_edit=None):
    wb = Workbook()
    ws = wb.active
    ws.title = {"for001": "PAINEL", "for022": "Datas esperadas",
                "relatorio_geral": "Geral", "mes_pre_notas": "NotasFiscais-Exportacao"}.get(source, "Exportação")
    if source == "pc":
        ws.title = "1-Parametros"
        ws = wb.create_sheet("2-Pedido de Compras   Autoriz")
    if source in FIXED or source in KARDEX_KEYS:
        line, fields = FIXED.get(source, (2, KARDEX_HEADER))
        header = {letter: alias if alias.startswith("EMPENHO PARA") else alias.split("/")[0]
                  for letter, alias in (entry.split(":", 1) for entry in fields.split("|"))}
        data = {letter: None for letter in header}
        data[next(iter(header))] = "00000001001"
        if source in TYPED:
            data[TYPED[source][0]] = "00000001001"
        for letter, label in header.items():
            if label in {"Produto", "Codigo"} and data[letter] is None:
                data[letter] = "00000012"
        if source in KARDEX_KEYS:
            data.update(K="01/12/2026", L=source.split("_")[1].upper(), M="520", Q=1, S=9)
        elif source == "nf":
            data.update(A=date(2026, 12, 1), B=date(2026, 11, 30))
        elif source == "mes_pre_notas":
            data.update(A=date(2026, 12, 1), C="0001", F="Pré-nota lançada")
    elif source in _RULES:
        line = 5 if source == "for001" else 1
        header = {get_column_letter(pos): aliases[0] for _, aliases, pos in _RULES[source]}
        data = {"A": "00000001001"}
    elif source == "ops":
        line = 2
        letters = ("B", "D", "F", "K", "N", "C", "O")
        header = dict(zip(letters, (aliases.split("/")[0] for aliases in OPS.values())))
        data = dict(zip(letters, ("00000001001", "00000012", 2, "01/12/2026", "123", "RE0", "550")))
    else:
        line = 1
        header = {get_column_letter(i): label for i, label in enumerate((*GENERAL, "Lote"), 1)}
        data = {"A": "00000001001", "B": "00000012", "C": "Descrição", "E": 1, "F": 1}
    header.update(edit or {})
    data.update(data_edit or {})
    for letters, values in ((line, header), (line + 1, data)):
        for col, value in values.items():
            ws[f"{col}{letters}"] = value
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


class SourceContractTest(TestCase):
    def test_every_catalog_source_has_an_explicit_contract(self):
        self.assertEqual(ALL_SOURCES, {row["key"] for row in store.SOURCE_CATALOG})

    def test_every_source_accepts_its_own_layout(self):
        for key in sorted(ALL_SOURCES):
            with self.subTest(key=key):
                _, n = store.build_normalized_source(
                    key, "base.xlsx", report(key), strict_layout=True, validate_only=True,
                )
                self.assertGreater(n, 0)

    def test_wrong_files_never_prepare_a_write_for_any_source(self):
        invalid = Workbook()
        invalid.active.append(["Arquivo trocado"])
        f = BytesIO()
        invalid.save(f)
        for key in sorted(ALL_SOURCES):
            with self.subTest(key=key), patch.object(store, "central_api_call") as call:
                with self.assertRaises(ValueError):
                    store.save_report(key, "base.xlsx", f.getvalue())
                call.assert_not_called()

    def test_layout_and_data_mismatches_block_before_publish(self):
        cases = [
            ("analitico", {"H": "VALOR EM ESTOQUE", "K": "SALDO EM ESTOQUE"}, {}),
            ("pc", {"M": "Emissao", "K": "Entrega"}, {}),
            ("nf", {"AE": "ARMAZEM", "AF": "TES"}, {}),
            ("kardex_s2", {"Q": "SAIDAS QUANTIDADE", "W": "ENTRADAS QUANTIDADE"}, {}),
            ("kardex_s2", {}, {"L": "E2"}),
            ("kardex_s2", {}, {"W": "material"}),
            ("ops", {"D": "Observações"}, {}),
            ("ops", {}, {"F": "Material em vez de quantidade"}),
            ("for022", {}, {"T": "em vez de data"}),
            ("h001", {}, {"L": "texto"}),
            ("mes_pre_notas", {}, {"F": "Recebida"}),
        ]
        for key, headers, values in cases:
            with self.subTest(key=key, headers=headers, values=values):
                with patch.object(store, "central_api_call") as call:
                    with self.assertRaises(ValueError):
                        store.save_report(key, "base.xlsx", report(key, edit=headers, data_edit=values))
                call.assert_not_called()

    def test_no_generic_upload_for_unknown_sources(self):
        with patch.object(store, "central_api_call") as call:
            with self.assertRaisesRegex(ValueError, "fonte sem contrato"):
                store.save_report("nova_fonte", "base.xlsx", report("ops"))
        call.assert_not_called()

    def test_exact_excel_generated_by_mes_api_is_accepted(self):
        from mes_general_report_sync import preparar_carga_mes
        from test_mes_general_report_sync import registro
        result = preparar_carga_mes([registro(Batch="000001")], referencia=1)
        _, count = store.build_normalized_source(
            "relatorio_geral", "Geral.xlsx", result["arquivo"], strict_layout=True, validate_only=True,
        )
        self.assertGreater(count, 1)

    def test_manual_batch_disables_button_if_one_source_fails(self):
        import ast
        import hashlib
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        from report_layout import PLANNING_EXTENSIONS, PLANNING_SHEETS

        tree = ast.parse(Path(__file__).resolve().parents[1].joinpath("streamlit_app.py").read_text())
        feed = next(node for node in tree.body if getattr(node, "name", None) == "_render_manual_feeding")
        ui = MagicMock()
        ui.session_state = {}
        ui.multiselect.return_value = ["ANALÍTICO · ERP", "NF · ERP"]
        test_files = [
            report("analitico", edit={"H": "VALOR EM ESTOQUE", "K": "SALDO EM ESTOQUE"}),
            report("nf"),
        ]
        ui.file_uploader.side_effect = [
            SimpleNamespace(name=f"{i}.xlsx", getvalue=lambda raw=raw: raw)
            for i, raw in enumerate(test_files)
        ]
        ui.button.return_value = False
        scope = dict(st=ui, section_band=MagicMock(), store=store, hashlib=hashlib,
                     PLANNING_EXTENSIONS=PLANNING_EXTENSIONS, PLANNING_SHEETS=PLANNING_SHEETS)
        exec(compile(ast.Module(body=[feed], type_ignores=[]), "<alimentacao>", "exec"), scope)
        actor = MagicMock()
        with patch.object(store, "central_api_call") as call:
            scope["_render_manual_feeding"]([
                dict(source_key="analitico", name="ANALÍTICO", source_system="ERP"),
                dict(source_key="nf", name="NF", source_system="ERP"),
            ], actor)
        actor.mutate.assert_not_called()
        self.assertTrue(ui.button.call_args.kwargs["disabled"])
        self.assertIn('H: "SALDO EM ESTOQUE" está em K', ui.error.call_args.args[0])
        call.assert_not_called()
