# Backend

FastAPI application with business logic, database models, and REST API routes.

## Structure

```
backend/
├── app/
│   ├── main.py              # FastAPI entry point
│   ├── api/routes/          # REST API endpoints
│   ├── core/              # Config, logging, security
│   ├── models/            # SQLAlchemy ORM models
│   ├── schemas/           # Pydantic request/response contracts
│   ├── services/          # Business logic layer
│   └── db/                # Database session & migrations
└── tests/                 # pytest suite
```

## API Routes

| Category | Routes |
|----------|--------|
| Auth | `/auth/register`, `/auth/login` |
| Health | `/health`, `/health/live`, `/health/ready`, `/metrics` |
| Market | `/market/prices`, `/market/ingest`, `/market/ingest/batch` |
| Features | `/features/generate`, `/features/generate-batch`, `/features/generate-multi` |
| Data Quality | `/data-quality/*` (trust scores, reports, alerts, modes) |
| Strategies | `/strategies/*` (CRUD, backtests, benchmarks) |
| Signals | `/signals/*` (heatmap, evaluation) |
| ML | `/ml/train`, `/ml/models`, `/ml/predict/{symbol}` |
| LSTM | `/lstm/train`, `/lstm/predict` |
| Portfolio | `/portfolio/account`, `/portfolio/optimize` |
| Explainability | `/explain/*` (SHAP feature importance, predictions) |
| MLOps | `/mlops/*` (champion selection, retraining, evolution) |
| Analytics | `/analytics/*` (market overview, signals, portfolio) |
| Alerts | `/alerts/evaluate`, `/alerts/*` |
| Paper Trading | `/paper-trading/*` (accounts, orders, trade history) |
| Streaming | `/stream/*` (live signal streaming) |
| External | `/external/*`, `/macro/*`, `/news/*`, `/sentiment/*` (external data providers) |

## Services

- **csv_ingestion.py** - Ingest scraped ShareSansar/Merolagani CSVs into the prices table
- **data_quality.py** - Trust scoring and quality validation
- **feature.py** - Technical indicator calculations
- **strategy.py** - Strategy registry and backtesting
- **signal_fusion.py** - Signal combination with confidence scoring
- **risk_manager.py** - Position sizing and risk controls
- **portfolio_optimization.py** - Allocation algorithms
- **model_governance.py** - Model approval workflow
- **mlops.py** - Model selection and retraining orchestration

## Development

```bash
# Run API
uvicorn backend.app.main:app --host 127.0.0.1 --port 8000 --app-dir .

# Run tests
python -m pytest backend/tests/ -v

# Lint
python -m ruff check backend/

# Type check
mypy backend/ --ignore-missing-imports --explicit-package-bases
```


## Production feature-preparation pipeline

The deployed Neon schema is reconciled through Alembic revision `0020_data_trust_symbol`. The migration adds the ORM-required `data_trust.symbol`, `features.confidence`, and `features.features_meta` fields. Trust date lookups bind native Python `date` values for PostgreSQL compatibility.

Historical feature preparation is run through the OIDC-protected `POST /research/automation/features` endpoint in bounded five-symbol batches. The first batch warms latest-session trust for eligible active ordinary shares. If the platform remains in `SAFE_MODE`, the endpoint stops with a recorded diagnostic and does not write placeholder features or continue to backtesting.


## PostgreSQL feature-history date filters

Historical price and feature range filters are normalized from ISO strings to native Python `date` values before SQL predicates are built. This is required for PostgreSQL DATE comparisons and is covered by the feature-service regression tests. Trust warm-up and the historical feature preparation endpoint continue to enforce the configured data-quality gate.
