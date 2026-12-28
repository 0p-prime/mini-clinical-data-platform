# Mini Clinical Data Platform

Dumroo Hackathon 2026 — Problem 3. A Python, DuckDB, and FastAPI platform that transforms raw synthetic clinical CSVs into a validated, normalized, pseudonymized, and date-shifted analytical database served strictly through privacy-guarded aggregate counts.

---

## Key Result

> How many patients aged 18 or over when they started metformin, with type 2 diabetes, had at least one HbA1c above 5.7% after their first metformin date?

**Answer: `66` patients** (SNOMED `44054006`, generic drug keyword `metformin`, LOINC `4548-4` normalized to `%`, written calendar dates, HbA1c strictly after first metformin start date and `> 5.7%`).

Verified identically across three independent paths:
1. DuckDB SQL over `clean.*` in `clinical_platform.duckdb`
2. DuckDB SQL over date-shifted `research.duckdb` (via pre-shift ages)
3. Independent pandas computation reading the **original raw CSVs directly** (`src/query.py`)

| Funnel Step | Patients | Change |
| --- | ---: | ---: |
| All patients | 3,539 | - |
| Diagnosis (`44054006`) | 382 | -3,157 |
| Diagnosis + `metformin` | 215 | -167 |
| Age >= 18 at first `metformin` | 215 | 0 |
| `4548-4` > 5.7% after first metformin date | **66** | -149 |

Funnel output suppresses counts and adjacent step differences in `1..9` (`safe_format_breakdown()`).

---

## Architecture

### System & Trust-Boundary Diagram

```mermaid
flowchart LR
  subgraph Input["Raw Input (Untrusted)"]
    CSV["4 Clinical CSVs"]
  end

  subgraph Pipeline["clinical_platform.duckdb (Offline Pipeline)"]
    direction LR
    RAW["raw.* (Validated Load)"]
    AUD["audit.rejected_rows (No PII)"]
    CLN["clean.* (Normalized, Dedup)"]
    PRV["private.* (HMAC IDs, Day Shifts)"]
    RAW --> CLN
    RAW -.-> AUD
    CLN -.-> AUD
    CLN --> PRV
  end

  subgraph Export["Isolated Read-Only Store"]
    RDB["research.duckdb (4 Private Tables)"]
  end

  subgraph Serving["Serving & Privacy Guard"]
    API["FastAPI (src/api.py)"]
    SQLITE["api_state.sqlite (Query Ledger)"]
    UI["Static Dashboard (src/static/)"]
    API <--> SQLITE
    UI --> API
  end

  CSV -->|"src/ingest.py"| RAW
  CLN -->|"src/query.py (vs raw CSV pandas)"| RPT["query_reconciliation.json"]
  PRV -->|"src/privacy.py (export only)"| RDB
  RDB -->|"read_only=True"| API
```

`src/api.py` has **zero access** to `clinical_platform.duckdb`, raw CSVs, or `PIPELINE_SALT`. It opens only standalone `research.duckdb` (`read_only=True`) and `api_state.sqlite`.

### De-identified Database Schema (`research.duckdb`)

```mermaid
erDiagram
  patients ||--o{ conditions : "has"
  patients ||--o{ medications : "prescribed"
  patients ||--o{ observations : "recorded"

  patients {
    VARCHAR patient_pid
    DATE birthdate
    DATE deathdate
    INTEGER age_at_first_metformin
    DATE first_metformin_date
    VARCHAR gender
    VARCHAR race
    VARCHAR ethnicity
  }

  conditions {
    VARCHAR patient_pid
    VARCHAR encounter_pid
    DATE start_date
    DATE stop_date
    VARCHAR code
    VARCHAR description
    INTEGER age_at_start
    BOOLEAN stop_before_start_flag
    BOOLEAN post_death_flag
  }

  medications {
    VARCHAR patient_pid
    VARCHAR encounter_pid
    VARCHAR payer_pid
    DATE start_date
    DATE stop_date
    VARCHAR code
    VARCHAR generic_drug_name
    VARCHAR reason_code
    VARCHAR reason_description
    INTEGER age_at_start
    BOOLEAN stop_before_start_flag
    BOOLEAN post_death_flag
    BOOLEAN same_timestamp_dup_flag
  }

  observations {
    VARCHAR patient_pid
    VARCHAR encounter_pid
    DATE obs_date
    VARCHAR code
    VARCHAR description
    DOUBLE value_num
    VARCHAR value_text
    VARCHAR unit
    VARCHAR value_type
    INTEGER age_at_obs
    BOOLEAN post_death_flag
    BOOLEAN is_post_death_admin_code
  }
```

