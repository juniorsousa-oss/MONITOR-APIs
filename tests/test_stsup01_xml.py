import hashlib
import io
import gzip
import json
from datetime import datetime
import unittest
from unittest.mock import patch
from xml.sax.saxutils import escape

from openpyxl import load_workbook
from openpyxl.cell import WriteOnlyCell
import data_store as store
import stsup01_xml
from stsup01_xml import convert_stsup01_xml

HEAD = "DIGITACAO|EMISSSAO|SERIE|DOCUMENTO|FORNECEDOR|NOME|C.R.|DESC. C.R.|NATUREZA|PEDIDO|VEICULO|CODIGO|PRODUTO|QUANT|ICMS|ICMS COMP.|IPI|ISS|INSS|IRR|PISST|COFINSST|PIS|COFINS|CSL|VALOR|ULTIMO VALOR|CUSTO MEDIO|DESCONTO|LIQUIDO|TES|ARMAZEM".split("|")
def cell(value, kind="String"):
    return '<Cell><Data ss:Type="'+kind+'">'+escape(str(value))+'</Data></Cell>'
def fixture(header=HEAD):
    data=["30/12/2026","29/12/2026","001","000001234","000045","=texto","600307","TESTE","COMPRA","000000111","","00000001","PRODUTO"]
    numeric=[cell("1.75" if i==0 else "0","Number") for i in range(17)]
    return ('<?xml version="1.0"?><Workbook xmlns="urn:schemas-microsoft-com:office:spreadsheet" xmlns:ss="urn:schemas-microsoft-com:office:spreadsheet"><Worksheet ss:Name="1-Entradas"><Table><Row><Cell ss:MergeAcross="31"><Data ss:Type="String">Entradas</Data></Cell></Row><Row>' + ''.join(cell(x) for x in header) + '</Row><Row>'+''.join(cell(x) for x in data)+''.join(numeric)+cell("001")+cell("S2")+'</Row></Table></Worksheet></Workbook>').encode()

