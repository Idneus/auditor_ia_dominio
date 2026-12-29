# Auditor Fiscal Domínio (`dominio-auditor`)

Estrutura modular para auditar apurações do Simples Nacional no Domínio (`SERVIDOR_DOMINIO`, somente leitura via ODBC `AUDITOR_IA`), cruzar com os XMLs em `\\SERVIDOR\XML\001_XML_ARQUIVO` e gerar relatórios JSON padronizados (`schema_version: 1.0`) prontos para envio via Webhook.

## Arquivos
- `config.py` — parâmetros de conexão, caminho dos XMLs, CFOPs não tributáveis e variáveis do Webhook (`AUDITOR_WEBHOOK_URL`, `AUDITOR_WEBHOOK_TOKEN`).
- `xml_reader.py` — leitura de NF-e, NFC-e, NFS-e e canceladas em `\\SERVIDOR\XML\001_XML_ARQUIVO`.
- `auditor.py` — regras de auditoria, geração do JSON e envio via `POST` (com fila de reenvio em `pendentes/`).
- `watcher.py` — "despertar programado": compara o hash da apuração atual com `state.json` e audita apenas empresas novas ou recalculadas.

## Como rodar manualmente

```powershell
# Auditar todas as empresas apuradas em 12/2026 (forçando geração de todos os JSONs)
C:\dominio-auditor\.venv\Scripts\python.exe C:\dominio-auditor\watcher.py --competencia 2026-12 --force

# Modo incremental (audita só o que mudou desde a última execução)
C:\dominio-auditor\.venv\Scripts\python.exe C:\dominio-auditor\watcher.py --competencia 2026-12
```

Os relatórios são salvos em `relatorios/<YYYY-MM>/emp_<codi_emp>.json`.

## Ligando o Webhook quando seu servidor estiver pronto
Defina as variáveis de ambiente antes de rodar o `watcher.py`:
- `AUDITOR_WEBHOOK_URL` = URL do seu endpoint (ex.: `https://seu-sistema.com.br/api/auditoria/relatorios`)
- `AUDITOR_WEBHOOK_TOKEN` = Token Bearer de autenticação
