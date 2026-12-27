"""Phase 3: Normalize and clean clinical tables, recording rows affected per rule."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

import duckdb

from src.config import CANONICAL_UNITS, HBA1C_LOINC_CODE, UNIT_ALIASES
from src.ingest import write_rejected_log

# Administrative/summary observation codes that legitimately occur on or after death.
POST_DEATH_ADMIN_CODES = ("69453-9", "DALY", "QALY", "QOLS")

# Exact linear unit conversions: (loinc_code, from_unit) -> (canonical_unit, SQL expression using {v}).
# Note: units in SQL expression are matched AFTER alias normalization.
UNIT_CONVERSION_SQL: dict[tuple[str, str], tuple[str, str]] = {
    ("4548-4", "mmol/mol"): ("%", "round(({v} / 10.929) + 2.15, 4)"),
    ("2339-0", "mmol/L"): ("mg/dL", "round({v} * 18.0182, 4)"),
    ("2093-3", "mmol/L"): ("mg/dL", "round({v} * 38.67, 4)"),
    ("2085-9", "mmol/L"): ("mg/dL", "round({v} * 38.67, 4)"),
    ("18262-6", "mmol/L"): ("mg/dL", "round({v} * 38.67, 4)"),
    ("2571-8", "mmol/L"): ("mg/dL", "round({v} * 88.57, 4)"),
    ("8310-5", "[degF]"): ("Cel", "round(({v} - 32.0) * 5.0 / 9.0, 4)"),
    ("29463-7", "[lb_av]"): ("kg", "round({v} * 0.45359237, 4)"),
    ("8302-2", "m"): ("cm", "round({v} * 100.0, 4)"),
    ("8302-2", "[in_i]"): ("cm", "round({v} * 2.54, 4)"),
    # Relabelling-only (factor=1.0) for real multi-unit LOINC codes found across differing DESCRIPTION strings:
    ("33914-3", "mL/min"): ("mL/min/{1.73_m2}", "{v}"),
    ("1742-6", "[iU]/L"): ("U/L", "{v}"),
    ("1920-8", "[iU]/L"): ("U/L", "{v}"),
    ("6768-6", "[iU]/L"): ("U/L", "{v}"),
    # Synthea stores 10834-0 Globulin as 2.0-3.5 labelled 'g/L' (actual serum globulin scale is g/dL).
    # Heuristic: values < 10 are treated as mislabelled g/dL (factor=1.0); values >= 10 are converted g/L -> g/dL (/10).
    ("10834-0", "g/L"): ("g/dL", "CASE WHEN {v} < 10 THEN {v} ELSE round({v} / 10.0, 4) END"),
}


def _clean_str_sql(col: str) -> str:
    """Trim whitespace and convert empty string or literal 'null' to SQL NULL."""
    return (
        f"CASE WHEN \"{col}\" IS NULL OR trim(\"{col}\") = '' "
        f"OR lower(trim(\"{col}\")) = 'null' THEN NULL ELSE trim(\"{col}\") END"
    )


def _norm_ws_sql(expr: str) -> str:
    return f"trim(regexp_replace({expr}, '\\s+', ' ', 'g'))"


def _log_rule(
    con: duckdb.DuckDBPyConnection,
    table_name: str,
    rule_name: str,
    action: str,
    rows_affected: int,
    description: str,
) -> dict[str, Any]:
    con.execute(
        "INSERT INTO audit.cleaning_rules VALUES (?, ?, ?, ?, ?)",
        [table_name, rule_name, action, int(rows_affected), description],
    )
    return {
        "table": table_name,
        "rule": rule_name,
        "action": action,
        "rows_affected": int(rows_affected),
        "description": description,
    }


def _reject_rows(
    con: duckdb.DuckDBPyConnection,
    source_file: str,
    table: str,
    where_sql: str,
    reason: str,
    detail_sql: str,
) -> int:
    count = int(con.execute(f"SELECT COUNT(*) FROM {table} WHERE {where_sql}").fetchone()[0])
    if count > 0:
        con.execute(
            f"""
            INSERT INTO audit.rejected_rows (stage, source_file, source_row, reason, detail)
            SELECT 'clean', ?, _source_row, ?, {detail_sql}
            FROM {table}
            WHERE {where_sql}
            """,
            [source_file, reason],
        )
        con.execute(f"DELETE FROM {table} WHERE {where_sql}")
    return count


def _init_cleaning_audit(con: duckdb.DuckDBPyConnection) -> None:
    con.execute("CREATE SCHEMA IF NOT EXISTS clean")
    con.execute("CREATE SCHEMA IF NOT EXISTS audit")
    con.execute("DELETE FROM audit.rejected_rows WHERE stage = 'clean'")
    con.execute("DROP TABLE IF EXISTS audit.cleaning_rules")
    con.execute(
        """
        CREATE TABLE audit.cleaning_rules (
            table_name VARCHAR,
            rule_name VARCHAR,
            action VARCHAR,
            rows_affected BIGINT,
            description VARCHAR
        )
        """
    )


def _clean_patients(con: duckdb.DuckDBPyConnection) -> list[dict[str, Any]]:
    rules: list[dict[str, Any]] = []
    con.execute("DROP TABLE IF EXISTS _tmp_patients")
    con.execute("CREATE TEMP TABLE _tmp_patients AS SELECT * FROM raw.patients")

    data_cols = [r[0] for r in con.execute("DESCRIBE _tmp_patients").fetchall() if r[0] != "_source_row"]
    partition_sql = ", ".join(f'"{c}"' for c in data_cols)
    con.execute(
        f"""
        CREATE OR REPLACE TEMP TABLE _tmp_patients AS
        SELECT *, row_number() OVER (PARTITION BY {partition_sql} ORDER BY _source_row) AS _rn
        FROM _tmp_patients
        """
    )
    dup_cnt = _reject_rows(
        con, "patients.csv", "_tmp_patients", "_rn > 1", "exact_duplicate", "'exact duplicate patient row'"
    )
    rules.append(_log_rule(con, "patients", "exact_duplicate", "removed", dup_cnt, "Remove exact duplicate rows, keeping earliest source row."))

    con.execute(
        """
        CREATE OR REPLACE TEMP TABLE _tmp_patients AS
        SELECT * EXCLUDE (_rn), row_number() OVER (PARTITION BY trim("Id") ORDER BY _source_row) AS _rn
        FROM _tmp_patients
        """
    )
    dup_id_cnt = _reject_rows(
        con, "patients.csv", "_tmp_patients", "_rn > 1", "duplicate_patient_id", "'conflicting duplicate Id'"
    )
    rules.append(_log_rule(con, "patients", "duplicate_patient_id", "removed", dup_id_cnt, "Remove conflicting rows sharing the same patient Id."))

    blank_cols = ["DEATHDATE", "DRIVERS", "PASSPORT", "PREFIX", "FIRST", "LAST", "SUFFIX", "MAIDEN", "MARITAL", "ZIP"]
    blank_cond = " OR ".join(
        f"(\"{c}\" IS NOT NULL AND (trim(\"{c}\") = '' OR lower(trim(\"{c}\")) = 'null'))"
        for c in blank_cols
    )
    blank_cnt = int(con.execute(f"SELECT COUNT(*) FROM _tmp_patients WHERE {blank_cond}").fetchone()[0])
    rules.append(_log_rule(con, "patients", "blank_or_literal_null_to_null", "normalized", blank_cnt, "Normalize blank strings and literal 'null' values to SQL NULL."))

    date_norm_cnt = int(
        con.execute(
            """
            SELECT COUNT(*) FROM _tmp_patients
            WHERE length(trim("BIRTHDATE")) <> 10
               OR (trim(coalesce("DEATHDATE", '')) <> '' AND lower(trim("DEATHDATE")) <> 'null' AND length(trim("DEATHDATE")) <> 10)
            """
        ).fetchone()[0]
    )
    rules.append(_log_rule(con, "patients", "date_format_normalized", "normalized", date_norm_cnt, "Convert dates/timestamps to ISO calendar DATE (YYYY-MM-DD) as written."))

    con.execute("DROP TABLE IF EXISTS clean.patients")
    con.execute(
        f"""
        CREATE TABLE clean.patients AS
        SELECT
            trim("Id") AS patient_id,
            CAST(substr(trim("BIRTHDATE"), 1, 10) AS DATE) AS birthdate,
            CAST(substr({_clean_str_sql("DEATHDATE")}, 1, 10) AS DATE) AS deathdate,
            {_clean_str_sql("SSN")} AS ssn,
            {_clean_str_sql("DRIVERS")} AS drivers,
            {_clean_str_sql("PASSPORT")} AS passport,
            {_clean_str_sql("PREFIX")} AS prefix,
            {_clean_str_sql("FIRST")} AS first_name,
            {_clean_str_sql("LAST")} AS last_name,
            {_clean_str_sql("SUFFIX")} AS suffix,
            {_clean_str_sql("MAIDEN")} AS maiden_name,
            {_clean_str_sql("MARITAL")} AS marital,
            {_clean_str_sql("RACE")} AS race,
            {_clean_str_sql("ETHNICITY")} AS ethnicity,
            {_clean_str_sql("GENDER")} AS gender,
            {_clean_str_sql("BIRTHPLACE")} AS birthplace,
            {_clean_str_sql("ADDRESS")} AS address,
            {_clean_str_sql("CITY")} AS city,
            {_clean_str_sql("STATE")} AS state,
            {_clean_str_sql("COUNTY")} AS county,
            {_clean_str_sql("ZIP")} AS zip,
            TRY_CAST({_clean_str_sql("LAT")} AS DOUBLE) AS lat,
            TRY_CAST({_clean_str_sql("LON")} AS DOUBLE) AS lon,
            TRY_CAST({_clean_str_sql("HEALTHCARE_EXPENSES")} AS DOUBLE) AS healthcare_expenses,
            TRY_CAST({_clean_str_sql("HEALTHCARE_COVERAGE")} AS DOUBLE) AS healthcare_coverage
        FROM _tmp_patients
        ORDER BY _source_row
        """
    )
    con.execute("DROP TABLE IF EXISTS _tmp_patients")
    return rules


def _clean_conditions(con: duckdb.DuckDBPyConnection) -> list[dict[str, Any]]:
    rules: list[dict[str, Any]] = []
    con.execute("DROP TABLE IF EXISTS _tmp_conditions")
    con.execute("CREATE TEMP TABLE _tmp_conditions AS SELECT * FROM raw.conditions")

    data_cols = [r[0] for r in con.execute("DESCRIBE _tmp_conditions").fetchall() if r[0] != "_source_row"]
    partition_sql = ", ".join(f'"{c}"' for c in data_cols)
    con.execute(
        f"""
        CREATE OR REPLACE TEMP TABLE _tmp_conditions AS
        SELECT *, row_number() OVER (PARTITION BY {partition_sql} ORDER BY _source_row) AS _rn
        FROM _tmp_conditions
        """
    )
    dup_cnt = _reject_rows(
        con, "conditions.csv", "_tmp_conditions", "_rn > 1", "exact_duplicate", "'exact duplicate condition row'"
    )
    rules.append(_log_rule(con, "conditions", "exact_duplicate", "removed", dup_cnt, "Remove exact duplicate rows, keeping earliest source row."))

    orphan_cnt = _reject_rows(
        con,
        "conditions.csv",
        "_tmp_conditions",
        'trim("PATIENT") NOT IN (SELECT patient_id FROM clean.patients)',
        "orphan_patient",
        "'patient not found in patients.csv'",
    )
    rules.append(_log_rule(con, "conditions", "orphan_patient", "removed", orphan_cnt, "Reject records whose PATIENT does not exist in patients.csv."))

    before_birth_cnt = _reject_rows(
        con,
        "conditions.csv",
        "_tmp_conditions",
        """
        EXISTS (
            SELECT 1 FROM clean.patients p
            WHERE p.patient_id = trim(_tmp_conditions."PATIENT")
              AND CAST(substr(trim(_tmp_conditions."START"), 1, 10) AS DATE) < p.birthdate
        )
        """,
        "event_before_birth",
        "'START<BIRTHDATE'",
    )
    rules.append(_log_rule(con, "conditions", "event_before_birth", "removed", before_birth_cnt, "Reject conditions recorded before patient birth date."))

    blank_cnt = int(
        con.execute(
            """
            SELECT COUNT(*) FROM _tmp_conditions
            WHERE ("STOP" IS NOT NULL AND (trim("STOP") = '' OR lower(trim("STOP")) = 'null'))
               OR ("ENCOUNTER" IS NOT NULL AND (trim("ENCOUNTER") = '' OR lower(trim("ENCOUNTER")) = 'null'))
            """
        ).fetchone()[0]
    )
    rules.append(_log_rule(con, "conditions", "blank_or_literal_null_to_null", "normalized", blank_cnt, "Normalize blank strings and literal 'null' to SQL NULL."))

    date_norm_cnt = int(
        con.execute(
            """
            SELECT COUNT(*) FROM _tmp_conditions
            WHERE length(trim("START")) <> 10
               OR (trim(coalesce("STOP", '')) <> '' AND lower(trim("STOP")) <> 'null' AND length(trim("STOP")) <> 10)
            """
        ).fetchone()[0]
    )
    rules.append(_log_rule(con, "conditions", "date_format_normalized", "normalized", date_norm_cnt, "Convert START/STOP to ISO calendar DATE (YYYY-MM-DD) as written."))

    stop_before_cnt = int(
        con.execute(
            f"""
            SELECT COUNT(*) FROM _tmp_conditions
            WHERE {_clean_str_sql("STOP")} IS NOT NULL
              AND CAST(substr({_clean_str_sql("STOP")}, 1, 10) AS DATE)
                  < CAST(substr(trim("START"), 1, 10) AS DATE)
            """
        ).fetchone()[0]
    )
    rules.append(_log_rule(con, "conditions", "stop_before_start", "nullified_stop", stop_before_cnt, "Set STOP to NULL when STOP < START while preserving valid START date."))

    after_death_cnt = int(
        con.execute(
            """
            SELECT COUNT(*) FROM _tmp_conditions c
            JOIN clean.patients p ON p.patient_id = trim(c."PATIENT")
            WHERE p.deathdate IS NOT NULL
              AND CAST(substr(trim(c."START"), 1, 10) AS DATE) > p.deathdate
            """
        ).fetchone()[0]
    )
    rules.append(_log_rule(con, "conditions", "event_after_death", "flagged", after_death_cnt, "Flag conditions with START > DEATHDATE."))

    con.execute("DROP TABLE IF EXISTS _tmp_cond_desc")
    con.execute(
        f"""
        CREATE TEMP TABLE _tmp_cond_desc AS
        SELECT code, description AS canonical_description
        FROM (
            SELECT
                trim("CODE") AS code,
                {_norm_ws_sql('coalesce("DESCRIPTION", \'\')')} AS description,
                COUNT(*) AS cnt,
                row_number() OVER (
                    PARTITION BY trim("CODE")
                    ORDER BY COUNT(*) DESC, {_norm_ws_sql('coalesce("DESCRIPTION", \'\')')} ASC
                ) AS rn
            FROM _tmp_conditions
            GROUP BY 1, 2
        ) WHERE rn = 1
        """
    )
    desc_changed_cnt = int(
        con.execute(
            """
            SELECT COUNT(*) FROM _tmp_conditions c
            JOIN _tmp_cond_desc d ON d.code = trim(c."CODE")
            WHERE coalesce(c."DESCRIPTION", '') <> d.canonical_description
            """
        ).fetchone()[0]
    )
    rules.append(_log_rule(con, "conditions", "canonical_description", "normalized", desc_changed_cnt, "Trim/collapse whitespace and standardize DESCRIPTION per SNOMED CODE."))

    con.execute("DROP TABLE IF EXISTS clean.conditions")
    con.execute(
        f"""
        CREATE TABLE clean.conditions AS
        SELECT
            CAST(substr(trim(c."START"), 1, 10) AS DATE) AS start_date,
            CASE
                WHEN {_clean_str_sql("STOP")} IS NOT NULL
                     AND CAST(substr({_clean_str_sql("STOP")}, 1, 10) AS DATE)
                         < CAST(substr(trim(c."START"), 1, 10) AS DATE)
                THEN NULL
                ELSE CAST(substr({_clean_str_sql("STOP")}, 1, 10) AS DATE)
            END AS stop_date,
            trim(c."PATIENT") AS patient_id,
            {_clean_str_sql("ENCOUNTER")} AS encounter_id,
            trim(c."CODE") AS code,
            d.canonical_description AS description,
            ({_clean_str_sql("STOP")} IS NOT NULL
             AND CAST(substr({_clean_str_sql("STOP")}, 1, 10) AS DATE)
                 < CAST(substr(trim(c."START"), 1, 10) AS DATE)) AS stop_before_start_flag,
            (p.deathdate IS NOT NULL
             AND CAST(substr(trim(c."START"), 1, 10) AS DATE) > p.deathdate) AS post_death_flag
        FROM _tmp_conditions c
        JOIN clean.patients p ON p.patient_id = trim(c."PATIENT")
        JOIN _tmp_cond_desc d ON d.code = trim(c."CODE")
        ORDER BY c._source_row
        """
    )
    con.execute("DROP TABLE IF EXISTS _tmp_conditions")
    con.execute("DROP TABLE IF EXISTS _tmp_cond_desc")
    return rules


def _clean_medications(con: duckdb.DuckDBPyConnection) -> list[dict[str, Any]]:
    rules: list[dict[str, Any]] = []
    con.execute("DROP TABLE IF EXISTS _tmp_meds")
    con.execute("CREATE TEMP TABLE _tmp_meds AS SELECT * FROM raw.medications")

    data_cols = [r[0] for r in con.execute("DESCRIBE _tmp_meds").fetchall() if r[0] != "_source_row"]
    partition_sql = ", ".join(f'"{c}"' for c in data_cols)
    con.execute(
        f"""
        CREATE OR REPLACE TEMP TABLE _tmp_meds AS
        SELECT *, row_number() OVER (PARTITION BY {partition_sql} ORDER BY _source_row) AS _rn
        FROM _tmp_meds
        """
    )
    dup_cnt = _reject_rows(
        con, "medications.csv", "_tmp_meds", "_rn > 1", "exact_duplicate", "'exact duplicate medication row'"
    )
    rules.append(_log_rule(con, "medications", "exact_duplicate", "removed", dup_cnt, "Remove exact duplicate rows, keeping earliest source row."))

    orphan_cnt = _reject_rows(
        con,
        "medications.csv",
        "_tmp_meds",
        'trim("PATIENT") NOT IN (SELECT patient_id FROM clean.patients)',
        "orphan_patient",
        "'patient not found in patients.csv'",
    )
    rules.append(_log_rule(con, "medications", "orphan_patient", "removed", orphan_cnt, "Reject records whose PATIENT does not exist in patients.csv."))

    before_birth_cnt = _reject_rows(
        con,
        "medications.csv",
        "_tmp_meds",
        """
        EXISTS (
            SELECT 1 FROM clean.patients p
            WHERE p.patient_id = trim(_tmp_meds."PATIENT")
              AND CAST(substr(trim(_tmp_meds."START"), 1, 10) AS DATE) < p.birthdate
        )
        """,
        "event_before_birth",
        "'START<BIRTHDATE'",
    )
    rules.append(_log_rule(con, "medications", "event_before_birth", "removed", before_birth_cnt, "Reject medications recorded before patient birth date."))

    blank_cols = ["STOP", "PAYER", "ENCOUNTER", "REASONCODE", "REASONDESCRIPTION"]
    blank_cond = " OR ".join(
        f"(\"{c}\" IS NOT NULL AND (trim(\"{c}\") = '' OR lower(trim(\"{c}\")) = 'null'))"
        for c in blank_cols
    )
    blank_cnt = int(con.execute(f"SELECT COUNT(*) FROM _tmp_meds WHERE {blank_cond}").fetchone()[0])
    rules.append(_log_rule(con, "medications", "blank_or_literal_null_to_null", "normalized", blank_cnt, "Normalize blank strings and literal 'null' to SQL NULL."))

    date_norm_cnt = int(
        con.execute(
            """
            SELECT COUNT(*) FROM _tmp_meds
            WHERE length(trim("START")) <> 10
               OR (trim(coalesce("STOP", '')) <> '' AND lower(trim("STOP")) <> 'null' AND length(trim("STOP")) <> 10)
            """
        ).fetchone()[0]
    )
    rules.append(_log_rule(con, "medications", "date_format_normalized", "normalized", date_norm_cnt, "Convert START/STOP timestamps to ISO calendar DATE (YYYY-MM-DD) as written (no timezone shift)."))

    brand_cnt = int(
        con.execute(
            "SELECT COUNT(*) FROM _tmp_meds WHERE regexp_matches(coalesce(\"DESCRIPTION\", ''), '\\[[^\\]]*\\]')"
        ).fetchone()[0]
    )
    rules.append(_log_rule(con, "medications", "strip_brand_names", "normalized", brand_cnt, "Strip bracketed brand names (e.g., [Humulin]) from medication descriptions."))

    generic_expr = "lower(trim(regexp_replace(regexp_replace(coalesce(\"DESCRIPTION\", ''), '\\s*\\[[^\\]]*\\]', '', 'g'), '\\s+', ' ', 'g')))"
    con.execute("DROP TABLE IF EXISTS _tmp_med_desc")
    con.execute(
        f"""
        CREATE TEMP TABLE _tmp_med_desc AS
        SELECT code, generic_drug_name
        FROM (
            SELECT
                trim("CODE") AS code,
                {generic_expr} AS generic_drug_name,
                COUNT(*) AS cnt,
                row_number() OVER (
                    PARTITION BY trim("CODE")
                    ORDER BY COUNT(*) DESC, {generic_expr} ASC
                ) AS rn
            FROM _tmp_meds
            GROUP BY 1, 2
        ) WHERE rn = 1
        """
    )
    drug_norm_cnt = int(
        con.execute(
            """
            SELECT COUNT(*) FROM _tmp_meds m
            JOIN _tmp_med_desc d ON d.code = trim(m."CODE")
            WHERE coalesce(m."DESCRIPTION", '') <> d.generic_drug_name
            """
        ).fetchone()[0]
    )
    rules.append(_log_rule(con, "medications", "generic_drug_name_normalized", "normalized", drug_norm_cnt, "Lowercase, collapse whitespace, strip brands, and unify name per RxNorm CODE."))

    stop_before_cnt = int(
        con.execute(
            f"""
            SELECT COUNT(*) FROM _tmp_meds
            WHERE {_clean_str_sql("STOP")} IS NOT NULL
              AND CAST(substr({_clean_str_sql("STOP")}, 1, 10) AS DATE)
                  < CAST(substr(trim("START"), 1, 10) AS DATE)
            """
        ).fetchone()[0]
    )
    rules.append(_log_rule(con, "medications", "stop_before_start", "nullified_stop", stop_before_cnt, "Set STOP to NULL when STOP < START while preserving valid START date."))

    after_death_cnt = int(
        con.execute(
            """
            SELECT COUNT(*) FROM _tmp_meds m
            JOIN clean.patients p ON p.patient_id = trim(m."PATIENT")
            WHERE p.deathdate IS NOT NULL
              AND CAST(substr(trim(m."START"), 1, 10) AS DATE) > p.deathdate
            """
        ).fetchone()[0]
    )
    rules.append(_log_rule(con, "medications", "event_after_death", "flagged", after_death_cnt, "Flag medications with START > DEATHDATE (kept for auditability)."))

    con.execute("DROP TABLE IF EXISTS clean.medications")
    con.execute(
        f"""
        CREATE TABLE clean.medications AS
        WITH base AS (
            SELECT
                m._source_row,
                CAST(substr(trim(m."START"), 1, 10) AS DATE) AS start_date,
                CASE
                    WHEN {_clean_str_sql("STOP")} IS NOT NULL
                         AND CAST(substr({_clean_str_sql("STOP")}, 1, 10) AS DATE)
                             < CAST(substr(trim(m."START"), 1, 10) AS DATE)
                    THEN NULL
                    ELSE CAST(substr({_clean_str_sql("STOP")}, 1, 10) AS DATE)
                END AS stop_date,
                trim(m."START") AS _raw_start_ts,
                coalesce({_clean_str_sql("STOP")}, '') AS _raw_stop_ts,
                trim(m."PATIENT") AS patient_id,
                {_clean_str_sql("PAYER")} AS payer_id,
                {_clean_str_sql("ENCOUNTER")} AS encounter_id,
                trim(m."CODE") AS code,
                d.generic_drug_name,
                TRY_CAST({_clean_str_sql("BASE_COST")} AS DOUBLE) AS base_cost,
                TRY_CAST({_clean_str_sql("PAYER_COVERAGE")} AS DOUBLE) AS payer_coverage,
                TRY_CAST({_clean_str_sql("DISPENSES")} AS DOUBLE) AS dispenses,
                TRY_CAST({_clean_str_sql("TOTALCOST")} AS DOUBLE) AS total_cost,
                {_clean_str_sql("REASONCODE")} AS reason_code,
                {_clean_str_sql("REASONDESCRIPTION")} AS reason_description,
                ({_clean_str_sql("STOP")} IS NOT NULL
                 AND CAST(substr({_clean_str_sql("STOP")}, 1, 10) AS DATE)
                     < CAST(substr(trim(m."START"), 1, 10) AS DATE)) AS stop_before_start_flag,
                (p.deathdate IS NOT NULL
                 AND CAST(substr(trim(m."START"), 1, 10) AS DATE) > p.deathdate) AS post_death_flag
            FROM _tmp_meds m
            JOIN clean.patients p ON p.patient_id = trim(m."PATIENT")
            JOIN _tmp_med_desc d ON d.code = trim(m."CODE")
        )
        SELECT
            start_date,
            stop_date,
            patient_id,
            payer_id,
            encounter_id,
            code,
            generic_drug_name,
            base_cost,
            payer_coverage,
            dispenses,
            total_cost,
            reason_code,
            reason_description,
            stop_before_start_flag,
            post_death_flag,
            (row_number() OVER (PARTITION BY patient_id, _raw_start_ts, _raw_stop_ts, code ORDER BY _source_row) > 1)
                AS same_timestamp_dup_flag
        FROM base
        ORDER BY _source_row
        """
    )
    same_ts_dup_cnt = int(
        con.execute("SELECT COUNT(*) FROM clean.medications WHERE same_timestamp_dup_flag").fetchone()[0]
    )
    rules.append(_log_rule(con, "medications", "same_timestamp_duplicate", "flagged", same_ts_dup_cnt, "Flag non-exact rows repeating (PATIENT, START, STOP, CODE)."))

    con.execute("DROP TABLE IF EXISTS _tmp_meds")
    con.execute("DROP TABLE IF EXISTS _tmp_med_desc")
    return rules


def _build_unit_alias_case(expr: str) -> str:
    whens = " ".join(
        f"WHEN lower({expr}) = '{k}' THEN '{v}'"
        for k, v in UNIT_ALIASES.items()
    )
    return f"CASE WHEN {expr} IS NULL THEN NULL {whens} ELSE {expr} END"


def _build_conversion_cases() -> tuple[str, str]:
    """Return (unit_case_sql, value_case_sql) for exact clinical unit conversions."""
    unit_whens = []
    val_whens = []
    for (code, from_unit), (canon_unit, formula) in UNIT_CONVERSION_SQL.items():
        cond = f"o.obs_code = '{code}' AND o.unit_alias = '{from_unit}'"
        unit_whens.append(f"WHEN {cond} THEN '{canon_unit}'")
        val_whens.append(f"WHEN {cond} THEN ({formula.format(v='o.value_num')})")
    unit_sql = f"CASE {' '.join(unit_whens)} ELSE o.unit_alias END"
    val_sql = f"CASE {' '.join(val_whens)} ELSE o.value_num END"
    return unit_sql, val_sql


def _clean_observations(con: duckdb.DuckDBPyConnection) -> list[dict[str, Any]]:
    rules: list[dict[str, Any]] = []
    con.execute("DROP TABLE IF EXISTS _tmp_obs")
    con.execute("CREATE TEMP TABLE _tmp_obs AS SELECT * FROM raw.observations")

    data_cols = [r[0] for r in con.execute("DESCRIBE _tmp_obs").fetchall() if r[0] != "_source_row"]
    partition_sql = ", ".join(f'"{c}"' for c in data_cols)
    con.execute(
        f"""
        CREATE OR REPLACE TEMP TABLE _tmp_obs AS
        SELECT *, row_number() OVER (PARTITION BY {partition_sql} ORDER BY _source_row) AS _rn
        FROM _tmp_obs
        """
    )
    dup_cnt = _reject_rows(
        con, "observations.csv", "_tmp_obs", "_rn > 1", "exact_duplicate", "'exact duplicate observation row'"
    )
    rules.append(_log_rule(con, "observations", "exact_duplicate", "removed", dup_cnt, "Remove exact duplicate rows, keeping earliest source row."))

    orphan_cnt = _reject_rows(
        con,
        "observations.csv",
        "_tmp_obs",
        'trim("PATIENT") NOT IN (SELECT patient_id FROM clean.patients)',
        "orphan_patient",
        "'patient not found in patients.csv'",
    )
    rules.append(_log_rule(con, "observations", "orphan_patient", "removed", orphan_cnt, "Reject records whose PATIENT does not exist in patients.csv."))

    before_birth_cnt = _reject_rows(
        con,
        "observations.csv",
        "_tmp_obs",
        """
        EXISTS (
            SELECT 1 FROM clean.patients p
            WHERE p.patient_id = trim(_tmp_obs."PATIENT")
              AND CAST(substr(trim(_tmp_obs."DATE"), 1, 10) AS DATE) < p.birthdate
        )
        """,
        "event_before_birth",
        "'DATE<BIRTHDATE'",
    )
    rules.append(_log_rule(con, "observations", "event_before_birth", "removed", before_birth_cnt, "Reject observations recorded before patient birth date."))

    blank_cnt = int(
        con.execute(
            """
            SELECT COUNT(*) FROM _tmp_obs
            WHERE ("ENCOUNTER" IS NOT NULL AND (trim("ENCOUNTER") = '' OR lower(trim("ENCOUNTER")) = 'null'))
               OR ("UNITS" IS NOT NULL AND (trim("UNITS") = '' OR lower(trim("UNITS")) = 'null'))
            """
        ).fetchone()[0]
    )
    rules.append(_log_rule(con, "observations", "blank_or_literal_null_to_null", "normalized", blank_cnt, "Normalize blank strings and literal 'null' in ENCOUNTER/UNITS to SQL NULL."))

    date_norm_cnt = int(
        con.execute('SELECT COUNT(*) FROM _tmp_obs WHERE length(trim("DATE")) <> 10').fetchone()[0]
    )
    rules.append(_log_rule(con, "observations", "date_format_normalized", "normalized", date_norm_cnt, "Convert DATE timestamps to ISO calendar DATE (YYYY-MM-DD) as written (no timezone shift)."))

    raw_unit_expr = _clean_str_sql("UNITS")
    alias_unit_expr = _build_unit_alias_case(raw_unit_expr)
    conv_unit_sql, conv_val_sql = _build_conversion_cases()

    con.execute("DROP TABLE IF EXISTS _tmp_obs_norm")
    con.execute(
        f"""
        CREATE TEMP TABLE _tmp_obs_norm AS
        SELECT
            _source_row,
            CAST(substr(trim("DATE"), 1, 10) AS DATE) AS obs_date,
            trim("PATIENT") AS patient_id,
            {_clean_str_sql("ENCOUNTER")} AS encounter_id,
            trim("CODE") AS obs_code,
            {_norm_ws_sql('coalesce("DESCRIPTION", \'\')')} AS obs_desc_clean,
            coalesce("DESCRIPTION", '') AS _orig_desc,
            trim("VALUE") AS value_text,
            lower(trim(coalesce("TYPE", ''))) AS value_type,
            CASE WHEN lower(trim(coalesce("TYPE", ''))) = 'numeric' THEN TRY_CAST(trim("VALUE") AS DOUBLE) ELSE NULL END AS value_num,
            {raw_unit_expr} AS unit_raw,
            {alias_unit_expr} AS unit_alias
        FROM _tmp_obs
        """
    )
    con.execute("DROP TABLE IF EXISTS _tmp_obs")

    alias_changed_cnt = int(
        con.execute(
            "SELECT COUNT(*) FROM _tmp_obs_norm WHERE unit_raw IS NOT NULL AND unit_alias IS DISTINCT FROM unit_raw"
        ).fetchone()[0]
    )
    rules.append(_log_rule(con, "observations", "unit_alias_normalized", "normalized", alias_changed_cnt, "Standardize unit casing and spelling aliases (e.g., ng/dl -> ng/dL)."))

    # Canonical unit per numeric LOINC code: known config mapping first, else modal non-null unit.
    con.execute("DROP TABLE IF EXISTS _tmp_canon_units")
    con.execute(
        """
        CREATE TEMP TABLE _tmp_canon_units AS
        SELECT obs_code, unit_alias AS canonical_unit
        FROM (
            SELECT
                obs_code,
                unit_alias,
                COUNT(*) AS cnt,
                row_number() OVER (PARTITION BY obs_code ORDER BY COUNT(*) DESC, unit_alias ASC) AS rn
            FROM _tmp_obs_norm
            WHERE value_type = 'numeric' AND unit_alias IS NOT NULL
            GROUP BY 1, 2
        ) WHERE rn = 1
        """
    )
    for code, canon_unit in CANONICAL_UNITS.items():
        con.execute("DELETE FROM _tmp_canon_units WHERE obs_code = ?", [code])
        con.execute("INSERT INTO _tmp_canon_units VALUES (?, ?)", [code, canon_unit])

    # Apply exact conversions where defined.
    con.execute("DROP TABLE IF EXISTS _tmp_obs_conv")
    con.execute(
        f"""
        CREATE TEMP TABLE _tmp_obs_conv AS
        SELECT
            o.* EXCLUDE (unit_alias, value_num),
            o.unit_alias AS _unit_before_conv,
            {conv_unit_sql} AS unit,
            {conv_val_sql} AS value_num,
            c.canonical_unit
        FROM _tmp_obs_norm o
        LEFT JOIN _tmp_canon_units c ON c.obs_code = o.obs_code
        """
    )
    con.execute("DROP TABLE IF EXISTS _tmp_obs_norm")

    converted_cnt = int(
        con.execute(
            "SELECT COUNT(*) FROM _tmp_obs_conv WHERE value_type = 'numeric' AND _unit_before_conv IS DISTINCT FROM unit"
        ).fetchone()[0]
    )
    rules.append(_log_rule(con, "observations", "unit_converted", "converted", converted_cnt, "Relabel equivalent units (factor=1.0) or convert numeric lab results with exact clinical formulas to canonical unit."))

    # Reject numeric rows missing units or carrying an unconvertible/wrong unit for their LOINC code.
    bad_unit_cnt = _reject_rows(
        con,
        "observations.csv",
        "_tmp_obs_conv",
        "value_type = 'numeric' AND canonical_unit IS NOT NULL AND (unit IS NULL OR unit <> canonical_unit)",
        "incompatible_unit",
        "'code=' || obs_code",
    )
    rules.append(_log_rule(con, "observations", "incompatible_unit", "removed", bad_unit_cnt, "Reject numeric observations with missing or unconvertible units for their LOINC code."))

    # Basic physiological plausibility checks (kept wide to avoid dropping legitimate synthetic extremes).
    out_of_range_cond = (
        f"(obs_code = '{HBA1C_LOINC_CODE}' AND (value_num <= 0 OR value_num > 30)) "
        "OR (obs_code IN ('29463-7', '8302-2', '2339-0') AND value_num <= 0)"
    )
    oor_cnt = _reject_rows(
        con,
        "observations.csv",
        "_tmp_obs_conv",
        f"value_type = 'numeric' AND ({out_of_range_cond})",
        "out_of_range_value",
        "'code=' || obs_code",
    )
    rules.append(_log_rule(con, "observations", "out_of_range_value", "removed", oor_cnt, "Reject physiologically impossible numeric values (e.g., HbA1c <= 0 or > 30%)."))

    # Canonicalize description per LOINC code.
    con.execute("DROP TABLE IF EXISTS _tmp_obs_desc")
    con.execute(
        """
        CREATE TEMP TABLE _tmp_obs_desc AS
        SELECT obs_code, obs_desc_clean AS canonical_description
        FROM (
            SELECT
                obs_code,
                obs_desc_clean,
                COUNT(*) AS cnt,
                row_number() OVER (PARTITION BY obs_code ORDER BY COUNT(*) DESC, obs_desc_clean ASC) AS rn
            FROM _tmp_obs_conv
            GROUP BY 1, 2
        ) WHERE rn = 1
        """
    )
    desc_changed_cnt = int(
        con.execute(
            """
            SELECT COUNT(*) FROM _tmp_obs_conv o
            JOIN _tmp_obs_desc d ON d.obs_code = o.obs_code
            WHERE o._orig_desc <> d.canonical_description
            """
        ).fetchone()[0]
    )
    rules.append(_log_rule(con, "observations", "canonical_description", "normalized", desc_changed_cnt, "Trim/collapse whitespace and standardize DESCRIPTION per LOINC CODE."))

    admin_codes_sql = ", ".join(f"'{c}'" for c in POST_DEATH_ADMIN_CODES)
    after_death_admin_cnt = int(
        con.execute(
            f"""
            SELECT COUNT(*) FROM _tmp_obs_conv o
            JOIN clean.patients p ON p.patient_id = o.patient_id
            WHERE p.deathdate IS NOT NULL AND o.obs_date > p.deathdate
              AND o.obs_code IN ({admin_codes_sql})
            """
        ).fetchone()[0]
    )
    after_death_clin_cnt = int(
        con.execute(
            f"""
            SELECT COUNT(*) FROM _tmp_obs_conv o
            JOIN clean.patients p ON p.patient_id = o.patient_id
            WHERE p.deathdate IS NOT NULL AND o.obs_date > p.deathdate
              AND o.obs_code NOT IN ({admin_codes_sql})
            """
        ).fetchone()[0]
    )
    rules.append(_log_rule(con, "observations", "post_death_admin_event", "flagged", after_death_admin_cnt, "Flag death-certificate/summary codes (69453-9, DALY, QALY, QOLS) dated after DEATHDATE."))
    rules.append(_log_rule(con, "observations", "post_death_clinical_event", "flagged", after_death_clin_cnt, "Flag clinical observations dated after DEATHDATE (kept for auditability)."))

    con.execute("DROP TABLE IF EXISTS clean.observations")
    con.execute(
        f"""
        CREATE TABLE clean.observations AS
        SELECT
            o.obs_date,
            o.patient_id,
            o.encounter_id,
            o.obs_code AS code,
            d.canonical_description AS description,
            o.value_num,
            o.value_text,
            o.unit,
            o.value_type,
            (p.deathdate IS NOT NULL AND o.obs_date > p.deathdate) AS post_death_flag,
            (o.obs_code IN ({admin_codes_sql})) AS is_post_death_admin_code
        FROM _tmp_obs_conv o
        JOIN clean.patients p ON p.patient_id = o.patient_id
        JOIN _tmp_obs_desc d ON d.obs_code = o.obs_code
        ORDER BY o._source_row
        """
    )

    con.execute("DROP TABLE IF EXISTS _tmp_obs_conv")
    con.execute("DROP TABLE IF EXISTS _tmp_canon_units")
    con.execute("DROP TABLE IF EXISTS _tmp_obs_desc")
    return rules


def verify_single_unit_per_lab_code(con: duckdb.DuckDBPyConnection, table: str = "clean.observations") -> list[tuple[str, int]]:
    """Return any numeric lab codes with more than one distinct unit after cleaning."""
    return con.execute(
        f"""
        SELECT code, COUNT(DISTINCT coalesce(unit, '<NULL>')) AS unit_count
        FROM {table}
        WHERE value_type = 'numeric'
        GROUP BY code
        HAVING COUNT(DISTINCT coalesce(unit, '<NULL>')) > 1
        ORDER BY code
        """
    ).fetchall()


def clean_data(
    con: duckdb.DuckDBPyConnection,
    log_dir: Path | None = None,
) -> dict[str, Any]:
    """Run all normalization and cleaning rules from raw.* into clean.*."""
    _init_cleaning_audit(con)
    rules: list[dict[str, Any]] = []
    rules.extend(_clean_patients(con))
    rules.extend(_clean_conditions(con))
    rules.extend(_clean_medications(con))
    rules.extend(_clean_observations(con))

    counts = {
        tbl: int(con.execute(f"SELECT COUNT(*) FROM clean.{tbl}").fetchone()[0])
        for tbl in ("patients", "conditions", "medications", "observations")
    }
    raw_counts = {
        tbl: int(con.execute(f"SELECT COUNT(*) FROM raw.{tbl}").fetchone()[0])
        for tbl in ("patients", "conditions", "medications", "observations")
    }
    rejected_by_file = dict(
        con.execute(
            "SELECT source_file, COUNT(*) FROM audit.rejected_rows WHERE stage = 'clean' GROUP BY 1"
        ).fetchall()
    )
    row_balance = {}
    for tbl in ("patients", "conditions", "medications", "observations"):
        rej = int(rejected_by_file.get(f"{tbl}.csv", 0))
        balanced = (raw_counts[tbl] - counts[tbl]) == rej
        if not balanced:
            raise RuntimeError(
                f"Row accounting mismatch for {tbl}: raw={raw_counts[tbl]}, clean={counts[tbl]}, rejected={rej}"
            )
        row_balance[tbl] = {
            "raw_rows": raw_counts[tbl],
            "clean_rows": counts[tbl],
            "clean_rejected_rows": rej,
            "balanced": balanced,
        }
    clean_rejects = sum(v["clean_rejected_rows"] for v in row_balance.values())
    multi_unit_codes = verify_single_unit_per_lab_code(con, "clean.observations")
    if multi_unit_codes:
        raise RuntimeError(f"Multiple units remain for lab codes: {multi_unit_codes}")
    summary = {
        "clean_row_counts": counts,
        "clean_rejected_rows": clean_rejects,
        "single_unit_per_lab_code": True,
        "row_balance": row_balance,
        "rules": rules,
    }

    if log_dir is not None:
        log_dir = Path(log_dir)
        log_dir.mkdir(parents=True, exist_ok=True)
        write_rejected_log(con, log_dir)
        with (log_dir / "cleaning_rules.csv").open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=["table", "rule", "action", "rows_affected", "description"])
            writer.writeheader()
            writer.writerows(rules)
        (log_dir / "cleaning_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

    return summary
