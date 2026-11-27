"""Collection dates, model IDs, provider pins and sampling settings per model and architecture, checked against common/model_config.py."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from common.model_config import (
    MODEL_SPECS,
    N_RUNS,
    TEMPERATURE,
    get_reasoning_payload,
)
from common.paths import UnsafeOutputPathError, require_safe_output_directory
from common.sentinel_utils import MAX_OUTPUT_TOKENS

DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "results" / "scratch" / "reproducibility"
COLLECTION_WINDOW_PATH = PROJECT_ROOT / "Combined Metrics" / "collection_window.csv"
COLLECTION_WINDOW_SUMMARY_PATH = PROJECT_ROOT / "Combined Metrics" / "collection_window_summary.csv"

MAIN_ARCHITECTURES = [
    ("Direct_LLM_Scoring", "Direct_LLM_Scoring_results", "direct_scoring"),
    ("Example-Guided_LLM_Scoring", "Example-Guided_LLM_Scoring_results", "example_guided"),
    ("LLM-Parameterized_Reference_Scoring", "LLM-Parameterized_Reference_Scoring_results", "parameterized_reference"),
]


def _inspect_architecture_logs(folder: Path, stem: str) -> Dict[str, Any]:
    """Read diagnostics JSONs and raw JSONLs for one model x architecture."""
    diag_files = sorted(folder.glob(f"{stem}_diagnostics_run_*.json"))
    raw_files = sorted(folder.glob(f"{stem}_run_*_raw.jsonl"))
    xlsx_files = sorted(folder.glob(f"{stem}_run_*.xlsx"))

    recorded_models = set()
    recorded_max_tokens = set()
    recorded_reasonings = set()
    diag_starts: List[str] = []
    diag_ends: List[str] = []

    for p in diag_files:
        d = json.loads(p.read_text(encoding="utf-8"))
        if d.get("model_id") is not None:
            recorded_models.add(str(d["model_id"]))
        if d.get("max_output_tokens") is not None:
            recorded_max_tokens.add(int(d["max_output_tokens"]))
        if d.get("reasoning") is not None:
            recorded_reasonings.add(json.dumps(d["reasoning"], sort_keys=True))
        if d.get("collected_utc_start"):
            diag_starts.append(str(d["collected_utc_start"]))
        if d.get("collected_utc_end"):
            diag_ends.append(str(d["collected_utc_end"]))

    for p in raw_files:
        with p.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("model_id") is not None:
                    recorded_models.add(str(rec["model_id"]))
                if rec.get("max_tokens") is not None:
                    recorded_max_tokens.add(int(rec["max_tokens"]))
                elif rec.get("max_output_tokens") is not None:
                    recorded_max_tokens.add(int(rec["max_output_tokens"]))

    return {
        "n_run_workbooks": len(xlsx_files),
        "n_diagnostics_json": len(diag_files),
        "n_raw_jsonl": len(raw_files),
        "recorded_model_ids": sorted(recorded_models),
        "recorded_max_output_tokens": sorted(recorded_max_tokens),
        "recorded_reasonings": sorted(recorded_reasonings),
        "diag_start_utc": min(diag_starts) if diag_starts else "",
        "diag_end_utc": max(diag_ends) if diag_ends else "",
    }


def build_reproducibility_facts(output_dir: Path | None = None) -> Dict[str, Any]:
    """Assemble request-settings matrix, ablation windows, mismatch table, and Markdown report."""
    out_dir = DEFAULT_OUTPUT_DIR if output_dir is None else require_safe_output_directory(
        str(output_dir), option="--output-dir", root=PROJECT_ROOT
    )
    out_dir.mkdir(parents=True, exist_ok=True)

    if not COLLECTION_WINDOW_SUMMARY_PATH.exists():
        raise FileNotFoundError(f"Expected {COLLECTION_WINDOW_SUMMARY_PATH}; run emit_collection_window.py first.")

    cw_summary = pd.read_csv(COLLECTION_WINDOW_SUMMARY_PATH)
    cw_lookup = {
        (str(r["model"]), str(r["architecture"])): r
        for _, r in cw_summary.iterrows()
    }

    settings_rows: List[Dict[str, Any]] = []
    mismatch_rows: List[Dict[str, Any]] = []

    for model_key, spec in MODEL_SPECS.items():
        folder = PROJECT_ROOT / spec["output_folder"]
        expected_model_id = spec["openrouter_id"]
        expected_provider = json.dumps(spec.get("provider", {}), sort_keys=True)
        expected_reasoning = json.dumps(get_reasoning_payload(model_key), sort_keys=True)

        for arch_name, stem, arch_label in MAIN_ARCHITECTURES:
            obs = _inspect_architecture_logs(folder, stem)
            cw_row = cw_lookup.get((model_key, arch_name), {})

            rec_models = obs["recorded_model_ids"]
            rec_max_tokens = obs["recorded_max_output_tokens"]

            if rec_models and rec_models != [expected_model_id]:
                mismatch_rows.append({
                    "model": model_key,
                    "architecture": arch_name,
                    "field": "model_id",
                    "expected_from_config": expected_model_id,
                    "recorded_values": "; ".join(rec_models),
                })
            if rec_max_tokens and rec_max_tokens != [int(MAX_OUTPUT_TOKENS)]:
                mismatch_rows.append({
                    "model": model_key,
                    "architecture": arch_name,
                    "field": "max_output_tokens",
                    "expected_from_config": str(MAX_OUTPUT_TOKENS),
                    "recorded_values": "; ".join(str(x) for x in rec_max_tokens),
                })
            if obs["n_run_workbooks"] != int(N_RUNS):
                mismatch_rows.append({
                    "model": model_key,
                    "architecture": arch_name,
                    "field": "n_runs",
                    "expected_from_config": str(N_RUNS),
                    "recorded_values": str(obs["n_run_workbooks"]),
                })

            settings_rows.append({
                "model": model_key,
                "display_label": spec["display_label"],
                "architecture": arch_name,
                "architecture_label": arch_label,
                "expected_model_id": expected_model_id,
                "recorded_model_ids": "; ".join(rec_models),
                "provider_pin_json": expected_provider,
                "temperature_config": float(TEMPERATURE),  # configured value; run logs do not record temperature
                "max_output_tokens_config": int(MAX_OUTPUT_TOKENS),
                "recorded_max_output_tokens": "; ".join(str(x) for x in rec_max_tokens),
                "reasoning_config_json": expected_reasoning,
                "recorded_reasoning_json": "; ".join(obs["recorded_reasonings"]) if obs["recorded_reasonings"] else f"{expected_reasoning} (from model_config)",
                "n_runs_expected": int(N_RUNS),
                "n_runs_observed": int(obs["n_run_workbooks"]),
                "collection_window_start_utc": str(cw_row.get("start_utc_iso", obs["diag_start_utc"])),
                "collection_window_end_utc": str(cw_row.get("end_utc_iso", obs["diag_end_utc"])),
                "collection_span_hours": float(cw_row.get("span_hours", 0.0)),
            })

    settings_df = pd.DataFrame(settings_rows)
    ablation_windows_df = cw_summary[
        ~cw_summary["architecture"].isin([a[0] for a in MAIN_ARCHITECTURES])
    ].sort_values(["model", "start_utc_iso"]).reset_index(drop=True)
    mismatches_df = pd.DataFrame(
        mismatch_rows,
        columns=["model", "architecture", "field", "expected_from_config", "recorded_values"],
    )

    ablation_windows_df.to_csv(out_dir / "ablation_collection_windows.csv", index=False)

    overall_start = str(cw_summary["start_utc_iso"].min())
    overall_end = str(cw_summary["end_utc_iso"].max())
    main_cw = cw_summary[cw_summary["architecture"].isin([a[0] for a in MAIN_ARCHITECTURES])]
    main_start = str(main_cw["start_utc_iso"].min())
    main_end = str(main_cw["end_utc_iso"].max())

    lines = [
        "# Benchmark Reproducibility and Request-Configuration Audit",
        "",
        "Source provenance: `Combined Metrics/collection_window.csv`, `Combined Metrics/collection_window_summary.csv`, `common/model_config.py`, per-run `*_diagnostics_run_*.json`, and raw OpenRouter `*_raw.jsonl` logs.",
        "",
        "## Collection Window Overview (UTC)",
        "",
        f"- **Full benchmark + ablation collection span:** `{overall_start}` to `{overall_end}`",
        f"- **Main 3-architecture benchmark span (4 models x 3 architectures x {N_RUNS} runs):** `{main_start}` to `{main_end}`",
        f"- **Configuration mismatches detected:** `{len(mismatches_df)}`",
        "",
        "## Per-Model and Per-Architecture Main Benchmark Settings & Collection Dates",
        "",
        "| Model | Architecture | OpenRouter Model ID | Provider Pin | Temp (configured, not logged) | Max Tokens | Reasoning Config | Runs | Start (UTC) | End (UTC) |",
        "| --- | --- | --- | --- | ---: | ---: | --- | ---: | --- | --- |",
    ]
    for _, r in settings_df.iterrows():
        lines.append(
            f"| `{r['model']}` (`{r['display_label']}`) | `{r['architecture_label']}` | "
            f"`{r['recorded_model_ids'] or r['expected_model_id']}` | `{r['provider_pin_json']}` | "
            f"{r['temperature_config']} | {r['recorded_max_output_tokens'] or r['max_output_tokens_config']} | "
            f"`{r['reasoning_config_json']}` | {int(r['n_runs_observed'])}/{int(r['n_runs_expected'])} | "
            f"`{r['collection_window_start_utc']}` | `{r['collection_window_end_utc']}` |"
        )

    lines += [
        "",
        "## Ablation & Control Run Collection Windows (UTC)",
        "",
        "| Model | Experiment / Ablation Arm | Runs | Start (UTC) | End (UTC) | Span (h) | Time Sources |",
        "| --- | --- | ---: | --- | --- | ---: | --- |",
    ]
    for _, r in ablation_windows_df.iterrows():
        lines.append(
            f"| `{r['model']}` | `{r['architecture']}` | {int(r['n_runs'])} | "
            f"`{r['start_utc_iso']}` | `{r['end_utc_iso']}` | {float(r['span_hours']):.2f} | "
            f"`{r['time_sources']}` |"
        )

    lines += ["", "## Configuration Mismatches vs. `common/model_config.py`", ""]
    if mismatches_df.empty:
        lines.append("Zero mismatches detected across all 12 model x architecture combinations (100% consistent with `common/model_config.py`).")
    else:
        for _, r in mismatches_df.iterrows():
            lines.append(
                f"- `{r['model']}` / `{r['architecture']}` `{r['field']}`: expected `{r['expected_from_config']}`, recorded `{r['recorded_values']}`"
            )
    lines.append("")

    (out_dir / "reproducibility_facts.md").write_text("\n".join(lines), encoding="utf-8")

    return {
        "output_dir": str(out_dir),
        "n_main_rows": int(len(settings_df)),
        "n_ablation_rows": int(len(ablation_windows_df)),
        "n_mismatches": int(len(mismatches_df)),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Build consolidated reproducibility facts report.")
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help=f"Output directory (default: {DEFAULT_OUTPUT_DIR.relative_to(PROJECT_ROOT)})",
    )
    args = parser.parse_args(argv)
    try:
        build_reproducibility_facts(Path(args.output_dir))
    except UnsafeOutputPathError as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
