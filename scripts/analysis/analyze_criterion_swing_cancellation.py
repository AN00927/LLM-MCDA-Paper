"""Classifies Top-1 mismatches as criterion-order reversals or swing-share (magnitude) changes, per model, architecture and withheld parameter."""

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

from common.model_config import CRITERIA, CRITERION_WEIGHTS, MODEL_SPECS, N_RUNS
from common.paths import UnsafeOutputPathError, require_safe_output_directory
from common.sentinel_utils import read_table_clean
from scripts.analysis.evaluate_architecture_metrics import (
    _build_config,
    build_gt_id_lookup,
    build_gt_lookup,
    filter_failed_scenarios,
    load_architecture,
    load_ground_truth,
    match_scenarios,
)
from scripts.analysis.rule_based_baseline import (
    TOLERANCE_BY_PARAM,
    normalize_appliance_label,
    normalize_occupancy_label,
    parse_hour_from_string,
)
from scripts.experiments.run_hybrid_ablation_experiments import (
    HIDDEN_PARAMS,
    load_ground_truth as load_ablation_ground_truth,
    match_ground_truth as match_ablation_ground_truth,
    true_params as ablation_true_params,
)

DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "results" / "scratch" / "swing_analysis"
TEST_SCENARIOS_PATH = PROJECT_ROOT / "workbooks" / "scenarios" / "TestScenarios.xlsx"

ARCHITECTURES = [
    ("Direct_LLM_Scoring", "direct_scoring"),
    ("Example-Guided_LLM_Scoring", "example_guided"),
    ("LLM-Parameterized_Reference_Scoring", "parameterized_reference"),
]
ARCH_STEMS_FOR_RAW = {
    "Direct_LLM_Scoring": "Direct_LLM_Scoring_results",
    "Example-Guided_LLM_Scoring": "Example-Guided_LLM_Scoring_results",
    "LLM-Parameterized_Reference_Scoring": "LLM-Parameterized_Reference_Scoring_results",
}

EPS = 1e-9


def withheld_params_for_domain(decision_type: str) -> List[str]:
    """Return ordered list of withheld parameters for a decision type without relying on scratch CSVs."""
    spec = HIDDEN_PARAMS[decision_type]
    return list(spec["numeric"]) + list(spec["categorical"])


def _pair_swing_shares(ref_row: pd.Series, arch_row: pd.Series, prefix: str) -> Tuple[Dict[str, float], bool]:
    """Share of the absolute weighted swing between the reference and architecture winners, per criterion."""
    swings = {c: float(CRITERION_WEIGHTS[c]) * (float(ref_row[f"{prefix}_{c}"]) - float(arch_row[f"{prefix}_{c}"]))
              for c in CRITERIA}
    total = sum(abs(v) for v in swings.values())
    if total <= EPS:
        return {c: 0.0 for c in CRITERIA}, True
    return {c: abs(swings[c]) / total for c in CRITERIA}, False


def classify_pairwise_mismatch(
    row_gt_winner: pd.Series,
    row_arch_winner: pd.Series,
) -> Dict[str, Any]:
    """Classify a Top-1 mismatch as a criterion-order reversal, magnitude-driven, or neither."""
    reversed_criteria: List[str] = []
    tie_changed_criteria: List[str] = []
    ref_diffs: Dict[str, float] = {}
    arch_diffs: Dict[str, float] = {}

    for c in CRITERIA:
        w = float(CRITERION_WEIGHTS[c])
        gt_diff = w * (float(row_gt_winner[f"gt_{c}"]) - float(row_arch_winner[f"gt_{c}"]))
        arch_diff = w * (float(row_gt_winner[f"arch_{c}"]) - float(row_arch_winner[f"arch_{c}"]))
        ref_diffs[c] = gt_diff
        arch_diffs[c] = arch_diff

        gt_zero = abs(gt_diff) <= EPS
        arch_zero = abs(arch_diff) <= EPS
        if not gt_zero and not arch_zero and (gt_diff * arch_diff < -EPS):
            reversed_criteria.append(c)
        elif (gt_zero and not arch_zero) or (not gt_zero and arch_zero):
            tie_changed_criteria.append(c)

    if reversed_criteria:
        mechanism = "strict_criterion_order_reversal"
    else:
        # Counterfactual: rescale each criterion's pair difference to the reference magnitude, keep the
        # architecture's sign, and recompute the architecture's score gap. The reference winner is
        # restored only if it now ranks above the architecture winner.
        rescaled_gap = sum(np.sign(arch_diffs[c]) * abs(ref_diffs[c]) for c in CRITERIA)
        mechanism = "magnitude_driven" if rescaled_gap > EPS else "neither"

    return {
        "mismatch_mechanism": mechanism,
        "reversed_criteria": ";".join(reversed_criteria),
        "tie_changed_criteria": ";".join(tie_changed_criteria),
    }


