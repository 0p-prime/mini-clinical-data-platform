"""Phase 5: Pseudonymization, per-patient date shifting, research.duckdb export, and leak canary scan."""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd

from src.config import MAX_DATE_SHIFT_DAYS, METFORMIN_KEYWORD, get_pipeline_salt
from src.query import run_research_query_duckdb


def _hmac_token(salt_bytes: bytes, prefix: str, value: str) -> str:
    digest = hmac.new(salt_bytes, f"{prefix}:{value}".encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{prefix}-{digest[:20]}"


def _shift_days_for_patient(salt_bytes: bytes, patient_id: str) -> int:
    """Deterministic non-zero day offset in [-MAX_DATE_SHIFT_DAYS, +MAX_DATE_SHIFT_DAYS]."""
    digest = hmac.new(salt_bytes, f"shift:{patient_id}".encode("utf-8"), hashlib.sha256).digest()
    raw_int = int.from_bytes(digest[:8], byteorder="big")
    span = MAX_DATE_SHIFT_DAYS * 2  # exclude 0
    offset = (raw_int % span) - MAX_DATE_SHIFT_DAYS
    if offset >= 0:
        offset += 1
    return offset


def _build_patient_map(con: duckdb.DuckDBPyConnection, salt_bytes: bytes) -> None:
    patient_ids = [r[0] for r in con.execute("SELECT patient_id FROM clean.patients ORDER BY patient_id").fetchall()]
    df = pd.DataFrame(
        {
            "patient_id": patient_ids,
            "patient_pid": [_hmac_token(salt_bytes, "P", pid) for pid in patient_ids],
            "shift_days": [_shift_days_for_patient(salt_bytes, pid) for pid in patient_ids],
        }
    )
    con.execute("DROP TABLE IF EXISTS _tmp_patient_map")
    con.register("_df_patient_map", df)
    try:
        con.execute(
            "CREATE TEMP TABLE _tmp_patient_map AS "
            "SELECT CAST(patient_id AS VARCHAR) AS patient_id, "
            "CAST(patient_pid AS VARCHAR) AS patient_pid, "
            "CAST(shift_days AS INTEGER) AS shift_days FROM _df_patient_map"
        )
    finally:
        con.unregister("_df_patient_map")

    distinct_pids = int(con.execute("SELECT COUNT(DISTINCT patient_pid) FROM _tmp_patient_map").fetchone()[0])
    if distinct_pids != len(patient_ids):
        raise RuntimeError("Pseudonym collision detected for patients.")


def _build_id_map(
    con: duckdb.DuckDBPyConnection,
    temp_name: str,
    prefix: str,
    union_sql: str,
    salt_bytes: bytes,
) -> None:
    raw_ids = [r[0] for r in con.execute(union_sql).fetchall() if r[0] is not None]
    df = pd.DataFrame(
        {
            "raw_id": raw_ids,
            "pseudo_id": [_hmac_token(salt_bytes, prefix, rid) for rid in raw_ids],
        }
    )
    con.execute(f"DROP TABLE IF EXISTS {temp_name}")
    con.register("_df_id_map", df)
    try:
        con.execute(
            f"CREATE TEMP TABLE {temp_name} AS "
            "SELECT CAST(raw_id AS VARCHAR) AS raw_id, "
            "CAST(pseudo_id AS VARCHAR) AS pseudo_id FROM _df_id_map"
        )
    finally:
        con.unregister("_df_id_map")

    if raw_ids:
        distinct_pseudo = int(con.execute(f"SELECT COUNT(DISTINCT pseudo_id) FROM {temp_name}").fetchone()[0])
        if distinct_pseudo != len(raw_ids):
            raise RuntimeError(f"Pseudonym collision detected for {prefix}.")


def _age_sql(birth_col: str, event_col: str) -> str:
    return (
        f"(year({event_col}) - year({birth_col}) "
        f"- CASE WHEN (month({event_col}), day({event_col})) < (month({birth_col}), day({birth_col})) "
        f"THEN 1 ELSE 0 END)"
    )


def build_private_schema(
    con: duckdb.DuckDBPyConnection,
    *,
    salt: str | None = None,
    env_path: Path | None = None,
) -> dict[str, Any]:
    """Create private.* tables with pseudonyms, dropped PII, pre-shift ages, and shifted dates."""
    resolved_salt, generated_now = get_pipeline_salt(explicit_salt=salt, env_path=env_path)
    salt_bytes = resolved_salt.encode("utf-8")

    con.execute("CREATE SCHEMA IF NOT EXISTS private")
    con.execute("CREATE SCHEMA IF NOT EXISTS audit")

    _build_patient_map(con, salt_bytes)
    _build_id_map(
        con,
        "_tmp_encounter_map",
        "E",
        """
        SELECT DISTINCT encounter_id FROM clean.conditions WHERE encounter_id IS NOT NULL
        UNION
        SELECT DISTINCT encounter_id FROM clean.medications WHERE encounter_id IS NOT NULL
        UNION
        SELECT DISTINCT encounter_id FROM clean.observations WHERE encounter_id IS NOT NULL
        ORDER BY 1
        """,
        salt_bytes,
    )
    _build_id_map(
        con,
        "_tmp_payer_map",
        "PAY",
        "SELECT DISTINCT payer_id FROM clean.medications WHERE payer_id IS NOT NULL ORDER BY 1",
        salt_bytes,
    )

    # Compute first metformin date and exact integer age BEFORE date shifting so leap years cannot drift age >= 18.
    con.execute("DROP TABLE IF EXISTS _tmp_first_met")
    con.execute(
        """
        CREATE TEMP TABLE _tmp_first_met AS
        SELECT patient_id, MIN(start_date) AS first_metformin_date
        FROM clean.medications
        WHERE lower(generic_drug_name) LIKE ?
        GROUP BY 1
        """,
        [f"%{METFORMIN_KEYWORD}%"],
    )

    con.execute("DROP TABLE IF EXISTS private.patients")
    con.execute(
        f"""
        CREATE TABLE private.patients AS
        SELECT
            pm.patient_pid,
            CAST(p.birthdate + CAST(pm.shift_days AS INTEGER) AS DATE) AS birthdate,
            CASE
                WHEN p.deathdate IS NOT NULL
                THEN CAST(p.deathdate + CAST(pm.shift_days AS INTEGER) AS DATE)
                ELSE NULL
            END AS deathdate,
            CASE
                WHEN fm.first_metformin_date IS NOT NULL
                THEN CAST({_age_sql('p.birthdate', 'fm.first_metformin_date')} AS INTEGER)
                ELSE NULL
            END AS age_at_first_metformin,
            CASE
                WHEN fm.first_metformin_date IS NOT NULL
                THEN CAST(fm.first_metformin_date + CAST(pm.shift_days AS INTEGER) AS DATE)
                ELSE NULL
            END AS first_metformin_date,
            p.gender,
            p.race,
            p.ethnicity
        FROM clean.patients p
        JOIN _tmp_patient_map pm ON pm.patient_id = p.patient_id
        LEFT JOIN _tmp_first_met fm ON fm.patient_id = p.patient_id
        ORDER BY pm.patient_pid
        """
    )

    con.execute("DROP TABLE IF EXISTS private.conditions")
    con.execute(
        f"""
        CREATE TABLE private.conditions AS
        SELECT
            CAST(c.start_date + CAST(pm.shift_days AS INTEGER) AS DATE) AS start_date,
            CASE
                WHEN c.stop_date IS NOT NULL
                THEN CAST(c.stop_date + CAST(pm.shift_days AS INTEGER) AS DATE)
                ELSE NULL
            END AS stop_date,
            pm.patient_pid,
            em.pseudo_id AS encounter_pid,
            c.code,
            c.description,
            CAST({_age_sql('p.birthdate', 'c.start_date')} AS INTEGER) AS age_at_start,
            c.stop_before_start_flag,
            c.post_death_flag
        FROM clean.conditions c
        JOIN clean.patients p ON p.patient_id = c.patient_id
        JOIN _tmp_patient_map pm ON pm.patient_id = c.patient_id
        LEFT JOIN _tmp_encounter_map em ON em.raw_id = c.encounter_id
        ORDER BY pm.patient_pid, start_date, c.code
        """
    )

    con.execute("DROP TABLE IF EXISTS private.medications")
    con.execute(
        f"""
        CREATE TABLE private.medications AS
        SELECT
            CAST(m.start_date + CAST(pm.shift_days AS INTEGER) AS DATE) AS start_date,
            CASE
                WHEN m.stop_date IS NOT NULL
                THEN CAST(m.stop_date + CAST(pm.shift_days AS INTEGER) AS DATE)
                ELSE NULL
            END AS stop_date,
            pm.patient_pid,
            pay.pseudo_id AS payer_pid,
            em.pseudo_id AS encounter_pid,
            m.code,
            m.generic_drug_name,
            m.reason_code,
            m.reason_description,
            CAST({_age_sql('p.birthdate', 'm.start_date')} AS INTEGER) AS age_at_start,
            m.stop_before_start_flag,
            m.post_death_flag,
            m.same_timestamp_dup_flag
        FROM clean.medications m
        JOIN clean.patients p ON p.patient_id = m.patient_id
        JOIN _tmp_patient_map pm ON pm.patient_id = m.patient_id
        LEFT JOIN _tmp_encounter_map em ON em.raw_id = m.encounter_id
        LEFT JOIN _tmp_payer_map pay ON pay.raw_id = m.payer_id
        ORDER BY pm.patient_pid, start_date, m.code
        """
    )

    con.execute("DROP TABLE IF EXISTS private.observations")
    con.execute(
        f"""
        CREATE TABLE private.observations AS
        SELECT
            CAST(o.obs_date + CAST(pm.shift_days AS INTEGER) AS DATE) AS obs_date,
            pm.patient_pid,
            em.pseudo_id AS encounter_pid,
            o.code,
            o.description,
            o.value_num,
            o.value_text,
            o.unit,
            o.value_type,
            CAST({_age_sql('p.birthdate', 'o.obs_date')} AS INTEGER) AS age_at_obs,
            o.post_death_flag,
            o.is_post_death_admin_code
        FROM clean.observations o
        JOIN clean.patients p ON p.patient_id = o.patient_id
        JOIN _tmp_patient_map pm ON pm.patient_id = o.patient_id
        LEFT JOIN _tmp_encounter_map em ON em.raw_id = o.encounter_id
        ORDER BY pm.patient_pid, obs_date, o.code
        """
    )

    con.execute("DROP TABLE IF EXISTS _tmp_patient_map")
    con.execute("DROP TABLE IF EXISTS _tmp_encounter_map")
    con.execute("DROP TABLE IF EXISTS _tmp_payer_map")
    con.execute("DROP TABLE IF EXISTS _tmp_first_met")

    clean_res = run_research_query_duckdb(con, schema="clean")
    private_res = run_research_query_duckdb(con, schema="private")
    shift_invariant = clean_res["answer"] == private_res["answer"]
    if not shift_invariant:
        raise RuntimeError(
            "Research query count changed after pseudonymization and date shifting!"
        )

    return {
        "salt_generated": generated_now,
        "date_shift_invariant": shift_invariant,
        "private_row_counts": {
            tbl: int(con.execute(f"SELECT COUNT(*) FROM private.{tbl}").fetchone()[0])
            for tbl in ("patients", "conditions", "medications", "observations")
        },
    }


def export_research_db(
    con: duckdb.DuckDBPyConnection,
    research_db_path: Path,
) -> Path:
    """Export ONLY the private tables to a standalone research.duckdb (no raw/clean/audit)."""
    research_db_path = Path(research_db_path).resolve()
    research_db_path.parent.mkdir(parents=True, exist_ok=True)
    if research_db_path.exists():
        research_db_path.unlink()
    wal_path = research_db_path.with_name(research_db_path.name + ".wal")
    if wal_path.exists():
        wal_path.unlink()

    escaped_path = str(research_db_path).replace("'", "''")
    con.execute(f"ATTACH '{escaped_path}' AS research_export")
    try:
        for tbl in ("patients", "conditions", "medications", "observations"):
            con.execute(f"CREATE TABLE research_export.{tbl} AS SELECT * FROM private.{tbl}")
    finally:
        con.execute("DETACH research_export")

    # Verify standalone research.duckdb contains ONLY the 4 private tables and preserves the answer.
    rcon = duckdb.connect(str(research_db_path), read_only=True)
    try:
        tables = sorted(
            r[0]
            for r in rcon.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'"
            ).fetchall()
        )
        if tables != ["conditions", "medications", "observations", "patients"]:
            raise RuntimeError(f"Unexpected tables in research.duckdb: {tables}")
        export_res = run_research_query_duckdb(rcon, schema="")
        clean_res = run_research_query_duckdb(con, schema="clean")
        if export_res["answer"] != clean_res["answer"]:
            raise RuntimeError("Research query mismatch in exported research.duckdb.")
    finally:
        rcon.close()

    return research_db_path


