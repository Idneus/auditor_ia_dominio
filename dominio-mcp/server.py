"""Read-only MCP stdio server for Thomson Reuters Domínio (SAP SQL Anywhere 17 via ODBC)."""

from __future__ import annotations

import json
import os
import re
import sys
from typing import Any

import pyodbc

DSN_NAME = os.environ.get("DOMINIO_DSN", "AUDITOR_IA")
MAX_ROWS_CAP = 500

FORBIDDEN_KEYWORDS = (
    "INSERT",
    "UPDATE",
    "DELETE",
    "DROP",
    "ALTER",
    "CREATE",
    "TRUNCATE",
    "MERGE",
    "EXEC",
    "EXECUTE",
    "CALL",
    "GRANT",
    "REVOKE",
    "COMMIT",
    "ROLLBACK",
    "BACKUP",
    "RESTORE",
)
_FORBIDDEN_RE = re.compile(
    r"\b(" + "|".join(FORBIDDEN_KEYWORDS) + r")\b", re.IGNORECASE
)
_LINE_COMMENT_RE = re.compile(r"--[^\r\n]*")
_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_STRING_LITERAL_RE = re.compile(r"'(?:''|[^'])*'")


def _get_connection() -> pyodbc.Connection:
    """Open a read-only ODBC connection to the Domínio SQL Anywhere database."""
    conn = pyodbc.connect(f"DSN={DSN_NAME}", autocommit=False, timeout=15)
    return conn


def _validate_read_only_sql(sql: str) -> str | None:
    """Return an error message if sql is not strictly a single read-only SELECT/WITH query."""
    if not sql or not sql.strip():
        return "Query SQL vazia."

    cleaned = _BLOCK_COMMENT_RE.sub(" ", sql)
    cleaned = _LINE_COMMENT_RE.sub(" ", cleaned).strip()

    # Strip trailing semicolon; reject multiple statements.
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].strip()
    without_strings = _STRING_LITERAL_RE.sub("''", cleaned)
    if ";" in without_strings:
        return "Múltiplas instruções SQL não são permitidas."

    first_token = without_strings.split(None, 1)[0].upper() if without_strings else ""
    if first_token not in ("SELECT", "WITH"):
        return f"Apenas consultas SELECT ou WITH são permitidas (recebido: {first_token})."

    match = _FORBIDDEN_RE.search(without_strings)
    if match:
        return f"Palavra-chave não permitida em modo somente leitura: {match.group(1).upper()}."

    return None


def list_tables(search: str = "", limit: int = 50) -> dict[str, Any]:
    """List user tables and views in the Domínio database."""
    limit = max(1, min(int(limit), MAX_ROWS_CAP))
    search_pattern = f"%{search.strip()}%" if search.strip() else "%"

    sql = f"""
    SELECT TOP {limit}
        u.user_name AS schema_name,
        t.table_name,
        CASE t.table_type
            WHEN 1 THEN 'TABLE'
            WHEN 21 THEN 'VIEW'
            ELSE 'OTHER'
        END AS table_type,
        t.count AS approx_rows
    FROM SYS.SYSTAB t
    JOIN SYS.SYSUSER u ON u.user_id = t.creator
    WHERE u.user_name NOT IN ('SYS', 'dbo', 'rs_systabgroup', 'SA_DEBUG', 'DIAGNOSTICS')
      AND t.table_name LIKE ?
    ORDER BY t.count DESC, t.table_name ASC
    """
    with _get_connection() as conn:
        cur = conn.cursor()
        rows = cur.execute(sql, (search_pattern,)).fetchall()
        conn.rollback()

    return {
        "count": len(rows),
        "tables": [
            {
                "schema": r[0],
                "table_name": r[1],
                "type": r[2],
                "approx_rows": r[3],
            }
            for r in rows
        ],
    }


