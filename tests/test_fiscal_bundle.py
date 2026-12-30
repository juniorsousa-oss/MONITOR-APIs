"""Classificação pelo conteúdo e roteamento independente da carga fiscal."""
from __future__ import annotations

import io
import unittest
import zipfile
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from xml.sax.saxutils import escape
from openpyxl.utils import column_index_from_string

import fiscal_bundle as bundle
import pre_notes_xml as view
from source_contracts import FIXED

NFE = "http://www.portalfiscal.inf.br/nfe"
CTE = "http://www.portalfiscal.inf.br/cte"
SS = "urn:schemas-microsoft-com:office:spreadsheet"


def upload(name, raw):
    return SimpleNamespace(name=name, size=len(raw), getvalue=lambda: raw)


def key(model, serial=1):
    return "0" * 20 + model + str(serial).zfill(22)


def fiscal(kind="NFe", serial=1, encoding="utf-8"):
    doc, ns, inf, model, wrapper = (
        ("NFe", NFE, "infNFe", "55", "nfeProc")
        if kind == "NFe" else ("CTe", CTE, "infCte", "57", "cteProc")
    )
    return (f'<?xml version="1.0" encoding="{encoding}"?>'
            f'<{wrapper} xmlns="{ns}"><{doc}><{inf} Id="{doc}{key(model,serial)}"/>'
            f'</{doc}></{wrapper}>').encode(encoding)


def workbook_xml(value="A"):
    return (f'<Workbook xmlns="{SS}"><Worksheet><Table><Row><Cell>'
            f'<Data>{value}</Data></Cell></Row></Table></Worksheet></Workbook>').encode()


def spreadsheet(source_key):
    # Minimal genuine XLSX package; no filesystem temp files required by the fixture.
    header_row, spec = FIXED[source_key]
    cells = []
    for entry in spec.split("|"):
        letter, value = entry.split(":", 1)
        cells.append(f'<c r="{letter}{header_row}" t="inlineStr"><is><t>{escape(value.split("/")[0])}</t></is></c>')
    title = '<row r="1"><c r="A1" t="inlineStr"><is><t>Título</t></is></c></row>' if header_row == 2 else ""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("[Content_Types].xml", """<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>""")
        archive.writestr("_rels/.rels", """<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>""")
        archive.writestr("xl/workbook.xml", """<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Exportação" sheetId="1" r:id="rId1"/></sheets></workbook>""")
        archive.writestr("xl/_rels/workbook.xml.rels", """<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>""")
        archive.writestr("xl/worksheets/sheet1.xml", f'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>{title}<row r="{header_row}">{"".join(cells)}</row></sheetData></worksheet>')
    return out.getvalue()


def zip_bytes(entries):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, raw in entries:
            archive.writestr(name, raw)
    return out.getvalue()


