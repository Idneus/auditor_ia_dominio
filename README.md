# Auditor Fiscal IA + MCP para Domínio Sistemas (SQL Anywhere)

Conjunto de ferramentas open-source em Python (32-bit, compatível com o driver ODBC nativo `dbrsa17.dll` do SAP SQL Anywhere 17 da Thomson Reuters / Domínio Sistemas) para:

1. **Auditoria Fiscal Automatizada (`dominio-auditor/`):**
   - Cruza **XMLs** (NF-e, NFC-e, NFS-e Padrão Nacional e CT-e), **escrituração/apuração no Domínio** e **Extrato oficial do PGDAS-D** (PDF).
   - Classifica serviços por **CTN (LC 116)** e **NBS**, validando Anexos III, IV e V do Simples Nacional e Fator R (com base opcional compilada dos repositórios públicos da Receita Federal / Calculadora RTC).
   - Identifica **XMLs não importados** no Domínio (em janela móvel configurável de 6 meses), incluindo detecção automática de notas que exigem lançamento manual (ex.: `tpNF=0` emitida por terceiro).
   - Publica resultados via Webhook/API REST.

2. **Servidor MCP Somente Leitura (`dominio-mcp/`):**
   - Servidor **Model Context Protocol (MCP)** puro em Python (stdio) que permite a assistentes de IA consultar o banco `contabil` do Domínio via ODBC com bloqueio estrito de escrita (`SELECT` / `WITH` apenas).

---

## Estrutura do Repositório

- `dominio-auditor/`
  - `config.py` — Carregamento de `.env`, caminhos, janela móvel (`get_active_competencias`).
  - `watcher.py` — Monitoramento incremental de apurações do Simples Nacional (`state.json`).
  - `auditor.py` — Motor de regras fiscais e geração/envio de relatórios JSON.
  - `xml_reader.py` — Leitor rápido de NF-e, NFC-e, NFS-e e cancelamentos (`.xml` e `.zip`).
  - `xml_sync.py` — Inventário de XMLs ainda não importados no Domínio (`xml_sync_index.db`).
  - `parcial_xmls.py` — Verificação manual somente leitura de XMLs pendentes (sem envio para API).
  - `pgdas_reader.py` — Leitor/parser de Extrato PGDAS-D (PDF).
  - `lc116_anexos.py` & `build_rfb_db.py` — Regras de Anexo/Fator R por CTN/NBS e compilador da base RFB.
  - `DOCUMENTACAO_AUDITOR.md` — Documentação técnica detalhada.
  - `DEPLOY_SERVIDOR.md` — Guia de implantação em servidor Windows.
- `dominio-mcp/`
  - `server.py` — Servidor MCP somente leitura para SQL Anywhere 17 (32-bit).

---

## Requisitos

- Windows com **Python 32-bit** (obrigatório quando o driver ODBC `SQL Anywhere 17` da Domínio é 32-bit).
- DSN ODBC 32-bit configurado (ex.: `AUDITOR_IA`) apontando para o banco `contabil` com usuário **somente leitura**.
- Dependências Python:
  ```powershell
  pip install -r requirements.txt
  ```

## Configuração Rápida

1. Copie `dominio-auditor/.env.example` para `dominio-auditor/.env` e preencha suas variáveis.
2. Execute a leitura parcial de XMLs (somente leitura, sem envio):
   ```powershell
   python dominio-auditor/parcial_xmls.py
   ```
3. Para mais detalhes de arquitetura, regras e agendamento no Windows Task Scheduler, veja:
   - [dominio-auditor/DOCUMENTACAO_AUDITOR.md](./dominio-auditor/DOCUMENTACAO_AUDITOR.md)
   - [dominio-auditor/DEPLOY_SERVIDOR.md](./dominio-auditor/DEPLOY_SERVIDOR.md)
