"""Leakage guard: the rule baseline sees only what A_H's extraction step sees."""

import importlib

from common.sentinel_utils import gpm_to_flow_rate_label, read_table_clean
from scripts.analysis import rule_based_baseline as rbb
from scripts.experiments.run_hybrid_ablation_experiments import compute_defaults

ah = importlib.import_module("architectures.LLM-Parameterized_Reference_Scoring")


def test_rule_baseline_reads_only_extraction_inputs():
    allowed = set(ah.EXTRACTION_SCENARIO_ALLOWLIST) | {"question"}
    df = read_table_clean(rbb.TEST_SCENARIOS_PATH, keep_str_cols=["alternative_1", "alternative_2", "alternative_3"])
    assert set(df.columns) <= allowed
    defaults = compute_defaults()
    mappings = rbb.build_rule_mappings(defaults)
    for rec in df.to_dict("records"):
        params, _ = rbb.derive_rule_parameters(rec, mappings, defaults)
        assert set(params) == set(ah.EXTRACTION_REQUIRED_PARAMS[rec["decision_type"]])


def test_flow_midpoints_fall_in_their_label_band():
    for tier, (lo, hi) in rbb.FLOW_TIER_BANDS_GPM.items():
        assert gpm_to_flow_rate_label((lo + hi) / 2.0) == tier
