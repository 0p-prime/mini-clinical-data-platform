"""Tests for Phase 3 cleaning and normalization rules."""

from __future__ import annotations

from pathlib import Path

import duckdb

from src.clean import clean_data
from src.config import REQUIRED_COLUMNS
from src.ingest import ingest_data


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    lines = [",".join(header)] + [",".join(r) for r in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _patient_row(pid: str, birth: str, death: str = "") -> list[str]:
    row = [""] * len(REQUIRED_COLUMNS["patients"])
    row[0] = pid
    row[1] = birth
    row[2] = death
    row[14] = "M"
    return row


def test_clean_rules_dedup_brand_units_orphan_and_stop_before_start(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    log_dir = tmp_path / "logs"
    data_dir.mkdir()

    _write_csv(
        data_dir / "patients.csv",
        REQUIRED_COLUMNS["patients"],
        [
            _patient_row("P1", "1980-01-01", "2021-01-01"),
            _patient_row("P1", "1980-01-01", "2021-01-01"),  # exact duplicate
        ],
    )
    _write_csv(
        data_dir / "conditions.csv",
        REQUIRED_COLUMNS["conditions"],
        [
            ["2020-01-01", "", "P1", "E1", "44054006", "Diabetes"],
            ["2020-01-01", "", "GHOST", "E2", "44054006", "Diabetes"],  # orphan
            ["1979-01-01", "", "P1", "E3", "44054006", "Diabetes"],     # before birth
        ],
    )
    _write_csv(
        data_dir / "medications.csv",
        REQUIRED_COLUMNS["medications"],
        [
            ["2020-02-10T23:55:00Z", "2020-02-05T10:00:00Z", "P1", "PAY1", "E1", "860975", "Metformin  500 MG [Glucophage]", "1", "0", "1", "1", "", ""],
            ["2020-02-10T23:55:00Z", "", "GHOST", "PAY1", "E1", "860975", "Metformin 500 MG", "1", "0", "1", "1", "", ""],
        ],
    )
    _write_csv(
        data_dir / "observations.csv",
        REQUIRED_COLUMNS["observations"],
        [
            # Exact duplicate pair in %
            ["2020-03-01T08:00:00Z", "P1", "", "4548-4", "HbA1c", "6.2", "%", "numeric"],
            ["2020-03-01T08:00:00Z", "P1", "", "4548-4", "HbA1c", "6.2", "%", "numeric"],
            # Convertible mmol/mol -> % (42 mmol/mol ≈ 5.993%)
            ["2020-04-01T08:00:00Z", "P1", "", "4548-4", "HbA1c", "42", "mmol/mol", "numeric"],
            # Wrong/unconvertible unit -> rejected
            ["2020-05-01T08:00:00Z", "P1", "", "4548-4", "HbA1c", "120", "mg/dL", "numeric"],
            # Impossible value -> rejected
            ["2020-06-01T08:00:00Z", "P1", "", "4548-4", "HbA1c", "-2.0", "%", "numeric"],
            # Literal 'null' unit on text observation -> SQL NULL
            ["2021-01-02T08:00:00Z", "P1", "", "69453-9", "Cause of Death", "unknown", "null", "text"],
            # Globulin 10834-0: <10 g/L treated as mislabelled g/dL (factor 1); >=10 g/L converted (/10); genuine g/dL kept.
            ["2020-07-01T08:00:00Z", "P1", "", "10834-0", "Globulin [Mass/volume] in Serum by calculation", "3.0", "g/L", "numeric"],
            ["2020-07-02T08:00:00Z", "P1", "", "10834-0", "Globulin [Mass/volume] in Serum by calculation", "30", "g/L", "numeric"],
            ["2020-07-03T08:00:00Z", "P1", "", "10834-0", "Globulin", "3.1", "g/dL", "numeric"],
            # Majority mL/min on 33914-3 must still target canonical mL/min/{1.73_m2} (never falsely rejected).
            ["2020-07-04T08:00:00Z", "P1", "", "33914-3", "GFR", "85", "mL/min", "numeric"],
            ["2020-07-05T08:00:00Z", "P1", "", "33914-3", "GFR", "88", "mL/min", "numeric"],
            # Text code with mixed blank unit and {nominal} must not fail numeric single-unit check.
            ["2020-07-06T08:00:00Z", "P1", "", "5767-9", "Appearance of Urine", "Clear", "{nominal}", "text"],
            ["2020-07-07T08:00:00Z", "P1", "", "5767-9", "Appearance of Urine", "Clear", "", "text"],
        ],
    )

    con = duckdb.connect()
    ingest_data(con, data_dir, log_dir=log_dir)
    summary = clean_data(con, log_dir=log_dir)
    rule_map = {(r["table"], r["rule"]): r["rows_affected"] for r in summary["rules"]}

    assert summary["clean_row_counts"] == {
        "patients": 1,
        "conditions": 1,
        "medications": 1,
        "observations": 10,
    }
    assert rule_map[("patients", "exact_duplicate")] == 1
    assert rule_map[("conditions", "orphan_patient")] == 1
    assert rule_map[("conditions", "event_before_birth")] == 1
    assert rule_map[("medications", "strip_brand_names")] == 1
    assert rule_map[("medications", "stop_before_start")] == 1
    assert rule_map[("observations", "exact_duplicate")] == 1
    assert rule_map[("observations", "unit_converted")] == 5
    assert rule_map[("observations", "incompatible_unit")] == 1
    assert rule_map[("observations", "out_of_range_value")] == 1
    assert rule_map[("observations", "post_death_admin_event")] == 1

    med_row = con.execute(
        "SELECT start_date, stop_date, generic_drug_name, stop_before_start_flag FROM clean.medications"
    ).fetchone()
    assert str(med_row[0]) == "2020-02-10"  # calendar date as written, no timezone shift
    assert med_row[1] is None
    assert med_row[2] == "metformin 500 mg"
    assert med_row[3] is True

    hba1c_vals = con.execute(
        "SELECT obs_date, value_num, unit FROM clean.observations WHERE code = '4548-4' ORDER BY obs_date"
    ).fetchall()
    assert len(hba1c_vals) == 2
    assert hba1c_vals[1][2] == "%"
    assert abs(hba1c_vals[1][1] - ((42 / 10.929) + 2.15)) < 0.001

    cod_row = con.execute(
        "SELECT unit, post_death_flag, is_post_death_admin_code FROM clean.observations WHERE code = '69453-9'"
    ).fetchone()
    assert cod_row == (None, True, True)

    glob_rows = con.execute(
        "SELECT value_num, unit FROM clean.observations WHERE code = '10834-0' ORDER BY obs_date"
    ).fetchall()
    assert glob_rows == [(3.0, "g/dL"), (3.0, "g/dL"), (3.1, "g/dL")]

    gfr_rows = con.execute(
        "SELECT value_num, unit FROM clean.observations WHERE code = '33914-3' ORDER BY obs_date"
    ).fetchall()
    assert gfr_rows == [(85.0, "mL/min/{1.73_m2}"), (88.0, "mL/min/{1.73_m2}")]

    # Every numeric lab code must have strictly one unit after cleaning (text codes may have optional blank units).
    assert summary["single_unit_per_lab_code"] is True
    assert con.execute(
        "SELECT code FROM clean.observations WHERE value_type = 'numeric' GROUP BY code HAVING COUNT(DISTINCT coalesce(unit, '<NULL>')) > 1"
    ).fetchall() == []

    # Every removed row (including exact duplicates) must be recorded in audit.rejected_rows.
    assert all(v["balanced"] for v in summary["row_balance"].values())
    clean_reasons = dict(
        con.execute(
            "SELECT reason, COUNT(*) FROM audit.rejected_rows WHERE stage = 'clean' GROUP BY 1"
        ).fetchall()
    )
    assert clean_reasons["exact_duplicate"] == 2  # 1 patient + 1 observation
    assert clean_reasons["orphan_patient"] == 2   # 1 condition + 1 medication
    assert clean_reasons["event_before_birth"] == 1
    assert clean_reasons["incompatible_unit"] == 1
    assert clean_reasons["out_of_range_value"] == 1

    assert (log_dir / "cleaning_rules.csv").is_file()
    assert (log_dir / "rejected_rows.csv").is_file()