### API Privacy-Guard Flow

```mermaid
sequenceDiagram
  participant C as Client / Dashboard
  participant A as FastAPI (src/api.py)
  participant D as research.duckdb (RO)
  participant G as PersistentPrivacyGuard (SQLite)

  C->>A: POST /api/count or GET /api/research-question
  A->>A: Validate CountRequest (extra="forbid")
  A->>D: Parameterized SQL -> matched patient_pid set + total N
  D-->>A: (matched_pids, total_patients)
  A->>G: Lock + evaluate_and_record()
  alt count < 10
    G->>G: Commit audit row (small_cell_suppression)
    G-->>C: HTTP 403 "Query refused by privacy policy."
  else 0 < total_patients - count < 10
    G->>G: Commit audit row (complement_suppression)
    G-->>C: HTTP 403 "Query refused by privacy policy."
  else exact replay of prior patient set
    G->>G: Commit audit row (exact_replay)
    G-->>C: HTTP 200 { count, min_cohort_threshold: 10 }
  else history >= 500 sets
    G->>G: Commit audit row (history_budget_exhausted)
    G-->>C: HTTP 403 "Query refused by privacy policy."
  else 0 < |S \ P| < 10 or 0 < |P \ S| < 10
    G->>G: Commit audit row (differencing_guard)
    G-->>C: HTTP 403 "Query refused by privacy policy."
  else passed
    G->>G: Store compressed SHA-256 member hashes + audit row
    G-->>C: HTTP 200 { count, min_cohort_threshold: 10 }
  end
```

---

## Tech Stack

| Layer | Technology | Purpose |
| --- | --- | --- |
| Language & Runtime | Python | Pipeline orchestration, CLI, API, and tests |
| Analytical Storage | `duckdb==2.0.1` | Staging (`raw`, `clean`, `private`, `audit`) and standalone `research.duckdb` |
| Independent Verification | `pandas==3.0.6` | Raw-CSV cross-check and batched DataFrame ingestion/pseudonymization |
| API & Validation | `fastapi==0.115.6`, `uvicorn==0.34.0`, `pydantic==2.10.4` | Read-only aggregate API with strict allowlisted models (`extra="forbid"`) |
| Secret Config | `python-dotenv==1.0.1` | Loads/auto-generates `PIPELINE_SALT` in gitignored `.env` |
| Query History Ledger | Python `sqlite3` | Persistent `answered_queries` and `api_audit_log` in `api_state.sqlite` |
| Frontend Dashboard | Vanilla HTML / CSS / JS (`src/static/`) | No-build, no-CDN dark/light dashboard (no auto-queries on page load) |
| Testing | `pytest==9.1.1`, `httpx==0.28.1` | Unit, integration, bad-input, privacy, and API test suite (`15` tests) |

---

## Repository Structure

```text
run.py                  # One-command pipeline runner + optional --serve launcher
requirements.txt        # Pinned Python dependencies
src/
  config.py             # Paths, ontology codes, CANONICAL_UNITS, UNIT_ALIASES, salt loader
  ingest.py             # Strict CSV validation into raw.* + batched pandas fallback + reject logs
  clean.py              # Dedup, date/drug/unit normalization, row-balance assertion, single-unit check
  query.py              # Parameterized ResearchQuerySpec, DuckDB + raw-CSV pandas reconciliation
  privacy.py            # HMAC-SHA256 pseudonyms, day shifts, research.duckdb export, canary scan
  api.py                # FastAPI endpoints, CountRequest validation, PersistentPrivacyGuard
  static/               # index.html, styles.css, app.js (no build step, no CDN)
tests/
  test_ingest.py        # Schema checks, malformed CSV fallback, bad date/number rejection
  test_clean.py         # Normalization, unit conversions, 10834-0 heuristic, single-unit check
  test_query.py         # Research query reconciliation, parameterized queries, suppression
  test_privacy.py       # Pseudonyms, date-shift invariance, canary negative test
  test_api.py           # Guard rules, complement check, SQLite audit persistence, "/" route
  test_bad_inputs.py    # End-to-end adversarial CSV and boundary tests
DESIGN.md               # Architecture summary, multi-query limits, scope decisions
AI_LOG.md               # Defect and engineering change log
DEMO_SCRIPT.md          # Walkthrough guide
PLAN.md / PROGRESS.md   # Implementation plan and phase checklist
```

