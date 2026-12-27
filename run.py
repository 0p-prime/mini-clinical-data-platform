"""One-command runner for the Mini Clinical Data Platform pipeline.

Usage:
    python run.py --data data/coherent-clinical-data-csv
    python run.py --data /path/to/another-folder --serve
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import duckdb

from src.clean import clean_data, verify_single_unit_per_lab_code
from src.config import (
    DEFAULT_API_STATE_PATH,
    DEFAULT_DATA_DIR,
    DEFAULT_DB_PATH,
    DEFAULT_LOG_DIR,
    DEFAULT_OUTPUT_DIR,
    DEFAULT_RESEARCH_DB_PATH,
    DIABETES_SNOMED_CODE,
    HBA1C_LOINC_CODE,
    HBA1C_THRESHOLD,
    METFORMIN_KEYWORD,
    MIN_ADULT_AGE,
)
from src.ingest import ingest_data
from src.privacy import build_private_schema, export_research_db, run_privacy_canary_scan
from src.query import ALLOWED_COMPARISONS, ResearchQuerySpec, reconcile_research_query


def run_pipeline(
    data_dir: Path,
    db_path: Path = DEFAULT_DB_PATH,
    research_db_path: Path = DEFAULT_RESEARCH_DB_PATH,
    log_dir: Path = DEFAULT_LOG_DIR,
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    query_spec: ResearchQuerySpec | None = None,
) -> dict:
    """Execute ingestion, cleaning, query verification, pseudonymization, shifting, export, and canary scan."""
    data_dir = Path(data_dir)
    db_path = Path(db_path)
    research_db_path = Path(research_db_path)
    log_dir = Path(log_dir)
    output_dir = Path(output_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    print(f"[1/5] Ingesting CSVs from {data_dir} ...")
    con = duckdb.connect(str(db_path))
    try:
        ingest_summary = ingest_data(con, data_dir, log_dir=log_dir)
        for tbl, info in ingest_summary["tables"].items():
            print(f"      - {tbl}: input={info['input_rows']}, loaded={info['loaded_rows']}, rejected={info['rejected_rows']}")

        print("[2/5] Cleaning and normalizing ...")
        clean_summary = clean_data(con, log_dir=log_dir)
        multi_units = verify_single_unit_per_lab_code(con, "clean.observations")
        print(f"      - clean rejected (incl. exact dups): {clean_summary['clean_rejected_rows']}")
        print(f"      - single unit per lab code: {len(multi_units) == 0}")
        for r in clean_summary["rules"]:
            if r["rows_affected"] > 0:
                print(f"      - [{r['table']}] {r['rule']} ({r['action']}): {r['rows_affected']}")

        print("[3/5] Running research query + independent pandas raw-CSV verification ...")
        query_report = reconcile_research_query(con, data_dir, log_dir=log_dir, spec=query_spec)
        print(f"      - Answer: {query_report['display_answer']} (methods_match={query_report['methods_match']})")
        for step in query_report["safe_breakdown"]:
            print(f"      - {step['step']}: {step['display_count']} (change: {step['change_from_prev']})")

        print("[4/5] Pseudonymizing IDs, shifting dates (pre-shift ages preserved), and exporting research.duckdb ...")
        privacy_summary = build_private_schema(con)
        exported_path = export_research_db(con, research_db_path)
        if privacy_summary["salt_generated"]:
            print("      - Generated new PIPELINE_SALT and saved to .env (gitignored).")
        print(f"      - Date-shift invariance check: {privacy_summary['date_shift_invariant']}")
        print(f"      - Standalone private DB exported to: {exported_path.name}")

        print("[5/5] Running privacy leak canary scan on research.duckdb and logs/ ...")
        canary_result = run_privacy_canary_scan(con, exported_path, log_dir=log_dir)
        print(f"      - Canary checks={canary_result['checks_run']}, leaks={canary_result['leak_count']}, passed={canary_result['passed']}")
        if not canary_result["passed"]:
            raise RuntimeError("Privacy leak canary scan FAILED. Inspect pipeline logic before sharing outputs.")

        summary = {
            "ingest": ingest_summary,
            "clean": {
                "clean_row_counts": clean_summary["clean_row_counts"],
                "clean_rejected_rows": clean_summary["clean_rejected_rows"],
                "single_unit_per_lab_code": clean_summary["single_unit_per_lab_code"],
                "row_balance": clean_summary["row_balance"],
            },
            "research_query": query_report,
            "privacy": {
                "date_shift_invariant": privacy_summary["date_shift_invariant"],
                "private_row_counts": privacy_summary["private_row_counts"],
                "canary_scan": canary_result,
            },
        }
        (output_dir / "pipeline_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
        print(f"\nDone. Non-identifying summary saved to {output_dir / 'pipeline_summary.json'}.")
        return summary
    finally:
        con.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the Mini Clinical Data Platform pipeline.")
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA_DIR, help="Folder containing the 4 clinical CSV files.")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help="Pipeline DuckDB file (raw/clean/private/audit).")
    parser.add_argument("--research-db", type=Path, default=DEFAULT_RESEARCH_DB_PATH, help="Standalone private-only DuckDB for the API.")
    parser.add_argument("--logs", type=Path, default=DEFAULT_LOG_DIR, help="Directory for non-identifying audit logs.")
    parser.add_argument("--outputs", type=Path, default=DEFAULT_OUTPUT_DIR, help="Directory for non-identifying output summary.")
    parser.add_argument("--serve", action="store_true", help="Start the FastAPI count server after pipeline completes.")
    parser.add_argument("--reset-query-history", action="store_true", help="Clear api_state.sqlite before serving (demo use only).")
    parser.add_argument("--host", default="127.0.0.1", help="API host when using --serve.")
    parser.add_argument("--port", type=int, default=8000, help="API port when using --serve.")
    parser.add_argument("--diagnosis-code", default=DIABETES_SNOMED_CODE, help="SNOMED diagnosis code for the research query.")
    parser.add_argument("--drug-name", default=METFORMIN_KEYWORD, help="Generic drug keyword for the research query.")
    parser.add_argument("--lab-code", default=HBA1C_LOINC_CODE, help="LOINC lab code for the research query.")
    parser.add_argument("--comparison", choices=sorted(ALLOWED_COMPARISONS.keys()), default="gt", help="Lab comparison operator.")
    parser.add_argument("--threshold", type=float, default=HBA1C_THRESHOLD, help="Numeric lab threshold.")
    parser.add_argument("--min-age", type=int, default=MIN_ADULT_AGE, help="Minimum age at first drug start.")
    args = parser.parse_args()

    spec = ResearchQuerySpec(
        diagnosis_code=args.diagnosis_code,
        drug_name=args.drug_name,
        lab_code=args.lab_code,
        comparison=args.comparison,
        threshold=args.threshold,
        min_age=args.min_age,
    )
    run_pipeline(
        data_dir=args.data,
        db_path=args.db,
        research_db_path=args.research_db,
        log_dir=args.logs,
        output_dir=args.outputs,
        query_spec=spec,
    )

    if args.serve:
        import uvicorn

        state_path = DEFAULT_API_STATE_PATH
        if args.reset_query_history and state_path.exists():
            state_path.unlink()
        os.environ["RESEARCH_DB_PATH"] = str(args.research_db.resolve())
        os.environ["API_STATE_DB_PATH"] = str(state_path.resolve())
        print(f"Starting FastAPI server on http://{args.host}:{args.port} (backed by {args.research_db.name}) ...")
        uvicorn.run("src.api:app", host=args.host, port=args.port, reload=False)


if __name__ == "__main__":
    main()
