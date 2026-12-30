from datetime import datetime, date, timezone, timedelta
from io import BytesIO
from zipfile import ZipFile
import re
from unittest import TestCase
from unittest.mock import Mock, patch
from openpyxl import Workbook, load_workbook

import data_store
from mes_nf_report import (
    CoverageEvidence, HEADER, PRE, LAUNCHED, prepare_mes_nf_report, publish_mes_nf_report, publish_manual_mes_upload,
)

NOW = datetime(2026, 12, 30, 15, 0, tzinfo=timezone.utc)
DAY = date(2026, 12, 29)


def row(nf, status, cnpj="00.123.456/0001-99"):
    return [DAY, "M", nf, "Fornecedor", cnpj, status]


def excel(*rows, header=HEADER):
    book = Workbook()
    s = book.active
    s.title = "NotasFiscais-Exportacao"
    s.append(header)
    for r in rows:
        s.append(r)
    b = BytesIO()
    book.save(b)
    book.close()
    return b.getvalue()


def ev(total, at=NOW, *, confirmed=True, branch="0201"):
    return CoverageEvidence(at, total, "01", branch, confirmed)


def prior(nf, cnpj="00123456000199", series=None):
    return dict(numero_nf=nf, cnpj=cnpj, serie=series, data_recebimento=DAY.isoformat())


