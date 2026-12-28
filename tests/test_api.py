"""Tests for Phase 6 FastAPI count API, suppression, persistent differencing guard, and fixed filters."""

from __future__ import annotations

from pathlib import Path

import duckdb
from fastapi.testclient import TestClient

from src.api import PRIVACY_REFUSAL_DETAIL, create_app
from src.clean import clean_data
from src.config import REQUIRED_COLUMNS
from src.ingest import ingest_data
from src.privacy import build_private_schema, export_research_db


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    lines = [",".join(header)] + [",".join(r) for r in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _patient_row(pid: str, birth: str, gender: str = "F") -> list[str]:
    row = [""] * len(REQUIRED_COLUMNS["patients"])
    row[0] = pid
    row[1] = birth
    row[14] = gender
    return row


def _build_fixture_research_db(tmp_path: Path) -> Path:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    patients, conditions, medications, observations = [], [], [], []
    # 15 qualifying patients: 12 with HbA1c = 6.5, 3 with HbA1c = 5.9 (so >5.7 -> 15, >6.0 -> 12, diff=3!)
    for i in range(15):
        pid = f"P-{i}"
        gender = "M" if i == 0 else "F"
        patients.append(_patient_row(pid, "1980-01-01", gender=gender))
        conditions.append(["2019-01-01", "", pid, f"E{i}", "44054006", "Diabetes"])
        medications.append(["2020-01-01T10:00:00Z", "", pid, "PAY1", f"E{i}", "860975", "Metformin 500 MG", "1", "0", "1", "1", "", ""])
        val = "5.9" if i < 3 else "6.5"
        observations.append(["2020-01-02T10:00:00Z", pid, f"E{i}", "4548-4", "HbA1c", val, "%", "numeric"])
    # 12 additional diabetes-only patients (no metformin) -> total diabetes = 27 (diff from 15 is 12 >= 10!)
    for i in range(15, 27):
        pid = f"P-{i}"
        patients.append(_patient_row(pid, "1980-01-01", gender="F"))
        conditions.append(["2019-01-01", "", pid, f"E{i}", "44054006", "Diabetes"])

    _write_csv(data_dir / "patients.csv", REQUIRED_COLUMNS["patients"], patients)
    _write_csv(data_dir / "conditions.csv", REQUIRED_COLUMNS["conditions"], conditions)
    _write_csv(data_dir / "medications.csv", REQUIRED_COLUMNS["medications"], medications)
    _write_csv(data_dir / "observations.csv", REQUIRED_COLUMNS["observations"], observations)

    con = duckdb.connect()
    ingest_data(con, data_dir)
    clean_data(con)
    build_private_schema(con, salt="api-test-salt")
    research_db = tmp_path / "research.duckdb"
    export_research_db(con, research_db)
    con.close()
    return research_db


def test_api_suppression_differencing_persistence_and_uniform_errors(tmp_path: Path) -> None:
    research_db = _build_fixture_research_db(tmp_path)
    state_db = tmp_path / "api_state.sqlite"
    client = TestClient(create_app(research_db_path=research_db, state_db_path=state_db))

    assert client.get("/health").json() == {"status": "ok"}

    # 1. Research question first on a fresh query history -> allowed (15).
    rq = client.get("/api/research-question")
    assert rq.status_code == 200
    assert rq.json()["count"] == 15

    # 2. Differencing attack with adjacent HbA1c threshold (>6.0 -> 12, diff=3) -> refused with uniform message.
    diff_resp = client.post(
        "/api/count",
        json={
            "condition_code": "44054006",
            "drug_name": "metformin",
            "min_age_at_first_drug": 18,
            "lab_code": "4548-4",
            "lab_op": "gt",
            "lab_value": 6.0,
            "after_first_drug": True,
        },
    )
    assert diff_resp.status_code == 403
    assert diff_resp.json()["detail"] == PRIVACY_REFUSAL_DETAIL

    # 3. Single-patient query (male + diabetes = 1 < 10) -> identical uniform 403 message.
    small_resp = client.post("/api/count", json={"condition_code": "44054006", "gender": "M"})
    assert small_resp.status_code == 403
    assert small_resp.json()["detail"] == PRIVACY_REFUSAL_DETAIL

    # 4. Restart simulation: new FastAPI app instance sharing same state_db must STILL block differencing!
    restarted_client = TestClient(create_app(research_db_path=research_db, state_db_path=state_db))
    diff_after_restart = restarted_client.post(
        "/api/count",
        json={
            "condition_code": "44054006",
            "drug_name": "metformin",
            "lab_code": "4548-4",
            "lab_op": "gt",
            "lab_value": 6.0,
            "after_first_drug": True,
        },
    )
    assert diff_after_restart.status_code == 403
    assert diff_after_restart.json()["detail"] == PRIVACY_REFUSAL_DETAIL

    # 5. Unrelated broader query (diabetes only = 27, diff from 15 is 12 >= 10) -> allowed!
    broad_resp = restarted_client.post("/api/count", json={"condition_code": "44054006"})
    assert broad_resp.status_code == 200
    assert broad_resp.json()["count"] == 27

    # 6. Exact replay of research question -> allowed!
    assert restarted_client.get("/api/research-question").status_code == 200

    # 7. Reverse check: /api/research-question itself is blocked if a differing query ran first.
    state_db2 = tmp_path / "api_state2.sqlite"
    fresh = TestClient(create_app(research_db_path=research_db, state_db_path=state_db2))
    assert fresh.post(
        "/api/count",
        json={
            "condition_code": "44054006",
            "drug_name": "metformin",
            "lab_code": "4548-4",
            "lab_op": "gt",
            "lab_value": 6.0,
            "after_first_drug": True,
        },
    ).status_code == 200
    rq_blocked = fresh.get("/api/research-question")
    assert rq_blocked.status_code == 403
    assert rq_blocked.json()["detail"] == PRIVACY_REFUSAL_DETAIL

    # 8. Extra/unapproved filter rejected with 422.
    bad_field = restarted_client.post("/api/count", json={"condition_code": "44054006", "raw_sql": "1=1"})
    assert bad_field.status_code == 422


def test_root_ui_loads(tmp_path: Path) -> None:
    research_db = _build_fixture_research_db(tmp_path)
    state_db = tmp_path / "api_state_ui.sqlite"
    client = TestClient(create_app(research_db_path=research_db, state_db_path=state_db))

    resp = client.get("/")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert "Dumroo" in resp.text
    assert "/static/styles.css" in resp.text
    assert "/static/app.js" in resp.text

    css_resp = client.get("/static/styles.css")
    js_resp = client.get("/static/app.js")
    assert css_resp.status_code == 200
    assert js_resp.status_code == 200
    assert "http://" not in css_resp.text and "https://" not in css_resp.text
    # Pipeline summary endpoint must not run any count query or touch answered_queries.
    sum_resp = client.get("/api/pipeline-summary")
    assert sum_resp.status_code == 200
    assert "available" in sum_resp.json()
    # Ensure no count queries ran just from loading "/" or "/api/pipeline-summary".
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(str(state_db))) as conn:
        assert conn.execute("SELECT COUNT(*) FROM answered_queries").fetchone()[0] == 0