def run_privacy_canary_scan(
    con: duckdb.DuckDBPyConnection,
    research_db_path: Path,
    log_dir: Path | None = None,
) -> dict[str, Any]:
    """Scan research.duckdb and log files for leaked raw PII canaries without ever printing matches."""
    rcon = duckdb.connect(str(research_db_path), read_only=True)
    leak_count = 0
    checks_run = 0
    try:
        # Build in-memory canary sets (never printed, logged, or persisted).
        raw_patient_ids = {
            r[0].strip()
            for r in con.execute('SELECT DISTINCT "Id" FROM raw.patients WHERE "Id" IS NOT NULL').fetchall()
            if r[0] and r[0].strip()
        }
        raw_ssns = {
            r[0].strip()
            for r in con.execute('SELECT DISTINCT "SSN" FROM raw.patients WHERE "SSN" IS NOT NULL AND trim("SSN") <> \'\'').fetchall()
        }
        raw_drivers = {
            r[0].strip()
            for r in con.execute('SELECT DISTINCT "DRIVERS" FROM raw.patients WHERE "DRIVERS" IS NOT NULL AND trim("DRIVERS") <> \'\'').fetchall()
        }
        raw_passports = {
            r[0].strip()
            for r in con.execute('SELECT DISTINCT "PASSPORT" FROM raw.patients WHERE "PASSPORT" IS NOT NULL AND trim("PASSPORT") <> \'\'').fetchall()
        }
        raw_addresses = {
            r[0].strip()
            for r in con.execute('SELECT DISTINCT "ADDRESS" FROM raw.patients WHERE "ADDRESS" IS NOT NULL AND length(trim("ADDRESS")) >= 6').fetchall()
        }
        raw_full_names = {
            f"{(r[0] or '').strip()} {(r[1] or '').strip()}".strip()
            for r in con.execute('SELECT DISTINCT "FIRST", "LAST" FROM raw.patients').fetchall()
            if (r[0] or "").strip() and (r[1] or "").strip()
        }
        raw_other_ids = {
            r[0].strip()
            for r in con.execute(
                """
                SELECT DISTINCT "ENCOUNTER" FROM raw.conditions WHERE "ENCOUNTER" IS NOT NULL AND trim("ENCOUNTER") <> ''
                UNION
                SELECT DISTINCT "ENCOUNTER" FROM raw.medications WHERE "ENCOUNTER" IS NOT NULL AND trim("ENCOUNTER") <> ''
                UNION
                SELECT DISTINCT "ENCOUNTER" FROM raw.observations WHERE "ENCOUNTER" IS NOT NULL AND trim("ENCOUNTER") <> ''
                UNION
                SELECT DISTINCT "PAYER" FROM raw.medications WHERE "PAYER" IS NOT NULL AND trim("PAYER") <> ''
                """
            ).fetchall()
        }

        canaries = raw_patient_ids | raw_ssns | raw_drivers | raw_passports | raw_addresses | raw_full_names | raw_other_ids
        con.execute("DROP TABLE IF EXISTS _tmp_canaries")
        con.register("_df_canaries", pd.DataFrame({"val": list(canaries)}, dtype=str))
        try:
            con.execute("CREATE TEMP TABLE _tmp_canaries AS SELECT CAST(val AS VARCHAR) AS val FROM _df_canaries")
        finally:
            con.unregister("_df_canaries")

        # Verify zero forbidden PII column names exist in research.duckdb.
        forbidden_cols = {
            "id", "patient_id", "encounter_id", "payer_id",
            "ssn", "drivers", "passport", "prefix", "first", "first_name",
            "last", "last_name", "suffix", "maiden", "maiden_name",
            "address", "city", "state", "county", "zip", "lat", "lon", "birthplace",
        }
        for tbl in ("patients", "conditions", "medications", "observations"):
            cols = {r[0].lower() for r in rcon.execute(f"DESCRIBE {tbl}").fetchall()}
            checks_run += 1
            leak_count += len(cols & forbidden_cols)

        # Attach research.duckdb read-only to check exact matches across all VARCHAR columns in SQL.
        escaped = str(Path(research_db_path).resolve()).replace("'", "''")
        con.execute(f"ATTACH '{escaped}' AS _scan_db (READ_ONLY)")
        try:
            for tbl in ("patients", "conditions", "medications", "observations"):
                str_cols = [
                    r[0]
                    for r in rcon.execute(f"DESCRIBE {tbl}").fetchall()
                    if "CHAR" in r[1].upper() or "VARCHAR" in r[1].upper()
                ]
                for col in str_cols:
                    checks_run += 1
                    hits = int(
                        con.execute(
                            f"""
                            SELECT COUNT(*)
                            FROM _scan_db.{tbl} t
                            JOIN _tmp_canaries c ON t."{col}" = c.val
                            """
                        ).fetchone()[0]
                    )
                    leak_count += hits
        finally:
            con.execute("DETACH _scan_db")
            con.execute("DROP TABLE IF EXISTS _tmp_canaries")

        # Scan generated text logs/reports for direct sensitive identifiers (IDs, SSN, drivers, passport, full names).
        if log_dir is not None and Path(log_dir).is_dir():
            text_canaries = raw_patient_ids | raw_ssns | raw_drivers | raw_passports | raw_full_names | raw_addresses
            for path in sorted(Path(log_dir).iterdir()):
                if path.is_file() and path.suffix.lower() in (".csv", ".json", ".log", ".txt"):
                    checks_run += 1
                    content = path.read_text(encoding="utf-8", errors="ignore")
                    for c in text_canaries:
                        if c and c in content:
                            leak_count += 1
    finally:
        rcon.close()

    result = {
        "checks_run": checks_run,
        "leak_count": leak_count,
        "passed": leak_count == 0,
    }
    con.execute("CREATE SCHEMA IF NOT EXISTS audit")
    con.execute("DROP TABLE IF EXISTS audit.privacy_audit")
    con.execute(
        "CREATE TABLE audit.privacy_audit (checks_run INTEGER, leak_count INTEGER, passed BOOLEAN)"
    )
    con.execute(
        "INSERT INTO audit.privacy_audit VALUES (?, ?, ?)",
        [checks_run, leak_count, leak_count == 0],
    )
    if log_dir is not None:
        Path(log_dir).mkdir(parents=True, exist_ok=True)
        (Path(log_dir) / "privacy_audit.json").write_text(json.dumps(result, indent=2), encoding="utf-8")

    return result
