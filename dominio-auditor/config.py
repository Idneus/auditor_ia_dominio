"""Configurações do Auditor Fiscal Domínio + XML."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
BRT = timezone(timedelta(hours=-3))


def _load_dotenv(env_path: Path) -> None:
    """Carrega variáveis de um arquivo .env local sem sobrescrever variáveis já definidas."""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


_load_dotenv(BASE_DIR / ".env")
_load_dotenv(BASE_DIR / "auditoria-fiscal.env")

DSN_NAME = os.environ.get("DOMINIO_DSN", "AUDITOR_IA")
XML_ROOT = Path(os.environ.get("DOMINIO_XML_ROOT", r"\\SERVIDOR\XML\001_XML_ARQUIVO"))

OUTPUT_DIR = BASE_DIR / "relatorios"
PENDING_DIR = BASE_DIR / "pendentes"
STATE_FILE = BASE_DIR / "state.json"

# Configurar no .env quando o endpoint do sistema do escritório estiver pronto:
API_BASE_URL = os.environ.get("AUDITOR_API_BASE_URL", "").strip().rstrip("/")
WEBHOOK_URL = (
    os.environ.get("AUDITOR_WEBHOOK_URL", "").strip()
    or (f"{API_BASE_URL}/relatorios" if API_BASE_URL else "")
)
EXTRATO_URL = (
    os.environ.get("AUDITOR_EXTRATO_URL", "").strip()
    or (f"{API_BASE_URL}/extrato-simples" if API_BASE_URL else "")
)
XMLS_NAO_IMPORTADOS_URL = (
    os.environ.get("AUDITOR_XMLS_NAO_IMPORTADOS_URL", "").strip()
    or (f"{API_BASE_URL}/xmls-nao-importados" if API_BASE_URL else "")
)
WEBHOOK_TOKEN = (
    os.environ.get("AUDITOR_WEBHOOK_TOKEN", "").strip()
    or os.environ.get("AUDITOR_WEBHOOK_TOKEN", "").strip()
)
WEBHOOK_TIMEOUT_SEC = 15

# Janela móvel de competências (padrão: últimos 6 meses, sem trava inicial)
AUDITOR_MIN_COMPETENCIA = os.environ.get("AUDITOR_MIN_COMPETENCIA", "").strip()
AUDITOR_WINDOW_MONTHS = int(os.environ.get("AUDITOR_WINDOW_MONTHS", "6"))


def get_active_competencias(
    months: int = AUDITOR_WINDOW_MONTHS,
    min_comp: str = AUDITOR_MIN_COMPETENCIA,
) -> list[str]:
    """Retorna a lista de competências YYYY-MM na janela móvel (mais recente primeiro)."""
    now = datetime.now(BRT)
    year, month = now.year, now.month
    comps: list[str] = []
    for _ in range(max(1, months)):
        comp = f"{year:04d}-{month:02d}"
        if min_comp and comp < min_comp:
            break
        comps.append(comp)
        month -= 1
        if month == 0:
            month = 12
            year -= 1
    return comps

# CFOPs que normalmente NÃO compõem receita bruta tributável no Simples Nacional
NON_TAXABLE_CFOPS = {
    1201, 1202, 1410, 1411, 2201, 2202, 2410, 2411,  # Devoluções de venda (entradas)
    5151, 5152, 6151, 6152,  # Transferências
    5201, 5202, 5411, 6201, 6202, 6411,  # Devoluções de compra (saídas)
    5910, 6910,  # Bonificação / doação / brinde
    5912, 6912, 5913, 6913, 5914, 6914, 5915, 6915, 5916, 6916,  # Demonstração / conserto
    5927, 6927,  # Baixa de estoque / perda
    5949, 6949,  # Outras saídas não especificadas
}

# CFOPs de devolução de venda na entrada
RETURN_ENTRY_CFOPS = {1201, 1202, 1410, 1411, 2201, 2202, 2410, 2411}

# Palavras-chave de ramos sujeitos ao Fator R ou Anexo IV
FATOR_R_KEYWORDS = (
    "medic", "odonto", "clinic", "clínic", "pilates", "fisio", "psico",
    "engenh", "arquitet", "consult", "represent", "software", "informát",
    "veterin", "fonoaudi", "nutri", "biomed", "laborat",
    "imob", "administra", "corretag", "agenc", "intermedia",
)

ANEXO_IV_KEYWORDS = (
    "construt", "construç", "construc", "vigil", "limpeza", "conserva",
    "advoc", "advog", "obra",
)
