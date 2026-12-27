"""Phase 4: Answer the research question in DuckDB SQL and cross-check directly from raw CSVs with pandas."""

from __future__ import annotations

import csv
import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd

from src.config import (
    CANONICAL_UNITS,
    DIABETES_SNOMED_CODE,
    HBA1C_LOINC_CODE,
    HBA1C_THRESHOLD,
    METFORMIN_KEYWORD,
    MIN_ADULT_AGE,
    MIN_COHORT_SIZE,
    UNIT_ALIASES,
)

BRAND_BRACKET_RE = re.compile(r"\s*\[[^\]]*\]")
MULTISPACE_RE = re.compile(r"\s+")

ALLOWED_COMPARISONS: dict[str, str] = {
    "gt": ">",
    "gte": ">=",
    "lt": "<",
    "lte": "<=",
    "eq": "=",
}


@dataclass(frozen=True)
class ResearchQuerySpec:
    """Parameterized cohort research question. Defaults match Problem 3."""

    diagnosis_code: str = DIABETES_SNOMED_CODE
    drug_name: str = METFORMIN_KEYWORD
    lab_code: str = HBA1C_LOINC_CODE
    comparison: str = "gt"
    threshold: float = HBA1C_THRESHOLD
    min_age: int = MIN_ADULT_AGE

    def __post_init__(self) -> None:
        if not self.diagnosis_code.strip():
            raise ValueError("diagnosis_code must not be blank.")
        if not self.drug_name.strip():
            raise ValueError("drug_name must not be blank.")
        if not self.lab_code.strip():
            raise ValueError("lab_code must not be blank.")
        if self.comparison not in ALLOWED_COMPARISONS:
            raise ValueError(f"Unsupported comparison: {self.comparison!r}")
        if not math.isfinite(self.threshold):
            raise ValueError("threshold must be a finite number.")
        if self.min_age < 0 or self.min_age > 120:
            raise ValueError("min_age must be between 0 and 120.")

    @property
    def drug_keyword(self) -> str:
        return self.drug_name.strip().lower()

    def describe(self) -> str:
        op_sym = ALLOWED_COMPARISONS[self.comparison]
        unit = CANONICAL_UNITS.get(self.lab_code.strip(), "")
        unit_suffix = f" {unit}" if unit else ""
        return (
            f"Patients aged >= {self.min_age} when starting '{self.drug_keyword}', "
            f"with diagnosis {self.diagnosis_code.strip()}, and at least one "
            f"{self.lab_code.strip()} {op_sym} {self.threshold}{unit_suffix} "
            f"on a later calendar day than first '{self.drug_keyword}' start."
        )


def _compare(val: float, comparison: str, threshold: float) -> bool:
    if comparison == "gt":
        return val > threshold
    if comparison == "gte":
        return val >= threshold
    if comparison == "lt":
        return val < threshold
    if comparison == "lte":
        return val <= threshold
    return val == threshold


