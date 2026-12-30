"""Importação fiscal do Monitor exclusivamente por ações de inclusão.
Não há acesso ao catálogo, downloads, permissões ou credenciais humanas.
Replica a conferência incremental da Biblioteca XML do Controle de NFs.
"""
from __future__ import annotations
import base64
import hashlib
import io
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import PurePosixPath
import pandas as pd
import requests
import streamlit as st
import data_store as store
from view_cache import snapshot, invalidate
from fiscal_bundle import classify_bundle, fiscal_key

MAX_XML=4*1024*1024
MAX_ZIP=120*1024*1024
MAX_TOTAL_EXPANDED=200*1024*1024
MAX_FILES=1500

def _call(action, payload, timeout=70):
    if action not in {"monitor_check_existing", "monitor_status"}:
        raise ValueError("Ação fiscal não permitida.")
    key=store.CENTRAL_SUPABASE_ANON_KEY
    response=requests.post(
        f"{store.CENTRAL_SUPABASE_URL}/functions/v1/nf-xml-library-api",
        headers={"apikey":key,"Authorization":f"Bearer {key}","Content-Type":"application/json"},
        json={"action":action,"payload":payload},timeout=timeout,
    )
    result=response.json()
    if not response.ok or not result.get("ok"):
        raise RuntimeError("Conferência de XMLs indisponível.")
    return result.get("data") or {}

def _read_xml_uploads(uploaded):
    """XMLs individuais ou ZIP; elimina zip-slip, zip-bomb e arquivos não XML."""
    total=0
    entries=[]
    errors=[]
    for upload in uploaded:
        name=str(upload.name or "")
        size=int(getattr(upload,"size",0) or 0)
        if name.lower().endswith(".xml"):
            if size>MAX_XML:
                errors.append(f"{name}: arquivo maior que 4 MB.")
                continue
            raw=upload.getvalue()
            if not raw or len(raw)>MAX_XML:
                errors.append(f"{name}: XML vazio ou acima do limite.")
            else:
                total+=len(raw)
                if total>MAX_TOTAL_EXPANDED or len(entries)>=MAX_FILES:
                    return [],["A carga excede 1.500 XMLs ou 200 MB de dados."]
                entries.append((PurePosixPath(name.replace("\\","/")).name,raw))
        elif name.lower().endswith(".zip"):
            if size>MAX_ZIP:
                errors.append(f"{name}: ZIP maior que 120 MB.")
                continue
            try:
                with zipfile.ZipFile(io.BytesIO(upload.getvalue())) as z:
                    for member in z.infolist():
                        if member.is_dir() or not member.filename.lower().endswith(".xml"):
                            continue
                        path=PurePosixPath(member.filename.replace("\\","/"))
                        if path.is_absolute() or ".." in path.parts:
                            errors.append(f"{member.filename}: caminho inseguro.")
                            continue
                        if member.file_size>MAX_XML:
                            errors.append(f"{path.name}: XML maior que 4 MB.")
                            continue
                        total+=member.file_size
                        if total>MAX_TOTAL_EXPANDED or len(entries)>=MAX_FILES:
                            return [],["A carga excede 1.500 XMLs ou 200 MB de dados descompactados."]
                        if member.compress_size and member.file_size/max(1,member.compress_size)>500:
                            errors.append(f"{path.name}: taxa de compressão suspeita.")
                            continue
                        entries.append((path.name,z.read(member)))
            except (zipfile.BadZipFile,ValueError,RuntimeError) as exc:
                errors.append(f"{name}: {exc}")
        else:
            errors.append(f"{name}: somente XML ou ZIP.")
    # O mesmo XML em pastas diferentes é enviado uma única vez por carga.
    unique=[]
    seen=set()
    for name,raw in entries:
        fingerprint=hashlib.sha256(raw).hexdigest()
        if fingerprint not in seen:
            seen.add(fingerprint)
            unique.append((name,raw))
        else:
            errors.append(f"DUPLICADO NA CARGA | {name}: conteúdo repetido dentro da seleção.")
    return unique,errors


