import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace
import hashlib
import io
import zipfile
import gzip
import json
import data_store as store
import pre_notes_xml as lib
from test_database_views import load_functions

class FiscalReportTests(unittest.TestCase):
    def test_public_allowlist_before_any_write(self):
        with patch.object(store,"build_normalized_source") as validation, patch.object(store,"_save_validated_report") as save:
            for key in ("relatorio_geral","pc","pmp","pre_nota","cadastros"):
                with self.assertRaises(ValueError):
                    store.save_public_nf_report(key,"file.xlsx",b"raw")
            validation.assert_not_called()
            save.assert_not_called()

    def test_persist_new_exact_duplicate_and_recover_normalization(self):
        raw=b"valid"
        digest=hashlib.sha256(raw).hexdigest()
        for key in ("mes_pre_notas","nf"):
            current={"source_key":key,"version":7,"content_sha256":"old","normalized_available":True}
            with patch.object(store,"build_normalized_source",return_value=(b"validated-pack",5)) as validate, patch.object(store,"list_sources",return_value=[current]), patch.object(store,"_save_validated_report",return_value={"version":8}) as save, patch.object(store,"touch_source") as touch, patch.object(store,"backfill_normalized_source") as backfill:
                self.assertIn("v8",store.save_public_nf_report(key,"a.xlsx",raw))
                save.assert_called_once_with(key,"a.xlsx",raw,b"validated-pack",5,rows_count=5,origin="MONITOR PRE-NOTAS",max_attempts=3)
                validate.assert_called_once_with(key,"a.xlsx",raw,strict_layout=True)
                current["content_sha256"]=digest
                self.assertIn("idêntico",store.save_public_nf_report(key,"a.xlsx",raw))
                touch.assert_called_once_with(key)
                current["normalized_available"]=False
                self.assertIn("Formato técnico",store.save_public_nf_report(key,"a.xlsx",raw))
                backfill.assert_called_once_with(key)
                self.assertEqual(save.call_count,1)

    def test_partial_stsup01_cannot_overwrite_previous_full_report(self):
        current = {"source_key": "nf", "version": 121, "rows_count": 12133,
                   "content_sha256": "previous", "normalized_available": True}
        with patch.object(store, "build_normalized_source", return_value=(b"pack", 4)), \
             patch.object(store, "list_sources", return_value=[current]), \
             patch.object(store, "_save_validated_report") as save, \
             patch.object(store, "touch_source") as touch:
            with self.assertRaisesRegex(ValueError, "possivelmente incompleto.*4.*12133"):
                store.save_public_nf_report("nf", "STSUP01.xlsx", b"partial")
            save.assert_not_called()
            touch.assert_not_called()

    def test_stsup01_complete_and_small_pre_notes_remain_supported(self):
        for key, count in (("nf", 12100), ("mes_pre_notas", 23)):
            current = {"source_key": key, "version": 121, "rows_count": 12133,
                       "content_sha256": "previous", "normalized_available": True}
            with patch.object(store, "build_normalized_source", return_value=(b"pack", count)), \
                 patch.object(store, "list_sources", return_value=[current]), \
                 patch.object(store, "_nf_has_sen_scope", return_value=True), \
                 patch.object(store, "_save_validated_report", return_value={"version": 122}) as save:
                self.assertIn("v122", store.save_public_nf_report(key, "report.xlsx", b"valid"))
                save.assert_called_once()

    def test_stsup01_wrong_company_rejected_even_with_similar_volume(self):
        def matrix(cr):
            row = [None] * 32
            row[3], row[6] = "001234", cr
            return gzip.compress(json.dumps({"sheets": [{"rows": [[], [], row]}]}).encode())
        self.assertTrue(store._nf_has_sen_scope(matrix("600307")))
        self.assertFalse(store._nf_has_sen_scope(matrix("50260017E")))
        current = {"source_key": "nf", "version": 124, "rows_count": 12133,
                   "content_sha256": "previous", "normalized_available": True}
        with patch.object(store, "build_normalized_source", return_value=(matrix("50260017E"), 12130)), \
             patch.object(store, "list_sources", return_value=[current]), \
             patch.object(store, "_save_validated_report") as save:
            with self.assertRaisesRegex(ValueError, "sem registros do centro de custo 600307"):
                store.save_public_nf_report("nf", "STSUP01.xlsx", b"other-company")
            save.assert_not_called()
        with patch.object(store, "build_normalized_source", return_value=(matrix("50260017E"), 6374)), \
             patch.object(store, "list_sources", return_value=[current]), \
             patch.object(store, "_save_validated_report") as save:
            with self.assertRaisesRegex(ValueError, "possivelmente incompleto"):
                store.save_public_nf_report("nf", "STSUP01.xlsx", b"other-company")
            save.assert_not_called()

    def test_invalid_report_does_not_publish_or_touch(self):
        with patch.object(store,"build_normalized_source",side_effect=ValueError("layout")), patch.object(store,"list_sources") as sources, patch.object(store,"_save_validated_report") as save:
            with self.assertRaisesRegex(ValueError,"layout"): store.save_public_nf_report("nf","a.xlsx",b"raw")
            sources.assert_not_called()
            save.assert_not_called()

    def test_manual_lists_both_fiscal_keys(self):
        st=Mock()
        st.session_state={}
        st.multiselect.return_value=[]
        data=[dict(source_key=key,name=key,source_system="ERP") for key in ("nf","mes_pre_notas","pc")]
        scope=load_functions(["_render_manual_feeding"],st=st,section_band=Mock(),store=Mock())
        scope["_render_manual_feeding"](data,Mock())
        self.assertEqual(st.multiselect.call_args.args[1],["nf · ERP", "mes_pre_notas · ERP", "pc · ERP"])

