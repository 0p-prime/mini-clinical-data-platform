# Plan: Mini Clinical Data Platform (Problem 3)

## Goal
Build a simple, reusable Python + DuckDB pipeline that ingests the four synthetic clinical CSV files (`patients.csv`, `conditions.csv`, `medications.csv`, `observations.csv`), logs every rejected or removed row, normalizes and cleans the data with per-rule row counts, answers the research question (verified independently by reading the original CSVs with pandas), pseudonymizes identifiers and shifts dates per patient (preserving pre-shift ages against leap-year boundary drift), exports **only** private tables to a standalone `research.duckdb`, and serves aggregate-only counts through a FastAPI API using only `research.duckdb` with `k >= 10` suppression and a persistent differencing guard.

## Research Question
> How many patients aged 18 or over when they started metformin, with type 2 diabetes, had at least one HbA1c above 5.7% after their first metformin date?

- Diabetes: SNOMED code `44054006` (any date).
- Metformin: matched by normalized generic drug name containing `metformin` (not hardcoded RxNorm code, so other folders work). First metformin date = earliest `START` calendar date.
- Age >= 18 on first metformin date computed from calendar dates **as written and before date shifting** (no timezone shifting; leap-year shifts cannot change eligibility).
- HbA1c: LOINC code `4548-4`, normalized to `%`, strictly later calendar day (`obs_date > first_metformin_date`), value strictly `> 5.7`.

## Real Data Quirks Found During Profiling
- `patients.csv` (3,539 rows): 0 exact duplicates, 0 duplicate `Id`, 0 invalid dates; `DEATHDATE` blank for 2,000 living patients; contains direct PII (`SSN`, `DRIVERS`, `PASSPORT`, names, `ADDRESS`, `CITY`, `COUNTY`, `ZIP`, `LAT`, `LON`, `BIRTHPLACE`).
- `conditions.csv` (35,874 rows): 0 exact duplicates, 0 orphans; `YYYY-MM-DD` dates; `STOP` blank for 22,007 ongoing conditions.
- `medications.csv` (371,210 rows): 0 exact duplicates, 0 orphans; `YYYY-MM-DDTHH:MM:SSZ` timestamps; 70 rows with `STOP < START` (-2 to -6 days); 141 rows with `START > DEATHDATE` (all +1 day); 63,828 rows (5 descriptions) with `[Brand]` suffixes; 3 RxNorm codes with case-inconsistent names (`PACLitaxel`, `oxyCODONE`, `medroxyPROGESTERone`); 93 rows repeating `(PATIENT, START, STOP, CODE)`.
- `observations.csv` (1,480,409 rows): 1,249 exact duplicate rows (including 1 HbA1c row); 0 orphans; `YYYY-MM-DDTHH:MM:SSZ` timestamps; `ENCOUNTER` blank in 69,531 rows; `UNITS` blank in 51,831 text rows and literal `'null'` in 1,539 rows; 2,081 rows with `DATE > DEATHDATE` (mostly `69453-9` Cause of Death, `DALY`, `QALY`, `QOLS`).

## Architecture (Pipeline Store + Isolated Research Store)
1. `clinical_platform.duckdb` (pipeline store, 4 schemas):
   - `raw`: string-typed rows loaded from CSVs; invalid/malformed rows logged in `audit.rejected_rows` + `logs/rejected_rows.csv`.
   - `clean`: typed, deduplicated, normalized tables with ISO `DATE` columns (`YYYY-MM-DD`), normalized generic drug names, canonical lab units, and FK checks. Every removed row (including exact duplicates) is logged in `audit.rejected_rows` with a reason.
   - `private`: pseudonymized IDs (`HMAC-SHA256`), PII columns removed, deterministic per-patient day-shifted dates (same offset across all 4 tables), and **pre-shift** integer ages (`age_at_first_metformin` in `private.patients`, `age_at_start` in `private.medications` and `private.conditions`, `age_at_obs` in `private.observations`) so leap-year date shifts never change age-threshold eligibility.
   - `audit`: `rejected_rows`, `cleaning_rules`, `privacy_audit`, `query_reconciliation`.
2. `research.duckdb` (exported standalone API database):
   - Contains **only** the `private` tables (`patients`, `conditions`, `medications`, `observations`). No `raw`, `clean`, or `audit` schemas and no PII columns.
   - The FastAPI app opens **only** `research.duckdb` in `read_only=True` mode.
3. `api_state.sqlite` (persistent query-history ledger, gitignored):
   - Persists answered query patient-set fingerprints across FastAPI restarts for the differencing guard.

## Secret Management
- `PIPELINE_SALT` is read from the environment or `.env`. If missing on a fresh copy, `src/config.py` generates a cryptographically random 32-byte hex secret and saves it to `.env` (gitignored), so one command works out of the box and stays stable across re-runs.

