# Guia de Implantação no Servidor (`SERVIDOR_DOMINIO`) — Auditor Fiscal Escritorio

Este documento contém **todas as instruções** para implantar e ativar o **Auditor Fiscal (`dominio-auditor`)** e o **MCP somente leitura (`dominio-mcp`)** no servidor, sem precisar rediscutir arquitetura ou endpoints.

---

## 1. Pré-requisitos de Ambiente no Servidor

1. **Banco de Dados Domínio (SAP SQL Anywhere 17):**
   * **Servidor (`ServerName`):** `srvcontabil`
   * **Host:** `localhost` (ou `SERVIDOR_DOMINIO`) | **Porta:** `2638`
   * **Banco (`DatabaseName`):** `contabil`
   * **Usuário somente leitura (tipo `Externo`):** `AUDITOR_IA`

2. **DSN ODBC 32 bits (`AUDITOR_IA`):**
   * Abra **Fontes de Dados ODBC (32 bits)** (`C:\Windows\SysWOW64\odbcad32.exe`).
   * *Importante:* usar **32 bits** porque a DLL de criptografia `dbrsa17.dll` do instalador Domínio fica em `C:\Program Files\SQL Anywhere 17\Bin32`.
   * Na aba **DSN de Sistema**, crie/verifique a DSN **`AUDITOR_IA`** com driver **SQL Anywhere 17**:
     * **Action:** `Connect to a running database on this computer` (se rodar no próprio `SERVIDOR_DOMINIO`) ou `on another computer`
     * **User ID:** `AUDITOR_IA` | **Password:** senha do usuário `AUDITOR_IA`
     * **Encode password:** `For use on this computer only`
     * **Host:** `localhost` (ou `SERVIDOR_DOMINIO`) | **Port:** `2638`
     * **Server name:** `srvcontabil` | **Database name:** `contabil`
   * Clique em **Test Connection** e confirme sucesso.

3. **Python 32 bits:**
   * Baixar e instalar o **Python 3.12+ ou 3.14 (Windows installer 32-bit)** em `python.org/downloads/windows/`, marcando **`Add python.exe to PATH`**.
   * Criar o ambiente virtual e instalar os pacotes necessários:
     ```powershell
     python -m venv C:\dominio-auditor\.venv
     C:\dominio-auditor\.venv\Scripts\pip.exe install pyodbc pypdf
     ```

---

## 2. Estrutura de Arquivos e Configuração

