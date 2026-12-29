# Documentação Técnica — Auditor Fiscal Domínio (`dominio-auditor`)

## 1. Visão Geral: O que é e por que existe
O **`dominio-auditor`** é um agente de auditoria fiscal automatizada que cruza, de forma independente e rastreável, **três fontes de verdade**:
1. **Documentos Fiscais (XMLs)** capturados na rede (`\\SERVIDOR\XML\001_XML_ARQUIVO` ou lotes de teste).
2. **Escrituração e Apuração no Domínio Sistemas** (`SERVIDOR_DOMINIO:2638`, banco `contabil` em SAP SQL Anywhere 17, via ODBC 32 bits com usuário **`AUDITOR_IA`** estritamente somente leitura).
3. **Extrato PGDAS-D oficial** entregue pelo portal do escritório (`seu-portal.exemplo.com`).

**Por que essa arquitetura?**
* **Segurança total na produção:** o acesso ao Domínio é exclusivamente `SELECT` (`AUDITOR_IA`, tipo *Externo*), sem risco de alterar ou corromper a base contábil.
* **Detecção de erros manuais no portal:** ao comparar Domínio × XMLs × Extrato PGDAS-D, o auditor identifica alterações feitas diretamente no portal do Simples Nacional que não batem com a escrituração ou com o Fator R real.
* **Preparação para a Reforma Tributária (CBS/IBS — 2027):** incorpora o banco SQLite oficial compilado dos repositórios da Receita Federal (`github.com/ReceitaFederal`) para validar a correlação `LC 116 (CTN) × NBS`.

---

## 2. Arquitetura e Arquivos do Projeto

| Arquivo | Papel | Como funciona |
| :--- | :--- | :--- |
| [config.py](./config.py) | Configurações e credenciais | Carrega `.env` e `auditoria-fiscal.env`, define DSN `AUDITOR_IA`, caminho dos XMLs, listas de CFOPs não tributáveis e URLs/Token do portal. |
| [watcher.py](./watcher.py) | "Despertar programado" | Calcula `hash_apuracao` por `(empresa, competência)` em `efsdoimp_simples_nacional`, ignora apurações `0,00` sem movimento, aguarda o Extrato PGDAS-D quando aplicável e dispara a auditoria apenas para empresas novas ou recalculadas. |
| [xml_reader.py](./xml_reader.py) | Leitor de XMLs | Lê NF-e, NFC-e, NFS-e (Padrão Nacional/ABRASF) e cancelamentos/eventos, extraindo chave, número, valor, `<cTribNac>` (CTN) e `<cNBS>` (NBS). |
| [pgdas_reader.py](./pgdas_reader.py) | Cliente e parser de PGDAS-D | Consulta `GET /extrato-simples`, decodifica `pdf_base64` com `pypdf` e extrai RPA, RBT12, Fator R, blocos de atividades/anexos (incluindo *Escritórios de serviços contábeis → Anexo III*) e valor do DAS. |
| [lc116_anexos.py](./lc116_anexos.py) | Classificador CTN / NBS + RFB | Mapeia itens da LC 116/2003 (`cTribNac`) para Anexos III, IV, V ou Fator R (LC 123/2006) e consulta a tabela `CLASSIF_NBS_INDOP_LC` em `rfb_rtc.db`. |
| [build_rfb_db.py](./build_rfb_db.py) | Compilador da base RFB | Executa os scripts Flyway de `ReceitaFederal/calculadora-rtc-regime-regular` para gerar `referencias_rfb/rfb_rtc.db`. |
| [auditor.py](./auditor.py) | Motor de auditoria e Webhook | Executa as 5 regras de cruzamento, formata os achados e o `parecer_ia`, salva o JSON (`schema_version: "1.0"`) em `relatorios/` e envia via `POST` (com fila de reenvio em `pendentes/`). |

---

## 3. Regras de Auditoria (O quê, Como e Por quê)

### Regra 1 — Completude e Valores: XMLs × Domínio
* **O que faz:** Compara chave a chave (NF-e/NFC-e) e número/chave (NFS-e) da pasta de XMLs contra `efsaidas` e `efservicos` no Domínio.
* **Achados gerados:**
  * `XML_NAO_IMPORTADO_DOMINIO` (`CRITICO`): NF-e/NFC-e existente na pasta XML não consta ativa em `efsaidas`.
  * `NFSE_NAO_IMPORTADA_DOMINIO` (`CRITICO`): NFS-e emitida não consta em `efservicos`.
  * `XML_CANCELADO_ATIVO_DOMINIO` (`CRITICO`): existe XML de cancelamento/evento na pasta, mas a nota continua ativa no Domínio.
  * `DIVERGENCIA_VALOR_XML_DOMINIO` (`CRITICO`): nota existe nos dois lados, porém com valor diferente (ex.: nota zerada manualmente no Domínio sem XML de cancelamento).
* **Por quê:** Evita omissão de receita por falha de importação ou tributação indevida de notas canceladas.

### Regra 2 — Base do Simples × Notas, Devoluções e CFOPs Não Tributáveis
* **O que faz:** Soma saídas (`efsaidas`) e serviços (`efservicos`), abate devoluções (`efentradas` com CFOPs `1201, 1202, 1410, 1411, 2201, 2202, 2410, 2411`) e CFOPs não tributáveis (`5910` bonificação, `5152` transferência, `5202/6202` devolução de compra, `5949` etc.), comparando com a base apurada em `efsdoimp_simples_nacional` (`anexo = 0`).
* **Achados gerados:**
  * `APURACAO_ZERADA_COM_MOVIMENTO` (`CRITICO`): apuração gravada como `R$ 0,00` apesar de existirem notas ou XMLs no mês.
  * `CFOP_NAO_TRIBUTAVEL_NA_BASE` (`CRITICO`): base do Simples supera a receita tributável esperada e há CFOPs não tributáveis (ex.: bonificação `5910` parametrizada para somar no DAS).
  * `DIVERGENCIA_BASE_SN_X_NOTAS` (`ATENCAO`): diferença não explicada entre notas líquidas e base do Simples.