---

## Quick Start (Windows PowerShell)

The clinical CSV dataset is **not included** in this repository (`data/`, `.env`, `*.duckdb`, `*.sqlite`, `logs/`, and `outputs/` are gitignored). Place `patients.csv`, `conditions.csv`, `medications.csv`, and `observations.csv` in a local directory and pass it with `--data`.

```powershell
git clone https://github.com/0p-prime/mini-clinical-data-platform.git
cd mini-clinical-data-platform

python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt

# Run the full pipeline (auto-generates PIPELINE_SALT into .env if missing)
python run.py --data data/coherent-clinical-data-csv

# Run the pipeline and launch FastAPI + dashboard at http://127.0.0.1:8000/
python run.py --data data/coherent-clinical-data-csv --serve

# Run all 15 tests
python -m pytest -v
```

> If PowerShell blocks `Activate.ps1`, run `.venv\Scripts\python.exe` directly in place of `python`.

### CLI Options (`run.py`)

| Flag | Default | Description |
| --- | --- | --- |
| `--data` | `data/coherent-clinical-data-csv` | Folder containing the 4 clinical CSV files |
| `--db` | `clinical_platform.duckdb` | Pipeline DuckDB database (`raw`/`clean`/`private`/`audit`) |
| `--research-db` | `research.duckdb` | Standalone private-only DuckDB exported for the API |
| `--logs` | `logs` | Directory for non-identifying audit logs |
| `--outputs` | `outputs` | Directory for `pipeline_summary.json` |
| `--serve` | `false` | Start the FastAPI server after the pipeline completes |
| `--reset-query-history` | `false` | Delete `api_state.sqlite` before `--serve` (demo use only) |
| `--host` / `--port` | `127.0.0.1` / `8000` | API bind address and port when using `--serve` |
| `--diagnosis-code` | `44054006` | SNOMED diagnosis code for the research query |
| `--drug-name` | `metformin` | Generic drug keyword for the research query |
| `--lab-code` | `4548-4` | LOINC lab code for the research query |
| `--comparison` | `gt` | Operator: `gt`, `gte`, `lt`, `lte`, or `eq` |
| `--threshold` | `5.7` | Numeric lab threshold |
| `--min-age` | `18` | Minimum pre-shift age at first drug start |

> `--reset-query-history` clears the differencing guard ledger (`api_state.sqlite`). Use only for fresh local demos, never in production.

---

## Pipeline Details & Data Quality

### Row Accounting on the Provided Dataset (`1,891,032` raw rows)

`clean_data()` enforces `raw_rows - clean_rows == clean_rejected_rows` for every table:

| Table | Raw Rows | Ingest Rejected | Clean Rejected | Clean / Private Rows | Balanced |
| --- | ---: | ---: | ---: | ---: | :---: |
| `patients` | 3,539 | 0 | 0 | 3,539 | Yes |
| `conditions` | 35,874 | 0 | 0 | 35,874 | Yes |
| `medications` | 371,210 | 0 | 0 | 371,210 | Yes |
| `observations` | 1,480,409 | 0 | 1,249 | 1,479,160 | Yes |
| **Total** | **1,891,032** | **0** | **1,249** | **1,889,783** | **Yes** |

Notable cleaning rule counts logged in `logs/cleaning_rules.csv`:
- `observations`: `1,249` `exact_duplicate` removed and logged; `1,539` blank/`'null'` normalized to `NULL`; `9` unit aliases normalized; `27,443` unit relabels/conversions; `22,090` canonical descriptions; `2,027` post-death admin events (`69453-9`, `DALY`, `QALY`, `QOLS`); `54` post-death clinical events flagged; `0` `incompatible_unit` and `0` `out_of_range_value` rejects.
- `medications`: `63,828` bracketed brand names stripped (e.g., `[Humulin]`); `371,077` generic names standardized per RxNorm code; `70` `STOP < START` rows had `STOP` nullified; `141` post-death rows flagged; `93` same-timestamp duplicates flagged.
- `conditions`: `294` canonical descriptions standardized per SNOMED code.
- `single_unit_per_lab_code`: `true` across all numeric observations (`value_type = 'numeric'`).

### Unit Normalization & Conversion Rules (`src/clean.py`)

