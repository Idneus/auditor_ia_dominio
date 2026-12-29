"""Motor de auditoria fiscal Domínio (SQL Anywhere) x XMLs e gerador do JSON v1.0."""

from __future__ import annotations

import hashlib
import json
import urllib.request
from calendar import monthrange
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pyodbc

from config import (
    ANEXO_IV_KEYWORDS,
    DSN_NAME,
    FATOR_R_KEYWORDS,
    NON_TAXABLE_CFOPS,
    OUTPUT_DIR,
    PENDING_DIR,
    RETURN_ENTRY_CFOPS,
    WEBHOOK_TIMEOUT_SEC,
    WEBHOOK_TOKEN,
    WEBHOOK_URL,
)
from lc116_anexos import check_nbs_lc116_rfb, classify_ctn_anexo
from xml_reader import XmlSummary, read_company_xmls, read_teste_xmls_by_cnpj

BRT = timezone(timedelta(hours=-3))


def get_connection() -> pyodbc.Connection:
    return pyodbc.connect(f"DSN={DSN_NAME}", autocommit=False, timeout=15)


def _fetchall(conn: pyodbc.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[Any]:
    cur = conn.cursor()
    try:
        return cur.execute(sql, params).fetchall()
    finally:
        cur.close()


def _fetchone(conn: pyodbc.Connection, sql: str, params: tuple[Any, ...] = ()) -> Any:
    cur = conn.cursor()
    try:
        return cur.execute(sql, params).fetchone()
    finally:
        cur.close()


def _brl(val: float | None) -> str:
    """Formata número em Real brasileiro (R$ 1.234,56)."""
    if val is None:
        return "R$ 0,00"
    s = f"{val:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"R$ {s}"


def _month_bounds(competencia_yyyy_mm: str) -> tuple[str, str]:
    year, month = map(int, competencia_yyyy_mm.split("-"))
    last_day = monthrange(year, month)[1]
    return f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-{last_day:02d}"


def _prev_12m_bounds(competencia_yyyy_mm: str) -> tuple[str, str]:
    year, month = map(int, competencia_yyyy_mm.split("-"))
    end_month = month - 1
    end_year = year
    if end_month == 0:
        end_month = 12
        end_year -= 1
    start_year = end_year - 1
    start_month = end_month + 1
    if start_month == 13:
        start_month = 1
        start_year += 1
    return f"{start_year:04d}-{start_month:02d}-01", f"{end_year:04d}-{end_month:02d}-01"


def compute_apuracao_hash(anexo0_rows: list[dict[str, Any]], detalhe_rows: list[dict[str, Any]]) -> str:
    payload = json.dumps({"a0": anexo0_rows, "det": detalhe_rows}, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def audit_company(
    conn: pyodbc.Connection,
    codi_emp: int,
    competencia_yyyy_mm: str,
    xml_override: XmlSummary | None = None,
    pgdas_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Audita uma empresa na competência YYYY-MM e retorna o relatório JSON v1.0."""
    dt_ini, dt_fim = _month_bounds(competencia_yyyy_mm)
    p12_ini, p12_fim = _prev_12m_bounds(competencia_yyyy_mm)

    # 1. Cadastro da empresa
    emp_row = _fetchone(
        conn,
        "SELECT codi_emp, TRIM(nome_emp), TRIM(COALESCE(cgce_emp, '')), TRIM(COALESCE(ramo_emp, '')) "
        "FROM bethadba.geempre WHERE codi_emp = ?",
        (codi_emp,),
    )
    if not emp_row:
        raise ValueError(f"Empresa {codi_emp} não encontrada em bethadba.geempre.")

    emp_nome = emp_row[1] or f"Empresa {codi_emp}"
    emp_cnpj = "".join(ch for ch in (emp_row[2] or "") if ch.isdigit())
    emp_ramo = emp_row[3] or ""

    # 2. Apuração Simples Nacional
    sn_rows = _fetchall(
        conn,
        """
        SELECT anexo, secao, tabela,
               COALESCE(basen, 0) + COALESCE(bases, 0) + COALESCE(basee, 0) AS base_total,
               COALESCE(valorn, 0) + COALESCE(valors, 0) + COALESCE(valore, 0) AS das_total,
               COALESCE(aliquotan, 0) AS aliquotan
        FROM bethadba.efsdoimp_simples_nacional
        WHERE codi_emp = ? AND data_sim = ?
        ORDER BY anexo, secao, tabela
        """,
        (codi_emp, dt_ini),
    )

    anexo0_rows = []
    detalhe_rows = []
    anexos_usados: set[int] = set()
    base_total_sn = 0.0
    das_total_sn = 0.0

    for r in sn_rows:
        item = {
            "anexo": int(r[0]),
            "secao": int(r[1]),
            "tabela": int(r[2]),
            "base": round(float(r[3]), 2),
            "das": round(float(r[4]), 2),
            "aliquotan": round(float(r[5]), 4),
        }
        if item["anexo"] == 0:
            anexo0_rows.append(item)
            base_total_sn += item["base"]
            das_total_sn += item["das"]
        else:
            detalhe_rows.append(item)
            if item["base"] > 0 or item["das"] > 0:
                anexos_usados.add(item["anexo"])

    hash_ap = compute_apuracao_hash(anexo0_rows, detalhe_rows)

    # 3. Saídas, Serviços e Devoluções no Domínio
    acu_rows = _fetchall(
        conn,
        "SELECT codi_acu, nome_acu FROM bethadba.efacumulador WHERE codi_emp = ?",
        (codi_emp,),
    )
    acu_map = {int(r[0]): (r[1] or "").strip() for r in acu_rows if r[0] is not None}

    saidas_rows = _fetchall(
        conn,
        """
        SELECT sa.codi_nat AS cfop, sa.codi_acu, sa.vcon_sai, sa.chave_nfe_sai AS chave, sa.nume_sai
        FROM bethadba.efsaidas sa
        WHERE sa.codi_emp = ?
          AND sa.dsai_sai BETWEEN ? AND ?
          AND COALESCE(sa.cancelada_sai, 'N') <> 'S'
        """,
        (codi_emp, dt_ini, dt_fim),
    )

    serv_rows = _fetchall(
        conn,
        """
        SELECT se.codi_acu, se.vcon_ser, se.chave_eletronica AS chave, se.nume_ser
        FROM bethadba.efservicos se
        WHERE se.codi_emp = ?
          AND se.dser_ser BETWEEN ? AND ?
          AND COALESCE(se.cancelada_ser, 'N') <> 'S'
        """,
        (codi_emp, dt_ini, dt_fim),
    )

    dev_rows = _fetchall(
        conn,
        """
        SELECT en.codi_nat AS cfop, SUM(COALESCE(en.vcon_ent, 0)) AS total_dev
        FROM bethadba.efentradas en
        WHERE en.codi_emp = ?
          AND en.dent_ent BETWEEN ? AND ?
          AND en.codi_nat IN (1201, 1202, 1410, 1411, 2201, 2202, 2410, 2411)
        GROUP BY en.codi_nat
        """,
        (codi_emp, dt_ini, dt_fim),
    )
    total_devolucoes = sum(float(r[1]) for r in dev_rows)

    tot_saidas = sum(float(r[2] or 0) for r in saidas_rows)
    tot_servicos = sum(float(r[1] or 0) for r in serv_rows)
    chaves_dominio_saidas = {(r[3] or "").strip() for r in saidas_rows if r[3] and str(r[3]).strip()}
    saidas_val_por_chave = {
        (r[3] or "").strip(): float(r[2] or 0)
        for r in saidas_rows
        if r[3] and str(r[3]).strip()
    }
    numeros_dominio_serv = {str(int(r[3])) for r in serv_rows if r[3] is not None}
    chaves_dominio_serv = {(r[2] or "").strip() for r in serv_rows if r[2] and str(r[2]).strip()}
    serv_val_por_num = {str(int(r[3])): float(r[1] or 0) for r in serv_rows if r[3] is not None}
    serv_val_por_chave = {
        (r[2] or "").strip(): float(r[1] or 0)
        for r in serv_rows
        if r[2] and str(r[2]).strip()
    }

    # Agrupamento por CFOP / Acumulador
    cfop_groups: dict[tuple[int, int, str], dict[str, Any]] = {}
    for r in saidas_rows:
        cfop = int(r[0] or 0)
        acu = int(r[1] or 0)
        acu_nome = acu_map.get(acu, "")
        val = float(r[2] or 0)
        g = cfop_groups.setdefault((cfop, acu, acu_nome), {"qtd": 0, "total": 0.0})
        g["qtd"] += 1
        g["total"] += val

    tot_saidas_nao_trib = sum(
        g["total"] for (cfop, _, _), g in cfop_groups.items() if cfop in NON_TAXABLE_CFOPS
    )
    tot_saidas_trib_esperada = max(0.0, tot_saidas - tot_saidas_nao_trib - total_devolucoes)
    receita_esperada_total = tot_saidas_trib_esperada + tot_servicos

    achados: list[dict[str, Any]] = []

    # REGRA 1: Cruzamento XMLs (\\SERVIDOR\XML\001_XML_ARQUIVO ou override) x Domínio
    xml_sum = xml_override if xml_override is not None else read_company_xmls(codi_emp, competencia_yyyy_mm)
    if xml_sum.folder_found:
        xml_chaves_saidas = {**xml_sum.nfe_saidas, **xml_sum.nfce_saidas}
        faltantes_saidas = [
            info for ch, info in xml_chaves_saidas.items()
            if ch not in chaves_dominio_saidas and ch not in xml_sum.canceladas_chaves
        ]
        if faltantes_saidas:
            val_falt = sum(x["valor"] for x in faltantes_saidas)
            exemplos_txt = ", ".join(
                f"NF {x['numero']} ({_brl(x['valor'])})" for x in faltantes_saidas[:5]
            )
            achados.append({
                "severidade": "CRITICO",
                "categoria": "XML_NAO_IMPORTADO_DOMINIO",
                "titulo": f"{len(faltantes_saidas)} NF-e/NFC-e nos XMLs não importada(s) no Domínio ({_brl(val_falt)})",
                "descricao": (
                    f"Foram encontradas {len(faltantes_saidas)} nota(s) na pasta de XMLs que não constam ativas em Saídas do Domínio, "
                    f"somando {_brl(val_falt)} (ex.: {exemplos_txt}). "
                    f"Ação recomendada: importar os XMLs faltantes no Domínio e recalcular a apuração."
                ),
                "valor_base_afetado": round(val_falt, 2),
                "impacto_estimado_imposto": None,
                "evidencias": {
                    "qtd_xmls_faltantes": len(faltantes_saidas),
                    "exemplos": [
                        {"numero": x["numero"], "modelo": x["modelo"], "valor": x["valor"], "chave": x["chave"]}
                        for x in faltantes_saidas[:10]
                    ],
                },
            })

        canceladas_ativas = [
            ch for ch in xml_sum.canceladas_chaves
            if ch in chaves_dominio_saidas or ch in chaves_dominio_serv
        ]
        if canceladas_ativas:
            achados.append({
                "severidade": "CRITICO",
                "categoria": "XML_CANCELADO_ATIVO_DOMINIO",
                "titulo": f"{len(canceladas_ativas)} nota(s) cancelada(s) nos XMLs ainda ativa(s) no Domínio",
                "descricao": (
                    f"Constam {len(canceladas_ativas)} XML(s) de cancelamento cuja chave continua ativa no Domínio. "
                    f"Ação recomendada: marcar a(s) nota(s) como cancelada(s) no Domínio para evitar tributação indevida."
                ),
                "valor_base_afetado": None,
                "impacto_estimado_imposto": None,
                "evidencias": {"chaves": canceladas_ativas[:10]},
            })

        faltantes_nfse = [
            info for info in xml_sum.nfse_prestados.values()
            if (info["numero"] and info["numero"] not in numeros_dominio_serv)
            and (info["chave"] not in chaves_dominio_serv)
            and (info["numero"] not in xml_sum.canceladas_numeros_nfse)
            and (info["chave"] not in xml_sum.canceladas_chaves)
        ]
        if faltantes_nfse:
            val_falt_ser = sum(x["valor"] for x in faltantes_nfse)
            exemplos_nfse = ", ".join(
                f"NFS-e nº {x['numero']} ({_brl(x['valor'])})" for x in faltantes_nfse[:5]
            )
            achados.append({
                "severidade": "CRITICO",
                "categoria": "NFSE_NAO_IMPORTADA_DOMINIO",
                "titulo": f"{len(faltantes_nfse)} NFS-e(s) nos XMLs não lançada(s) no Domínio ({_brl(val_falt_ser)})",
                "descricao": (
                    f"Constam {len(faltantes_nfse)} NFS-e(s) emitida(s) na pasta de XMLs que não foram encontradas em Serviços no Domínio: {exemplos_nfse}. "
                    f"Ação recomendada: importar a(s) NFS-e(s) no Domínio (ou confirmar se houve cancelamento sem o respectivo XML) e recalcular o Simples."
                ),
                "valor_base_afetado": round(val_falt_ser, 2),
                "impacto_estimado_imposto": None,
                "evidencias": {
                    "qtd_nfse_faltantes": len(faltantes_nfse),
                    "exemplos": [
                        {"numero": x["numero"], "valor": x["valor"], "arquivo": x["arquivo"]}
                        for x in faltantes_nfse[:10]
                    ],
                },
            })

        # Conferência de valor nota a nota (XML ativo x Domínio)
        div_valores = []
        for ch, info in xml_chaves_saidas.items():
            if ch in xml_sum.canceladas_chaves or ch not in saidas_val_por_chave:
                continue
            v_dom = saidas_val_por_chave[ch]
            if abs(info["valor"] - v_dom) > 0.05:
                div_valores.append({
                    "tipo": "NF-e/NFC-e",
                    "numero": info["numero"],
                    "valor_xml": round(info["valor"], 2),
                    "valor_dominio": round(v_dom, 2),
                    "diferenca": round(info["valor"] - v_dom, 2),
                })

        for info in xml_sum.nfse_prestados.values():
            if info["chave"] in xml_sum.canceladas_chaves or info["numero"] in xml_sum.canceladas_numeros_nfse:
                continue
            v_dom = None
            if info["chave"] and info["chave"] in serv_val_por_chave:
                v_dom = serv_val_por_chave[info["chave"]]
            elif info["numero"] and info["numero"] in serv_val_por_num:
                v_dom = serv_val_por_num[info["numero"]]
            if v_dom is not None and abs(info["valor"] - v_dom) > 0.05:
                div_valores.append({
                    "tipo": "NFS-e",
                    "numero": info["numero"],
                    "valor_xml": round(info["valor"], 2),
                    "valor_dominio": round(v_dom, 2),
                    "diferenca": round(info["valor"] - v_dom, 2),
                })

        if div_valores:
            tot_diff_val = sum(abs(d["diferenca"]) for d in div_valores)
            det_notas = "; ".join(
                f"{d['tipo']} nº {d['numero']}: XML {_brl(d['valor_xml'])} vs Domínio {_brl(d['valor_dominio'])}"
                for d in div_valores[:5]
            )
            achados.append({
                "severidade": "CRITICO",
                "categoria": "DIVERGENCIA_VALOR_XML_DOMINIO",
                "titulo": f"{len(div_valores)} nota(s) com valor divergente entre XML e Domínio (dif. {_brl(tot_diff_val)})",
                "descricao": (
                    f"Divergência encontrada em: {det_notas}. "
                    f"Ação recomendada: conferir se a nota foi cancelada sem o XML de cancelamento na pasta ou se o valor foi zerado/alterado indevidamente no Domínio."
                ),
                "valor_base_afetado": round(tot_diff_val, 2),
                "impacto_estimado_imposto": None,
                "evidencias": {"divergencias": div_valores[:15]},
            })

    # REGRA 2: CFOPs não tributáveis (ex: 5910 Bonificação) que acabaram entrando na base do Simples
    diff_sn_vs_esperado = base_total_sn - receita_esperada_total
    if base_total_sn == 0 and pgdas_data and float(pgdas_data.get("receita_bruta_pa", 0)) > 0:
        rec_pg = float(pgdas_data.get("receita_bruta_pa", 0))
        das_pg = float(pgdas_data.get("valor_das", 0))
        achados.append({
            "severidade": "CRITICO",
            "categoria": "PGDAS_SEM_APURACAO_DOMINIO",
            "titulo": f"PGDAS-D transmitido ({_brl(rec_pg)}) sem apuração gravada no Domínio",
            "descricao": (
                f"Consta Extrato PGDAS-D no portal com receita de {_brl(rec_pg)} e DAS de {_brl(das_pg)}, "
                f"porém não há apuração do Simples Nacional gravada no Domínio para {competencia_yyyy_mm}. "
                f"Ação recomendada: realizar/gravar a apuração no Domínio para manter a escrituração alinhada ao PGDAS-D."
            ),
            "valor_base_afetado": round(rec_pg, 2),
            "impacto_estimado_imposto": round(das_pg, 2),
            "evidencias": {"pgdas": pgdas_data},
        })
    elif base_total_sn == 0 and (receita_esperada_total > 1.0 or (xml_sum.folder_found and (xml_sum.nfe_saidas or xml_sum.nfce_saidas or xml_sum.nfse_prestados))):
        achados.append({
            "severidade": "CRITICO",
            "categoria": "APURACAO_ZERADA_COM_MOVIMENTO",
            "titulo": "Apuração do Simples zerada (R$ 0,00) apesar de existir movimento/XMLs no mês",
            "descricao": (
                f"A apuração está com base R$ 0,00, mas constam R$ {receita_esperada_total:,.2f} em notas no Domínio "
                f"e/ou XMLs na pasta da competência."
            ),
            "valor_base_afetado": round(receita_esperada_total, 2),
            "impacto_estimado_imposto": None,
            "evidencias": {
                "total_saidas_dom": round(tot_saidas, 2),
                "total_servicos_dom": round(tot_servicos, 2),
                "qtd_xml_nfe": len(xml_sum.nfe_saidas),
                "qtd_xml_nfce": len(xml_sum.nfce_saidas),
                "qtd_xml_nfse": len(xml_sum.nfse_prestados),
            },
        })
    elif diff_sn_vs_esperado > 1.0 and tot_saidas_nao_trib > 0:
        cfops_nao_trib_list = [
            {"cfop": cfop, "acumulador": f"{acu} - {nome}", "qtd": g["qtd"], "total": round(g["total"], 2)}
            for (cfop, acu, nome), g in cfop_groups.items()
            if cfop in NON_TAXABLE_CFOPS
        ]
        achados.append({
            "severidade": "CRITICO",
            "categoria": "CFOP_NAO_TRIBUTAVEL_NA_BASE",
            "titulo": "Possível receita não tributável (ex.: Bonificação/Remessa) somada na base do Simples",
            "descricao": (
                f"Base apurada no Simples (R$ {base_total_sn:,.2f}) supera a receita tributável esperada "
                f"(R$ {receita_esperada_total:,.2f}) em R$ {diff_sn_vs_esperado:,.2f}, havendo R$ {tot_saidas_nao_trib:,.2f} em CFOPs não tributáveis."
            ),
            "valor_base_afetado": round(diff_sn_vs_esperado, 2),
            "impacto_estimado_imposto": round(diff_sn_vs_esperado * (das_total_sn / base_total_sn), 2) if base_total_sn > 0 else None,
            "evidencias": {"cfops_nao_tributaveis": cfops_nao_trib_list},
        })
    elif abs(diff_sn_vs_esperado) > 1.0:
        achados.append({
            "severidade": "ATENCAO",
            "categoria": "DIVERGENCIA_BASE_SN_X_NOTAS",
            "titulo": "Diferença entre receita de notas (Saídas + Serviços - Devoluções) e base do Simples",
            "descricao": (
                f"Base SN = R$ {base_total_sn:,.2f} vs Receita esperada = R$ {receita_esperada_total:,.2f} "
                f"(diferença de R$ {diff_sn_vs_esperado:,.2f})."
            ),
            "valor_base_afetado": round(abs(diff_sn_vs_esperado), 2),
            "impacto_estimado_imposto": None,
            "evidencias": {
                "total_saidas_bruto": round(tot_saidas, 2),
                "total_servicos": round(tot_servicos, 2),
                "total_devolucoes": round(total_devolucoes, 2),
                "base_simples": round(base_total_sn, 2),
            },
        })

    # REGRA 3: Anexo do Simples x Operação / Ramo / Fator R
    if tot_servicos > 0 and not any(a in (3, 4, 5) for a in anexos_usados):
        achados.append({
            "severidade": "CRITICO",
            "categoria": "ANEXO_INADEQUADO_SERVICO",
            "titulo": "Empresa com NFS-e prestadas sem apuração em Anexo de Serviço (III, IV ou V)",
            "descricao": f"Constam R$ {tot_servicos:,.2f} em serviços, mas os anexos apurados foram {sorted(anexos_usados)}.",
            "valor_base_afetado": round(tot_servicos, 2),
            "impacto_estimado_imposto": None,
            "evidencias": {"anexos_apurados": sorted(anexos_usados)},
        })

    if tot_saidas_trib_esperada > 0 and tot_servicos == 0 and any(a in (3, 4, 5) for a in anexos_usados) and not any(a in (1, 2) for a in anexos_usados):
        achados.append({
            "severidade": "CRITICO",
            "categoria": "ANEXO_INADEQUADO_MERCADORIA",
            "titulo": "Empresa apenas com NF-e de mercadorias apurada em Anexo de Serviço",
            "descricao": f"Saídas de mercadoria de R$ {tot_saidas_trib_esperada:,.2f} apuradas apenas em anexo(s) {sorted(anexos_usados)}.",
            "valor_base_afetado": round(tot_saidas_trib_esperada, 2),
            "impacto_estimado_imposto": None,
            "evidencias": {"anexos_apurados": sorted(anexos_usados)},
        })

    ramo_text = f"{emp_ramo} {emp_nome}".lower()
    if any(k in ramo_text for k in ANEXO_IV_KEYWORDS) and (3 in anexos_usados or 5 in anexos_usados):
        achados.append({
            "severidade": "ATENCAO",
            "categoria": "VERIFICAR_ANEXO_IV",
            "titulo": "Atividade potencialmente enquadrada no Anexo IV apurada no Anexo III/V",
            "descricao": f"Ramo '{emp_ramo}' apurado no(s) anexo(s) {sorted(anexos_usados)}. Confirmar se não exige Anexo IV (CPP fora do DAS).",
            "valor_base_afetado": round(base_total_sn, 2),
            "impacto_estimado_imposto": None,
            "evidencias": {"ramo": emp_ramo, "anexos_apurados": sorted(anexos_usados)},
        })

    # REGRA 4: Cruzamento com Extrato PGDAS-D (quando disponível)
    if pgdas_data:
        rec_pg = float(pgdas_data.get("receita_bruta_pa", 0))
        das_pg = float(pgdas_data.get("valor_das", 0))
        anexos_pg = sorted(pgdas_data.get("anexos") or [])
        fr_pg = pgdas_data.get("fator_r")
        fr_anexo_pg = pgdas_data.get("fator_r_anexo_indicado")

        if base_total_sn > 0 and (abs(rec_pg - base_total_sn) > 1.0 or abs(das_pg - das_total_sn) > 1.0):
            achados.append({
                "severidade": "CRITICO",
                "categoria": "DIVERGENCIA_PGDAS_X_DOMINIO",
                "titulo": f"Divergência entre PGDAS-D ({_brl(rec_pg)}) e Apuração Domínio ({_brl(base_total_sn)})",
                "descricao": (
                    f"PGDAS-D declara receita de {_brl(rec_pg)} e DAS de {_brl(das_pg)}, enquanto o Domínio apurou "
                    f"base de {_brl(base_total_sn)} e DAS de {_brl(das_total_sn)}. "
                    f"Ação recomendada: verificar alterações manuais feitas direto no portal PGDAS-D e alinhar com o Domínio."
                ),
                "valor_base_afetado": round(abs(rec_pg - base_total_sn), 2),
                "impacto_estimado_imposto": round(abs(das_pg - das_total_sn), 2),
                "evidencias": {
                    "pgdas_receita": rec_pg,
                    "pgdas_das": das_pg,
                    "dominio_base": round(base_total_sn, 2),
                    "dominio_das": round(das_total_sn, 2),
                },
            })

        if base_total_sn > 0 and anexos_pg and sorted(anexos_usados) and anexos_pg != sorted(anexos_usados):
            achados.append({
                "severidade": "CRITICO",
                "categoria": "DIVERGENCIA_ANEXO_PGDAS_X_DOMINIO",
                "titulo": f"Anexo no PGDAS-D ({anexos_pg}) diferente do apurado no Domínio ({sorted(anexos_usados)})",
                "descricao": (
                    f"O PGDAS-D foi transmitido no(s) Anexo(s) {anexos_pg}, mas o Domínio apurou no(s) Anexo(s) {sorted(anexos_usados)}. "
                    f"Ação recomendada: revisar o enquadramento tributário e retificar o PGDAS-D ou o Domínio."
                ),
                "valor_base_afetado": round(rec_pg, 2),
                "impacto_estimado_imposto": None,
                "evidencias": {"anexos_pgdas": anexos_pg, "anexos_dominio": sorted(anexos_usados)},
            })

        if (
            3 in anexos_pg
            and fr_pg is not None
            and fr_anexo_pg == 5
            and any(k in ramo_text for k in FATOR_R_KEYWORDS)
        ):
            achados.append({
                "severidade": "CRITICO",
                "categoria": "PGDAS_ANEXO_III_COM_FATOR_R_ANEXO_V",
                "titulo": f"PGDAS-D alocou {_brl(rec_pg)} no Anexo III, mas o Fator R é {fr_pg:.2f} (< 0,28 → Anexo V)",
                "descricao": (
                    f"Atividade sujeita ao Fator R ('{emp_ramo}') declarada no PGDAS-D como Anexo III (não sujeita ao Fator R), "
                    f"porém o próprio extrato indica Fator R = {fr_pg:.2f} (Anexo V). "
                    f"Ação recomendada: revisar o cálculo no PGDAS-D, realocar a receita para o Anexo V e emitir guia retificadora."
                ),
                "valor_base_afetado": round(rec_pg, 2),
                "impacto_estimado_imposto": None,
                "evidencias": {"fator_r": fr_pg, "anexos_pgdas": anexos_pg, "ramo": emp_ramo},
            })

    # REGRA 5: Classificação CTN / NBS dos XMLs de NFS-e x Anexos (PGDAS-D / Domínio) + Reforma Tributária (rfb_rtc.db)
    xml_grupos_ctn: list[dict[str, Any]] = []
    if xml_sum.folder_found and xml_sum.nfse_prestados:
        # Fator R decimal (ex: 0.23): prioriza o do PGDAS-D, senão calcula pelo Domínio
        fator_r_dec: float | None = pgdas_data.get("fator_r") if pgdas_data else None
        if fator_r_dec is None:
            f12 = float(
                _fetchone(
                    conn,
                    "SELECT COALESCE(SUM(COALESCE(valor, 0) + COALESCE(VALOR_INSS_CPP, 0)), 0) "
                    "FROM bethadba.efsimples_nacional_folha_anterior "
                    "WHERE codi_emp = ? AND periodo BETWEEN ? AND ?",
                    (codi_emp, p12_ini, p12_fim),
                )[0]
            )
            r12 = float(
                _fetchone(
                    conn,
                    "SELECT COALESCE(SUM(COALESCE(basen, 0) + COALESCE(bases, 0) + COALESCE(basee, 0)), 0) "
                    "FROM bethadba.efsdoimp_simples_nacional "
                    "WHERE codi_emp = ? AND anexo = 0 AND data_sim BETWEEN ? AND ?",
                    (codi_emp, p12_ini, p12_fim),
                )[0]
            ) + float(
                _fetchone(
                    conn,
                    "SELECT COALESCE(SUM(COALESCE(valor, 0)), 0) "
                    "FROM bethadba.efsimples_nacional_receita_bruta_anterior "
                    "WHERE codi_emp = ? AND periodo BETWEEN ? AND ?",
                    (codi_emp, p12_ini, p12_fim),
                )[0]
            )
            if r12 > 0:
                fator_r_dec = round(f12 / r12, 4)

        grupos_map: dict[tuple[str, str], dict[str, Any]] = {}
        esperado_por_anexo: dict[int, float] = {3: 0.0, 4: 0.0, 5: 0.0}
        nbs_incompativeis: list[dict[str, Any]] = []

        for info in xml_sum.nfse_prestados.values():
            if info["chave"] in xml_sum.canceladas_chaves or info["numero"] in xml_sum.canceladas_numeros_nfse:
                continue
            ctn = info.get("ctrib_nac") or ""
            cnbs = info.get("cnbs") or ""
            anexo_esp, regra_esp = classify_ctn_anexo(ctn, fator_r_dec)
            g = grupos_map.setdefault(
                (ctn, cnbs),
                {"ctn": ctn, "cnbs": cnbs, "anexo_esperado": anexo_esp, "regra": regra_esp, "qtd": 0, "total": 0.0},
            )
            g["qtd"] += 1
            g["total"] = round(g["total"] + info["valor"], 2)
            if anexo_esp in esperado_por_anexo:
                esperado_por_anexo[anexo_esp] = round(esperado_por_anexo[anexo_esp] + info["valor"], 2)

        for (ctn, cnbs), g in sorted(grupos_map.items()):
            rfb_check = check_nbs_lc116_rfb(ctn, cnbs) if (ctn and cnbs) else None
            if rfb_check and not rfb_check.get("compativel_rfb"):
                nbs_incompativeis.append(rfb_check)
            g["rfb_rtc"] = rfb_check
            xml_grupos_ctn.append(g)

        if pgdas_data and any(v > 0 for v in esperado_por_anexo.values()):
            declarado_por_anexo: dict[int, float] = {3: 0.0, 4: 0.0, 5: 0.0}
            for act in pgdas_data.get("atividades") or []:
                ax = act.get("anexo")
                if ax in declarado_por_anexo:
                    declarado_por_anexo[ax] = round(declarado_por_anexo[ax] + float(act.get("receita") or 0), 2)

            anexos_esp_set = {k for k, v in esperado_por_anexo.items() if v > 1.0}
            anexos_dec_set = {k for k, v in declarado_por_anexo.items() if v > 1.0}
            if anexos_esp_set != anexos_dec_set:
                fr_txt = f"{fator_r_dec:.2f}" if fator_r_dec is not None else "N/D"
                grupos_txt = "; ".join(
                    f"CTN {g['ctn']} / NBS {g['cnbs'] or '-'} (Anexo {g['anexo_esperado'] or '?'}, {g['qtd']} nota(s), {_brl(g['total'])})"
                    for g in xml_grupos_ctn
                )
                achados.append({
                    "severidade": "CRITICO",
                    "categoria": "DESMEMBRAMENTO_ANEXO_CTN_X_PGDAS",
                    "titulo": f"Alocação de Anexo divergente entre CTN/NBS das NFS-e e o PGDAS-D (Fator R = {fr_txt})",
                    "descricao": (
                        f"Esperado pelos CTNs (Fator R={fr_txt}): III {_brl(esperado_por_anexo[3])}, IV {_brl(esperado_por_anexo[4])}, V {_brl(esperado_por_anexo[5])}. "
                        f"Declarado no PGDAS-D: III {_brl(declarado_por_anexo[3])}, IV {_brl(declarado_por_anexo[4])}, V {_brl(declarado_por_anexo[5])}. "
                        f"Grupos XML: {grupos_txt}. "
                        f"Ação recomendada: realocar as receitas nos anexos corretos no PGDAS-D e emitir guia retificadora."
                    ),
                    "valor_base_afetado": round(sum(abs(esperado_por_anexo[k] - declarado_por_anexo[k]) for k in (3, 4, 5)) / 2.0, 2),
                    "impacto_estimado_imposto": None,
                    "evidencias": {
                        "fator_r": fator_r_dec,
                        "esperado_por_anexo": esperado_por_anexo,
                        "declarado_por_anexo": declarado_por_anexo,
                        "grupos_xml": xml_grupos_ctn,
                    },
                })

        if nbs_incompativeis:
            achados.append({
                "severidade": "ATENCAO",
                "categoria": "NBS_INCOMPATIVEL_LC116_RFB",
                "titulo": f"{len(nbs_incompativeis)} par(es) CTN/NBS nos XMLs não encontrado(s) na tabela oficial da Receita Federal",
                "descricao": (
                    "Na base oficial da Reforma Tributária (CLASSIF_NBS_INDOP_LC), há combinação de item LC 116 x NBS sem correspondência. "
                    "Ação recomendada: revisar o código NBS vinculado ao serviço visando conformidade com CBS/IBS (2027)."
                ),
                "valor_base_afetado": None,
                "impacto_estimado_imposto": None,
                "evidencias": {"incompativeis": nbs_incompativeis[:10]},
            })

    # Fator R 12 meses (Domínio)
    if any(a in (3, 5) for a in anexos_usados) and any(k in ramo_text for k in FATOR_R_KEYWORDS):
        folha_12m = float(
            _fetchone(
                conn,
                "SELECT COALESCE(SUM(COALESCE(valor, 0) + COALESCE(VALOR_INSS_CPP, 0)), 0) "
                "FROM bethadba.efsimples_nacional_folha_anterior "
                "WHERE codi_emp = ? AND periodo BETWEEN ? AND ?",
                (codi_emp, p12_ini, p12_fim),
            )[0]
        )
        rbt12_sn = float(
            _fetchone(
                conn,
                "SELECT COALESCE(SUM(COALESCE(basen, 0) + COALESCE(bases, 0) + COALESCE(basee, 0)), 0) "
                "FROM bethadba.efsdoimp_simples_nacional "
                "WHERE codi_emp = ? AND anexo = 0 AND data_sim BETWEEN ? AND ?",
                (codi_emp, p12_ini, p12_fim),
            )[0]
        )
        rbt12_ant = float(
            _fetchone(
                conn,
                "SELECT COALESCE(SUM(COALESCE(valor, 0)), 0) "
                "FROM bethadba.efsimples_nacional_receita_bruta_anterior "
                "WHERE codi_emp = ? AND periodo BETWEEN ? AND ?",
                (codi_emp, p12_ini, p12_fim),
            )[0]
        )
        rbt12 = rbt12_sn + rbt12_ant
        fator_r = (folha_12m / rbt12 * 100.0) if rbt12 > 0 else 0.0

        if 3 in anexos_usados and rbt12 > 0 and fator_r < 28.0:
            achados.append({
                "severidade": "CRITICO",
                "categoria": "FATOR_R_ABAIXO_28_ANEXO_III",
                "titulo": f"Anexo III utilizado com Fator R calculado em {fator_r:.1f}% (< 28%)",
                "descricao": "Atividade sujeita ao Fator R tributada no Anexo III sem atingir 28% de folha nos últimos 12 meses.",
                "valor_base_afetado": round(base_total_sn, 2),
                "impacto_estimado_imposto": None,
                "evidencias": {"folha_12m": round(folha_12m, 2), "rbt12": round(rbt12, 2), "fator_r_pct": round(fator_r, 2)},
            })
        elif 5 in anexos_usados and rbt12 > 0 and fator_r >= 28.0:
            achados.append({
                "severidade": "CRITICO",
                "categoria": "ANEXO_V_COM_FATOR_R_28",
                "titulo": f"Anexo V utilizado mesmo com Fator R em {fator_r:.1f}% (>= 28%)",
                "descricao": "Empresa atingiu Fator R >= 28% e poderia tributar pelo Anexo III (alíquota menor).",
                "valor_base_afetado": round(base_total_sn, 2),
                "impacto_estimado_imposto": None,
                "evidencias": {"folha_12m": round(folha_12m, 2), "rbt12": round(rbt12, 2), "fator_r_pct": round(fator_r, 2)},
            })
        elif 5 in anexos_usados and rbt12 > 0 and 20.0 <= fator_r < 28.0:
            achados.append({
                "severidade": "ATENCAO",
                "categoria": "OPORTUNIDADE_FATOR_R",
                "titulo": f"Anexo V com Fator R próximo de 28% ({fator_r:.1f}%)",
                "descricao": "Planejamento tributário: pequeno ajuste de folha/pró-labore pode migrar a empresa para o Anexo III.",
                "valor_base_afetado": round(base_total_sn, 2),
                "impacto_estimado_imposto": None,
                "evidencias": {"folha_12m": round(folha_12m, 2), "rbt12": round(rbt12, 2), "fator_r_pct": round(fator_r, 2), "das_atual": round(das_total_sn, 2)},
            })

    conn.rollback()

    criticos = sum(1 for a in achados if a["severidade"] == "CRITICO")
    atencao = sum(1 for a in achados if a["severidade"] == "ATENCAO")
    resumo_status = "CRITICO" if criticos > 0 else ("ATENCAO" if atencao > 0 else "OK")

    xml_total_ativo = 0.0
    if xml_sum.folder_found:
        xml_total_ativo = (
            sum(v["valor"] for ch, v in xml_sum.nfe_saidas.items() if ch not in xml_sum.canceladas_chaves)
            + sum(v["valor"] for ch, v in xml_sum.nfce_saidas.items() if ch not in xml_sum.canceladas_chaves)
            + sum(
                v["valor"]
                for v in xml_sum.nfse_prestados.values()
                if v["chave"] not in xml_sum.canceladas_chaves and v["numero"] not in xml_sum.canceladas_numeros_nfse
            )
        )

    now_brt = datetime.now(BRT)
    report = {
        "schema_version": "1.0",
        "id_execucao": f"{competencia_yyyy_mm}_emp{codi_emp:04d}_{now_brt.strftime('%Y%m%dT%H%M%S')}",
        "competencia": competencia_yyyy_mm,
        "gerado_em": now_brt.isoformat(timespec="seconds"),
        "empresa": {
            "codi_emp": codi_emp,
            "nome": emp_nome,
            "cnpj": emp_cnpj,
            "ramo": emp_ramo,
            "regime": "SIMPLES_NACIONAL",
        },
        "apuracao": {
            "anexos": sorted(anexos_usados),
            "base_total": round(base_total_sn, 2),
            "valor_imposto": round(das_total_sn, 2),
            "hash_apuracao": hash_ap,
        },
        "xml_pasta_encontrada": xml_sum.folder_found,
        "extrato_pgdas": pgdas_data,
        "resumo_status": resumo_status,
        "contadores": {
            "criticos": criticos,
            "atencao": atencao,
            "ok": 1 if resumo_status == "OK" else 0,
        },
        "achados": achados,
        "parecer_ia": _build_summary_text(
            emp_nome=emp_nome,
            competencia=competencia_yyyy_mm,
            status=resumo_status,
            achados=achados,
            xml_found=xml_sum.folder_found,
            xml_total=xml_total_ativo,
            dom_total=tot_saidas + tot_servicos,
            sn_base=base_total_sn,
            sn_das=das_total_sn,
            anexos=sorted(anexos_usados),
            pgdas_data=pgdas_data,
        ),
    }
    return report


def _build_summary_text(
    emp_nome: str,
    competencia: str,
    status: str,
    achados: list[dict[str, Any]],
    xml_found: bool = False,
    xml_total: float = 0.0,
    dom_total: float = 0.0,
    sn_base: float = 0.0,
    sn_das: float = 0.0,
    anexos: list[int] | None = None,
    pgdas_data: dict[str, Any] | None = None,
) -> str:
    anexos_str = ", ".join(str(a) for a in (anexos or [])) or "-"
    pgdas_str = ""
    if pgdas_data:
        pgdas_str = (
            f" | PGDAS-D = {_brl(pgdas_data.get('receita_bruta_pa', 0))} "
            f"(Anexo {', '.join(str(a) for a in (pgdas_data.get('anexos') or [])) or '-'}, "
            f"DAS {_brl(pgdas_data.get('valor_das', 0))})"
        )
    cabecalho = (
        f"Competência {competencia} | {emp_nome} | Anexo(s) Domínio: {anexos_str}\n"
        f"Totais comparados: XMLs ativos = {_brl(xml_total) if xml_found else 'Pasta não localizada'} | "
        f"Notas Domínio = {_brl(dom_total)} | Base Simples Domínio = {_brl(sn_base)} (DAS {_brl(sn_das)}){pgdas_str}"
    )
    if not achados:
        return (
            f"{cabecalho}\n\n"
            "Conclusão (OK): Os valores dos XMLs, lançamentos no Domínio e base apurada no Simples Nacional estão alinhados, sem divergências."
        )
    linhas = [cabecalho, f"\nConclusão ({status} — {len(achados)} ponto(s) para revisão):"]
    for idx, a in enumerate(achados, 1):
        linhas.append(f"{idx}. [{a['severidade']}] {a['titulo']}\n   {a['descricao']}")
    return "\n".join(linhas)


def save_report(report: dict[str, Any]) -> Path:
    comp_dir = OUTPUT_DIR / report["competencia"]
    comp_dir.mkdir(parents=True, exist_ok=True)
    out_path = comp_dir / f"emp_{report['empresa']['codi_emp']:04d}.json"
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return out_path


def dispatch_webhook(report: dict[str, Any]) -> bool:
    """Envia o relatório JSON para o webhook configurado ou enfileira em pendentes/."""
    if not WEBHOOK_URL:
        return False
    data = json.dumps(report, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": "DominioAuditor/1.0",
    }
    if WEBHOOK_TOKEN:
        headers["Authorization"] = f"Bearer {WEBHOOK_TOKEN}"
    req = urllib.request.Request(WEBHOOK_URL, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=WEBHOOK_TIMEOUT_SEC) as resp:
            if 200 <= resp.status < 300:
                return True
    except Exception:
        pass

    PENDING_DIR.mkdir(parents=True, exist_ok=True)
    pending_file = PENDING_DIR / f"{report['id_execucao']}.json"
    pending_file.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return False
