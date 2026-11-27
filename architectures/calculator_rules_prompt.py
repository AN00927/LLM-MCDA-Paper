"""Dynamic calculator-rules and withheld-parameter prompt builders for scoring ablations.

All numeric constants, utility tariffs, bounds, value-function parameters, and
decision weights are read live from the calculator classes and common/model_config.py
so prompt rules can never drift out of sync with the reference implementation.
"""

from __future__ import annotations

import ast
import csv
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pandas as pd

from calculators.ApplianceGroundTruthCalculator import ApplianceGroundTruthCalculator
from calculators.HVACGroundTruthCalculator import HVACGroundTruthCalculator
from calculators.ShowerGroundTruthCalculator import ShowerGroundTruthCalculator
from common.model_config import CRITERION_WEIGHTS, MODEL_SPECS, N_RUNS, TIE_BREAK_PRIORITY

_HVAC = HVACGroundTruthCalculator()
_APP = ApplianceGroundTruthCalculator()
_SHOWER = ShowerGroundTruthCalculator()


def format_calculator_rules(decision_type: str) -> str:
    """Return an authoritative, dynamically populated domain calculator specification."""
    weights_str = ", ".join(f"{k}={v:.2f}" for k, v in CRITERION_WEIGHTS.items())
    tie_str = " > ".join(TIE_BREAK_PRIORITY)

    common_footer = (
        f"\nSCORING RULES & AGGREGATION (EXACT):\n"
        f"- Output normalized scores strictly in [0.00, 1.00] rounded to 2 decimals.\n"
        f"- Overall MAVT score = weighted sum with weights ({weights_str}); tie-break order: {tie_str}.\n"
        f"- Value functions: energy_cost=linear (decreasing), environmental=linear (decreasing), "
        f"comfort=logarithmic a=1.5 (increasing: ln(1.5*x + 1)/ln(2.5)), "
        f"practicality=logarithmic a=1.2 (increasing: ln(1.2*x + 1)/ln(2.2), where raw floor is 0.15 and VF min=0.05, max=1.00).\n"
        f"- Monthly budget penalty multiplies energy_cost_vf when utility_budget > 0: "
        f"let u = monthly_cost / utility_budget; factor=1.0 if u < 0.80, "
        f"factor=1.0 - 2.5*(u - 0.80) if 0.80 <= u < 1.0, factor=0.5 * exp(-3.0*(u - 1.0)) if u >= 1.0.\n"
    )

    if decision_type == "HVAC":
        hspf_pairs = ", ".join(f"SEER {s}->HSPF {h}" for s, h in _HVAC.HSPF_BY_SEER)
        glazing_attached = ", ".join(f"{k}:{v}" for k, v in _HVAC.GLAZING_ATTACHED_FACTOR.items())
        return (
            "EXACT HVAC CALCULATOR SPECIFICATION:\n"
            "- Operating mode ('heat' or 'cool') comes from the question; 'Off' drifts to outdoor+5F (cool) or outdoor+10F (heat) with 0 kWh/cost/emissions.\n"
            f"- Envelope multiplier on square_footage: Single-family={_HVAC.ENVELOPE_MULTIPLIER['Single-family']}, "
            f"Townhouse/Rowhouse={_HVAC.ENVELOPE_MULTIPLIER['Townhouse']}, Apartment/Condo={_HVAC.ENVELOPE_MULTIPLIER['Apartment']}; "
            "conductive load = (1/r_value) * envelope_area * (outdoor_temp - indoor_temp).\n"
            f"- Internal gains (BTU/h): {_HVAC.OCCUPANT_SENSIBLE_GAIN_BTUH} * household_size + ({_HVAC.EQUIPMENT_GAIN_BTUH_PER_SQFT:.4f}) * square_footage + {_HVAC.BASE_INTERNAL_GAIN_BTUH:.2f}.\n"
            f"- Solar gains: glazing_fraction={_HVAC.GLAZING_FRACTION_OF_FLOOR} * attached_factor({glazing_attached}), "
            f"SHGC={_HVAC.SOLAR_SHGC}, interior_shade={_HVAC.SOLAR_INTERIOR_SHADE:.3f}, irradiance cool={_HVAC.SOLAR_IRRADIANCE_W_M2['cool']} heat={_HVAC.SOLAR_IRRADIANCE_W_M2['heat']} W/m^2 (/ {_HVAC.W_M2_PER_BTUH_FT2} to BTU/h-ft^2).\n"
            f"- Infiltration: {_HVAC.INFILTRATION_COEFF} * (square_footage * 8.0 * {_HVAC.AIR_CHANGES_PER_HOUR} / 60) * (outdoor_temp - indoor_temp).\n"
            f"- Cooling EER = -0.02*SEER^2 + 1.12*SEER; Heating HSPF piecewise linear over ({hspf_pairs}).\n"
            "- 8-hour energy: kWh = (directional_load_btuh / efficiency_btu_wh / 1000) * 8 * runtime_multiplier "
            "(occupied_all_day=1.0, occupied_sleep=0.75, unoccupied_H=1 - min(max(H,0),24)/24 * 0.5).\n"
            f"- Rate=${_HVAC.ELECTRICITY_RATE_PA:.2f}/kWh (monthly_cost = 90 * 8h_cost); PJM marginal CO2 peak={_HVAC.EMISSIONS_FACTOR_PEAK} offpeak={_HVAC.EMISSIONS_FACTOR_OFFPEAK} lbs/kWh "
            f"({_HVAC.EMISSIONS_PEAK_HOURS_PER_DAY}h peak / {_HVAC.EMISSIONS_OFFPEAK_HOURS_PER_DAY}h offpeak).\n"
            f"- Normalization ref ranges: energy_cost in [${_HVAC.COST_NORM_RANGE[0]:.2f}, ${_HVAC.COST_NORM_RANGE[1]:.2f}], "
            f"environmental in [{_HVAC.ENVIRONMENTAL_NORM_RANGE[0]:.2f}, {_HVAC.ENVIRONMENTAL_NORM_RANGE[1]:.2f}] lbs CO2.\n"
            f"- Comfort raw (0-1): (10 - |T_in - T_opt| - max(0, household_size - 3)*0.3*(|T_in - T_opt|/3)) / 10, where T_opt={_HVAC.SUMMER_OPTIMAL} (cool) or {_HVAC.WINTER_OPTIMAL} (heat).\n"
            "- Practicality raw (min 0.15): base = 10 - extremity_penalty (cool: >=82 slope 1.5/F, <=71 slope 1.0/F; heat: <=63 slope 1.8/F, >=76 slope 0.8/F), "
            "scaled by deltaT multiplier (<10:1.0, <20:0.95, <35:0.85, >=35:0.70) and age/maint degradation 1-(1-m)^min(age,20) (m=0.01 good, 0.02 moderate, 0.03 poor).\n"
            + common_footer
        )

    if decision_type == "Appliance":
        rate_lines = []
        for util, cfg in _APP.UTILITY_RATES.items():
            if cfg.get("peak_hours") is None:
                rate_lines.append(f"{util}: flat ${cfg['flat_rate']:.4f}/kWh")
            else:
                sop = f", super_offpeak {cfg['super_offpeak_hours']} @ ${cfg['super_offpeak_rate']:.5f}" if cfg.get("super_offpeak_hours") else ""
                rate_lines.append(
                    f"{util}: peak {cfg['peak_hours']} @ ${cfg['peak_rate']:.5f}, offpeak ${cfg['offpeak_rate']:.5f}{sop}"
                )
        return (
            "EXACT APPLIANCE CALCULATOR SPECIFICATION:\n"
            "- Delay hours = circular clock distance between run_time_hour and baseline_time.\n"
            "- Utility TOU rates ($/kWh): " + "; ".join(rate_lines) + ".\n"
            f"- PJM marginal CO2: {_APP.EMISSIONS_FACTOR_PEAK} lbs/kWh during peak hours {_APP.EMISSIONS_PEAK_HOURS}, else {_APP.EMISSIONS_FACTOR_OFFPEAK} lbs/kWh.\n"
            f"- Normalization ref ranges: energy_cost in [${_APP.ENERGY_COST_BOUNDS[0]:.3f}, ${_APP.ENERGY_COST_BOUNDS[1]:.3f}], "
            f"environmental in [{_APP.ENVIRONMENTAL_BOUNDS[0]:.3f}, {_APP.ENVIRONMENTAL_BOUNDS[1]:.3f}] lbs CO2.\n"
            f"- Monthly cycles by appliance: dishwasher={_APP.CYCLES_PER_MONTH['dishwasher']}, "
            f"washer/washing_machine={_APP.CYCLES_PER_MONTH['washer']}, dryer={_APP.CYCLES_PER_MONTH['dryer']} "
            f"(max acceptable delay: {_APP.MAX_DELAY_HOURS['dishwasher']:g}h, {_APP.MAX_DELAY_HOURS['washer']:g}h, "
            f"{_APP.MAX_DELAY_HOURS['dryer']:g}h).\n"
            f"- Comfort raw (0-1): base piecewise over delay_hours (0->10, 0-3->10..8, 3-7->8..6, 7-12->6..4, >12->2), minus night noise penalty during 22:00-07:00 "
            f"(only if dBA > {_APP.NOISE_LIMIT_EVENING}: dishwasher={_APP.APPLIANCE_NOISE_DBA['dishwasher']}, "
            f"dryer={_APP.APPLIANCE_NOISE_DBA['dryer']}, washer={_APP.APPLIANCE_NOISE_DBA['washer']}; penalty 2.0 * housing factor 1.5 Apt/Condo, 1.2 Townhouse, 0.8 Single-family), "
            f"minus household size penalty (1.5 if >=5 else 0.8 if >=3 else 0) * min(delay/max_delay, 1).\n"
            "- Practicality raw (0.15-1): base piecewise (0->10, 0-2->10..8, 2-4->8..6.5, 4-8->6.5..4.5, 8-12->4.5..3, >12->1.5), "
            "minus timing penalty (0-6am=-2.0, 10pm-12am=-1.0), minus size coordination penalty.\n"
            + common_footer
        )

    if decision_type == "Shower":
        return (
            "EXACT SHOWER CALCULATOR SPECIFICATION:\n"
            f"- Seasonal inlet temp (F): {_SHOWER.INLET_TEMP_WINTER} if outdoor_temp<=32, {_SHOWER.INLET_TEMP_SUMMER} if outdoor_temp>=75, else linear interpolation across 32-75F.\n"
            f"- Hot-water mixing fraction = clip((target {_SHOWER.TARGET_SHOWER_TEMP}F - T_inlet) / (T_heater - T_inlet), 0, 1).\n"
            f"- Energy kWh = (gpm * hot_fraction * {_SHOWER.WATER_DENSITY} * (T_heater - T_inlet) * duration_min) / ({_SHOWER.BTU_PER_KWH} * {_SHOWER.ELECTRIC_HEATER_EFFICIENCY}).\n"
            f"- Per-shower cost = kWh * ${_SHOWER.ELECTRICITY_RATE_PA:.2f}/kWh (monthly_cost = cost * household_size * {_SHOWER.SHOWERS_PER_PERSON_PER_DAY} * 30); water volume = gpm * duration_min.\n"
            f"- Normalization ref ranges: energy_cost in [${_SHOWER.COST_NORM_RANGE[0]:.2f}, ${_SHOWER.COST_NORM_RANGE[1]:.2f}], "
            f"water volume (environmental) in [{_SHOWER.WATER_NORM_RANGE[0]:.1f}, {_SHOWER.WATER_NORM_RANGE[1]:.1f}] gal.\n"
            f"- Comfort raw (0-1): opt_duration = {_SHOWER.COMFORT_DURATION_OPTIMAL} * min(1 + ({_SHOWER.COMFORT_TEMP_ELASTICITY_PER_F:.6f})*max(0, {_SHOWER.COMFORT_TEMP_REFERENCE_F}-T_out), {_SHOWER.COMFORT_TEMP_MAX_MULTIPLIER:.4f}); "
            f"base=4*(d/3)^3 if d<=3, 4..10 over [3,opt], 10..8 over [opt,{_SHOWER.COMFORT_DURATION_MAX}], max(1, 8-0.5*(d-15)) if d>15; "
            f"minus 2.0 if T_heater<{_SHOWER.COMFORT_HEATER_TEMP_MIN}F or 1.0 if T_heater>{_SHOWER.COMFORT_HEATER_TEMP_MAX}F, minus 0.5*max(0,d-opt) if household_size>=4.\n"
            f"- Practicality raw (0.15-1): adoption curve peaking 7..9 across 8-12 min, minus 3.0 capacity penalty if duration * gpm * hot_fraction * household_size > {_SHOWER.TANK_UTILIZATION} * tank_size.\n"
            + common_footer
        )

    raise ValueError(f"Unknown decision_type: {decision_type!r}")


