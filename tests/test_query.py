"""Tests for Phase 4 research query, raw-CSV pandas cross-check, and safe breakdown suppression."""

from __future__ import annotations

from pathlib import Path

import duckdb

from src.clean import clean_data
from src.config import REQUIRED_COLUMNS
from src.ingest import ingest_data
from src.query import reconcile_research_query, safe_format_breakdown


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    lines = [",".join(header)] + [",".join(r) for r in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _patient_row(pid: str, birth: str) -> list[str]:
    row = [""] * len(REQUIRED_COLUMNS["patients"])
    row[0] = pid
    row[1] = birth
    row[14] = "F"
    return row


def test_query_reconciles_duckdb_and_pandas_raw_csv(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    patients = []
    conditions = []
    medications = []
    observations = []

    # 12 qualifying adult patients (count >= 10 so display_answer is exact).
    for i in range(12):
        pid = f"QUAL-{i}"
        patients.append(_patient_row(pid, "1980-05-10"))
        conditions.append(["2019-01-01", "", pid, f"E{i}", "44054006", "Diabetes"])
        medications.append(["2020-05-10T23:59:59Z", "", pid, "PAY1", f"E{i}", "999999", "Metformin 500 MG [BrandX]", "1", "0", "1", "1", "", ""])
        # Use mmol/mol on one patient to confirm independent conversion works (42 mmol/mol ≈ 5.99%).
        if i == 0:
            observations.append(["2020-05-11T00:00:01Z", pid, "", "4548-4", "HbA1c", "42", "mmol/mol", "numeric"])
        else:
            observations.append(["2020-05-11T00:00:01Z", pid, "", "4548-4", "HbA1c", "5.8", "%", "numeric"])

    # Non-qualifying edge cases:
    # (a) under 18 at first metformin by 1 day
    patients.append(_patient_row("YOUNG", "2002-05-11"))
    conditions.append(["2019-01-01", "", "YOUNG", "EY", "44054006", "Diabetes"])
    medications.append(["2020-05-10T10:00:00Z", "", "YOUNG", "PAY1", "EY", "860975", "Metformin 500 MG", "1", "0", "1", "1", "", ""])
    observations.append(["2020-06-01T10:00:00Z", "YOUNG", "", "4548-4", "HbA1c", "7.0", "%", "numeric"])

    # (b) same-day HbA1c > 5.7 (not strictly later day)
    patients.append(_patient_row("SAMEDAY", "1980-01-01"))
    conditions.append(["2019-01-01", "", "SAMEDAY", "ES", "44054006", "Diabetes"])
    medications.append(["2020-05-10T01:00:00Z", "", "SAMEDAY", "PAY1", "ES", "860975", "Metformin 500 MG", "1", "0", "1", "1", "", ""])
    observations.append(["2020-05-10T23:00:00Z", "SAMEDAY", "", "4548-4", "HbA1c", "7.0", "%", "numeric"])

    # (c) exact 5.7% after first metformin (not strictly above 5.7%)
    patients.append(_patient_row("EXACT57", "1980-01-01"))
    conditions.append(["2019-01-01", "", "EXACT57", "EE", "44054006", "Diabetes"])
    medications.append(["2020-05-10T01:00:00Z", "", "EXACT57", "PAY1", "EE", "860975", "Metformin 500 MG", "1", "0", "1", "1", "", ""])
    observations.append(["2020-05-12T01:00:00Z", "EXACT57", "", "4548-4", "HbA1c", "5.7", "%", "numeric"])

    _write_csv(data_dir / "patients.csv", REQUIRED_COLUMNS["patients"], patients)
    _write_csv(data_dir / "conditions.csv", REQUIRED_COLUMNS["conditions"], conditions)
    _write_csv(data_dir / "medications.csv", REQUIRED_COLUMNS["medications"], medications)
    _write_csv(data_dir / "observations.csv", REQUIRED_COLUMNS["observations"], observations)

    con = duckdb.connect()
    ingest_data(con, data_dir)
    clean_data(con)
    report = reconcile_research_query(con, data_dir)
    assert report["methods_match"] is True
    assert report["display_answer"] == "12"
    # Breakdown must never expose 1..9 or differences in 1..9 (15->15 OK, 15->12 diff=3 suppressed!)
    disp = {row["step"]: row["display_count"] for row in report["safe_breakdown"]}
    assert disp["HbA1c > 5.7% after first metformin date"] == "suppressed"


def test_safe_format_breakdown_hides_counts_and_diffs_1_to_9() -> None:
    steps = [
        ("Step A", 100),
        ("Step B", 95),   # diff 5 -> suppressed
        ("Step C", 92),   # diff from 100 is 8 -> suppressed
        ("Step D", 60),   # diff from 100 is 40 -> shown
        ("Step E", 7),    # count 7 in [1,9] -> "<10"
    ]
    out = safe_format_breakdown(steps)
    assert out[0]["display_count"] == "100"
    assert out[1]["display_count"] == "suppressed"
    assert out[2]["display_count"] == "suppressed"
    assert out[3]["display_count"] == "60"
    assert out[4]["display_count"] == "<10"
