# AI Log (Real Mistakes & Changes Only)

This log records only actual mistakes caught during implementation/testing and design changes made during review.

## What AI Was Used For
- Profiling CSV schemas and edge cases using aggregate-only DuckDB queries.
- Drafting and iterating on ingestion, cleaning, query verification, pseudonymization/date shifting, FastAPI count API, tests, and documentation.

## Mistakes Caught and Fixed
1. **Multi-unit profiling blind spot (`CODE, DESCRIPTION` instead of `CODE` alone):**
   - Initial profiling grouped observations by `(CODE, DESCRIPTION)`, which hid 5 real multi-unit LOINC codes (`33914-3`, `1742-6`, `1920-8`, `6768-6`, `10834-0`) whose alternate units also had different description strings.
   - Cleaning on the real dataset rejected **14,680 rows** as `incompatible_unit`, exposing the bug.
   - **Fix:** Re-profiled grouped by `CODE` only, added rules for those 5 codes, and added `verify_single_unit_per_lab_code()` inside `clean_data()`. `incompatible_unit` dropped from `14,680` to `0`.

2. **Globulin (`10834-0`) 10× unit-scaling bug caught during audit:**
   - The first fix above multiplied the `10` rows labelled `g/dL` (`2.4–4.0`) by `10.0` to match the `12,773` modal rows labelled `g/L` (`2.0–3.5`), producing `24.0–40.0` alongside `2.0–3.5`.
   - Normal adult serum globulin is `2.0–3.5 g/dL`; Synthea mislabelled `12,773` `g/dL` rows as `g/L`.
   - **Fix:** Set `CANONICAL_UNITS["10834-0"] = "g/dL"`. Initially relabelled all `10834-0` `g/L` rows with factor `1.0`; then refined so values `< 10` are assumed mislabelled `g/dL` (factor `1.0`) while values `>= 10` divide by `10` to handle valid `g/L` rows in other folders (tested with `3.0 g/L -> 3.0 g/dL` and `30 g/L -> 3.0 g/dL`). Updated the rule description and docs to distinguish relabelling from numeric conversion.

3. **DuckDB `read_csv` delimiter sniffing on malformed CSV rows:**
   - In `test_ingest_handles_malformed_csv_row_count`, a 2-column line (`broken,row`) caused DuckDB `read_csv(..., strict_mode=true)` to sniff the wrong delimiter and parse the entire comma-separated header as one column instead of raising.
   - **Fix:** Passed `delim=','`, `quote='"'`, and `escape='"'` explicitly and checked parsed columns against `expected_cols` before skipping the Python `csv.reader` fallback.

4. **Ambiguous SQL column reference in `_build_conversion_cases()`:**
   - Unqualified `obs_code`, `unit_alias`, and `value_num` collided with the joined canonical-units table in `_clean_observations()` (`BinderException`).
   - **Fix:** Qualified expressions with `o.` and replaced `.replace('v', ...)` with explicit `{v}` formatting.

5. **DuckDB `UPDATE ... LIMIT 1` syntax in `tests/test_privacy.py`:**
   - Caught during review right after writing the test; DuckDB does not support `LIMIT` directly on `UPDATE`.
   - **Fix:** Replaced with `WHERE patient_pid = (SELECT patient_pid FROM observations ORDER BY patient_pid LIMIT 1)`.

6. **Slow row-by-row `executemany()` inserts in `src/privacy.py`:**
   - Loading encounter/payer pseudonym maps and canary sets with `con.executemany(...)` made `privacy + export + canary scan` take **565.7s (9m46s)**.
   - **Fix:** Switched to `con.register()` with pandas DataFrames and `CREATE TEMP TABLE ... AS SELECT`, keeping uniqueness/collision assertions. The full end-to-end `run.py` pipeline (1.89M rows) then completed in **109.0s**.

7. **Audit gaps found after Phase 8:**
   - `DESIGN.md` omitted that `--reset-query-history` clears the differencing guard (`api_state.sqlite`), and loosely called relabelled units "exact clinical conversions."
   - `tests/test_bad_inputs.py` inserted a `STOP < START` medication row without asserting `stop_before_start_flag`.
   - **Fix:** Updated `DESIGN.md`, `DEMO_SCRIPT.md`, and added the assertion in `tests/test_bad_inputs.py`.

## Changes Made During Plan Review
- **Pre-shift ages:** Computed `age_at_first_metformin`, `age_at_start`, and `age_at_obs` **before** date shifting so leap-year shifts cannot move a patient across the age-18 boundary.
- **Zero silent drops:** Logged every removed row (including exact duplicates) into `audit.rejected_rows` and asserted `raw - clean == clean_rejected` per table.
- **Truly independent verification:** Changed the second research-query check to read the **original CSVs** with pandas rather than querying `clean.*`.
- **Isolated API database:** Exported **only** the four private tables to standalone `research.duckdb`; `src/api.py` opens only that file read-only.
- **No counts or diffs in `1..9`:** Added secondary suppression in `safe_format_breakdown()` and switched API refusals to a uniform HTTP `403` message.
- **Unified persistent API guard:** Routed `GET /api/research-question` through the same under-10 and differencing checks as `POST /api/count`, persisted query history in `api_state.sqlite` across restarts, and ordered the demo to run the research question first on a fresh history.
- **Zero-config secret handling:** Generated `PIPELINE_SALT` into gitignored `.env` automatically when missing so one command runs on a fresh copy.
- **Explicit guard limits:** Documented query-order dependence, multi-query reconstruction limits, and `--reset-query-history` in `DESIGN.md`.
- **Scope discipline:** Added no extra features beyond the approved plan.
