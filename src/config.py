"""Central configuration for the clinical data pipeline."""

from __future__ import annotations

import os
import secrets
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENV_PATH = PROJECT_ROOT / ".env"
load_dotenv(DEFAULT_ENV_PATH)

DEFAULT_DATA_DIR = PROJECT_ROOT / "data" / "coherent-clinical-data-csv"
DEFAULT_DB_PATH = PROJECT_ROOT / "clinical_platform.duckdb"
DEFAULT_RESEARCH_DB_PATH = PROJECT_ROOT / "research.duckdb"
DEFAULT_API_STATE_PATH = PROJECT_ROOT / "api_state.sqlite"
DEFAULT_LOG_DIR = PROJECT_ROOT / "logs"
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "outputs"

# Standard clinical ontology codes specified in the problem statement (not patient IDs/answers).
DIABETES_SNOMED_CODE = "44054006"
HBA1C_LOINC_CODE = "4548-4"
HBA1C_CANONICAL_UNIT = "%"
HBA1C_THRESHOLD = 5.7
MIN_ADULT_AGE = 18
METFORMIN_KEYWORD = "metformin"

# Privacy thresholds.
MIN_COHORT_SIZE = 10
MAX_DATE_SHIFT_DAYS = 365
MAX_API_QUERY_HISTORY = 500

# Required CSV headers per file.
REQUIRED_COLUMNS: dict[str, list[str]] = {
    "patients": [
        "Id",
        "BIRTHDATE",
        "DEATHDATE",
        "SSN",
        "DRIVERS",
        "PASSPORT",
        "PREFIX",
        "FIRST",
        "LAST",
        "SUFFIX",
        "MAIDEN",
        "MARITAL",
        "RACE",
        "ETHNICITY",
        "GENDER",
        "BIRTHPLACE",
        "ADDRESS",
        "CITY",
        "STATE",
        "COUNTY",
        "ZIP",
        "LAT",
        "LON",
        "HEALTHCARE_EXPENSES",
        "HEALTHCARE_COVERAGE",
    ],
    "conditions": ["START", "STOP", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION"],
    "medications": [
        "START",
        "STOP",
        "PATIENT",
        "PAYER",
        "ENCOUNTER",
        "CODE",
        "DESCRIPTION",
        "BASE_COST",
        "PAYER_COVERAGE",
        "DISPENSES",
        "TOTALCOST",
        "REASONCODE",
        "REASONDESCRIPTION",
    ],
    "observations": [
        "DATE",
        "PATIENT",
        "ENCOUNTER",
        "CODE",
        "DESCRIPTION",
        "VALUE",
        "UNITS",
        "TYPE",
    ],
}

# Known canonical units per LOINC code.
CANONICAL_UNITS: dict[str, str] = {
    "4548-4": "%",                  # Hemoglobin A1c
    "10834-0": "g/dL",              # Globulin (g/L < 10 treated as mislabelled g/dL; >= 10 divided by 10)
    "33914-3": "mL/min/{1.73_m2}",  # eGFR (prevents modal unit flipping to mL/min on subsets)
    "1742-6": "U/L",                # ALT
    "1920-8": "U/L",                # AST
    "6768-6": "U/L",                # ALP
    "2339-0": "mg/dL",              # Glucose
    "2093-3": "mg/dL",              # Total Cholesterol
    "2085-9": "mg/dL",              # HDL Cholesterol
    "18262-6": "mg/dL",             # LDL Cholesterol
    "2571-8": "mg/dL",              # Triglycerides
    "8310-5": "Cel",                # Body temperature
    "29463-7": "kg",                # Body weight
    "8302-2": "cm",                 # Body height
}

# Unit text normalization aliases (case/spelling variants representing the same unit).
UNIT_ALIASES: dict[str, str] = {
    "ng/dl": "ng/dL",
    "mg/dl": "mg/dL",
    "mmol/l": "mmol/L",
    "g/dl": "g/dL",
    "g/l": "g/L",
    "u/l": "U/L",
    "pg/ml": "pg/mL",
    "ug/dl": "ug/dL",
    "ng/ml": "ng/mL",
    "ug/l": "ug/L",
    "ku/l": "kU/L",
    "fl": "fL",
    "percent": "%",
    "pct": "%",
    "c": "Cel",
    "degc": "Cel",
    "f": "[degF]",
    "degf": "[degF]",
    "lb": "[lb_av]",
    "lbs": "[lb_av]",
    "in": "[in_i]",
    "inches": "[in_i]",
}


def _read_salt_from_env_file(env_path: Path) -> str:
    if not env_path.is_file():
        return ""
    for line in env_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("PIPELINE_SALT="):
            return stripped.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def _write_salt_to_env_file(env_path: Path, salt: str) -> None:
    env_path.parent.mkdir(parents=True, exist_ok=True)
    if env_path.is_file():
        lines = env_path.read_text(encoding="utf-8").splitlines()
        new_lines = []
        replaced = False
        for line in lines:
            if line.strip().startswith("PIPELINE_SALT="):
                new_lines.append(f"PIPELINE_SALT={salt}")
                replaced = True
            else:
                new_lines.append(line)
        if not replaced:
            new_lines.append(f"PIPELINE_SALT={salt}")
        env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    else:
        env_path.write_text(f"PIPELINE_SALT={salt}\n", encoding="utf-8")


def get_pipeline_salt(
    explicit_salt: str | None = None,
    env_path: Path | None = None,
) -> tuple[str, bool]:
    """Return (salt, generated_now). Generates and saves PIPELINE_SALT to .env if missing."""
    if explicit_salt:
        return explicit_salt, False

    env_salt = os.getenv("PIPELINE_SALT", "").strip()
    if env_salt:
        return env_salt, False

    target_env = env_path if env_path is not None else DEFAULT_ENV_PATH
    file_salt = _read_salt_from_env_file(target_env)
    if file_salt:
        os.environ["PIPELINE_SALT"] = file_salt
        return file_salt, False

    generated = secrets.token_hex(32)
    _write_salt_to_env_file(target_env, generated)
    os.environ["PIPELINE_SALT"] = generated
    return generated, True
