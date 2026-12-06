"""Rule-based non-LLM baseline: fills withheld parameters by rules, scores with the reference calculators, compares with A_H per model."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from architectures import Direct_LLM_Scoring  # noqa: F401 - ensure package import works
import importlib

_PARAM_REF_MOD = importlib.import_module("architectures.LLM-Parameterized_Reference_Scoring")
NUMERIC_PARAM_BOUNDS = _PARAM_REF_MOD.LLM_Parameterized_Reference_Scoring_NUMERIC_PARAM_BOUNDS

from calculators.ApplianceGroundTruthCalculator import ApplianceGroundTruthCalculator
from calculators.HVACGroundTruthCalculator import HVACGroundTruthCalculator
from calculators.ShowerGroundTruthCalculator import ShowerGroundTruthCalculator
from common.model_config import MODEL_SPECS, N_RUNS
from common.paths import UnsafeOutputPathError, require_safe_output_directory
from common.sentinel_utils import (
    CRITERIA,
    SENTINEL_FLOAT,
    SENTINEL_VALUE,
    appliance_age_to_band_label,
    apply_mavt_ranking,
    gpm_to_flow_rate_label,
    is_sentinel,
    read_table_clean,
)
from common.stats_utils import holm_adjust
from scripts.validation.significance_testing import rank_biserial, wilcoxon_pair_model
from scripts.analysis.evaluate_architecture_metrics import (
    _build_config,
    build_gt_id_lookup,
    build_gt_lookup,
    compute_criterion_metrics_inclusive,
    compute_ranking_metrics_inclusive,
    load_architecture,
    load_ground_truth,
    match_scenarios,
    per_scenario_ranking_metrics,
)
from scripts.experiments.run_hybrid_ablation_experiments import (
    compute_defaults,
    load_ground_truth as load_ablation_ground_truth,
    match_ground_truth as match_ablation_ground_truth,
    retrieval_set_rows,
    true_params as ablation_true_params,
)

DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "results" / "scratch" / "rule_baseline"
TEST_SCENARIOS_PATH = PROJECT_ROOT / "workbooks" / "scenarios" / "TestScenarios.xlsx"

CANONICAL_OCCUPANCY_MAP = {
    "occupied_all_day": "occupied_all_day",
    "standard": "occupied_all_day",
    "occupied": "occupied_all_day",
    "home_all_day": "occupied_all_day",
    "occupied_sleep": "occupied_sleep",
    "sleep": "occupied_sleep",
    "night": "occupied_sleep",
    "overnight_sleep": "occupied_sleep",
    "overnight": "occupied_sleep",
}

CANONICAL_APPLIANCE_MAP = {
    "washing_machine": "washer",
    "washing machine": "washer",
    "washer": "washer",
    "dishwasher": "dishwasher",
    "dryer": "dryer",
}

# Calculator insulation categories mapped to nominal band midpoints (Poor=8-12, Medium=13-18, Good=19-24).
INSULATION_R_VALUE_MIDPOINTS = {
    "poor": 10.0,
    "medium": 15.5,
    "good": 21.5,
}

TOLERANCE_BY_PARAM = {
    "r_value": 3.0,
    "seer": 2.0,
    "hvac_age": 5.0,
    "occupancy_context": 0.0,
    "kwh_per_cycle": 0.3,
    "appliance": 0.0,
    "baseline_time": 1.0,
    "gpm": 0.5,
    "tank_size": 10.0,
    "water_heater_temp": 10.0,
}

_NUMBER_WORD_PATTERN = (
    r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)"
)

_NEGATED_AWAY_RE = re.compile(
    r"\b(?:not|never|n['’]?t)\s+"
    r"(?:going\s+out|leaving|heading\s+out|stepping\s+out|planning\s+to\s+leave|going\s+anywhere)\b",
    re.IGNORECASE,
)
_NOT_HOME_RE = re.compile(r"\bnot\s+(?:at\s+)?home\b", re.IGNORECASE)
_SLEEP_RE = re.compile(
    r"\b(?:sleep|sleeping|bedtime|overnight|tonight|"
    r"going\s+to\s+bed|heading\s+to\s+bed|getting\s+in\s+for\s+the\s+night|"
    r"done\s+for\s+the\s+day|turning\s+in|winding\s+down)\b",
    re.IGNORECASE,
)
_STAY_HOME_RE = re.compile(
    rf"\b(?:sticking\s+around|staying\s+(?:in|put|home|at\s+home)|planning\s+to\s+stay\s+in|"
    rf"spending\s+the\s+day\s+at\s+home|working\s+from\s+home|work\s+from\s+home|"
    rf"around\s+(?:all\s+day|the\s+house)|home\s+(?:all\s+day|for\s+the\s+day|today)|"
    rf"(?:with\s+)?{_NUMBER_WORD_PATTERN}\s+people\s+home)\b",
    re.IGNORECASE,
)
_EXPLICIT_AWAY_HOURS_RE = re.compile(
    r"\b(?:out|away|gone|unoccupied)\s+(?:for\s+)?(\d{1,2})\s*(?:hours?|hrs?)\b",
    re.IGNORECASE,
)
_SHORT_AWAY_RE = re.compile(
    r"\b(?:quick\s+errand|for\s+a\s+few\s+hours|few\s+hours|couple\s+(?:of\s+)?hours|"
    r"for\s+a\s+bit|short\s+while|briefly|stepping\s+out)\b",
    re.IGNORECASE,
)
_FULL_WORKDAY_AWAY_RE = re.compile(
    r"\b(?:entire\s+workday|all\s+workday|whole\s+workday|"
    r"(?:out|away|gone|running\s+errands|out\s+of\s+the\s+house|going\s+to\s+be\s+out)\s+"
    r"(?:for\s+)?(?:the\s+)?(?:entire\s+day|all\s+day))\b",
    re.IGNORECASE,
)
_LONG_AWAY_RE = re.compile(
    r"\b(?:won['’]?t\s+be\s+back\s+for\s+hours|most\s+of\s+(?:today|the\s+day)|"
    r"heading\s+out|going\s+out|leaving|away|gone|at\s+work|workday|"
    r"errands?|unoccupied|out\s+of\s+the\s+house)\b",
    re.IGNORECASE,
)


def normalize_occupancy_label(value: Any) -> str:
    """Map raw scenario occupancy strings to canonical calculator categories."""
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return "occupied_all_day"
    text = str(value).strip().lower()
    if text in CANONICAL_OCCUPANCY_MAP:
        return CANONICAL_OCCUPANCY_MAP[text]
    if text.startswith("unoccupied"):
        match = re.search(r"(\d+)", text)
        if match:
            hours = max(0, min(int(match.group(1)), 24))
            return f"unoccupied_{hours}"
        return "unoccupied_8"
    return text


def normalize_appliance_label(value: Any) -> str:
    """Map washer/washing_machine aliases onto one comparable canonical token."""
    text = str(value or "").strip().lower().replace("-", " ")
    text_underscored = re.sub(r"\s+", "_", text)
    if text in CANONICAL_APPLIANCE_MAP:
        return CANONICAL_APPLIANCE_MAP[text]
    if text_underscored in CANONICAL_APPLIANCE_MAP:
        return CANONICAL_APPLIANCE_MAP[text_underscored]
    return text_underscored


def extract_occupancy_from_question(question: Any) -> Tuple[str, str]:
    """Extract canonical HVAC occupancy context and rule provenance from question wording."""
    text = "" if question is None else str(question).strip()

    if _NOT_HOME_RE.search(text):
        if _FULL_WORKDAY_AWAY_RE.search(text) or re.search(r"\ball\s+day\b", text, re.IGNORECASE):
            return "unoccupied_12", "question_not_home_all_day"
        if _SHORT_AWAY_RE.search(text):
            return "unoccupied_4", "question_not_home_short"
        return "unoccupied_8", "question_not_home_default"

    if _SLEEP_RE.search(text):
        return "occupied_sleep", "question_sleep"

    if _NEGATED_AWAY_RE.search(text):
        return "occupied_all_day", "question_negated_departure"

    if _STAY_HOME_RE.search(text):
        return "occupied_all_day", "question_stay_home"

    explicit_match = _EXPLICIT_AWAY_HOURS_RE.search(text)
    if explicit_match:
        hours = max(0, min(int(explicit_match.group(1)), 24))
        return f"unoccupied_{hours}", "question_unoccupied_explicit_hours"

    if _FULL_WORKDAY_AWAY_RE.search(text):
        return "unoccupied_12", "question_unoccupied_12"

    if _SHORT_AWAY_RE.search(text):
        return "unoccupied_4", "question_unoccupied_4"

    if _LONG_AWAY_RE.search(text):
        return "unoccupied_8", "question_unoccupied_8"

    return "occupied_all_day", "default_occupied_all_day"


def format_hour_24_to_12h(hour_24: int) -> str:
    """Format 0..23 integer hour into canonical 'H:00 AM/PM' string."""
    h = int(hour_24) % 24
    if h == 0:
        return "12:00 AM"
    if h < 12:
        return f"{h}:00 AM"
    if h == 12:
        return "12:00 PM"
    return f"{h - 12}:00 PM"


def parse_hour_from_string(value: Any) -> Optional[int]:
    """Parse canonical time string such as '9:00 AM' or '19:00' into 0..23 hour."""
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return None
    text = str(value).strip()
    m_12 = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*([ap])\.?\s*m\.?\b", text, re.IGNORECASE)
    if m_12:
        hour = int(m_12.group(1))
        if 1 <= hour <= 12:
            ampm = m_12.group(3).lower()
            if ampm == "a":
                return 0 if hour == 12 else hour
            return 12 if hour == 12 else hour + 12
    m_24 = re.fullmatch(r"(\d{1,2}):(\d{2})", text)
    if m_24:
        hour = int(m_24.group(1))
        if 0 <= hour <= 23:
            return hour
    return None


def _convert_12h_with_period(hour_12: int, period: str) -> Optional[int]:
    """Convert 1..12 hour plus period keyword into 0..23 hour."""
    if not (1 <= hour_12 <= 12):
        return None
    p = period.lower()
    if p == "morning":
        return 0 if hour_12 == 12 else hour_12
    if p in {"afternoon", "evening"}:
        return 12 if hour_12 == 12 else hour_12 + 12
    if p == "night":
        return 0 if hour_12 == 12 else hour_12 + 12
    return hour_12


def extract_hour_from_question(question: Any) -> Tuple[Optional[int], str]:
    """Extract appliance baseline hour (0..23) from general English time phrases."""
    text = "" if question is None else str(question).strip()

    explicit = re.search(r"\b(\d{1,2})(?::\d{2})?\s*([ap])\.?\s*m\.?\b", text, re.IGNORECASE)
    if explicit:
        hour = int(explicit.group(1))
        if 1 <= hour <= 12:
            ampm = explicit.group(2).lower()
            hour_24 = (0 if hour == 12 else hour) if ampm == "a" else (12 if hour == 12 else hour + 12)
            return hour_24, "question_explicit_ampm"

    in_period = re.search(
        r"\b(\d{1,2})(?::\d{2})?\s+(?:in\s+the\s+(morning|afternoon|evening)|at\s+(night))\b",
        text,
        re.IGNORECASE,
    )
    if in_period:
        hour = int(in_period.group(1))
        period = (in_period.group(2) or in_period.group(3)).lower()
        converted = _convert_12h_with_period(hour, period)
        if converted is not None:
            return converted, "question_explicit_period_suffix"

    if re.search(r"\b(?:just\s+)?before\s+noon\b", text, re.IGNORECASE):
        return 11, "question_before_noon"
    if re.search(r"\b(?:noon|midday)\b", text, re.IGNORECASE):
        return 12, "question_noon"
    if re.search(r"\b(?:before|close\s+to|almost|nearly|til|until)\s+midnight\b", text, re.IGNORECASE):
        return 23, "question_before_midnight"
    if re.search(r"\bmidnight\b", text, re.IGNORECASE):
        return 0, "question_midnight"

    prep_num = re.search(
        r"\b(?:around|about|at|just\s+past|past|just\s+after|after|just\s+before|before|"
        r"just\s+gone|gone|nearly|almost|barely|it['’]?s)\s+(\d{1,2})\b",
        text,
        re.IGNORECASE,
    )
    if prep_num:
        raw_hour = int(prep_num.group(1))
        if 1 <= raw_hour <= 23:
            lower = text.lower()
            if any(tok in lower for tok in ("afternoon", "evening", "night", "tonight")):
                converted = _convert_12h_with_period(
                    raw_hour, "night" if "night" in lower else "afternoon"
                )
                return converted, "question_contextual_pm"
            if any(tok in lower for tok in ("morning", "mid-morning", "early")):
                converted = _convert_12h_with_period(raw_hour, "morning")
                return converted, "question_contextual_am"
            if re.search(r"\blate\b", lower) and 1 <= raw_hour <= 11:
                return raw_hour + 12, "question_contextual_late_pm"
            if 1 <= raw_hour <= 6:
                return raw_hour + 12, "question_bare_small_hour_afternoon"
            return raw_hour, "question_bare_hour"

    return None, "fallback_dataset_median"


def extract_appliance_from_question(question: Any) -> Optional[str]:
    """Extract canonical appliance identifier from question wording."""
    text = ("" if question is None else str(question)).lower()
    if re.search(r"\bdishwasher\b", text):
        return "dishwasher"
    if re.search(r"\bwashing[\s_-]*machine\b", text):
        return "washing_machine"
    if re.search(r"\bwasher\b", text):
        return "washer"
    if re.search(r"\bdryer\b", text):
        return "dryer"
    return None


# gpm_to_flow_rate_label bands (<=2.0, <=3.0, >3.0) clipped to the documented 1.5-4.0 GPM shower range.
FLOW_TIER_BANDS_GPM = {"low_flow": (1.5, 2.0), "standard": (2.0, 3.0), "high_flow": (3.0, 4.0)}


def _parse_range_midpoint(band_label: Any) -> Optional[float]:
    """Extract midpoint of 'A-B years' strings when strictly positive finite range."""
    if band_label is None or (isinstance(band_label, float) and np.isnan(band_label)):
        return None
    match = re.search(r"(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)", str(band_label))
    if not match:
        return None
    lo, hi = float(match.group(1)), float(match.group(2))
    return (lo + hi) / 2.0


def build_rule_mappings(defaults: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """Derive deterministic lookup tables solely from the held-out RAG corpus and calculator bounds."""
    hvac_rag = retrieval_set_rows("HVAC")
    app_rag = retrieval_set_rows("Appliance")
    shower_rag = retrieval_set_rows("Shower")

    app_rag = app_rag.copy()
    app_rag["_canonical_app"] = app_rag["appliance"].map(normalize_appliance_label)
    app_rag["_age_band"] = app_rag["appliance_age"].map(appliance_age_to_band_label)
    app_grouped = (
        app_rag.groupby(["_canonical_app", "_age_band"], as_index=False)["kwh_per_cycle"]
        .agg(["median", "count"])
        .reset_index()
    )
    appliance_kwh_map: Dict[str, Dict[str, Any]] = {}
    for _, row in app_grouped.iterrows():
        key = f"{row['_canonical_app']}|{row['_age_band']}"
        appliance_kwh_map[key] = {
            "median_kwh_per_cycle": round(float(row["median"]), 4),
            "n_rag_scenarios": int(row["count"]),
        }

    shower_rag = shower_rag.copy()
    shower_rag["_flow_tier"] = shower_rag["gpm"].map(gpm_to_flow_rate_label)
    flow_midpoints = {tier: round((lo + hi) / 2.0, 4) for tier, (lo, hi) in FLOW_TIER_BANDS_GPM.items()}
    flow_support: Dict[str, Dict[str, Any]] = {
        str(tier): {"n_rag_scenarios": int(len(sub))} for tier, sub in shower_rag.groupby("_flow_tier")
    }

    return {
        "retrieval_corpus_counts": {
            "HVAC": int(len(hvac_rag)),
            "Appliance": int(len(app_rag)),
            "Shower": int(len(shower_rag)),
        },
        "dataset_median_defaults": defaults,
        "r_value_midpoints": dict(INSULATION_R_VALUE_MIDPOINTS),
        "flow_rate_midpoints_gpm": flow_midpoints,
        "flow_rate_rag_support": flow_support,
        "appliance_kwh_by_type_and_age_band": appliance_kwh_map,
    }


def derive_rule_parameters(
    scenario_row: Dict[str, Any],
    rule_mappings: Dict[str, Any],
    defaults: Dict[str, Dict[str, Any]],
) -> Tuple[Dict[str, Any], Dict[str, str]]:
    """Derive calculator input parameters and per-parameter rule provenance for one scenario."""
    dtype = str(scenario_row["decision_type"])
    question = scenario_row.get("question", "")
    derived: Dict[str, Any] = {}
    sources: Dict[str, str] = {}

    if dtype == "HVAC":
        ins_token = str(scenario_row.get("insulation", "")).strip().lower()
        if ins_token in rule_mappings["r_value_midpoints"]:
            derived["r_value"] = float(rule_mappings["r_value_midpoints"][ins_token])
            sources["r_value"] = f"insulation_midpoint:{ins_token}"
        else:
            derived["r_value"] = float(defaults["HVAC"]["r_value"])
            sources["r_value"] = "dataset_median_fallback"

        derived["seer"] = float(defaults["HVAC"]["seer"])
        sources["seer"] = "dataset_median"

        lo, hi = NUMERIC_PARAM_BOUNDS["HVAC"]["hvac_age"]
        age_mid = _parse_range_midpoint(scenario_row.get("house_age"))
        if age_mid is not None and lo <= age_mid <= hi:
            derived["hvac_age"] = float(age_mid)
            sources["hvac_age"] = "house_age_band_midpoint"
        else:
            derived["hvac_age"] = float(defaults["HVAC"]["hvac_age"])
            sources["hvac_age"] = "dataset_median_fallback_out_of_bounds"

        occ, occ_src = extract_occupancy_from_question(question)
        derived["occupancy_context"] = occ
        sources["occupancy_context"] = occ_src

    elif dtype == "Appliance":
        app = extract_appliance_from_question(question)
        if app is not None:
            derived["appliance"] = app
            sources["appliance"] = "question_keyword"
        else:
            derived["appliance"] = str(defaults["Appliance"]["appliance"])
            sources["appliance"] = "dataset_median_fallback"

        canonical_app = normalize_appliance_label(derived["appliance"])
        age_band = str(scenario_row.get("appliance_age", "")).strip()
        cell_key = f"{canonical_app}|{age_band}"
        cell = rule_mappings["appliance_kwh_by_type_and_age_band"].get(cell_key)
        if cell is not None:
            derived["kwh_per_cycle"] = float(cell["median_kwh_per_cycle"])
            sources["kwh_per_cycle"] = f"rag_conditional_median:{cell_key}(n={cell['n_rag_scenarios']})"
        else:
            derived["kwh_per_cycle"] = float(defaults["Appliance"]["kwh_per_cycle"])
            sources["kwh_per_cycle"] = "dataset_median_fallback"

        hour_24, hour_src = extract_hour_from_question(question)
        if hour_24 is not None:
            derived["baseline_time"] = format_hour_24_to_12h(hour_24)
            sources["baseline_time"] = hour_src
        else:
            derived["baseline_time"] = str(defaults["Appliance"]["baseline_time"])
            sources["baseline_time"] = "dataset_median_fallback"

    elif dtype == "Shower":
        flow_tier = str(scenario_row.get("flow_rate", "")).strip()
        gpm_val = rule_mappings["flow_rate_midpoints_gpm"].get(flow_tier)
        if gpm_val is not None:
            derived["gpm"] = float(gpm_val)
            sources["gpm"] = f"rag_flow_tier_midpoint:{flow_tier}"
        else:
            derived["gpm"] = float(defaults["Shower"]["gpm"])
            sources["gpm"] = "dataset_median_fallback"

        derived["tank_size"] = float(defaults["Shower"]["tank_size"])
        sources["tank_size"] = "dataset_median"
        derived["water_heater_temp"] = float(defaults["Shower"]["water_heater_temp"])
        sources["water_heater_temp"] = "dataset_median"
    else:
        raise ValueError(f"Unsupported decision_type: {dtype!r}")

    return derived, sources


def score_baseline_scenarios(
    test_df: pd.DataFrame,
    defaults: Dict[str, Dict[str, Any]],
    rule_mappings: Dict[str, Any],
    calculators: Tuple[HVACGroundTruthCalculator, ApplianceGroundTruthCalculator, ShowerGroundTruthCalculator],
    ground_truth_by_type: Dict[str, pd.DataFrame],
) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Score TestScenarios under both RuleBaseline and DatasetMedian and record parameter recovery."""
    hvac_calc, app_calc, shower_calc = calculators
    calc_map = {"HVAC": hvac_calc, "Appliance": app_calc, "Shower": shower_calc}

    rule_rows: List[Dict[str, Any]] = []
    median_rows: List[Dict[str, Any]] = []
    recovery_rows: List[Dict[str, Any]] = []

    for _, raw_row in test_df.iterrows():
        row_dict = raw_row.to_dict()
        sid = int(row_dict["scenario_id"])
        dtype = str(row_dict["decision_type"])
        alternatives = [
            str(row_dict[f"alternative_{i}"]).strip()
            for i in range(1, 4)
            if pd.notna(row_dict.get(f"alternative_{i}")) and str(row_dict.get(f"alternative_{i}")).strip() != ""
        ]

        gt_row = match_ablation_ground_truth(raw_row, ground_truth_by_type[dtype], dtype)
        gt_params = ablation_true_params(gt_row, dtype) if gt_row is not None else {}

        derived_params, param_sources = derive_rule_parameters(row_dict, rule_mappings, defaults)
        median_params = dict(defaults[dtype])

        for param_name, ext_val in derived_params.items():
            gt_val = gt_params.get(param_name)
            abs_err = np.nan
            exact_match = False
            within_tol = False
            if param_name == "occupancy_context":
                norm_ext = normalize_occupancy_label(ext_val)
                norm_gt = normalize_occupancy_label(gt_val)
                exact_match = (norm_ext == norm_gt)
                within_tol = exact_match
            elif param_name == "appliance":
                norm_ext = normalize_appliance_label(ext_val)
                norm_gt = normalize_appliance_label(gt_val)
                exact_match = (norm_ext == norm_gt)
                within_tol = exact_match
            elif param_name == "baseline_time":
                h_ext = parse_hour_from_string(ext_val)
                h_gt = parse_hour_from_string(gt_val)
                if h_ext is not None and h_gt is not None:
                    diff = min((h_ext - h_gt) % 24, (h_gt - h_ext) % 24)
                    abs_err = float(diff)
                    exact_match = (diff == 0)
                    within_tol = (diff <= TOLERANCE_BY_PARAM[param_name])
            else:
                if gt_val is not None and pd.notna(gt_val):
                    abs_err = float(abs(float(ext_val) - float(gt_val)))
                    exact_match = bool(abs_err <= 1e-6)
                    within_tol = bool(abs_err <= TOLERANCE_BY_PARAM[param_name] + 1e-9)

            recovery_rows.append({
                "scenario_id": sid,
                "decision_type": dtype,
                "parameter_name": param_name,
                "extracted_value": ext_val,
                "ground_truth_value": gt_val,
                "exact_match": exact_match,
                "tolerance_band": TOLERANCE_BY_PARAM[param_name],
                "within_tolerance": within_tol,
                "absolute_error": abs_err,
                "extraction_source": param_sources[param_name],
            })

        for label, params_override, out_rows in (
            ("rule_baseline", derived_params, rule_rows),
            ("dataset_median", median_params, median_rows),
        ):
            payload = {**row_dict, **params_override, "alternatives": alternatives}
            calc = calc_map[dtype]
            raw_out = calc.calculate_scenario_scores(payload)

            score_dicts: List[Dict[str, Any]] = []
            if dtype == "Shower":
                by_alt = {str(a["alternative"]): a["transformed_values"] for a in raw_out["alternatives"]}
                for alt in alternatives:
                    vals = by_alt[alt]
                    score_dicts.append({
                        "alternative": alt,
                        "energy_cost": float(vals["energy_cost"]),
                        "environmental": float(vals["environmental"]),
                        "comfort": float(vals["comfort"]),
                        "practicality": float(vals["practicality"]),
                    })
            else:
                for alt in alternatives:
                    vals = raw_out[alt]
                    score_dicts.append({
                        "alternative": alt,
                        "energy_cost": float(vals["energy_cost_score"]),
                        "environmental": float(vals["environmental_score"]),
                        "comfort": float(vals["comfort_score"]),
                        "practicality": float(vals["practicality_score"]),
                    })

            ranked = apply_mavt_ranking(score_dicts)
            for idx_alt, sd in enumerate(score_dicts):
                out_rows.append({
                    "scenario_id": sid,
                    "question": row_dict.get("question", ""),
                    "location": row_dict.get("location", ""),
                    "decision_type": dtype,
                    "outdoor_temp": row_dict.get("outdoor_temp", np.nan),
                    "appliance_age": row_dict.get("appliance_age", ""),
                    "flow_rate": row_dict.get("flow_rate", ""),
                    "baseline_name": label,
                    "alternative": sd["alternative"],
                    "energy_cost": sd["energy_cost"],
                    "environmental": sd["environmental"],
                    "comfort": sd["comfort"],
                    "practicality": sd["practicality"],
                    "weighted_score": ranked["weighted_scores"][idx_alt],
                    "rank": ranked["ranks"][idx_alt],
                })

    return (
        pd.DataFrame(rule_rows),
        pd.DataFrame(median_rows),
        pd.DataFrame(recovery_rows),
    )