def _normalize_obs_value_py(code: str, val: float, unit_raw: str) -> tuple[float, str] | None:
    """Mirror clean.py unit alias, relabelling, exact conversions, and plausibility checks."""
    unit_stripped = unit_raw.strip()
    if not unit_stripped or unit_stripped.lower() == "null":
        return None
    unit = UNIT_ALIASES.get(unit_stripped.lower(), unit_stripped)

    if code == "4548-4" and unit == "mmol/mol":
        val, unit = round((val / 10.929) + 2.15, 4), "%"
    elif code == "2339-0" and unit == "mmol/L":
        val, unit = round(val * 18.0182, 4), "mg/dL"
    elif code in ("2093-3", "2085-9", "18262-6") and unit == "mmol/L":
        val, unit = round(val * 38.67, 4), "mg/dL"
    elif code == "2571-8" and unit == "mmol/L":
        val, unit = round(val * 88.57, 4), "mg/dL"
    elif code == "8310-5" and unit == "[degF]":
        val, unit = round((val - 32.0) * 5.0 / 9.0, 4), "Cel"
    elif code == "29463-7" and unit == "[lb_av]":
        val, unit = round(val * 0.45359237, 4), "kg"
    elif code == "8302-2" and unit == "m":
        val, unit = round(val * 100.0, 4), "cm"
    elif code == "8302-2" and unit == "[in_i]":
        val, unit = round(val * 2.54, 4), "cm"
    elif code == "33914-3" and unit == "mL/min":
        unit = "mL/min/{1.73_m2}"
    elif code in ("1742-6", "1920-8", "6768-6") and unit == "[iU]/L":
        unit = "U/L"
    elif code == "10834-0" and unit == "g/L":
        val = val if val < 10 else round(val / 10.0, 4)
        unit = "g/dL"

    canon = CANONICAL_UNITS.get(code)
    if canon is not None and unit != canon:
        return None
    if code == HBA1C_LOINC_CODE and (val <= 0 or val > 30):
        return None
    if code in ("29463-7", "8302-2", "2339-0") and val <= 0:
        return None
    return val, unit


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
    spec: ResearchQuerySpec | None = None,
    patient_table: str = "patients",
    condition_table: str = "conditions",
    medication_table: str = "medications",
    observation_table: str = "observations",
) -> dict[str, Any]:
    """Compute the research question answer and funnel steps using DuckDB SQL.

    On `private` schema (or standalone `research.duckdb`), uses pre-shift integer ages
    (`age_at_first_metformin` for metformin, else `arg_min(age_at_start, start_date)`)
    so leap-year date shifts cannot alter the minimum-age boundary.
    """
    q = spec if spec is not None else ResearchQuerySpec()
    prefix = f"{schema}." if schema else ""
    p_tbl = f"{prefix}{patient_table}"
    c_tbl = f"{prefix}{condition_table}"
    m_tbl = f"{prefix}{medication_table}"
    o_tbl = f"{prefix}{observation_table}"

    p_cols = {r[0] for r in con.execute(f"DESCRIBE {p_tbl}").fetchall()}
    m_cols = {r[0] for r in con.execute(f"DESCRIBE {m_tbl}").fetchall()}
    pid_col = "patient_pid" if "patient_pid" in p_cols else "patient_id"
    op_sql = ALLOWED_COMPARISONS[q.comparison]
    use_metformin_preshift = (
        q.drug_keyword == METFORMIN_KEYWORD and "age_at_first_metformin" in p_cols
    )
    use_med_preshift = (not use_metformin_preshift) and ("age_at_start" in m_cols)

    first_drug_age_select = (
        ", arg_min(age_at_start, start_date) AS pre_shift_age" if use_med_preshift else ""
    )
    if use_metformin_preshift:
        age_filter_sql = "p.age_at_first_metformin >= ?"
    elif use_med_preshift:
        age_filter_sql = "fm.pre_shift_age >= ?"
    else:
        age_filter_sql = """
            (
                year(fm.first_drug_date) - year(p.birthdate)
                - CASE
                    WHEN (month(fm.first_drug_date), day(fm.first_drug_date))
                         < (month(p.birthdate), day(p.birthdate))
                    THEN 1 ELSE 0
                  END
            ) >= ?
        """

    canon_unit = CANONICAL_UNITS.get(q.lab_code.strip())
    unit_clause = "AND o.unit = ?" if canon_unit is not None else ""
    params: list[Any] = [
        q.diagnosis_code.strip(),
        f"%{q.drug_keyword}%",
        int(q.min_age),
        q.lab_code.strip(),
    ]
    if canon_unit is not None:
        params.append(canon_unit)
    params.append(float(q.threshold))

    sql = f"""
        WITH diag AS (
            SELECT DISTINCT {pid_col} AS pid
            FROM {c_tbl}
            WHERE code = ?
        ),
        first_drug AS (
            SELECT
                {pid_col} AS pid,
                MIN(start_date) AS first_drug_date{first_drug_age_select}
            FROM {m_tbl}
            WHERE lower(generic_drug_name) LIKE ?
            GROUP BY 1
        ),
        diag_and_drug AS (
            SELECT d.pid, fd.first_drug_date{', fd.pre_shift_age' if use_med_preshift else ''}
            FROM diag d
            JOIN first_drug fd ON fd.pid = d.pid
        ),
        age_ok AS (
            SELECT fm.pid, fm.first_drug_date
            FROM diag_and_drug fm
            JOIN {p_tbl} p ON p.{pid_col} = fm.pid
            WHERE {age_filter_sql}
        ),
        with_lab AS (
            SELECT DISTINCT a.pid
            FROM age_ok a
            JOIN {o_tbl} o ON o.{pid_col} = a.pid
            WHERE o.code = ?
              AND o.value_type = 'numeric'
              {unit_clause}
              AND o.obs_date > a.first_drug_date
              AND o.value_num {op_sql} ?
        )
        SELECT
            (SELECT COUNT(*) FROM {p_tbl}) AS total_patients,
            (SELECT COUNT(*) FROM diag) AS diag_patients,
            (SELECT COUNT(*) FROM diag_and_drug) AS diag_and_drug,
            (SELECT COUNT(*) FROM age_ok) AS age_ok_patients,
            (SELECT COUNT(*) FROM with_lab) AS final_answer
    """
    row = con.execute(sql, params).fetchone()

    steps = [
        ("All patients", int(row[0])),
        (f"Diagnosis ({q.diagnosis_code.strip()})", int(row[1])),
        (f"Diagnosis + {q.drug_keyword}", int(row[2])),
        (f"Age >= {q.min_age} at first {q.drug_keyword}", int(row[3])),
        (
            f"{q.lab_code.strip()} {op_sql} {q.threshold}"
            + (f" {canon_unit}" if canon_unit else "")
            + f" after first {q.drug_keyword} date",
            int(row[4]),
        ),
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


def run_research_query_pandas_raw(
    data_dir: Path,
    spec: ResearchQuerySpec | None = None,
) -> dict[str, Any]:
    """Independently answer the research question by reading the ORIGINAL CSVs with pandas."""
    q = spec if spec is not None else ResearchQuerySpec()
    data_dir = Path(data_dir)
    diag_code = q.diagnosis_code.strip()
    drug_kw = q.drug_keyword
    lab_code = q.lab_code.strip()
    op_sym = ALLOWED_COMPARISONS[q.comparison]
    canon_unit = CANONICAL_UNITS.get(lab_code)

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
    diag_pids = set(conditions.loc[conditions["CODE"].str.strip() == diag_code, "patient_id"])

    medications = _read_strict_csv_df(data_dir / "medications.csv")
    medications = medications.drop_duplicates().copy()
    medications["patient_id"] = medications["PATIENT"].str.strip()
    medications["start_dt"] = _parse_iso_calendar_dates(medications["START"])
    medications = medications[medications["patient_id"].isin(valid_patients)].dropna(subset=["start_dt"])
    medications = medications[medications["start_dt"] >= medications["patient_id"].map(birth_map)]
    medications["generic_name"] = medications["DESCRIPTION"].map(_normalize_generic_name_py)
    drug_rows = medications[medications["generic_name"].str.contains(drug_kw, regex=False)]
    first_drug_map = drug_rows.groupby("patient_id")["start_dt"].min().to_dict()

    diag_and_drug_pids = diag_pids & set(first_drug_map.keys())
    age_ok_dates = {
        pid: first_drug_map[pid]
        for pid in diag_and_drug_pids
        if _age_at_date(birth_map[pid], first_drug_map[pid]) >= q.min_age
    }

    # Stream observations in chunks to keep memory modest on 1.5M+ rows.
    seen_obs: set[tuple[str, ...]] = set()
    matched_pids: set[str] = set()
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
        subset = chunk[
            (chunk["CODE"].str.strip() == lab_code)
            & (chunk["TYPE"].str.strip().str.lower() == "numeric")
            & (chunk["PATIENT"].str.strip().isin(age_ok_dates.keys()))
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
            if not math.isfinite(val):
                continue
            norm = _normalize_obs_value_py(lab_code, val, unit_s)
            if norm is None:
                continue
            norm_val, _norm_unit = norm
            if obs_dt > age_ok_dates[pid] and _compare(norm_val, q.comparison, q.threshold):
                matched_pids.add(pid)

    steps = [
        ("All patients", len(valid_patients)),
        (f"Diagnosis ({diag_code})", len(diag_pids)),
        (f"Diagnosis + {drug_kw}", len(diag_and_drug_pids)),
        (f"Age >= {q.min_age} at first {drug_kw}", len(age_ok_dates)),
        (
            f"{lab_code} {op_sym} {q.threshold}"
            + (f" {canon_unit}" if canon_unit else "")
            + f" after first {drug_kw} date",
            len(matched_pids),
        ),
    ]
    return {
        "method": "pandas:raw_csv",
        "answer": len(matched_pids),
        "display_answer": safe_display_count(len(matched_pids)),
        "raw_steps": steps,
        "safe_breakdown": safe_format_breakdown(steps),
    }


def reconcile_research_query(
    con: duckdb.DuckDBPyConnection,
    data_dir: Path,
    log_dir: Path | None = None,
    spec: ResearchQuerySpec | None = None,
) -> dict[str, Any]:
    """Run DuckDB (clean.*) and independent pandas (raw CSVs), asserting exact agreement."""
    q = spec if spec is not None else ResearchQuerySpec()
    duck_res = run_research_query_duckdb(con, schema="clean", spec=q)
    pandas_res = run_research_query_pandas_raw(data_dir, spec=q)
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
        "question": q.describe(),
        "parameters": {
            "diagnosis_code": q.diagnosis_code.strip(),
            "drug_name": q.drug_keyword,
            "lab_code": q.lab_code.strip(),
            "comparison": q.comparison,
            "threshold": q.threshold,
            "min_age": q.min_age,
        },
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
