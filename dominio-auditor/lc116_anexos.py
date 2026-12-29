"""Classificação oficial de Serviços (CTN / LC 116 + NBS + rfb_rtc.db) para Anexos do Simples Nacional e Reforma Tributária."""

from __future__ import annotations

import sqlite3
from pathlib import Path

RFB_DB_PATH = Path(__file__).resolve().parent / "referencias_rfb" / "rfb_rtc.db"

# Itens da LC 116/2003 no Anexo IV direto (Art. 18, § 5º-C da LC 123/2006)
_LC116_ANEXO_IV = {
    "07.02", "07.04", "07.05", "07.06", "07.10", "07.17",
    "11.02",
    "17.14",
}

# Itens da LC 116/2003 no Anexo III direto (não sujeitos ao Fator R)
_LC116_ANEXO_III_DIRETO = {
    "06.01", "06.02", "06.03", "06.05", "06.06",
    "08.01", "08.02",
    "09.01", "09.02", "09.03",
    "12.01", "12.02", "12.03", "12.04", "12.05", "12.06", "12.07", "12.08",
    "12.09", "12.10", "12.11", "12.12", "12.13", "12.14", "12.15", "12.16", "12.17",
    "13.02", "13.03", "13.04", "13.05",
    "14.01", "14.02", "14.03", "14.04", "14.05", "14.06", "14.07", "14.08",
    "14.09", "14.10", "14.11", "14.12", "14.13", "14.14",
    "15.10", "15.11", "15.12",
    "16.01", "16.02",
    "17.19",  # Contabilidade (Anexo III direto)
    "25.01", "25.02", "25.03", "25.04", "25.05",
    "26.01",
    "37.01",
}

# Prefixos (grupos LC 116) sujeitos ao Fator R (Anexo III se Fator R >= 0,28; Anexo V se < 0,28)
_LC116_FATOR_R_ITENS = {
    "06.04",  # Ginástica, dança, esportes, pilates
    "07.01",  # Engenharia, arquitetura, agronomia, urbanismo
    "07.03", "07.18", "07.19", "07.20", "07.21", "07.22",
    "17.01", "17.02", "17.03", "17.04", "17.05", "17.06", "17.08", "17.09",
    "17.10", "17.11", "17.12", "17.13", "17.15", "17.16", "17.17", "17.18",
    "17.20", "17.21", "17.22", "17.23", "17.24", "17.25",
}
_LC116_FATOR_R_GRUPOS = {"01", "04", "05", "10", "29", "30", "31", "32", "33", "34"}


def ctn_to_lc116(ctrib_nac: str) -> str:
    """Converte cTribNac (6 dígitos, ex: '100501') para item LC 116 ('10.05')."""
    digits = "".join(ch for ch in (ctrib_nac or "") if ch.isdigit())
    if len(digits) >= 4:
        return f"{digits[:2]}.{digits[2:4]}"
    return ""


def classify_ctn_anexo(ctrib_nac: str, fator_r_ratio: float | None = None) -> tuple[int | None, str]:
    """Retorna (anexo_esperado, regra) para um código cTribNac (CTN).

    fator_r_ratio deve estar na escala decimal (ex: 0.23 = 23%, 1.32 = 132%).
    """
    lc = ctn_to_lc116(ctrib_nac)
    if not lc:
        return None, "DESCONHECIDO"

    if lc in _LC116_ANEXO_IV:
        return 4, "ANEXO_IV"
    if lc in _LC116_ANEXO_III_DIRETO:
        return 3, "ANEXO_III"

    grupo = lc.split(".")[0]
    if lc in _LC116_FATOR_R_ITENS or grupo in _LC116_FATOR_R_GRUPOS:
        if fator_r_ratio is None:
            return None, "FATOR_R"
        return (3 if fator_r_ratio >= 0.28 else 5), ("ANEXO_III (Fator R >= 0,28)" if fator_r_ratio >= 0.28 else "ANEXO_V (Fator R < 0,28)")

    return None, "OUTRO"


def check_nbs_lc116_rfb(ctrib_nac: str, cnbs: str) -> dict | None:
    """Consulta rfb_rtc.db para validar se o par (LC 116, NBS) existe na tabela oficial da Receita Federal."""
    if not RFB_DB_PATH.is_file():
        return None
    lc = ctn_to_lc116(ctrib_nac)
    nbs_digits = "".join(ch for ch in (cnbs or "") if ch.isdigit())
    if not lc or not nbs_digits:
        return None
    lc_unpadded = f"{int(lc.split('.')[0])}.{lc.split('.')[1]}"
    conn = sqlite3.connect(RFB_DB_PATH)
    try:
        cur = conn.cursor()
        row = cur.execute(
            """
            SELECT c.CNIL_LSLC_CD, c.CNIL_NBS_CD, c.CNIL_IOIC_ID, t.CLTR_CD, t.CLTR_DESCRICAO
            FROM CLASSIF_NBS_INDOP_LC c
            LEFT JOIN CLASSIFICACAO_TRIBUTARIA t ON t.CLTR_ID = c.CNIL_CLTR_ID
            WHERE (c.CNIL_LSLC_CD = ? OR c.CNIL_LSLC_CD = ?)
              AND c.CNIL_NBS_CD = ?
            LIMIT 1
            """,
            (lc, lc_unpadded, nbs_digits),
        ).fetchone()
        if row:
            return {
                "compativel_rfb": True,
                "lc116": row[0],
                "nbs": row[1],
                "indop": row[2],
                "cclasstrib": row[3],
                "cclasstrib_desc": row[4],
            }
        # Verifica se o NBS existe na tabela NBS
        nbs_exists = cur.execute("SELECT NBS_DESCRICAO FROM NBS WHERE NBS_CD = ?", (nbs_digits,)).fetchone()
        return {
            "compativel_rfb": False,
            "lc116": lc,
            "nbs": nbs_digits,
            "nbs_desc": nbs_exists[0] if nbs_exists else None,
        }
    finally:
        conn.close()