def _fiscal_key(raw: bytes) -> str:
    """Extrai chave fiscal de forma segura, incluindo XMLs em UTF-16."""
    return fiscal_key(raw)

def _preflight_files(files):
    """Consulta por chave e hash sem transmitir bytes de XML ao Supabase."""
    hashed = [
        {"filename": filename, "raw": raw, "sha256": hashlib.sha256(raw).hexdigest(),
         "chave": _fiscal_key(raw)}
        for filename, raw in files
    ]
    by_key = {}
    for item in hashed:
        if item["chave"]:
            by_key.setdefault(item["chave"], []).append(item)

    # Chave igual com conteúdos diferentes na MESMA carga exige revisão,
    # independentemente do que já exista na biblioteca.
    conflicts = {
        key for key,group in by_key.items()
        if len({entry["sha256"] for entry in group}) > 1
    }
    candidates = [item for item in hashed if item["chave"] and item["chave"] not in conflicts]
    requested = [
        {"chave": item["chave"], "sha256": item["sha256"]}
        for item in candidates
    ]
    states = {}
    for start in range(0, len(requested), 200):
        batch = requested[start:start+200]
        response = _call("monitor_check_existing", {"items": batch}, timeout=60)
        for state in response.get("results") or []:
            if state.get("status") not in ("NOVO","DUPLICADO","CONFLITO"):
                raise RuntimeError("A biblioteca retornou um estado de conferência desconhecido.")
            states[str(state["chave"])] = str(state["status"])
        if any(item["chave"] not in states for item in batch):
            raise RuntimeError("Resposta incompleta da biblioteca ao conferir as chaves.")

    uploads,results = [],[]
    for item in hashed:
        filename,key=item["filename"],item["chave"]
        if key in conflicts:
            results.append({"ARQUIVO":filename,"RESULTADO":"CONFLITO",
                            "INFORMAÇÃO":f"Chave {key} com arquivos diferentes na mesma carga. Revisão necessária."})
        elif key and states.get(key) in ("DUPLICADO","CONFLITO"):
            status=states[key]
            results.append({"ARQUIVO":filename,"RESULTADO":status,
                            "INFORMAÇÃO":key if status=="DUPLICADO"
                            else f"Chave {key}: biblioteca já possui conteúdo diferente."})
        else:
            uploads.append(item)
    return uploads,results


def _upload_new_xml(item:dict,url:str,headers:dict):
    """Thread sem chamadas ao Streamlit; só a API controla acesso e duplicidade."""
    filename=item["filename"]
    try:
        raw=base64.b64encode(item["raw"]).decode("ascii")
        response=requests.post(
            url,headers=headers,
            json={"action":"monitor_ingest","payload":{"filename":filename,"raw_base64":raw,
            }},
            timeout=(10,90),
        )
        try: result=response.json()
        except ValueError:
            raise RuntimeError(f"Resposta inválida do servidor (HTTP {response.status_code})")
        if not response.ok or not result.get("ok"):
            raise RuntimeError(str(result.get("error") or f"HTTP {response.status_code}"))
        data=result.get("data") or {}
        return {
            "ARQUIVO":filename,"RESULTADO":str(data.get("resultado") or "ERRO"),
            "INFORMAÇÃO":str(data.get("chave") or ""),
        }
    except Exception as exc:
        return {"ARQUIVO":filename,"RESULTADO":"ERRO","INFORMAÇÃO":str(exc)[:300]}


def _make_report(uploaded:list):
    files, errors = _read_xml_uploads(uploaded)
    return _make_report_from_files(files, errors)