def _build_ground_truth_param_table(test_df: pd.DataFrame) -> Dict[int, Dict[str, Any]]:
    """Map scenario_id -> ground-truth withheld parameter values using consolidated scenario masters."""
    gt_by_type = {dt: load_ablation_ground_truth(dt) for dt in ("HVAC", "Appliance", "Shower")}
    out: Dict[int, Dict[str, Any]] = {}
    for _, row in test_df.iterrows():
        sid = int(row["scenario_id"])
        dtype = str(row["decision_type"])
        gt_row = match_ablation_ground_truth(row, gt_by_type[dtype], dtype)
        out[sid] = ablation_true_params(gt_row, dtype) if gt_row is not None else {}
    return out


def _parameter_within_tolerance(param_name: str, extracted_val: Any, gt_val: Any) -> Optional[bool]:
    """Compare one extracted parameter value against ground truth using canonical tolerances."""
    if gt_val is None or (isinstance(gt_val, float) and np.isnan(gt_val)):
        return None
    if extracted_val is None or (isinstance(extracted_val, float) and np.isnan(extracted_val)) or str(extracted_val).strip() == "":
        return False

    if param_name == "occupancy_context":
        return normalize_occupancy_label(extracted_val) == normalize_occupancy_label(gt_val)
    if param_name == "appliance":
        return normalize_appliance_label(extracted_val) == normalize_appliance_label(gt_val)
    if param_name == "baseline_time":
        h_ext = parse_hour_from_string(extracted_val)
        h_gt = parse_hour_from_string(gt_val)
        if h_ext is None or h_gt is None:
            return False
        diff = min((h_ext - h_gt) % 24, (h_gt - h_ext) % 24)
        return diff <= TOLERANCE_BY_PARAM[param_name]

    try:
        abs_err = abs(float(extracted_val) - float(gt_val))
    except (TypeError, ValueError):
        return False
    return abs_err <= TOLERANCE_BY_PARAM[param_name] + 1e-9


