# O Jornal da Manhã (KOReader Morning Paper)

Todas as manhãs, uma edição diária e datada em EPUB aparece automaticamente no seu catálogo OPDS do Calibre / Calibre-Web. Abra o OPDS no KOReader, toque na edição de hoje e leia — sem cabo, sem conversão para KEPUB e sem intermediários na nuvem.

Adaptado de [kobo-morning-paper](https://github.com/jstriblet/kobo-morning-paper) para **KOReader + Calibre / Calibre-Web OPDS no Windows**, com **curadoria via Gemini** e **tradução automática para PT-BR (0 tokens de LLM por padrão)**.

## Como funciona

1. **Coleta RSS / Atom** (`scripts/paper-feeds.py`): busca os 18 feeds verificados (PT-BR, EN e ZH), filtra páginas `/videos/`, itens antigos ou já publicados (`seen_urls.json`), captura fallback `content_html` do RSS quando disponível e grava ~50–60 candidatos em `candidates.json`.
2. **Curadoria editorial via Gemini** (`scripts/paper-curate.py`): lê `candidates.json` e os títulos das últimas edições, equilibra a seleção entre seus pilares editoriais (máx. 2 por feed), remove promoções/clickbait/duplicatas/paywalls, salva o ranking e justificativas em `curation_report.json` e adiciona as ~10 melhores URLs em `queue.txt`.
   - Modelo padrão: `gemini-3.5-flash-lite` (rápido e compatível com o nível gratuito), com fallback automático para `gemini-4-hydrogen` e, em último caso, seleção balanceada *round-robin* para que a edição nunca falhe.
3. **Fila manual** (`scripts/paper-queue.py`): adicione links avulsos a qualquer momento (`koreader: https://...`, `read: https://...` ou URLs diretas), com opção `--pin` para ignorar o limite de idade e tamanho mínimo.
4. **Extração, limpeza, imagens e tradução em cache** (`scripts/paper-build.py` + `scripts/paper_translate.py`):
   - `trafilatura` (`favor_precision=True`, `deduplicate=True`) extrai cada artigo com suas imagens internas (redimensionadas até 1000px, escala de cinza configurável, sem limite por artigo, ignorando ícones <120px) e fallback genérico para conteúdo completo do RSS se o site retornar HTTP 403.
   - Limpeza genérica remove títulos duplicados (`<h1>`), sufixos de marca nos títulos e cabeçalhos/CTAs óbvios, além de descartar stubs curtos (<250 palavras, exceto `pinned.txt`).
   - Artigos já em português são mantidos como estão; artigos em EN/ZH são traduzidos para PT-BR (`tl=pt-BR`, **0 tokens de LLM**, preservando tags HTML e blocos `<code>`/`<pre>`) e salvos em cache no JSON do artigo.
5. **Geração do EPUB diário em PT-BR**:
   - Gera uma capa estilo jornal impresso (`cover.jpg`, escala de cinza por padrão) com data por extenso em português (`SEXTA-FEIRA, 27 DE NOVEMBRO DE 2026`).
   - Monta uma **capa interna em HTML/CSS nativo** na ordem editorial do Gemini, com selos de caderno (`TECH & IA`, `BRASIL & MUNDO`, `HISTÓRIA & ENSAIOS`, `DESCOBERTAS`), imagens embutidas e teto de `max_edition_articles` (padrão `10` + `pinned.txt`).
6. **Publicação no Calibre / OPDS**: executa o `calibredb.exe` nativo (`--languages por`, tags, série numerada e capa), remove automaticamente edições além de `max_editions` e, opcionalmente, vincula cada edição a uma estante do Calibre-Web no `app.db`.

## Requisitos

- Windows com Python 3.10+
- Calibre (`calibredb.exe`, detectado automaticamente no `PATH` ou em `C:\Program Files\Calibre2\calibredb.exe`)
- Calibre-Web ou Servidor de Conteúdo do Calibre servindo OPDS na rede local
- KOReader instalado no e-reader ou tablet
- Chave da API Gemini (`GEMINI_API_KEY`) para a curadoria editorial (opcional — há fallback automático)

## Instalação e configuração

### 1. Instalar dependências

```powershell
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
```

`opencv-python-headless` e `numpy` são opcionais (usados apenas no filtro de rostos da imagem de capa; defina `"lead_image_avoid_faces": false` para desativar).

### 2. Configurar a chave da API (`.env`)

```powershell
Copy-Item .env.example .env
```

Edite `.env` (ignorado pelo Git; nunca coloque chaves em `config.json`) e preencha:

```env
GEMINI_API_KEY=sua-chave-gemini-aqui
```

### 3. Configurar `config.json`

```powershell
Copy-Item config.example.json config.json
```

Principais opções em `config.json`:
- `language`: `"pt-BR"` (ou `"en"`).
- `paper_title` / `paper_tagline`: título e subtítulo do jornal (padrão `"O Jornal da Manhã"` / `"As Leituras Que Valem o Seu Tempo"`).
- `rss_feeds`: 16 feeds verificados divididos em 4 pilares (*Tech & AI*, *Brasil & Mundo*, *História & Ensaios* e *Descobertas* internacionais como Ruan Yifeng, Atlas Obscura e Open Culture).
- `max_age_days` / `max_editions`: janela de frescor dos artigos e quantas edições diárias manter no Calibre (padrão `7`).
- `curation_enabled`, `curate_target_count` (`10`), `curate_max_per_feed` (`2`), `curation_pillars`, `curation_avoid`: regras de curadoria.
- `gemini_model`: `"gemini-3.5-flash-lite"` (com `gemini_fallback_models`: `["gemini-4-hydrogen"]`).
- `translate_articles` (`true`) e `translator_backend` (`"google"` para 0 tokens de LLM, ou `"gemini"`).
- `cover_grayscale`: `true` para e-ink preto e branco (padrão), `false` para telas coloridas.
- `calibre_library`: pasta local da biblioteca do Calibre (ex.: `"C:/Users/SeuUsuario/Biblioteca do calibre"`) **ou** URL do Servidor de Conteúdo (`"http://localhost:8080/#library"`).
  - *Nota sobre trava do Calibre no Windows*: ao usar uma pasta local, mantenha o aplicativo desktop do Calibre fechado durante a execução (o Calibre-Web lendo a mesma pasta funciona normalmente). Se quiser manter o Calibre aberto, aponte `calibre_library` para a URL do Servidor de Conteúdo e defina `CALIBRE_USERNAME` / `CALIBRE_PASSWORD` no `.env` se houver autenticação.
- `calibre_web_app_db` e `calibre_web_shelf` *(opcionais)*: caminho para o `app.db` do Calibre-Web e o nome exato de uma estante criada no Calibre-Web para vincular as edições automaticamente.
- `curate_command` *(opcional)*: comando personalizado para substituir o curador padrão `paper-curate.py` (veja `curate.example.ps1`).

Ordem de busca da configuração: variável `MORNING_PAPER_CONFIG` → `./config.json` → `config.json` na raiz do repositório.

### 4. Fontes tipográficas (opcional)

Coloque `UnifrakturMaguntia-Book.ttf`, `PT_Serif-Web-Bold.ttf` e `PT_Serif-Web-Regular.ttf` em `<data_dir>\fonts\` para renderizar o cabeçalho gótico clássico na capa e na primeira página HTML (`@font-face`). Sem elas, o pipeline usa fallback limpo para Georgia/serif.

### 5. Conectar o KOReader ao OPDS

No KOReader:
1. Abra o menu superior → **Pesquisar** (lupa) → **Catálogo OPDS**.
2. Toque em **+** para adicionar o servidor:
   - **Nome do catálogo**: `Calibre-Web`
   - **URL**: `http://<ip-do-seu-pc>:8083/opds` (Calibre-Web) ou `:8080/opds` (Calibre Content Server)
   - Informe usuário e senha se o acesso exigir login.
3. Abra o catálogo → **Novos livros**, **Estantes** ou **Tags → Jornal da Manhã** → toque na edição de hoje (`O Jornal da Manhã — AAAA-MM-DD`) para baixar.

## Uso diário

### Executar manualmente

Pipeline completo (RSS → curadoria Gemini → tradução + EPUB → Calibre/OPDS):
```powershell
.\scripts\run-morning-paper.ps1
```

Reconstruir a edição de hoje sem buscar novos feeds (útil após adicionar links manuais):
```powershell
.\scripts\run-morning-paper.ps1 -SkipFeeds
```

Ver os motivos de escolha da curadoria em:
`~\morning-paper-data\curation_report.json`

### Adicionar links manuais

```powershell
.\.venv\Scripts\python.exe scripts\paper-queue.py https://exemplo.com/artigo
.\.venv\Scripts\python.exe scripts\paper-queue.py --pin https://exemplo.com/ensaio-antigo
echo "koreader: https://exemplo.com/artigo" | .\.venv\Scripts\python.exe scripts\paper-queue.py --store
```

### Build offline de teste (sem rede e sem Calibre)

```powershell
.\.venv\Scripts\python.exe scripts\paper-build.py --dry-build .\dry-test
```

### Agendar execução diária no Windows

Registra uma tarefa diária no Agendador de Tarefas do Windows (padrão às 06:00, executa ao acordar se o PC estiver suspenso):
```powershell
.\scripts\install-task.ps1 -Time "06:00"
```

*(Caso o Windows retorne "Acesso negado", o script tenta automaticamente o `schtasks.exe` para o usuário atual; se ainda assim houver restrição, execute o PowerShell como Administrador.)*

Para remover o agendamento:
```powershell
.\scripts\install-task.ps1 -Uninstall
```

## Arquivos do projeto

- `scripts/paper_config.py`: carregador de configuração, `.env`, strings PT-BR/EN e utilitários Windows.
- `scripts/paper-feeds.py`: coletor RSS/Atom, filtros de idade/duplicatas e geração de `candidates.json`.
- `scripts/paper-curate.py`: curador editorial via Gemini (`google-genai`) com validação de IDs e fallback.
- `scripts/paper_translate.py`: detector PT-BR e tradutor em cache (Google Translate `gtx` sem tokens por padrão, ou Gemini).
- `scripts/paper-queue.py`: CLI de entrada manual para `queue.txt` e `pinned.txt`.
- `scripts/paper-build.py`: extrator `trafilatura`, capa Pillow, EPUB HTML/CSS para KOReader, publicação/limpeza via `calibredb.exe` e estante opcional do Calibre-Web.
- `scripts/run-morning-paper.ps1`: executor diário com log UTF-8 em `<data_dir>\pipeline.log`.
- `scripts/install-task.ps1`: instalador/desinstalador da tarefa agendada no Windows.
- `curate.example.ps1`: modelo de contrato para curadoria personalizada.
- `tests/test_smoke.py`, `fixtures/`: suíte de testes offline com `pytest`.

## Testes

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

## Licença

MIT