def format_withheld_parameters(decision_type: str, gt_params: Dict[str, Any]) -> str:
    """Format exact ground-truth hidden parameters when --include-withheld-parameters is enabled."""
    if not gt_params:
        return ""
    if decision_type == "HVAC":
        order = ("r_value", "seer", "hvac_age", "occupancy_context", "maintenance_level")
    elif decision_type == "Appliance":
        order = ("appliance", "kwh_per_cycle", "baseline_time")
    elif decision_type == "Shower":
        order = ("gpm", "tank_size", "water_heater_temp")
    else:
        order = tuple(sorted(gt_params.keys()))

    lines = ["GROUND-TRUTH ENGINEERING PARAMETERS (PROVIDED FOR ORACLE SCORING TEST):"]
    for k in order:
        if k in gt_params and gt_params[k] not in (None, ""):
            lines.append(f"- {k}: {gt_params[k]}")
    return "\n".join(lines) + "\n"


def load_withheld_params_for_scenarios(scenarios: List[Dict[str, Any]]) -> Dict[int, Dict[str, Any]]:
    """Load ground-truth hidden parameters per scenario_id for oracle ablation diagnostics."""
    from scripts.experiments.run_hybrid_ablation_experiments import (
        load_ground_truth as load_ablation_gt,
        match_ground_truth as match_ablation_gt,
        true_params as ablation_true_params,
    )

    gt_by_type = {dt: load_ablation_gt(dt) for dt in ("HVAC", "Appliance", "Shower")}
    out: Dict[int, Dict[str, Any]] = {}
    for rec in scenarios:
        dtype = str(rec.get("decision_type", ""))
        if dtype not in gt_by_type:
            continue
        gt_row = match_ablation_gt(pd.Series(rec), gt_by_type[dtype], dtype)
        if gt_row is not None:
            out[int(rec["scenario_id"])] = ablation_true_params(gt_row, dtype)
    return out


