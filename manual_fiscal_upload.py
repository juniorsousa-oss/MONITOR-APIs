"""Fiscal reports in the authorized central batch, using the public fiscal pipelines.

The public tab remains unchanged. The calling manual batch must audit every
publication with ManualAuthorizer. No raw mixed MES workbook is ever passed to
the generic source save, and no individual fiscal XML is a Protheus report.
"""
from __future__ import annotations

from pathlib import Path
import re

import data_store as store
from mes_nf_report import PRE, prepare_mes_nf_report, publish_manual_mes_upload
from stsup01_xml import convert_stsup01_xml


def preview_manual_fiscal(source_key: str, filename: str, raw: bytes) -> int:
    if source_key == "mes_pre_notas":
        if Path(filename).suffix.lower() != ".xlsx":
            raise ValueError("Envie o Excel .xlsx original do MES.")
        prepared = prepare_mes_nf_report(raw)
        # Both the legacy filtered export and the mixed original are supported
        # by the dedicated publisher. Continuity is checked server-side there.
        if not prepared.counts[PRE] or not (
            prepared.counts[PRE] == prepared.source_rows or prepared.manual_usable
        ):
            raise ValueError("Exporte o relatório de conferência do MES sem filtros ou apenas Pré-nota lançada.")
        return prepared.source_rows
    if source_key == "nf":
        if Path(filename).suffix.lower() == ".xml":
            filename, raw = convert_stsup01_xml(filename, raw)
        _, count = store.build_normalized_source(
            "nf", filename, raw, strict_layout=True, validate_only=True,
        )
        if not count:
            raise ValueError("Relatório NF sem registros.")
        return count
    raise ValueError("Fonte fiscal não reconhecida.")


def publish_manual_fiscal(source_key: str, filename: str, raw: bytes) -> dict:
    if source_key == "mes_pre_notas":
        result = publish_manual_mes_upload(filename, raw)
        if not result.get("published"):
            if result.get("status") == "EVIDENCIA_RECEBIDA_PRE_NOTAS_PENDENTES":
                raise ValueError("Evidência adicional recebida; pré-notas pendentes. Reenvie o mesmo arquivo.")
            reasons = {
                "CONTINUIDADE_HISTORICA_NAO_COMPROVADA": "O arquivo não contém todo o histórico já conferido.",
                "CARGA_INTEGRAL_OFICIAL_AUSENTE_OU_DEFASADA": "A conferência integral automática precisa ser atualizada.",
                "STATUS_PRE_NOTA_OU_NOTA_LANCADA_AUSENTE": "Exporte o relatório de conferência sem filtros.",
                "EXTRACAO_MANUAL_SUPERADA": "Arquivo já conferido ou desatualizado. Exporte novamente.",
                "SERVICO_MES_MANUAL_INDISPONIVEL": "Conferência temporariamente indisponível.",
                "LIMITE_DE_CARGAS_MANUAIS": "Limite temporário de envios atingido.",
            }
            detail = " ".join(reasons.get(r, "Relatório não validado.") for r in result.get("reasons") or ())
            raise ValueError(f"{detail or 'Relatório não validado.'} Bases anteriores preservadas.")
        receipt = result["pre_notes_receipt"]
    elif source_key == "nf":
        result = {}
        receipt = store.save_public_nf_report("nf", filename, raw)
    else:
        raise ValueError("Fonte fiscal não reconhecida.")
    # Keep the explicit returned version in the authorized audit receipt.
    version = re.search(r"\bv(\d+)\b", str(receipt))
    return {**result, "receipt": receipt, "version": int(version.group(1)) if version else None}
