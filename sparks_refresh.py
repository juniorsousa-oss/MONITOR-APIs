"""Valida a solicitação do Monitor e enfileira, sem atualizar fontes diretamente."""
from __future__ import annotations

import hmac
import re
from typing import Any

SOURCES = (
    ("mes_pre_notas", "Pré-notas MES"),
    ("relatorio_geral", "Relatório Geral"),
    ("pmp", "PMP"),
)
SOURCE_KEYS = frozenset(key for key, _ in SOURCES)
_PIN = re.compile(r"[0-9]{12,32}\Z")


def pin_configured(pin: str) -> bool:
    return bool(_PIN.fullmatch(pin))


def enqueue(client: Any, source_key: str, entered_pin: str, configured_pin: str) -> dict:
    if source_key not in SOURCE_KEYS:
        return {"result": "unsupported"}
    if client is None or not pin_configured(configured_pin):
        return {"result": "unavailable"}
    approved = bool(_PIN.fullmatch(entered_pin)) and hmac.compare_digest(
        entered_pin, configured_pin
    )
    response = client.rpc(
        "setta_sparks_enqueue_refresh", {"p_source": source_key, "p_pin_ok": approved}
    ).execute()
    rows = response.data
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise RuntimeError("Resposta de solicitação inesperada.")
    return rows[0]
