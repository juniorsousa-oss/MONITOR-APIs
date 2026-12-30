"""Classificação de arquivos fiscais no Monitor, sem I/O de rede.

A extensão não decide entre SpreadsheetML e NF-e/CT-e: a raiz XML segura e
o namespace determinam o destino. A validação de layout do STSUP01 e a
validação fiscal definitiva continuam nas rotas oficiais existentes.
"""
from __future__ import annotations

import csv
import hashlib
import itertools
import io
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from defusedxml.ElementTree import fromstring, iterparse
from defusedxml.common import DefusedXmlException
from xml.etree.ElementTree import ParseError

from openpyxl import load_workbook
from source_contracts import FIXED, _fixed

MAX_REPORT = 200 * 1024 * 1024
MAX_XML = 4 * 1024 * 1024
MAX_ZIP = 120 * 1024 * 1024
MAX_TOTAL_EXPANDED = 200 * 1024 * 1024
MAX_FILES = 1500
MAX_XLSX_EXPANDED = 600 * 1024 * 1024
REPORT_EXTENSIONS = frozenset({".xlsx", ".xls", ".xlsm", ".xltx", ".csv"})
FISCAL_NS = {
    "{http://www.portalfiscal.inf.br/nfe}": ("NF-e", "NFe", "nfeProc", "infNFe", "55"),
    "{http://www.portalfiscal.inf.br/cte}": ("CT-e", "CTe", "cteProc", "infCte", "57"),
}
WORKBOOK = "{urn:schemas-microsoft-com:office:spreadsheet}Workbook"


def _filename(name):
    return PurePosixPath(str(name or "").replace("\\", "/")).name or "arquivo"


def _record(name, destination, result, info):
    return {"ARQUIVO": name, "DESTINO": destination, "RESULTADO": result, "INFORMAÇÃO": info}


def _root_tag(raw):
    try:
        parser = iterparse(
            io.BytesIO(raw), events=("start",),
            forbid_dtd=True, forbid_entities=True, forbid_external=True,
        )
        return next(parser)[1].tag
    except (ParseError, DefusedXmlException, ValueError, LookupError, UnicodeError, StopIteration) as exc:
        raise ValueError("XML inválido ou inseguro.") from exc


def _fiscal_identity(root, *, strict=True):
    """Return document kind and the exact 44-digit key of its own inf element."""
    choices = list(FISCAL_NS.items())
    if not strict:  # suporte ao leitor de chave legado, não à classificação da seleção
        choices += [("", details) for details in FISCAL_NS.values()]
    for ns, (kind, doc, processed, inf, model) in choices:
        if root.tag == ns + processed:
            documents = root.findall(ns + doc)
            document = documents[0] if len(documents) == 1 else None
        elif root.tag == ns + doc:
            document = root
        else:
            continue
        if document is None:
            return kind, ""
        elements = document.findall(ns + inf)
        if len(elements) != 1:
            return kind, ""
        identifier = elements[0].get("Id", "")
        match = re.fullmatch(doc + r"([0-9]{44})", identifier)
        if match and match.group(1)[20:22] == model:
            return kind, match.group(1)
        return kind, ""
    return "", ""