class ClassificationTests(unittest.TestCase):
    def test_mixed_xml_names_do_not_affect_destination(self):
        report = workbook_xml()
        nf = fiscal()
        ct = fiscal("CTe")
        result = bundle.classify_bundle([
            upload("nfiscal.xml", report),
            upload("stsup01.xml", nf),
            upload("relatorio-alheio.xml", ct),
        ])
        self.assertEqual(result.report, ("nfiscal.xml", report))
        self.assertEqual(result.fiscal, [("stsup01.xml", nf), ("relatorio-alheio.xml", ct)])
        self.assertEqual(result.records, [])

    def test_spreadsheetml_bom_and_fiscal_utf16_are_recognized(self):
        raw = ('<?xml version="1.0" encoding="utf-16"?>'
               f'<ss:Workbook xmlns:ss="{SS}"/>').encode("utf-16")
        self.assertEqual(bundle.classify_file("sem-nome.xml", raw)[0], "STSUP01")
        doc = fiscal("CTe", encoding="utf-16")
        self.assertEqual(bundle.classify_file("sem-nome.xml", doc)[0], "CT-e")
        self.assertEqual(view._fiscal_key(doc), key("57"))

    def test_unknown_fake_unsafe_or_incomplete_xml_never_enters_fiscal(self):
        cases = [
            b"<html>not a report</html>",
            b"<NFe><infNFe/></NFe>",
            f'<NFe xmlns="{NFE}"><infNFe Id="NFe{key("57")}"/></NFe>'.encode(),
            f'<NFe xmlns="http://example.invalid"><infNFe Id="NFe{key("55")}"/></NFe>'.encode(),
            f'<!DOCTYPE NFe [<!ENTITY x "unsafe">]><NFe xmlns="{NFE}">&x;</NFe>'.encode(),
            f'<NFe xmlns="{NFE}"><infNFe Id="NFe{key("55")}">'.encode(),
        ]
        for raw in cases:
            with self.subTest(raw=raw[:80]):
                result = bundle.classify_bundle([upload("stsup01.xml", raw)])
                self.assertIsNone(result.report)
                self.assertFalse(result.fiscal)
                self.assertEqual(result.records[0]["RESULTADO"], "INVÁLIDO")

    def test_unexpected_reader_failure_does_not_abort_other_files(self):
        raw = b'<?xml version="1.0" encoding="unknown-encoding"?><NFe/>'
        result = bundle.classify_bundle([upload("invalido.xml", raw), upload("ok.xml", fiscal())])
        self.assertEqual(result.records[0]["RESULTADO"], "INVÁLIDO")
        self.assertEqual(len(result.fiscal), 1)
        with patch.object(bundle, "_spreadsheet_headers", side_effect=RuntimeError("malformed")):
            result = bundle.classify_bundle([upload("erro.csv", b"x"), upload("ok.xml", fiscal())])
        self.assertEqual(result.records[0]["RESULTADO"], "INVÁLIDO")
        self.assertEqual(len(result.fiscal), 1)

    def test_zip_deduplicates_contents_and_rejects_traversal(self):
        report = workbook_xml()
        nf = fiscal()
        ct = fiscal("CTe")
        result = bundle.classify_bundle([
            upload("documento.xml", nf),
            upload("arquivos.zip", zip_bytes([
                ("pasta/qualquer.xml", report), ("pasta/copia.xml", nf),
                ("pasta/cte.xml", ct), ("../fora.xml", fiscal(serial=3)),
                ("auxiliar.txt", b"ignore"),
            ]))
        ])
        self.assertEqual(result.report[1], report)
        self.assertEqual(result.fiscal, [("documento.xml", nf), ("cte.xml", ct)])
        self.assertCountEqual([r["RESULTADO"] for r in result.records], ["DUPLICADO", "INVÁLIDO"])

    def test_two_distinct_reports_block_only_report(self):
        nf = fiscal()
        result = bundle.classify_bundle([
            upload("um.xml", workbook_xml("1")),
            upload("outra-data.xml", workbook_xml("2")),
            upload("nota.xml", nf),
        ])
        self.assertIsNone(result.report)
        self.assertEqual(result.fiscal, [("nota.xml", nf)])
        self.assertEqual([r["RESULTADO"] for r in result.records], ["CONFLITO", "CONFLITO"])

    def test_duplicate_report_does_not_create_conflict(self):
        raw = workbook_xml()
        result = bundle.classify_bundle([upload("a.xml", raw), upload("b.xml", raw)])
        self.assertEqual(result.report, ("a.xml", raw))
        self.assertEqual(result.records[0]["RESULTADO"], "DUPLICADO")

    def test_wrong_excel_does_not_block_right_report_or_fiscal_xml(self):
        # MES permanece no card próprio; um Excel de outra origem não é STSUP01.
        result = bundle.classify_bundle([
            upload("mes.xlsx", spreadsheet("mes_pre_notas")),
            upload("protheus.xlsx", spreadsheet("nf")),
            upload("nota.xml", fiscal()),
        ])
        self.assertEqual(result.report[0], "protheus.xlsx")
        self.assertEqual(len(result.fiscal), 1)
        self.assertEqual(result.records[0]["RESULTADO"], "INVÁLIDO")

    def test_existing_csv_format_with_bom_is_recognized(self):
        header = [""] * 32
        for entry in FIXED["nf"][1].split("|"):
            letter, value = entry.split(":", 1)
            header[column_index_from_string(letter) - 1] = value.split("/")[0]
        data = ("Título\n" + ";".join(header) + "\n").encode("utf-8-sig")
        self.assertEqual(bundle.classify_file("qualquer.csv", data)[0], "STSUP01")

    def test_workbook_xml_size_not_subject_to_four_mb_fiscal_limit(self):
        report = workbook_xml() + b" " * 1024
        nf = fiscal() + b" " * 1024
        with patch.object(bundle, "MAX_XML", 1000):
            result = bundle.classify_bundle([upload("relatorio.xml", report), upload("nota.xml", nf)])
        self.assertEqual(result.report[1], report)
        self.assertFalse(result.fiscal)
        self.assertEqual(result.records[0]["RESULTADO"], "INVÁLIDO")

    def test_global_limit_fails_closed(self):
        with patch.object(bundle, "MAX_FILES", 1):
            result = bundle.classify_bundle([upload("rel.xml", workbook_xml()), upload("nf.xml", fiscal())])
        self.assertTrue(result.blocked)
        self.assertIsNone(result.report)
        self.assertFalse(result.fiscal)

    def test_zip_expansion_limit_and_suspicious_ratio(self):
        z = zip_bytes([("too.xml", workbook_xml() + b" " * 2_000_000)])
        result = bundle.classify_bundle([upload("lote.zip", z)])
        self.assertIsNone(result.report)
        self.assertEqual(result.records[0]["RESULTADO"], "INVÁLIDO")
        with patch.object(bundle, "MAX_TOTAL_EXPANDED", 10):
            result = bundle.classify_bundle([upload("lote.zip", zip_bytes([("nf.xml", fiscal())]))])
        self.assertTrue(result.blocked)


