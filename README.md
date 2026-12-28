# Mini Clinical Data Platform

Dumroo Hackathon 2026, Problem 3 — a Python, DuckDB, and FastAPI pipeline that turns raw synthetic clinical CSVs into a cleaned, pseudonymized, date-shifted database served only through privacy-guarded aggregate counts.

## Result on the Provided Data

> How many patients aged 18 or over when they started metformin, with type 2 diabetes, had at least one HbA1c above 5.7% after their first metformin date?

**Answer: `66` patients** (SNOMED `44054006`, generic drug match `metformin`, LOINC `4548-4` in `%`, written calendar dates, HbA1c strictly after first metformin date and `> 5.7%`).

Verified identically by DuckDB SQL on cleaned tables, on date-shifted `research.duckdb`, by an independent pandas script reading the raw CSVs directly, and by an independent Codex recount from only the PDF and CSVs.

| Step | Count | Change |
| --- | ---: | ---: |
| All patients | 3,539 | - |
| Diagnosis (`44054006`) | 382 | -3,157 |
| Diagnosis + `metformin` | 215 | -167 |
| Age >= 18 at first `metformin` | 215 | 0 |
| `4548-4` > 5.7% after first metformin date | **66** | -149 |

## Quick Start (Windows PowerShell)

The clinical CSV dataset is **not included** in this repository (`data/`, `.env`, `*.duckdb`, `*.sqlite`, `logs/`, and `outputs/` are gitignored). Place the four CSV files (`patients.csv`, `conditions.csv`, `medications.csv`, `observations.csv`) in a local folder and pass its path with `--data`.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt

# Run the pipeline (auto-generates PIPELINE_SALT into .env if missing)
python run.py --data data/coherent-clinical-data-csv

# Run the pipeline and start the API + dashboard at http://127.0.0.1:8000/
python run.py --data data/coherent-clinical-data-csv --serve

# Run all 15 tests
python -m pytest -v
```

`--reset-query-history` clears `api_state.sqlite` before `--serve` (for fresh demos only — never in production, as it clears the differencing guard).

## How It Works

```mermaid
flowchart LR
  CSV["Raw CSVs"] --> R["raw.*"]
  R --> C["clean.*"]
  C --> P["private.*"]
  P --> E["research.duckdb"]
  E --> A["FastAPI + UI"]
```

- **Ingest (`src/ingest.py`):** Validates CSV headers, calendar dates, and numeric values into `raw.*`; logs every rejected row in `audit.rejected_rows` and `logs/rejected_rows.csv` without PII.
- **Clean (`src/clean.py`):** Deduplicates rows (logging removed duplicates), normalizes written calendar dates (`YYYY-MM-DD`) and generic drug names, enforces one unit per numeric lab code, nullifies `STOP < START`, flags post-death rows, and asserts `raw - clean == clean_rejected`.
- **Query (`src/query.py`):** Answers the research question via DuckDB SQL and cross-checks it against pandas reading the original CSVs directly; suppresses counts and adjacent step differences in `1..9`.
- **De-identify & Export (`src/privacy.py`):** Drops direct identifiers and location fields, pseudonymizes IDs with HMAC-SHA256, computes pre-shift ages, shifts each patient's dates deterministically, exports only the four private tables to standalone `research.duckdb`, and runs a privacy leak canary scan (`0` leaks).
- **Serve (`src/api.py`, `src/static/`):** Exposes read-only aggregate counts from `research.duckdb` only, with a no-build HTML/CSS/JS dashboard at `/`.

## API

While running with `--serve`, open `http://127.0.0.1:8000/` (dashboard) or `http://127.0.0.1:8000/docs` (OpenAPI).

- `GET /` — single-page dashboard (makes no automatic count queries on load)
- `GET /health` — liveness check
- `GET /api/pipeline-summary` — pre-computed non-identifying summary stats (runs no count query)
- `GET /api/catalog` — allowed condition, drug, and numeric lab filters with cohort support `>= 10` (no counts)
- `GET /api/research-question` — parameterized research question using the same guards as `/api/count`
- `POST /api/count` — aggregate patient count with fixed allowlisted filters (`extra="forbid"`)

**Example — changing the research question** (via `run.py` flags or query parameters):