## Phases (Test + Commit After Each)
1. `PLAN.md`, `.gitignore`, `PROGRESS.md`, git init.
2. **Ingestion** (`src/config.py`, `src/ingest.py`): Load CSVs into `raw.*` via DuckDB (`delim=','`, strict schema check, Python fallback for malformed lines). Record every rejected row in `audit.rejected_rows` and `logs/rejected_rows.csv` without PII.
3. **Cleaning** (`src/clean.py`): Exact duplicate removal (logged to `audit.rejected_rows` with `reason='exact_duplicate'`), calendar-date normalization (`YYYY-MM-DD`), literal `'null'`/blank -> SQL `NULL`, `STOP < START` -> nullify `STOP`, generic drug names (strip `[Brand]`, collapse whitespace, lowercase, canonical per RxNorm code), unit canonicalization & exact clinical conversions (e.g., HbA1c `mmol/mol` -> `%`, Glucose `mmol/L` -> `mg/dL`, reject incompatible units), domain sanity checks (e.g., HbA1c in `(0, 30]`), orphan `PATIENT` check, pre-birth rejection, post-death event flagging. Record exact `rows_affected` per rule in `audit.cleaning_rules` and verify zero silent drops (`raw - clean == clean_rejected`).
4. **Research Query** (`src/query.py`): DuckDB SQL implementation on `clean.*`, independently cross-checked by a pure **pandas** implementation reading directly from the **original CSV files** (not `clean.*`). Research breakdowns suppress any count or adjacent step difference in `1..9`.
5. **Pseudonymization, Date Shifting, Export & Own Feature** (`src/privacy.py`): Drop direct PII & quasi-identifiers (`SSN`, `DRIVERS`, `PASSPORT`, names, `ADDRESS`, `CITY`, `COUNTY`, `ZIP`, `LAT`, `LON`, `BIRTHPLACE`, financial fields). Replace `PATIENT`, `ENCOUNTER`, `PAYER` with stable HMAC-SHA256 pseudonyms (`P-...`, `E-...`, `PAY-...`). Compute and store pre-shift ages (`age_at_first_metformin`, `age_at_start`, `age_at_obs`) before shifting all patient dates by the same deterministic day offset (`[-365, 365]`, non-zero). Verify the research query yields the exact same count on `private.*` vs `clean.*`. Export **only** `private.*` tables to standalone `research.duckdb`. **Own feature:** automated Privacy Leak Canary Scanner scanning `research.duckdb`, `private.*`, and logs/reports for any raw ID, SSN, driver's license, passport, full name, or address (returns pass/fail + leak count, never matched values).
6. **FastAPI Count API** (`src/api.py`): Opens **only** `research.duckdb` (`read_only=True`). Fixed, strictly typed allowlisted filters (`extra="forbid"`, parameterized SQL). Endpoints: `GET /health`, `GET /api/research-question`, `GET /api/catalog`, `POST /api/count`. Both `/api/research-question` and `/api/count` go through the exact same guard: refuse any count `< 10` (`403`) and reject any new query set `S` where `0 < |S \ P| < 10` or `0 < |P \ S| < 10` against previously answered set `P` persisted in `api_state.sqlite`. Uniform non-leaking HTTP 403 body (never reveals a count or difference in `1..9`).
7. **Bad Input Tests** (`tests/test_bad_inputs.py`): Wrong unit (`mg/dL` rejected, `mmol/mol` converted), impossible date (`2020-02-30`), malformed CSV row, orphan `PATIENT`, exact duplicates (verifying logged in `audit.rejected_rows`), `STOP < START`, negative/impossible HbA1c, leap-year 18th-birthday boundary under date shifting, same-day HbA1c, exact `5.7%` HbA1c, single-patient query (`< 10`), differencing attack (including across API restart!), `/api/research-question` guard, extra/SQL-injection filter, `research.duckdb` isolation check, funnel suppression check, privacy leak canary negative test.
8. **Runner & Documentation**: `run.py --data <folder>`, `requirements.txt`, `README.md`, one-page `DESIGN.md` (including how multiple queries reveal one person and what our guard does **not** catch), `AI_LOG.md`, `DEMO_SCRIPT.md`. Run full end-to-end pipeline + tests, verify clean git status and zero PII/data committed.

## Non-Negotiable Rules
- Never hardcode patient IDs or expected answers.
- Never write identifying details (names, SSNs, addresses, raw patient/encounter UUIDs) into outputs, logs, tests, or docs.
- Never reveal a count or difference between 1 and 9 in research breakdowns or API responses.
- Never commit `data/`, `.env`, or database files.
- `AI_LOG.md` records only real mistakes and real changes made.
- Keep code simple and easy to modify live.
