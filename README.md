# Mini Clinical Data Platform (Problem 3)

A simple, reusable **Python + DuckDB + FastAPI** pipeline that turns raw synthetic clinical CSVs into an audited, cleaned, pseudonymized, and date-shifted research database served through a privacy-guarded count API.

## Research Question
> How many patients aged 18 or over when they started metformin, with type 2 diabetes, had at least one HbA1c above 5.7% after their first metformin date?

## Setup

```powershell
python -m pip install -r requirements.txt
```

No manual `.env` setup is required: on the first run, if `PIPELINE_SALT` is missing from the environment and `.env`, the pipeline generates a random 32-byte hex secret and writes it to `.env` (gitignored).

## Run the Pipeline (One Command)

```powershell
python run.py --data data/coherent-clinical-data-csv
```

To run the pipeline and immediately start the FastAPI count server (with the single-page dashboard at `/`):

```powershell
python run.py --data data/coherent-clinical-data-csv --serve --reset-query-history
```

Point `--data` at any other folder containing `patients.csv`, `conditions.csv`, `medications.csv`, and `observations.csv` with the same headers.

Optional research-query flags (defaults match Problem 3):

```powershell
python run.py --data data/coherent-clinical-data-csv --diagnosis-code 59621000 --drug-name lisinopril --lab-code 4548-4 --comparison gt --threshold 6.0 --min-age 30
```

## Outputs & Stores (all gitignored)
- `clinical_platform.duckdb`: pipeline store with `raw`, `clean`, `private`, and `audit` schemas.
- `research.duckdb`: standalone database containing **only** the four private tables (`patients`, `conditions`, `medications`, `observations`). The API opens **only** this file in read-only mode.
- `api_state.sqlite`: persistent query-history ledger for the differencing guard (survives API restarts).
- `logs/`: non-identifying `rejected_rows.csv`, `ingest_summary.json`, `cleaning_rules.csv`, `cleaning_summary.json`, `query_reconciliation.json`, and `privacy_audit.json`.
- `outputs/pipeline_summary.json`: concise non-identifying run summary.

## API Endpoints

Open `http://127.0.0.1:8000/` for the single-page dashboard or `http://127.0.0.1:8000/docs` while running `--serve`:
- `GET /` — static single-page UI (HTML/CSS/vanilla JS, no build step or CDN; makes no automatic count queries on load).
- `GET /health` — liveness check.
- `GET /api/catalog` — allowed filter codes/names with patient support `>= 10` (no counts or records).
- `GET /api/research-question` — canonical research question (accepts optional `diagnosis_code`, `drug_name`, `lab_code`, `comparison`, `threshold`, and `min_age`; guarded by the same under-10, known-total complement, and differencing checks as `/api/count`).
- `POST /api/count` — aggregate patient count using strictly typed, allowlisted filters (`extra="forbid"`). Returns HTTP `403` with a uniform refusal message if count `< 10`, if `total_patients - count` is `1..9`, or if the query differs from any previously answered set by `1..9` patients.

> **Note:** Never commit `data/`, `.env`, `*.duckdb`, `*.sqlite`, `logs/`, or `outputs/`. All files listed above are excluded by `.gitignore`.

## Run Tests

```powershell
python -m pytest -v
```

## Documentation
- [PLAN.md](PLAN.md) — approved phased build plan
- [DESIGN.md](DESIGN.md) — one-page design, limits, what was left out, and differencing attack analysis
- [AI_LOG.md](AI_LOG.md) — real mistakes caught and changes made during implementation
- [DEMO_SCRIPT.md](DEMO_SCRIPT.md) — short demo answering the research question and testing bad inputs
- [PROGRESS.md](PROGRESS.md) — phase-by-phase completion log
