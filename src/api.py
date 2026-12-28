"""Phase 6: FastAPI aggregate count API reading ONLY research.duckdb with k>=10 and persistent differencing guard."""

from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import threading
import zlib
from contextlib import asynccontextmanager, closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import duckdb
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.config import (
    DEFAULT_API_STATE_PATH,
    DEFAULT_LOG_DIR,
    DEFAULT_OUTPUT_DIR,
    DEFAULT_RESEARCH_DB_PATH,
    DIABETES_SNOMED_CODE,
    HBA1C_LOINC_CODE,
    HBA1C_THRESHOLD,
    MAX_API_QUERY_HISTORY,
    METFORMIN_KEYWORD,
    MIN_ADULT_AGE,
    MIN_COHORT_SIZE,
)

# Uniform error message prevents leaking whether a refusal was count 0..9 or a differencing collision.
PRIVACY_REFUSAL_DETAIL = "Query refused by privacy policy."
STATIC_DIR = Path(__file__).resolve().parent / "static"

DROPPED_PATIENT_FIELDS = [
    "ssn",
    "drivers",
    "passport",
    "prefix",
    "first_name",
    "last_name",
    "suffix",
    "maiden_name",
    "marital",
    "birthplace",
    "address",
    "city",
    "state",
    "county",
    "zip",
    "lat",
    "lon",
    "healthcare_expenses",
    "healthcare_coverage",
]

_OP_SQL = {
    "gt": ">",
    "gte": ">=",
    "lt": "<",
    "lte": "<=",
    "eq": "=",
}


class CountRequest(BaseModel):
    """Fixed, allowlisted query filters. Extra/arbitrary fields are rejected."""

    model_config = ConfigDict(extra="forbid")

    condition_code: str | None = Field(default=None, pattern=r"^[0-9]{1,20}$")
    drug_name: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9 /.-]{1,60}$")
    lab_code: str | None = Field(default=None, pattern=r"^[0-9A-Za-z-]{1,20}$")
    lab_op: Literal["gt", "gte", "lt", "lte", "eq"] | None = None
    lab_value: float | None = None
    after_first_drug: bool = False
    min_age_at_first_drug: int | None = Field(default=None, ge=0, le=120)
    max_age_at_first_drug: int | None = Field(default=None, ge=0, le=120)
    gender: Literal["M", "F"] | None = None
    race: str | None = Field(default=None, pattern=r"^[a-zA-Z ]{1,40}$")
    ethnicity: str | None = Field(default=None, pattern=r"^[a-zA-Z ]{1,40}$")

    @model_validator(mode="after")
    def validate_combinations(self) -> "CountRequest":
        lab_fields = (self.lab_code, self.lab_op, self.lab_value)
        if any(x is not None for x in lab_fields) and not all(x is not None for x in lab_fields):
            raise ValueError("lab_code, lab_op, and lab_value must all be provided together.")
        if self.lab_value is not None and not math.isfinite(self.lab_value):
            raise ValueError("lab_value must be a finite number.")
        if self.after_first_drug and (self.drug_name is None or self.lab_code is None):
            raise ValueError("after_first_drug requires both drug_name and lab_code.")
        if (self.min_age_at_first_drug is not None or self.max_age_at_first_drug is not None) and self.drug_name is None:
            raise ValueError("Age-at-first-drug filters require drug_name.")
        if (
            self.min_age_at_first_drug is not None
            and self.max_age_at_first_drug is not None
            and self.min_age_at_first_drug > self.max_age_at_first_drug
        ):
            raise ValueError("min_age_at_first_drug cannot exceed max_age_at_first_drug.")
        if not any(
            [
                self.condition_code,
                self.drug_name,
                self.lab_code,
                self.gender,
                self.race,
                self.ethnicity,
            ]
        ):
            raise ValueError("At least one filter must be provided.")
        return self


def _hash_member(pid: str) -> str:
    return hashlib.sha256(pid.encode("utf-8")).hexdigest()[:32]


def _serialize_set(members: frozenset[str]) -> tuple[str, bytes]:
    sorted_hashes = sorted(members)
    raw = json.dumps(sorted_hashes, separators=(",", ":")).encode("utf-8")
    set_digest = hashlib.sha256(raw).hexdigest()
    return set_digest, zlib.compress(raw)


def _deserialize_set(blob: bytes) -> frozenset[str]:
    return frozenset(json.loads(zlib.decompress(blob).decode("utf-8")))


