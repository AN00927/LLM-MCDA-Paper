#!/usr/bin/env python3
"""
symmetric_gate_metrics.py - metrics on the scenarios every architecture completed.

S_int: the scenarios every architecture actually completed. The headline
metrics compare architectures on denominators that can differ between them --
if A_H fails some HVAC scenarios in a run and A_D fails none, the two numbers
are not measured over the same population, and the comparison inherits
whatever makes those scenarios hard. Restricting all three arms to their common
scenarios removes that confound.

Two gates, because strictness is a real choice and the difference is worth
seeing:

  strict  scored by all three architectures in EVERY run (5/5 each)
  loose   scored by all three architectures in at least ONE run each
          (this is the S_ok_union gate; it is what cross-run recovery buys you)

This is a ROBUSTNESS CHECK for the supplement, not a headline replacement. Report N alongside every number.

Input:  local-first per_scenario_metrics_all.csv (falls back to the repository Analysis copy)
Output: local-only workbook

Usage:
    python scripts/paper_pipeline/symmetric_gate_metrics.py
"""

import sys
from pathlib import Path

import numpy as np
import pandas as pd

from common.paths import repository_root
PROJECT_ROOT = repository_root(start=__file__)
IMPORT_ROOT = PROJECT_ROOT
if str(IMPORT_ROOT) not in sys.path:
    sys.path.insert(0, str(IMPORT_ROOT))
from common.paths import repository_path

IN_CSV = repository_path("Combined Metrics", "per_scenario_metrics_all.csv")
OUT_XLSX = repository_path("Combined Metrics", "symmetric_gate_metrics.xlsx")

ARCH_SHORT = {
    "Direct_LLM_Scoring": "A_D",
    "Example-Guided_LLM_Scoring": "A_E",
    "LLM-Parameterized_Reference_Scoring": "A_H",
}
METRICS = ["kendall_tau", "top1_accuracy", "top2_accuracy"]
TYPES = ["HVAC", "Appliance", "Shower"]


def gates_for_model(mdf):
    """Return (strict_ids, loose_ids) for one model."""
    n_runs = mdf["run"].nunique()
    strict, loose = None, None
    for arch, adf in mdf.groupby("architecture"):
        per_arch_runs = adf.groupby("scenario_id")["run"].nunique()
        s = set(per_arch_runs[per_arch_runs == n_runs].index)
        l = set(per_arch_runs.index)
        strict = s if strict is None else (strict & s)
        loose = l if loose is None else (loose & l)
    return strict, loose, n_runs


def metrics_on(mdf, ids, scope):
    """Per-run mean over `ids`, then mean across runs (the paper's estimator)."""
    sub = mdf[mdf["scenario_id"].isin(ids)]
    if scope != "Overall":
        sub = sub[sub["decision_type"] == scope]
    if sub.empty:
        return None
    out = {"n": sub["scenario_id"].nunique()}
    for m in METRICS:
        per_run = sub.groupby("run")[m].mean()
        out[m] = round(float(per_run.mean()), 4)
    return out


def main():
    if not IN_CSV.exists():
        print(f"ERROR: {IN_CSV} missing. Run cluster_bootstrap_ci.py first.")
        return 1
    df = pd.read_csv(IN_CSV)
    # Common-support gates are scored-only by design: drop the failure-rule rows
    # (failed == True) that cluster_bootstrap_ci.py appends for the headline.
    if "failed" in df.columns:
        df = df[~df["failed"].astype(bool)]

    rows = []
    print("Gate sizes per model (of 195):")
    for model, mdf in df.groupby("model"):
        strict, loose, n_runs = gates_for_model(mdf)
        print(f"  {model:9s} runs={n_runs}  strict={len(strict):3d}  loose={len(loose):3d}")

        for gate_name, ids in [("all_scenarios", set(mdf["scenario_id"].unique())),
                               ("S_int_loose", loose),
                               ("S_int_strict", strict)]:
            for arch, adf in mdf.groupby("architecture"):
                for scope in ["Overall"] + TYPES:
                    r = metrics_on(adf, ids, scope)
                    if r is None:
                        continue
                    rows.append({
                        "model": model, "architecture": ARCH_SHORT[arch],
                        "gate": gate_name, "scope": scope, **r,
                    })

    res = pd.DataFrame(rows)
    OUT_XLSX.parent.mkdir(parents=True, exist_ok=True)
    with pd.ExcelWriter(OUT_XLSX, engine="openpyxl") as xl:
        res.to_excel(xl, sheet_name="symmetric_gate", index=False)

    # The comparison that matters: does anything move when the gate closes?
    piv = res[res["scope"] == "Overall"].pivot_table(
        index=["model", "architecture"], columns="gate",
        values=["kendall_tau", "top1_accuracy", "n"])

    print("")
    print("OVERALL, by gate:")
    print(piv.round(4).to_string())

    print("")
    print("Shift from all-scenarios to S_int_strict (Overall tau):")
    a = res[(res["gate"] == "all_scenarios") & (res["scope"] == "Overall")]
    s = res[(res["gate"] == "S_int_strict") & (res["scope"] == "Overall")]
    merged = a.merge(s, on=["model", "architecture"], suffixes=("_all", "_strict"))
    merged["tau_delta"] = (merged["kendall_tau_strict"]
                           - merged["kendall_tau_all"]).round(4)
    merged["top1_delta"] = (merged["top1_accuracy_strict"]
                            - merged["top1_accuracy_all"]).round(4)
    print(merged[["model", "architecture", "n_all", "n_strict",
                  "kendall_tau_all", "kendall_tau_strict", "tau_delta",
                  "top1_accuracy_all", "top1_accuracy_strict",
                  "top1_delta"]].to_string(index=False))

    print("")
    print("Architecture ordering under the strict gate:")
    for model in sorted(merged["model"].unique()):
        sub = merged[merged["model"] == model].set_index("architecture")
        for metric in ["kendall_tau", "top1_accuracy"]:
            oa = " > ".join(sub[f"{metric}_all"].sort_values(ascending=False).index)
            os_ = " > ".join(sub[f"{metric}_strict"].sort_values(ascending=False).index)
            flag = "" if oa == os_ else "   <-- ORDER CHANGES"
            print(f"  {model:9s} {metric:14s} all: {oa}   strict: {os_}{flag}")


    print("")
    print(f"  Wrote {OUT_XLSX.relative_to(PROJECT_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