* **Por quê:** Impede pagamento de DAS sobre operações que não são receita bruta e detecta apurações fechadas sem movimento por engano.

### Regra 3 — Ramo / Operação e Fator R (12 meses) no Domínio
* **O que faz:** Cruza operação (mercadoria vs serviço), ramo em `geempre` e histórico de 12 meses (`efsimples_nacional_folha_anterior` ÷ receita 12m).
* **Achados gerados:**
  * `ANEXO_INADEQUADO_SERVICO` / `ANEXO_INADEQUADO_MERCADORIA` (`CRITICO`).
  * `VERIFICAR_ANEXO_IV` (`ATENCAO`): atividades típicas de Anexo IV (construção, obras, vigilância, limpeza, advocacia) apuradas em Anexo III/V.
  * `FATOR_R_ABAIXO_28_ANEXO_III` (`CRITICO`): atividade sujeita ao Fator R tributada no Anexo III com folha < 28%.
  * `ANEXO_V_COM_FATOR_R_28` (`CRITICO`) e `OPORTUNIDADE_FATOR_R` (`ATENCAO` quando entre 20% e 28%).
* **Por quê:** Garante conformidade legal (risco de autuação) e identifica economia tributária legítima.

### Regra 4 — Cruzamento Triplo com o Extrato PGDAS-D
* **O que faz:** Compara o PDF oficial do PGDAS-D contra a apuração do Domínio e o Fator R.
* **Achados gerados:**
  * `PGDAS_SEM_APURACAO_DOMINIO` (`CRITICO`): PGDAS-D transmitido no portal, mas sem apuração gravada no Domínio na competência.
  * `DIVERGENCIA_PGDAS_X_DOMINIO` (`CRITICO`): receita ou valor do DAS no PGDAS-D difere do Domínio.
  * `DIVERGENCIA_ANEXO_PGDAS_X_DOMINIO` (`CRITICO`): anexos declarados no PGDAS-D diferem dos apurados no Domínio.
  * `PGDAS_ANEXO_III_COM_FATOR_R_ANEXO_V` (`CRITICO`): PGDAS-D alocou no Anexo III uma atividade sujeita ao Fator R cujo próprio extrato indica Fator R < 0,28 (Anexo V).
* **Por quê:** Captura alterações feitas manualmente direto no portal do Simples Nacional.

### Regra 5 — Classificação por CTN (`cTribNac`) / NBS e Reforma Tributária (`rfb_rtc.db`)
* **O que faz:** Agrupa as NFS-e XMLs por `(cTribNac, cNBS)`, calcula o Anexo esperado pela LC 116/2003 + Fator R, compara com o desmembramento por Anexo no PGDAS-D e valida `(LC 116, NBS)` na tabela oficial `CLASSIF_NBS_INDOP_LC` da Receita Federal.
* **Achados gerados:**
  * `DESMEMBRAMENTO_ANEXO_CTN_X_PGDAS` (`CRITICO`): anexos esperados pelos CTNs das notas divergem dos anexos declarados no PGDAS-D.
  * `NBS_INCOMPATIVEL_LC116_RFB` (`ATENCAO`): par `(LC 116, NBS)` sem correspondência na base oficial da Reforma Tributária (`rfb_rtc.db`).
* **Por quê:** Elimina a dependência de descrições genéricas no cadastro da empresa e prepara os XMLs para a transição CBS/IBS.

---

## 4. Fluxo de Integração com o Portal (`seu-portal.exemplo.com`)

1. **Autenticação:** `Authorization: Bearer <AUDITOR_WEBHOOK_TOKEN>` e `User-Agent: DominioAuditor/1.0`.
2. **Consulta de Extrato (apenas Simples Nacional):** `GET /api/auditoria-fiscal/extrato-simples?cnpj=...&competencia=YYYY-MM&codi_emp=...`
   * Se `disponivel: false` e `nao_aplicavel: false`, o `watcher.py` mantém a empresa na espera e tenta novamente na próxima rodada.
   * Empresas fora do Simples Nacional não solicitam extrato.
3. **Publicação do Relatório:** `POST /api/auditoria-fiscal/relatorios`
   * Payload `schema_version: "1.0"` com `resumo_status` em `{"CRITICO", "ATENCAO", "OK"}` (o portal faz UPSERT por `(competencia, codi_emp)`).
   * Se o envio falhar, o JSON é salvo em `pendentes/` para reenvio automático.

---

## 5. Comandos Principais

```powershell
# Rodada incremental (despertar programado) para a competência 2026-12
C:\dominio-auditor\.venv\Scripts\python.exe C:\dominio-auditor\watcher.py --competencia 2026-12

# Reprocessar todas as empresas apuradas da competência 2026-11
C:\dominio-auditor\.venv\Scripts\python.exe C:\dominio-auditor\watcher.py --competencia 2026-11 --force

# Recompilar o banco oficial da Receita Federal (rfb_rtc.db)
C:\dominio-auditor\.venv\Scripts\python.exe C:\dominio-auditor\build_rfb_db.py
```
