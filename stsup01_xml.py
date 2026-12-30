"""Converte o SpreadsheetML 2003 do STSUP01 sem Excel nem macros.

A conversão gera XLSX determinístico: as mesmas células de entrada mantêm
o hash da carga convertida, evitando versões duplicadas na Central.
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path
import re
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from defusedxml.ElementTree import iterparse
from defusedxml.common import DefusedXmlException
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ERROR_CODES

SS = "{urn:schemas-microsoft-com:office:spreadsheet}"
MAX_BYTES = 200 * 1024 * 1024
MAX_ROWS = 250_000
MAX_COLS = 128
MAX_CELLS = 8_000_000
FIXED_TIME = datetime(2000, 1, 1)
NUMBER_LIMIT = Decimal("1e100")
EXCEL_ERRORS = frozenset(ERROR_CODES)


def _index(value, default, limit):
    if value is None:
        if default > limit:
            raise ValueError("Quantidade de linhas ou colunas XML acima do limite.")
        return default
    if not re.fullmatch(r"[0-9]{1,7}", str(value)):
        raise ValueError("Índice de linha ou coluna XML inválido.")
    n = int(value)
    if n < default or n > limit:
        raise ValueError("Índice de linha ou coluna XML fora do limite.")
    return n


def _value(cell, sheet):
    if SS + "Formula" in cell.attrib:
        raise ValueError("O STSUP01 XML não pode conter fórmulas.")
    data = cell.find(SS + "Data")
    if data is None:
        return None
    kind = data.get(SS + "Type", "String")
    value = (data.text or "") if not len(data) else "".join(data.itertext())
    if kind == "String":
        if len(value) > 32767:
            raise ValueError("Célula XML acima do limite do Excel.")
        # A própria planilha write-only transforma str em célula de texto e
        # reutiliza um objeto Cell. Criar um WriteOnlyCell por texto é caro
        # em relatórios grandes; force o tipo apenas onde a inferência do
        # openpyxl transformaria texto em fórmula/erro. Zeros continuam str.
        if value.startswith("=") or value in EXCEL_ERRORS:
            result = WriteOnlyCell(sheet, value=value)
            result.data_type = "s"
            return result
        return value
    if kind == "Number":
        if not value or len(value) > 100:
            raise ValueError("Número inválido no STSUP01 XML.")
        try:
            number = Decimal(value)
            if not number.is_finite() or abs(number) >= NUMBER_LIMIT:
                raise ValueError
        except (InvalidOperation, ValueError) as exc:
            raise ValueError("Número inválido no STSUP01 XML.") from exc
        return int(number) if number == number.to_integral_value() else number
    if kind == "DateTime":
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("Data inválida no STSUP01 XML.") from exc
        return dt.replace(tzinfo=None)  # data de origem, sem deslocamento de fuso
    if kind == "Boolean" and value in {"0", "1"}:
        return value == "1"
    raise ValueError("Tipo de célula XML não suportado.")


def _canonical_xlsx(raw: bytes) -> bytes:
    output = BytesIO()
    with ZipFile(BytesIO(raw)) as source, ZipFile(output, "w") as target:
        for name in source.namelist():
            data = source.read(name)
            if name == "docProps/core.xml":
                # openpyxl atualiza 'modified' a cada save. Preserve os
                # prefixos XML originais e fixe somente o conteúdo do metadado.
                data, count = re.subn(
                    rb"(<dcterms:modified[^>]*>)[^<]*(</dcterms:modified>)",
                    rb"\g<1>2000-01-01T00:00:00Z\g<2>", data, count=1,
                )
                if count != 1:
                    raise ValueError("Metadado XLSX inesperado.")
            info = ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            target.writestr(info, data, compress_type=ZIP_DEFLATED, compresslevel=6)
    return output.getvalue()


def convert_stsup01_xml(file_name: str, raw: bytes) -> tuple[str, bytes]:
    if not raw or len(raw) > MAX_BYTES:
        raise ValueError("Planilha XML vazia ou acima de 200 MB.")
    wb = Workbook(write_only=True)
    wb.properties.created = FIXED_TIME
    wb.properties.modified = FIXED_TIME
    sheet = None
    table = None
    row_number = 0
    total_cells = 0
    stack = []
    try:
        for event, element in iterparse(
            BytesIO(raw), events=("start", "end"),
            forbid_dtd=True, forbid_entities=True, forbid_external=True,
        ):
            if event == "start":
                if not stack and element.tag != SS + "Workbook":
                    raise ValueError("Envie a planilha XML do STSUP01, não XML de NF-e/CT-e.")
                stack.append(element)
                if element.tag == SS + "Worksheet":
                    if sheet is not None or len(stack) != 2:
                        raise ValueError("O STSUP01 XML deve conter uma única planilha.")
                    sheet = wb.create_sheet("1-Entradas")
                if element.tag == SS + "Table":
                    if sheet is None or table is not None or len(stack) != 3:
                        raise ValueError("Estrutura de tabela XML inválida.")
                    table = element
                continue
            if element.tag == SS + "Row":
                if len(stack) != 4 or stack[-2] is not table or sheet is None:
                    raise ValueError("Linha fora da tabela STSUP01.")
                next_row = _index(element.get(SS + "Index"), row_number + 1, MAX_ROWS)
                while row_number + 1 < next_row:
                    sheet.append([None])
                    row_number += 1
                row = []
                for cell in element.findall(SS + "Cell"):
                    col = _index(cell.get(SS + "Index"), len(row) + 1, MAX_COLS)
                    row.extend([None] * (col - len(row) - 1))
                    row.append(_value(cell, sheet))
                    merge = cell.get(SS + "MergeAcross")
                    if merge is not None:
                        if not str(merge).isdigit() or int(merge) > MAX_COLS - len(row):
                            raise ValueError("Mesclagem XML fora do limite.")
                        row.extend([None] * int(merge))
                    if len(row) > MAX_COLS:
                        raise ValueError("Quantidade de colunas XML acima do limite.")
                total_cells += len(row)
                if total_cells > MAX_CELLS:
                    raise ValueError("Planilha XML acima do limite de células.")
                sheet.append(row or [None])
                row_number += 1
                table.remove(element)
                element.clear()
            stack.pop()
        if sheet is None or table is None or row_number < 3:
            raise ValueError("Planilha XML do STSUP01 vazia ou incompleta.")
        buffer = BytesIO()
        wb.save(buffer)
        converted = _canonical_xlsx(buffer.getvalue())
    except (ET.ParseError, DefusedXmlException) as exc:
        raise ValueError("Planilha XML inválida ou insegura. A base anterior foi preservada.") from exc
    finally:
        if sheet is not None and not sheet.closed:
            sheet.close()
        wb.close()
    safe_name = Path(str(file_name).replace("\\", "/")).stem
    return (safe_name[:150] or "STSUP01") + ".convertido.xlsx", converted
