# Football_Pred

Paper-only football research system for **HAD** (Home / Draw / Away) across **EPL, LALIGA, BUNDESLIGA, SERIEA, LIGUE1, and UCL**, using free football data sources and HKJC odds.

> **No real money. No automatic HKJC login or bet placement.**
> Treat all predictions, reports, and ledger outputs as research, not betting advice.

## What It Does

The system:

1. Collects free football fixtures, stats, lineups, news, weather, and HKJC HAD/HDC/HIL odds.
2. Links canonical competition fixtures to HKJC and FotMob match IDs with temporal leakage guards.
3. Runs two isolated deterministic quantitative paths at `T-30m`:
   - **V1 (`dc-elo-v4` / `g3`)**: Market-anchored Dixon-Coles + Elo hybrid model blended with HKJC power-devigged implied probabilities.
   - **V2 Challenger (`dc-elo-v4-pure` / `g3`)**: Pure statistical Dixon-Coles + Elo + rest + xG blend without market anchoring, tracked in an isolated `challenger` ledger lane.
4. Runs an isolated **LLM Research Lab (`llm-assistant-v3` / `llm-assistant-g2`)** on a separate `football-llm` queue and `llm` ledger lane:
   - Seven specialized analyst roles inspect frozen match evidence.
   - `main_agent` synthesizes role findings against `dc-elo-v4` and market priors, producing calibrated H/D/A probabilities and a Traditional Chinese report.
5. Applies deterministic EV, odds, probability, and fractional-Kelly risk gates (`g3` / `llm-assistant-g2`).
6. Records paper bets in a double-entry-style ledger, settles against HKJC 90-minute results every 15 minutes, and logs every `no_bet` / `skipped` decision for audit.
7. Tracks Brier score, log-loss, CLV, ROI, max drawdown, and calibration bins in read-only Next.js dashboards (`/` and `/llm`).

HAD paper betting scope is controlled by `FP_PAPER_COMPETITIONS` (default: all six competitions).

## Architecture

```text
football-data.org ─┐
Understat ─────────┤
FotMob / PL / FPL ─┤
HKJC GraphQL ──────┤
RSS / Open-Meteo ──┘
                    │
                    ▼
             packages/adapters
                    │
                    ▼
             packages/ingest
       normalize · link · quality · raw store
                    │
        ┌───────────┼───────────┐
        ▼           ▼           ▼
packages/models  packages/llm  packages/decision
dc-elo-v4 / v4p  research-v3   g3 / Kelly / gates
        │           │           │
        └───────────┴───────────┘
                    ▼
             packages/ledger
     V1 · V2 (challenger) · LLM (isolated lanes)
                    │
                    ▼
             packages/feedback
        Brier · CLV · calibration · versions
                    │
                    ▼
             apps/api + web
       read-only Touchline/Lab & LLM/LAB UI
```

### Runtimes

| Service / Path | Purpose |
|---|---|
| `apps/api` | FastAPI health, readiness, `/dashboard/*`, and `/llm/*` read-only endpoints |
| `apps/worker` (`worker`) | RQ queue `football`: daily ingest, match-day triggers, linking, deterministic decisions, settlement, reconciliation, calibration |
| `apps/worker` (`worker-llm`) | RQ queue `football-llm`: isolated LLM role-analyst & `main_agent` research runs |
| `apps/scheduler` | APScheduler (`Asia/Hong_Kong`): daily ingest, 60s trigger/LLM scans, 5m reconciliation, 15m result refresh & settlement scan, 6h HKJC link, weekly calibration |
| `web` | Next.js 16.5 dashboard (`/` Touchline/Lab & `/llm` LLM/LAB); server-side API fetches via `API_BASE_URL` |
| `postgres` | Canonical fixtures, odds, evidence, predictions, multi-lane ledger, calibration, LLM runs |
| `redis` | RQ job queues (`football`, `football-llm`) |
| `cloudflared` | Optional Cloudflare Tunnel (`COMPOSE_PROFILES=tunnel`) for `fp.funnywai.tech` |

## Prediction & Decision Workflow

### 1. Daily Ingest & Fixture Linking

- `run_daily_ingest` (06:00 HKT): fetches fixtures for configured competitions from football-data.org, bootstraps teams, upserts canonical matches, links HKJC fixtures, and stores raw payload audits.
- `hkjc-link` (every 6 hours) & `fotmob-link` (06:20 HKT): continuously link upcoming HKJC and FotMob match IDs (including UCL fixtures).
- `recent-result-refresh` (every 15 minutes): refreshes match `FT` status and scores while preserving already-settled results.

### 2. Match-Day Triggers

| Trigger | Action |
|---|---|
| `T-24h` | Initial HAD/HDC/HIL odds, news, and weather |
| `T-3h` | Refresh odds, secondary markets, and availability |
| `T-75m` | Lineup check |
| `T-30m` | Refresh odds/lineups (degrading gracefully if FotMob lineups fail), then run official V1 + V2 deterministic decisions (`decision`) and LLM `research-v3` pipeline |
| `T-5m` | Closing odds snapshot for CLV calculation |