| LOINC | Source Unit | Canonical Unit | Rule | Type |
| --- | --- | --- | --- | --- |
| `4548-4` (HbA1c) | `mmol/mol` | `%` | `(v / 10.929) + 2.15` | Exact conversion |
| `2339-0` (Glucose) | `mmol/L` | `mg/dL` | `v * 18.0182` | Exact conversion |
| `2093-3`, `2085-9`, `18262-6` (Cholesterol) | `mmol/L` | `mg/dL` | `v * 38.67` | Exact conversion |
| `2571-8` (Triglycerides) | `mmol/L` | `mg/dL` | `v * 88.57` | Exact conversion |
| `8310-5` (Body temp) | `[degF]` | `Cel` | `(v - 32) * 5 / 9` | Exact conversion |
| `29463-7` (Weight) | `[lb_av]` | `kg` | `v * 0.45359237` | Exact conversion |
| `8302-2` (Height) | `m` / `[in_i]` | `cm` | `v * 100` / `v * 2.54` | Exact conversion |
| `33914-3` (eGFR) | `mL/min` | `mL/min/{1.73_m2}` | `v` (pinned in `CANONICAL_UNITS`) | Relabelling (1.0x) |
| `1742-6`, `1920-8`, `6768-6` (ALT/AST/ALP) | `[iU]/L` | `U/L` | `v` (pinned in `CANONICAL_UNITS`) | Relabelling (1.0x) |
| `10834-0` (Globulin) | `g/L` | `g/dL` | `v` if `v < 10`; else `v / 10` | Conditional heuristic |

> Synthea stores `10834-0` globulin values in the `g/dL` range (`2.0–3.5`) mislabelled as `g/L`. Values `< 10` are relabelled to `g/dL` (factor `1.0`); values `>= 10` are divided by `10` to handle valid `g/L` inputs.

### Generated Non-Identifying Artifacts

- `logs/rejected_rows.csv` — rejected rows across ingest and clean (no PII)
- `logs/cleaning_rules.csv` / `logs/cleaning_summary.json` — per-rule affected row counts and row balance
- `logs/ingest_summary.json` — table load and reject counts
- `logs/query_reconciliation.json` — DuckDB vs raw-CSV pandas comparison and suppressed funnel
- `logs/privacy_audit.json` — date-shift invariance and canary scan summary
- `outputs/pipeline_summary.json` — combined summary served by `GET /api/pipeline-summary`

---

## API Reference

While running with `--serve`, open `http://127.0.0.1:8000/` (dashboard) or `http://127.0.0.1:8000/docs` (OpenAPI).

| Method & Endpoint | Guarded | Description |
| --- | :---: | --- |
| `GET /` | No | Single-page dashboard (makes zero automatic count queries on load) |
| `GET /health` | No | Liveness check (`{"status": "ok"}`) |
| `GET /api/pipeline-summary` | No | Pre-computed non-identifying summary stats from `outputs/` and `logs/` |
| `GET /api/catalog` | Yes (`>= 10`) | Allowlisted conditions, drugs, and numeric labs with cohort support `>= 10` (no counts) |
| `GET /api/research-question` | Yes | Parameterized research query routed through `PersistentPrivacyGuard` |
| `POST /api/count` | Yes | Aggregate count over allowlisted `CountRequest` filters (`extra="forbid"`) |

### `POST /api/count` Payload Schema (`CountRequest`)

All fields are optional, unknown fields are rejected (`extra="forbid"`), and at least one filter (`condition_code`, `drug_name`, `lab_code`, `gender`, `race`, or `ethnicity`) is required:

```json
{
  "condition_code": "44054006",
  "drug_name": "metformin",
  "lab_code": "4548-4",
  "lab_op": "gt",
  "lab_value": 5.7,
  "after_first_drug": true,
  "min_age_at_first_drug": 18,
  "max_age_at_first_drug": 90,
  "gender": "F",
  "race": "white",
  "ethnicity": "nonhispanic"
}
```

Validation invariants: `lab_code`, `lab_op`, and `lab_value` must be provided together (finite float); `after_first_drug` requires `drug_name` and `lab_code`; age bounds require `drug_name` and `min <= max`.

### Examples — Customizing the Research Question

