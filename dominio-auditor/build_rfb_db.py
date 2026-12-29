"""Compila o banco SQLite oficial da Reforma Tributária (rfb_rtc.db) a partir dos scripts Flyway da Receita Federal."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

BASE = Path(__file__).resolve().parent
SQL_ROOT = BASE / "referencias_rfb" / "calculadora-rtc-regime-regular-main" / "flyway" / "sql"
DB_PATH = BASE / "referencias_rfb" / "rfb_rtc.db"


def _migration_sort_key(p: Path) -> tuple[int, str]:
    m = re.match(r"^[BV](\d+)__", p.name)
    return (int(m.group(1)) if m else 999999, p.name)


def build_rfb_db() -> Path:
    if DB_PATH.exists():
        DB_PATH.unlink()

    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA foreign_keys = OFF;")

    criacao_files = sorted((SQL_ROOT / "criacao").glob("B*.sql"), key=_migration_sort_key)
    manut_files = sorted((SQL_ROOT / "manutencao").glob("V*.sql"), key=_migration_sort_key)

    for fp in [*criacao_files, *manut_files]:
        sql = fp.read_text(encoding="utf-8", errors="replace")
        try:
            conn.executescript(sql)
        except Exception as exc:
            print(f"[WARN] {fp.name}: {exc}")

    conn.commit()
    cur = conn.cursor()
    counts = {}
    for tbl in ("LISTA_SERVICOS_LC_116", "NBS", "CLASSIF_NBS_INDOP_LC", "CLASSIFICACAO_TRIBUTARIA", "NCM"):
        try:
            counts[tbl] = cur.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
        except Exception:
            counts[tbl] = -1
    conn.close()
    print("rfb_rtc.db criado:", DB_PATH)
    print("Contagem tabelas RFB:", counts)
    return DB_PATH


if __name__ == "__main__":
    build_rfb_db()