class RouteTests(unittest.TestCase):
    def test_mixed_route_never_sends_workbook_to_acervo(self):
        raw, nf, ct = workbook_xml(), fiscal(), fiscal("CTe")
        data = [upload("nota.xml", raw), upload("stsup01.xml", nf), upload("cte.xml", ct)]
        with patch.object(view, "st", MagicMock()), patch.object(view.store, "save_public_nf_report", return_value="v42") as save, patch.object(view, "_make_report_from_files", return_value=view.pd.DataFrame([{"ARQUIVO":"stsup01.xml","RESULTADO":"INCLUIDO","INFORMAÇÃO":"chave"}])) as ingest:
            result = view._publish_bundle(data, [{"source_key":"nf"}])
        save.assert_called_once_with("nf", "nota.xml", raw)
        ingest.assert_called_once_with([("stsup01.xml", nf), ("cte.xml", ct)])
        self.assertCountEqual(result["DESTINO"], ["STSUP01", "Acervo XML"])

    def test_report_failure_still_ingests_fiscal_and_keeps_receipt(self):
        data = [upload("rel.xml", workbook_xml()), upload("nota.xml", fiscal())]
        with patch.object(view, "st", MagicMock()), patch.object(view.store, "save_public_nf_report", side_effect=ValueError("layout")), patch.object(view, "_make_report_from_files", return_value=view.pd.DataFrame([{"ARQUIVO":"nota.xml","RESULTADO":"INCLUIDO","INFORMAÇÃO":"chave"}])) as ingest:
            result = view._publish_bundle(data, [{"source_key":"nf"}]).to_dict("records")
        ingest.assert_called_once()
        self.assertEqual(result[0]["RESULTADO"], "ERRO")
        self.assertIn("layout", result[0]["INFORMAÇÃO"])
        self.assertEqual(result[1]["RESULTADO"], "INCLUIDO")

    def test_conflicting_reports_never_touch_nf_but_ingest_valid_docs(self):
        data = [upload("a.xml", workbook_xml("a")), upload("b.xml", workbook_xml("b")), upload("nota.xml", fiscal())]
        with patch.object(view, "st", MagicMock()), patch.object(view.store, "save_public_nf_report") as save, patch.object(view, "_make_report_from_files", return_value=view.pd.DataFrame()) as ingest:
            view._publish_bundle(data, [{"source_key":"nf"}])
        save.assert_not_called()
        ingest.assert_called_once()

    def test_limit_does_not_call_any_writing_route(self):
        with patch.object(bundle, "MAX_FILES", 0), patch.object(view.store, "save_public_nf_report") as save, patch.object(view, "_make_report_from_files") as ingest:
            result = view._publish_bundle([upload("a.xml", workbook_xml())], [{"source_key":"nf"}])
        save.assert_not_called()
        ingest.assert_not_called()
        self.assertEqual(result.iloc[0]["RESULTADO"], "INVÁLIDO")

    def test_one_compact_card_has_single_multifile_uploader_and_both_timestamps(self):
        st = MagicMock()
        st.session_state = {}
        info, upload_col = MagicMock(), MagicMock()
        st.columns.return_value = info, upload_col
        st.form_submit_button.return_value = False
        with patch.object(view, "st", st), patch.object(view, "_last_xml_check", return_value="2026-12-30T15:01:00Z"):
            view.render_fiscal_bundle([{"source_key":"nf","last_received_at":"2026-12-30T15:00:00Z"}])
        st.container.assert_called_once()
        st.file_uploader.assert_called_once()
        self.assertTrue(st.file_uploader.call_args.kwargs["accept_multiple_files"])
        self.assertEqual(st.form_submit_button.call_count, 1)
        self.assertEqual(info.caption.call_count, 2)
        self.assertIn("30/12/2026 12:00:00", str(info.caption.call_args_list[0]))
        self.assertIn("30/12/2026 12:01:00", str(info.caption.call_args_list[1]))


if __name__ == "__main__":
    unittest.main()
