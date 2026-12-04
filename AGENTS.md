# AGENTS.md — Football_Pred

Paper-only football research system for **HAD** (Home / Draw / Away) markets across `EPL`, `LALIGA`, `BUNDESLIGA`, `SERIEA`, `LIGUE1`, and `UCL` (configured via `FP_PAPER_COMPETITIONS`).

> **Scope & Safety**: No real money, no automated HKJC login or bet placement. Treat all predictions and ledger outputs as research.

---

## Hosting & Deployment

- **Environment**: Self-hosted on Linux using Docker Compose (`docker-compose.yml`).
- **Host SSH**: `ssh funnywai@192.168.68.52`
- **Public URL**: `fp.funnywai.tech` (via optional `cloudflared` service with `COMPOSE_PROFILES=tunnel` and `TUNNEL_TOKEN`).
- **Compose Services**: `postgres`, `redis`, `api` (`127.0.0.1:8000`), `worker` (RQ queue `football`), `scheduler` (APScheduler, `Asia/Hong_Kong`), `web` (Next.js SSR), and `cloudflared` (profile `tunnel`).

Common deployment commands on the Linux host:

```bash
docker compose --env-file .env build
docker compose --env-file .env run --rm api uv run alembic upgrade head
docker compose --env-file .env up -d
```

---

## Repository Layout

- `apps/api/` — FastAPI app (`/healthz`, `/readyz`, `/dashboard/*`, `/llm/*`).
- `apps/worker/` — RQ worker jobs (ingest, triggers, linking, settlement, reconciliation, calibration, LLM jobs).
- `apps/scheduler/` — APScheduler cron/interval triggers (`Asia/Hong_Kong`).
- `packages/adapters/` — External data adapters (HKJC GraphQL, football-data.org, FotMob, Understat, FPL, PL Pulselive, RSS, Open-Meteo, football-data.co.uk).
- `packages/ingest/` — Normalization, team aliases, match linking, temporal guards, quality gates, raw payload store.
- `packages/models/` — Deterministic models (`poisson-v1`, `poisson-v2-shrunk`).
- `packages/decision/`, `packages/payoff/`, `packages/ledger/` — `T-30m` decision policy, EV/Kelly sizing, double-entry paper ledger, HKJC-style settlement.
- `packages/backtest/`, `packages/evaluation/`, `packages/feedback/` — Walk-forward backtesting, evaluation reports, calibration & version tracking.
- `packages/llm/`, `prompts/llm/` — Isolated LLM Lab (`assistant` and `ensemble` modes) with separate `llm` experiment lane and bankroll.
- `alembic/` — PostgreSQL schema migrations.
- `web/` — Next.js 16 (React 19, TypeScript, Tailwind CSS v4) read-only dashboard (`/` Touchline/Lab, `/llm` LLM/LAB).
- `tests/`, `web/tests/` — Python (`pytest`) and frontend (`vitest`) test suites.
- `scripts/` — Operational and research CLI utilities.

---

## Development & Verification Commands

### Backend (Python 3.12 + `uv`)

```bash
uv run pytest
uv run ruff check .
uv run alembic upgrade head
```

### Frontend (`web/`)

```bash
cd web
npm test
npm run typecheck
npm run lint
npm run build
```

---

## Project-Specific Invariants

1. **Lane Isolation**: Keep the `llm` lane (`LedgerExperiment.lane = "llm"`) strictly isolated from deterministic `g1` and challenger bankrolls/decisions.
2. **Temporal Integrity**: Never leak future data into predictions or backtests (`Match.kickoff_at < as_of_utc`, `first_seen_at <= decision_at`).
3. **No Auto-Mutation**: `packages/feedback` tracks metrics and calibration only; never auto-modify production strategy weights.
4. **Secrets**: Never commit `.env`, `TUNNEL_TOKEN`, or API keys.
