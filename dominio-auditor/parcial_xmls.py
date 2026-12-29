"""Leitura manual sob demanda (sem envio ao portal) dos XMLs ainda não importados no Domínio."""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from auditor import _fetchall, _month_bounds, get_connection
from config import BASE_DIR, XML_ROOT, get_active_competencias
from xml_reader import _iter_xml_sources, _parse_cancelada_bytes
from xml_sync import _extract_nfe_meta, _extract_nfse_meta, _scan_subpath

BRT = timezone(timedelta(hours=-3))
LOG_FILE = BASE_DIR / "logs" / "parcial_xmls.log"


def run_parcial(competencia_yyyy_mm: str) -> str:
    now_str = datetime.now(BRT).strftime("%d/%m/%Y %H:%M:%S")
    lines = [
        "=" * 78,
        f"LEITURA PARCIAL DE XMLs (SEM ENVIO) - {now_str} | Competencia: {competencia_yyyy_mm}",
        f"Pasta monitorada: {XML_ROOT}",
        "=" * 78,
    ]

    # 1. Varre pastas de XMLs
    try:
        year, month = competencia_yyyy_mm.split("-")
        mmyyyy = f"{month}{year}"
        dt_ini, dt_fim = _month_bounds(competencia_yyyy_mm)

        nfe_sai = _scan_subpath(r"nfe\saidas", mmyyyy)
        nfce_sai = _scan_subpath(r"nfce\saidas", mmyyyy)
        nfse_pre = _scan_subpath(r"nfse\prestados", mmyyyy)
        nfe_ent = _scan_subpath(r"nfe\entradas", mmyyyy)
        cte_ent = _scan_subpath(r"cte\entradas", mmyyyy) if (XML_ROOT / r"cte\entradas").is_dir() else {}

        canc_nfe = _scan_subpath(r"nfe\canceladas", mmyyyy)
        canc_nfce = _scan_subpath(r"nfce\canceladas", mmyyyy)
        canc_nfse = _scan_subpath(r"nfse\canceladas", mmyyyy)
    except Exception as exc:
        lines.append(f"[ERRO] Falha ao acessar pasta de XMLs: {exc}")
        return "\n".join(lines) + "\n"

    all_cids = sorted(set(nfe_sai) | set(nfce_sai) | set(nfse_pre) | set(nfe_ent) | set(cte_ent))

    # 2. Conecta ao Domínio, lê e faz logoff imediatamente
    dom_conn = None
    try:
        dom_conn = get_connection()
        emp_nomes = {
            int(r[0]): (r[1] or "").strip()
            for r in _fetchall(dom_conn, "SELECT codi_emp, nome_emp FROM bethadba.geempre")
        }

        pendentes_empresas = []
        for cid in all_cids:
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

            dedup: dict[tuple[str, str], dict] = {}

            for d in nfe_sai.get(cid, []):
                for fname, raw in _iter_xml_sources(d, skip_44digit_stems=canc_chaves | dom_sai):
                    try:
                        meta = _extract_nfe_meta(fname, raw, "NFE", "EMITIDA")
                        if meta and meta["chave_acesso"] not in canc_chaves and meta["chave_acesso"] not in dom_sai:
                            dedup.setdefault((meta["tipo"], meta["chave_acesso"]), meta)
                    except Exception:
                        pass

            for d in nfce_sai.get(cid, []):
                for fname, raw in _iter_xml_sources(d, skip_44digit_stems=canc_chaves | dom_sai):
                    try:
                        meta = _extract_nfe_meta(fname, raw, "NFCE", "EMITIDA")
                        if meta and meta["chave_acesso"] not in canc_chaves and meta["chave_acesso"] not in dom_sai:
                            dedup.setdefault((meta["tipo"], meta["chave_acesso"]), meta)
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
                            dedup.setdefault((meta["tipo"], meta["chave_acesso"]), meta)
                    except Exception:
                        pass

            for d in nfe_ent.get(cid, []):
                for fname, raw in _iter_xml_sources(d, skip_44digit_stems=dom_ent):
                    try:
                        meta = _extract_nfe_meta(fname, raw, "NFE", "RECEBIDA")
                        if meta and meta["chave_acesso"] not in dom_ent:
                            dedup.setdefault((meta["tipo"], meta["chave_acesso"]), meta)
                    except Exception:
                        pass

            for d in cte_ent.get(cid, []):
                for fname, raw in _iter_xml_sources(d, skip_44digit_stems=dom_ent):
                    try:
                        meta = _extract_nfe_meta(fname, raw, "CTE", "RECEBIDA")
                        if meta and meta["chave_acesso"] not in dom_ent:
                            dedup.setdefault((meta["tipo"], meta["chave_acesso"]), meta)
                    except Exception:
                        pass

            if dedup:
                itens = list(dedup.values())
                pendentes_empresas.append((cid, emp_nomes.get(cid, f"Empresa {cid}"), itens))

        lines.append(
            f"Resumo: {len(all_cids)} empresa(s) na pasta | {len(pendentes_empresas)} com XMLs pendentes | {len(all_cids) - len(pendentes_empresas)} 100% importadas"
        )
        lines.append("-" * 78)
        for cid, nome, itens in sorted(pendentes_empresas, key=lambda x: -len(x[2])):
            por_tipo = {}
            for it in itens:
                lbl = f"{it['tipo']}({it['direcao'][:3]})"
                por_tipo[lbl] = por_tipo.get(lbl, 0) + 1
            resumo_tipos = ", ".join(f"{k}={v}" for k, v in sorted(por_tipo.items()))
            lines.append(f"[{cid:3d}] {nome[:40]:40s} | Faltam {len(itens):3d} -> {resumo_tipos}")
        if not pendentes_empresas:
            lines.append("Nenhuma pendencia encontrada! Tudo importado no Dominio.")

    except Exception as exc:
        lines.append(f"[ACESSO BLOQUEADO / ERRO DOMINIO] Nao foi possivel consultar o Dominio: {exc}")
    finally:
        if dom_conn is not None:
            try:
                dom_conn.rollback()
                dom_conn.close()
                lines.append("Conexao ODBC com o Dominio encerrada (logoff OK).")
            except Exception:
                pass

    return "\n".join(lines) + "\n\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Parcial manual de XMLs nao importados (sem envio).")
    parser.add_argument("--competencia", default=None, help="Competência YYYY-MM (padrão: janela móvel de 6 meses >= 2026-12)")
    args = parser.parse_args()

    comps = [args.competencia] if args.competencia else get_active_competencias()
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    textos = [run_parcial(comp) for comp in comps]
    texto_final = "".join(textos)
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(texto_final)
    print(texto_final)