class SpreadsheetXMLTests(unittest.TestCase):
    def test_conversion_preserves_columns_types_and_hash(self):
        raw=fixture()
        name, xlsx=convert_stsup01_xml("stsup01.xml",raw)
        self.assertEqual(name,"stsup01.convertido.xlsx")
        self.assertEqual(xlsx,convert_stsup01_xml("stsup01.xml",raw)[1])
        wb=load_workbook(io.BytesIO(xlsx),read_only=True,data_only=False)
        rows=list(wb.active.values)
        self.assertEqual(len(rows),3)
        self.assertEqual(list(rows[1]),HEAD)
        self.assertEqual(rows[2][3],"000001234")
        self.assertEqual(rows[2][11],"00000001")
        self.assertEqual(rows[2][5],"=texto")
        self.assertEqual(rows[2][13],1.75)
        self.assertEqual(rows[2][30:32],("001","S2"))
        self.assertEqual(next(wb.active.iter_rows(min_row=3,max_row=3,min_col=6,max_col=6))[0].data_type,"s")
        wb.close()
        self.assertEqual(store.build_normalized_source("nf",name,xlsx,strict_layout=True,validate_only=True)[1],3)


    def test_text_fast_path_matches_legacy_for_formula_errors_and_indices(self):
        # Text that looks like a formula or Excel error is always stored as text.
        # Preserve binary canonicalization for typed, sparse and merged cells.
        raw = fixture().replace(b"=texto", b"#DIV/0!")
        raw = raw.replace(b'<Cell><Data ss:Type="Number">1.75</Data></Cell>',
                          b'<Cell><Data ss:Type="Number">1.7500</Data></Cell>')
        raw = raw.replace(b'<Cell><Data ss:Type="String">PRODUTO</Data></Cell>',
                          b'<Cell><Data ss:Type="String">PRODUTO<Font> TESTE</Font></Data></Cell>')
        original_value = stsup01_xml._value
        def legacy_value(node, sheet):
            value = original_value(node, sheet)
            data = node.find(stsup01_xml.SS + "Data")
            if data is not None and data.get(stsup01_xml.SS + "Type", "String") == "String":
                result = WriteOnlyCell(sheet, value="".join(data.itertext()))
                result.data_type = "s"
                return result
            return value
        with patch.object(stsup01_xml, "_value", side_effect=legacy_value):
            before = convert_stsup01_xml("report.xml", raw)[1]
        after = convert_stsup01_xml("report.xml", raw)[1]
        self.assertEqual(before, after)
        wb = load_workbook(io.BytesIO(after), read_only=True, data_only=False)
        cell = next(wb.active.iter_rows(min_row=3,max_row=3,min_col=6,max_col=6))[0]
        self.assertEqual((cell.value, cell.data_type), ("#DIV/0!", "s"))
        self.assertEqual(list(wb.active.values)[2][12], "PRODUTO TESTE")
        wb.close()


    def test_sparse_typed_cells_and_limits_remain_strict(self):
        raw = (b'<?xml version="1.0"?><Workbook xmlns="urn:schemas-microsoft-com:office:spreadsheet"'
               b' xmlns:ss="urn:schemas-microsoft-com:office:spreadsheet"><Worksheet><Table>'
               b'<Row><Cell><Data ss:Type="String">Cabecalho</Data></Cell></Row>'
               + b'<Row ss:Index="3"><Cell ss:Index="3"><Data ss:Type="String">000123</Data></Cell>'
               b'<Cell><Data ss:Type="Number">1.7500</Data></Cell>'
               b'<Cell ss:Index="6"><Data ss:Type="DateTime">2026-12-30T11:52:03</Data></Cell>'
               b'<Cell><Data ss:Type="Boolean">1</Data></Cell></Row></Table></Worksheet></Workbook>')
        name, data = convert_stsup01_xml("x.xml",raw)
        self.assertEqual(name,"x.convertido.xlsx")
        wb = load_workbook(io.BytesIO(data), read_only=True)
        rows = list(wb.active.values)
        self.assertEqual(len(rows),3)
        self.assertEqual(rows[2],(None,None,"000123",1.75,None,datetime(2026,12,30,11,52,3),True))
        wb.close()
        for bad in (
            raw.replace(b'ss:Index="6"', b'ss:Index="129"'),
            raw.replace(b'ss:Index="6"', b'ss:Index="2"'),
            raw.replace(b'<Cell ss:Index="6">', b'<Cell ss:Index="6" ss:MergeAcross="123">'),
            raw.replace(b'<Row ss:Index="3">', b'<Row ss:Index="1">'),
            raw.replace(b'>1.7500<',b'>NaN<'),
        ):
            with self.assertRaises(ValueError): convert_stsup01_xml("x.xml",bad)
        for limit, value in (("MAX_BYTES",10),("MAX_ROWS",2),("MAX_CELLS",1)):
            with patch.object(stsup01_xml, limit, value):
                with self.assertRaises(ValueError): convert_stsup01_xml("x.xml",raw)

    def test_public_xml_pipeline_normalizes_once_and_reuses_exact_pack(self):
        raw = fixture()
        current = {"source_key":"nf","version":1,"content_sha256":"old","normalized_available":True}
        original = store.build_normalized_source
        # Exercise the public entrypoint AND real local save code. No network
        # or upload: simulate the two prepare/commit calls and capture bytes.
        uploads = []
        calls = []
        def api(action, payload, timeout):
            calls.append((action, payload))
            if action.endswith("prepare"):
                return {"path":action,"token":"fake"}
            if action == "source_commit":
                return {"data":{"version":2}}
            if action == "source_normalized_commit":
                return {"data":{"source_version":2}}
            raise AssertionError(action)
        from types import SimpleNamespace
        storage = SimpleNamespace(from_=lambda bucket: SimpleNamespace(
            upload_to_signed_url=lambda path,token,file: uploads.append((path,file))))
        with patch.object(store,"list_sources",return_value=[current]), \
             patch.object(store,"build_normalized_source",wraps=original) as normalize, \
             patch.object(store,"central_api_call",side_effect=api), \
             patch.object(store,"central_client",return_value=SimpleNamespace(storage=storage)):
            result = store.save_public_nf_report("nf","stsup01.xml",raw)
            self.assertIn("v2", result)
            normalize.assert_called_once()
            self.assertEqual(len(uploads),2)
            xlsx = uploads[0][1]
            pack = json.loads(gzip.decompress(uploads[1][1]))
            self.assertEqual(pack["source_key"],"nf")
            self.assertEqual(pack["file_name"],"stsup01.convertido.xlsx")
            self.assertEqual(pack["sheets"][0]["rows"][2][3],"000001234")
            self.assertEqual(calls[1][1]["content_sha256"],hashlib.sha256(xlsx).hexdigest())
            self.assertEqual(calls[3][1]["content_sha256"],hashlib.sha256(uploads[1][1]).hexdigest())
            self.assertEqual(calls[3][1]["source_version"],2)

    def test_public_nf_new_and_same_xml_use_existing_pipeline(self):
        raw=fixture()
        current={"source_key":"nf","version":1,"content_sha256":"old","normalized_available":True}
        with patch.object(store,"list_sources",return_value=[current]), patch.object(store,"_save_validated_report",return_value={"version":2}) as save, patch.object(store,"touch_source") as touch:
            self.assertIn("XML convertido",store.save_public_nf_report("nf","stsup01.xml",raw))
            args=save.call_args.args
            self.assertEqual(args[:2],("nf","stsup01.convertido.xlsx"))
            current["content_sha256"]=hashlib.sha256(args[2]).hexdigest()
            self.assertIn("idêntico",store.save_public_nf_report("nf","stsup01.xml",raw))
            save.assert_called_once()
            touch.assert_called_once_with("nf")

    def test_invalid_or_wrong_source_no_publication(self):
        with patch.object(store,"list_sources") as sources, patch.object(store,"_save_validated_report") as save:
            for key,raw in [
                ("nf",b'<nfeProc/>'),
                ("nf",b'<!DOCTYPE Workbook [<!ENTITY x "x">]><Workbook/>'),
                ("nf",fixture().replace(b"<Row>",b'<Row ss:Index="999999">',1)),
                ("nf",fixture().replace(b'<Cell><Data',b'<Cell ss:Formula="=1"><Data',1)),
                ("nf",fixture(header=["WRONG"]*32)),
                ("mes_pre_notas",fixture()),
            ]:
                with self.subTest(key=key,raw=raw[:90]):
                    with self.assertRaises(ValueError): store.save_public_nf_report(key,"stsup01.xml",raw)
            sources.assert_not_called()
            save.assert_not_called()

if __name__=="__main__": unittest.main()