class XmlUploadTests(unittest.TestCase):
    def test_last_check_status_is_read_only_and_formats_date(self):
        with patch.object(lib,"_call",return_value={"last_checked_at":"2026-12-30T13:15:00Z"}) as call:
            lib._last_xml_check.clear()
            self.assertEqual(lib._last_xml_check(),"2026-12-30T13:15:00Z")
            call.assert_called_once_with("monitor_status",{},timeout=10)
            self.assertEqual(store.format_dt("2026-12-30T13:15:00Z"),"30/12/2026 10:15:00")
            lib._last_xml_check.clear()

    def test_incremental_and_conflict(self):
        k=lambda n: "0"*20+"55"+str(n).zfill(22)
        xml=lambda key,marker: f'<NFe><infNFe Id="NFe{key}">{marker}</infNFe></NFe>'.encode()
        old,new,conf=k(1),k(2),k(3)
        def preflight(action,payload,timeout):
            self.assertEqual(action,"monitor_check_existing")
            self.assertEqual(len(payload["items"]),2)
            return {"results":[{"chave":old,"status":"DUPLICADO"},{"chave":new,"status":"NOVO"}]}
        with patch.object(lib,"_call",side_effect=preflight):
            send,report=lib._preflight_files([("old.xml",xml(old,"a")),("new.xml",xml(new,"a")),("c1.xml",xml(conf,"a")),("c2.xml",xml(conf,"b"))])
        self.assertEqual([x["filename"] for x in send],["new.xml"])
        self.assertEqual([x["RESULTADO"] for x in report],["DUPLICADO","CONFLITO","CONFLITO"])
        with patch.object(lib.requests,"post",return_value=SimpleNamespace(ok=True,json=lambda:{"ok":True,"data":{"resultado":"INCLUIDO","chave":new}})) as post:
            self.assertEqual(lib._upload_new_xml(send[0],"https://example.invalid",{})["RESULTADO"],"INCLUIDO")
        payload=post.call_args.kwargs["json"]
        self.assertEqual(payload["action"],"monitor_ingest")
        self.assertEqual(set(payload["payload"]),{"filename","raw_base64"})

    def test_zip_bounds_and_duplicate_by_hash(self):
        content=b"<xml/>"
        buf=io.BytesIO()
        with zipfile.ZipFile(buf,"w") as z:
            z.writestr("a.xml",content); z.writestr("b.xml",content); z.writestr("../escape.xml",content)
        u=lambda n,b: SimpleNamespace(name=n,size=len(b),getvalue=lambda:b)
        docs,errors=lib._read_xml_uploads([u("lote.zip",buf.getvalue())])
        self.assertEqual(docs,[("a.xml",content)])
        self.assertEqual(len(errors),2)
        with patch.object(lib,"MAX_FILES",1):
            docs,errors=lib._read_xml_uploads([u("a.xml",content),u("b.xml",content)])
        self.assertFalse(docs);self.assertTrue(errors)

if __name__=="__main__": unittest.main()