def test_api_refuses_count_subtractable_from_known_total(tmp_path: Path) -> None:
    data_dir = tmp_path / "comp_data"
    data_dir.mkdir()
    # 20 total patients: 17 F, 3 M (so count(F)=17 exposes 20-17=3 M via known total 20!).
    patients, conditions = [], []
    for i in range(20):
        pid = f"CP-{i}"
        gender = "M" if i < 3 else "F"
        patients.append(_patient_row(pid, "1980-01-01", gender=gender))
        # Also give 10 patients condition 44054006 (20-10=10 >= 10 -> allowed!).
        if i < 10:
            conditions.append(["2019-01-01", "", pid, f"CE-{i}", "44054006", "Diabetes"])

    _write_csv(data_dir / "patients.csv", REQUIRED_COLUMNS["patients"], patients)
    _write_csv(data_dir / "conditions.csv", REQUIRED_COLUMNS["conditions"], conditions)
    _write_csv(data_dir / "medications.csv", REQUIRED_COLUMNS["medications"], [])
    _write_csv(data_dir / "observations.csv", REQUIRED_COLUMNS["observations"], [])

    con = duckdb.connect()
    ingest_data(con, data_dir)
    clean_data(con)
    build_private_schema(con, salt="complement-test-salt")
    research_db = tmp_path / "comp_research.duckdb"
    export_research_db(con, research_db)
    con.close()

    client = TestClient(create_app(research_db_path=research_db, state_db_path=tmp_path / "comp_state.sqlite"))

    # Direct small count (3 M) -> 403 uniform refusal.
    r_m = client.post("/api/count", json={"gender": "M"})
    assert r_m.status_code == 403
    assert r_m.json()["detail"] == PRIVACY_REFUSAL_DETAIL

    # Complement count (17 F, leaving 20-17=3) -> 403 uniform refusal!
    r_f = client.post("/api/count", json={"gender": "F"})
    assert r_f.status_code == 403
    assert r_f.json()["detail"] == PRIVACY_REFUSAL_DETAIL

    # Boundary allowed: 10 patients (20-10=10 >= 10) -> 200.
    r_ok = client.post("/api/count", json={"condition_code": "44054006"})
    assert r_ok.status_code == 200
    assert r_ok.json()["count"] == 10


