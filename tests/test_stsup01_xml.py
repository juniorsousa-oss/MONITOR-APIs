import hashlib
import io
import unittest
from unittest.mock import patch
from xml.sax.saxutils import escape

from openpyxl import load_workbook
import data_store as store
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

    def test_public_nf_new_and_same_xml_use_existing_pipeline(self):
        raw=fixture()
        current={"source_key":"nf","version":1,"content_sha256":"old","normalized_available":True}
        with patch.object(store,"list_sources",return_value=[current]), patch.object(store,"save_report",return_value={"version":2}) as save, patch.object(store,"touch_source") as touch:
            self.assertIn("XML convertido",store.save_public_nf_report("nf","stsup01.xml",raw))
            args=save.call_args.args
            self.assertEqual(args[:2],("nf","stsup01.convertido.xlsx"))
            current["content_sha256"]=hashlib.sha256(args[2]).hexdigest()
            self.assertIn("idêntico",store.save_public_nf_report("nf","stsup01.xml",raw))
            save.assert_called_once()
            touch.assert_called_once_with("nf")

    def test_invalid_or_wrong_source_no_publication(self):
        with patch.object(store,"list_sources") as sources, patch.object(store,"save_report") as save:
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
