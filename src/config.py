"""Central configuration for the clinical data pipeline."""

from __future__ import annotations

import os
import secrets
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

DEFAULT_DATA_DIR = PROJECT_ROOT / "data" / "coherent-clinical-data-csv"
DEFAULT_DB_PATH = PROJECT_ROOT / "clinical_platform.duckdb"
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

# Known canonical units and exact linear conversions: (loinc_code, from_unit_lower) -> (canonical_unit, lambda v: ...)
# Only mathematically exact, unambiguous conversions are allowed.
CANONICAL_UNITS: dict[str, str] = {
    "4548-4": "%",          # Hemoglobin A1c
    "2339-0": "mg/dL",      # Glucose
    "2093-3": "mg/dL",      # Total Cholesterol
    "2085-9": "mg/dL",      # HDL Cholesterol
    "18262-6": "mg/dL",     # LDL Cholesterol
    "2571-8": "mg/dL",      # Triglycerides
    "8310-5": "Cel",        # Body temperature
    "29463-7": "kg",        # Body weight
    "8302-2": "cm",         # Body height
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


def get_pipeline_salt(explicit_salt: str | None = None) -> tuple[str, bool]:
    """Return (salt, is_ephemeral). Never falls back to a hardcoded secret."""
    if explicit_salt:
        return explicit_salt, False
    env_salt = os.getenv("PIPELINE_SALT", "").strip()
    if env_salt:
        return env_salt, False
    return secrets.token_hex(32), True
