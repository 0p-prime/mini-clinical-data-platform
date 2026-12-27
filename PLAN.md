# Plan: Mini Clinical Data Platform (Problem 3)

## Goal
Build a simple, reusable Python + DuckDB pipeline that ingests the four synthetic clinical CSV files (`patients.csv`, `conditions.csv`, `medications.csv`, `observations.csv`), logs every rejected row, normalizes and cleans the data with per-rule row counts, answers the research question (verified by a second independent method), pseudonymizes identifiers and shifts dates per patient, and serves aggregate-only counts through a FastAPI API enforcing `k >= 10` suppression and a differencing guard.

## Research Question
> How many patients aged 18 or over when they started metformin, with type 2 diabetes, had at least one HbA1c above 5.7% after their first metformin date?

- Diabetes: SNOMED code `44054006` (any date).
- Metformin: matched by normalized generic drug name containing `metformin` (not hardcoded RxNorm code, so other folders work). First metformin date = earliest `START` calendar date.
- Age >= 18 on first metformin date using calendar dates as written (no timezone shifting).
- HbA1c: LOINC code `4548-4`, normalized to `%`, strictly later calendar day (`obs_date > first_metformin_date`), value strictly `> 5.7`.

## Real Data Quirks Found During Profiling
- `patients.csv` (3,539 rows): 0 exact duplicates, 0 duplicate `Id`, 0 invalid dates; `DEATHDATE` blank for 2,000 living patients; contains direct PII (`SSN`, `DRIVERS`, `PASSPORT`, names, `ADDRESS`, `CITY`, `COUNTY`, `ZIP`, `LAT`, `LON`, `BIRTHPLACE`).
- `conditions.csv` (35,874 rows): 0 exact duplicates, 0 orphans; `YYYY-MM-DD` dates; `STOP` blank for 22,007 ongoing conditions.
- `medications.csv` (371,210 rows): 0 exact duplicates, 0 orphans; `YYYY-MM-DDTHH:MM:SSZ` timestamps; 70 rows with `STOP < START` (-2 to -6 days); 141 rows with `START > DEATHDATE` (all +1 day); 63,828 rows (5 descriptions) with `[Brand]` suffixes; 3 RxNorm codes with case-inconsistent names (`PACLitaxel`, `oxyCODONE`, `medroxyPROGESTERone`); 93 rows repeating `(PATIENT, START, STOP, CODE)`.
- `observations.csv` (1,480,409 rows): 1,249 exact duplicate rows (including 1 HbA1c row); 0 orphans; `YYYY-MM-DDTHH:MM:SSZ` timestamps; `ENCOUNTER` blank in 69,531 rows; `UNITS` blank in 51,831 text rows and literal `'null'` in 1,539 rows; 2,081 rows with `DATE > DEATHDATE` (mostly `69453-9` Cause of Death, `DALY`, `QALY`, `QOLS`).

## Architecture (One DuckDB Store, 4 Schemas)
`clinical_platform.duckdb`:
- `raw`: string-typed rows loaded from CSVs (only valid rows with expected columns and parseable dates; invalid rows go to `audit.rejected_rows` + `logs/rejected_rows.csv`).
- `clean`: typed, deduplicated, normalized tables with ISO `DATE` columns (`YYYY-MM-DD`), normalized generic drug names, canonical lab units, and FK checks.
- `private`: pseudonymized IDs (`HMAC-SHA256` with secret salt from env/`.env`), PII columns removed, deterministic per-patient day-shifted dates (same offset across all 4 tables).
- `audit`: `rejected_rows`, `cleaning_rules`, `privacy_audit`, `query_reconciliation`.

