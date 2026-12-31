from unittest import TestCase
from unittest.mock import Mock, MagicMock, patch
from types import SimpleNamespace
import hashlib

import manual_fiscal_upload as fiscal
import data_store as store
from test_database_views import load_functions
from test_mes_nf_report import excel, row, PRE, LAUNCHED
from test_source_contracts import report

class ManualFiscalTests(TestCase):
    def test_both_mes_workbooks_preview_and_use_dedicated_publisher(self):
        for raw, count in [(excel(row(1, PRE)), 1),
                           (excel(row(1, PRE), row(2, LAUNCHED), row(3, "Aguardando pré-nota")), 3)]:
            self.assertEqual(fiscal.preview_manual_fiscal("mes_pre_notas", "mes.xlsx", raw), count)
            with patch.object(fiscal, "publish_manual_mes_upload",
                       return_value={"published": True, "pre_notes_receipt": "Arquivo publicado · v131"}) as save:
                self.assertEqual(fiscal.publish_manual_fiscal("mes_pre_notas", "mes.xlsx", raw)["version"], 131)
                save.assert_called_once_with("mes.xlsx", raw)
        with self.assertRaises(ValueError):
            fiscal.preview_manual_fiscal("mes_pre_notas", "mes.xlsx", excel(row(1, LAUNCHED)))

    def test_rejected_or_partial_mes_not_counted_as_success(self):
        for reply in [
            {"published":False, "status":"COBERTURA_NAO_COMPROVADA", "reasons":["CONTINUIDADE_HISTORICA_NAO_COMPROVADA"]},
            {"published":False, "status":"EVIDENCIA_RECEBIDA_PRE_NOTAS_PENDENTES"},
        ]:
            with patch.object(fiscal, "publish_manual_mes_upload", return_value=reply):
                with self.assertRaises(ValueError):
                    fiscal.publish_manual_fiscal("mes_pre_notas", "mes.xlsx", b"raw")

    def test_nf_excel_and_xml_preview_and_same_publisher(self):
        raw = report("nf")
        self.assertGreater(fiscal.preview_manual_fiscal("nf", "nf.xlsx", raw), 0)
        with patch.object(fiscal, "convert_stsup01_xml", return_value=("NF.xlsx", raw)) as convert:
            self.assertGreater(fiscal.preview_manual_fiscal("nf", "nf.xml", b"spreadsheet"), 0)
            convert.assert_called_once_with("nf.xml", b"spreadsheet")
        with self.assertRaises(ValueError):
            fiscal.preview_manual_fiscal("nf", "notafiscal.xml", b'<NFe xmlns="http://www.portalfiscal.inf.br/nfe"/>')
        with patch.object(store, "save_public_nf_report", return_value="Arquivo idêntico (v121); conferência registrada.") as save:
            self.assertEqual(fiscal.publish_manual_fiscal("nf", "nf.xml", b"xml")["version"], 121)
            save.assert_called_once_with("nf", "nf.xml", b"xml")

    def test_manual_batch_authorizes_each_fiscal_write_preserves_raw_and_retains_general_flow(self):
        raw_mes, raw_nf, raw_ops = excel(row(1, PRE), row(2, LAUNCHED)), report("nf"), report("ops")
        initial = [("mes_pre_notas", "MES PRÉ NOTAS", "MES", raw_mes, "mes.xlsx"),
                   ("nf", "NF", "PROTHEUS", raw_nf, "nf.xml"),
                   ("ops", "OPS", "PROTHEUS", raw_ops, "ops.xlsx")]
        data = [dict(source_key=k, name=n, source_system=system,
                     content_sha256=hashlib.sha256(raw).hexdigest() if k != "ops" else "old",
                     normalized_available=True) for k,n,system,raw,_ in initial]
        st = MagicMock()
        st.session_state = {}
        st.multiselect.return_value = [f"{n} · {system}" for _,n,system,_,_ in initial]
        st.file_uploader.side_effect = [SimpleNamespace(name=name, getvalue=lambda raw=raw:raw)
                    for _,_,_,raw,name in initial]
        st.button.return_value = True
        preview = Mock(return_value=5)
        fiscal_save = Mock(return_value={"version":2})
        mock_store = SimpleNamespace(CLOSING_MOVEMENT_KEYS={"ops"}, format_dt=Mock(return_value="—"),
            build_normalized_source=Mock(return_value=(None,5)), touch_source=Mock(),
            backfill_normalized_source=Mock(), save_report=Mock())
        actor = SimpleNamespace(mutate=Mock(side_effect=lambda action,key,callback,*a,**kw:callback(*a,**kw)), audit_warnings=[])
        scope = load_functions(["_render_manual_feeding"],st=st,section_band=Mock(),store=mock_store,
            hashlib=hashlib,PLANNING_EXTENSIONS=(),PLANNING_SHEETS={},
            preview_manual_fiscal=preview,publish_manual_fiscal=fiscal_save)
        scope["_render_manual_feeding"](data,actor)
        self.assertEqual([c.args[:3] for c in actor.mutate.call_args_list],
             [("save","mes_pre_notas",fiscal_save),("save","nf",fiscal_save),("save","ops",mock_store.save_report)])
        self.assertEqual([c.args for c in fiscal_save.call_args_list],
             [("mes_pre_notas","mes.xlsx",raw_mes),("nf","nf.xml",raw_nf)])
        self.assertEqual([c.args for c in preview.call_args_list],
             [("mes_pre_notas","mes.xlsx",raw_mes),("nf","nf.xml",raw_nf)])
        self.assertEqual(st.file_uploader.call_args_list[0].kwargs["type"],["xlsx"])
        self.assertIn("xml",st.file_uploader.call_args_list[1].kwargs["type"])
        mock_store.touch_source.assert_not_called()
        mock_store.save_report.assert_called_once()
        st.rerun.assert_called_once()

    def test_authorization_failure_prevents_fiscal_callback(self):
        st=MagicMock()
        st.session_state={}
        st.multiselect.return_value=["NF · PROTHEUS"]
        st.file_uploader.return_value = SimpleNamespace(name="nf.xlsx",getvalue=lambda:b"raw")
        st.button.return_value=True
        pub=Mock()
        gate=SimpleNamespace(mutate=Mock(side_effect=ValueError("Acesso não autorizado")),audit_warnings=[])
        mock_store=SimpleNamespace(CLOSING_MOVEMENT_KEYS=set(),format_dt=Mock(return_value="—"))
        scope=load_functions(["_render_manual_feeding"],st=st,section_band=Mock(),store=mock_store,
            hashlib=hashlib,PLANNING_EXTENSIONS=(),PLANNING_SHEETS={},
            preview_manual_fiscal=Mock(return_value=1),publish_manual_fiscal=pub)
        scope["_render_manual_feeding"]([dict(source_key="nf",name="NF",source_system="PROTHEUS")],gate)
        pub.assert_not_called()
        st.rerun.assert_not_called()
        st.error.assert_called_once()