class RawMesTests(TestCase):
    def setUp(self):
        # No live API, storage, or socket connections are permitted in these
        # tests even when the production pipeline is refactored again.
        for target in ("socket.socket.connect", "socket.socket.connect_ex",
                       "socket.create_connection", "requests.sessions.Session.request"):
            guard = patch(target, side_effect=AssertionError("Rede real proibida em teste MES"))
            guard.start()
            self.addCleanup(guard.stop)

    def test_full_mixed_export_pre_notas_legacy_pipeline_and_exact_rpc(self):
        raw=excel(row("0000007",PRE), row("0000022",LAUNCHED),
                  row(23, LAUNCHED, None), row("33","Aguardando pré-nota"),
                  row("44","Aguardando suprimentos"), row("55","Nota cancelada"))
        prepared=prepare_mes_nf_report(raw,evidence=ev(6),previous_launched=[prior("22")],now=NOW)
        self.assertTrue(prepared.integral)
        self.assertEqual(prepared.counts[LAUNCHED],2)
        self.assertEqual(prepared.source_rows,6)
        self.assertTrue(prepared.continuity_ok)
        # Exercise the real existing first-feed entry point, including strict
        # parsing and layout before any mocked storage/network operation.
        normalized,count=data_store.build_normalized_source(
            "mes_pre_notas","MES_pre_notas.xlsx",prepared.pre_notes_xlsx,strict_layout=True)
        self.assertTrue(normalized)
        self.assertEqual(count,2)
        book=load_workbook(BytesIO(prepared.pre_notes_xlsx),read_only=True)
        cells=list(book.active.values)
        book.close()
        self.assertEqual(cells[1][2],"0000007")
        self.assertEqual(cells[1][5],PRE)
        payload=prepared.rpc_payload()
        self.assertTrue(payload["p_cobertura_integral"])
        self.assertEqual(payload["p_total_origem"],2)
        self.assertEqual(payload["p_registros"],[
            dict(numero_nf="22",cnpj="00123456000199",serie=None,data_recebimento=DAY.isoformat(),status=LAUNCHED),
            dict(numero_nf="23",cnpj=None,serie=None,data_recebimento=DAY.isoformat(),status=LAUNCHED)])
        events=[]
        def launched(p):
            events.append(("launched",p))
            return {"status":"RECEBIDA","cobertura_integral":True,"carga_id":10,"total_origem":2}
        original_save=data_store.save_public_nf_report
        def pre(*args):
            events.append(("pre",args[0]))
            return original_save(*args)
        with patch.object(data_store,"list_sources",return_value=[{"source_key":"mes_pre_notas","content_sha256":"old","version":2}]), \
             patch.object(data_store,"_save_validated_report",return_value={"version":3},create=True) as save, \
             patch.object(data_store,"save_report",return_value={"version":3}), \
             patch.object(data_store,"central_api_call",side_effect=AssertionError("Rede real proibida em teste")), \
             patch.object(data_store,"central_client",side_effect=AssertionError("Storage real proibido em teste")):
            receipt=publish_mes_nf_report(prepared,publish_pre_notes=pre,publish_launched=launched)
        self.assertTrue(receipt["published"])
        self.assertEqual([x[0] for x in events],["launched","pre"])
        self.assertIn("v3",receipt["pre_notes_receipt"])
        save.assert_called_once()

    def test_partial_filtered_wrong_scope_old_missing_proof_never_write(self):
        mixed=excel(row(1,PRE),row(2,LAUNCHED))
        cases=[
            (mixed,None,None,"SEM_PROVA_DE_ESCOPO_SEM_FILTROS"),
            (mixed,ev(2,confirmed=False),None,"SEM_PROVA_DE_ESCOPO_SEM_FILTROS"),
            (mixed,ev(2,branch="0202"),None,"SEM_PROVA_DE_ESCOPO_SEM_FILTROS"),
            (mixed,ev(3),None,"TOTAL_DA_ORIGEM_NAO_CONFERIDO"),
            (mixed,ev(2,NOW-timedelta(minutes=91)),None,"HORARIO_DE_EXTRACAO_NAO_COMPROVADO_OU_DEFASADO"),
            (mixed,ev(2,NOW.replace(tzinfo=None)),None,"HORARIO_DE_EXTRACAO_NAO_COMPROVADO_OU_DEFASADO"),
            (mixed,ev(2,NOW+timedelta(minutes=3)),None,"HORARIO_DE_EXTRACAO_NAO_COMPROVADO_OU_DEFASADO"),
            (excel(row(1,PRE)),ev(1),None,"STATUS_PRE_NOTA_OU_NOTA_LANCADA_AUSENTE"),
            (excel(row(2,LAUNCHED)),ev(1),None,"STATUS_PRE_NOTA_OU_NOTA_LANCADA_AUSENTE"),
            (mixed,ev(2),[prior(5)],"CONTINUIDADE_HISTORICA_NAO_COMPROVADA"),
            (mixed,ev(2),[prior(2),prior(2)],"CONTINUIDADE_HISTORICA_NAO_COMPROVADA"),
            (excel(row(1,PRE),row(None,LAUNCHED)),ev(2),None,"NOTA_LANCADA_SEM_NUMERO"),
        ]
        for raw,evidence,baseline,why in cases:
            with self.subTest(why=why):
                p=prepare_mes_nf_report(raw,evidence=evidence,previous_launched=baseline,now=NOW)
                self.assertFalse(p.integral)
                self.assertIn(why,p.reasons)
                a,b=Mock(),Mock()
                self.assertFalse(publish_mes_nf_report(p,publish_pre_notes=a,publish_launched=b)["published"])
                a.assert_not_called();b.assert_not_called()
                with self.assertRaises(ValueError): p.rpc_payload()

    def test_prior_launched_can_be_observed_in_different_status(self):
        p=prepare_mes_nf_report(excel(row(1,PRE),row(2,LAUNCHED),row(3,"Nota cancelada")),
                                 evidence=ev(3),previous_launched=[prior(3)],now=NOW)
        self.assertTrue(p.continuity_ok)
        self.assertTrue(p.integral)
        self.assertEqual(len(p.launched),1)

    def test_series_retained_in_rpc_and_identity_mismatch_holds(self):
        raw=excel(row(1,PRE)+["1"],row(2,LAUNCHED)+["02"],header=HEADER+("Série",))
        p=prepare_mes_nf_report(raw,evidence=ev(2),previous_launched=[prior(2,series="2")],now=NOW)
        self.assertTrue(p.integral)
        self.assertEqual(p.launched[0]["serie"],"2")
        p=prepare_mes_nf_report(raw,evidence=ev(2),previous_launched=[prior(2,series="3")],now=NOW)
        self.assertFalse(p.integral)

    def test_duplicate_deterministic_pre_feed_preserves_same_bytes(self):
        raw1=excel(row(1,PRE),row(2,LAUNCHED))
        raw2=excel(row(1,PRE),row(2,LAUNCHED),row(3,LAUNCHED))
        p1=prepare_mes_nf_report(raw1,evidence=ev(2),now=NOW)
        p2=prepare_mes_nf_report(raw2,evidence=ev(3),now=NOW)
        self.assertEqual(p1.pre_notes_xlsx,p2.pre_notes_xlsx)
        self.assertNotEqual(p1.raw_sha256,p2.raw_sha256)

    def test_malformed_or_unknown_status_no_prepare(self):
        for raw in (b"bad",excel(),excel(row(1,"Outro"),row(2,LAUNCHED)),
                    excel(row(1,PRE),row("=1+1",LAUNCHED)),
                    excel(row(None,PRE),row(1,LAUNCHED)),
                    excel(row(1,PRE),header=("Data","Nota fiscal","Status"))):
            with self.subTest(raw_len=len(raw)), self.assertRaises(ValueError):
                prepare_mes_nf_report(raw,evidence=ev(2),now=NOW)

    def test_rpc_failure_never_overwrite_pre_and_partial_failure_receipt(self):
        p=prepare_mes_nf_report(excel(row(1,PRE),row(2,LAUNCHED)),evidence=ev(2),now=NOW)
        pre=Mock()
        for r in (None,{"status":"RECEBIDA","cobertura_integral":False,"carga_id":1},
                  {"status":"RECEBIDA","cobertura_integral":True,"carga_id":1,"total_origem":5}):
            with self.assertRaises(RuntimeError):
                publish_mes_nf_report(p,publish_pre_notes=pre,publish_launched=Mock(return_value=r))
        pre.assert_not_called()
        with self.assertRaises(OSError):
            publish_mes_nf_report(p,publish_pre_notes=pre,publish_launched=Mock(side_effect=OSError("offline")))
        pre.assert_not_called()
        launch=Mock(return_value={"status":"RECEBIDA","cobertura_integral":True,"carga_id":1,"total_origem":1})
        pre.side_effect=RuntimeError("pre notes failure")
        receipt=publish_mes_nf_report(p,publish_pre_notes=pre,publish_launched=launch)
        self.assertEqual(receipt["status"],"NOTAS_LANCADAS_RECEBIDAS_PRE_NOTAS_PENDENTES")
        self.assertFalse(receipt["published"])
        self.assertEqual(receipt["launched_receipt"]["carga_id"],1)
        self.assertEqual(launch.call_args.args[0],p.rpc_payload())


    def test_manual_upload_uses_server_continuity_and_never_claims_integral(self):
        raw=excel(row(1,PRE),row(2,LAUNCHED),row(3,"Nota cancelada"))
        out=BytesIO()
        with ZipFile(BytesIO(raw)) as src, ZipFile(out,"w") as dst:
            for name in src.namelist():
                data=src.read(name)
                if name=="docProps/core.xml":
                    data=re.sub(rb"(<dcterms:(?:created|modified)[^>]*>)[^<]*(</dcterms:(?:created|modified)>)",
                                rb"\g<1>2026-12-30T15:00:00Z\g<2>",data)
                dst.writestr(name,data)
        raw=out.getvalue()
        pre=Mock(return_value="v4")
        overlay=Mock(return_value={"status":"COBERTURA_NAO_COMPROVADA","reasons":["CONTINUIDADE_HISTORICA_NAO_COMPROVADA"]})
        res=publish_manual_mes_upload("mes.xlsx",raw,publish_pre_notes=pre,publish_overlay=overlay,now=NOW)
        self.assertFalse(res["published"])
        pre.assert_not_called()
        request=overlay.call_args.args[0]
        self.assertNotIn("p_cobertura_integral",request)
        self.assertEqual(request["p_total_origem"],3)
        self.assertEqual({r["status"] for r in request["p_registros"]},{PRE,LAUNCHED,"Nota cancelada"})
        overlay.return_value={"status":"RECEBIDA","somente_supressao":True,"continuity_ok":True,"overlay_id":1,"total_origem":1}
        self.assertTrue(publish_manual_mes_upload("mes.xlsx",raw,publish_pre_notes=pre,publish_overlay=overlay,now=NOW)["published"])
        pre.assert_called_once()
        self.assertEqual(overlay.call_count,2)

    def test_legacy_pre_only_is_independent_and_no_overlay(self):
        raw=excel(row(1,PRE))
        pre,overlay=Mock(return_value="v4"),Mock()
        p=publish_manual_mes_upload("MES.xlsx",raw,publish_pre_notes=pre,publish_overlay=overlay,now=NOW)
        self.assertTrue(p["published"])
        self.assertEqual(p["status"],"PUBLICADO_PRE_NOTAS_LEGADO")
        overlay.assert_not_called()
        pre.assert_called_once_with("mes_pre_notas","MES.xlsx",raw)

    def test_public_default_upload_sends_original_bytes_not_client_json(self):
        raw=excel(row(1,PRE),row(2,LAUNCHED))
        fake=Mock(ok=True)
        fake.json.return_value={"status":"RECEBIDA","somente_supressao":True,"continuity_ok":True,"overlay_id":1,"total_origem":1}
        pre=Mock(return_value="v4")
        with patch("requests.post",return_value=fake) as post:
            r=publish_manual_mes_upload("MES.xlsx",raw,publish_pre_notes=pre,now=NOW)
        self.assertTrue(r["published"])
        self.assertEqual(post.call_args.kwargs["data"],raw)
        self.assertNotIn("json",post.call_args.kwargs)
