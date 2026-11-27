#!/usr/bin/env python3
"""
compute_regret.py -- per-run decision regret for A_D / A_E / A_H, averaged over
runs, per model x architecture (x decision type).

Regret per scenario = reference MAVT value of the reference's top-ranked
alternative minus reference MAVT value of the alternative the architecture
ranks first (0 when the architecture's Top-1 matches the reference's). This is
the value lost when the architecture chooses a different top-ranked alternative.

READ-ONLY on existing per-run output files. No API calls. Reuses the same
harness scripts/paper_pipeline/calculate_per_run_metrics.py uses (load_architecture,
match_scenarios, filter_failed_scenarios) rather than re-parsing run files.

Usage:
    python scripts/paper_pipeline/compute_regret.py
    python scripts/paper_pipeline/compute_regret.py --output-dir local_manuscripts/Analysis
    python scripts/paper_pipeline/compute_regret.py --rule-baseline-csv PATH --extra-output PATH
"""
import argparse
import contextlib
import io
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

from common.paths import repository_root
PROJECT_ROOT = repository_root(start=__file__)
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
IMPORT_ROOT = PROJECT_ROOT
if str(IMPORT_ROOT) not in sys.path:
    sys.path.insert(0, str(IMPORT_ROOT))
if str(PROJECT_ROOT / "scripts" / "paper_pipeline") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "scripts" / "paper_pipeline"))
from common.paths import repository_path  # noqa: E402
warnings.filterwarnings("ignore")

with contextlib.redirect_stdout(io.StringIO()):
    import calculate_per_run_metrics as cprm  # noqa: E402

MODELS = ["deepseek", "gemini", "gptoss", "qwen"]
ARCHS = {
    "A_D": "Direct_LLM_Scoring",
    "A_E": "Example-Guided_LLM_Scoring",
    "A_H": "LLM-Parameterized_Reference_Scoring",
}
DECISION_TYPES = ["HVAC", "Appliance", "Shower"]
EPS = 1e-9
DEFAULT_NEAR_MISS_THRESHOLD = 0.01  # regret ceiling for a Top-1 miss to count as a near miss

DEFAULT_OUTPUT_DIR = repository_path("Combined Metrics")


def load_runs(model_key, arch_stem):
    """(run_num, clean merged df) per run file, matching d12_analyses.load_runs."""
    config = cprm._build_config(model_key)
    folder = Path(config["output_csv"]).parent
    gt_by_type = cprm.load_ground_truth(config)
    gt_lookup = cprm.build_gt_lookup(gt_by_type)
    gt_id_lookup = cprm.build_gt_id_lookup(gt_by_type)
    out = []
    for p in cprm._discover_run_files(folder, arch_stem):
        run = int(p.stem.split("_run_")[-1])
        with contextlib.redirect_stdout(io.StringIO()):
            arch_df = cprm.load_architecture(p, arch_stem)
            merged, _ = cprm.match_scenarios(gt_lookup, gt_id_lookup, arch_df, arch_stem)
        # Failure rule: failed scenarios are kept. per_scenario_regret
        # charges them the uniform-random pick's expected regret and a Top-1 miss.
        full = merged.copy()
        full["gt_mavt_score"] = full["gt_mavt_score"].astype(float)
        out.append((run, full))
    return out


def per_scenario_regret(clean_df):
    """One row per scenario: regret, whether the architecture's Top-1 hit the
    reference's, and the regret a uniformly-random pick would take on average
    (using the same regret definition as the analysis pipeline)."""
    clean, _, _ = cprm.filter_failed_scenarios(clean_df)
    ok_sids = set(clean["arch_scenario_id"])
    rows = []
    for sid, sc in clean_df.groupby("arch_scenario_id", sort=False):
        dt = sc["decision_type"].iloc[0]
        gm = sc["gt_mavt_score"].values
        gt_top_idx = sc["gt_rank"].astype(float).values.argmin()
        best = gm[gt_top_idx]
        rand_regret = float(np.mean(best - gm))
        if sid not in ok_sids:
            # Failure rule: a failed scenario takes the chance-level value,
            # the expected regret of a uniformly random pick, and a Top-1 miss.
            rows.append(dict(sid=sid, dt=dt, regret=rand_regret, rand_regret=rand_regret,
                             hit=0.0, failed=True))
            continue
        ar_top_idx = sc["arch_rank"].astype(float).values.argmin()
        regret = best - gm[ar_top_idx]
        hit = float(sc["norm_alternative"].values[gt_top_idx] ==
                    sc["norm_alternative"].values[ar_top_idx])
        rows.append(dict(sid=sid, dt=dt, regret=regret, rand_regret=rand_regret, hit=hit,
                         failed=False))
    return pd.DataFrame(rows)