class PersistentPrivacyGuard:
    """SQLite-backed small-cell and pairwise set-differencing guard surviving API restarts."""

    def __init__(self, state_db_path: Path, min_cohort: int = MIN_COHORT_SIZE, max_history: int = MAX_API_QUERY_HISTORY):
        self.state_db_path = Path(state_db_path)
        self.min_cohort = min_cohort
        self.max_history = max_history
        self._lock = threading.Lock()
        self.state_db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(str(self.state_db_path), timeout=10.0)

    def _init_db(self) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS answered_queries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    query_hash TEXT NOT NULL,
                    patient_set_hash TEXT NOT NULL UNIQUE,
                    member_hashes_blob BLOB NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS api_audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    endpoint TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    internal_rule TEXT NOT NULL
                )
                """
            )

    def _log_audit(self, conn: sqlite3.Connection, endpoint: str, outcome: str, internal_rule: str) -> None:
        conn.execute(
            "INSERT INTO api_audit_log (created_at, endpoint, outcome, internal_rule) VALUES (?, ?, ?, ?)",
            (datetime.now(timezone.utc).isoformat(), endpoint, outcome, internal_rule),
        )
        conn.commit()

    def evaluate_and_record(
        self,
        endpoint: str,
        req_canonical: str,
        matched_pids: set[str],
        total_patients: int | None = None,
    ) -> int:
        """Check k>=10, complement against known total, and differencing against persisted prior sets."""
        count = len(matched_pids)
        query_hash = hashlib.sha256(req_canonical.encode("utf-8")).hexdigest()

        with self._lock, closing(self._connect()) as conn, conn:
            if count < self.min_cohort:
                self._log_audit(conn, endpoint, "refused", "small_cell_suppression")
                raise HTTPException(status_code=403, detail=PRIVACY_REFUSAL_DETAIL)

            # Refuse counts whose complement against the known population exposes 1..9 patients.
            if total_patients is not None and 0 < (total_patients - count) < self.min_cohort:
                self._log_audit(conn, endpoint, "refused", "complement_suppression")
                raise HTTPException(status_code=403, detail=PRIVACY_REFUSAL_DETAIL)

            member_hashes = frozenset(_hash_member(pid) for pid in matched_pids)
            set_hash, blob = _serialize_set(member_hashes)

            # Exact replay of an already-answered patient set reveals zero new information.
            existing = conn.execute(
                "SELECT 1 FROM answered_queries WHERE patient_set_hash = ?", (set_hash,)
            ).fetchone()
            if existing is not None:
                self._log_audit(conn, endpoint, "allowed", "exact_replay")
                return count

            history_rows = conn.execute(
                "SELECT member_hashes_blob FROM answered_queries ORDER BY id ASC"
            ).fetchall()
            if len(history_rows) >= self.max_history:
                self._log_audit(conn, endpoint, "refused", "history_budget_exhausted")
                raise HTTPException(status_code=403, detail=PRIVACY_REFUSAL_DETAIL)

            for (prior_blob,) in history_rows:
                prior_set = _deserialize_set(prior_blob)
                diff_new = len(member_hashes - prior_set)
                diff_old = len(prior_set - member_hashes)
                if (0 < diff_new < self.min_cohort) or (0 < diff_old < self.min_cohort):
                    self._log_audit(conn, endpoint, "refused", "differencing_guard")
                    raise HTTPException(status_code=403, detail=PRIVACY_REFUSAL_DETAIL)

            conn.execute(
                "INSERT INTO answered_queries (query_hash, patient_set_hash, member_hashes_blob, created_at) "
                "VALUES (?, ?, ?, ?)",
                (query_hash, set_hash, blob, datetime.now(timezone.utc).isoformat()),
            )
            self._log_audit(conn, endpoint, "allowed", "passed")
            return count


def _query_matching_pids(research_db_path: Path, req: CountRequest) -> tuple[set[str], int]:
    """Run strictly parameterized SQL against ONLY research.duckdb (read-only) and return (PIDs, total_patients)."""
    con = duckdb.connect(str(research_db_path), read_only=True)
    try:
        total_patients = int(con.execute("SELECT COUNT(*) FROM patients").fetchone()[0])
        ctes: list[str] = ["SELECT patient_pid, gender, race, ethnicity, age_at_first_metformin FROM patients WHERE 1=1"]
        params: list[Any] = []
        where_parts: list[str] = []

        if req.gender is not None:
            where_parts.append("gender = ?")
            params.append(req.gender)
        if req.race is not None:
            where_parts.append("lower(race) = lower(?)")
            params.append(req.race.strip())
        if req.ethnicity is not None:
            where_parts.append("lower(ethnicity) = lower(?)")
            params.append(req.ethnicity.strip())

        base_sql = ctes[0] + (" AND " + " AND ".join(where_parts) if where_parts else "")
        cte_defs = [f"base AS ({base_sql})"]
        joins: list[str] = []

        if req.condition_code is not None:
            cte_defs.append(
                "cond_match AS (SELECT DISTINCT patient_pid FROM conditions WHERE code = ?)"
            )
            params.append(req.condition_code)
            joins.append("JOIN cond_match cm ON cm.patient_pid = base.patient_pid")

        if req.drug_name is not None:
            is_metformin_exact = req.drug_name.strip().lower() == METFORMIN_KEYWORD
            cte_defs.append(
                """
                first_drug AS (
                    SELECT
                        patient_pid,
                        MIN(start_date) AS first_drug_date,
                        arg_min(age_at_start, start_date) AS pre_shift_age
                    FROM medications
                    WHERE lower(generic_drug_name) LIKE ?
                    GROUP BY 1
                )
                """
            )
            params.append(f"%{req.drug_name.strip().lower()}%")
            joins.append("JOIN first_drug fd ON fd.patient_pid = base.patient_pid")

            age_col = "base.age_at_first_metformin" if is_metformin_exact else "fd.pre_shift_age"
            age_conds: list[str] = []
            if req.min_age_at_first_drug is not None:
                age_conds.append(f"{age_col} >= ?")
                params.append(int(req.min_age_at_first_drug))
            if req.max_age_at_first_drug is not None:
                age_conds.append(f"{age_col} <= ?")
                params.append(int(req.max_age_at_first_drug))
            if age_conds:
                cte_defs.append(
                    f"drug_age AS (SELECT fd.patient_pid, fd.first_drug_date FROM first_drug fd JOIN base ON base.patient_pid = fd.patient_pid WHERE {' AND '.join(age_conds)})"
                )
                joins.append("JOIN drug_age da ON da.patient_pid = base.patient_pid")

        if req.lab_code is not None and req.lab_op is not None and req.lab_value is not None:
            op_sql = _OP_SQL[req.lab_op]
            if req.after_first_drug:
                cte_defs.append(
                    f"""
                    lab_match AS (
                        SELECT DISTINCT o.patient_pid
                        FROM observations o
                        JOIN first_drug fd ON fd.patient_pid = o.patient_pid
                        WHERE o.code = ?
                          AND o.value_type = 'numeric'
                          AND o.obs_date > fd.first_drug_date
                          AND o.value_num {op_sql} ?
                    )
                    """
                )
            else:
                cte_defs.append(
                    f"""
                    lab_match AS (
                        SELECT DISTINCT patient_pid
                        FROM observations
                        WHERE code = ?
                          AND value_type = 'numeric'
                          AND value_num {op_sql} ?
                    )
                    """
                )
            params.append(req.lab_code)
            params.append(float(req.lab_value))
            joins.append("JOIN lab_match lm ON lm.patient_pid = base.patient_pid")

        sql = f"WITH {', '.join(cte_defs)} SELECT DISTINCT base.patient_pid FROM base {' '.join(joins)}"
        rows = con.execute(sql, params).fetchall()
        return {r[0] for r in rows}, total_patients
    finally:
        con.close()


def create_app(
    research_db_path: Path | None = None,
    state_db_path: Path | None = None,
) -> FastAPI:
    """Create the FastAPI app backed exclusively by standalone research.duckdb."""
    db_path = Path(
        research_db_path
        if research_db_path is not None
        else os.getenv("RESEARCH_DB_PATH", str(DEFAULT_RESEARCH_DB_PATH))
    )
    ledger_path = Path(
        state_db_path
        if state_db_path is not None
        else os.getenv("API_STATE_DB_PATH", str(DEFAULT_API_STATE_PATH))
    )
    guard = PersistentPrivacyGuard(ledger_path)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield

    app = FastAPI(
        title="Mini Clinical Data Platform API",
        description="Aggregate-only clinical cohort count API with k >= 10 suppression and persistent differencing guard.",
        version="1.0.0",
        lifespan=lifespan,
    )

    def _run_guarded(endpoint: str, req: CountRequest) -> dict[str, Any]:
        if not db_path.is_file():
            raise HTTPException(status_code=503, detail="Research database not available.")
        matched, total_patients = _query_matching_pids(db_path, req)
        count = guard.evaluate_and_record(
            endpoint,
            req.model_dump_json(),
            matched,
            total_patients=total_patients,
        )
        return {
            "count": count,
            "min_cohort_threshold": MIN_COHORT_SIZE,
        }

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

        @app.get("/", include_in_schema=False)
        def index() -> FileResponse:
            return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/pipeline-summary")
    def pipeline_summary() -> dict[str, Any]:
        """Return pre-computed non-identifying pipeline stats without running any count query."""
        summary_file = Path(os.getenv("PIPELINE_SUMMARY_PATH", str(DEFAULT_OUTPUT_DIR / "pipeline_summary.json")))
        cleaning_file = Path(os.getenv("CLEANING_SUMMARY_PATH", str(DEFAULT_LOG_DIR / "cleaning_summary.json")))
        if not summary_file.is_file():
            return {"available": False}
        try:
            summary = json.loads(summary_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"available": False}

        rules: list[dict[str, Any]] = []
        if cleaning_file.is_file():
            try:
                cleaning = json.loads(cleaning_file.read_text(encoding="utf-8"))
                rules = [
                    r for r in cleaning.get("rules", [])
                    if isinstance(r, dict) and r.get("rows_affected", 0) > 0
                ]
            except (OSError, json.JSONDecodeError):
                rules = []

        rq = summary.get("research_query", {})
        return {
            "available": True,
            "ingest": summary.get("ingest", {}),
            "clean": summary.get("clean", {}),
            "rules": rules,
            "privacy": summary.get("privacy", {}),
            "dropped_patient_fields": DROPPED_PATIENT_FIELDS,
            "pseudonymized_ids": ["patient_pid", "encounter_pid", "payer_pid"],
            "research_meta": {
                "question": rq.get("question", ""),
                "methods_match": rq.get("methods_match", False),
                "primary_method": rq.get("primary_method", ""),
                "secondary_method": rq.get("secondary_method", ""),
            },
        }

    @app.get("/api/catalog")
    def catalog() -> dict[str, Any]:
        """Return only allowed filter codes/names with cohort support >= 10 (no counts or records)."""
        if not db_path.is_file():
            raise HTTPException(status_code=503, detail="Research database not available.")
        con = duckdb.connect(str(db_path), read_only=True)
        try:
            conditions = [
                {"code": r[0], "description": r[1]}
                for r in con.execute(
                    "SELECT code, description FROM conditions GROUP BY 1, 2 HAVING COUNT(DISTINCT patient_pid) >= ? ORDER BY 1",
                    [MIN_COHORT_SIZE],
                ).fetchall()
            ]
            drugs = [
                {"generic_drug_name": r[0]}
                for r in con.execute(
                    "SELECT generic_drug_name FROM medications GROUP BY 1 HAVING COUNT(DISTINCT patient_pid) >= ? ORDER BY 1",
                    [MIN_COHORT_SIZE],
                ).fetchall()
            ]
            labs = [
                {"code": r[0], "description": r[1], "unit": r[2]}
                for r in con.execute(
                    "SELECT code, description, unit FROM observations WHERE value_type = 'numeric' GROUP BY 1, 2, 3 HAVING COUNT(DISTINCT patient_pid) >= ? ORDER BY 1",
                    [MIN_COHORT_SIZE],
                ).fetchall()
            ]
            return {"conditions": conditions, "drugs": drugs, "labs": labs}
        finally:
            con.close()

    @app.post("/api/count")
    def count_cohort(req: CountRequest) -> dict[str, Any]:
        return _run_guarded("/api/count", req)

    @app.get("/api/research-question")
    def research_question(
        diagnosis_code: str = DIABETES_SNOMED_CODE,
        drug_name: str = METFORMIN_KEYWORD,
        lab_code: str = HBA1C_LOINC_CODE,
        comparison: Literal["gt", "gte", "lt", "lte", "eq"] = "gt",
        threshold: float = HBA1C_THRESHOLD,
        min_age: int = MIN_ADULT_AGE,
    ) -> dict[str, Any]:
        """Parameterized research question, enforced by the exact same guards as /api/count."""
        try:
            req = CountRequest(
                condition_code=diagnosis_code,
                drug_name=drug_name.strip().lower(),
                min_age_at_first_drug=min_age,
                lab_code=lab_code,
                lab_op=comparison,
                lab_value=threshold,
                after_first_drug=True,
            )
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        result = _run_guarded("/api/research-question", req)
        return {
            "question": (
                f"Patients aged >= {min_age} when starting '{req.drug_name}', "
                f"with diagnosis {req.condition_code}, and at least one "
                f"{req.lab_code} {_OP_SQL[comparison]} {threshold} after first drug date."
            ),
            **result,
        }

    return app


app = create_app()
