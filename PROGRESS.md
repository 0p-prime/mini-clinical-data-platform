# Progress

- [x] Phase 1: `PLAN.md`, `.gitignore`, git init (data profiled with aggregate-only stats; DuckDB installed)
- [x] Phase 2: Ingestion with rejected-row audit log (`src/config.py`, `src/ingest.py`, `tests/test_ingest.py`; 3/3 tests pass; fixed DuckDB delimiter sniffing bug on malformed rows)
- [x] Phase 3: Cleaning with rows affected per rule (`src/clean.py`, `tests/test_clean.py`; single-unit-per-lab-code check added; 5 real multi-unit LOINC codes converted, 0 `incompatible_unit` rejects, 1,249 exact dups logged, row balance verified)
- [x] Phase 4: Research query + independent pandas raw-CSV cross-check (`src/query.py`, `tests/test_query.py`; `66 == 66` match; safe breakdown hides counts and diffs in `1..9`)
- [x] Phase 5: Pseudonymization, pre-shift ages, date shifting, standalone `research.duckdb` export, and privacy canary scanner (`src/privacy.py`, `tests/test_privacy.py`; optimized `executemany` -> pandas DataFrame registration; 32/32 canary checks pass, 0 leaks)
- [x] Phase 6: FastAPI count API reading only `research.duckdb`, fixed filters, `k >= 10` refusal, persistent SQLite differencing guard (`src/api.py`, `tests/test_api.py`; uniform 403 refusal; `/api/research-question` shares exact same guard)
- [x] Phase 7: Bad input and security tests (`tests/test_bad_inputs.py`; full pytest suite 10/10 passing)
- [x] Phase 8: `run.py --data <folder>`, `requirements.txt`, `README.md`, one-page `DESIGN.md`, `AI_LOG.md`, `DEMO_SCRIPT.md` (end-to-end `run.py` passed in ~109s)