```powershell
# CLI run
python run.py --data data/coherent-clinical-data-csv --diagnosis-code 59621000 --drug-name lisinopril --lab-code 4548-4 --comparison gt --threshold 6.0 --min-age 30

# HTTP API query
Invoke-RestMethod "http://127.0.0.1:8000/api/research-question?diagnosis_code=59621000&drug_name=lisinopril&lab_code=4548-4&comparison=gt&threshold=6.0&min_age=30"
```

---

## Privacy & Security Controls

- **HMAC-SHA256 pseudonymization:** `PATIENT`, `ENCOUNTER`, and `PAYER` become stable keyed hashes (`patient_pid`, `encounter_pid`, `payer_pid`) using `PIPELINE_SALT` from the environment or `.env` (generated with `secrets.token_hex(32)` if missing).
- **Field dropping:** Direct identifiers and location fields are dropped (`ssn`, `drivers`, `passport`, `prefix`, `first_name`, `last_name`, `suffix`, `maiden_name`, `marital`, `birthplace`, `address`, `city`, `state`, `county`, `zip`, `lat`, `lon`, `healthcare_expenses`, `healthcare_coverage`). `gender`, `race`, `ethnicity`, and shifted `birthdate` / `deathdate` remain.
- **Deterministic date shifting:** Each patient receives one deterministic non-zero offset in `[-365, 365]` days without storing the offset. Ages (`age_at_first_metformin`, `age_at_start`, `age_at_obs`) are calculated **before** shifting to prevent leap-year drift across age cutoffs.
- **Privacy leak canary scanner (`run_privacy_canary_scan()`):** Scans string columns in `research.duckdb` and files in `logs/` against in-memory raw IDs, SSNs, driver's licenses, passports, addresses, and full names, reporting `{checks_run, leak_count, passed}` (`0` leaks; `31` checks on a fresh `logs/` folder, `32` when a prior `privacy_audit.json` is present).
- **Persistent API guard (`PersistentPrivacyGuard`):** Enforces `k >= 10`, known-total complement suppression (`0 < total_patients - count < 10`), exact-replay pass-through, fail-closed history cap (`500` distinct sets), and pairwise set-difference protection (`0 < |S \ P| < 10` or `0 < |P \ S| < 10`) using SHA-256 member hashes compressed in `api_state.sqlite`. All refusals return uniform `HTTP 403` (`"Query refused by privacy policy."`), and `api_audit_log` rows commit before raising `HTTPException`.

---

## Test Suite (`15` tests)

| Test File | Coverage |
| --- | --- |
| `tests/test_ingest.py` | Required headers, malformed row fallback, impossible calendar dates, non-numeric values |
| `tests/test_clean.py` | Exact duplicate logging, brand stripping, `STOP < START`, `10834-0` `3.0`/`30 g/L` heuristic, single-unit-per-numeric-code |
| `tests/test_query.py` | DuckDB vs raw-CSV pandas reconciliation, parameterized `ResearchQuerySpec`, `1..9` funnel suppression |
| `tests/test_privacy.py` | HMAC pseudonymization, date-shift invariance, canary scanner negative test (injected SSN detected) |
| `tests/test_api.py` | `k < 10`, complement suppression, restart-persistent differencing, SQL-injection/`extra="forbid"`, `api_audit_log` persistence on `403`, `/` HTML route |
| `tests/test_bad_inputs.py` | End-to-end adversarial CSVs: wrong HbA1c unit, `-1.5%`/`40%` outliers, orphan rows, minor/same-day/exact-`5.7%` boundaries, leap-year 18th birthday, single- and zero-patient cohorts |

---

## Known Limits & Out of Scope

From [DESIGN.md](DESIGN.md):

- **Query-order dependence:** Narrower queries executed first block later broader queries differing by `1..9` patients (run `/api/research-question` first on a fresh history during demos).
- **Offline summary totals:** Counts written to `logs/query_reconciliation.json` are not pre-seeded into `api_state.sqlite` unless queried via the API.
- **Multi-query reconstruction (`k >= 3`):** Pairwise differences `>= 10` can still combine (`Q1 + Q2 - Q3`) to isolate a single person.
- **Single-node static guard:** Data reloads, external linkage, timing side channels, and multi-replica deployments bypass a single-node SQLite ledger.
- **Left out:** Differential privacy (noise + epsilon budget — needed for production), auth/TLS/RBAC, and clinical ontology/NLP expansion beyond keyword matching and `[Brand]` stripping.

---

## Data Credit

Data source: **Coherent Data Set**, MITRE, licensed under **CC BY 4.0**. Only synthetic data is used.
