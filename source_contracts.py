"""Versioned input contracts for the Monitor's spreadsheet sources.

Fixed positions match the downstream readers, not a file name or extension.
Header-only, name-based sources can move columns when their readers allow it.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
import math
import re

from openpyxl.utils import get_column_letter, column_index_from_string
from report_layout import _key, validate_planning_matrix


FIXED = {
    "analitico": (2, "A:CODIGO|B:TP|D:DESCRICAO|G:ARMZ|H:SALDO EM ESTOQUE|I:EMPENHO PARA REQ/PV/RESERVA|J:ESTOQUE DISPONIVEL|K:VALOR EM ESTOQUE|M:DESCRICAO DO ARMAZEM"),
    "endereco": (2, "A:Produto|B:Armazem|D:Endereco|F:Lote|H:Quantidade|I:Empenho"),
    "sc": (2, "A:Numero SC|C:Produto|D:Descricao|I:Centro Custo|K:Entrega SC|N:Saldo SC"),
    "pc": (2, "A:Num.PC|H:Produto|J:Descricao|M:Entrega|N:Quantidade|S:Qtd.Entregue|V:Centro Custo"),
    "pre_nota": (2, "A:Numero|F:Produto|G:Descricao|I:Quantidade"),
    "pmp": (1, "A:ORDEM DE PRODUÇÃO|C:CÓDIGO|D:DESCRIÇÃO|M:DATA ENTREGA CLIENTE|O:DATA DE EXPEDIÇÃO|P:STATUS|Q:UNIFICADO"),
    "h001": (1, "F:Produto|H:Material|I:Descricao|L:Qtde_Necessaria"),
    "cadastros": (2, "A:Grupo|B:Codigo|C:Descricao|D:Tipo|E:Unidade|M:Ult. Preco"),
    "nf": (2, "A:DIGITACAO|B:EMISSSAO/EMISSAO|C:SERIE|D:DOCUMENTO|E:FORNECEDOR|F:NOME|G:C.R.|H:DESC. C.R.|I:NATUREZA|L:CODIGO|M:PRODUTO|AE:TES|AF:ARMAZEM"),
    "mes_pre_notas": (1, "A:Data|B:Recebedor|C:Nota fiscal|D:Razão social|E:CNPJ|F:Status"),
    "movimentacao": (1, "A:FILIAL|B:DOCUMENTO|C:TM/TESA/TES|D:PRODUTO|E:UM|F:CF|G:QTD/QUANTIDADE|H:CUSTO|I:OP|J:EMISSAO/DATAEMISSAO|K:USUARIO|L:ARMAZEM/ARMZ"),
}
KARDEX_KEYS = {"kardex_s2", "kardex_ep", "kardex_e2"}
KARDEX_HEADER = (
    "A:Codigo/Cod. Produto|B:Descricao|C:Um|D:Tipo|E:Grupo|F:Custo Medio|G:Qtd. Saldo|H:Vlr.Total Saldo|"
    "I:POSICAO IPI|J:ENDERECO|K:OPERACAO DATA/DATA|L:ARM./ARMAZEM|M:TES|N:C.F|O:DOCUMENTO NUMERO|"
    "Q:ENTRADAS QUANTIDADE|S:ENTRADAS CUSTO TOTAL|U:CUSTO MEDIO DO MOVIMENTO|"
    "W:SAIDAS QUANTIDADE|Y:SAIDAS CUSTO TOTAL|AA:SALDO QUANTIDADE|AC:SALDO VALOR TOTAL|AE:CLI,FOR, CC, PJ, OP ou OS"
)
OPS = {
    "OP": "Ord Producao/Ordem Producao/Ordem de Produção/Ord de Produção/Ord Prod/Ordem Prod/OP/Num OP/Número da OP",
    "Produto": "Produto/Cod Produto/Codigo Produto/Cod Material/Codigo Material/Codigo Item",
    "Quantidade": "Quantidade/QTD/QTD Movimentada/Quant Movimentada/Quantidade Movimentada",
    "Data": "DT Emissao/Data Emissao/DT Movimento/Data Movimento/DT Baixa/Data Baixa",
    "Lote": "Lote/Num Lote/Numero Lote/Lote Produto/Cod Lote/Codigo Lote",
    "Tipo RE/DE": "Tipo RE DE/Tipo Movimento/Tipo Mov/Tipo Requisicao Devolucao",
    "TES": "TP Movimento/TP Movim/TES/Cod TES/Codigo TES/TP Mov/Tipo TES",
}
GENERAL = (
    "Projeto", "Código", "Descrição", "Última solicitação", "Qtd. necessária", "Qtd. atendida",
    "Resp. separação", "Data de separação", "Resp. conferência", "Data de conferência", "Qtd. pendências",
)
ALL_SOURCES = frozenset(FIXED) | KARDEX_KEYS | {"ops", "relatorio_geral", "for001", "for022"}

# (anchor, numeric columns, date columns); optional empty cells remain empty.
TYPED = {
    "analitico": ("A", "H I J K", ""),
    "endereco": ("A", "H I", ""),
    "sc": ("C", "N", "K"),
    "pc": ("H", "N S", "M"),
    "pre_nota": ("F", "I", ""),
    "pmp": ("A", "", "M O"),
    "h001": ("H", "L", ""),
    "cadastros": ("B", "M", ""),
    "nf": ("D", "", "A B"),
    "movimentacao": ("D", "G H", "J"),
    "for001": ("A", "", "M N"),
    "for022": ("A", "", "T U V"),
}
_EMPTY = {"", "-", "–", "—", "N/A", "#N/A", "N/D", "NAN", "NAT", "NONE", "NULL", "0"}


def _at(row, pos):
    return row[pos - 1] if len(row) >= pos else None


def _blank(value):
    return value is None or str(value).strip().upper() in _EMPTY


def _number(value):
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float, Decimal)):
        return math.isfinite(float(value))
    raw = str(value).strip().replace("\u00a0", "").replace(" ", "")
    if "," in raw and "." in raw:
        raw = raw.replace(".", "").replace(",", ".") if raw.rindex(",") > raw.rindex(".") else raw.replace(",", "")
    else:
        raw = raw.replace(",", ".")
    return bool(re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", raw))


def _date(value):
    if isinstance(value, date):
        return True
    s = str(value).strip()
    if re.fullmatch(r"\d{5}(?:[.,]\d+)?", s):
        return 20000 <= float(s.replace(",", ".")) <= 90000
    try:
        datetime.fromisoformat(s.replace("Z", "+00:00"))
        return bool(re.match(r"^\d{4}-\d{2}-\d{2}", s))
    except ValueError:
        pass
    m = re.match(r"^(\d{1,2}/\d{1,2}/\d{2,4})(?:[ T].*)?$", s)
    if m:
        try:
            datetime.strptime(m[1], "%d/%m/%Y" if len(m[1].split("/")[-1]) == 4 else "%d/%m/%y")
            return True
        except ValueError:
            pass
    return False


def _fixed(header, spec, prefix):
    tokens = [_key(v) for v in header]
    errors = []
    for item in spec.split("|"):
        letter, label = item.split(":", 1)
        pos = column_index_from_string(letter)
        tokens_ok = {_key(v) for v in label.split("/")} if "EMPENHO PARA" not in label else {_key(label)}
        matches = [i for i, token in enumerate(tokens, 1) if token in tokens_ok]
        shown = label.split("/")[0] if "EMPENHO PARA" not in label else label
        if len(matches) > 1:
            errors.append(f'"{shown}" duplicado em ' + ", ".join(map(get_column_letter, matches)))
        elif matches != [pos]:
            found = f"está em {get_column_letter(matches[0])}" if matches else "não encontrado"
            errors.append(f'{letter}: "{shown}" {found}')
    if errors:
        raise ValueError(prefix + ": " + "; ".join(errors) + ".")


def _named(header, labels, prefix, *, exact=False):
    resolved = {}
    failures = []
    for label, aliases in labels.items():
        allowed = aliases.split("/")
        if exact:
            found = [i for i, v in enumerate(header, 1) if str(v or "").strip() in allowed]
        else:
            keys = {_key(x) for x in allowed}
            found = [i for i, v in enumerate(header, 1) if _key(v) in keys]
        if len(found) != 1:
            failures.append(f'"{label}" ' + ("duplicado" if found else "ausente"))
        else:
            resolved[label] = found[0]
    if len(set(resolved.values())) != len(resolved):
        failures.append("uma mesma coluna corresponde a dois campos")
    if failures:
        raise ValueError(prefix + ": " + "; ".join(failures) + ".")
    return resolved


def _where(source, sheet, line):
    return f'{source.upper()} · aba "{sheet["name"]}", linha {line}'


def _data(source, sheet, header_index, anchor, numbers=(), dates=(), *, require_data=True):
    rows = sheet.get("rows") or []
    h = rows[header_index]
    number_map = sheet.get("row_numbers")
    found = False
    for i in range(header_index + 1, len(rows)):
        row = rows[i]
        item = _at(row, anchor)
        if _blank(item) or _key(item) == _key(_at(h, anchor)):
            continue
        # Protheus report footers are not product rows.
        if _key(item).startswith(("TOTAL", "SUBTOTAL", "FIMDORELATORIO")):
            continue
        found = True
        for positions, validator, expected in ((numbers, _number, "número"), (dates, _date, "data")):
            for pos in positions:
                value = _at(row, pos)
                if not _blank(value) and not validator(value):
                    line = number_map[i] if number_map else i + 1
                    raise ValueError(f'{_where(source, sheet, line)}: {get_column_letter(pos)} ("{_at(h, pos)}") deve conter {expected}.')
    if require_data and not found:
        raise ValueError(f"{_where(source, sheet, header_index + 1)}: não há registros após o cabeçalho.")


def _cols(letters):
    return tuple(column_index_from_string(x) for x in letters.split())


def _sheet(sheets, name):
    options = [s for s in sheets if s["name"] == name]
    if len(options) != 1:
        raise ValueError(f'Aba obrigatória "{name}" não encontrada ou duplicada.')
    return options[0]


def validate_spreadsheet(source, sheets):
    if source not in ALL_SOURCES:
        raise ValueError(f"{source.upper()}: fonte sem contrato de planilha; carga bloqueada.")
    if not sheets:
        raise ValueError(f"{source.upper()}: não há abas legíveis.")
    if source in {"for001", "for022"}:
        validate_planning_matrix(source, sheets)
        sh = _sheet(sheets, "PAINEL" if source == "for001" else "Datas esperadas")
        a, n, d = TYPED[source]
        _data(source, sh, 4 if source == "for001" else 0, _cols(a)[0], _cols(n), _cols(d))
    elif source == "relatorio_geral":
        sh = _sheet(sheets, "Geral")
        names = {x: x for x in GENERAL} | {"Lote": "Lote/Batch"}
        rows = sh.get("rows") or []
        cols = _named(rows[0] if rows else (), names, _where(source, sh, 1), exact=True)
        _data(source, sh, 0, cols["Projeto"],
              tuple(cols[x] for x in ("Qtd. necessária", "Qtd. atendida", "Qtd. pendências")),
              tuple(cols[x] for x in ("Última solicitação", "Data de separação", "Data de conferência")))
    elif source in KARDEX_KEYS or source == "ops":
        matches = 0
        is_kardex = source in KARDEX_KEYS
        ops_aliases = [{_key(x) for x in aliases.split("/")} for aliases in OPS.values()]
        movable_quantities = _cols("Q S U W Y AA AC")
        for sh in sheets:
            rows = sh.get("rows") or []
            physical_lines = sh.get("row_numbers")
            headers = []
            for i, row in enumerate(rows):
                # Report headers can repeat at every printed page.
                if is_kardex:
                    marker = _key(_at(row, 1)) in {"CODIGO", "CODPRODUTO"} or _key(_at(row, 13)) == "TES"
                    if not marker:
                        continue
                else:
                    if not any(isinstance(v, str) and v for v in row):
                        continue
                    tokens = {_key(v) for v in row}
                    if sum(bool(x & tokens) for x in ops_aliases) < 4:
                        continue
                line = physical_lines[i] if physical_lines else i + 1
                if is_kardex:
                    _fixed(row, KARDEX_HEADER, _where(source, sh, line))
                    headers.append((i, None))
                else:
                    cols = _named(row, OPS, _where(source, sh, line))
                    headers.append((i, cols))
                matches += 1
            for h, (i, cols) in enumerate(headers):
                end = headers[h + 1][0] if h + 1 < len(headers) else len(rows)
                if is_kardex:
                    for pos in range(i + 1, end):
                        row = rows[pos]
                        if _blank(_at(row, 11)) and _blank(_at(row, 13)):
                            continue
                        line = physical_lines[pos] if physical_lines else pos + 1
                        if not _date(_at(row, 11)):
                            raise ValueError(f"{_where(source, sh, line)}: K deve conter a data da operação.")
                        for col in movable_quantities:
                            value = _at(row, col)
                            if not _blank(value) and not _number(value):
                                raise ValueError(f"{_where(source, sh, line)}: {get_column_letter(col)} deve conter número.")
                else:
                    _data(source, {**sh, "rows": rows[:end]}, i,
                          cols["OP"], (cols["Quantidade"],), (cols["Data"],), require_data=False)
        if not matches:
            raise ValueError(f"{source.upper()}: não encontrei um cabeçalho de movimentações compatível.")
    else:
        line, spec = FIXED[source]
        sh = sheets[0]
        if source == "pc":
            candidates = [s for s in sheets if "PEDIDODECOMPRAS" in _key(s["name"])
                          and "AUTORIZ" in _key(s["name"]) and "NAOAUTORIZ" not in _key(s["name"])]
            if len(candidates) != 1:
                raise ValueError("P.C: esperada uma única aba de pedidos de compras autorizados.")
            sh = candidates[0]
        rows = sh.get("rows") or []
        _fixed(rows[line - 1] if len(rows) >= line else (), spec, _where(source, sh, line))
        if source in TYPED:
            a, n, d = TYPED[source]
            _data(source, sh, line - 1, _cols(a)[0], _cols(n), _cols(d))
