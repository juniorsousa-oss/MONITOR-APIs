"""Separate a single, unfiltered MES fiscal workbook into two independent feeds.

No DB operations here. The caller must prove scope and coverage using trusted
extraction information, not timestamps or status counts guessed from XLSX.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
import re
from typing import Callable, Iterable, Mapping
from zipfile import ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.cell import WriteOnlyCell

from mes_pre_notas import _token, validate_sheets
from stsup01_xml import _canonical_xlsx, FIXED_TIME

HEADER = ("Data", "Recebedor", "Nota fiscal", "Razão social", "CNPJ", "Status")
PRE = "Pré-nota lançada"
LAUNCHED = "Nota lançada"
STATUSES = { _token(s): s for s in (
    "Aguardando pré-nota", "Aguardando suprimentos", PRE, LAUNCHED, "Nota cancelada"
)}
MAX_BYTES = 30 * 1024 * 1024
MAX_UNPACKED = 150 * 1024 * 1024
MAX_ROWS = 100000


def _text(v):
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, float):
        return str(int(v)) if v.is_integer() and abs(v) < 10**15 else None
    return str(v).strip() or None


def _number(v):
    s = _text(v)
    return s.lstrip("0") or None if s and re.fullmatch(r"[0-9]+", s) else None


def _cnpj(v):
    s = _text(v)
    if not s or not re.fullmatch(r"[0-9./ -]+", s):
        return None
    d = re.sub(r"[^0-9]", "", s)
    return d if len(d) == 14 and d != "0" * 14 else None


def _date(v):
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    s = _text(v)
    if s:
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).date().isoformat()
        except ValueError:
            m = re.match(r"^(\d{1,2}/\d{1,2}/\d{4})(?:$|\s)", s)
            if m:
                try:
                    return datetime.strptime(m[1], "%d/%m/%Y").date().isoformat()
                except ValueError:
                    pass
    return None


def _key(row):
    return (_number(row.get("numero_nf")), _cnpj(row.get("cnpj")),
            _number(row.get("serie")), _date(row.get("data_recebimento")))


def _write_pre_notes(rows, title):
    if not rows:
        return None
    # Existing consumer expects exactly A:F and the MES header. A deterministic
    # derived XLSX lets the existing duplicate/conference pipeline work unchanged.
    validate_sheets([{"rows":[list(HEADER), *rows]}])
    book = Workbook(write_only=True)
    book.properties.created = book.properties.modified = FIXED_TIME
    sheet = book.create_sheet(title)
    for row in [HEADER, *rows]:
        cells = []
        for value in row:
            if isinstance(value, str):
                cell = WriteOnlyCell(sheet, value=value)
                cell.data_type = "s"
                cells.append(cell)
            else:
                cells.append(value)
        sheet.append(cells)
    b = BytesIO()
    book.save(b)
    book.close()
    return _canonical_xlsx(b.getvalue())


@dataclass(frozen=True)
class CoverageEvidence:
    """Server-side evidence from trusted MES extraction, NEVER file metadata alone."""
    extracted_at: datetime
    expected_total: int | None = None
    company: str | None = None
    branch: str | None = None
    unfiltered_confirmed: bool = False


@dataclass(frozen=True)
class PreparedMesReport:
    raw_sha256: str
    workbook_extracted_at: datetime | None
    manual_usable: bool
    manual_reasons: tuple[str, ...]
    counts: dict
    source_rows: int
    pre_notes_xlsx: bytes | None
    launched: tuple[dict, ...]
    all_rows: tuple[dict, ...]
    continuity_ok: bool | None
    continuity_missing: int
    integral: bool
    reasons: tuple[str, ...]
    extracted_at: datetime | None

    def rpc_payload(self):
        if not self.integral or not self.launched or self.extracted_at is None:
            raise ValueError("Cobertura integral do MES não comprovada. Base anterior preservada.")
        return {
            "p_extraido_em": self.extracted_at.isoformat(),
            "p_sha256": self.raw_sha256,
            "p_cobertura_integral": True,
            "p_registros": list(self.launched),
            "p_total_origem": len(self.launched),
        }


def prepare_mes_nf_report(raw: bytes, *, evidence: CoverageEvidence | None = None,
                          previous_launched: Iterable[Mapping] | None = None,
                          previous_extracted_at: datetime | None = None,
                          now: datetime | None = None) -> PreparedMesReport:
    """Read the raw XLSX once. Never infer a complete extraction from row mix."""
    if not raw or len(raw) > MAX_BYTES:
        raise ValueError("Excel MES vazio ou acima do limite.")
    try:
        with ZipFile(BytesIO(raw)) as z:
            if sum(i.file_size for i in z.infolist()) > MAX_UNPACKED:
                raise ValueError("Excel MES descompactado acima do limite.")
        book = load_workbook(BytesIO(raw), read_only=True, data_only=False, keep_links=False)
    except Exception as exc:
        raise ValueError("Excel MES inválido ou inseguro.") from exc

    # XLSX core dates are only a conservative manual-screening indicator.
    # They are NOT sufficient evidence for p_cobertura_integral=True.
    created, modified = book.properties.created, book.properties.modified
    stamp = None
    if (isinstance(created, datetime) and isinstance(modified, datetime)
            and abs(created-modified) <= timedelta(minutes=2)):
        # Official export uses UTC core dates, as returned naive by openpyxl.
        stamp = created.replace(tzinfo=timezone.utc) if created.tzinfo is None else created
    populated = []
    try:
        for sheet in book.worksheets:
            rows = []
            # Ignore dimensions supplied by the workbook: scan actual XML rows,
            # including those outside an incorrect declared dimension.
            sheet.reset_dimensions()
            for i, row in enumerate(sheet.iter_rows(), 1):
                if i > MAX_ROWS + 1 or len(row) > 32:
                    raise ValueError("Excel MES acima do limite de linhas/colunas.")
                if any(c.data_type in {"f", "e"} for c in row):
                    raise ValueError("Excel MES contém fórmulas ou erros; envie exportação original.")
                values = [c.value for c in row]
                while values and values[-1] is None:
                    values.pop()
                if any(_text(v) for v in values):
                    rows.append((i, values))
            if rows:
                populated.append((sheet.title, rows))
    finally:
        book.close()

    if len(populated) != 1:
        raise ValueError("Use o Excel original de Conferência de nota fiscal MES (uma aba).")
    title, data = populated[0]
    _, head = data[0]
    tokens = [_token(v) for v in head]
    canonical = [_token(v) for v in HEADER]
    if tokens[:6] != canonical or len(tokens) not in {6, 7} or (
        len(tokens)==7 and tokens[6] != "serie"
    ):
        raise ValueError("Layout MES esperado: Data, Recebedor, Nota fiscal, Razão social, CNPJ, Status.")
    counts = Counter({status: 0 for status in STATUSES.values()})
    all_keys = Counter()
    pre_rows = []
    launched = []
    all_rows = []
    for line, values in data[1:]:
        if len(values) > len(head):
            raise ValueError(f"Linha {line}: há colunas além do cabeçalho.")
        row = (values + [None] * len(head))[:len(head)]
        status = STATUSES.get(_token(row[5]))
        if status is None:
            raise ValueError(f"Linha {line}: status MES ausente ou desconhecido.")
        dt = _date(row[0])
        if dt is None:
            raise ValueError(f"Linha {line}: data de recebimento inválida.")
        nf, cnpj, series = _number(row[2]), _cnpj(row[4]), _number(row[6]) if len(row)>6 else None
        item = {"numero_nf": nf, "cnpj": cnpj, "serie": series,
                "data_recebimento": dt, "status": status}
        counts[status] += 1
        all_rows.append(item)
        all_keys[_key(item)] += 1
        if status == PRE:
            if not nf:
                raise ValueError(f"Linha {line}: pré-nota sem número fiscal válido.")
            pre_rows.append([*row[:5], PRE])
        elif status == LAUNCHED:
            launched.append(item)
    source_rows = sum(counts.values())
    if not source_rows:
        raise ValueError("Exportação MES sem registros.")
    baseline = None if previous_launched is None else Counter(_key(row) for row in previous_launched)
    missing = sum((baseline - all_keys).values()) if baseline is not None else 0
    continuity_ok = (missing == 0 and bool(baseline)) if baseline is not None else None
    reasons = []
    if evidence is None or not evidence.unfiltered_confirmed or evidence.company != "01" or evidence.branch != "0201":
        reasons.append("SEM_PROVA_DE_ESCOPO_SEM_FILTROS")
    if evidence is None or type(evidence.expected_total) is not int or evidence.expected_total != source_rows:
        reasons.append("TOTAL_DA_ORIGEM_NAO_CONFERIDO")
    clock = now or datetime.now(timezone.utc)
    extracted = evidence.extracted_at if evidence else None
    if (not isinstance(extracted, datetime) or extracted.tzinfo is None or extracted.utcoffset() is None
            or extracted > clock + timedelta(minutes=2) or extracted < clock - timedelta(minutes=90)):
        reasons.append("HORARIO_DE_EXTRACAO_NAO_COMPROVADO_OU_DEFASADO")
    # The raw upload requested here is not a legacy one-status export. In
    # absence of either category, don't turn a filter mistake into a fresh feed.
    if not launched or not pre_rows:
        reasons.append("STATUS_PRE_NOTA_OU_NOTA_LANCADA_AUSENTE")
    if any(row["numero_nf"] is None for row in launched):
        reasons.append("NOTA_LANCADA_SEM_NUMERO")
    if baseline is not None and not continuity_ok:
        reasons.append("CONTINUIDADE_HISTORICA_NAO_COMPROVADA")
    manual_reasons = []
    if baseline is not None and continuity_ok is not True:
        manual_reasons.append("CONTINUIDADE_HISTORICA_NAO_COMPROVADA")
    if (stamp is None or stamp > clock + timedelta(minutes=2) or stamp < clock - timedelta(minutes=90)
            or (previous_extracted_at is not None and (
                previous_extracted_at.tzinfo is None or stamp < previous_extracted_at))):
        manual_reasons.append("METADADOS_XLSX_ANTIGOS_OU_NAO_COMPROVADOS")
    if not launched or not pre_rows:
        manual_reasons.append("STATUS_PRE_NOTA_OU_NOTA_LANCADA_AUSENTE")
    if any(row["numero_nf"] is None for row in launched):
        manual_reasons.append("NOTA_LANCADA_SEM_NUMERO")
    return PreparedMesReport(
        workbook_extracted_at=stamp, manual_usable=not manual_reasons,
        manual_reasons=tuple(manual_reasons), raw_sha256=sha256(raw).hexdigest(), counts=dict(counts), source_rows=source_rows,
        pre_notes_xlsx=_write_pre_notes(pre_rows, title), launched=tuple(launched), all_rows=tuple(all_rows),
        continuity_ok=continuity_ok, continuity_missing=missing,
        integral=not reasons, reasons=tuple(reasons), extracted_at=extracted,
    )


def publish_mes_nf_report(prepared: PreparedMesReport, *,
                          publish_pre_notes: Callable[[str, str, bytes], str],
                          publish_launched: Callable[[dict], Mapping]) -> dict:
    """Only proven integral uploads proceed. Publish guarded atomic RPC first;
    if it fails, never write pre-notes. Two stores cannot share a transaction:
    report a partial failure honestly, retry the *same* raw extraction idempotently.
    """
    result = {"counts": prepared.counts, "coverage_integral": prepared.integral,
              "reasons": prepared.reasons, "continuity_missing": prepared.continuity_missing}
    if not prepared.integral:
        return {**result, "status": "COBERTURA_NAO_COMPROVADA", "published": False}
    if prepared.pre_notes_xlsx is None:
        raise ValueError("Pré-notas derivadas ausentes; nenhuma base foi publicada.")
    payload = prepared.rpc_payload()
    receipt = publish_launched(payload)
    if (not isinstance(receipt, Mapping) or receipt.get("status") not in {"RECEBIDA","JA_RECEBIDA"}
            or receipt.get("cobertura_integral") is not True or not receipt.get("carga_id")
            or (receipt.get("status") == "RECEBIDA" and receipt.get("total_origem") != len(prepared.launched))):
        raise RuntimeError("MES: confirmação integral da RPC ausente. Pré-notas preservadas.")
    result["launched_receipt"] = dict(receipt)
    try:
        result["pre_notes_receipt"] = publish_pre_notes(
            "mes_pre_notas", "MES_pre_notas.xlsx", prepared.pre_notes_xlsx)
    except Exception as exc:
        return {**result, "status": "NOTAS_LANCADAS_RECEBIDAS_PRE_NOTAS_PENDENTES",
                "published": False, "pre_notes_error": str(exc)}
    return {**result, "status": "PUBLICADO", "published": True}


def publish_manual_mes_nf_report(prepared: PreparedMesReport, *,
                                 publish_pre_notes: Callable[[str, str, bytes], str],
                                 publish_overlay: Callable[[dict], Mapping]) -> dict:
    """Manual workbook can ONLY contribute positive evidence to a separate
    overlay. Its absence proves nothing. A fresh integral snapshot produced by
    the official routine remains mandatory in the actual charging gate.
    The server callback must authenticate, validate provenance/time and store
    the overlay independently; NEVER substitute nf_registrar_mes_lancadas.
    """
    result = {"counts": prepared.counts, "coverage_integral": False,
              "reasons": prepared.manual_reasons,
              "continuity_missing": prepared.continuity_missing}
    if not prepared.manual_usable:
        return {**result, "status": "COBERTURA_NAO_COMPROVADA", "published": False}
    if prepared.pre_notes_xlsx is None or prepared.workbook_extracted_at is None:
        raise ValueError("Pré-notas ou metadados ausentes; nenhuma base foi publicada.")
    payload = {
        "p_extraido_em": prepared.workbook_extracted_at.isoformat(),
        "p_sha256": prepared.raw_sha256,
        "p_registros": list(prepared.all_rows),
        "p_total_origem": prepared.source_rows,
    }
    receipt = publish_overlay(payload)
    if isinstance(receipt, Mapping) and receipt.get("status") == "COBERTURA_NAO_COMPROVADA":
        return {**result, "status": "COBERTURA_NAO_COMPROVADA", "published": False,
                "reasons": tuple(receipt.get("reasons") or ["CONTINUIDADE_HISTORICA_NAO_COMPROVADA"])}
    if (not isinstance(receipt, Mapping) or receipt.get("status") not in {"RECEBIDA","JA_RECEBIDA"}
            or receipt.get("somente_supressao") is not True or receipt.get("continuity_ok") is not True
            or not receipt.get("overlay_id")
            or receipt.get("total_origem") != len(prepared.launched)):
        raise RuntimeError("MES: confirmação da evidência adicional ausente. Pré-notas preservadas.")
    result["overlay_receipt"] = dict(receipt)
    try:
        result["pre_notes_receipt"] = publish_pre_notes(
            "mes_pre_notas", "MES_pre_notas.xlsx", prepared.pre_notes_xlsx)
    except Exception as exc:
        return {**result, "status": "EVIDENCIA_RECEBIDA_PRE_NOTAS_PENDENTES",
                "published": False, "pre_notes_error": str(exc)}
    return {**result, "status": "PUBLICADO_COM_EVIDENCIA_ADICIONAL", "published": True}


def publish_manual_mes_upload(file_name: str, raw: bytes, *,
                              publish_pre_notes=None, publish_overlay=None, now=None):
    """Single-upload Monitor entry. The authenticated server verifies continuity
    (receiving all input statuses, not returning the private baseline), and
    the client must not use the official integral RPC for this upload.
    """
    if not str(file_name).lower().endswith(".xlsx"):
        raise ValueError("Envie o Excel .xlsx original do MES.")
    prepared = prepare_mes_nf_report(raw, now=now)
    if publish_pre_notes is None:
        from data_store import save_public_nf_report
        publish_pre_notes = save_public_nf_report
    if publish_overlay is None:
        publish_overlay = _submit_overlay_server
    return publish_manual_mes_nf_report(prepared, publish_pre_notes=publish_pre_notes,
                                       publish_overlay=publish_overlay)


def _submit_overlay_server(payload):
    """Server-side Streamlit call. No browser client or secret exposure."""
    import os
    import requests
    from data_store import CENTRAL_SUPABASE_URL, CENTRAL_SUPABASE_ANON_KEY
    secret = os.getenv("MONITOR_MES_INGEST_SECRET", "").strip()
    if not secret:
        try:
            import streamlit as st
            secret = str(st.secrets.get("MONITOR_MES_INGEST_SECRET", "")).strip()
        except Exception:
            pass
    if len(secret) < 32:
        return {"status":"COBERTURA_NAO_COMPROVADA",
                "reasons":["SERVICO_MES_MANUAL_NAO_CONFIGURADO"]}
    try:
        response = requests.post(
            CENTRAL_SUPABASE_URL + "/functions/v1/nf-mes-manual-ingest",
            headers={"Authorization":f"Bearer {CENTRAL_SUPABASE_ANON_KEY}",
                     "apikey":CENTRAL_SUPABASE_ANON_KEY,
                     "x-monitor-mes-secret":secret}, json=payload, timeout=60,
        )
        if not response.ok:
            return {"status":"COBERTURA_NAO_COMPROVADA",
                    "reasons":["SERVICO_MES_MANUAL_INDISPONIVEL"]}
        result = response.json()
        if not isinstance(result, dict):
            raise ValueError
        return result
    except (requests.RequestException, ValueError):
        return {"status":"COBERTURA_NAO_COMPROVADA",
                "reasons":["SERVICO_MES_MANUAL_INDISPONIVEL"]}