def _make_report_from_files(files, errors=()):
    """Reutiliza a conferência/ingestão oficial com arquivos já separados."""
    records=[]
    for error in errors:
        duplicate=error.startswith("DUPLICADO NA CARGA |")
        records.append({
            "ARQUIVO":"—","RESULTADO":"DUPLICADO" if duplicate else "INVÁLIDO",
            "INFORMAÇÃO":error.replace("DUPLICADO NA CARGA | ",""),
        })
    if not files:
        return pd.DataFrame(records,columns=["ARQUIVO","RESULTADO","INFORMAÇÃO"])

    with st.spinner(f"Conferindo {len(files)} XMLs na biblioteca antes do envio..."):
        try:
            to_upload,checked=_preflight_files(files)
        except Exception as exc:
            records.append({
                "ARQUIVO":"—","RESULTADO":"ERRO",
                "INFORMAÇÃO":f"Conferência prévia indisponível: {exc}. Nenhum XML foi enviado.",
            })
            return pd.DataFrame(records,columns=["ARQUIVO","RESULTADO","INFORMAÇÃO"])
    records.extend(checked)

    if not to_upload:
        return pd.DataFrame(records,columns=["ARQUIVO","RESULTADO","INFORMAÇÃO"])

    # Credenciais e URL são obtidas na thread principal; workers não acessam
    # st.session_state nem st.secrets, preservando o contexto do Streamlit.
    url=f"{store.CENTRAL_SUPABASE_URL}/functions/v1/nf-xml-library-api"
    key=store.CENTRAL_SUPABASE_ANON_KEY
    headers={
        "apikey":key,"Authorization":f"Bearer {key}",
        "Content-Type":"application/json",
    }
    progress=st.progress(0,text=f"Enviando somente os {len(to_upload)} XMLs novos...")
    completed=0
    with ThreadPoolExecutor(max_workers=min(5,len(to_upload))) as executor:
        futures=[
            executor.submit(_upload_new_xml,item,url,headers)
            for item in to_upload
        ]
        for future in as_completed(futures):
            records.append(future.result())
            completed+=1
            progress.progress(
                completed/len(to_upload),
                text=f"Enviados {completed}/{len(to_upload)} · "
                     f"{len(files)-len(to_upload)} ignorados na pré-consulta",
            )
    progress.empty()
    return pd.DataFrame(records,columns=["ARQUIVO","RESULTADO","INFORMAÇÃO"])


@st.cache_data(ttl=30, show_spinner=False)
def _last_xml_check():
    return _call("monitor_status", {}, timeout=10).get("last_checked_at")


def _publish_bundle(uploads, sources):
    """Classifica tudo antes da publicação; falha de uma categoria não bloqueia as outras."""
    selection = classify_bundle(uploads)
    records = list(selection.records)
    if selection.blocked:
        return pd.DataFrame(records, columns=["ARQUIVO", "DESTINO", "RESULTADO", "INFORMAÇÃO"])

    available = {source.get("source_key") for source in sources}
    if selection.report:
        name, raw = selection.report
        with st.spinner("Validando e publicando STSUP01 do Protheus..."):
            try:
                if "nf" not in available:
                    raise ValueError("Fonte NF indisponível; nenhum STSUP01 foi publicado.")
                receipt = store.save_public_nf_report("nf", name, raw)
                result = "DUPLICADO" if str(receipt).startswith("Arquivo idêntico") else "PUBLICADO"
                records.append({"ARQUIVO": name, "DESTINO": "STSUP01", "RESULTADO": result,
                                "INFORMAÇÃO": str(receipt)})
            except Exception as exc:
                records.append({"ARQUIVO": name, "DESTINO": "STSUP01", "RESULTADO": "ERRO",
                                "INFORMAÇÃO": str(exc)[:500]})

    if selection.fiscal:
        try:
            result = _make_report_from_files(selection.fiscal)
            for row in result.to_dict("records"):
                records.append({**row, "DESTINO": "Acervo XML"})
        except Exception as exc:
            records.append({"ARQUIVO": "—", "DESTINO": "Acervo XML", "RESULTADO": "ERRO",
                            "INFORMAÇÃO": "O resultado da importação não foi confirmado: " + str(exc)[:250]})
        finally:
            _last_xml_check.clear()

    return pd.DataFrame(records, columns=["ARQUIVO", "DESTINO", "RESULTADO", "INFORMAÇÃO"])


