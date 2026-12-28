# Design — Mini Clinical Data Platform (Problem 3)

## Architecture
`python run.py --data <folder>` runs five stages in `clinical_platform.duckdb` (`raw`, `clean`, `private`, `audit`), exports **only** the four private tables to standalone `research.duckdb`, and optionally serves a FastAPI API (plus a static no-build UI at `/`) reading **only** `research.duckdb` (`read_only=True`). `api_state.sqlite` persists answered query sets across restarts.

`Raw CSVs → raw.* (validate, log rejects) → clean.* (normalize, dedup, 1 unit/numeric code) → private.* (HMAC IDs, pre-shift ages, day shifts) → research.duckdb → FastAPI + api_state.sqlite`

## Key Decisions
- **Zero silent drops:** Parse errors, bad dates, non-numeric values, exact duplicates, orphans, pre-birth rows, incompatible units, and impossible values (e.g., HbA1c `<= 0` or `> 30%`) are logged in `audit.rejected_rows` and `logs/rejected_rows.csv` without PII. `clean_data()` asserts `raw - clean == clean_rejected` per table. Malformed CSV fallback batches rows via pandas DataFrame registration to avoid slow row-by-row inserts.
- **Normalization:**
  - **Mixed dates:** `substr(..., 1, 10)` casts dates and timestamps to `YYYY-MM-DD` with **no timezone shift**, keeping written calendar days consistent across tables (`STOP < START`, post-death, age, and `obs_date > first_metformin_date`).
  - **Repeated rows:** Exact duplicates across all data columns (and conflicting duplicate `patient Id` rows) keep the earliest `_source_row` and log removed rows in `audit.rejected_rows` (no double-counting or silent drops). Non-exact medications repeating `(PATIENT, START, STOP, CODE)` are **flagged** (`same_timestamp_dup_flag`) rather than dropped so distinct payer/cost/dispense details stay auditable.
  - **Blank fields:** `_clean_str_sql()` turns empty strings and literal `'null'` into SQL `NULL` so optional missing values (`DEATHDATE`, ongoing `STOP`, `ENCOUNTER`, `PAYER`, `REASON*`, text `UNITS`) behave uniformly instead of as placeholder strings; `STOP < START` nullifies `STOP` while keeping `START`. Numeric observations with missing `unit` (when a canonical unit exists) are rejected as `incompatible_unit`; text rows may keep `NULL` units.
  - **Drugs & units:** Generic drug names strip `[Brand]`, collapse spaces, lowercase, and unify per RxNorm code. Relabelled LOINC codes (`33914-3`, `1742-6`, `1920-8`, `6768-6`) are pinned in `CANONICAL_UNITS` so subsets cannot flip the modal unit; for `10834-0` Globulin labelled `g/L`, values `< 10` are assumed mislabelled `g/dL` (factor `1.0`) and `>= 10` divide by `10`. Exact numeric conversions (e.g., `4548-4` `mmol/mol -> %`, `2339-0` `mmol/L -> mg/dL`) handle other folders. Cleaning asserts one unit per **numeric** lab code; post-death rows are flagged.
  - **Rows affected:** 1,249 duplicates removed; 63,828 brand suffixes stripped; 70 stop dates blanked; 27,443 units relabelled.
- **Parameterized research query & independent verification:** `ResearchQuerySpec` accepts diagnosis code, drug name, lab code, comparison, threshold, and minimum age (defaults reproduce Problem 3). DuckDB SQL is checked against pandas reading the **original CSVs directly** (with exact column-count fallback on malformed rows). Funnel breakdowns suppress counts and adjacent differences in `1..9`.
- **Privacy & date shifting:** Names, addresses and government ID numbers are removed instead of replaced, because queries don't need them. Patient, encounter and payer IDs are replaced with stable made-up IDs. `PATIENT`, `ENCOUNTER`, and `PAYER` become HMAC-SHA256 pseudonyms via `PIPELINE_SALT` (auto-saved to gitignored `.env`). Dates shift per patient by one deterministic non-zero offset in `[-365, 365]` days without storing the offset. Pre-shift ages (`age_at_first_metformin` and `age_at_start` on medications) prevent leap-year drift across any drug query.
- **Own feature (Privacy Leak Canary Scanner):** `run_privacy_canary_scan()` scans string columns in `research.duckdb` and files in `logs/` against in-memory raw IDs, SSNs, driver's licenses, passports, addresses, and full names, reporting only `{checks_run, leak_count, passed}`. Idea origin: AI proposed this canary scan during planning, based on the rule that no identifying detail may appear in any output.

## Multi-Query Re-identification & Guard Limits
`GET /api/research-question` (default or parameterized) and `POST /api/count` share strict allowlisted filters (`extra="forbid"`, parameterized SQL), `k >= 10` suppression, **known-total complement suppression** (`0 < total_patients - count < 10`), uniform HTTP `403` refusals, and a persistent pairwise set-difference guard (`0 < |S \ P| < 10` or `0 < |P \ S| < 10` in `api_state.sqlite`, failing closed after 500 sets). `--reset-query-history` **deletes `api_state.sqlite` and clears the differencing guard** (demos only, never production).

**What our guard does not catch:**
- **Query-order dependence:** Narrower queries run first block later broader queries differing by `1..9` (so the demo runs `/api/research-question` first on a fresh history).
- **Offline summary totals:** Counts published in `logs/query_reconciliation.json` (e.g., subgroup counts) are not pre-seeded into `api_state.sqlite` unless queried via the API.
- **Multi-query reconstruction (`k >= 3`):** Pairwise differences `>= 10` can still combine (`Q1 + Q2 - Q3`) to isolate one person.
- **Dynamic refreshes, side info & replicas:** Changing data across reloads, external linkage, timing channels, and multi-instance deployments bypass a single-node SQLite ledger.

To handle multi-query attacks, I would add differential privacy with a per-user budget, require login, allow only approved query types and review query logs.

Changed or rejected: ages computed before date shifting; second verification reads the original CSVs, not cleaned tables; API reads a separate private-only database; every removed row is logged, including duplicates.

## Left Out & Why
- **Differential privacy (noise + $\varepsilon$ budget):** Left out to keep exact counts simple; needed for production.
- **Auth, TLS, RBAC:** Omitted to keep code minimal and easy to modify live.
- **Ontology/NLP expansion:** Keyword drug matching and `[Bracket]` brand stripping only.
