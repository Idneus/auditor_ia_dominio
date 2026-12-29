"""Inventário de XMLs não importados para o Domínio (com índice SQLite e envio para o portal)."""

from __future__ import annotations

import argparse
import glob
import hashlib
import json
import logging
import os
import sqlite3
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from auditor import _fetchall, _month_bounds, get_connection
from config import BASE_DIR, XMLS_NAO_IMPORTADOS_URL, XML_ROOT, WEBHOOK_TIMEOUT_SEC, WEBHOOK_TOKEN, get_active_competencias
from xml_reader import _find_first_text, _iter_xml_sources, _local_tag, _parse_cancelada_bytes

BRT = timezone(timedelta(hours=-3))
INDEX_DB_PATH = BASE_DIR / "xml_sync_index.db"


def _init_index_db() -> sqlite3.Connection:
    conn = sqlite3.connect(INDEX_DB_PATH)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS xml_sync_state (
            competencia TEXT NOT NULL,
            codi_emp INTEGER NOT NULL,
            lista_hash TEXT NOT NULL,
            id_execucao TEXT NOT NULL,
            qtd_pendentes INTEGER NOT NULL,
            enviado INTEGER NOT NULL DEFAULT 0,
            atualizado_em TEXT NOT NULL,
            PRIMARY KEY (competencia, codi_emp)
        )
        """
    )
    conn.commit()
    return conn


def _scan_subpath(subpath: str, mmyyyy: str) -> dict[int, list[Path]]:
    base = XML_ROOT / subpath
    out: dict[int, list[Path]] = {}
    if not base.is_dir():
        raise RuntimeError(f"Pasta de XMLs inacessível: {base}")
    for entry in os.scandir(base):
        if not entry.is_dir() or "-" not in entry.name:
            continue
        prefix = entry.name.split("-", 1)[0].strip()
        if not prefix.isdigit():
            continue
        codi_emp = int(prefix)
        comp_dir = Path(entry.path) / mmyyyy
        if comp_dir.is_dir():
            has_files = bool(glob.glob(str(comp_dir / "*.xml")) or glob.glob(str(comp_dir / "*.zip")))
            if has_files:
                out.setdefault(codi_emp, []).append(comp_dir)
    return out


def _extract_nfe_meta(
    filename: str,
    data: bytes,
    tipo: str,
    direcao: str,
    emp_cnpj: str = "",
) -> dict[str, Any] | None:
    root = ET.fromstring(data)
    inf = None
    target_tag = "infCte" if tipo == "CTE" else "infNFe"
    for el in root.iter():
        if _local_tag(el.tag) == target_tag:
            inf = el
            break
    if inf is None:
        return None

    prefix = "CTe" if tipo == "CTE" else "NFe"
    chave = (inf.attrib.get("Id") or "").replace(prefix, "").strip()
    if not chave:
        chave = _find_first_text(root, ("chCTe" if tipo == "CTE" else "chNFe",)) or ""
    if not chave:
        return None

    numero = _find_first_text(inf, ("nCT" if tipo == "CTE" else "nNF",)) or ""
    serie = _find_first_text(inf, ("serie",)) or ""
    dh = _find_first_text(inf, ("dhEmi", "dEmi")) or ""
    data_emissao = dh[:10] if len(dh) >= 10 else ""
    item: dict[str, Any] = {
        "tipo": tipo,
        "chave_acesso": str(chave),
        "direcao": direcao,
        "arquivo_nome": filename,
    }
    if numero:
        item["numero"] = str(numero)
    if serie:
        item["serie"] = str(serie)
    if data_emissao:
        item["data_emissao"] = data_emissao

    if tipo == "NFE" and emp_cnpj:
        tp_nf = (_find_first_text(inf, ("tpNF",)) or "").strip()
        emit_el = next((c for c in inf if _local_tag(c.tag) == "emit"), None)
        emit_cnpj = ""
        if emit_el is not None:
            emit_cnpj = "".join(
                ch for ch in (_find_first_text(emit_el, ("CNPJ",)) or "") if ch.isdigit()
            )
        if tp_nf == "0" and emit_cnpj and emit_cnpj != emp_cnpj:
            item["importacao_manual"] = True
            item["motivo_manual"] = (
                "NF-e de entrada (tpNF=0) emitida por terceiro; "
                "Domínio bloqueia importação automática por XML."
            )

    return item


def _extract_nfse_meta(filename: str, data: bytes, direcao: str) -> dict[str, Any] | None:
    root = ET.fromstring(data)
    chave = ""
    for el in root.iter():
        if _local_tag(el.tag) == "infNFSe" and "Id" in el.attrib:
            raw = el.attrib["Id"].strip()
            chave = raw[3:] if raw.startswith("NFS") else raw
            break
    if not chave:
        chave = _find_first_text(root, ("chNFSe", "CodigoVerificacao")) or ""
    numero = _find_first_text(root, ("nNFSe", "Numero")) or ""
    if not chave and not numero:
        return None

    serie = _find_first_text(root, ("serie", "Serie")) or ""
    dh = _find_first_text(root, ("dhProc", "dhEmi", "DataEmissao")) or ""
    data_emissao = dh[:10] if len(dh) >= 10 else ""
    item: dict[str, Any] = {
        "tipo": "NFSE",
        "chave_acesso": str(chave or numero),
        "direcao": direcao,
        "arquivo_nome": filename,
    }
    if numero:
        item["numero"] = str(numero)
    if serie:
        item["serie"] = str(serie)
    if data_emissao:
        item["data_emissao"] = data_emissao
    return item


def _post_payload(payload: dict[str, Any]) -> tuple[bool, int, str]:
    if not XMLS_NAO_IMPORTADOS_URL:
        return False, 0, "XMLS_NAO_IMPORTADOS_URL não configurada"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Authorization": f"Bearer {WEBHOOK_TOKEN}",
        "User-Agent": "DominioAuditor/1.0",
    }
    req = urllib.request.Request(XMLS_NAO_IMPORTADOS_URL, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=WEBHOOK_TIMEOUT_SEC) as resp:
            return (200 <= resp.status < 300), resp.status, resp.read().decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as e:
        return False, e.code, e.read().decode("utf-8", errors="ignore")
    except Exception as exc:
        return False, 0, str(exc)


def sync_xmls(competencia_yyyy_mm: str, force: bool = False) -> dict[str, Any]:
    year, month = competencia_yyyy_mm.split("-")
    mmyyyy = f"{month}{year}"
    dt_ini, dt_fim = _month_bounds(competencia_yyyy_mm)

    # 1. Varre pastas de XMLs (aborta antes de enviar lista vazia caso a rede falhe)
    nfe_sai = _scan_subpath(r"nfe\saidas", mmyyyy)
    nfce_sai = _scan_subpath(r"nfce\saidas", mmyyyy)
    nfse_pre = _scan_subpath(r"nfse\prestados", mmyyyy)
    nfe_ent = _scan_subpath(r"nfe\entradas", mmyyyy)
    cte_ent = _scan_subpath(r"cte\entradas", mmyyyy) if (XML_ROOT / r"cte\entradas").is_dir() else {}

    canc_nfe = _scan_subpath(r"nfe\canceladas", mmyyyy)
    canc_nfce = _scan_subpath(r"nfce\canceladas", mmyyyy)
    canc_nfse = _scan_subpath(r"nfse\canceladas", mmyyyy)

    all_cids = sorted(set(nfe_sai) | set(nfce_sai) | set(nfse_pre) | set(nfe_ent) | set(cte_ent))

    # 2. Consulta Domínio
    dom_conn = get_connection()
    emp_cnpjs = {
        int(r[0]): "".join(ch for ch in (r[1] or "") if ch.isdigit())
        for r in _fetchall(dom_conn, "SELECT codi_emp, cgce_emp FROM bethadba.geempre")
    }

    idx_conn = _init_index_db()
    enviados_ok = 0
    inalterados = 0
    erros = 0
    com_pendencias = 0

    for cid in all_cids:
        cnpj = emp_cnpjs.get(cid, "")
        if len(cnpj) != 14:
            continue

        # Canceladas da empresa
        canc_chaves: set[str] = set()
        canc_nums_nfse: set[str] = set()
        for d in canc_nfe.get(cid, []) + canc_nfce.get(cid, []):
            for _, raw in _iter_xml_sources(d):
                try:
                    ch, _ = _parse_cancelada_bytes(raw)
                    if ch:
                        canc_chaves.add(ch)
                except Exception:
                    pass
        for d in canc_nfse.get(cid, []):
            for _, raw in _iter_xml_sources(d):
                try:
                    ch, num = _parse_cancelada_bytes(raw)
                    if ch:
                        canc_chaves.add(ch)
                    if num:
                        canc_nums_nfse.add(num)
                except Exception:
                    pass

        # Chaves no Domínio
        dom_sai = {
            (r[0] or "").strip()
            for r in _fetchall(
                dom_conn,
                "SELECT chave_nfe_sai FROM bethadba.efsaidas WHERE codi_emp = ? AND dsai_sai BETWEEN ? AND ? AND COALESCE(cancelada_sai, 'N') <> 'S'",
                (cid, dt_ini, dt_fim),
            )
            if r[0]
        }
        dom_ent = {
            (r[0] or "").strip()
            for r in _fetchall(
                dom_conn,
                "SELECT chave_nfe_ent FROM bethadba.efentradas WHERE codi_emp = ? AND dent_ent BETWEEN ? AND ?",
                (cid, dt_ini, dt_fim),
            )
            if r[0]
        }
        serv_rows = _fetchall(
            dom_conn,
            "SELECT chave_eletronica, nume_ser FROM bethadba.efservicos WHERE codi_emp = ? AND dser_ser BETWEEN ? AND ? AND COALESCE(cancelada_ser, 'N') <> 'S'",
            (cid, dt_ini, dt_fim),
        )
        dom_ser_ch = {(r[0] or "").strip() for r in serv_rows if r[0]}
        dom_ser_num = {str(int(r[1])) for r in serv_rows if r[1] is not None}

        faltantes: list[dict[str, Any]] = []

        for d in nfe_sai.get(cid, []):
            for fname, raw in _iter_xml_sources(d, skip_44digit_stems=canc_chaves | dom_sai):
                try:
                    meta = _extract_nfe_meta(fname, raw, "NFE", "EMITIDA", emp_cnpj=cnpj)
                    if meta and meta["chave_acesso"] not in canc_chaves and meta["chave_acesso"] not in dom_sai:
                        faltantes.append(meta)
                except Exception:
                    pass

        for d in nfce_sai.get(cid, []):
            for fname, raw in _iter_xml_sources(d, skip_44digit_stems=canc_chaves | dom_sai):
                try:
                    meta = _extract_nfe_meta(fname, raw, "NFCE", "EMITIDA")
                    if meta and meta["chave_acesso"] not in canc_chaves and meta["chave_acesso"] not in dom_sai:
                        faltantes.append(meta)
                except Exception:
                    pass

        for d in nfse_pre.get(cid, []):
            for fname, raw in _iter_xml_sources(d):
                try:
                    meta = _extract_nfse_meta(fname, raw, "EMITIDA")
                    if not meta:
                        continue
                    if meta["chave_acesso"] in canc_chaves or meta.get("numero", "") in canc_nums_nfse:
                        continue
                    if meta["chave_acesso"] not in dom_ser_ch and meta.get("numero", "") not in dom_ser_num:
                        faltantes.append(meta)
                except Exception:
                    pass

        for d in nfe_ent.get(cid, []):
            for fname, raw in _iter_xml_sources(d, skip_44digit_stems=dom_ent):
                try:
                    meta = _extract_nfe_meta(fname, raw, "NFE", "RECEBIDA", emp_cnpj=cnpj)
                    if meta and meta["chave_acesso"] not in dom_ent:
                        faltantes.append(meta)
                except Exception:
                    pass

        for d in cte_ent.get(cid, []):
            for fname, raw in _iter_xml_sources(d, skip_44digit_stems=dom_ent):
                try:
                    meta = _extract_nfe_meta(fname, raw, "CTE", "RECEBIDA")
                    if meta and meta["chave_acesso"] not in dom_ent:
                        faltantes.append(meta)
                except Exception:
                    pass

        # Deduplica por (tipo, chave_acesso) para evitar HTTP 422 caso o mesmo XML esteja em dois ZIPs/pastas
        dedup: dict[tuple[str, str], dict[str, Any]] = {}
        for item in faltantes:
            k = (item["tipo"], item["chave_acesso"])
            if k not in dedup:
                dedup[k] = item
        faltantes = list(dedup.values())

        faltantes.sort(key=lambda x: (x["tipo"], x["direcao"], x["chave_acesso"]))
        lista_hash = hashlib.sha256(json.dumps(faltantes, sort_keys=True).encode("utf-8")).hexdigest()

        prev = idx_conn.execute(
            "SELECT lista_hash, id_execucao, enviado FROM xml_sync_state WHERE competencia = ? AND codi_emp = ?",
            (competencia_yyyy_mm, cid),
        ).fetchone()

        if not force and prev and prev[0] == lista_hash and prev[2] == 1:
            inalterados += 1
            continue

        now_brt = datetime.now(BRT)
        if prev and prev[0] == lista_hash and prev[2] == 0:
            # Repete o mesmo id_execucao em caso de retentativa da mesma lista
            id_exec = prev[1]
        else:
            id_exec = f"xml-{competencia_yyyy_mm}-emp{cid:04d}-{now_brt.strftime('%Y%m%dT%H%M%S')}"

        payload = {
            "schema_version": "1.0",
            "id_execucao": id_exec,
            "competencia": competencia_yyyy_mm,
            "gerado_em": now_brt.isoformat(timespec="seconds"),
            "empresa": {
                "codi_emp": cid,
                "cnpj": cnpj,
            },
            "xmls_nao_importados": faltantes,
        }

        ok, status_code, body = _post_payload(payload)
        idx_conn.execute(
            """
            INSERT INTO xml_sync_state (competencia, codi_emp, lista_hash, id_execucao, qtd_pendentes, enviado, atualizado_em)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(competencia, codi_emp) DO UPDATE SET
                lista_hash = excluded.lista_hash,
                id_execucao = excluded.id_execucao,
                qtd_pendentes = excluded.qtd_pendentes,
                enviado = excluded.enviado,
                atualizado_em = excluded.atualizado_em
            """,
            (competencia_yyyy_mm, cid, lista_hash, id_exec, len(faltantes), 1 if ok else 0, now_brt.isoformat(timespec="seconds")),
        )
        idx_conn.commit()

        if ok:
            enviados_ok += 1
            if faltantes:
                com_pendencias += 1
        else:
            erros += 1
            msg = f"[ERR] emp={cid}: HTTP {status_code} {body[:160]}"
            logging.error(msg)
            print(msg)

    dom_conn.close()
    idx_conn.close()
    return {
        "competencia": competencia_yyyy_mm,
        "total_empresas": len(all_cids),
        "enviados_ok": enviados_ok,
        "com_pendencias_enviadas": com_pendencias,
        "inalterados": inalterados,
        "erros": erros,
    }


if __name__ == "__main__":
    log_dir = BASE_DIR / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=str(log_dir / "xml_sync.log"),
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        encoding="utf-8",
    )
    parser = argparse.ArgumentParser(description="Sincroniza XMLs não importados para o portal.")
    parser.add_argument("--competencia", default=None, help="Competência YYYY-MM (padrão: janela móvel de 6 meses >= 2026-12)")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    comps = [args.competencia] if args.competencia else get_active_competencias()
    try:
        all_res = []
        for comp in comps:
            res = sync_xmls(comp, force=args.force)
            all_res.append(res)
            logging.info("Execucao concluida (%s): %s", comp, json.dumps(res, ensure_ascii=False))
        print(json.dumps(all_res if len(all_res) > 1 else all_res[0], ensure_ascii=False, indent=2))
    except Exception as exc:
        logging.exception("Erro na execucao de xml_sync: %s", exc)
        raise
