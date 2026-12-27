"""Phase 4: Answer the research question in DuckDB SQL and cross-check directly from raw CSVs with pandas."""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd

from src.config import (
    DIABETES_SNOMED_CODE,
    HBA1C_LOINC_CODE,
    HBA1C_THRESHOLD,
    METFORMIN_KEYWORD,
    MIN_ADULT_AGE,
    MIN_COHORT_SIZE,
)

BRAND_BRACKET_RE = re.compile(r"\s*\[[^\]]*\]")
MULTISPACE_RE = re.compile(r"\s+")


def safe_display_count(count: int) -> str:
    """Format a count for public output without revealing values between 1 and 9."""
    if 1 <= count < MIN_COHORT_SIZE:
        return f"<{MIN_COHORT_SIZE}"
    return str(count)


def safe_format_breakdown(steps: list[tuple[str, int]]) -> list[dict[str, Any]]:
    """Format funnel breakdown rows without revealing any count or difference between 1 and 9."""
    formatted: list[dict[str, Any]] = []
    shown_values: list[int] = []

    for label, raw_count in steps:
        if 1 <= raw_count < MIN_COHORT_SIZE:
            formatted.append({"step": label, "display_count": f"<{MIN_COHORT_SIZE}", "change_from_prev": "suppressed", "suppressed": True})
            continue

        # Secondary suppression: prevent revealing any difference in [1, 9] against a previously shown count.
        if any(1 <= abs(prev - raw_count) < MIN_COHORT_SIZE for prev in shown_values):
            formatted.append({"step": label, "display_count": "suppressed", "change_from_prev": "suppressed", "suppressed": True})
            continue

        if not shown_values:
            change: str = "-"
        else:
            diff = raw_count - shown_values[-1]
            change = str(diff) if (diff == 0 or abs(diff) >= MIN_COHORT_SIZE) else "suppressed"

        shown_values.append(raw_count)
        formatted.append({"step": label, "display_count": str(raw_count), "change_from_prev": change, "suppressed": False})

    return formatted


def run_research_query_duckdb(
    con: duckdb.DuckDBPyConnection,
    schema: str = "clean",
    *,
    patient_table: str = "patients",
    condition_table: str = "conditions",
    medication_table: str = "medications",
    observation_table: str = "observations",
) -> dict[str, Any]:
    """Compute the research question answer and funnel steps using DuckDB SQL.

    On `private` schema (or standalone `research.duckdb`), uses pre-shift `age_at_first_metformin`
    so leap-year date shifts cannot alter the >= 18 age boundary.
    """
    prefix = f"{schema}." if schema else ""
    p_tbl = f"{prefix}{patient_table}"
    c_tbl = f"{prefix}{condition_table}"
    m_tbl = f"{prefix}{medication_table}"
    o_tbl = f"{prefix}{observation_table}"

    p_cols = {r[0] for r in con.execute(f"DESCRIBE {p_tbl}").fetchall()}
    has_preshift_age = "age_at_first_metformin" in p_cols
    pid_col = "patient_pid" if "patient_pid" in p_cols else "patient_id"

    if has_preshift_age:
        age_filter_sql = f"p.age_at_first_metformin >= {MIN_ADULT_AGE}"
    else:
        age_filter_sql = f"""
            (
                year(fm.first_metformin_date) - year(p.birthdate)
                - CASE
                    WHEN (month(fm.first_metformin_date), day(fm.first_metformin_date))
                         < (month(p.birthdate), day(p.birthdate))
                    THEN 1 ELSE 0
                  END
            ) >= {MIN_ADULT_AGE}
        """

    sql = f"""
        WITH diabetes AS (
            SELECT DISTINCT {pid_col} AS pid
            FROM {c_tbl}
            WHERE code = ?
        ),
        first_met AS (
            SELECT
                {pid_col} AS pid,
                MIN(start_date) AS first_metformin_date
            FROM {m_tbl}
            WHERE lower(generic_drug_name) LIKE ?
            GROUP BY 1
        ),
        diab_and_met AS (
            SELECT d.pid, fm.first_metformin_date
            FROM diabetes d
            JOIN first_met fm ON fm.pid = d.pid
        ),
        adults AS (
            SELECT fm.pid, fm.first_metformin_date
            FROM diab_and_met fm
            JOIN {p_tbl} p ON p.{pid_col} = fm.pid
            WHERE {age_filter_sql}
        ),
        with_high_hba1c AS (
            SELECT DISTINCT a.pid
            FROM adults a
            JOIN {o_tbl} o ON o.{pid_col} = a.pid
            WHERE o.code = ?
              AND o.value_type = 'numeric'
              AND o.unit = '%'
              AND o.obs_date > a.first_metformin_date
              AND o.value_num > ?
        )
        SELECT
            (SELECT COUNT(*) FROM {p_tbl}) AS total_patients,
            (SELECT COUNT(*) FROM diabetes) AS diabetes_patients,
            (SELECT COUNT(*) FROM diab_and_met) AS diabetes_and_metformin,
            (SELECT COUNT(*) FROM adults) AS adults_at_first_metformin,
            (SELECT COUNT(*) FROM with_high_hba1c) AS final_answer
    """
    row = con.execute(
        sql,
        [DIABETES_SNOMED_CODE, f"%{METFORMIN_KEYWORD}%", HBA1C_LOINC_CODE, HBA1C_THRESHOLD],
    ).fetchone()

    steps = [
        ("All patients", int(row[0])),
        ("Type 2 diabetes (SNOMED 44054006)", int(row[1])),
        ("Diabetes + metformin", int(row[2])),
        ("Age >= 18 at first metformin", int(row[3])),
        ("HbA1c > 5.7% after first metformin date", int(row[4])),
    ]
    return {
        "method": f"duckdb:{schema or 'default'}",
        "answer": int(row[4]),
        "display_answer": safe_display_count(int(row[4])),
        "raw_steps": steps,
        "safe_breakdown": safe_format_breakdown(steps),
    }


