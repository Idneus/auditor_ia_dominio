"""Cliente e parser de Extrato PGDAS-D (PDF Base64 ou JSON) do seu-portal.exemplo.com."""

from __future__ import annotations

import base64
import io
import json
import re
import urllib.error
import urllib.request
from typing import Any

from pypdf import PdfReader

from config import EXTRATO_URL, WEBHOOK_TIMEOUT_SEC, WEBHOOK_TOKEN

_ROMAN_TO_INT = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5}


def _ptbr_to_float(raw: str) -> float:
    return float(raw.strip().replace(".", "").replace(",", "."))


def parse_pgdas_pdf(pdf_bytes: bytes) -> dict[str, Any]:
    """Extrai receita bruta, RBT12, Fator R, anexos declarados e valor do DAS de um PDF PGDAS-D."""
    reader = PdfReader(io.BytesIO(pdf_bytes))
    text = "\n".join(page.extract_text() or "" for page in reader.pages)

    receita_pa = 0.0
    m_rpa = re.search(
        r"Receita Bruta do PA \(RPA\) - Competência\s+([\d.,]+)\s+([\d.,]+)\s+([\d.,]+)",
        text,
    )
    if m_rpa:
        receita_pa = _ptbr_to_float(m_rpa.group(3))

    rbt12 = 0.0
    m_rbt = re.search(r"\(RBT12\)\s+([\d.,]+)\s+([\d.,]+)\s+([\d.,]+)", text)
    if m_rbt:
        rbt12 = _ptbr_to_float(m_rbt.group(3))

    fator_r: float | None = None
    fator_r_anexo: int | None = None
    m_fr = re.search(r"Fator\s*r\s*=\s*([\d.,]+)\s*-\s*Anexo\s+(III|V)", text, re.IGNORECASE)
    if m_fr:
        fator_r = _ptbr_to_float(m_fr.group(1))
        fator_r_anexo = _ROMAN_TO_INT.get(m_fr.group(2).upper())

    # Atividades declaradas no item 3
    atividades: list[dict[str, Any]] = []
    act_pattern = re.compile(
        r"Valor do Débito por Tributo para a Atividade \(R\$\):\s*(.*?)\s*Receita Bruta Informada:\s*R\$\s*([\d.,]+)",
        re.DOTALL,
    )
    for m in act_pattern.finditer(text):
        desc = " ".join(m.group(1).split())
        rec = _ptbr_to_float(m.group(2))
        m_anexo = re.search(r"\bAnexo\s+(III|IV|V|II|I)\b", desc)
        anexo_num = _ROMAN_TO_INT.get(m_anexo.group(1)) if m_anexo else None
        if anexo_num is None and "escritórios de serviços contábeis" in desc.lower():
            anexo_num = 3
        nao_sujeito_fr = "não sujeitos ao fator" in desc.lower()
        atividades.append({
            "anexo": anexo_num,
            "receita": round(rec, 2),
            "nao_sujeito_fator_r_marcado": nao_sujeito_fr,
            "descricao": desc,
        })

    # Valor total do DAS (Total Geral da Empresa ou Principal)
    valor_das = 0.0
    m_das = re.search(
        r"4\)\s*Total Geral da Empresa.*?Total do Débito Declarado.*?Total\s+(?:[\d.,]+\s+){8}([\d.,]+)",
        text,
        re.DOTALL,
    )
    if m_das:
        valor_das = _ptbr_to_float(m_das.group(1))
    else:
        m_princ = re.search(r"Principal\s+([\d.,]+)\s+Multa", text)
        if m_princ:
            valor_das = _ptbr_to_float(m_princ.group(1))

    anexos_declarados = sorted({a["anexo"] for a in atividades if a["anexo"] is not None})
    return {
        "receita_bruta_pa": round(receita_pa, 2),
        "rbt12": round(rbt12, 2),
        "fator_r": fator_r,
        "fator_r_anexo_indicado": fator_r_anexo,
        "valor_das": round(valor_das, 2),
        "anexos": anexos_declarados,
        "atividades": atividades,
    }


def fetch_extrato_simples(cnpj: str, competencia_yyyy_mm: str, codi_emp: int) -> dict[str, Any]:
    """Consulta o extrato PGDAS-D no seu-portal.exemplo.com.

    Retorna dict com chave 'status' em {'disponivel', 'aguardando', 'nao_aplicavel', 'erro'}.
    """
    if not EXTRATO_URL:
        return {"status": "erro", "detalhe": "EXTRATO_URL não configurada."}

    clean_cnpj = "".join(ch for ch in cnpj if ch.isdigit())
    url = f"{EXTRATO_URL}?cnpj={clean_cnpj}&competencia={competencia_yyyy_mm}&codi_emp={codi_emp}"
    headers = {
        "Authorization": f"Bearer {WEBHOOK_TOKEN}",
        "User-Agent": "DominioAuditor/1.0",
    }
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=WEBHOOK_TIMEOUT_SEC) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return {"status": "aguardando"}
        return {"status": "erro", "detalhe": f"HTTP {e.code}"}
    except Exception as exc:
        return {"status": "erro", "detalhe": str(exc)}

    if payload.get("nao_aplicavel"):
        return {"status": "nao_aplicavel"}
    if not payload.get("disponivel"):
        return {"status": "aguardando"}

    if payload.get("formato") == "json" and isinstance(payload.get("extrato"), dict):
        return {"status": "disponivel", "extrato": payload["extrato"], "arquivo_nome": payload.get("arquivo_nome")}

    if payload.get("pdf_base64"):
        pdf_bytes = base64.b64decode(payload["pdf_base64"])
        parsed = parse_pgdas_pdf(pdf_bytes)
        return {"status": "disponivel", "extrato": parsed, "arquivo_nome": payload.get("arquivo_nome")}

    return {"status": "erro", "detalhe": "Resposta sem extrato JSON ou pdf_base64."}