### 3. Modeling

#### Deterministic Lanes (`packages/models/dixon_coles.py`)

- **V1 (`dc-elo-v4`)**: Time-decayed Dixon-Coles (with low-score correlation `rho = -0.06`), league-reverted Elo ratings, rest-day adjustment, xG integration when available, and market blending with HKJC power-devigged HAD + secondary HDC/HIL priors.
- **V2 Challenger (`dc-elo-v4-pure`)**: Pure statistical rating/score-grid output from the same Dixon-Coles + Elo + rest + xG fit without HKJC market blending, tracked in the isolated `challenger` lane.

#### Isolated LLM Lab (`packages/llm/`, `prompts/llm/research_v3/`)

- Runs against a frozen `EVIDENCE_PACKET` (`as_of <= decision_at`) with 7 independent analysts (`market_agent`, `form_agent`, `tactical_agent`, `availability_agent`, `base_rate_agent`, `environment_agent`, `news_agent`), where non-market analysts never see market odds.
- `main_agent` (`llm-assistant-v3`) anchors on `dc-elo-v4` and `market.power_devig_implied`, applies cited adjustments only, outputs H/D/A probabilities and a structured Chinese research report, and passes through `packages/llm/risk.py` (`llm-assistant-g2`).

### 4. Decision Policy (`g3` / `llm-assistant-g2`)

For each HAD outcome (`H`, `D`, `A`):

```text
EV = probability × odds − 1
```

Both deterministic `g3` (`packages/decision/service.py`) and LLM `llm-assistant-g2` (`packages/llm/risk.py`) enforce strict risk gates:

- credible edge range: `3% ≤ EV ≤ 25%` (`MIN_EDGE = 0.03`, `MAX_CREDIBLE_EDGE = 0.25`);
- odds ceiling: `odds ≤ 4.00`;
- minimum win probability: `probability ≥ 0.28`;
- minimum team effective history (`g3`): `min_effective_matches ≥ 5.0` (with stake scaling below `8.0` matches or when lineups are unconfirmed);
- selection ranks credible candidates by expected Kelly growth (`g3`), sizes by `available_bankroll × kelly × 0.25`, caps at **2% of bankroll**, and requires stake `≥ HK$1.00`.

Every attempt writes a `DecisionLog` row (`bet`, `no_bet`, `prediction_only`, or `skipped`) with the exact skip reason.

### 5. Ledger, Settlement & Feedback

- `PaperBet` records decision-time odds, stake, selection, snapshot ID, and `experiment_id` (`g1`/main, `challenger`, or `llm`).
- `run_settlement_scan` runs every **15 minutes** (and syncs canonical match scores), settling `pending` bets ≥ 2 hours after kickoff against HKJC 90-minute results with exact VOID/PUSH accounting, Brier score, and CLV.
- `packages/feedback` versions `model_versions`, `strategy_versions`, `weight_snapshots`, and `calibration_metrics` weekly without auto-modifying production strategy weights.

## API & Dashboard

Read-only FastAPI endpoints (proxied server-side by Next.js via `API_BASE_URL`):

```text
GET /healthz
GET /readyz

GET /dashboard/overview
GET /dashboard/predictions?limit=...
GET /dashboard/predictions/days?day=...
GET /dashboard/bets?limit=...
GET /dashboard/challenger
GET /dashboard/challenger/bets?limit=...
GET /dashboard/equity
GET /dashboard/challenger/equity
GET /dashboard/calibration
GET /dashboard/technical

GET /llm/status
GET /llm/research-runs
GET /llm/research-runs/{run_id}
GET /llm/predictions
GET /llm/bets
GET /llm/equity
```

Frontend routes (`web/`):

- `/` — **Touchline/Lab**: V1 (`dc-elo-v4`) & V2 (`dc-elo-v4-pure`) KPIs, HKT day-navigable & searchable match schedule, 10-column predictions feed (`v4 Prob`, `v4-pure Prob`, `Odds`, `EV`, `Decision`), equity curve, filterable bet ledger + TSV export, calibration, and data health.
- `/llm` — **LLM/LAB**: Isolated `llm-assistant-v3` KPIs, HKT day-navigable & searchable analyst reports (`7/7` role findings + `main_agent` reasoning modal), and LLM paper bet ledger.

## Repository Layout

```text
apps/
  api/          FastAPI app, /dashboard/*, and /llm/* endpoints
  worker/       RQ jobs (football and football-llm queues)
  scheduler/    APScheduler cron & interval triggers (Asia/Hong_Kong)
packages/
  adapters/     External data adapters (HKJC, football-data.org, FotMob, Understat, FPL, PL, RSS, Open-Meteo)
  backtest/     Historical walk-forward experiments
  db/           SQLAlchemy models and sessions
  decision/     T-30m decision, g1/g2/g3 gates, coverage, reconciliation
  domain/       Enums, errors, market parsing
  evaluation/   Evaluation reports
  feedback/     Calibration and model/strategy versioning
  ingest/       Normalization, team aliases, linking, quality, triggers
  ledger/       Multi-lane paper bankroll, bets, settlement, metrics
  llm/          Isolated LLM analyst pipeline, prompts loader, risk gate
  models/       Poisson and Dixon-Coles/Elo models & persistence
  payoff/       HAD/HDC/HIL return distributions and Kelly
  shared/       Config, time, logging
prompts/llm/    Prompt templates (including research_v3 specialist & main_agent prompts)
alembic/        PostgreSQL schema migrations
scripts/        Operational and research CLI scripts
tests/          Pytest test suite
web/            Next.js 16.5 (React 19, TypeScript, Tailwind CSS v4) dashboard + Vitest suite
```

