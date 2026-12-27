"""Phase 2: Ingest the four clinical CSV files into DuckDB raw schema with a rejected-row log."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd

from src.config import REQUIRED_COLUMNS

# Matches YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS(Z|+-HH:MM)? strictly.
ISO_DATE_PREFIX_REGEX = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}([T ][0-9]{2}:[0-9]{2}:[0-9]{2}(Z|[+-][0-9]{2}:[0-9]{2})?)?$"


def _sql_quote_str(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _is_valid_date_sql(col: str) -> str:
    """SQL boolean expression verifying non-blank value is a real ISO calendar date/timestamp."""
    trimmed = f"trim(\"{col}\")"
    return (
        f"(regexp_matches({trimmed}, '{ISO_DATE_PREFIX_REGEX}') "
        f"AND TRY_CAST(substr({trimmed}, 1, 10) AS DATE) IS NOT NULL)"
    )


def _is_blank_sql(col: str) -> str:
    return f"(\"{col}\" IS NULL OR trim(\"{col}\") = '')"


def _ensure_audit_table(con: duckdb.DuckDBPyConnection) -> None:
    con.execute("CREATE SCHEMA IF NOT EXISTS raw")
    con.execute("CREATE SCHEMA IF NOT EXISTS audit")
    con.execute("DROP TABLE IF EXISTS audit.rejected_rows")
    con.execute(
        """
        CREATE TABLE audit.rejected_rows (
            stage VARCHAR,
            source_file VARCHAR,
            source_row BIGINT,
            reason VARCHAR,
            detail VARCHAR
        )
        """
    )


def _record_rejects(
    con: duckdb.DuckDBPyConnection,
    stage: str,
    source_file: str,
    stage_table: str,
    condition_sql: str,
    reason: str,
    detail: str,
) -> int:
    count = con.execute(
        f"SELECT COUNT(*) FROM {stage_table} WHERE _rejected_reason IS NULL AND ({condition_sql})"
    ).fetchone()[0]
    if count > 0:
        con.execute(
            """
            INSERT INTO audit.rejected_rows (stage, source_file, source_row, reason, detail)
            SELECT ?, ?, _source_row, ?, ?
            FROM """ + stage_table + f" WHERE _rejected_reason IS NULL AND ({condition_sql})",
            [stage, source_file, reason, detail],
        )
        con.execute(
            f"UPDATE {stage_table} SET _rejected_reason = ? WHERE _rejected_reason IS NULL AND ({condition_sql})",
            [reason],
        )
    return int(count)


def _read_csv_with_rejects(
    con: duckdb.DuckDBPyConnection,
    table_name: str,
    csv_path: Path,
    expected_cols: list[str],
) -> tuple[str, int]:
    """Load CSV into a temp staging table as VARCHAR, capturing malformed CSV rows safely."""
    stage_table = f"_stage_{table_name}"
    source_file = csv_path.name
    path_sql = _sql_quote_str(str(csv_path.resolve()))

    # Verify header before loading to catch missing/renamed columns immediately.
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.reader(fh)
        header = next(reader, None)
    if header is None:
        raise ValueError(f"{source_file} is empty (missing header row).")
    header_clean = [h.strip() for h in header]
    missing = [c for c in expected_cols if c not in header_clean]
    if missing:
        raise ValueError(f"{source_file} is missing required columns: {missing}")

    con.execute(f"DROP TABLE IF EXISTS {stage_table}")
    csv_reject_count = 0

    try:
        con.execute(
            f"""
            CREATE TEMP TABLE {stage_table} AS
            SELECT
                row_number() OVER () AS _source_row,
                CAST(NULL AS VARCHAR) AS _rejected_reason,
                *
            FROM read_csv(
                {path_sql},
                header=true,
                delim=',',
                quote='"',
                escape='"',
                all_varchar=true,
                ignore_errors=false,
                strict_mode=true
            )
            """
        )
        loaded_cols = {r[0] for r in con.execute(f"DESCRIBE {stage_table}").fetchall()}
        if not set(expected_cols).issubset(loaded_cols):
            raise ValueError(f"Parsed columns did not match expected schema for {source_file}")
    except (duckdb.Error, ValueError):
        # Fallback for malformed CSV lines (e.g., bad column count or unclosed quote):
        # stream with Python csv.reader to keep valid rows and log exact bad line numbers without PII.
        csv_reject_count = _load_csv_python_fallback(
            con, stage_table, source_file, csv_path, expected_cols, header_clean
        )

    return stage_table, csv_reject_count


def _load_csv_python_fallback(
    con: duckdb.DuckDBPyConnection,
    stage_table: str,
    source_file: str,
    csv_path: Path,
    expected_cols: list[str],
    header: list[str],
) -> int:
    col_defs = ", ".join(f'"{c}" VARCHAR' for c in expected_cols)
    con.execute(f"DROP TABLE IF EXISTS {stage_table}")
    con.execute(
        f"CREATE TEMP TABLE {stage_table} (_source_row BIGINT, _rejected_reason VARCHAR, {col_defs})"
    )
    col_idx = [header.index(c) for c in expected_cols]
    expected_len = len(header)
    col_names = ["_source_row", "_rejected_reason", *expected_cols]

    valid_batch: list[tuple[Any, ...]] = []
    reject_batch: list[tuple[str, str, int, str, str]] = []
    reject_count = 0

    def _flush_valid() -> None:
        if not valid_batch:
            return
        df = pd.DataFrame(valid_batch, columns=col_names)
        con.register("_df_ingest_batch", df)
        try:
            select_cols = ", ".join(
                ["CAST(_source_row AS BIGINT)", "CAST(_rejected_reason AS VARCHAR)"]
                + [f'CAST("{c}" AS VARCHAR)' for c in expected_cols]
            )
            con.execute(f"INSERT INTO {stage_table} SELECT {select_cols} FROM _df_ingest_batch")
        finally:
            con.unregister("_df_ingest_batch")
        valid_batch.clear()

    def _flush_rejects() -> None:
        if not reject_batch:
            return
        df = pd.DataFrame(reject_batch, columns=["stage", "source_file", "source_row", "reason", "detail"])
        con.register("_df_reject_batch", df)
        try:
            con.execute(
                "INSERT INTO audit.rejected_rows SELECT stage, source_file, CAST(source_row AS BIGINT), reason, detail FROM _df_reject_batch"
            )
        finally:
            con.unregister("_df_reject_batch")
        reject_batch.clear()

    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.reader(fh)
        next(reader)  # skip header
        for row_num, row in enumerate(reader, start=1):
            if len(row) != expected_len:
                reject_count += 1
                reject_batch.append(
                    ("ingest", source_file, row_num, "malformed_csv_row", f"expected_cols={expected_len},actual_cols={len(row)}")
                )
            else:
                values = [row[i] if row[i] != "" else None for i in col_idx]
                valid_batch.append((row_num, None, *values))
            if len(valid_batch) >= 25000:
                _flush_valid()
            if len(reject_batch) >= 10000:
                _flush_rejects()

    _flush_valid()
    _flush_rejects()
    return reject_count


def ingest_data(
    con: duckdb.DuckDBPyConnection,
    data_dir: Path,
    log_dir: Path | None = None,
) -> dict[str, Any]:
    """Load all four CSV files into raw.* and record every rejected row in audit.rejected_rows."""
    data_dir = Path(data_dir)
    if not data_dir.is_dir():
        raise FileNotFoundError(f"Data directory not found: {data_dir}")

    _ensure_audit_table(con)
    summary: dict[str, Any] = {"data_dir": str(data_dir.name), "tables": {}, "total_rejected": 0}

    for table_name, cols in REQUIRED_COLUMNS.items():
        csv_path = data_dir / f"{table_name}.csv"
        if not csv_path.is_file():
            raise FileNotFoundError(f"Missing required CSV file: {csv_path}")

        stage_table, csv_rejects = _read_csv_with_rejects(con, table_name, csv_path, cols)
        parsed_rows = con.execute(f"SELECT COUNT(*) FROM {stage_table}").fetchone()[0]
        total_input_rows = int(parsed_rows) + csv_rejects
        reasons: dict[str, int] = {}
        if csv_rejects > 0:
            reasons["malformed_csv_row"] = csv_rejects

        # Apply strict row-level ingestion validation rules per table.
        if table_name == "patients":
            checks = [
                (_is_blank_sql("Id"), "missing_patient_id", "column=Id"),
                (_is_blank_sql("BIRTHDATE") + f" OR NOT {_is_valid_date_sql('BIRTHDATE')}", "invalid_birthdate", "column=BIRTHDATE"),
                (f"NOT {_is_blank_sql('DEATHDATE')} AND NOT {_is_valid_date_sql('DEATHDATE')}", "invalid_deathdate", "column=DEATHDATE"),
                (
                    f"NOT {_is_blank_sql('DEATHDATE')} AND substr(trim(\"DEATHDATE\"),1,10) < substr(trim(\"BIRTHDATE\"),1,10)",
                    "death_before_birth",
                    "DEATHDATE<BIRTHDATE",
                ),
            ]
        elif table_name in ("conditions", "medications"):
            checks = [
                (_is_blank_sql("PATIENT"), "missing_patient_id", "column=PATIENT"),
                (_is_blank_sql("CODE"), "missing_code", "column=CODE"),
                (_is_blank_sql("START") + f" OR NOT {_is_valid_date_sql('START')}", "invalid_start_date", "column=START"),
                (f"NOT {_is_blank_sql('STOP')} AND NOT {_is_valid_date_sql('STOP')}", "invalid_stop_date", "column=STOP"),
            ]
        else:  # observations
            checks = [
                (_is_blank_sql("PATIENT"), "missing_patient_id", "column=PATIENT"),
                (_is_blank_sql("CODE"), "missing_code", "column=CODE"),
                (_is_blank_sql("DATE") + f" OR NOT {_is_valid_date_sql('DATE')}", "invalid_date", "column=DATE"),
                (_is_blank_sql("VALUE"), "missing_value", "column=VALUE"),
                (
                    "(lower(trim(coalesce(\"TYPE\", ''))) = 'numeric' AND "
                    "(TRY_CAST(trim(\"VALUE\") AS DOUBLE) IS NULL OR NOT isfinite(TRY_CAST(trim(\"VALUE\") AS DOUBLE))))",
                    "non_numeric_value",
                    "column=VALUE,TYPE=numeric",
                ),
            ]

        for cond_sql, reason, detail in checks:
            n = _record_rejects(con, "ingest", csv_path.name, stage_table, cond_sql, reason, detail)
            if n > 0:
                reasons[reason] = reasons.get(reason, 0) + n

        col_list_sql = ", ".join(f'"{c}"' for c in cols)
        con.execute(f"DROP TABLE IF EXISTS raw.{table_name}")
        con.execute(
            f"""
            CREATE TABLE raw.{table_name} AS
            SELECT _source_row, {col_list_sql}
            FROM {stage_table}
            WHERE _rejected_reason IS NULL
            ORDER BY _source_row
            """
        )
        con.execute(f"DROP TABLE IF EXISTS {stage_table}")

        kept = int(con.execute(f"SELECT COUNT(*) FROM raw.{table_name}").fetchone()[0])
        rejected = sum(reasons.values())
        summary["tables"][table_name] = {
            "input_rows": total_input_rows,
            "loaded_rows": kept,
            "rejected_rows": rejected,
            "reasons": reasons,
        }
        summary["total_rejected"] += rejected

    if log_dir is not None:
        write_rejected_log(con, Path(log_dir), summary)

    return summary


def write_rejected_log(
    con: duckdb.DuckDBPyConnection,
    log_dir: Path,
    ingest_summary: dict[str, Any] | None = None,
) -> Path:
    """Export audit.rejected_rows (contains zero PII) to CSV and optional summary JSON."""
    log_dir.mkdir(parents=True, exist_ok=True)
    out_csv = log_dir / "rejected_rows.csv"
    rows = con.execute(
        "SELECT stage, source_file, source_row, reason, detail "
        "FROM audit.rejected_rows ORDER BY stage, source_file, source_row"
    ).fetchall()
    with out_csv.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["stage", "source_file", "source_row", "reason", "detail"])
        writer.writerows(rows)

    if ingest_summary is not None:
        summary_path = log_dir / "ingest_summary.json"
        summary_path.write_text(json.dumps(ingest_summary, indent=2), encoding="utf-8")

    return out_csv
