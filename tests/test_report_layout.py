from io import BytesIO
import unittest
from unittest.mock import patch

from openpyxl import Workbook

import data_store
from report_layout import validate_planning_upload


HEAD_022 = {1: "OP", 20: " separação ", 21: "MONTAGEM_INICIO", 22: "MONTAGEM_FIM"}
HEAD_001 = {1: "ORDEM PRODUÇÃO", 13: "DATA - CLIENTE", 14: "DT MRP", 15: "CONDIÇÃO"}


def workbook(sheet, row, headers):
    book = Workbook()
    book.active.title = "Capa"
    ws = book.create_sheet(sheet)
    for i, label in headers.items():
        ws.cell(row, i, label)
    ws.cell(row + 1, 1, "00000001001")
    f = BytesIO()
    book.save(f)
    return f.getvalue()


class ReportLayoutTest(unittest.TestCase):
    def test_valid_workbooks_preview_and_normalization(self):
        for source, sheet, row, headers in (
            ("for001", "PAINEL", 5, HEAD_001),
            ("for022", "Datas esperadas", 1, HEAD_022),
        ):
            with self.subTest(source=source):
                raw = workbook(sheet, row, headers)
                validate_planning_upload(source, "relatorio.xlsx", raw)
                payload, rows = data_store.build_normalized_source(source, "relatorio.xlsx", raw)
                self.assertTrue(payload)
                self.assertGreater(rows, 0)

    def test_swapped_separation_and_assembly_dates_rejected_before_upload(self):
        raw = workbook("Datas esperadas", 1, {**HEAD_022, 20: "MONTAGEM_FIM", 22: "separação"})
        pattern = 'SEPARAÇÃO" está em V, mas deve estar em T'
        with self.assertRaisesRegex(ValueError, pattern):
            validate_planning_upload("for022", "relatorio.xlsx", raw)
        with patch("data_store.central_api_call") as api, patch("data_store.central_client") as storage:
            with self.assertRaisesRegex(ValueError, pattern):
                data_store.save_report("for022", "relatorio.xlsx", raw)
        api.assert_not_called()
        storage.assert_not_called()

    def test_missing_assembly_end_rejected(self):
        raw = workbook("Datas esperadas", 1, {**HEAD_022, 22: "OUTRA DATA"})
        with self.assertRaisesRegex(ValueError, 'falta "MONTAGEM_FIM"'):
            validate_planning_upload("for022", "relatorio.xlsx", raw)

    def test_duplicate_by_supported_alias_rejected(self):
        raw = workbook("Datas esperadas", 1, {**HEAD_022, 23: "DATA DE SEPARAÇÃO"})
        with self.assertRaisesRegex(ValueError, 'duplicado nas colunas T, W'):
            validate_planning_upload("for022", "relatorio.xlsm", raw)

    def test_shifted_master_plan_rejected(self):
        raw = workbook("PAINEL", 5, {**HEAD_001, 13: "OBSERVAÇÃO", 16: "DATA - CLIENTE"})
        with self.assertRaisesRegex(ValueError, 'DATA - CLIENTE" está em P, mas deve estar em M'):
            validate_planning_upload("for001", "relatorio.xlsx", raw)
        with patch("data_store.central_api_call") as api:
            with self.assertRaisesRegex(ValueError, 'DATA - CLIENTE" está em P, mas deve estar em M'):
                data_store.save_report("for001", "relatorio.xlsx", raw)
        api.assert_not_called()

    def test_wrong_report_wrong_row_or_corruption_rejected(self):
        with self.assertRaisesRegex(ValueError, 'falta a aba obrigatória "PAINEL"'):
            validate_planning_upload("for001", "relatorio.xlsx", workbook("Datas esperadas", 1, HEAD_022))
        with self.assertRaisesRegex(ValueError, 'linha 5:'):
            validate_planning_upload("for001", "relatorio.xlsx", workbook("PAINEL", 4, HEAD_001))
        with self.assertRaisesRegex(ValueError, 'não é uma planilha Excel legível'):
            validate_planning_upload("for001", "relatorio.xlsx", b"nope")
        with self.assertRaisesRegex(ValueError, 'use a planilha Excel original'):
            data_store.build_normalized_source("for001", "relatorio.csv", b"OP,DATA MRP\n")