def load_rule_baseline(csv_path):
    """Rule-baseline scenario scores matched to ground truth like an architecture."""
    config = cprm._build_config(MODELS[0])
    gt_by_type = cprm.load_ground_truth(config)
    arch_df = cprm.load_architecture(pd.read_csv(csv_path), "RuleBaseline")
    merged, _ = cprm.match_scenarios(cprm.build_gt_lookup(gt_by_type), cprm.build_gt_id_lookup(gt_by_type),
                                     arch_df, "RuleBaseline")
    merged["gt_mavt_score"] = merged["gt_mavt_score"].astype(float)
    return merged


def regret_metrics(ps):
    """Top-1, mean regret, regret given a miss and near-miss share, per decision type (Overall first)."""
    rows = []
    for dt in ["Overall"] + DECISION_TYPES:
        s = ps if dt == "Overall" else ps[ps.dt == dt]
        if not len(s):
            continue
        miss = s[s.hit == 0]
        rows.append(dict(
            decision_type=dt, top1=s.hit.mean(), mean_regret=s.regret.mean(),
            mean_regret_given_miss=miss.regret.mean() if len(miss) else np.nan,
            near_miss_share=(miss.regret <= DEFAULT_NEAR_MISS_THRESHOLD).mean() if len(miss) else np.nan,
        ))
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--output-dir", default=str(DEFAULT_OUTPUT_DIR),
                    help="Where to write regret CSVs (default: Combined Metrics/).")
    ap.add_argument("--rule-baseline-csv", default=None,
                    help="Rule-baseline scenario scores (rule_baseline_scenario_scores.csv); needs --extra-output.")
    ap.add_argument("--extra-output", default=None,
                    help="CSV of Top-1, regret and near-miss rows for each model x architecture and the rule baseline.")
    args = ap.parse_args()
    if bool(args.rule_baseline_csv) != bool(args.extra_output):
        ap.error("--rule-baseline-csv and --extra-output must be given together")
    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    per_run_rows = []
    extra_rows = []
    for model in MODELS:
        for arch, stem in ARCHS.items():
            print(f"[{model}] {arch} ...")
            try:
                runs = load_runs(model, stem)
            except Exception as exc:
                print(f"  [SKIP] {model}/{arch}: {exc}")
                continue
            for run, clean in runs:
                if clean.empty:
                    continue
                ps = per_scenario_regret(clean)
                if args.extra_output:
                    extra_rows += [dict(model=model, arch=arch, run=run, **m) for m in regret_metrics(ps)]
                for dt in ["Overall"] + DECISION_TYPES:
                    s = ps if dt == "Overall" else ps[ps.dt == dt]
                    if not len(s):
                        continue
                    miss = s[s.hit == 0]
                    per_run_rows.append(dict(
                        model=model, arch=arch, run=run, decision_type=dt, n=len(s),
                        mean_regret=s.regret.mean(),
                        zero_regret_share=(s.regret.abs() < EPS).mean(),
                        top1=s.hit.mean(), n_miss=len(miss),
                        mean_regret_given_miss=miss.regret.mean() if len(miss) else np.nan,
                        random_pick_regret=s.rand_regret.mean(),
                    ))

    per_run = pd.DataFrame(per_run_rows)
    per_run_path = out_dir / "decision_regret_per_run.csv"
    per_run.to_csv(per_run_path, index=False)
    print(f"[OK] Wrote {per_run_path} ({len(per_run)} rows)")

    agg = {c: "mean" for c in ["n", "mean_regret", "zero_regret_share", "top1", "n_miss",
                               "mean_regret_given_miss", "random_pick_regret"]}
    summary = per_run.groupby(["model", "arch", "decision_type"], sort=False).agg(agg).reset_index()
    summary["n_runs"] = per_run.groupby(["model", "arch", "decision_type"], sort=False).size().values
    summary_path = out_dir / "decision_regret_summary.csv"
    summary.to_csv(summary_path, index=False)
    print(f"[OK] Wrote {summary_path} ({len(summary)} rows)")

    if args.extra_output:
        extra_rows += [dict(model="RuleBaseline", arch="RuleBaseline", run=1, **m)
                       for m in regret_metrics(per_scenario_regret(load_rule_baseline(args.rule_baseline_csv)))]
        extra = pd.DataFrame(extra_rows)
        extra_out = extra.groupby(["model", "arch", "decision_type"], sort=False)[
            ["top1", "mean_regret", "mean_regret_given_miss", "near_miss_share"]].mean().reset_index()
        extra_out["n_runs"] = extra.groupby(["model", "arch", "decision_type"], sort=False).size().values
        extra_out.to_csv(args.extra_output, index=False)
        print(f"[OK] Wrote {args.extra_output} ({len(extra_out)} rows)")

    check = summary[summary.decision_type == "Overall"].pivot(index="model", columns="arch", values="mean_regret")
    print("\nMean regret, Overall:")
    print(check.to_string())


if __name__ == "__main__":
    main()
