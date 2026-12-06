"""Architecture ordering per model under each tested weight configuration in sensitivity_analysis_all.xlsx."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from common.model_config import MODEL_SPECS
from common.paths import UnsafeOutputPathError, require_safe_output_directory
from common.sentinel_utils import read_table_clean

DEFAULT_INPUT_PATH = PROJECT_ROOT / "Combined Metrics" / "sensitivity_analysis_all.xlsx"
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "results" / "scratch" / "weight_robustness"

ARCH_DIRECT = "Direct_LLM_Scoring"
ARCH_EXAMPLE_GUIDED = "Example-Guided_LLM_Scoring"
ARCH_PARAM_REF = "LLM-Parameterized_Reference_Scoring"

ARCH_CLEAR_LABELS = {
    ARCH_DIRECT: "direct_scoring",
    ARCH_EXAMPLE_GUIDED: "example_guided",
    ARCH_PARAM_REF: "parameterized_reference",
}


def build_weight_configurations_summary(df: pd.DataFrame) -> pd.DataFrame:
    """Return one row per distinct weight configuration with clear column names."""
    configs = (
        df[["scenario_name", "weights_json"]]
        .drop_duplicates()
        .reset_index(drop=True)
        .rename(columns={"scenario_name": "weight_configuration"})
    )
    return configs


def summarize_weight_robustness(
    input_path: Path = DEFAULT_INPUT_PATH,
    output_dir: Path | None = None,
) -> Dict[str, Any]:
    """Compute per-model weight sensitivity bounds, ordering preservation, and margins."""
    out_dir = DEFAULT_OUTPUT_DIR if output_dir is None else require_safe_output_directory(
        str(output_dir), option="--output-dir", root=PROJECT_ROOT
    )
    out_dir.mkdir(parents=True, exist_ok=True)

    df = read_table_clean(input_path)
    required = {
        "model",
        "scenario_name",
        "weights_json",
        "architecture",
        "kendall_tau",
        "spearman_rho",
        "top1_accuracy",
        "top2_accuracy",
    }
    missing = required - set(df.columns)
    if missing:
        raise ValueError(f"Sensitivity workbook missing required columns: {sorted(missing)}")

    configs_df = build_weight_configurations_summary(df)
    n_configs = int(len(configs_df))
    models = [m for m in MODEL_SPECS if m in set(df["model"])] + [
        m for m in sorted(df["model"].dropna().unique()) if m not in MODEL_SPECS
    ]

    summary_rows: List[Dict[str, Any]] = []
    flip_rows: List[Dict[str, Any]] = []

    for model_key in models:
        mdf = df[df["model"] == model_key]
        pivot_tau = mdf.pivot(index="scenario_name", columns="architecture", values="kendall_tau")
        pivot_top1 = mdf.pivot(index="scenario_name", columns="architecture", values="top1_accuracy")

        # Identify baseline row for comparison
        base_name = "baseline" if "baseline" in pivot_tau.index else pivot_tau.index[0]
        base_tau = pivot_tau.loc[base_name]

        preserved_count = 0
        min_margin_param_vs_eg = np.inf
        min_margin_config = ""
        min_margin_eg_vs_direct = np.inf

        for cfg_name in pivot_tau.index:
            tau_dir = float(pivot_tau.loc[cfg_name, ARCH_DIRECT])
            tau_eg = float(pivot_tau.loc[cfg_name, ARCH_EXAMPLE_GUIDED])
            tau_par = float(pivot_tau.loc[cfg_name, ARCH_PARAM_REF])

            margin_pe = tau_par - tau_eg
            margin_ed = tau_eg - tau_dir
            if margin_pe < min_margin_param_vs_eg:
                min_margin_param_vs_eg = margin_pe
                min_margin_config = str(cfg_name)
            if margin_ed < min_margin_eg_vs_direct:
                min_margin_eg_vs_direct = margin_ed

            ordering_ok = (tau_par > tau_eg > tau_dir)
            if ordering_ok:
                preserved_count += 1
            else:
                flip_rows.append({
                    "model": model_key,
                    "weight_configuration": str(cfg_name),
                    "kendall_tau_direct_scoring": round(tau_dir, 4),
                    "kendall_tau_example_guided": round(tau_eg, 4),
                    "kendall_tau_parameterized_reference": round(tau_par, 4),
                    "margin_parameterized_minus_example_guided": round(margin_pe, 4),
                    "margin_example_guided_minus_direct": round(margin_ed, 4),
                })

        for arch in (ARCH_DIRECT, ARCH_EXAMPLE_GUIDED, ARCH_PARAM_REF):
            tau_series = pivot_tau[arch].astype(float)
            top1_series = pivot_top1[arch].astype(float)
            deltas_from_base = (tau_series - float(base_tau[arch])).abs()
            summary_rows.append({
                "model": model_key,
                "architecture": arch,
                "architecture_label": ARCH_CLEAR_LABELS[arch],
                "n_weight_configurations": int(tau_series.notna().sum()),
                "baseline_kendall_tau": round(float(base_tau[arch]), 4),
                "kendall_tau_min": round(float(tau_series.min()), 4),
                "kendall_tau_max": round(float(tau_series.max()), 4),
                "kendall_tau_range": round(float(tau_series.max() - tau_series.min()), 4),
                "max_absolute_shift_from_baseline_tau": round(float(deltas_from_base.max()), 4),
                "baseline_top1_accuracy": round(float(pivot_top1.loc[base_name, arch]), 4),
                "top1_accuracy_min": round(float(top1_series.min()), 4),
                "top1_accuracy_max": round(float(top1_series.max()), 4),
                "top1_accuracy_range": round(float(top1_series.max() - top1_series.min()), 4),
                "ordering_preserved_configurations": preserved_count,
                "total_weight_configurations": n_configs,
                "all_orderings_preserved": bool(preserved_count == n_configs),
                "min_margin_parameterized_minus_example_guided_tau": round(float(min_margin_param_vs_eg), 4),
                "min_margin_configuration": min_margin_config,
                "min_margin_example_guided_minus_direct_tau": round(float(min_margin_eg_vs_direct), 4),
            })

    summary_df = pd.DataFrame(summary_rows)
    flips_df = pd.DataFrame(
        flip_rows,
        columns=[
            "model",
            "weight_configuration",
            "kendall_tau_direct_scoring",
            "kendall_tau_example_guided",
            "kendall_tau_parameterized_reference",
            "margin_parameterized_minus_example_guided",
            "margin_example_guided_minus_direct",
        ],
    )

    configs_df.to_csv(out_dir / "weight_configurations_summary.csv", index=False)
    summary_df.to_csv(out_dir / "weight_robustness_by_model.csv", index=False)
    flips_df.to_csv(out_dir / "architecture_ordering_exceptions.csv", index=False)

    return {
        "output_dir": str(out_dir),
        "n_configurations": n_configs,
        "summary_df": summary_df,
        "flips_df": flips_df,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Summarize sensitivity-analysis weight robustness.")
    parser.add_argument("--input", default=str(DEFAULT_INPUT_PATH), help="Path to sensitivity_analysis_all.xlsx")
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help=f"Output directory (default: {DEFAULT_OUTPUT_DIR.relative_to(PROJECT_ROOT)})",
    )
    args = parser.parse_args(argv)
    try:
        summarize_weight_robustness(Path(args.input), Path(args.output_dir))
    except UnsafeOutputPathError as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
