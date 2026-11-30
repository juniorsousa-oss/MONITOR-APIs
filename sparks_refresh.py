"""Cliente da entrada pública da fila de atualizações; não atualiza as fontes."""
from __future__ import annotations

import json
from urllib.error import URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _post_queue(url: str, headers: dict, source: str) -> dict:
    request = Request(url, data=json.dumps({'source': source}).encode('utf-8'),
                      headers={**headers, 'Content-Type': 'application/json'}, method='POST')
    with build_opener(_NoRedirect).open(request, timeout=8) as response:
        if response.status != 200:
            return {}
        return json.loads(response.read(1024))

SOURCES = (
    ("mes_pre_notas", "Pré-notas MES"),
    ("relatorio_geral", "Relatório Geral"),
    ("pmp", "PMP"),
)
SOURCE_KEYS = frozenset(key for key, _ in SOURCES)
RESULTS = frozenset(("queued", "already_active", "cooldown", "limit", "busy"))


def request_update(source_key: str, central_url: str, publishable_key: str) -> str:
    if source_key not in SOURCE_KEYS:
        return "unsupported"
    if not central_url or not publishable_key:
        return "unavailable"
    try:
        payload = _post_queue(
            f"{central_url.rstrip('/')}/functions/v1/setta-sparks-public-refresh",
            {"apikey": publishable_key, "Authorization": f"Bearer {publishable_key}"},
            source_key,
        )
        result = payload.get("result") if isinstance(payload, dict) else None
        return result if isinstance(result, str) and result in RESULTS else "unavailable"
    except (ValueError, OSError, URLError):
        return "unavailable"
