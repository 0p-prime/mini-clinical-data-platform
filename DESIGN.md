# Design — Mini Clinical Data Platform (Problem 3)

## Architecture
`python run.py --data <folder>` runs five stages in `clinical_platform.duckdb` (`raw`, `clean`, `private`, `audit`), exports **only** the four private tables to standalone `research.duckdb`, and optionally serves a FastAPI count API reading **only** `research.duckdb` (`read_only=True`). `api_state.sqlite` persists answered query sets across restarts.

`Raw CSVs → raw.* (validate, log rejects) → clean.* (normalize, dedup, single unit/code) → private.* (HMAC IDs, pre-shift ages, day shifts) → research.duckdb → FastAPI + api_state.sqlite`

## Key Decisions
- **Zero silent drops:** Parse errors, bad dates, non-numeric values, exact duplicates, orphans, pre-birth rows, incompatible units, and impossible values (e.g., HbA1c `<= 0` or `> 30%`) are logged in `audit.rejected_rows` and `logs/rejected_rows.csv` without PII. `clean_data()` asserts `raw - clean == clean_rejected` per table.
- **Normalization:** Written calendar dates (`YYYY-MM-DD`, no timezone shift). Generic drug names strip `[Brand]`, collapse spaces, lowercase, and unify per RxNorm code. Multi-unit LOINC codes in this dataset (`33914-3`, `1742-6`, `1920-8`, `6768-6`) are **relabelled** (factor `1.0`); for `10834-0` Globulin labelled `g/L`, values `< 10` are assumed mislabelled `g/dL` (factor `1.0`) and values `>= 10` are divided by `10` to `g/dL`. Exact numeric conversions (e.g., HbA1c `mmol/mol -> %`) handle other folders. Cleaning fails if any lab code keeps >1 unit. `STOP < START` (70 med rows) nullifies `STOP`; post-death rows are flagged.
- **Independent verification:** DuckDB SQL on `clean.*` is checked by pandas reading the **original CSVs directly**. Funnel breakdowns suppress counts and adjacent differences in `1..9`.
- **Privacy & date shifting:** Direct PII and quasi-identifiers (`SSN`, `DRIVERS`, `PASSPORT`, names, address, city/state/county/zip, lat/lon, birthplace, costs) are dropped. `PATIENT`, `ENCOUNTER`, and `PAYER` become HMAC-SHA256 pseudonyms via `PIPELINE_SALT` (auto-saved to gitignored `.env` if missing). Each patient's dates shift by one deterministic non-zero offset in `[-365, 365]` days without storing the offset. Ages (`age_at_first_metformin`, `age_at_start`, `age_at_obs`) are computed **before** shifting so leap-year boundaries cannot alter `age >= 18`.
- **Own feature (Privacy Leak Canary Scanner):** To catch accidental leaks of raw IDs or PII into exports/logs, `run_privacy_canary_scan()` scans all string columns in `research.duckdb` and files in `logs/` against in-memory raw IDs, SSNs, driver's licenses, passports, addresses, and full names, reporting only `{checks_run, leak_count, passed}`.

## Multi-Query Re-identification & Guard Limits
`GET /api/research-question` and `POST /api/count` share strict allowlisted filters (`extra="forbid"`, parameterized SQL), `k >= 10` suppression, uniform HTTP `403` refusals, and a persistent pairwise set-difference guard (`0 < |S \ P| < 10` or `0 < |P \ S| < 10` blocked in `api_state.sqlite`, failing closed after 500 sets). Passing `--reset-query-history` to `run.py --serve` **deletes `api_state.sqlite` and clears the differencing guard** — for fresh demos only, never in production.

**What our guard does not catch:**
- **Query-order dependence:** Narrower queries run first block later broader queries differing by `1..9` (so the demo runs `/api/research-question` first on a fresh history).
- **Multi-query reconstruction (`k >= 3`):** Queries with pairwise differences `>= 10` can still combine (`Q1 + Q2 - Q3`) to isolate one person.
- **Dynamic refreshes, side info & replicas:** Adding/removing one patient across reloads, external linkage, timing channels, and uncoordinated multi-instance deployments bypass a single-node SQLite ledger.

## Left Out & Why
- **Differential privacy (noise + $\varepsilon$ budget):** Left out to keep exact counts simple; required alongside RBAC/governance for production.
- **Auth, TLS, RBAC, and web UI:** Omitted to keep code minimal and easy to modify live.
- **Ontology/NLP expansion:** Diabetes uses SNOMED `44054006`; metformin matches normalized generic name containing `metformin`; brand stripping uses `[Bracket]` syntax; text code `5767-9` retains its two labels under `{nominal}`.
