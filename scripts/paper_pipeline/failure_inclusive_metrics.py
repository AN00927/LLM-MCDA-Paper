#!/usr/bin/env python3
"""
failure_inclusive_metrics.py - failure-inclusive sensitivity analysis.

`generate_imputed_robustness_tables.py` imputes **0.5 at the criterion-score
level** and then re-runs MAVT aggregation and ranking. This script does
something different: it imputes at the METRIC level.

  - 0.5-score imputation produces a CONCRETE ranking for the failed scenario.
    That ranking can be right by luck, and 0.5 across all four criteria is a
    highly structured guess, not a random one. It therefore understates what a
    failure costs.
  - Metric-level imputation gives each failed scenario the chance value of the
    metric in question: tau -> 0, Top-1 -> 1/3, Top-2 -> 2/3. That is the
    expected score of a system that produced nothing usable, which is what an
    availability-inclusive number is supposed to mean.

Changing `impute_value=0.5` to anything else does not turn one into the other.

DENOMINATOR: the inclusive number PAIRS with the conditional number; it does not
replace it. Every row reports both:
    S_ok   conditional on successful extraction
    S_all  all 195 scenarios, failures at chance (availability-inclusive)

STATUS: this script is a SENSITIVITY analysis. The paper's headline metrics apply
the failure rule (a failed scenario stays in the denominator: Top-1 and Top-2 = 0,
tau = rho = 0, chance-level MAE). The columns here are therefore:
    *_conditional  scored-only (sensitivity)
    *_inclusive    metric-level chance imputation (Top-1 1/3, Top-2 2/3;
                   sensitivity, NOT the headline)
    *_headline     the failure rule (failed = 0), equal to per_run_metrics_all.csv
MAE/RMSE get no chance-imputed value here: error metrics have no null model
with a defined expected value the way a random permutation has an expected
tau/rho/top-k.

Rows flagged failed == True in the input are the failure-rule rows; they are
removed before the scored-only and chance-imputation columns are computed.

Input:  local-first per_scenario_metrics_all.csv (falls back to the repository Analysis copy)
Output: local-only workbook

Usage:
    python scripts/paper_pipeline/failure_inclusive_metrics.py
"""

import sys
from pathlib import Path

import numpy as np
import pandas as pd

from common.paths import repository_root
PROJECT_ROOT = repository_root(start=__file__)
sys.path.insert(0, str(PROJECT_ROOT))
IMPORT_ROOT = PROJECT_ROOT
if str(IMPORT_ROOT) not in sys.path:
    sys.path.insert(0, str(IMPORT_ROOT))

from common.paths import repository_path  # noqa: E402

IN_CSV = repository_path("Combined Metrics", "per_scenario_metrics_all.csv")
OUT_XLSX = repository_path("Combined Metrics", "failure_inclusive_metrics.xlsx")

ARCH_SHORT = {
    "Direct_LLM_Scoring": "A_D",
    "Example-Guided_LLM_Scoring": "A_E",
    "LLM-Parameterized_Reference_Scoring": "A_H",
}

# Chance values for failed scenarios (rho = 0, tau = 0).
CHANCE = {
    "kendall_tau": 0.0,        # expected tau of a random permutation of 3 items
    "spearman_rho": 0.0,       # see derivation above
    "top1_accuracy": 1.0 / 3,  # 1 correct of 3 alternatives
    "top2_accuracy": 2.0 / 3,  # correct item in a random pair of 3
}
METRICS = list(CHANCE)

# MAE/RMSE are deliberately NOT included here. Unlike the rank metrics above,
# error metrics have no principled "chance" value -- there is no null model whose
# expected MAE/RMSE is defined the way a random permutation's expected tau/rho/
# top-k accuracy is. Substituting 0.5, the observed mean, or any other placeholder
# would be a fabricated number, not a derived one. Coverage gap: this script does
# NOT produce a chance-imputed overall_mae or overall_rmse. Only
# generate_imputed_robustness_tables.py (0.5-at-criterion-score imputation)
# currently reports an availability-inclusive MAE, and that is a different
# operation (see module docstring), not directly comparable to this one.

TYPE_TOTALS = {"HVAC": 70, "Appliance": 65, "Shower": 60}
N_ALL = sum(TYPE_TOTALS.values())  # 195


def scenario_universe(df):
    """scenario_id -> decision_type, over the union of everything ever scored."""
    uni = (df[["scenario_id", "decision_type"]]
           .drop_duplicates(subset=["scenario_id"])
           .set_index("scenario_id")["decision_type"])
    return uni