```powershell
python run.py --data data/coherent-clinical-data-csv --diagnosis-code 59621000 --drug-name lisinopril --lab-code 4548-4 --comparison gt --threshold 6.0 --min-age 30
```

```powershell
Invoke-RestMethod "http://127.0.0.1:8000/api/research-question?diagnosis_code=59621000&drug_name=lisinopril&lab_code=4548-4&comparison=gt&threshold=6.0&min_age=30"
```

## Privacy

- **HMAC-SHA256 pseudonyms:** `PATIENT`, `ENCOUNTER`, and `PAYER` become stable pseudonyms (`patient_pid`, `encounter_pid`, `payer_pid`) using `PIPELINE_SALT` from the environment or `.env` (auto-generated on first run if missing).
- **Dropped vs retained fields:** Direct identifiers and location fields are dropped (`ssn`, `drivers`, `passport`, names, `marital`, `birthplace`, `address`, `city`, `state`, `county`, `zip`, `lat`, `lon`, and cost columns). `gender`, `race`, `ethnicity`, and shifted `birthdate` / `deathdate` remain.
- **Date shifting:** Each patient's dates shift by one deterministic non-zero offset in `[-365, 365]` days without storing the offset. Pre-shift ages (`age_at_first_metformin`, `age_at_start`) are stored so leap years cannot alter age thresholds.
- **API guards (`src/api.py`):** Refuses counts `< 10`, refuses counts where `total_patients - count` is `1..9` (known-total subtraction), and blocks new query sets differing by `1..9` patients from any previously answered set persisted in `api_state.sqlite` (fail-closed after 500 distinct sets). All refusals return the same HTTP `403` message without revealing counts or reasons, and audit rows commit before raising.

## Bad Input Tests

Covered in `tests/` (including `tests/test_bad_inputs.py`, `tests/test_ingest.py`, `tests/test_clean.py`, `tests/test_query.py`, `tests/test_privacy.py`, and `tests/test_api.py`):

- Impossible dates (`2020-02-30`), malformed CSV rows (too few / too many columns), and missing required columns
- Orphan patient records, exact duplicate rows logged in `audit.rejected_rows`, and `STOP < START` medications
- Wrong unconvertible lab unit (`HbA1c` in `mg/dL` rejected), convertible units (`mmol/mol` -> `%`, `mmol/L` -> `mg/dL`), and `10834-0` `g/L` heuristic (`< 10` factor `1`, `>= 10` divide by `10`)
- Negative / impossible HbA1c values (`-1.5%`, `40.0%`), minor/same-day/exact-`5.7%` boundaries, and leap-year 18th-birthday shifting
- Single-patient (`< 10`), zero-patient, known-total complement, differencing (including across restarts), and SQL-injection / extra-field API attempts
- Privacy leak canary negative test (injected SSN detected) and refused-query persistence in `api_audit_log`

## Limits

From [DESIGN.md](DESIGN.md):

- **Query-order dependence:** Narrower queries run first block later broader queries differing by `1..9` (demos run `/api/research-question` first on a fresh history).
- **Offline summary totals:** Counts in `logs/query_reconciliation.json` are not pre-seeded into `api_state.sqlite` unless queried through the API.
- **Multi-query reconstruction (`k >= 3`):** Pairwise differences `>= 10` can still combine (`Q1 + Q2 - Q3`) to isolate one person.
- **Single-node static guard:** Data reloads, external linkage, timing channels, and multi-instance deployments bypass a single-node SQLite ledger. Differential privacy, auth/TLS/RBAC, and ontology/NLP expansion are left out.

## AI Usage

AI tools helped with planning, code, tests, and review (Claude, Antigravity, and Codex): AI wrote the pipeline/API/test code and docs, Antigravity redesigned the dashboard and added the read-only pipeline summary endpoint, a code review with Claude caught the rolled-back refusal audit rows and unclosed SQLite connections, and Codex ran an independent recount from only the PDF and CSVs (also `66`). Real mistakes and fixes are recorded in [AI_LOG.md](AI_LOG.md).

## Data Credit

Data source: **Coherent Data Set**, MITRE, licensed under **CC BY 4.0**. Only synthetic data is used.