def test_api_parameterized_research_question_guards(tmp_path: Path) -> None:
    research_db = _build_fixture_research_db(tmp_path)
    state_db = tmp_path / "api_state_param.sqlite"
    client = TestClient(create_app(research_db_path=research_db, state_db_path=state_db))

    # Default reproduces 15 (27-15=12 >= 10).
    r_def = client.get("/api/research-question")
    assert r_def.status_code == 200
    assert r_def.json()["count"] == 15

    # Adjacent threshold (>6.0 -> 12, diff=3 from 15) -> blocked by differencing guard (uniform 403).
    r_diff = client.get("/api/research-question", params={"comparison": "gt", "threshold": 6.0})
    assert r_diff.status_code == 403
    assert r_diff.json()["detail"] == PRIVACY_REFUSAL_DETAIL

    # Under-10 custom question (<= 6.0 -> 3) -> blocked (uniform 403).
    r_small = client.get("/api/research-question", params={"comparison": "lte", "threshold": 6.0})
    assert r_small.status_code == 403
    assert r_small.json()["detail"] == PRIVACY_REFUSAL_DETAIL

    # Invalid comparison / injection attempt -> 422.
    assert client.get("/api/research-question", params={"comparison": "neq"}).status_code == 422
    assert client.get("/api/research-question", params={"diagnosis_code": "44054006' OR 1=1"}).status_code == 422


def test_refused_query_persists_in_api_audit_log(tmp_path: Path) -> None:
    import sqlite3
    from contextlib import closing

    research_db = _build_fixture_research_db(tmp_path)
    state_db = tmp_path / "api_state_audit.sqlite"
    client = TestClient(create_app(research_db_path=research_db, state_db_path=state_db))

    refused = client.post("/api/count", json={"condition_code": "44054006", "gender": "M"})
    assert refused.status_code == 403
    assert refused.json()["detail"] == PRIVACY_REFUSAL_DETAIL

    with closing(sqlite3.connect(str(state_db))) as conn:
        rows = conn.execute(
            "SELECT endpoint, outcome, internal_rule FROM api_audit_log"
        ).fetchall()
    assert rows == [("/api/count", "refused", "small_cell_suppression")]
