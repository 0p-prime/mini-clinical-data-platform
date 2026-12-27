"""Tests for Phase 2 ingestion and rejected-row logging."""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from src.config import REQUIRED_COLUMNS
from src.ingest import ingest_data


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    lines = [",".join(header)] + [",".join(r) for r in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _minimal_patient(pid: str = "PAT-1", birth: str = "1980-05-10", death: str = "") -> list[str]:
    row = [""] * len(REQUIRED_COLUMNS["patients"])
    row[0] = pid
    row[1] = birth
    row[2] = death
    row[14] = "F"
    return row


def test_ingest_loads_valid_and_logs_rejects_without_pii(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    log_dir = tmp_path / "logs"
    data_dir.mkdir()

    secret_name = "ZorgonSecretName"
    p_bad = _minimal_patient("PAT-BAD", "1990-02-30")
    p_bad[7] = secret_name
    p_death_before = _minimal_patient("PAT-DB", "1990-05-10", "1989-01-01")
    p_ok = _minimal_patient("PAT-1", "1980-05-10")
    _write_csv(data_dir / "patients.csv", REQUIRED_COLUMNS["patients"], [p_ok, p_bad, p_death_before])

    _write_csv(
        data_dir / "conditions.csv",
        REQUIRED_COLUMNS["conditions"],
        [
            ["2020-01-01", "", "PAT-1", "ENC-1", "44054006", "Diabetes"],
            ["2020-13-01", "", "PAT-1", "ENC-1", "44054006", "Diabetes"],
            ["2020-01-01", "", "", "ENC-1", "44054006", "Diabetes"],
        ],
    )
    _write_csv(
        data_dir / "medications.csv",
        REQUIRED_COLUMNS["medications"],
        [
            ["2020-02-01T12:00:00Z", "", "PAT-1", "PAY-1", "ENC-1", "860975", "Metformin 500 MG", "1", "0", "1", "1", "", ""],
            ["2020-02-01T12:00:00Z", "bad-date", "PAT-1", "PAY-1", "ENC-1", "860975", "Metformin 500 MG", "1", "0", "1", "1", "", ""],
        ],
    )
    _write_csv(
        data_dir / "observations.csv",
        REQUIRED_COLUMNS["observations"],
        [
            ["2020-03-01T08:00:00Z", "PAT-1", "ENC-1", "4548-4", "HbA1c", "6.4", "%", "numeric"],
            ["2020-03-01T08:00:00Z", "PAT-1", "ENC-1", "4548-4", "HbA1c", "NaN", "%", "numeric"],
            ["2020-03-01T08:00:00Z", "PAT-1", "ENC-1", "4548-4", "HbA1c", "abc", "%", "numeric"],
            ["2020-03-01T08:00:00Z", "PAT-1", "ENC-1", "4548-4", "HbA1c", "", "%", "numeric"],
        ],
    )

    con = duckdb.connect()
    summary = ingest_data(con, data_dir, log_dir=log_dir)

    assert summary["tables"]["patients"]["loaded_rows"] == 1
    assert summary["tables"]["patients"]["rejected_rows"] == 2
    assert summary["tables"]["conditions"]["loaded_rows"] == 1
    assert summary["tables"]["conditions"]["rejected_rows"] == 2
    assert summary["tables"]["medications"]["loaded_rows"] == 1
    assert summary["tables"]["medications"]["rejected_rows"] == 1
    assert summary["tables"]["observations"]["loaded_rows"] == 1
    assert summary["tables"]["observations"]["rejected_rows"] == 3
    assert summary["total_rejected"] == 8

    # Ensure zero PII leaks into rejected_rows.csv or ingest_summary.json.
    reject_csv_text = (log_dir / "rejected_rows.csv").read_text(encoding="utf-8")
    summary_text = (log_dir / "ingest_summary.json").read_text(encoding="utf-8")
    assert secret_name not in reject_csv_text
    assert "PAT-BAD" not in reject_csv_text
    assert secret_name not in summary_text


def test_ingest_handles_malformed_csv_row_count(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    _write_csv(data_dir / "patients.csv", REQUIRED_COLUMNS["patients"], [_minimal_patient("PAT-1")])
    _write_csv(data_dir / "conditions.csv", REQUIRED_COLUMNS["conditions"], [["2020-01-01", "", "PAT-1", "E1", "44054006", "Diabetes"], ["broken", "row"]])
    _write_csv(data_dir / "medications.csv", REQUIRED_COLUMNS["medications"], [])
    _write_csv(data_dir / "observations.csv", REQUIRED_COLUMNS["observations"], [])

    con = duckdb.connect()
    summary = ingest_data(con, data_dir)
    assert summary["tables"]["conditions"]["loaded_rows"] == 1
    assert summary["tables"]["conditions"]["rejected_rows"] == 1
    assert summary["tables"]["conditions"]["reasons"] == {"malformed_csv_row": 1}


def test_ingest_missing_required_column_raises(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    _write_csv(data_dir / "patients.csv", ["Id", "BIRTHDATE"], [["PAT-1", "1980-01-01"]])
    con = duckdb.connect()
    with pytest.raises(ValueError, match="missing required columns"):
        ingest_data(con, data_dir)