## Phases (Test + Commit After Each)
1. `PLAN.md`, `.gitignore`, `PROGRESS.md`, git init.
2. **Ingestion** (`src/config.py`, `src/ingest.py`): Load CSVs into `raw.*` via DuckDB. Validate column count, required keys, calendar date syntax/validity, numeric parseability for `TYPE='numeric'`, and non-empty patient IDs. Record every rejected row with `(source_file, source_row, reason, detail_no_pii)` in `audit.rejected_rows` and CSV/JSON summary log. Never log raw PII.
3. **Cleaning** (`src/clean.py`): Exact duplicate removal, calendar-date normalization (`YYYY-MM-DD`), literal `'null'`/blank -> SQL `NULL`, `STOP < START` -> nullify `STOP`, generic drug names (strip `[Brand]`, collapse whitespace, lowercase, canonical per RxNorm code), unit canonicalization & exact clinical conversions (e.g., HbA1c `mmol/mol` -> `%`, Glucose `mmol/L` -> `mg/dL`, reject incompatible units to `audit.rejected_rows`), domain sanity checks (e.g., HbA1c in `(0, 30]`), orphan `PATIENT` check (reject to `audit.rejected_rows`), post-death event flagging (keeping legitimate death/summary codes). Record exact `rows_affected` per rule in `audit.cleaning_rules`.
4. **Research Query** (`src/query.py`): DuckDB SQL implementation on `clean.*`, independently cross-checked with a pure Python/pandas implementation directly from `clean.*` (and also sanity-checked against CSV logic) — assert exact match. Include cohort step breakdown (counts only, no IDs).
5. **Pseudonymization, Date Shifting & Own Feature** (`src/privacy.py`): Drop direct PII & quasi-identifiers (`SSN`, `DRIVERS`, `PASSPORT`, names, `ADDRESS`, `CITY`, `COUNTY`, `ZIP`, `LAT`, `LON`, `BIRTHPLACE`, financial fields). Replace `PATIENT`, `ENCOUNTER`, `PAYER` with stable HMAC-SHA256 pseudonyms (`P-...`, `E-...`, `PAY-...`). Apply deterministic per-patient day offset (`[-365, 365]`, non-zero) across all 4 tables and verify the research query yields the exact same count on `private.*` vs `clean.*`. **Own feature:** automated Privacy Leak Canary Scanner (`run_privacy_canary_scan`) that scans `private.*` tables and generated logs/reports for any raw ID, SSN, driver's license, passport, full name, or address from `raw.patients` (never printing matched values; returns pass/fail + leak count).
6. **FastAPI Count API** (`src/api.py`): Read-only access to `private.*` only. Fixed, strictly typed allowlisted filters (`extra="forbid"`, parameterized SQL). Endpoints: `GET /health`, `GET /api/research-question`, `GET /api/catalog`, `POST /api/count`. Refuse cohorts `< 10` (`403`) and stateful differencing guard blocking any new query set `S` where `0 < |S \ P| < 10` or `0 < |P \ S| < 10` against previously answered set `P`. Audit-log query rule outcomes without PII.
7. **Bad Input Tests** (`tests/test_bad_inputs.py`): Synthetic bad datasets and API attacks: HbA1c in wrong unit (`mg/dL` rejected, `mmol/mol` converted), impossible date (`2020-02-30`), malformed CSV row, orphan `PATIENT`, exact duplicates, `STOP < START`, negative/impossible HbA1c, under-18 patient, same-day HbA1c, exact `5.7%` HbA1c, single-patient query (`< 10`), differencing attack, extra/SQL-injection filter, privacy leak canary negative test.
8. **Runner & Documentation**: `run.py --data <folder>`, `requirements.txt`, `README.md`, one-page `DESIGN.md`, `AI_LOG.md`, `DEMO_SCRIPT.md`. Run full end-to-end pipeline + tests, verify clean git status and zero PII/data committed.

## Non-Negotiable Rules
- Never hardcode patient IDs or expected answers.
- Never write identifying details (names, SSNs, addresses, raw patient/encounter UUIDs) into outputs, logs, tests, or docs.
- Never commit `data/`, `.env`, or database files.
- `AI_LOG.md` records only real mistakes and real changes made.
- Keep code simple and easy to modify live.