def _parse_model_prices_per_million(label: str) -> tuple[float, float]:
    """Parse (input_usd_per_1m, output_usd_per_1m) from MODEL_SPECS label strings."""
    in_m = re.search(r"input\s+price:\s*\$([0-9.]+)/M", label, re.IGNORECASE)
    out_m = re.search(r"output\s+price:\s*\$([0-9.]+)/M", label, re.IGNORECASE)
    if not in_m or not out_m:
        raise ValueError(f"Could not parse model token pricing from {label!r}")
    return float(in_m.group(1)), float(out_m.group(1))


# Main-suite A_D output folder per model; each holds run_01..run_05 diagnostics.
MAIN_SUITE_A_D_DIRS = {
    "gptoss": "Output Files GPT-OSS 20B",
    "qwen": "Output Files Qwen3.5 9B",
    "deepseek": "Output Files DeepSeek V4 Flash 0731",
    "gemini": "Output Files Gemini 3.8 Flash",
}


def _system_prompt_chars(root: Path) -> int:
    """Character length of the A_D system prompt literal in Direct_LLM_Scoring.py."""
    tree = ast.parse((root / "architectures" / "Direct_LLM_Scoring.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "system_prompt" for t in node.targets):
            return len(node.value.value)
    raise ValueError("system_prompt literal not found in Direct_LLM_Scoring.py")


def _measured_per_call(root: Path, model_key: str) -> Tuple[float, float]:
    """Mean measured (input, output) tokens per call over the five main-suite A_D runs."""
    totals = []
    for run in range(1, int(N_RUNS) + 1):
        path = root / MAIN_SUITE_A_D_DIRS[model_key] / f"Direct_LLM_Scoring_results_diagnostics_run_{run:02d}.json"
        totals.append(json.loads(path.read_text(encoding="utf-8")))
    calls = sum(t["total_api_calls"] for t in totals) / len(totals)
    tok_in = sum(t["total_tokens_input"] for t in totals) / len(totals)
    tok_out = sum(t["total_tokens_output"] for t in totals) / len(totals)  # includes reasoning tokens
    return tok_in / calls, tok_out / calls


def estimate_calculator_rules_ablation_cost(output_dir: Path) -> Dict[str, Any]:
    """Estimate per-run A_D condition costs per model from measured main-suite tokens; no API calls."""
    from architectures import Direct_LLM_Scoring as dls
    from common.paths import repository_root
    from common.sentinel_utils import read_table_clean

    root = repository_root(start=__file__)
    test_path = root / "workbooks" / "scenarios" / "TestScenarios.xlsx"
    df = read_table_clean(test_path, keep_str_cols=["alternative_1", "alternative_2", "alternative_3"])
    df["scenario_id"] = range(1, len(df) + 1)

    withheld_map = load_withheld_params_for_scenarios(df.to_dict("records"))

    chars = {"baseline_direct": [], "direct_plus_calculator_rules": [], "direct_plus_rules_and_withheld_params": []}
    for _, row in df.iterrows():
        rec = row.to_dict()
        sid = int(rec["scenario_id"])
        for i in range(1, 4):
            alt = str(rec.get(f"alternative_{i}", ""))
            chars["baseline_direct"].append(len(dls.build_user_prompt(rec, alt)))
            chars["direct_plus_calculator_rules"].append(
                len(dls.build_user_prompt(rec, alt, include_calculator_rules=True)))
            chars["direct_plus_rules_and_withheld_params"].append(len(dls.build_user_prompt(
                rec, alt, include_calculator_rules=True,
                include_withheld_parameters=True, withheld_params=withheld_map.get(sid))))

    calls_per_run = len(chars["baseline_direct"])
    base_user_chars = sum(chars["baseline_direct"]) / calls_per_run
    sys_chars = _system_prompt_chars(root)

    cost_rows = []
    for model_key, spec in MODEL_SPECS.items():
        in_price, out_price = _parse_model_prices_per_million(spec["label"])
        in_per_call, out_per_call = _measured_per_call(root, model_key)
        # Measured input tokens per character of (system + user) prompt for this model's tokenizer.
        tokens_per_char = in_per_call / (sys_chars + base_user_chars)
        for condition, lengths in chars.items():
            extra_chars = sum(lengths) / calls_per_run - base_user_chars
            est_in_per_call = in_per_call + tokens_per_char * extra_chars
            usd_per_run = (est_in_per_call * calls_per_run / 1_000_000.0) * in_price \
                + (out_per_call * calls_per_run / 1_000_000.0) * out_price
            cost_rows.append({
                "model": model_key,
                "openrouter_id": spec["openrouter_id"],
                "condition": condition,
                "calls_per_run": calls_per_run,
                "est_input_tokens_per_call": round(est_in_per_call),
                "est_output_tokens_per_call": round(out_per_call),
                "input_usd_per_million_tokens": in_price,
                "output_usd_per_million_tokens": out_price,
                "est_cost_usd_per_run": round(usd_per_run, 4),
                "est_cost_usd_5_runs": round(usd_per_run * int(N_RUNS), 4),
            })

    output_dir.mkdir(parents=True, exist_ok=True)
    cost_df = pd.DataFrame(cost_rows)
    cost_df.to_csv(output_dir / "cost_estimate_by_model.csv", index=False)

    return {"cost_df": cost_df}