def evaluate_baseline_against_ground_truth(
    baseline_df: pd.DataFrame,
    method_label: str,
    gt_lookup: Dict,
    gt_id_lookup: Dict,
) -> Tuple[pd.DataFrame, List[Dict[str, Any]]]:
    """Match a deterministic baseline table through the canonical metric evaluator."""
    arch_df = load_architecture(baseline_df, method_label)
    merged, _ = match_scenarios(gt_lookup, gt_id_lookup, arch_df, method_label)
    per_sc = per_scenario_ranking_metrics(merged)

    summary_rows: List[Dict[str, Any]] = []
    for scope, sub in [("Overall", merged)] + [
        (dt, merged[merged["decision_type"] == dt]) for dt in ("HVAC", "Appliance", "Shower")
    ]:
        rm = compute_ranking_metrics_inclusive(sub)
        cm = compute_criterion_metrics_inclusive(sub)
        summary_rows.append({
            "decision_type": scope,
            "method": method_label,
            "n_scenarios": int(rm["n_scenarios_evaluated"]),
            "kendall_tau": rm["kendall_tau"],
            "spearman_rho": rm["spearman_rho"],
            "top1_accuracy": rm["top1_accuracy"],
            "top2_accuracy": rm["top2_accuracy"],
            "overall_mae": cm["overall_MAE"],
            "overall_rmse": cm["overall_RMSE"],
        })
    return per_sc, summary_rows


