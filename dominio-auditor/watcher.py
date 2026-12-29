"""Despertar programado: detecta apurações novas/alteradas no Domínio e audita."""

from __future__ import annotations

import argparse
import json
import logging
from datetime import datetime
from typing import Any

from auditor import (
    _fetchone,
    _month_bounds,
    audit_company,
    compute_apuracao_hash,
    dispatch_webhook,
    get_connection,
    save_report,
)
from config import BASE_DIR, EXTRATO_URL, PENDING_DIR, STATE_FILE, get_active_competencias
from pgdas_reader import fetch_extrato_simples
from xml_reader import read_company_xmls


def _load_state() -> dict[str, str]:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {}


def _save_state(state: dict[str, str]) -> None:
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def _retry_pending() -> int:
    if not PENDING_DIR.exists():
        return 0
    sent = 0
    for fp in sorted(PENDING_DIR.glob("*.json")):
        report = json.loads(fp.read_text(encoding="utf-8"))
        if dispatch_webhook(report):
            fp.unlink(missing_ok=True)
            sent += 1
    return sent


def run_watch(competencia_yyyy_mm: str, force: bool = False) -> dict[str, Any]:
    dt_ini = f"{competencia_yyyy_mm}-01"
    state = _load_state()
    conn = get_connection()
    cur = conn.cursor()

    rows = cur.execute(
        """
        SELECT codi_emp, anexo, secao, tabela,
               COALESCE(basen, 0) + COALESCE(bases, 0) + COALESCE(basee, 0) AS base_total,
               COALESCE(valorn, 0) + COALESCE(valors, 0) + COALESCE(valore, 0) AS das_total,
               COALESCE(aliquotan, 0) AS aliquotan
        FROM bethadba.efsdoimp_simples_nacional
        WHERE data_sim = ?
        ORDER BY codi_emp, anexo, secao, tabela
        """,
        (dt_ini,),
    ).fetchall()
    conn.rollback()

    grouped: dict[int, dict[str, list[dict[str, Any]]]] = {}
    for r in rows:
        cid = int(r[0])
        g = grouped.setdefault(cid, {"a0": [], "det": []})
        item = {
            "anexo": int(r[1]),
            "secao": int(r[2]),
            "tabela": int(r[3]),
            "base": round(float(r[4]), 2),
            "das": round(float(r[5]), 2),
            "aliquotan": round(float(r[6]), 4),
        }
        if item["anexo"] == 0:
            g["a0"].append(item)
        else:
            g["det"].append(item)

    auditadas = 0
    ignoradas_zeradas = 0
    aguardando_extrato = 0
    criticas = 0
    atencao = 0
    dt_ini_m, dt_fim_m = _month_bounds(competencia_yyyy_mm)

    for cid, parts in sorted(grouped.items()):
        key = f"{competencia_yyyy_mm}:{cid}"
        h = compute_apuracao_hash(parts["a0"], parts["det"])
        if not force and state.get(key) == h:
            continue

        base_a0 = sum(x["base"] for x in parts["a0"])
        das_a0 = sum(x["das"] for x in parts["a0"])
        if base_a0 == 0.0 and das_a0 == 0.0:
            # Só audita apuração zerada se houver notas no Domínio ou XMLs na pasta do mês
            tem_sai = _fetchone(
                conn,
                "SELECT COUNT(*) FROM bethadba.efsaidas WHERE codi_emp = ? AND dsai_sai BETWEEN ? AND ? AND COALESCE(cancelada_sai, 'N') <> 'S'",
                (cid, dt_ini_m, dt_fim_m),
            )[0]
            tem_ser = _fetchone(
                conn,
                "SELECT COUNT(*) FROM bethadba.efservicos WHERE codi_emp = ? AND dser_ser BETWEEN ? AND ? AND COALESCE(cancelada_ser, 'N') <> 'S'",
                (cid, dt_ini_m, dt_fim_m),
            )[0]
            xml_sum = read_company_xmls(cid, competencia_yyyy_mm)
            tem_xml = bool(xml_sum.nfe_saidas or xml_sum.nfce_saidas or xml_sum.nfse_prestados)
            if tem_sai == 0 and tem_ser == 0 and not tem_xml:
                ignoradas_zeradas += 1
                continue

        pgdas_data = None
        if EXTRATO_URL:
            emp_cnpj_row = _fetchone(
                conn,
                "SELECT TRIM(COALESCE(cgce_emp, '')) FROM bethadba.geempre WHERE codi_emp = ?",
                (cid,),
            )
            emp_cnpj = "".join(ch for ch in (emp_cnpj_row[0] if emp_cnpj_row else "") if ch.isdigit())
            if emp_cnpj:
                ext_res = fetch_extrato_simples(emp_cnpj, competencia_yyyy_mm, cid)
                if ext_res["status"] == "aguardando":
                    aguardando_extrato += 1
                    continue
                if ext_res["status"] == "disponivel":
                    pgdas_data = ext_res.get("extrato")

        report = audit_company(conn, cid, competencia_yyyy_mm, pgdas_data=pgdas_data)
        save_report(report)
        dispatch_webhook(report)
        state[key] = h
        auditadas += 1
        if report["resumo_status"] == "CRITICO":
            criticas += 1
        elif report["resumo_status"] == "ATENCAO":
            atencao += 1

    conn.close()
    _save_state(state)
    reenviados = _retry_pending()
    return {
        "competencia": competencia_yyyy_mm,
        "total_empresas_apuradas": len(grouped),
        "auditadas_agora": auditadas,
        "aguardando_extrato": aguardando_extrato,
        "ignoradas_zeradas_sem_mov": ignoradas_zeradas,
        "criticas": criticas,
        "atencao": atencao,
        "pendentes_reenviados": reenviados,
    }


if __name__ == "__main__":
    log_dir = BASE_DIR / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=str(log_dir / "watcher.log"),
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        encoding="utf-8",
    )
    parser = argparse.ArgumentParser(description="Auditor Fiscal Domínio - Watcher")
    parser.add_argument(
        "--competencia",
        default=None,
        help="Competência no formato YYYY-MM (padrão: janela móvel de 6 meses >= 2026-12)",
    )
    parser.add_argument("--force", action="store_true", help="Reaudita todas as empresas ignorando o state.json")
    args = parser.parse_args()
    comps = [args.competencia] if args.competencia else get_active_competencias()
    try:
        all_res = []
        for comp in comps:
            res = run_watch(comp, force=args.force)
            all_res.append(res)
            logging.info("Execucao concluida (%s): %s", comp, json.dumps(res, ensure_ascii=False))
        print(json.dumps(all_res if len(all_res) > 1 else all_res[0], ensure_ascii=False, indent=2))
    except Exception as exc:
        logging.exception("Erro na execucao de watcher: %s", exc)
        raise
