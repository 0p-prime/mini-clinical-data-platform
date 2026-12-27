# Design — Mini Clinical Data Platform (Problem 3)

## Architecture
A single command (`python run.py --data <folder>`) runs five stages inside `clinical_platform.duckdb` (`raw`, `clean`, `private`, `audit` schemas), exports **only** the four private tables to a standalone `research.duckdb`, and starts a FastAPI count API that opens **only** `research.duckdb` read-only (`api_state.sqlite` stores query history across restarts).

```text
Raw CSVs -> raw.* (validate, log rejects) -> clean.* (normalize, dedup, unit unify)
         -> private.* (HMAC IDs, pre-shift ages, day-shifted dates) -> research.duckdb -> FastAPI + api_state.sqlite
```

## Key Decisions
- **Zero silent drops:** Invalid CSV rows, bad dates, non-numeric values, exact duplicates, orphans, pre-birth events, incompatible units, and impossible values (e.g., HbA1c `<= 0` or `> 30%`) are all recorded in `audit.rejected_rows` and `logs/rejected_rows.csv` with technical reasons and zero PII. `clean_data()` asserts `raw - clean == clean_rejected` per table.
- **Normalization:** Calendar dates are extracted directly as written (`YYYY-MM-DD`, no timezone shifting). Generic drug names strip `[Brand]` brackets, collapse whitespace, lowercase, and unify per RxNorm code. Multi-unit LOINC codes found during cleaning (`33914-3`, `1742-6`, `1920-8`, `6768-6`, `10834-0`, plus `4548-4` `mmol/mol`) use exact clinical conversions; cleaning fails if any lab code keeps >1 unit. `STOP < START` (70 medication rows) nullifies `STOP` while preserving valid `START`; post-death rows are flagged (death-certificate/summary codes distinguished from clinical rows).
- **Independent verification:** DuckDB SQL on `clean.*` is cross-checked by a separate pandas implementation reading the **original CSVs directly**. Funnel breakdowns suppress any count or adjacent difference in `1..9`.
- **Privacy & date shifting:** Direct PII and quasi-identifiers (`SSN`, `DRIVERS`, `PASSPORT`, names, address, city/state/county/zip, lat/lon, birthplace, costs) are dropped. `PATIENT`, `ENCOUNTER`, and `PAYER` become stable `HMAC-SHA256` pseudonyms using `PIPELINE_SALT` (auto-generated into gitignored `.env` if missing). Each patient's dates shift by one deterministic non-zero offset in `[-365, 365]` days without storing the offset. Exact ages (`age_at_first_metformin`, `age_at_start`, `age_at_obs`) are computed **before** shifting so leap-year boundaries cannot alter `age >= 18` eligibility.
- **Own feature (Privacy Leak Canary Scanner):** LLM-assisted pipelines easily leak a raw UUID or SSN into a free-text field or log. After export, `run_privacy_canary_scan()` checks every string column in `research.duckdb` and every file in `logs/` against in-memory raw IDs, SSNs, driver's licenses, passports, addresses, and full names, reporting only `{checks_run, leak_count, passed}`.

## Multi-Query Re-identification & Limits of Our Guard
`GET /api/research-question` and `POST /api/count` share the same fixed-filter validator (`extra="forbid"`, parameterized SQL), `k >= 10` suppression, uniform HTTP `403` refusal (never revealing `0..9` or difference sizes), and persistent pairwise set-difference guard (`0 < |S \ P| < 10` or `0 < |P \ S| < 10` blocked in `api_state.sqlite`, failing closed after 500 distinct sets).

How several queries can still reveal one person, and **what our guard does not catch**:
- **Query-order dependence:** Running a narrower cohort first blocks a later broader query differing by `1..9` (so the demo runs `/api/research-question` first on a fresh history).
- **Multi-query linear reconstruction (`k >= 3`):** Queries whose pairwise differences are all `>= 10` can still combine (`Q1 + Q2 - Q3`) to isolate one individual (Dinur–Nissim style reconstruction).
- **Cross-refresh differencing & side info:** Adding/removing one patient between snapshots, external linkage datasets, or timing side channels bypass pairwise static checks.
- **Single-node ledger:** `api_state.sqlite` does not synchronize across horizontally scaled API replicas.

## What Was Left Out & Why
- **Formal Differential Privacy (calibrated noise + per-epoch $\varepsilon$ budget):** Out of scope to keep exact research counts simple; recommended alongside centralized governance for production.
- **Authentication, TLS, RBAC, and web UI:** Omitted to keep code minimal, auditable, and easy to modify live.
- **Ontology expansion & NLP:** Diabetes uses SNOMED `44054006` per spec; metformin matches normalized generic name containing `metformin`; brand stripping relies on `[Bracket]` syntax; text code `5767-9` retains its two source labels under `{nominal}`.
