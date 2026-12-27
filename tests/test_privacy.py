"""Tests for Phase 5 pseudonymization, pre-shift age invariance, research.duckdb export, and leak canary scan."""

from __future__ import annotations

from pathlib import Path

import duckdb

from src.clean import clean_data
from src.config import REQUIRED_COLUMNS, get_pipeline_salt
from src.ingest import ingest_data
from src.privacy import build_private_schema, export_research_db, run_privacy_canary_scan
from src.query import run_research_query_duckdb


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    lines = [",".join(header)] + [",".join(r) for r in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _full_patient(pid: str, birth: str, first: str, last: str, ssn: str, addr: str) -> list[str]:
    row = [""] * len(REQUIRED_COLUMNS["patients"])
    row[0] = pid
    row[1] = birth
    row[3] = ssn
    row[4] = f"S{pid}"
    row[5] = f"P{pid}"
    row[7] = first
    row[8] = last
    row[14] = "F"
    row[16] = addr
    row[17] = "Boston"
    row[18] = "MA"
    row[20] = "02115"
    return row


def test_salt_auto_generated_and_saved_to_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("PIPELINE_SALT", raising=False)
    env_file = tmp_path / ".env"
    salt1, generated1 = get_pipeline_salt(env_path=env_file)
    assert generated1 is True
    assert env_file.is_file()
    assert f"PIPELINE_SALT={salt1}" in env_file.read_text(encoding="utf-8")

    monkeypatch.delenv("PIPELINE_SALT", raising=False)
    salt2, generated2 = get_pipeline_salt(env_path=env_file)
    assert generated2 is False
    assert salt2 == salt1


def test_leap_year_boundary_age_preserved_and_research_db_isolated(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    log_dir = tmp_path / "logs"
    research_db = tmp_path / "research.duckdb"
    data_dir.mkdir()

    # Patient born 2000-03-01 starts metformin on exact 18th birthday 2018-03-01.
    # Even if shifted across a leap year (e.g. -1 day -> 2000-02-29 and 2018-02-28),
    # pre-shift age_at_first_metformin stays 18.
    patients = []
    conditions = []
    medications = []
    observations = []
    for i in range(12):
        pid = f"RAW-PAT-{i}"
        patients.append(
            _full_patient(
                pid,
                "2000-03-01",
                f"AliceSecret{i}",
                f"VanceSecret{i}",
                f"999-01-{1000 + i}",
                f"{100 + i} Hidden Lane",
            )
        )
        conditions.append(["2017-01-01", "", pid, f"RAW-ENC-{i}", "44054006", "Diabetes"])
        medications.append(["2018-03-01T12:00:00Z", "", pid, f"RAW-PAY-{i}", f"RAW-ENC-{i}", "860975", "Metformin 500 MG", "1", "0", "1", "1", "", ""])
        observations.append(["2018-03-02T12:00:00Z", pid, f"RAW-ENC-{i}", "4548-4", "HbA1c", "6.5", "%", "numeric"])

    _write_csv(data_dir / "patients.csv", REQUIRED_COLUMNS["patients"], patients)
    _write_csv(data_dir / "conditions.csv", REQUIRED_COLUMNS["conditions"], conditions)
    _write_csv(data_dir / "medications.csv", REQUIRED_COLUMNS["medications"], medications)
    _write_csv(data_dir / "observations.csv", REQUIRED_COLUMNS["observations"], observations)

    con = duckdb.connect()
    ingest_data(con, data_dir, log_dir=log_dir)
    clean_data(con, log_dir=log_dir)

    # Run with multiple salts so at least one shifts across leap day.
    for test_salt in ("salt-alpha", "salt-beta", "salt-gamma", "salt-delta"):
        build_private_schema(con, salt=test_salt)
        ages = con.execute("SELECT DISTINCT age_at_first_metformin FROM private.patients").fetchall()
        assert ages == [(18,)]
        assert run_research_query_duckdb(con, schema="private")["answer"] == 12

    export_research_db(con, research_db)
    scan = run_privacy_canary_scan(con, research_db, log_dir=log_dir)
    assert scan["passed"] is True
    assert scan["leak_count"] == 0

    # Verify research.duckdb has ONLY the 4 private tables and zero raw/clean/audit schemas.
    rcon = duckdb.connect(str(research_db), read_only=True)
    tables = sorted(
        r[0]
        for r in rcon.execute(
            "SELECT table_schema || '.' || table_name FROM information_schema.tables"
        ).fetchall()
    )
    assert tables == ["main.conditions", "main.medications", "main.observations", "main.patients"]
    rcon.close()

    # Verify canary scanner catches an injected leak (without echoing it).
    rcon_rw = duckdb.connect(str(research_db))
    rcon_rw.execute(
        "UPDATE observations SET value_text = '999-01-1000' "
        "WHERE patient_pid = (SELECT patient_pid FROM observations ORDER BY patient_pid LIMIT 1)"
    )
    rcon_rw.close()
    bad_scan = run_privacy_canary_scan(con, research_db, log_dir=None)
    assert bad_scan["passed"] is False
    assert bad_scan["leak_count"] >= 1
