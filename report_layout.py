"""Contracts for the planning workbooks consumed by Setta apps."""
from __future__ import annotations

from io import BytesIO
from pathlib import Path
import re
import unicodedata

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

PLANNING_SHEETS = {"for001": ("PAINEL", 5), "for022": ("Datas esperadas", 1)}
PLANNING_EXTENSIONS = ("xlsx", "xlsm", "xltx")
_OP = ("OP", "ORDEM PRODUÇÃO", "ORDEM DE PRODUÇÃO")
_RULES = {
    "for001": (
        ("OP", _OP, 1),
        ("DATA - CLIENTE", ("DATA - CLIENTE", "DATA DE ENTREGA - CLIENTE", "DATA ENTREGA CLIENTE"), 13),
        ("DT MRP", ("DT MRP", "DATA MRP"), 14),
        ("CONDIÇÃO", ("CONDIÇÃO",), 15),
    ),
    # Some downstream consumers still read by position. A moved header must
    # be rejected, not silently remapped only in the Monitor.
    "for022": (
        ("OP", _OP, 1),
        ("SEPARAÇÃO", ("SEPARAÇÃO", "DATA DE SEPARAÇÃO", "DATA SEPARAÇÃO"), 20),
        ("MONTAGEM_INICIO", ("MONTAGEM_INICIO",), 21),
        ("MONTAGEM_FIM", ("MONTAGEM_FIM",), 22),
    ),
}


def _key(value: object) -> str:
    return re.sub("[^A-Z0-9]", "", unicodedata.normalize("NFKD", str(value or "")).upper())


def _validate(source_key: str, names, read_header) -> None:
    sheet, line = PLANNING_SHEETS[source_key]
    prefix = f"{source_key.upper()} · aba \"{sheet}\", linha {line}"
    # Match the exact worksheet name used by the Conversor MRP.
    if sheet not in names:
        raise ValueError(f'{source_key.upper()}: falta a aba obrigatória "{sheet}".')
    header = list(read_header(sheet, line))
    tokens = [_key(value) for value in header]
    problems = []
    if source_key == "for001" and not any(tokens[14:]):
        problems.append("layout incompleto (o FOR001 exige ao menos 15 colunas)")
    for label, names, position in _RULES[source_key]:
        aliases = {_key(name) for name in names}
        matches = [i for i, cell in enumerate(tokens, 1) if cell in aliases]
        expected = f" (coluna {get_column_letter(position)})" if position else ""
        if not matches:
            problems.append(f'falta "{label}"{expected}')
        elif len(matches) > 1:
            columns = ", ".join(map(get_column_letter, matches))
            problems.append(f'"{label}" duplicado nas colunas {columns}')
        elif position and matches[0] != position:
            problems.append(
                f'"{label}" está em {get_column_letter(matches[0])}, mas deve estar em '
                f'{get_column_letter(position)}'
            )
    if problems:
        raise ValueError(f"{prefix}: " + "; ".join(problems) + ".")


def validate_planning_upload(source_key: str, filename: str, raw: bytes) -> None:
    """Quick preview using only the worksheet and row needed for the contract."""
    if source_key not in PLANNING_SHEETS:
        return
    if Path(filename).suffix.lower().lstrip(".") not in PLANNING_EXTENSIONS:
        raise ValueError(f"{source_key.upper()}: use a planilha Excel original (.xlsx, .xlsm ou .xltx).")
    try:
        workbook = load_workbook(BytesIO(raw), read_only=True, data_only=True, keep_links=False)
    except Exception as exc:
        raise ValueError(f"{source_key.upper()}: o arquivo não é uma planilha Excel legível.") from exc
    try:
        def read(sheet, line):
            ws = workbook[sheet]
            ws.reset_dimensions()
            return next(ws.iter_rows(min_row=line, max_row=line, values_only=True), ())
        _validate(source_key, workbook.sheetnames, read)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"{source_key.upper()}: não foi possível ler o cabeçalho da planilha.") from exc
    finally:
        workbook.close()


def validate_planning_matrix(source_key: str, sheets: list[dict]) -> None:
    """Check the actual normalized rows that will reach consumers."""
    if source_key not in PLANNING_SHEETS:
        return
    by_name = {sheet["name"]: sheet.get("rows") or [] for sheet in sheets}
    def read(sheet, line):
        rows = by_name[sheet]
        return rows[line - 1] if len(rows) >= line else ()
    _validate(source_key, by_name, read)