def compute(df, universe):
    rows = []
    all_ids = set(universe.index)

    for (model, arch), cell in df.groupby(["model", "architecture"]):
        for scope in ["Overall"] + list(TYPE_TOTALS):
            if scope == "Overall":
                scope_ids = all_ids
                n_scope = N_ALL
            else:
                scope_ids = {s for s in all_ids if universe[s] == scope}
                n_scope = TYPE_TOTALS[scope]

            per_run_cond = {m: [] for m in METRICS}
            per_run_incl = {m: [] for m in METRICS}
            per_run_head = {m: [] for m in METRICS}
            failed_counts = []

            for run, rdf in cell.groupby("run"):
                sub_all = rdf[rdf["scenario_id"].isin(scope_ids)]
                if "failed" in sub_all.columns:
                    sub = sub_all[~sub_all["failed"].astype(bool)]
                else:
                    sub = sub_all
                n_ok = len(sub)
                n_failed = n_scope - n_ok
                failed_counts.append(n_failed)
                for m in METRICS:
                    vals = sub[m].to_numpy(dtype=float)
                    cond = float(np.mean(vals)) if n_ok else np.nan
                    # Inclusive: the n_failed missing scenarios enter at chance.
                    incl = ((vals.sum() + n_failed * CHANCE[m]) / n_scope
                            if n_scope else np.nan)
                    per_run_cond[m].append(cond)
                    per_run_incl[m].append(incl)
                    # S4 headline rule: failed rows are already in sub_all at
                    # their rule value; scenarios absent from the run count 0.
                    head = (float(sub_all[m].to_numpy(dtype=float).sum()) / n_scope
                            if n_scope else np.nan)
                    per_run_head[m].append(head)

            row = {
                "model": model,
                "architecture": ARCH_SHORT[arch],
                "scope": scope,
                "n_scope": n_scope,
                "mean_failed_per_run": round(float(np.mean(failed_counts)), 2),
                "max_failed_per_run": int(np.max(failed_counts)),
            }
            for m in METRICS:
                c = float(np.nanmean(per_run_cond[m]))
                i = float(np.nanmean(per_run_incl[m]))
                row[f"{m}_conditional"] = round(c, 4)
                row[f"{m}_inclusive"] = round(i, 4)
                row[f"{m}_delta"] = round(i - c, 4)
                row[f"{m}_headline"] = round(float(np.nanmean(per_run_head[m])), 4)
            rows.append(row)

    return pd.DataFrame(rows)


def main():
    if not IN_CSV.exists():
        print(f"ERROR: {IN_CSV} missing. Run cluster_bootstrap_ci.py first.")
        return 1

    df = pd.read_csv(IN_CSV)
    universe = scenario_universe(df)
    print(f"Scenario universe: {len(universe)} distinct scenarios")
    counts = universe.value_counts().to_dict()
    print(f"  by type: {counts}")
    if len(universe) != N_ALL:
        print(f"  WARNING: expected {N_ALL}. Inclusive denominators use the")
        print(f"           declared totals {TYPE_TOTALS}, not the observed union.")
    print("")

    res = compute(df, universe)
    res = res.sort_values(["architecture", "model", "scope"]).reset_index(drop=True)

    OUT_XLSX.parent.mkdir(parents=True, exist_ok=True)
    with pd.ExcelWriter(OUT_XLSX, engine="openpyxl") as xl:
        res.to_excel(xl, sheet_name="failure_inclusive", index=False)

    overall = res[res["scope"] == "Overall"]
    print("OVERALL (sensitivity: scored-only vs chance imputation; headline = failure rule)")
    print(overall[["model", "architecture", "mean_failed_per_run",
                   "kendall_tau_conditional", "kendall_tau_inclusive", "kendall_tau_delta",
                   "top1_accuracy_conditional", "top1_accuracy_inclusive",
                   "top1_accuracy_delta"]].to_string(index=False))

    moved = overall[overall["kendall_tau_delta"].abs() >= 0.005]
    print("")
    print("Cells whose Overall tau moves by >= 0.005 when failures are included:")
    print(moved[["model", "architecture", "mean_failed_per_run",
                 "kendall_tau_conditional", "kendall_tau_inclusive",
                 "kendall_tau_delta"]].to_string(index=False)
          if len(moved) else "  none")

    gpt = res[(res["model"] == "gptoss") & (res["architecture"] == "A_H")]
    print("")
    print("GPT-OSS A_H by decision type (the concentrated-failure cell):")
    print(gpt[["scope", "n_scope", "mean_failed_per_run", "max_failed_per_run",
               "kendall_tau_conditional", "kendall_tau_inclusive", "kendall_tau_delta",
               "top1_accuracy_conditional", "top1_accuracy_inclusive",
               "top1_accuracy_delta"]].to_string(index=False))

    # Does the headline ordering survive availability-inclusive scoring?
    print("")
    print("Architecture ordering under each denominator:")
    for model in sorted(overall["model"].unique()):
        sub = overall[overall["model"] == model].set_index("architecture")
        for metric in ["kendall_tau", "top1_accuracy"]:
            c = sub[f"{metric}_conditional"]
            i = sub[f"{metric}_inclusive"]
            oc = " > ".join(c.sort_values(ascending=False).index)
            oi = " > ".join(i.sort_values(ascending=False).index)
            flag = "" if oc == oi else "   <-- ORDER CHANGES"
            print(f"  {model:9s} {metric:14s} cond: {oc}   incl: {oi}{flag}")

    print("")
    print(f"  Wrote {OUT_XLSX.relative_to(PROJECT_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