def _render_bundle_receipt(report):
    if not isinstance(report, pd.DataFrame) or report.empty:
        return
    groups = {
        "STSUP01": report[report["DESTINO"] == "STSUP01"],
        "XMLs fiscais": report[report["DESTINO"].isin(["Acervo XML", "NF-e", "CT-e"])],
        "Não reconhecidos": report[report["DESTINO"] == "—"],
    }
    labels = [
        ("PUBLICADO", "publicados"), ("INCLUIDO", "incluídos"), ("DUPLICADO", "duplicados"),
        ("PARCIAL", "parciais"), ("CONFLITO", "conflitos"), ("INVÁLIDO", "inválidos"), ("ERRO", "falhas"),
    ]
    for label, rows in groups.items():
        if rows.empty:
            continue
        counts = rows["RESULTADO"].value_counts().to_dict()
        summary = " · ".join(f"{counts[key]} {description}" for key, description in labels if counts.get(key))
        if counts.get("PARCIAL") or counts.get("CONFLITO") or counts.get("INVÁLIDO") or counts.get("ERRO"):
            st.warning(f"{label}: {summary}")
        else:
            st.success(f"{label}: {summary}")
        if label == "STSUP01":
            for row in rows.itertuples(index=False):
                if row.RESULTADO != "DUPLICADO" or len(rows) <= 2:
                    st.caption(f"{row.ARQUIVO}: {row.INFORMAÇÃO}")
    with st.expander("Resultado do último envio", expanded=False):
        st.dataframe(report, hide_index=True, use_container_width=True, height=min(500, 95 + 35 * len(report)))
        st.download_button(
            "EXPORTAR COMPROVANTE", report.to_csv(index=False, sep=";").encode("utf-8-sig"),
            "alimentacao_stsup01_xmls.csv", "text/csv", key="pre_notes_bundle_receipt",
        )


def render_fiscal_bundle(sources):
    """Único card/seleção para STSUP01 e XMLs; o MES fica em seu card separado."""
    by_key = {source.get("source_key"): source for source in sources}
    with st.container(border=True, key="pre_notes_bundle_card"):
        info, upload_col = st.columns([1, 2], vertical_alignment="center")
        info.markdown("#### Protheus · STSUP01 e XMLs fiscais")
        source = by_key.get("nf")
        checked = (store.format_dt(source.get("last_received_at") or source.get("last_update_at"))
                   if source else "Indisponível")
        info.caption(f"NF / STSUP01: {checked}")
        if source and source.get("version") and not source.get("normalized_available"):
            info.warning("STSUP01: normalização pendente.")
        try:
            checked = store.format_dt(snapshot(st.session_state, "xml_check", _last_xml_check))
        except Exception:
            checked = "Indisponível"
        info.caption(f"Acervo XML · NF-e e CT-e: {checked}")
        with upload_col.form("pre_notes_bundle_form", clear_on_submit=True):
            uploads = st.file_uploader(
                "Selecione ou arraste de uma vez o STSUP01 e os XMLs fiscais",
                type=["xlsx", "xls", "xlsm", "xltx", "csv", "xml", "zip"],
                accept_multiple_files=True, key="pre_notes_bundle_files", label_visibility="collapsed",
            )
            st.caption("O conteúdo identifica automaticamente o STSUP01 e os XMLs fiscais. Selecione um relatório STSUP01 e quantos XMLs precisar, inclusive ZIPs.")
            submitted = st.form_submit_button("ATUALIZAR CARGA", type="primary", use_container_width=True)
        if submitted:
            if not uploads:
                st.warning("Selecione pelo menos um arquivo.")
            else:
                st.session_state["pre_notes_bundle_report"] = _publish_bundle(
                    uploads, sources,
                )
                invalidate(st.session_state)
                st.rerun()
        _render_bundle_receipt(st.session_state.get("pre_notes_bundle_report"))