def describe_table(table_name: str, schema: str = "bethadba") -> dict[str, Any]:
    """Describe columns of a table or view."""
    if not table_name or not table_name.strip():
        raise ValueError("table_name é obrigatório.")

    sql = """
    SELECT
        c.column_id,
        c.column_name,
        d.domain_name AS data_type,
        c.width,
        c.scale,
        c.nulls
    FROM SYS.SYSTABCOL c
    JOIN SYS.SYSTAB t ON t.table_id = c.table_id
    JOIN SYS.SYSUSER u ON u.user_id = t.creator
    JOIN SYS.SYSDOMAIN d ON d.domain_id = c.domain_id
    WHERE LOWER(t.table_name) = LOWER(?)
      AND LOWER(u.user_name) = LOWER(?)
    ORDER BY c.column_id
    """
    with _get_connection() as conn:
        cur = conn.cursor()
        rows = cur.execute(sql, (table_name.strip(), schema.strip())).fetchall()
        conn.rollback()

    return {
        "schema": schema,
        "table_name": table_name,
        "columns": [
            {
                "ordinal": r[0],
                "name": r[1],
                "type": r[2],
                "width": r[3],
                "scale": r[4],
                "nullable": r[5] == "Y",
            }
            for r in rows
        ],
    }


def query_select(sql: str, max_rows: int = 100) -> dict[str, Any]:
    """Execute a strictly read-only SELECT/WITH query against Domínio."""
    err = _validate_read_only_sql(sql)
    if err:
        raise ValueError(err)

    max_rows = max(1, min(int(max_rows), MAX_ROWS_CAP))
    with _get_connection() as conn:
        cur = conn.cursor()
        cur.execute(sql)
        columns = [desc[0] for desc in cur.description] if cur.description else []
        fetched = cur.fetchmany(max_rows + 1)
        truncated = len(fetched) > max_rows
        rows = [dict(zip(columns, row)) for row in fetched[:max_rows]]
        conn.rollback()

    return {
        "row_count": len(rows),
        "truncated": truncated,
        "columns": columns,
        "rows": rows,
    }


TOOLS = [
    {
        "name": "list_tables",
        "description": (
            "Lista tabelas e views do banco Domínio (SAP SQL Anywhere) ordenadas por volume de registros. "
            "Use 'search' para filtrar pelo nome da tabela (ex.: 'ef', 'fo', 'ct', 'geempre')."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "search": {
                    "type": "string",
                    "description": "Filtro parcial do nome da tabela (opcional).",
                    "default": "",
                },
                "limit": {
                    "type": "integer",
                    "description": "Máximo de tabelas retornadas (padrão 50, máximo 500).",
                    "default": 50,
                },
            },
        },
    },
    {
        "name": "describe_table",
        "description": "Retorna as colunas, tipos e nulabilidade de uma tabela ou view do Domínio.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "table_name": {
                    "type": "string",
                    "description": "Nome da tabela no Domínio (ex.: 'geempre').",
                },
                "schema": {
                    "type": "string",
                    "description": "Schema/criador da tabela (padrão: 'bethadba').",
                    "default": "bethadba",
                },
            },
            "required": ["table_name"],
        },
    },
    {
        "name": "query_select",
        "description": (
            "Executa uma consulta SQL estritamente somente leitura (SELECT ou WITH) no banco Domínio. "
            "Sempre use TOP N no SQL Anywhere (ex.: SELECT TOP 20 * FROM bethadba.geempre)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "sql": {
                    "type": "string",
                    "description": "Consulta SQL SELECT ou WITH (SQL Anywhere 17).",
                },
                "max_rows": {
                    "type": "integer",
                    "description": "Limite máximo de linhas retornadas (padrão 100, máximo 500).",
                    "default": 100,
                },
            },
            "required": ["sql"],
        },
    },
]


def _handle_request(req: dict[str, Any]) -> dict[str, Any] | None:
    method = req.get("method")
    req_id = req.get("id")
    params = req.get("params") or {}

    # Notifications have no id and expect no response.
    if req_id is None:
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "dominio-ro", "version": "1.0.0"},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        try:
            if name == "list_tables":
                res = list_tables(**args)
            elif name == "describe_table":
                res = describe_table(**args)
            elif name == "query_select":
                res = query_select(**args)
            else:
                raise ValueError(f"Ferramenta desconhecida: {name}")

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(res, ensure_ascii=False, indent=2, default=str),
                        }
                    ],
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"Erro: {exc}"}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> None:
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = _handle_request(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
