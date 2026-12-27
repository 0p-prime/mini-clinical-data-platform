# Demo Script (3–5 minutes)

## 1. Run the Full Pipeline (Fresh Query History)
Note: the differencing guard is order-dependent, so start with a clean `api_state.sqlite` (`--reset-query-history`) and run the research question **first**.

```powershell
python run.py --data data/coherent-clinical-data-csv --serve --reset-query-history
```

Highlight from the terminal output:
1. All 4 CSVs ingested into `clinical_platform.duckdb` (`raw`, `clean`, `private`, `audit` schemas), zero silent drops (`raw - clean == clean_rejected`, including 1,249 exact duplicate observation rows logged with reason `exact_duplicate`).
2. Cleaning rules with rows affected: 371,210 medication timestamps normalized to written calendar dates, 63,828 `[Brand]` suffixes stripped, 70 `STOP < START` rows nullified, 27,443 real multi-unit rows **relabelled** (factor `1.0`, including `12,773` mislabelled `10834-0` Globulin rows `g/L -> g/dL`), **0** `incompatible_unit` rejects, **single unit per lab code = `True`**.
3. Research question answer: **`66`**, verified identically by independent pandas code reading the **original CSVs** (`methods_match=True`). Safe breakdown shows no counts or differences in `1..9`.
4. Privacy: auto-generated `PIPELINE_SALT` in `.env` (gitignored), pre-shift ages preserved across leap-year date shifting (`date_shift_invariant=True`), standalone `research.duckdb` exported with **only** private tables, privacy leak canary scan passed (`leak_count=0`).

## 2. Live API Demo (Second Terminal)
```powershell
# (1) Run the research question FIRST on a fresh query history -> 200, count=66
Invoke-RestMethod http://127.0.0.1:8000/api/research-question

# (2) Legitimate broader cohort (diabetes, 382 vs 66 -> diff >= 10) -> 200, count=382
Invoke-RestMethod -Method Post http://127.0.0.1:8000/api/count -ContentType "application/json" `
  -Body '{"condition_code":"44054006"}'

# (3) Rare/single-patient query (blindness due to T2D, <10) -> 403 uniform refusal
try {
  Invoke-RestMethod -Method Post http://127.0.0.1:8000/api/count -ContentType "application/json" `
    -Body '{"condition_code":"60951000119105"}'
} catch { Write-Host $_.Exception.Response.StatusCode.value__ $_.ErrorDetails.Message }

# (4) Differencing attack (HbA1c > 5.8% right after > 5.7%, diff in 1..9) -> 403 uniform refusal
try {
  Invoke-RestMethod -Method Post http://127.0.0.1:8000/api/count -ContentType "application/json" `
    -Body '{"condition_code":"44054006","drug_name":"metformin","min_age_at_first_drug":18,"lab_code":"4548-4","lab_op":"gt","lab_value":5.8,"after_first_drug":true}'
} catch { Write-Host $_.Exception.Response.StatusCode.value__ $_.ErrorDetails.Message }

# (5) SQL injection / unapproved filter -> 422 rejected by strict Pydantic schema
try {
  Invoke-RestMethod -Method Post http://127.0.0.1:8000/api/count -ContentType "application/json" `
    -Body '{"condition_code":"44054006","raw_sql":"1=1"}'
} catch { Write-Host $_.Exception.Response.StatusCode.value__ }
```
Optionally stop the server (`Ctrl+C`), restart **without** `--reset-query-history`, and repeat step (4) to prove the differencing block survives restarts via `api_state.sqlite`.

## 3. Show Bad Input Tests
```powershell
python -m pytest -v
```
Point out `tests/test_bad_inputs.py` verifying:
- Impossible date (`2020-02-30`) rejected with zero PII logged
- Malformed CSV row rejected while valid rows load
- Orphan patient records removed and logged across clinical tables
- Wrong unconvertible lab unit (`mg/dL` for HbA1c) rejected; `mmol/mol` converted
- Impossible HbA1c values (`-1.5%`, `40.0%`) rejected
- Exact duplicates logged in `audit.rejected_rows`
- Under-18, leap-year 18th birthday, same-day HbA1c, and exact `5.7%` boundary cases
- Single-patient (`<10`), differencing attack, SQL injection, and canary leak detection
