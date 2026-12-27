# Progress

- [x] Phase 1: `PLAN.md`, `.gitignore`, git init (data profiled with aggregate-only stats; DuckDB installed)
- [x] Phase 2: Ingestion with rejected-row audit log (`src/config.py`, `src/ingest.py`, `tests/test_ingest.py`; 3/3 tests pass; 1,891,032 real rows ingested in ~13s with 0 parse/date rejects; fixed DuckDB delimiter sniffing bug on malformed CSV rows)
- [ ] Phase 3: Cleaning with rows affected per rule
- [ ] Phase 4: Research query + independent second method cross-check
- [ ] Phase 5: Pseudonymization, date shifting, and privacy canary scanner
- [ ] Phase 6: FastAPI count API (fixed filters, refuse < 10, differencing guard)
- [ ] Phase 7: Bad input and security tests
- [ ] Phase 8: `run.py`, `requirements.txt`, `README.md`, `DESIGN.md`, `AI_LOG.md`, `DEMO_SCRIPT.md`