def _normalize_generic_name_py(text: str) -> str:
    no_brand = BRAND_BRACKET_RE.sub("", text or "")
    return MULTISPACE_RE.sub(" ", no_brand).strip().lower()


def _parse_iso_calendar_dates(series: pd.Series) -> pd.Series:
    prefix = series.str.strip().str.slice(0, 10)
    return pd.to_datetime(prefix, format="%Y-%m-%d", errors="coerce")


def _age_at_date(birth: pd.Timestamp, event: pd.Timestamp) -> int:
    return event.year - birth.year - ((event.month, event.day) < (birth.month, birth.day))


def _read_strict_csv_df(path: Path, usecols: list[str] | None = None) -> pd.DataFrame:
    """Read CSV strictly as strings; on malformed lines fall back to exact column-count filtering."""
    try:
        return pd.read_csv(path, dtype=str, keep_default_na=False, usecols=usecols)
    except pd.errors.ParserError:
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.reader(fh)
            header = [h.strip() for h in next(reader)]
            expected = len(header)
            rows = [r for r in reader if len(r) == expected]
        df = pd.DataFrame(rows, columns=header, dtype=str)
        return df[usecols] if usecols is not None else df


def run_research_query_pandas_raw(data_dir: Path) -> dict[str, Any]:
    """Independently answer the research question by reading the ORIGINAL CSVs with pandas."""
    data_dir = Path(data_dir)

    patients = _read_strict_csv_df(data_dir / "patients.csv")
    patients = patients.drop_duplicates().copy()
    patients["patient_id"] = patients["Id"].str.strip()
    patients["birth_dt"] = _parse_iso_calendar_dates(patients["BIRTHDATE"])
    patients = patients[patients["patient_id"] != ""].dropna(subset=["birth_dt"])
    patients = patients.drop_duplicates(subset=["patient_id"], keep="first")
    valid_patients = set(patients["patient_id"])
    birth_map = dict(zip(patients["patient_id"], patients["birth_dt"]))

    conditions = _read_strict_csv_df(data_dir / "conditions.csv")
    conditions = conditions.drop_duplicates().copy()
    conditions["patient_id"] = conditions["PATIENT"].str.strip()
    conditions["start_dt"] = _parse_iso_calendar_dates(conditions["START"])
    conditions = conditions[conditions["patient_id"].isin(valid_patients)].dropna(subset=["start_dt"])
    conditions = conditions[conditions["start_dt"] >= conditions["patient_id"].map(birth_map)]
    diabetes_pids = set(conditions.loc[conditions["CODE"].str.strip() == DIABETES_SNOMED_CODE, "patient_id"])

    medications = _read_strict_csv_df(data_dir / "medications.csv")
    medications = medications.drop_duplicates().copy()
    medications["patient_id"] = medications["PATIENT"].str.strip()
    medications["start_dt"] = _parse_iso_calendar_dates(medications["START"])
    medications = medications[medications["patient_id"].isin(valid_patients)].dropna(subset=["start_dt"])
    medications = medications[medications["start_dt"] >= medications["patient_id"].map(birth_map)]
    medications["generic_name"] = medications["DESCRIPTION"].map(_normalize_generic_name_py)
    met_rows = medications[medications["generic_name"].str.contains(METFORMIN_KEYWORD, regex=False)]
    first_met_map = met_rows.groupby("patient_id")["start_dt"].min().to_dict()

    diab_and_met_pids = diabetes_pids & set(first_met_map.keys())
    adult_met_dates = {
        pid: first_met_map[pid]
        for pid in diab_and_met_pids
        if _age_at_date(birth_map[pid], first_met_map[pid]) >= MIN_ADULT_AGE
    }

    # Stream observations in chunks to keep memory modest on 1.5M+ rows.
    seen_obs: set[tuple[str, ...]] = set()
    high_hba1c_pids: set[str] = set()
    obs_cols = ["DATE", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION", "VALUE", "UNITS", "TYPE"]
    try:
        obs_iter = list(
            pd.read_csv(
                data_dir / "observations.csv",
                dtype=str,
                keep_default_na=False,
                chunksize=200_000,
                usecols=obs_cols,
            )
        )
    except pd.errors.ParserError:
        obs_iter = [_read_strict_csv_df(data_dir / "observations.csv", usecols=obs_cols)]
    for chunk in obs_iter:
        chunk = chunk.drop_duplicates()
        # Filter early to target patients and HbA1c code for speed, while still checking exact duplicates/validity.
        subset = chunk[
            (chunk["CODE"].str.strip() == HBA1C_LOINC_CODE)
            & (chunk["TYPE"].str.strip().str.lower() == "numeric")
            & (chunk["PATIENT"].str.strip().isin(adult_met_dates.keys()))
        ]
        if subset.empty:
            continue
        for row in subset.itertuples(index=False, name=None):
            if row in seen_obs:
                continue
            seen_obs.add(row)
            date_s, pid_s, _enc, _code, _desc, val_s, unit_s, _typ = row
            pid = pid_s.strip()
            obs_dt = pd.to_datetime(date_s.strip()[:10], format="%Y-%m-%d", errors="coerce")
            if pd.isna(obs_dt) or obs_dt < birth_map[pid]:
                continue
            try:
                val = float(val_s.strip())
            except ValueError:
                continue
            if not pd.notna(val) or val in (float("inf"), float("-inf")):
                continue
            unit = unit_s.strip()
            if unit.lower() in ("percent", "pct", "%"):
                val_pct = val
            elif unit == "mmol/mol":
                val_pct = round((val / 10.929) + 2.15, 4)
            else:
                continue
            if val_pct <= 0 or val_pct > 30:
                continue
            if obs_dt > adult_met_dates[pid] and val_pct > HBA1C_THRESHOLD:
                high_hba1c_pids.add(pid)

    steps = [
        ("All patients", len(valid_patients)),
        ("Type 2 diabetes (SNOMED 44054006)", len(diabetes_pids)),
        ("Diabetes + metformin", len(diab_and_met_pids)),
        ("Age >= 18 at first metformin", len(adult_met_dates)),
        ("HbA1c > 5.7% after first metformin date", len(high_hba1c_pids)),
    ]
    return {
        "method": "pandas:raw_csv",
        "answer": len(high_hba1c_pids),
        "display_answer": safe_display_count(len(high_hba1c_pids)),
        "raw_steps": steps,
        "safe_breakdown": safe_format_breakdown(steps),
    }


def reconcile_research_query(
    con: duckdb.DuckDBPyConnection,
    data_dir: Path,
    log_dir: Path | None = None,
) -> dict[str, Any]:
    """Run DuckDB (clean.*) and independent pandas (raw CSVs), asserting exact agreement."""
    duck_res = run_research_query_duckdb(con, schema="clean")
    pandas_res = run_research_query_pandas_raw(data_dir)
    matched = duck_res["answer"] == pandas_res["answer"]
    if not matched:
        raise RuntimeError(
            "Research query mismatch between DuckDB (clean.*) and independent pandas (raw CSVs)."
        )

    con.execute("CREATE SCHEMA IF NOT EXISTS audit")
    con.execute("DROP TABLE IF EXISTS audit.query_reconciliation")
    con.execute(
        """
        CREATE TABLE audit.query_reconciliation (
            method_primary VARCHAR,
            method_secondary VARCHAR,
            display_answer VARCHAR,
            methods_match BOOLEAN
        )
        """
    )
    con.execute(
        "INSERT INTO audit.query_reconciliation VALUES (?, ?, ?, ?)",
        [duck_res["method"], pandas_res["method"], duck_res["display_answer"], matched],
    )

    public_report = {
        "question": (
            "How many patients aged 18 or over when they started metformin, with type 2 diabetes, "
            "had at least one HbA1c above 5.7% after their first metformin date?"
        ),
        "display_answer": duck_res["display_answer"],
        "methods_match": matched,
        "primary_method": duck_res["method"],
        "secondary_method": pandas_res["method"],
        "safe_breakdown": duck_res["safe_breakdown"],
    }

    if log_dir is not None:
        log_dir = Path(log_dir)
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "query_reconciliation.json").write_text(
            json.dumps(public_report, indent=2), encoding="utf-8"
        )

    return public_report