def analyze_criterion_swing_cancellation(output_dir: Path | None = None) -> Dict[str, Any]:
    """Analyze realized swing shares, Top-1 mismatch mechanisms, and parameter attribution."""
    out_dir = DEFAULT_OUTPUT_DIR if output_dir is None else require_safe_output_directory(
        str(output_dir), option="--output-dir", root=PROJECT_ROOT
    )
    out_dir.mkdir(parents=True, exist_ok=True)

    test_df = read_table_clean(
        TEST_SCENARIOS_PATH,
        keep_str_cols=["alternative_1", "alternative_2", "alternative_3"],
    )
    test_df["scenario_id"] = np.arange(1, len(test_df) + 1)
    gt_params_by_sid = _build_ground_truth_param_table(test_df)

    swing_rows: List[Dict[str, Any]] = []
    mismatch_rows: List[Dict[str, Any]] = []
    param_attr_rows: List[Dict[str, Any]] = []

    for model_key in MODEL_SPECS:
        cfg = _build_config(model_key)
        gt_by_type = load_ground_truth(cfg)
        gt_lookup = build_gt_lookup(gt_by_type)
        gt_id_lookup = build_gt_id_lookup(gt_by_type)
        arch_dir = Path(cfg["architectures"]["Direct_LLM_Scoring"]).parent

        for arch_name, arch_label in ARCHITECTURES:
            stem = ARCH_STEMS_FOR_RAW[arch_name]
            for run_idx in range(1, N_RUNS + 1):
                run_path = arch_dir / f"{stem}_run_{run_idx:02d}.xlsx"
                raw_run_df = read_table_clean(run_path)
                arch_df = load_architecture(run_path, arch_name)
                merged, _ = match_scenarios(gt_lookup, gt_id_lookup, arch_df, arch_name)
                clean_df, _, _ = filter_failed_scenarios(merged)

                # Index extracted parameters per scenario for LLM-Parameterized_Reference_Scoring
                ext_by_sid: Dict[int, Dict[str, Any]] = {}
                if arch_name == "LLM-Parameterized_Reference_Scoring":
                    first_rows = raw_run_df.drop_duplicates(subset=["scenario_id"], keep="first")
                    for _, rr in first_rows.iterrows():
                        ext_by_sid[int(rr["scenario_id"])] = rr.to_dict()

                for sid, sc in clean_df.groupby("arch_scenario_id", sort=False):
                    dtype = str(sc["decision_type"].iloc[0])
                    gt_winner_row = sc.loc[sc["gt_rank"].astype(float).idxmin()]
                    arch_winner_row = sc.loc[sc["arch_rank"].astype(float).idxmin()]
                    ref_shares, ref_zero = _pair_swing_shares(gt_winner_row, arch_winner_row, "gt")
                    arch_shares, arch_zero = _pair_swing_shares(gt_winner_row, arch_winner_row, "arch")

                    row_swing = {
                        "model": model_key,
                        "architecture": arch_name,
                        "architecture_label": arch_label,
                        "run_number": run_idx,
                        "scenario_id": int(sid),
                        "decision_type": dtype,
                        "zero_reference_swing": ref_zero,
                        "zero_architecture_swing": arch_zero,
                    }
                    for c in CRITERIA:
                        row_swing[f"reference_swing_share_{c}"] = ref_shares[c]
                        row_swing[f"architecture_swing_share_{c}"] = arch_shares[c]
                        row_swing[f"swing_share_difference_{c}"] = arch_shares[c] - ref_shares[c]
                    swing_rows.append(row_swing)

                    gt_winner = str(gt_winner_row["norm_alternative"])
                    arch_winner = str(arch_winner_row["norm_alternative"])

                    if gt_winner != arch_winner:
                        mech = classify_pairwise_mismatch(gt_winner_row, arch_winner_row)
                        mismatch_entry = {
                            **row_swing,
                            "reference_winner": gt_winner,
                            "architecture_winner": arch_winner,
                            **mech,
                        }
                        mismatch_rows.append(mismatch_entry)

                        params_in_scope = withheld_params_for_domain(dtype)
                        gt_param_vals = gt_params_by_sid.get(int(sid), {})
                        ext_row = ext_by_sid.get(int(sid), {})

                        for param_name in params_in_scope:
                            if arch_name == "LLM-Parameterized_Reference_Scoring":
                                ext_val = ext_row.get(f"extracted_{param_name}")
                                ok = _parameter_within_tolerance(param_name, ext_val, gt_param_vals.get(param_name))
                                attr_scope = "observed_extraction_error" if ok is False else (
                                    "extracted_within_tolerance" if ok is True else "missing_reference"
                                )
                            else:
                                attr_scope = "omitted_from_prompt"

                            param_attr_rows.append({
                                "model": model_key,
                                "architecture": arch_name,
                                "architecture_label": arch_label,
                                "run_number": run_idx,
                                "scenario_id": int(sid),
                                "decision_type": dtype,
                                "parameter_name": param_name,
                                "mismatch_mechanism": mech["mismatch_mechanism"],
                                "parameter_attribution": attr_scope,
                            })

    swing_df = pd.DataFrame(swing_rows)
    mismatch_df = pd.DataFrame(mismatch_rows)
    param_detail_df = pd.DataFrame(param_attr_rows)

    swing_summary_cols = [f"reference_swing_share_{c}" for c in CRITERIA] + [
        f"architecture_swing_share_{c}" for c in CRITERIA
    ] + [f"swing_share_difference_{c}" for c in CRITERIA]
    non_zero_swing = swing_df[~swing_df["zero_architecture_swing"]].copy()
    swing_summary_df = (
        non_zero_swing.groupby(["model", "architecture", "architecture_label", "decision_type"], as_index=False)[
            swing_summary_cols
        ]
        .mean()
    )

    mechanism_summary_df = (
        mismatch_df.groupby(
            ["model", "architecture", "architecture_label", "decision_type", "mismatch_mechanism"],
            as_index=False,
        )
        .agg(
            n_mismatch_scenario_runs=("scenario_id", "count"),
            n_distinct_scenarios=("scenario_id", "nunique"),
        )
    )

    param_summary_df = (
        param_detail_df.groupby(
            [
                "model",
                "architecture",
                "architecture_label",
                "decision_type",
                "parameter_name",
                "parameter_attribution",
                "mismatch_mechanism",
            ],
            as_index=False,
        )
        .agg(
            n_mismatch_scenario_runs=("scenario_id", "count"),
            n_distinct_scenarios=("scenario_id", "nunique"),
        )
    )

    swing_summary_df.to_csv(out_dir / "swing_share_summary_by_architecture_and_decision_type.csv", index=False)
    mechanism_summary_df.to_csv(out_dir / "top1_mismatch_mechanism_counts.csv", index=False)
    param_summary_df.to_csv(out_dir / "withheld_parameter_mismatch_attribution.csv", index=False)

    return {
        "output_dir": str(out_dir),
        "n_valid_scenario_runs": int(len(swing_df)),
        "n_mismatches": int(len(mismatch_df)),
        "mechanism_summary": mechanism_summary_df,
        "swing_summary": swing_summary_df,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Analyze criterion-swing cancellation and mismatch causes.")
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help=f"Output directory (default: {DEFAULT_OUTPUT_DIR.relative_to(PROJECT_ROOT)})",
    )
    args = parser.parse_args(argv)
    try:
        analyze_criterion_swing_cancellation(Path(args.output_dir))
    except UnsafeOutputPathError as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
