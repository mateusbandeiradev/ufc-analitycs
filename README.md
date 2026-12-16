# MMA Analytics Platform

Plataforma de coleta, armazenamento e análise de dados do UFC: **30 anos de histórico**
num Postgres modelado para série temporal, ingestão incremental idempotente, uma API REST
em FastAPI, uma SPA em React para explorar lutadores, eventos e confrontos, e um modelo
preditivo avaliado em **walk-forward** (prevê o card, ingere o resultado, mede, re-treina).

> Projeto pessoal de um fã de MMA, escrito também como peça de portfólio. O README conta
> **o que foi construído e por quê**. As decisões que custaram caro estão registradas em
> [ADRs](docs/system-design/adr/).

---

## Sumário

- [Visão geral](#visão-geral)
- [Arquitetura](#arquitetura)
- [Modelo de dados](#modelo-de-dados)
- [Fontes de dados e ingestão](#fontes-de-dados-e-ingestão)
- [API](#api)
- [SPA](#spa)
- [Modelo preditivo](#modelo-preditivo)
- [Qualidade e testes](#qualidade-e-testes)
- [Como rodar](#como-rodar)
- [Decisões de arquitetura (ADRs)](#decisões-de-arquitetura-adrs)
- [Roadmap](#roadmap)

---

## Visão geral

| | |
|---|---|
| **Histórico** | UFC desde 1994 (UFC 1). No banco de desenvolvimento: ~2,8 mil lutadores, ~800 eventos, ~9 mil lutas |
| **Granularidade** | Box-score **por lutador, por luta** e **por round**, nunca média de carreira |
| **Ingestão** | Seed único (Kaggle) + sincronização incremental pós-evento, idempotente por chave natural |
| **API** | FastAPI, `/api/v1`, contrato OpenAPI consumido pela SPA com tipos gerados |
| **SPA** | React 19 + TypeScript (Vite, React Router v7, TanStack Query, Tailwind) |
| **Preditivo** | scikit-learn (`HistGradientBoostingClassifier`), features *as-of* sem vazamento, avaliação walk-forward |

### Princípios que guiam o projeto

1. **Estatística é guardada por luta, nunca pré-agregada.** Médias são calculadas sob
   demanda. A série temporal é o que permite medir evolução e declínio de um lutador, e é
   a matéria-prima do preditivo.
2. **Nada de vazamento temporal.** Uma feature para prever a luta de 2019 só pode enxergar
   o que existia antes dela. Por isso as médias de carreira que o dataset de origem oferece
   (todas calculadas num snapshot de 2025) estão **proibidas** como feature.
3. **Medir antes de gastar.** A API incremental tem cota de 500 requisições por mês.
   Toda execução contra ela exige confirmação explícita (`--confirmar-gasto-de-quota`), e o
   que custa zero (re-materializar cache, backfill de CSV) vem sempre antes.
4. **Falhar alto, nunca casar no escuro.** Ambiguidade de identidade (evento ou lutador)
   aborta ou pula com aviso. Ninguém resolve isso por adivinhação.
5. **Rastreabilidade.** Toda tabela tem a coluna `source`, que guarda a origem da *linha*.

---

## Arquitetura

```mermaid
flowchart LR
    subgraph Fontes
        K[Kaggle<br/>CSV histórico 1994–2025]
        O[API JSON oficial do UFC<br/>autoridade de desfecho e granular]
        C[Cito API<br/>reserva, com cota]
    end

    subgraph Ingestão["ingestion/ (scripts Python)"]
        S[seed<br/>carga única]
        I[sincronização incremental<br/>upsert idempotente]
        F[features<br/>materialização as-of]
    end

    DB[(PostgreSQL<br/>SQLAlchemy + Alembic)]

    subgraph Análise["analysis/"]
        T[treino + walk-forward<br/>scikit-learn]
    end

    API[FastAPI<br/>/api/v1]
    SPA[SPA React]

    K --> S --> DB
    O --> I
    C -. com gate de cota .-> I
    I --> DB
    DB --> F --> DB
    DB --> T --> API
    DB --> API --> SPA
```

O backend é **todo em Python**, uma escolha deliberada por coesão: o mesmo banco é lido pela
API (SQLAlchemy), pelos scripts de ingestão e pela camada de análise (Pandas). A SPA consome
a API por REST puro.

### Layout do repositório

```
apps/            Apps de domínio (fighters, events, bouts, predictions, features)
                 models → selectors (leitura) → services → api (routers finos)
mma_analytics/   App factory FastAPI, agregador /api/v1, sessão de banco, settings, SPA
ingestion/       Seed Kaggle, sincronização (fonte oficial e Cito), entity resolution,
                 backfills e a pipeline de features
analysis/        Dataset, treino, predição, métricas, walk-forward e ablações
alembic/         Migrations (o schema nunca é alterado à mão)
web/             SPA React + TypeScript
docs/            ADRs
tests/           Suíte de infraestrutura, ingestão e análise (testes de app vivem em apps/**/tests)
```

Cada app de domínio segue as mesmas camadas: **router fino, selector gordo**. O router valida
a entrada e traduz o resultado em schema Pydantic. Toda query vive no selector, que é leitura
pura e não tem efeito colateral.

---

## Modelo de dados

```mermaid
erDiagram
    events ||--o{ bouts : "tem"
    bouts ||--|{ bout_fighters : "2 cantos (red/blue)"
    fighters ||--o{ bout_fighters : "participa"
    bout_fighters ||--o{ bout_fighter_rounds : "por round"
    bouts ||--o| bout_features : "cache de features"
    bouts ||--o{ bout_predictions : "previsões"

    fighters {
        int id
        string name
        date dob
        float height
        float reach
        string stance
        string source
    }
    events {
        int id
        string name
        date date
        string location
        string source
    }
    bouts {
        int id
        int event_id
        string method
        int round
        string status
        string source
    }
    bout_fighters {
        int bout_id
        int fighter_id
        string corner
        int sig_strikes_landed
        int takedowns_landed
        int control_time_s
        string source
    }
    bout_fighter_rounds {
        int bout_fighter_id
        int round
        int sig_strikes_landed
        string source
    }
```

O diagrama mostra só as colunas principais. A decisão central é a
[ADR 0001](docs/system-design/adr/0001-schema-long-bout-fighters.md): os dois cantos de uma
luta viram **duas linhas** em `bout_fighters` (formato *long*), não colunas `red_*`/`blue_*`
(formato *wide*, como no CSV de origem). Com isso, "o histórico do lutador X" é um `WHERE
fighter_id = X` em vez de um `OR` espelhado nos dois lados. O round-a-round
(`bout_fighter_rounds`) leva a mesma lógica um nível abaixo.

Uma luta tem status `scheduled`, `completed` ou `cancelled`. Quando o adversário é trocado, a
luta antiga vira `cancelled` em vez de ser apagada ou reaproveitada. Assim as previsões feitas
para o confronto original continuam guardadas, mas não contaminam a medição de acerto.

---

## Fontes de dados e ingestão

| Fonte | Papel | Custo |
|---|---|---|
| **Kaggle** `neelagiriaditya/ufc-datasets-1994-2025` | Seed histórico com box-score por canto | Zero, carga única |
| **API JSON oficial do UFC** | Autoridade do desfecho, do canto e do granular round-a-round. Sincronização automática do catálogo | Zero |
| **Cito API** | Reserva para enriquecimento, catálogo com identificadores de evento | 500 req/mês, com gate humano |

**Não há web scraper**, por decisão explícita: HTML muda e parser quebra. Usar um snapshot
estático já publicado não é manter scraper.

### Problemas de dados que o projeto resolve

- **Entity resolution.** O mesmo lutador aparece como canto vermelho numa luta e azul em
  outra, às vezes com grafias diferentes entre fontes. A deduplicação usa nome normalizado,
  com a data de nascimento como desempate. Quando a ambiguidade persiste, a falha é alta.
- **Canto fabricado antes de 2010.** Até março de 2010, o canto vermelho vence 100% das lutas
  nas três fontes: o canto foi preenchido *a partir do resultado*. Usar esse dado como alvo
  ensinaria o modelo a ler um rótulo falso. A medição e o corte estão na
  [ADR 0006](docs/system-design/adr/0006-canto-fabricado-no-kaggle-antes-de-2010.md).
- **Identificador de evento.** O slug de Fight Night usa a data *local*, que pode diferir em
  um dia da data UTC. Por isso o identificador é resolvido contra o catálogo real, casando
  data e nome normalizado, e nunca derivado por regex
  ([ADR 0005](docs/system-design/adr/0005-payload-completo-e-matching-catalogo-driven.md)).
- **Idempotência.** Todo upsert é por chave natural (evento + par de lutadores). Rodar a
  mesma ingestão duas vezes não muda nenhuma contagem.

### Sincronização automática

A API agenda, no próprio *lifespan*, uma sincronização do catálogo oficial (15 s depois de
subir e, a partir daí, a cada 6 h, numa janela de 365 dias para trás). A SPA também dispara a
sincronização quando a última execução está antiga. O passo automático usa **só a fonte
oficial**. A Cito, que tem cota, continua atrás de uma ação explícita por evento.

---

## API

Base: `/api/v1`. Documentação interativa em `/docs` (Swagger) quando a API está rodando.

| Método | Rota | Descrição |
|---|---|---|
| `GET` | `/fighters` | Lista paginada com busca |
| `GET` | `/fighters/{id}` | Perfil do lutador |
| `GET` | `/fighters/{id}/bouts` | Histórico de lutas |
| `GET` | `/fighters/{id}/stats` | Estatísticas de carreira calculadas sob demanda a partir do granular |
| `GET` | `/events` | Lista paginada de eventos |
| `GET` | `/events/latest` | Evento mais recente |
| `GET` | `/events/{id}` | Detalhe do evento com o card |
| `POST` | `/events/{id}/sync` | Sincroniza o resultado de um evento sob demanda |
| `GET` | `/bouts/{id}` | Detalhe da luta com box-score e round-a-round |
| `GET` | `/head-to-head` | Confronto direto e adversários em comum |
| `GET` | `/predict/matchup` | Previsão para um confronto entre dois lutadores |
| `GET` | `/predict/event/{id}` | Previsão do card completo de um evento |
| `POST` | `/catalog/discover` | Sincroniza o catálogo oficial |
| `GET` | `/catalog/sync-status` | Estado da última sincronização |

O contrato OpenAPI fica versionado em [`web/openapi.json`](web/openapi.json). A SPA gera os
tipos TypeScript a partir dele (`npm run gen:api`), então uma divergência entre front e back
aparece como erro de compilação.

---

## SPA

React 19 + TypeScript, servida pela própria API em produção (`web/dist`).

- **Eventos.** Próximos e passados, card por seção, destaques, botão de sincronização com
  recibo do que foi feito e previsão do card.
- **Lutadores.** Busca, cartel, forma recente, perfil de striking, distribuição de finalizações
  e histórico de lutas.
- **Luta.** Box-score por canto e evolução round a round.
- **Confronto.** Comparação de atributos, lutas diretas, adversários em comum e a seção
  *"Prevê essa luta"*, com a influência de cada bloco de features na previsão.

Stack: Vite, React Router v7, TanStack Query, Tailwind v4, componentes no estilo shadcn/ui.
Os testes usam Vitest, React Testing Library e MSW para mockar a API.

---

## Modelo preditivo

**Alvo:** o canto vencedor (vermelho = 1), que é informação conhecida *antes* da luta.
**Treino:** só lutas a partir de 2010-03-21, primeira data com canto registrado de verdade.

As features são construídas *as-of*: para cada luta, só entra o que era conhecido até a
véspera. São 146 features em blocos (forma recente, trajetória com idade, layoff e
experiência, físico, confronto, contexto de divisão e dinâmica por round), materializadas
num cache (`bout_features`) com verificação de defasagem. O cache existe por causa de um
incidente real: ele ficou desatualizado em relação ao granular e o treino descartou 21
features em silêncio durante meses. Hoje há um `check` que falha alto.

### Resultado honesto

A avaliação é **walk-forward**: em cada evento, o modelo é re-treinado só com o passado,
prevê o card e é medido contra o resultado. Na última execução (6 eventos, 76 lutas, de
setembro a outubro de 2026):

| | Accuracy | Log-loss | ROC AUC |
|---|---|---|---|
| Modelo | **60,5%** | 0,804 | 0,550 |
| Baseline (sempre o canto vermelho) | 55,3% | 0,689 | 0,500 |

O modelo acerta mais que o baseline, mas a amostra é pequena e a **calibração ainda é pior**
(log-loss maior). Prever luta de MMA é difícil. O valor deste projeto está na pipeline que
mede isso de forma honesta e reprodutível, não num número de vitrine. Os experimentos de
ablação (quais blocos de features ajudam e quais não ajudam) ficam versionados em
`analysis/ablation.py`.

---

## Qualidade e testes

| Camada | Ferramentas | Gate |
|---|---|---|
| Python | ruff (lint + format), mypy `--strict` com plugin pydantic, bandit, pip-audit | `make ci` |
| Testes Python | pytest contra **Postgres real** (transação por teste + rollback), polyfactory | `make test` |
| Frontend | ESLint, Prettier, `tsc --noEmit` strict, Vitest com cobertura, build | `npm run ci` |

Os testes de ingestão verificam **idempotência** (rodar duas vezes não muda contagens) e
**deduplicação** de lutadores contra o banco real. Mocks de banco não entram. As fixtures
das APIs externas são respostas reais gravadas sem poda, para que o contrato testado seja o
contrato que existe.

---

## Como rodar

### Pré-requisitos

- Python 3.11+ e [uv](https://docs.astral.sh/uv/)
- Node.js 20+
- PostgreSQL acessível (o default do `.env.example` aponta para o host `postgres`)

### Backend

```bash
uv sync                               # dependências
cp .env.example .env                  # ajuste DB_* para o seu Postgres
uv run alembic upgrade head           # schema
uv run python -m ingestion.seed       # carga histórica (baixa o dataset via kagglehub)
uv run python -m ingestion.features build --stage materialize   # cache de features
uv run python -m analysis.train       # treina e persiste o modelo
```

> O token da Cito (`CITO_API_TOKEN`) é **opcional**. A sincronização automática usa só a fonte
> oficial, que é gratuita.

### API + SPA

```bash
make run          # builda a SPA e sobe a API em http://localhost:8000 (serve /api/v1 + SPA)
```

Ou, para desenvolver o front com hot reload (o Vite faz proxy de `/api` para `:8000`):

```bash
cd web && npm ci && npm run dev
```

### Qualidade

```bash
make ci                 # lint + typecheck + testes (cria o banco de teste se faltar)
cd web && npm run ci    # lint + format + typecheck + testes + build
```

### Avaliação walk-forward

```bash
uv run python -m analysis.walk_forward --window-start 2026-09-01
```

---

## Decisões de arquitetura (ADRs)

| # | Decisão |
|---|---|
| [0001](docs/system-design/adr/0001-schema-long-bout-fighters.md) | Cantos em formato long (`bout_fighters`), não wide |
| [0002](docs/system-design/adr/0002-fonte-seed-neelagiriaditya.md) | Troca do dataset-seed: o original só tinha médias de carreira |
| [0003](docs/system-design/adr/0003-relationships-orm-leitura-enrich-m3.md) | Relationships ORM de leitura, sem N+1 |
| [0004](docs/system-design/adr/0004-enriquecimento-granular-splits-e-rounds.md) | Splits de golpe e tabela round-a-round |
| [0005](docs/system-design/adr/0005-payload-completo-e-matching-catalogo-driven.md) | Identificador de evento resolvido pelo catálogo, nunca por regex |
| [0006](docs/system-design/adr/0006-canto-fabricado-no-kaggle-antes-de-2010.md) | Canto fabricado antes de 2010-03-21 fica fora do treino |
| [0007](docs/system-design/adr/0007-fonte-oficial-como-autoridade-do-granular.md) | Fonte oficial como autoridade do granular |
| [0008](docs/system-design/adr/0008-fonte-oficial-como-autoridade-do-desfecho.md) | Fonte oficial como autoridade do desfecho |

Uma ADR superada não é apagada: recebe nota de status e emenda, e o raciocínio original fica
preservado.

---

## Roadmap

- [x] **M0** Schema + seed histórico
- [x] **M1** Ingestão incremental + entity resolution
- [x] **M2** API REST
- [x] **M3** SPA de exploração
- [x] **M4** Feature engineering sobre o granular
- [x] **M5–M6** Enriquecimento granular (splits, round-a-round) e treino walk-forward
- [x] **M7–M8** Fonte oficial (canto, antropometria) e features de contexto e confronto
- [x] **M9** SPA refeita com explicabilidade da previsão
- [x] **M10** Sincronização de evento sob demanda e sincronização automática do catálogo
- [ ] Registro de acerto por luta e calibração do modelo
- [ ] Outras promoções: **DWCS** e depois **Road to UFC** (é filtro, não mudança de schema)
- [ ] Análise de vídeo (fase futura)

**Fora do escopo, por decisão:** autenticação/multi-usuário, odds em tempo real e web scraping.

---

*Os dados de lutas pertencem às respectivas fontes. O projeto não tem afiliação com o UFC.*