## Local Development

### Backend (Python 3.12 + `uv`)

```bash
cp .env.example .env
# Fill POSTGRES_PASSWORD, FP_DATABASE_URL, FP_FOOTBALL_DATA_ORG_API_KEY, and optional FP_LLM_* keys.
chmod 600 .env

uv sync
uv run alembic upgrade head
uv run uvicorn apps.api.main:app --reload
```

The API runs at `http://127.0.0.1:8000`.

### Frontend (`web/`)

```bash
cd web
npm ci
API_BASE_URL=http://127.0.0.1:8000 npm run dev
```

The dashboard runs at `http://127.0.0.1:3000`.

## Docker Compose

```bash
cp .env.example .env
# Fill secrets.
docker compose --env-file .env build
docker compose --env-file .env up -d postgres redis
docker compose --env-file .env run --rm api uv run alembic upgrade head
docker compose --env-file .env run --rm api uv run python -c "from apps.worker.jobs import run_daily_ingest; print(run_daily_ingest())"
docker compose --env-file .env up -d
```

Services: `postgres`, `redis`, `api`, `worker`, `worker-llm`, `scheduler`, `web`, and `cloudflared` (`COMPOSE_PROFILES=tunnel` with `TUNNEL_TOKEN`).

## Environment

| Variable | Purpose |
|---|---|
| `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_DB` | Postgres container |
| `FP_DATABASE_URL` | SQLAlchemy DSN; compose host must be `postgres` |
| `FP_REDIS_URL` | Redis DSN |
| `FP_FOOTBALL_DATA_ORG_API_KEY` | Free football-data.org key |
| `FP_INITIAL_BANKROLL` | Initial bankroll per lane (default `10000.00`) |
| `FP_PAPER_COMPETITIONS` | Comma-separated paper-betting competitions (default all six) |
| `FP_FEE_RATE` | Ledger fee rate (default `0`) |
| `FP_HTTP_TIMEOUT_SECONDS` | Adapter timeout (default `20`) |
| `FP_HKJC_GRAPHQL_URL` | HKJC endpoint |
| `FP_HKJC_QUERIES_DIR` | Captured official GraphQL queries |
| `FP_HKJC_QUERY_VERSION` | Query-capture version |
| `FP_HKJC_SECONDARY_MARKETS` | Enable HDC/HIL secondary market capture (default `true`) |
| `FP_NEWS_FEED_URLS` | Comma-separated RSS feeds for match news context |
| `FP_LLM_ENABLED` / `FP_LLM_PROVIDER` / `FP_LLM_MODEL` / `FP_LLM_BASE_URL` / `FP_LLM_API_KEY` | Primary OpenAI-compatible provider config for isolated LLM Lab |
| `FP_LLM_FALLBACK_*` | Optional automatic fallback provider (`FP_LLM_FALLBACK_BASE_URL`, `FP_LLM_FALLBACK_API_KEY`, `FP_LLM_FALLBACK_MODEL`) |
| `FP_LLM_COMPETITIONS` | Competitions eligible for LLM Lab runs |
| `TUNNEL_TOKEN` / `COMPOSE_PROFILES` | Cloudflare Tunnel configuration (`tunnel`) |

Never commit `.env` or real credentials.

## Lane & Experiment Isolation

Paper betting is versioned by `LedgerExperiment`:

- Deterministic **V1** (`dc-elo-v4-g3`), **V2 Challenger** (`dc-elo-v4-pure-g3` with `lane="challenger"`), and **LLM Lab** (`llm-assistant-v3` with `lane="llm"`) each maintain their own `BankrollAccount`, `PaperBet` ledger, settlements, and ROI.
- New model or strategy experiments can be created via `scripts/new_ledger_experiment.py` without overwriting historical ledgers.

## Testing

Backend:

```bash
uv run pytest
uv run ruff check .
```

Frontend:

```bash
cd web
npm test
npm run typecheck
npm run lint
npm run build
```

## Safety and Scope

- Paper-only ledger; no real wagers or automated HKJC login.
- No paid data dependency required for core operation.
- LLM lane is strictly isolated (`lane="llm"`) and never writes to deterministic bankrolls or strategies.
- `packages/feedback` tracks metrics and calibration only; it never auto-modifies strategy weights.
- Model or weight promotion requires out-of-sample time-block evidence and a new versioned experiment.

## Git

The active deployment branch is `main`. Previous work is preserved on `archive/agent-v1`.
