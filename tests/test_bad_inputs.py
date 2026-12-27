"""Phase 7: Bad-input, privacy-attack, and boundary tests ("break your own pipeline")."""

from __future__ import annotations

from pathlib import Path

import duckdb
from fastapi.testclient import TestClient

from src.api import PRIVACY_REFUSAL_DETAIL, create_app
from src.clean import clean_data, verify_single_unit_per_lab_code
from src.config import REQUIRED_COLUMNS
from src.ingest import ingest_data
from src.privacy import build_private_schema, export_research_db, run_privacy_canary_scan
from src.query import reconcile_research_query


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    lines = [",".join(header)] + [",".join(r) for r in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _patient_row(pid: str, birth: str, *, gender: str = "F", first: str = "TestF", last: str = "TestL", ssn: str = "") -> list[str]:
    row = [""] * len(REQUIRED_COLUMNS["patients"])
    row[0] = pid
    row[1] = birth
    row[3] = ssn
    row[7] = first
    row[8] = last
    row[14] = gender
    row[16] = "123 Secret Street"
    return row


def _build_bad_input_dataset(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    data_dir = tmp_path / "bad_data"
    log_dir = tmp_path / "logs"
    data_dir.mkdir()

    patients = []
    conditions = []
    medications = []
    observations = []

    # 12 clean adult diabetic patients on metformin with elevated HbA1c (>5.7%).
    # 2 of them have HbA1c = 5.8 (allows testing differencing: >5.7 -> 12 vs >5.8 -> 10, diff=2!).
    for i in range(12):
        pid = f"GOOD-{i}"
        gender = "M" if i == 0 else "F"
        patients.append(
            _patient_row(pid, "1985-06-15", gender=gender, first=f"SecretFirst{i}", last=f"SecretLast{i}", ssn=f"999-88-{2000 + i}")
        )
        conditions.append(["2019-01-01", "", pid, f"EC-{i}", "44054006", "Diabetes"])
        medications.append(["2020-01-10T22:00:00Z", "", pid, "PAY-1", f"EM-{i}", "860975", "Metformin 500 MG [Glucophage]", "1", "0", "1", "1", "", ""])
        val = "5.8" if i < 2 else "6.6"
        observations.append(["2020-01-11T01:00:00Z", pid, f"EO-{i}", "4548-4", "HbA1c", val, "%", "numeric"])

    # Bad input 1: Impossible birth date (must be rejected at ingestion; PII must not leak).
    patients.append(_patient_row("BAD-DATE", "2020-02-30", first="LeakyName", last="ShouldNotLog", ssn="999-77-9999"))

    # Bad input 2: Extra diabetes patient with wrong-unit HbA1c (mg/dL), impossible HbA1c (-1, 40), and impossible date.
    patients.append(_patient_row("BAD-LAB", "1980-01-01"))
    conditions.append(["2019-01-01", "", "BAD-LAB", "EC-BL", "44054006", "Diabetes"])
    medications.append(["2020-01-10T10:00:00Z", "2020-01-05T10:00:00Z", "BAD-LAB", "PAY-1", "EM-BL", "860975", "Metformin 500 MG", "1", "0", "1", "1", "", ""])
    observations.append(["2020-01-15T10:00:00Z", "BAD-LAB", "EO-1", "4548-4", "HbA1c", "150", "mg/dL", "numeric"])   # wrong unit
    observations.append(["2020-01-16T10:00:00Z", "BAD-LAB", "EO-2", "4548-4", "HbA1c", "-1.5", "%", "numeric"])     # negative
    observations.append(["2020-01-17T10:00:00Z", "BAD-LAB", "EO-3", "4548-4", "HbA1c", "40.0", "%", "numeric"])     # > 30%
    observations.append(["2020-02-30T10:00:00Z", "BAD-LAB", "EO-4", "4548-4", "HbA1c", "7.0", "%", "numeric"])      # impossible date

    # Bad input 3: Orphan patient records across clinical tables (must be rejected in cleaning).
    conditions.append(["2019-01-01", "", "UNKNOWN-PAT", "EC-O", "44054006", "Diabetes"])
    medications.append(["2020-01-10T10:00:00Z", "", "UNKNOWN-PAT", "PAY-1", "EM-O", "860975", "Metformin 500 MG", "1", "0", "1", "1", "", ""])
    observations.append(["2020-01-15T10:00:00Z", "UNKNOWN-PAT", "EO-O", "4548-4", "HbA1c", "7.5", "%", "numeric"])

    # Bad input 4: Exact duplicate observation (must be removed AND logged in audit.rejected_rows).
    observations.append(["2020-01-11T01:00:00Z", "GOOD-0", "EO-0", "4548-4", "HbA1c", "5.8", "%", "numeric"])

    # Bad input 5: Malformed CSV rows (too few columns in conditions; too many columns in patients).
    conditions.append(["only", "two"])
    patients.append(["extra"] * (len(REQUIRED_COLUMNS["patients"]) + 3))

    # Bad input 6: Patient under 18, same-day HbA1c, and exact 5.7% HbA1c (none should count).
    patients.append(_patient_row("MINOR-PAT", "2002-01-11"))
    conditions.append(["2019-01-01", "", "MINOR-PAT", "EC-M", "44054006", "Diabetes"])
    medications.append(["2020-01-10T10:00:00Z", "", "MINOR-PAT", "PAY-1", "EM-M", "860975", "Metformin 500 MG", "1", "0", "1", "1", "", ""])
    observations.append(["2020-01-12T10:00:00Z", "MINOR-PAT", "EO-M", "4548-4", "HbA1c", "8.0", "%", "numeric"])

    patients.append(_patient_row("EXACT57-PAT", "1980-01-01"))
    conditions.append(["2019-01-01", "", "EXACT57-PAT", "EC-57", "44054006", "Diabetes"])
    medications.append(["2020-01-10T01:00:00Z", "", "EXACT57-PAT", "PAY-1", "EM-57", "860975", "Metformin 500 MG", "1", "0", "1", "1", "", ""])
    observations.append(["2020-01-10T23:00:00Z", "EXACT57-PAT", "EO-57a", "4548-4", "HbA1c", "8.0", "%", "numeric"])  # same day
    observations.append(["2020-01-11T01:00:00Z", "EXACT57-PAT", "EO-57b", "4548-4", "HbA1c", "5.7", "%", "numeric"])  # exact 5.7

    # 10 extra non-qualifying background patients so total (25) - qualifying (12) = 13 >= 10
    # (prevents the known-total complement guard from refusing the 12-patient cohort).
    for i in range(10):
        patients.append(_patient_row(f"BG-{i}", "1990-01-01", gender="F"))

    _write_csv(data_dir / "patients.csv", REQUIRED_COLUMNS["patients"], patients)
    _write_csv(data_dir / "conditions.csv", REQUIRED_COLUMNS["conditions"], conditions)
    _write_csv(data_dir / "medications.csv", REQUIRED_COLUMNS["medications"], medications)
    _write_csv(data_dir / "observations.csv", REQUIRED_COLUMNS["observations"], observations)

    db_path = tmp_path / "clinical_platform.duckdb"
    research_db = tmp_path / "research.duckdb"
    return data_dir, log_dir, db_path, research_db


def test_pipeline_defends_against_all_bad_inputs_and_attacks(tmp_path: Path) -> None:
    data_dir, log_dir, db_path, research_db = _build_bad_input_dataset(tmp_path)
    state_db = tmp_path / "api_state.sqlite"

    con = duckdb.connect(str(db_path))
    ingest_summary = ingest_data(con, data_dir, log_dir=log_dir)
    clean_summary = clean_data(con, log_dir=log_dir)
    qr = reconcile_research_query(con, data_dir, log_dir=log_dir)
    build_private_schema(con, salt="bad-input-test-salt")
    export_research_db(con, research_db)
    scan = run_privacy_canary_scan(con, research_db, log_dir=log_dir)

    # 1. Ingestion rejects impossible dates and malformed CSV rows.
    assert ingest_summary["tables"]["patients"]["reasons"]["invalid_birthdate"] == 1
    assert ingest_summary["tables"]["patients"]["reasons"]["malformed_csv_row"] == 1
    assert ingest_summary["tables"]["conditions"]["reasons"]["malformed_csv_row"] == 1
    assert ingest_summary["tables"]["observations"]["reasons"]["invalid_date"] == 1

    # 2. Cleaning rejects orphans, wrong units, impossible HbA1c values, and logs exact duplicates.
    reasons = dict(
        con.execute("SELECT reason, COUNT(*) FROM audit.rejected_rows WHERE stage = 'clean' GROUP BY 1").fetchall()
    )
    assert reasons["orphan_patient"] == 3
    assert reasons["incompatible_unit"] == 1
    assert reasons["out_of_range_value"] == 2
    assert reasons["exact_duplicate"] == 1
    assert con.execute("SELECT COUNT(*) FROM clean.medications WHERE stop_before_start_flag").fetchone()[0] == 1
    assert all(v["balanced"] for v in clean_summary["row_balance"].values())
    assert verify_single_unit_per_lab_code(con) == []

    # 3. Research query matches independently across raw CSV pandas and DuckDB SQL = 12 (no bad row counted!).
    assert qr["methods_match"] is True
    assert qr["display_answer"] == "12"

    # 4. Zero PII leaks in research.duckdb or logs (including rejected bad patient's name/SSN).
    assert scan["passed"] is True
    assert scan["leak_count"] == 0
    reject_text = (log_dir / "rejected_rows.csv").read_text(encoding="utf-8")
    assert "LeakyName" not in reject_text
    assert "999-77-9999" not in reject_text
    assert "BAD-DATE" not in reject_text
    assert "UNKNOWN-PAT" not in reject_text
    con.close()

    # 5. API security tests: research question first -> allowed (12).
    client = TestClient(create_app(research_db_path=research_db, state_db_path=state_db))
    assert client.get("/api/research-question").json()["count"] == 12

    # Singling out 1 patient (male + diabetes = 1 < 10) -> 403 uniform refusal.
    r_one = client.post("/api/count", json={"condition_code": "44054006", "gender": "M"})
    assert r_one.status_code == 403
    assert r_one.json()["detail"] == PRIVACY_REFUSAL_DETAIL

    # Zero-patient query -> 403 uniform refusal (does not leak 0 vs 1..9).
    r_zero = client.post("/api/count", json={"condition_code": "999999999"})
    assert r_zero.status_code == 403
    assert r_zero.json()["detail"] == PRIVACY_REFUSAL_DETAIL

    # Differencing attack (>5.8 -> 10, diff=2 from 12) -> 403 uniform refusal.
    r_diff = client.post(
        "/api/count",
        json={
            "condition_code": "44054006",
            "drug_name": "metformin",
            "min_age_at_first_drug": 18,
            "lab_code": "4548-4",
            "lab_op": "gt",
            "lab_value": 5.8,
            "after_first_drug": True,
        },
    )
    assert r_diff.status_code == 403
    assert r_diff.json()["detail"] == PRIVACY_REFUSAL_DETAIL

    # SQL injection / unapproved filter attempts -> 422 rejected at schema validation.
    assert client.post("/api/count", json={"condition_code": "44054006' OR '1'='1"}).status_code == 422
    assert client.post("/api/count", json={"drug_name": "metformin'; DROP TABLE patients;--"}).status_code == 422
    assert client.post("/api/count", json={"condition_code": "44054006", "extra_field": "x"}).status_code == 422