1. Extrair o conteúdo deste pacote (ex.: em `C:\dominio-auditor\`), contendo:
   * `dominio-auditor\` — motor de auditoria, leitor de XML/ZIP, leitor de PGDAS-D, banco RFB (`referencias_rfb\rfb_rtc.db`) e sincronizador de XMLs.
   * `dominio-mcp\server.py` — servidor MCP stdio somente leitura para uso opcional no chat do Antigravity.

2. **Arquivo de credenciais (`dominio-auditor\auditoria-fiscal.env`):**
   ```env
   AUDITOR_WEBHOOK_TOKEN=<TOKEN_JA_PROVISIONADO>
   AUDITOR_API_BASE_URL=https://seu-portal.exemplo.com/api/auditoria-fiscal
   ```
   * Se no servidor a pasta de XMLs for acessada por caminho local em vez de rede, adicione também no `.env`:
     ```env
     DOMINIO_XML_ROOT=<CAMINHO_LOCAL_PARA_001_XML_ARQUIVO>
     ```
     *(Padrão configurado no `config.py`: `\\SERVIDOR\XML\001_XML_ARQUIVO` — XMLs soltos alimentados a cada 20 minutos.)*

3. **Banco da Reforma Tributária (`rfb_rtc.db`):**
   * Já vai compilado em `dominio-auditor\referencias_rfb\rfb_rtc.db` (`255` itens LC 116, `1.237` NBS, `1.677` correlações `CLASSIF_NBS_INDOP_LC`, `202` `cClassTrib`, `15.162` NCM).
   * Caso precise recompilar a partir dos scripts Flyway da Receita Federal:
     ```powershell
     C:\dominio-auditor\.venv\Scripts\python.exe dominio-auditor\build_rfb_db.py
     ```

---

## 3. API e Endpoints (`seu-portal.exemplo.com`)

Todas as requisições HTTP usam:
* `Authorization: Bearer <AUDITOR_WEBHOOK_TOKEN>`
* `User-Agent: DominioAuditor/1.0` *(obrigatório para não ser bloqueado pelo Cloudflare `1010`)*
* `Content-Type: application/json; charset=utf-8` (nos `POST`s)

### Endpoints ativos:
1. **Consultar/Solicitar Extrato PGDAS-D (apenas Simples Nacional):**
   * `GET https://seu-portal.exemplo.com/api/auditoria-fiscal/extrato-simples?cnpj={cnpj}&competencia={YYYY-MM}&codi_emp={codi_emp}`
   * Retorna `disponivel: true` com `pdf_base64` (decodificado por `pgdas_reader.py`), `disponivel: false` (entra na fila `aguardando_extrato`), ou `nao_aplicavel: true`.
2. **Publicar Relatório de Auditoria (`schema_version: "1.0"`):**
   * `POST https://seu-portal.exemplo.com/api/auditoria-fiscal/relatorios`
   * Status publicados: `CRITICO`, `ATENCAO`, `OK`. Falhas vão para `pendentes/` para reenvio automático.
3. **Publicar Inventário de XMLs não importados (`schema_version: "1.0"`):**
   * `POST https://seu-portal.exemplo.com/api/auditoria-fiscal/xmls-nao-importados`
   * Envia lista por `(competencia, codi_emp)` com `tipo` (`NFE`, `NFCE`, `NFSE`, `CTE`), `chave_acesso`, `direcao` (`EMITIDA`/`RECEBIDA`), `numero`, `serie`, `data_emissao`, `arquivo_nome`. Mantém índice SQLite em `xml_sync_index.db`.

---

## 4. Agendamentos no Windows (`Task Scheduler`)

Execute no PowerShell do servidor (ajustando os caminhos conforme o diretório escolhido, ex. `C:\dominio-auditor`):

```powershell
$py = "C:\dominio-auditor\.venv\Scripts\pythonw.exe"
$dir = "C:\dominio-auditor\dominio-auditor"

# 1) Auditoria Simples Nacional x XMLs x PGDAS-D (07h às 17h, a cada 15 min)
$a1 = New-ScheduledTaskAction -Execute $py -Argument "`"$dir\watcher.py`"" -WorkingDirectory $dir
$t1 = New-ScheduledTaskTrigger -Daily -At 07:00
$t1.Repetition = (New-ScheduledTaskTrigger -Once -At 07:00 -RepetitionInterval (New-TimeSpan -Minutes 15) -RepetitionDuration (New-TimeSpan -Hours 10)).Repetition
Register-ScheduledTask -TaskName "EscritorioAuditorSimples" -Action $a1 -Trigger $t1 -Force

# 2) Sincronização de XMLs não importados (18h, 22h, 03h e 06h)
$a2 = New-ScheduledTaskAction -Execute $py -Argument "`"$dir\xml_sync.py`"" -WorkingDirectory $dir
$t2 = @(
  (New-ScheduledTaskTrigger -Daily -At 18:00),
  (New-ScheduledTaskTrigger -Daily -At 22:00),
  (New-ScheduledTaskTrigger -Daily -At 03:00),
  (New-ScheduledTaskTrigger -Daily -At 06:00)
)
Register-ScheduledTask -TaskName "EscritorioAuditorXmlSync" -Action $a2 -Trigger $t2 -Force
```

---

## 5. MCP no Antigravity (Opcional — para consultas no chat)

Caso instale o Antigravity no servidor e queira consultar o Domínio direto no chat, crie `C:\Users\<USUARIO>\.gemini\antigravity\mcp_config.json`:

```json
{
  "mcpServers": {
    "dominio-ro": {
      "command": "C:\\dominio-auditor\\.venv\\Scripts\\python.exe",
      "args": ["C:\\dominio-auditor\\dominio-mcp\\server.py"],
      "env": { "DOMINIO_DSN": "AUDITOR_IA" }
    }
  }
}
```

---

## 6. Testes de Validação após Instalar no Servidor

```powershell
# 1. Testar conexão ODBC com o Domínio
C:\dominio-auditor\.venv\Scripts\python.exe -c "import pyodbc; c=pyodbc.connect('DSN=AUDITOR_IA'); print(c.execute('SELECT @@VERSION, DB_NAME(), CURRENT USER').fetchone())"

# 2. Testar auditoria Simples + PGDAS-D
C:\dominio-auditor\.venv\Scripts\python.exe C:\dominio-auditor\dominio-auditor\watcher.py --competencia 2026-12

# 3. Testar inventário de XMLs não importados
C:\dominio-auditor\.venv\Scripts\python.exe C:\dominio-auditor\dominio-auditor\xml_sync.py --competencia 2026-12
```
