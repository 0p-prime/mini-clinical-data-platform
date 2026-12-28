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

8. **Bugs caught by `harden` branch stress tests (5 modified copies outside the repo):**
   - **Malformed large CSV hang:** Scenario D triggered `_load_csv_python_fallback()` with `con.executemany()`, hanging past 300s on ~200k observation rows. **Fix:** Switched fallback inserts to batched pandas DataFrame registration (`25k`/`10k` batches) in `src/ingest.py`.
   - **Optional blank units on text codes:** Scenario C blanked optional `UNITS` on `TYPE='text'` rows, and `verify_single_unit_per_lab_code()` falsely failed on `{nominal}` vs `NULL`. **Fix:** Scoped the single-unit check to `value_type = 'numeric'`.
   - **Malformed row crash in pandas cross-check:** Scenario D added a 28-column row to `patients.csv`, causing `pd.read_csv()` in `src/query.py` to crash with `ParserError`. **Fix:** Added `_read_strict_csv_df()` falling back to exact column-count filtering with `csv.reader`.
   - **Modal unit flip on small subset:** In Scenario E (`305` patients), `mL/min` outnumbered `mL/min/{1.73_m2}` on `33914-3`, so the modal unit picked `mL/min` and falsely rejected `2,520` relabelled rows. **Fix:** Pinned `33914-3`, `1742-6`, `1920-8`, and `6768-6` in `CANONICAL_UNITS`; Scenario E false rejects dropped from `2,520` to `0`.

9. **Known-total complement leak (`harden` item 2):**
   - Checked whether subtracting an API count from the known total `N` could expose `1–9` patients: none of the single-column lab/condition counts in the Coherent Data Set fell in `[N-9, N-1]`, but the API previously allowed such counts (e.g., `17` F out of `20` total patients exposes `3` M).
   - **Fix:** Added `0 < (total_patients - count) < self.min_cohort` refusal inside `PersistentPrivacyGuard` (uniform HTTP `403`, before `exact_replay`). This caught `test_bad_inputs.py` returning `12` of `15` total patients (`15 - 12 = 3`), so 10 non-qualifying background patients were added to that fixture (`25` total).

10. **Parameterized research query (`harden` item 3):**
    - Generalized `src/query.py`, `src/api.py`, and `run.py` with `ResearchQuerySpec` (diagnosis code, drug name, lab code, comparison, threshold, min age), using pre-shift `age_at_start` for non-metformin drugs and shared unit normalization in pandas. One test key in `tests/test_query.py` failed after generalizing the funnel step label (`"4548-4 > 5.7 %..."`) and was updated. All 5 real-dataset checks matched across DuckDB `clean`, `research.duckdb`, and pandas raw-CSV.
    - Noted a minor Windows cleanup quirk when running inline tests (`with sqlite3.connect(...)` does not close the handle immediately on Windows until GC, triggering `WinError 32` in `TemporaryDirectory` exit).

11. **Refusal audit rows rolled back and SQLite handles left open (found in a code review with Claude):**
    - In `src/api.py`, `evaluate_and_record()` called `_log_audit()` and immediately raised `HTTPException(403)` inside `with self._connect() as conn:`. Because `sqlite3.Connection.__exit__()` rolls back on exceptions and never closes the connection, refusal rows were lost and handles leaked.
    - **Fix:** Added `conn.commit()` at the end of `_log_audit()`, wrapped connections with `with closing(self._connect()) as conn, conn:` (keeping `self._lock` in `evaluate_and_record()`), and added `test_refused_query_persists_in_api_audit_log` in `tests/test_api.py`.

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
- Asked Codex to recount using only the PDF and CSVs, in a separate folder. It also got 66.- Used Antigravity to redesign the dashboard and add a read-only pipeline summary endpoint.
