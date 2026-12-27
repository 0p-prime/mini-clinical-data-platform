# AI Log (Real Mistakes & Changes Only)

This log records only actual mistakes caught during implementation/testing and design changes made during review.

## What AI Was Used For
- Profiling CSV schemas and edge cases using aggregate-only DuckDB queries.
- Drafting and iterating on ingestion, cleaning, query verification, pseudonymization/date shifting, FastAPI count API, tests, and documentation.

## Mistakes Caught and Fixed
1. **Multi-unit profiling blind spot (`CODE, DESCRIPTION` instead of `CODE` alone):**
   - Initial profiling grouped observations by `(CODE, DESCRIPTION)`, which hid 5 real multi-unit LOINC codes (`33914-3`, `1742-6`, `1920-8`, `6768-6`, `10834-0`) whose alternate units also had different description strings.
   - Running cleaning on the real dataset unexpectedly rejected **14,680 rows** as `incompatible_unit`, exposing the bug.
   - **Fix:** Re-profiled grouped by `CODE` only, added exact clinical conversions (`mL/min` -> `mL/min/{1.73_m2}`, `[iU]/L` -> `U/L`, `g/dL` -> `g/L`), and added `verify_single_unit_per_lab_code()` inside `clean_data()` so cleaning fails if any lab code keeps >1 unit. After the fix, `incompatible_unit` dropped from `14,680` to `0` (and `14,680` rows converted cleanly).

2. **DuckDB `read_csv` delimiter sniffing on malformed CSV rows:**
   - In `test_ingest_handles_malformed_csv_row_count`, a 2-column line (`broken,row`) caused DuckDB `read_csv(..., strict_mode=true)` to sniff the wrong delimiter and parse the entire comma-separated header as one column instead of raising.
   - **Fix:** Passed `delim=','`, `quote='"'`, and `escape='"'` explicitly and verified parsed column names against `expected_cols` before skipping the Python `csv.reader` fallback.

3. **Ambiguous SQL column reference in `_build_conversion_cases()`:**
   - Unqualified `obs_code`, `unit_alias`, and `value_num` collided with the joined canonical-units table in `_clean_observations()` (`BinderException`).
   - **Fix:** Qualified expressions with `o.` and replaced `.replace('v', ...)` with explicit `{v}` string formatting.

4. **DuckDB `UPDATE ... LIMIT 1` syntax in `tests/test_privacy.py`:**
   - Used unsupported `LIMIT 1` directly on an `UPDATE` statement when injecting a canary leak for the negative test.
   - **Fix:** Replaced with `WHERE patient_pid = (SELECT patient_pid FROM observations ORDER BY patient_pid LIMIT 1)`.

5. **Slow row-by-row `executemany()` inserts in `src/privacy.py`:**
   - Loading encounter/payer pseudonym maps and canary sets with `con.executemany(...)` made `privacy + export + canary scan` take **565.7s (9m46s)**.
   - **Fix:** Switched to `con.register()` with pandas DataFrames and `CREATE TEMP TABLE ... AS SELECT`, keeping explicit uniqueness/collision assertions. The **entire** end-to-end `run.py` pipeline (all 5 stages, 1.89M rows) now completes in **109.0s**.

## Changes Made During Plan Review
- **Pre-shift ages:** Computed `age_at_first_metformin`, `age_at_start`, and `age_at_obs` **before** date shifting so leap-year shifts cannot move a patient across the age-18 boundary.
- **Zero silent drops:** Logged every removed row (including exact duplicates) into `audit.rejected_rows` and asserted `raw - clean == clean_rejected` per table.
- **Truly independent verification:** Changed the second research-query check to read the **original CSVs** with pandas rather than querying `clean.*`.
- **Isolated API database:** Exported **only** the four private tables to standalone `research.duckdb`; `src/api.py` opens only that file read-only.
- **No counts or diffs in `1..9`:** Added secondary suppression in `safe_format_breakdown()` and switched API refusals to a uniform HTTP `403` message.
- **Unified persistent API guard:** Routed `GET /api/research-question` through the same under-10 and differencing checks as `POST /api/count`, persisted query history in `api_state.sqlite` across restarts, and ordered the demo to run the research question first on a fresh history.
- **Zero-config secret handling:** Generated `PIPELINE_SALT` into gitignored `.env` automatically when missing so one command runs on a fresh copy.
- **Explicit guard limits:** Documented query-order dependence and multi-query reconstruction limits in `DESIGN.md`.
- **Scope discipline:** Added no extra features beyond the approved plan (kept the approved privacy leak canary scanner tight and simple).