def fiscal_key(raw):
    """Safe, encoding-independent key extraction for the existing incremental API."""
    if not raw or len(raw) > MAX_XML:
        return ""
    try:
        root = fromstring(raw, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except (ParseError, DefusedXmlException, ValueError, LookupError, UnicodeError):
        return ""
    return _fiscal_identity(root, strict=False)[1]


def _looks_like_xml(raw):
    prefix = raw[:256]
    for bom, encoding in ((b"\x00\x00\xfe\xff", "utf-32"), (b"\xff\xfe\x00\x00", "utf-32"),
                          (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16"), (b"\xef\xbb\xbf", "utf-8-sig")):
        if prefix.startswith(bom):
            return prefix.decode(encoding, errors="ignore").lstrip().startswith("<")
    return prefix.lstrip().startswith((b"<", b"\x00<", b"<\x00"))


def _matches_fixed_header(rows, key):
    line, spec = FIXED[key]
    try:
        _fixed(rows[line - 1] if len(rows) >= line else (), spec, key)
        return True
    except ValueError:
        return False


def _spreadsheet_headers(raw, extension):
    """Lê somente o começo das planilhas para reconhecer os contratos existentes."""
    if extension in {".xlsx", ".xlsm", ".xltx"}:
        # Um arquivo Office é ZIP: limite declarado antes de pedir ao leitor que o abra.
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                if sum(member.file_size for member in archive.infolist()) > MAX_XLSX_EXPANDED:
                    raise ValueError("Excel acima do limite descompactado.")
                if len(archive.infolist()) > 10000:
                    raise ValueError("Excel com número excessivo de componentes.")
            book = load_workbook(io.BytesIO(raw), read_only=True, data_only=True, keep_links=False)
            try:
                if len(book.worksheets) > 32:
                    raise ValueError("Excel com número excessivo de planilhas.")
                return [list(sheet.iter_rows(min_row=1, max_row=2, max_col=64, values_only=True))
                        for sheet in book.worksheets]
            finally:
                book.close()
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError("Não foi possível reconhecer os cabeçalhos do Excel.") from exc
    if extension == ".xls":
        try:
            import pandas as pd
            with pd.ExcelFile(io.BytesIO(raw), engine="xlrd") as book:
                if len(book.sheet_names) > 32:
                    raise ValueError("Excel com número excessivo de planilhas.")
                return [book.parse(sheet_name=sheet, header=None, nrows=2, dtype=object).values.tolist()
                        for sheet in book.sheet_names]
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError("Não foi possível reconhecer os cabeçalhos do XLS.") from exc
    if extension == ".csv":
        # O cabeçalho oficial é curto; não materializa o CSV completo.
        for encoding in ("utf-8-sig", "cp1252"):
            try:
                sample = raw[:1024 * 1024].decode(encoding)
            except UnicodeError:
                continue
            candidates = []
            for delimiter in (";", ",", "\t"):
                rows = list(itertools.islice(csv.reader(io.StringIO(sample), delimiter=delimiter), 2))
                if _matches_fixed_header(rows, "nf"):
                    candidates.append(rows)
            if candidates:
                return [candidates[0]]
        raise ValueError("CSV sem cabeçalho compatível com STSUP01.")
    return []


def _classify_spreadsheet(raw, extension):
    sheets = _spreadsheet_headers(raw, extension)
    # Esta seleção é somente Protheus + acervo. A carga do MES fica em seu próprio card.
    if not sheets or not _matches_fixed_header(sheets[0], "nf"):
        raise ValueError("Cabeçalho do STSUP01 não reconhecido; use o card separado para relatórios MES.")
    return "STSUP01"


def classify_file(name, raw):
    """Devolve (destino, nome seguro de envio); não publica nenhuma fonte."""
    if not raw:
        raise ValueError("Arquivo vazio.")
    if len(raw) > MAX_REPORT:
        raise ValueError("Arquivo maior que 200 MB.")
    name = _filename(name)
    extension = PurePosixPath(name).suffix.lower()
    if extension == ".xml" or _looks_like_xml(raw):
        tag = _root_tag(raw)
        if tag == WORKBOOK:
            # XML disfarçado com outra extensão precisa entrar no conversor correto.
            return "STSUP01", name if extension == ".xml" else name + ".xml"
        if not any(tag in {ns + values[1], ns + values[2]} for ns, values in FISCAL_NS.items()):
            raise ValueError("XML não reconhecido como STSUP01, NF-e ou CT-e.")
        if len(raw) > MAX_XML:
            raise ValueError("XML fiscal maior que 4 MB.")
        try:
            root = fromstring(raw, forbid_dtd=True, forbid_entities=True, forbid_external=True)
        except (ParseError, DefusedXmlException, ValueError, LookupError, UnicodeError) as exc:
            raise ValueError("XML fiscal inválido ou inseguro.") from exc
        kind, key = _fiscal_identity(root)
        if not kind or not key:
            raise ValueError("XML fiscal sem chave válida de 44 dígitos.")
        return kind, name if extension == ".xml" else name + ".xml"
    if extension in REPORT_EXTENSIONS:
        # Cabeçalhos distinguem os dois relatórios; conteúdo completo ainda é validado na rota oficial.
        return _classify_spreadsheet(raw, extension), name
    raise ValueError("Tipo de arquivo não reconhecido.")


@dataclass
class Selection:
    report: tuple[str, bytes] | None = None
    fiscal: list[tuple[str, bytes]] = field(default_factory=list)
    records: list[dict] = field(default_factory=list)
    report_names: list[str] = field(default_factory=list)
    blocked: bool = False


class _BundleLimit(ValueError):
    pass


def classify_bundle(uploads) -> Selection:
    selection = Selection()
    seen = {}
    examined = 0
    fiscal_bytes = 0
    expanded = 0

    def count_file():
        nonlocal examined
        examined += 1
        if examined > MAX_FILES:
            raise _BundleLimit("A seleção excede 1.500 arquivos. Nenhum arquivo foi enviado.")

    def add(name, raw):
        nonlocal fiscal_bytes
        count_file()
        safe = _filename(name)
        try:
            destination, routed = classify_file(safe, raw)
        except ValueError as exc:
            selection.records.append(_record(safe, "—", "INVÁLIDO", str(exc)))
            return
        except Exception:
            # Erros do leitor de planilhas/XML não impedem os demais arquivos do lote.
            selection.records.append(_record(safe, "—", "INVÁLIDO", "Arquivo ilegível ou incompatível."))
            return
        fingerprint = hashlib.sha256(raw).hexdigest()
        if fingerprint in seen:
            selection.records.append(_record(
                safe, destination, "DUPLICADO", "Conteúdo repetido na mesma seleção; ignorado.",
            ))
            return
        seen[fingerprint] = destination
        if destination == "STSUP01":
            selection.report_names.append(safe)
            if len(selection.report_names) == 1:
                selection.report = (routed, raw)
            else:
                # Nenhuma escolha arbitrária por nome/data ou ordem. Libera bytes do primeiro.
                selection.report = None
            return
        fiscal_bytes += len(raw)
        if fiscal_bytes > MAX_TOTAL_EXPANDED:
            raise _BundleLimit("Os XMLs fiscais excedem 200 MB. Nenhum arquivo foi enviado.")
        selection.fiscal.append((routed, raw))

    try:
        for upload in uploads:
            name = _filename(upload.name)
            extension = PurePosixPath(name).suffix.lower()
            size = int(getattr(upload, "size", 0) or 0)
            if size > (MAX_ZIP if extension == ".zip" else MAX_REPORT):
                count_file()
                selection.records.append(_record(
                    name, "—", "INVÁLIDO",
                    "ZIP maior que 120 MB." if extension == ".zip" else "Arquivo maior que 200 MB.",
                ))
                continue
            try:
                raw = upload.getvalue()
            except Exception:
                count_file()
                selection.records.append(_record(name, "—", "INVÁLIDO", "Não foi possível ler o arquivo."))
                continue
            if extension != ".zip":
                add(name, raw)
                continue
            if len(raw) > MAX_ZIP:
                count_file()
                selection.records.append(_record(name, "—", "INVÁLIDO", "ZIP maior que 120 MB."))
                continue
            before = examined
            try:
                with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                    for member in archive.infolist():
                        if member.is_dir():
                            continue
                        member_path = PurePosixPath(member.filename.replace("\\", "/"))
                        extension = member_path.suffix.lower()
                        if extension not in REPORT_EXTENSIONS | {".xml"}:
                            continue  # preserva ZIPs com arquivos auxiliares; não expande ZIP aninhado
                        safe = _filename(member.filename)
                        if (member_path.is_absolute() or ".." in member_path.parts
                                or (member_path.parts and member_path.parts[0].endswith(":"))):
                            count_file()
                            selection.records.append(_record(safe, "—", "INVÁLIDO", "Caminho inseguro no ZIP."))
                            continue
                        if member.file_size > MAX_REPORT:
                            count_file()
                            selection.records.append(_record(safe, "—", "INVÁLIDO", "Arquivo no ZIP maior que 200 MB."))
                            continue
                        if member.file_size > max(1, member.compress_size) * 500:
                            count_file()
                            selection.records.append(_record(safe, "—", "INVÁLIDO", "Taxa de compressão suspeita no ZIP."))
                            continue
                        expanded += member.file_size
                        if expanded > MAX_TOTAL_EXPANDED:
                            raise _BundleLimit("Os ZIPs excedem 200 MB descompactados. Nenhum arquivo foi enviado.")
                        try:
                            extracted = archive.read(member)
                        except Exception:
                            count_file()
                            selection.records.append(_record(safe, "—", "INVÁLIDO", "Não foi possível ler o arquivo no ZIP."))
                            continue
                        add(safe, extracted)
            except _BundleLimit:
                raise
            except Exception:
                count_file()
                selection.records.append(_record(name, "—", "INVÁLIDO", "ZIP inválido ou ilegível."))
            else:
                if examined == before:
                    count_file()
                    selection.records.append(_record(name, "—", "INVÁLIDO", "ZIP sem arquivos compatíveis."))
    except _BundleLimit as exc:
        return Selection(blocked=True, records=[_record("—", "—", "INVÁLIDO", str(exc))])

    if len(selection.report_names) > 1:
        for name in selection.report_names:
            selection.records.append(_record(
                name, "STSUP01", "CONFLITO",
                "Há relatórios STSUP01 diferentes. Selecione apenas o relatório correto; nenhum STSUP01 foi enviado.",
            ))
    return selection
