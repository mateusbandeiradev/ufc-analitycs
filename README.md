# MMA Analytics Platform

[![CI](https://github.com/mateusbandeiradev/ufc-analitycs/actions/workflows/ci.yml/badge.svg)](https://github.com/mateusbandeiradev/ufc-analitycs/actions/workflows/ci.yml)

A platform for collecting, storing and analyzing UFC data: **30 years of history** in a
Postgres database modeled as a time series, idempotent incremental ingestion, a FastAPI REST
API, a React SPA for exploring fighters, events and matchups, and a predictive model evaluated
**walk-forward** (predict the card, ingest the result, measure, retrain).

> A personal project by an MMA fan, also written as a portfolio piece. This README covers
> **what was built and why**. The costly decisions are recorded as
> [ADRs](docs/system-design/adr/).
>
> The codebase, ADRs and commit messages are written in **Brazilian Portuguese**.

---

## Contents

- [Overview](#overview)
- [Architecture](#architecture)
- [Data model](#data-model)
- [Data sources and ingestion](#data-sources-and-ingestion)
- [API](#api)
- [SPA](#spa)
- [Predictive model](#predictive-model)
- [Quality and tests](#quality-and-tests)
- [Getting started](#getting-started)
- [Architecture decisions (ADRs)](#architecture-decisions-adrs)
- [Roadmap](#roadmap)
- [License](#license)

---

## Overview

| | |
|---|---|
| **History** | UFC since 1994 (UFC 1). In the development database: ~2.8k fighters, ~800 events, ~9k bouts |
| **Granularity** | Box score **per fighter, per bout** and **per round**, never career averages |
| **Ingestion** | One-time seed (public historical dataset) + post-event incremental sync, idempotent on natural keys |
| **API** | FastAPI, `/api/v1`, OpenAPI contract consumed by the SPA through generated types |
| **SPA** | React 19 + TypeScript (Vite, React Router v7, TanStack Query, Tailwind) |
| **Predictive** | scikit-learn (`HistGradientBoostingClassifier`), leak-free *as-of* features, walk-forward evaluation |

### Guiding principles

1. **Stats are stored per bout, never pre-aggregated.** Averages are computed on demand. The
   time series is what makes it possible to measure a fighter's rise and decline, and it is
   the raw material for the predictive model.
2. **No temporal leakage.** A feature used to predict a 2019 bout may only see what existed
   before it. That is why the career averages shipped with the source dataset (all computed
   from a 2025 snapshot) are **banned** as features.
3. **Fail loudly, never match blindly.** Identity ambiguity (event or fighter) aborts or is
   skipped with a warning. Nothing is resolved by guesswork.
4. **Traceability.** Every table has a `source` column recording where the *row* came from.

---

## Architecture

```mermaid
flowchart LR
    subgraph Sources
        K[Public historical dataset<br/>CSV 1994–2025]
        O[Official UFC JSON API<br/>authority for outcomes and granular stats]
    end

    subgraph Ingestion["ingestion/ (Python scripts)"]
        S[seed<br/>one-time load]
        I[incremental sync<br/>idempotent upsert]
        F[features<br/>as-of materialization]
    end

    DB[(PostgreSQL<br/>SQLAlchemy + Alembic)]

    subgraph Analysis["analysis/"]
        T[training + walk-forward<br/>scikit-learn]
    end

    API[FastAPI<br/>/api/v1]
    SPA[React SPA]

    K --> S --> DB
    O --> I
    I --> DB
    DB --> F --> DB
    DB --> T --> API
    DB --> API --> SPA
```

The backend is **all Python**, a deliberate choice for cohesion: the same database is read by
the API (SQLAlchemy), the ingestion scripts and the analysis layer (Pandas). The SPA talks to
the API over plain REST.

### Repository layout

```
apps/            Domain apps (fighters, events, bouts, predictions, features)
                 models → selectors (reads) → services → api (thin routers)
mma_analytics/   FastAPI app factory, /api/v1 aggregator, DB session, settings, SPA serving
ingestion/       Historical seed, official-source sync, entity resolution,
                 backfills and the feature pipeline
analysis/        Dataset, training, prediction, metrics, walk-forward and ablations
alembic/         Migrations (the schema is never changed by hand)
web/             React + TypeScript SPA
docs/            ADRs
tests/           Infrastructure, ingestion and analysis suite (app tests live in apps/**/tests)
```

Every domain app follows the same layers: **thin router, fat selector**. The router validates
input and maps the result to a Pydantic schema. Every query lives in the selector, which is a
pure read with no side effects.

---

## Data model

```mermaid
erDiagram
    events ||--o{ bouts : "has"
    bouts ||--|{ bout_fighters : "2 corners (red/blue)"
    fighters ||--o{ bout_fighters : "fights in"
    bout_fighters ||--o{ bout_fighter_rounds : "per round"
    bouts ||--o| bout_features : "feature cache"
    bouts ||--o{ bout_predictions : "predictions"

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

The diagram shows only the main columns. The central decision is
[ADR 0001](docs/system-design/adr/0001-schema-long-bout-fighters.md): the two corners of a bout
become **two rows** in `bout_fighters` (*long* format) instead of `red_*`/`blue_*` columns
(*wide* format, as in the source CSV). A fighter's history is then a plain
`WHERE fighter_id = X` instead of an `OR` mirrored across both sides. The round-by-round table
(`bout_fighter_rounds`) applies the same idea one level down.

A bout is `scheduled`, `completed` or `cancelled`. When an opponent is replaced, the original
bout becomes `cancelled` instead of being deleted or reused. Predictions made for the original
matchup are kept, but they do not contaminate accuracy tracking.

---

## Data sources and ingestion

| Source | Role | Cost |
|---|---|---|
| **Public historical dataset** (static CSV snapshot) | Historical seed with per-corner box scores | Free, one-time load |
| **Official UFC JSON API** | Authority for outcomes, corners and round-by-round stats. Automatic catalog sync | Free |

**There is no web scraper**, by explicit decision: HTML changes and parsers break. Loading a
static snapshot that has already been published is not maintaining a scraper.

### Data problems the project solves

- **Entity resolution.** The same fighter shows up in the red corner in one bout and in the blue
  corner in another, sometimes spelled differently across sources. Deduplication uses the
  normalized name, with date of birth as the tie-breaker. If ambiguity remains, it fails loudly.
- **Fabricated corners before 2010.** Until March 2010 the red corner wins 100% of bouts in
  every source: the corner was filled in *from the result*. Using it as a target would teach the
  model to read a false label. The measurement and the cutoff are in
  [ADR 0006](docs/system-design/adr/0006-canto-fabricado-no-kaggle-antes-de-2010.md).
- **Idempotency.** Every upsert is keyed on a natural key (event + fighter pair). Running the
  same ingestion twice leaves every count unchanged.

### Automatic sync

The API schedules an official catalog sync in its own *lifespan* (15 s after startup, then
every 6 h, over a 365-day lookback window). The SPA also triggers a sync when the last run is
stale.

---

## API

Base path: `/api/v1`. Interactive docs at `/docs` (Swagger) while the API is running.

| Method | Route | Description |
|---|---|---|
| `GET` | `/fighters` | Paginated list with search |
| `GET` | `/fighters/{id}` | Fighter profile |
| `GET` | `/fighters/{id}/bouts` | Bout history |
| `GET` | `/fighters/{id}/stats` | Career stats computed on demand from granular data |
| `GET` | `/events` | Paginated event list |
| `GET` | `/events/latest` | Most recent event |
| `GET` | `/events/{id}` | Event detail with the fight card |
| `POST` | `/events/{id}/sync` | Sync an event's results on demand |
| `GET` | `/bouts/{id}` | Bout detail with box score and round-by-round stats |
| `GET` | `/head-to-head` | Direct matchups and common opponents |
| `GET` | `/predict/matchup` | Prediction for a matchup between two fighters |
| `GET` | `/predict/event/{id}` | Prediction for an event's full card |
| `POST` | `/catalog/discover` | Sync the official catalog |
| `GET` | `/catalog/sync-status` | Status of the last sync |

The OpenAPI contract is versioned in [`web/openapi.json`](web/openapi.json). The SPA generates
its TypeScript types from it (`npm run gen:api`), so any drift between frontend and backend
shows up as a compile error.

---

## SPA

React 19 + TypeScript, served by the API itself in production (`web/dist`).

- **Events.** Upcoming and past events, card by section, highlights, a sync button with a
  receipt of what was done, and the card prediction.
- **Fighters.** Search, record, recent form, striking profile, finish breakdown and bout history.
- **Bout.** Per-corner box score and round-by-round progression.
- **Matchup.** Attribute comparison, direct bouts, common opponents and a prediction section
  showing how much each feature block contributed.

Stack: Vite, React Router v7, TanStack Query, Tailwind v4, shadcn/ui-style components. Tests
use Vitest, React Testing Library and MSW to mock the API.

---

## Predictive model

**Target:** the winning corner (red = 1), which is known *before* the bout.
**Training data:** bouts from 2010-03-21 onward, the first date with a genuinely recorded corner.

Features are built *as-of*: each bout only sees what was known up to the day before. There are
146 features grouped in blocks (recent form, trajectory with age, layoff and experience,
physical attributes, matchup, division context and round dynamics), materialized into a cache
(`bout_features`) with a staleness check. That check exists because of a real incident: the
cache fell out of sync with the granular data and training silently dropped 21 features for
months. Today a `check` command fails loudly.

### Honest results

Evaluation is **walk-forward**: at each event the model is retrained on past data only,
predicts the card and is scored against the result. Latest run (6 events, 76 bouts,
September to October 2026):

| | Accuracy | Log loss | ROC AUC |
|---|---|---|---|
| Model | **60.5%** | 0.804 | 0.550 |
| Baseline (always pick red) | 55.3% | 0.689 | 0.500 |

The model beats the baseline on accuracy, but the sample is small and **calibration is still
worse** (higher log loss). Predicting MMA fights is hard. The value of this project is a
pipeline that measures that honestly and reproducibly, not a showcase number. The ablation
experiments (which feature blocks help and which do not) are versioned in
`analysis/ablation.py`.

---

## Quality and tests

| Layer | Tools | Gate |
|---|---|---|
| Python | ruff (lint + format), mypy `--strict` with the pydantic plugin, bandit, pip-audit | `make ci` |
| Python tests | pytest against a **real Postgres** (one transaction per test + rollback), polyfactory | `make test` |
| Frontend | ESLint, Prettier, strict `tsc --noEmit`, Vitest with coverage, build | `npm run ci` |

Both gates run on every pull request through [GitHub Actions](.github/workflows/ci.yml).

Ingestion tests check **idempotency** (running twice leaves counts unchanged) and fighter
**deduplication** against the real database, with no database mocks. External API fixtures are
real responses recorded unpruned, so the contract under test is the contract that exists.

---

## Getting started

### Prerequisites

- Python 3.11+ and [uv](https://docs.astral.sh/uv/)
- Node.js 20+
- A reachable PostgreSQL (the `.env.example` default points to host `postgres`)

### Backend

```bash
uv sync                               # dependencies
cp .env.example .env                  # set DB_* for your Postgres
uv run alembic upgrade head           # schema
uv run python -m ingestion.seed       # historical load (downloads the public dataset)
uv run python -m ingestion.features build --stage materialize   # feature cache
uv run python -m analysis.train       # train and persist the model
```

### API + SPA

```bash
make run          # builds the SPA and starts the API at http://localhost:8000 (/api/v1 + SPA)
```

Or, to work on the frontend with hot reload (Vite proxies `/api` to `:8000`):

```bash
cd web && npm ci && npm run dev
```

### Quality gates

```bash
make ci                 # lint + typecheck + tests (creates the test database if missing)
cd web && npm run ci    # lint + format + typecheck + tests + build
```

### Walk-forward evaluation

```bash
uv run python -m analysis.walk_forward --window-start 2026-09-01
```

---

## Architecture decisions (ADRs)

| # | Decision |
|---|---|
| [0001](docs/system-design/adr/0001-schema-long-bout-fighters.md) | Corners stored in long format (`bout_fighters`), not wide |
| [0002](docs/system-design/adr/0002-fonte-seed-neelagiriaditya.md) | Seed dataset replaced: the original only had career averages |
| [0003](docs/system-design/adr/0003-relationships-orm-leitura-enrich-m3.md) | Read-only ORM relationships, no N+1 |
| [0004](docs/system-design/adr/0004-enriquecimento-granular-splits-e-rounds.md) | Strike splits and a round-by-round table |
| [0005](docs/system-design/adr/0005-payload-completo-e-matching-catalogo-driven.md) | Event identifiers resolved from the catalog, never by regex |
| [0006](docs/system-design/adr/0006-canto-fabricado-no-kaggle-antes-de-2010.md) | Fabricated corners before 2010-03-21 excluded from training |
| [0007](docs/system-design/adr/0007-fonte-oficial-como-autoridade-do-granular.md) | Official source as the authority for granular stats |
| [0008](docs/system-design/adr/0008-fonte-oficial-como-autoridade-do-desfecho.md) | Official source as the authority for outcomes |

A superseded ADR is never deleted: it gets a status note and an amendment, and the original
reasoning is preserved.

---

## Roadmap

- [x] **M0** Schema + historical seed
- [x] **M1** Incremental ingestion + entity resolution
- [x] **M2** REST API
- [x] **M3** Exploration SPA
- [x] **M4** Feature engineering on granular data
- [x] **M5–M6** Granular enrichment (strike splits, round-by-round) and walk-forward training
- [x] **M7–M8** Official source (corners, anthropometrics) and context and matchup features
- [x] **M9** Rebuilt SPA with prediction explainability
- [x] **M10** On-demand event sync and automatic catalog sync
- [ ] Per-bout accuracy tracking and model calibration
- [ ] More promotions: **DWCS**, then **Road to UFC** (a filter, not a schema change)
- [ ] Video analysis (future phase)

**Out of scope, by decision:** authentication/multi-user, real-time odds and web scraping.

---

## License

The code is released under the [MIT](LICENSE) license. This is an independent project, not
affiliated with the UFC.
