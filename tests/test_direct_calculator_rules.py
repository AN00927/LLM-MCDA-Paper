"""Guards for the calculator-rules condition of A_D and A_E."""

import hashlib
import importlib

import pandas as pd

from architectures import Direct_LLM_Scoring as dls
from architectures import calculator_rules_prompt as crp
from calculators.ApplianceGroundTruthCalculator import ApplianceGroundTruthCalculator
from calculators.HVACGroundTruthCalculator import HVACGroundTruthCalculator
from calculators.ShowerGroundTruthCalculator import ShowerGroundTruthCalculator
from common.sentinel_utils import read_table_clean

egls = importlib.import_module("architectures.Example-Guided_LLM_Scoring")

# sha256 of every default A_D user prompt (195 scenarios x 3 alternatives) rendered from
# commit 327de1b, before the calculator-rules flags existed.
DEFAULT_PROMPTS_SHA256 = "010da50b0f782ffc24da7e0e8c5d50545eaef9d6d9fe289763bcb22df0354c07"


def _no_api(*args, **kwargs):
    raise AssertionError("paid API call attempted during dry run")


def test_default_prompts_unchanged():
    df = read_table_clean("workbooks/scenarios/TestScenarios.xlsx",
                          keep_str_cols=["alternative_1", "alternative_2", "alternative_3"])
    h = hashlib.sha256()
    for rec in df.to_dict("records"):
        for i in (1, 2, 3):
            h.update(dls.build_user_prompt(rec, str(rec[f"alternative_{i}"])).encode("utf-8"))
    assert h.hexdigest() == DEFAULT_PROMPTS_SHA256


def test_rules_text_uses_live_calculator_constants():
    hvac = crp.format_calculator_rules("HVAC")
    assert f"${HVACGroundTruthCalculator.ELECTRICITY_RATE_PA:.2f}/kWh" in hvac
    assert str(HVACGroundTruthCalculator.EMISSIONS_FACTOR_PEAK) in hvac
    app = crp.format_calculator_rules("Appliance")
    assert all(u in app for u in ApplianceGroundTruthCalculator.UTILITY_RATES)
    assert f"{ApplianceGroundTruthCalculator.ENERGY_COST_BOUNDS[0]:.3f}" in app
    shower = crp.format_calculator_rules("Shower")
    assert str(ShowerGroundTruthCalculator.TARGET_SHOWER_TEMP) in shower
    # Constants converted from literals in the calculators.
    assert f"Single-family={HVACGroundTruthCalculator.ENVELOPE_MULTIPLIER['Single-family']}" in hvac
    assert f"Townhouse/Rowhouse={HVACGroundTruthCalculator.ENVELOPE_MULTIPLIER['Townhouse']}" in hvac
    assert f"Infiltration: {HVACGroundTruthCalculator.INFILTRATION_COEFF} *" in hvac
    assert f"[${HVACGroundTruthCalculator.COST_NORM_RANGE[0]:.2f}, ${HVACGroundTruthCalculator.COST_NORM_RANGE[1]:.2f}]" in hvac
    assert f"[{HVACGroundTruthCalculator.ENVIRONMENTAL_NORM_RANGE[0]:.2f}, {HVACGroundTruthCalculator.ENVIRONMENTAL_NORM_RANGE[1]:.2f}]" in hvac
    assert f"dishwasher={ApplianceGroundTruthCalculator.CYCLES_PER_MONTH['dishwasher']}" in app
    assert f"dryer={ApplianceGroundTruthCalculator.APPLIANCE_NOISE_DBA['dryer']}" in app
    assert f"{ApplianceGroundTruthCalculator.MAX_DELAY_HOURS['washer']:g}h" in app
    assert f"${ShowerGroundTruthCalculator.COST_NORM_RANGE[1]:.2f}]," in shower
    assert f"[{ShowerGroundTruthCalculator.WATER_NORM_RANGE[0]:.1f}, {ShowerGroundTruthCalculator.WATER_NORM_RANGE[1]:.1f}]" in shower
    assert f"* {ShowerGroundTruthCalculator.SHOWERS_PER_PERSON_PER_DAY} * 30" in shower
    assert f"> {ShowerGroundTruthCalculator.TANK_UTILIZATION} * tank_size" in shower


def test_direct_dry_run_makes_no_api_calls(tmp_path, monkeypatch):
    monkeypatch.setattr(dls, "query_openrouter", _no_api)
    dls.main(["--output-dir", str(tmp_path), "--include-calculator-rules", "--dry-run", "--max-scenarios", "2"])
    out = tmp_path / "Direct_LLM_Scoring_with_calculator_rules_dry_run_results.xlsx"
    assert len(pd.read_excel(out)) == 6


def test_example_guided_dry_run_makes_no_api_calls(tmp_path, monkeypatch):
    monkeypatch.setattr(egls, "query_openrouter", _no_api)
    egls.main(["--output-dir", str(tmp_path), "--include-calculator-rules", "--dry-run", "--max-scenarios", "1"])
    out = tmp_path / "Example-Guided_LLM_Scoring_with_calculator_rules_dry_run_results.xlsx"
    assert len(pd.read_excel(out)) == 3