def evaluate_parameterized_reference_runs() -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Evaluate all 4 models x 5 runs of LLM-Parameterized_Reference_Scoring with canonical failure rules."""
    per_run_rows: List[Dict[str, Any]] = []
    per_scenario_frames: List[pd.DataFrame] = []

    for model_key in MODEL_SPECS:
        cfg = _build_config(model_key)
        gt_by_type = load_ground_truth(cfg)
        gt_lookup = build_gt_lookup(gt_by_type)
        gt_id_lookup = build_gt_id_lookup(gt_by_type)

        base_path = Path(cfg["architectures"]["LLM-Parameterized_Reference_Scoring"])
        for run_idx in range(1, N_RUNS + 1):
            run_path = base_path.with_name(f"{base_path.stem}_run_{run_idx:02d}{base_path.suffix}")
            arch_df = load_architecture(run_path, "LLM-Parameterized_Reference_Scoring")
            merged, _ = match_scenarios(gt_lookup, gt_id_lookup, arch_df, "LLM-Parameterized_Reference_Scoring")
            ps = per_scenario_ranking_metrics(merged)
            ps["model"] = model_key
            ps["run_number"] = run_idx
            per_scenario_frames.append(ps)

            for scope, sub in [("Overall", merged)] + [
                (dt, merged[merged["decision_type"] == dt]) for dt in ("HVAC", "Appliance", "Shower")
            ]:
                rm = compute_ranking_metrics_inclusive(sub)
                cm = compute_criterion_metrics_inclusive(sub)
                per_run_rows.append({
                    "model": model_key,
                    "run_number": run_idx,
                    "architecture": "parameterized_reference",
                    "decision_type": scope,
                    "n_scenarios": int(rm["n_scenarios_evaluated"]),
                    "n_scored_scenarios": int(rm["n_scored"]),
                    "n_failed_scenarios": int(rm["n_failed"]),
                    "kendall_tau": rm["kendall_tau"],
                    "spearman_rho": rm["spearman_rho"],
                    "top1_accuracy": rm["top1_accuracy"],
                    "top2_accuracy": rm["top2_accuracy"],
                    "overall_mae": cm["overall_MAE"],
                    "overall_rmse": cm["overall_RMSE"],
                })

    return pd.DataFrame(per_run_rows), pd.concat(per_scenario_frames, ignore_index=True)


def build_paired_comparison_table(
    param_ref_per_scenario: pd.DataFrame,
    rule_per_scenario: pd.DataFrame,
) -> pd.DataFrame:
    """Paired tests (paper's Wilcoxon with tie correction, Holm over models x metrics) of parameterized reference vs rule baseline."""
    arch_a, arch_b = "LLM-Parameterized_Reference_Scoring", "RuleBaseline"
    metric_specs = [("kendall_tau", "kendall_tau"), ("top1_accuracy", "top1")]

    rows: List[Dict[str, Any]] = []
    for model_key in MODEL_SPECS:
        sub = param_ref_per_scenario[param_ref_per_scenario["model"] == model_key]
        sc_means = sub.groupby("arch_scenario_id", as_index=False)[["kendall_tau", "top1"]].mean()
        merged = sc_means.merge(
            rule_per_scenario[["arch_scenario_id", "kendall_tau", "top1"]],
            on="arch_scenario_id",
            suffixes=("_parameterized", "_rule"),
        )
        for metric_label, col in metric_specs:
            a_vals = merged[f"{col}_parameterized"].to_numpy(dtype=float)
            r_vals = merged[f"{col}_rule"].to_numpy(dtype=float)
            # Long layout (one row per architecture per scenario) for wilcoxon_pair_model.
            long = pd.concat([
                pd.DataFrame({"scenario_id": merged["arch_scenario_id"], "architecture": arch_a,
                              "model": model_key, col: a_vals}),
                pd.DataFrame({"scenario_id": merged["arch_scenario_id"], "architecture": arch_b,
                              "model": model_key, col: r_vals}),
            ])
            z, p_raw, n_paired, n_nonzero = wilcoxon_pair_model(long, arch_a, arch_b, col, model_key)
            rows.append({
                "model": model_key,
                "metric": metric_label,
                "n_paired_scenarios": int(n_paired),
                "n_nonzero_differences": int(n_nonzero),
                "parameterized_reference_mean": float(np.mean(a_vals)),
                "rule_baseline_mean": float(np.mean(r_vals)),
                "mean_difference_parameterized_minus_rule": float(np.mean(a_vals - r_vals)),
                "wilcoxon_z": float(z),
                "p_value_raw": float(p_raw),
                "rank_biserial_correlation": float(rank_biserial(z, n_nonzero)),
            })

    out = pd.DataFrame(rows)
    out["p_value_holm_adjusted"] = holm_adjust(out["p_value_raw"].to_numpy(dtype=float))
    out["significant_at_0_05"] = out["p_value_holm_adjusted"] < 0.05
    out["holm_family_size"] = len(out)
    return out


def summarize_parameter_recovery(recovery_df: pd.DataFrame) -> pd.DataFrame:
    """Aggregate exact and within-tolerance extraction accuracy per decision type and parameter."""
    rows: List[Dict[str, Any]] = []
    for (dtype, param), sub in recovery_df.groupby(["decision_type", "parameter_name"], sort=False):
        abs_err = pd.to_numeric(sub["absolute_error"], errors="coerce")
        rows.append({
            "decision_type": dtype,
            "parameter_name": param,
            "n_scenarios": int(len(sub)),
            "exact_match_rate": round(float(sub["exact_match"].mean()), 4),
            "within_tolerance_rate": round(float(sub["within_tolerance"].mean()), 4),
            "tolerance_band": float(sub["tolerance_band"].iloc[0]),
            "mean_absolute_error": round(float(abs_err.mean()), 4) if abs_err.notna().any() else np.nan,
            "median_absolute_error": round(float(abs_err.median()), 4) if abs_err.notna().any() else np.nan,
        })
    return pd.DataFrame(rows)


def run_rule_based_baseline(output_dir: Path | None = None) -> Dict[str, Any]:
    """Run the full rule-based baseline pipeline and write clearly named outputs."""
    out_dir = DEFAULT_OUTPUT_DIR if output_dir is None else require_safe_output_directory(
        str(output_dir), option="--output-dir", root=PROJECT_ROOT
    )
    out_dir.mkdir(parents=True, exist_ok=True)

    test_df = read_table_clean(
        TEST_SCENARIOS_PATH,
        keep_str_cols=["alternative_1", "alternative_2", "alternative_3"],
    )
    test_df["scenario_id"] = np.arange(1, len(test_df) + 1)

    defaults = compute_defaults()
    rule_mappings = build_rule_mappings(defaults)
    calculators = (
        HVACGroundTruthCalculator(),
        ApplianceGroundTruthCalculator(),
        ShowerGroundTruthCalculator(),
    )
    ablation_gt = {dt: load_ablation_ground_truth(dt) for dt in ("HVAC", "Appliance", "Shower")}

    rule_df, median_df, recovery_df = score_baseline_scenarios(
        test_df=test_df,
        defaults=defaults,
        rule_mappings=rule_mappings,
        calculators=calculators,
        ground_truth_by_type=ablation_gt,
    )

    cfg_ref = _build_config("gemini")
    gt_by_type_eval = load_ground_truth(cfg_ref)
    gt_lookup = build_gt_lookup(gt_by_type_eval)
    gt_id_lookup = build_gt_id_lookup(gt_by_type_eval)

    rule_ps, rule_summary_rows = evaluate_baseline_against_ground_truth(
        rule_df, "rule_baseline", gt_lookup, gt_id_lookup
    )
    _, median_summary_rows = evaluate_baseline_against_ground_truth(
        median_df, "dataset_median", gt_lookup, gt_id_lookup
    )

    param_ref_per_run, param_ref_ps = evaluate_parameterized_reference_runs()
    recovery_summary = summarize_parameter_recovery(recovery_df)
    paired_tests = build_paired_comparison_table(param_ref_ps, rule_ps)

    rule_by_scope = {r["decision_type"]: r for r in rule_summary_rows}
    median_by_scope = {r["decision_type"]: r for r in median_summary_rows}

    comparison_rows: List[Dict[str, Any]] = []
    for model_key in MODEL_SPECS:
        pr_sub = param_ref_per_run[param_ref_per_run["model"] == model_key]
        for scope in ("Overall", "HVAC", "Appliance", "Shower"):
            pr_sc = pr_sub[pr_sub["decision_type"] == scope]
            comparison_rows.append({
                "model": model_key,
                "decision_type": scope,
                "method": "parameterized_reference",
                "n_runs": int(len(pr_sc)),
                "n_scenarios": int(pr_sc["n_scenarios"].iloc[0]),
                "kendall_tau": round(float(pr_sc["kendall_tau"].mean()), 4),
                "spearman_rho": round(float(pr_sc["spearman_rho"].mean()), 4),
                "top1_accuracy": round(float(pr_sc["top1_accuracy"].mean()), 4),
                "top2_accuracy": round(float(pr_sc["top2_accuracy"].mean()), 4),
                "overall_mae": round(float(pr_sc["overall_mae"].mean()), 4),
                "overall_rmse": round(float(pr_sc["overall_rmse"].mean()), 4),
            })
            for method_name, row_src in (
                ("rule_baseline", rule_by_scope[scope]),
                ("dataset_median", median_by_scope[scope]),
            ):
                comparison_rows.append({
                    "model": model_key,
                    "decision_type": scope,
                    "method": method_name,
                    "n_runs": 1,
                    "n_scenarios": row_src["n_scenarios"],
                    "kendall_tau": row_src["kendall_tau"],
                    "spearman_rho": row_src["spearman_rho"],
                    "top1_accuracy": row_src["top1_accuracy"],
                    "top2_accuracy": row_src["top2_accuracy"],
                    "overall_mae": row_src["overall_mae"],
                    "overall_rmse": row_src["overall_rmse"],
                })

    comparison_df = pd.DataFrame(comparison_rows)

    rule_df.to_csv(out_dir / "rule_baseline_scenario_scores.csv", index=False)
    recovery_summary.to_csv(out_dir / "parameter_recovery_summary.csv", index=False)
    comparison_df.to_csv(out_dir / "rule_baseline_vs_parameterized_reference_by_decision_type.csv", index=False)
    paired_tests.to_csv(out_dir / "paired_tests_parameterized_reference_vs_rule_baseline.csv", index=False)

    return {
        "output_dir": str(out_dir),
        "rule_overall": rule_by_scope["Overall"],
        "median_overall": median_by_scope["Overall"],
        "paired_tests": paired_tests,
        "recovery_summary": recovery_summary,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Run deterministic rule-based baseline comparison.")
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help=f"Output directory (default: {DEFAULT_OUTPUT_DIR.relative_to(PROJECT_ROOT)})",
    )
    args = parser.parse_args(argv)
    try:
        out_path = Path(args.output_dir)
        run_rule_based_baseline(out_path)
    except UnsafeOutputPathError as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
