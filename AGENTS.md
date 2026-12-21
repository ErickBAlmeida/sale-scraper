# AGENTS.md

Guia para agentes de código trabalhando neste repositório. Visão geral do produto,
pré-requisitos e lista de comandos do bot estão no [README.md](README.md).

## O que é

Bot de Telegram que lê ofertas de canais públicos e avisa cada usuário quando um post
casa com as palavras-chave dele. Um único processo Python 3.12 / asyncio roda:

- **Bot de notificação** — `python-telegram-bot` 21 (comandos, `/login`, envio de alertas).
- **Listeners** — `Telethon` (MTProto), **uma conexão por usuário**, usando a conta
  do próprio usuário (Bot API não lê canais de terceiros).

Persistência: SQLite via SQLAlchemy 2.0 em `data/sale_scraper.sqlite`. Sessões das
contas são criptografadas com Fernet (`SESSION_KEY`).

## Mapa do código

| Caminho | Papel |
|---|---|
| `main.py` | Sobe bot + `ClientManager` no mesmo loop; migração da sessão antiga do admin; logging |
| `config.py` | `Config` (dataclass frozen) a partir do `.env`; `_require` para obrigatórias |
| `bot/handlers.py` | Todos os comandos; `register_handlers`, `USER_COMMANDS` / `ADMIN_COMMANDS`, `setup_command_menu` |
| `bot/login.py` | `ConversationHandler` do `/login` e `/logout` |
| `bot/access.py` | Aprovação de acesso pelo admin, `/privacidade`, `/apagar_dados` |
| `bot/catalog.py` | `/canais_sugeridos`, lê `catalogo_canais.json` na inicialização |
| `listener/manager.py` | Liga/desliga um listener por conta, limites (`MAX_ACCOUNTS`, `JOINS_PER_HOUR`) |
| `listener/userbot.py` | Listener de uma conta: recebe posts, faz matching e dispara alertas |
| `core/` | Funções puras: `text` (normalização), `matching`, `price`, `excludes`, `dedup`, `validation`, `timeutils`, `crypto` |
| `db/models.py` | Modelos ORM: `User`, `Keyword`, `Source`, `Account`, `SentAlert` |
| `db/database.py` | Repositório `Database`: sessões curtas por operação, retorna DTOs (dataclasses) |
| `tests/` | pytest; `tests/fakes.py` tem `FakeBot` e `FakeTelethon` (sem rede) |
| `terraform/` | VM e2-micro + bucket de backup no GCP |
| `.github/workflows/deploy.yml` | CI (pytest) em PR/push para `main`; deploy via SSH na VM em push para `main` |

## Comandos

```bash
pip install -r requirements.txt pytest
pytest -q                 # roda tudo; precisa passar antes de qualquer commit
python main.py            # roda local (exige .env preenchido — veja .env.example)
docker compose -f docker/docker-compose.yml up -d --build
```

Os testes não usam rede nem `.env`: criam um `Database` em `tmp_path` e usam os fakes.
Não há `pytest-asyncio` — testes assíncronos usam `asyncio.run(...)`.
O `conftest.py` vazio na raiz só existe para colocar a raiz no `sys.path`.

## Convenções

- **Idioma**: código em inglês (nomes), mas docstrings, comentários, logs, mensagens ao
  usuário e commits em **português**.
- **Handlers** pegam dependências de `context.application.bot_data` (`db`, `config`,
  `manager`, `cipher`, `catalog`) pelos helpers do topo de `bot/handlers.py`. Não use globais.
- **Comando novo**: registre em `register_handlers` **e** inclua em `USER_COMMANDS` ou
  `ADMIN_COMMANDS` (menu do Telegram) e no texto do `/help`. Atualize o README.
- **Lógica pura vai em `core/`** (sem Telegram, sem banco) e ganha teste unitário próprio.
- **Banco**: acesse só pelo `Database`; ele devolve DTOs, nunca objetos ORM.
  Coluna/tabela nova em banco existente exige um método `_migrate_*` idempotente
  (checa `PRAGMA table_info` antes do `ALTER TABLE`) chamado em `Database.init()`.
  Não existe Alembic — produção depende dessas migrações.
- **Config nova**: campo em `Config`, leitura em `load_config()` com default sensato e
  entrada comentada no `.env.example`.
- Testes de comando seguem o padrão de `tests/test_login.py` (`Harness`, `_logged_in`).

## Segurança — não negociável

- Nunca logar telefone, código de login, senha 2FA ou string de sessão.
- Sessões só são gravadas criptografadas (`core/crypto.SessionCipher`).
- Nunca ler, imprimir ou commitar `.env`, `data/`, `*.session`, `*.sqlite`, `*.tfvars`/tfstate.
- O `/login` só aceita o número do próprio usuário que pediu; mensagens com código e
  senha são apagadas. Não enfraqueça essas verificações.
- Contas só entram em canais respeitando `JOINS_PER_HOUR` (risco de ban por spam).
- O deploy faz `git reset --hard` na VM; **nunca** adicione `git clean -x` (apagaria banco e sessões).

## Git e deploy

- Trabalho no branch `homolog`; PR `homolog → main`. Push em `main` = deploy em produção
  (VM no GCP via GitHub Actions), então nada vai direto para `main`.
- Commits no estilo Conventional Commits em português, verbo na 3ª pessoa:
  `feat: Permite palavras de exclusão nos alertas (-palavra)`,
  `fix: Mantém quebras de linha no /broadcast ...`. Prefixos usados: `feat`, `fix`, `chore`, `ci`.
- Não adicione `Co-Authored-By` de IA nos commits/PRs.
- Permito que faça commit, pushs e Pull Requests contanto que seja solicitado.