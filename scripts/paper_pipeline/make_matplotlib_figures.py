#!/usr/bin/env python3
"""Build the four paper figures as matplotlib PDFs and a preview sheet."""

import argparse
import ast
import io
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.patches import Patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from common.model_config import get_model_artifact_subdir  # noqa: E402
from common.paths import repository_path  # noqa: E402
from figure_style import (  # noqa: E402
    ARCHITECTURE_COLORS,
    ARCHITECTURE_LABELS,
    ARCHITECTURE_ORDER,
    ERRORBAR_CAPSIZE,
    ERRORBAR_KWARGS,
    GRID_COLOR,
    LIFESTYLE_RAER_COLOR,
    LIFESTYLE_TECHNICAL_COLOR,
    LINE_WIDTH,
    MARKER_SIZE,
    MODEL_COLORS,
    MODEL_LABELS,
    MODEL_MARKERS,
    MODEL_ORDER,
    MODEL_TICK_LABELS,
    TEXT_COLOR,
    apply_style,
)

FIGURE_NAMES = (
    "fig_lifestyle_emissions_impact.pdf",
    "fig_grouped_bars.pdf",
    "fig_mae_criterion.pdf",
    "fig_rag_ablation.pdf",
)
PREVIEW_PATH = (
    ROOT / "results" / "scratch" / "figure_green_palette_reference" / "matplotlib_figures_preview.png"
)


def source_constant(path, name):
    """Read a literal top-level assignment from an existing figure script."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for statement in tree.body:
        if isinstance(statement, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in statement.targets
        ):
            return ast.literal_eval(statement.value)
    raise ValueError(f"Could not find literal {name} in {path}")


def load_criterion_values():
    """Aggregate the existing per-run CSVs using the paper figure source logic."""
    paths = {
        model: repository_path(
            get_model_artifact_subdir(model, "metrics"), f"per_run_metrics_{model}.csv"
        )
        for model in MODEL_ORDER
    }
    per_run = pd.concat([pd.read_csv(paths[model]) for model in MODEL_ORDER], ignore_index=True)
    criteria = (
        ("energy_cost_mae", "Energy Cost"),
        ("environmental_mae", "Environmental"),
        ("comfort_mae", "Comfort"),
        ("practicality_mae", "Practicality"),
    )
    architectures = {
        "Direct_LLM_Scoring": "A_D",
        "Example-Guided_LLM_Scoring": "A_E",
        "LLM-Parameterized_Reference_Scoring": "A_H",
    }
    values = {}
    for metric, criterion in criteria:
        values[criterion] = {}
        for architecture, key in architectures.items():
            values[criterion][key] = {}
            for model in MODEL_ORDER:
                selected = per_run.loc[
                    (per_run["architecture"] == architecture)
                    & (per_run["model"] == model)
                    & (per_run["decision_type"] == "Overall"),
                    metric,
                ].dropna()
                values[criterion][key][model] = float(selected.mean())
    return values


def load_rag_values():
    """Read per-model retrieval ablation values from the current summary workbook."""
    path = repository_path("Combined Metrics", "rag_ablation_summary.xlsx")
    summary = pd.read_excel(path)
    configurations = (
        ("Retrieval\nk=1", "retrieval_k1"),
        ("Retrieval\nk=3", "control_k3"),
        ("Retrieval\nk=5", "retrieval_k5"),
        ("Alt.\nembedding", "alternate_embedding_k3"),
        ("No hidden\nparameters", "exemplars_no_hidden_params"),
        ("Random\nexemplars", "random_exemplars_k3"),
        ("No scores", "descriptions_no_scores_ranks"),
    )
    values = {}
    for model in MODEL_ORDER:
        values[model] = []
        for _, ablation_id in configurations:
            result = summary.loc[
                (summary["model_key"] == model) & (summary["ablation_id"] == ablation_id),
                "kendall_tau",
            ].iloc[0]
            values[model].append(float(result))
    return [label for label, _ in configurations], values


def make_lifestyle_figure(data):
    """Draw the three Dietz household-action quantities in one panel."""
    rows = sorted(data, key=lambda row: row[2])
    labels = [row[0] for row in rows]
    potential = np.array([row[2] for row in rows], dtype=float)
    plasticity = np.array([row[3] for row in rows], dtype=float)
    achievable = np.array([row[4] for row in rows], dtype=float)
    y = np.arange(len(rows))

    fig = plt.figure(figsize=(6.5, 4.4))
    grid = fig.add_gridspec(
        1, 2, width_ratios=(1.9, 1.1), left=0.30, right=0.99,
        bottom=0.15, top=0.90, wspace=0.10,
    )
    ax = fig.add_subplot(grid[0, 0])
    ax_plasticity = fig.add_subplot(grid[0, 1], sharey=ax)
    ax.barh(y, potential, height=0.64, color=LIFESTYLE_TECHNICAL_COLOR, label="Technical potential")
    ax.barh(y, achievable, height=0.64, color=LIFESTYLE_RAER_COLOR, label="Reasonably achievable (RAER)")
    ax.set_xlim(0, 60)
    ax.set_xticks((0, 20, 40, 60))
    ax.set_yticks(y, labels)
    ax.set_ylim(-0.6, len(rows) - 0.4)
    ax.set_xlabel("Emissions reduction (MtC per year)")
    ax.grid(axis="x", color=GRID_COLOR, linewidth=0.5)
    ax.set_axisbelow(True)
    ax.tick_params(axis="y", length=0, pad=3)
    ax.spines["left"].set_visible(False)

    ax_plasticity.hlines(y, 0, 100, color=GRID_COLOR, linewidth=LINE_WIDTH, zorder=1)
    ax_plasticity.hlines(y, 0, plasticity, color=LIFESTYLE_RAER_COLOR, alpha=0.45, linewidth=LINE_WIDTH, zorder=2)
    ax_plasticity.scatter(plasticity, y, s=MARKER_SIZE**2, color=LIFESTYLE_RAER_COLOR, zorder=3)
    for yi, value in zip(y, plasticity):
        ax_plasticity.text(value + 3, yi, f"{value:.0f}%", va="center", color=TEXT_COLOR)
    ax_plasticity.set_xlim(0, 116)
    ax_plasticity.set_xticks((0, 25, 50, 75, 100), ("0", "25", "50", "75", "100%"))
    ax_plasticity.set_xlabel("Behavioral plasticity (%)")
    ax_plasticity.tick_params(axis="y", left=False, labelleft=False)
    ax_plasticity.spines["left"].set_visible(False)
    ax_plasticity.spines["bottom"].set_position(("outward", 0))
    handles = [
        Patch(facecolor=LIFESTYLE_TECHNICAL_COLOR, label="Technical potential"),
        Patch(facecolor=LIFESTYLE_RAER_COLOR, label="Reasonably achievable (RAER)"),
    ]
    fig.legend(handles=handles, loc="upper center", bbox_to_anchor=(0.67, 0.99), ncol=2, frameon=False)
    return fig


def make_grouped_bars(data, model_names):
    """Draw the three overall metrics with one panel per metric."""
    model_keys = {"Gemini": "gemini", "DeepSeek": "deepseek", "GPT-OSS": "gptoss", "Qwen": "qwen"}
    models = [model_keys[name] for name in model_names]
    x = np.arange(len(models))
    width = 0.24
    panels = (
        ("kendall_tau", r"Kendall's $\tau$", (-0.05, 1.0)),
        ("top1", "Top-1 (%)", (0, 100)),
        ("mae", "MAE", (0, 0.3)),
    )
    fig, axes = plt.subplots(1, 3, figsize=(6.5, 4.5))
    for ax, (key, ylabel, ylim) in zip(axes, panels):
        panel = data[key]
        for index, architecture in enumerate(ARCHITECTURE_ORDER):
            means, deviations = panel[architecture]
            ax.bar(
                x + (index - 1) * width,
                means,
                width,
                yerr=deviations,
                capsize=ERRORBAR_CAPSIZE,
                error_kw=ERRORBAR_KWARGS,
                color=ARCHITECTURE_COLORS[architecture],
                label=ARCHITECTURE_LABELS[architecture],
                linewidth=0,
            )
        ax.set_ylabel(ylabel)
        ax.set_ylim(*ylim)
        ax.set_xticks(
            x,
            [MODEL_TICK_LABELS[model] for model in models],
            rotation=45,
            ha="right",
            rotation_mode="anchor",
        )
        ax.grid(axis="y", color=GRID_COLOR, linewidth=0.5)
        ax.set_axisbelow(True)
    handles, labels = axes[0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="upper center", bbox_to_anchor=(0.5, 0.99), ncol=3, frameon=False)
    fig.subplots_adjust(left=0.09, right=0.99, bottom=0.36, top=0.76, wspace=0.42)
    return fig


def make_criterion_figure(values):
    """Draw per-model MAE across the three architectures for each criterion."""
    fig, axes = plt.subplots(2, 2, figsize=(6.5, 4.6), sharex=True, sharey=True)
    for ax, (criterion, architecture_values) in zip(axes.flat, values.items()):
        for model in MODEL_ORDER:
            y = [architecture_values[architecture][model] for architecture in ARCHITECTURE_ORDER]
            ax.plot(
                np.arange(3), y,
                color=MODEL_COLORS[model],
                marker=MODEL_MARKERS[model],
                label=MODEL_LABELS[model],
            )
        ax.set_ylabel(f"{criterion} MAE")
        ax.set_ylim(0, 0.3)
        ax.set_yticks((0, 0.1, 0.2, 0.3))
        ax.set_xticks(np.arange(3), [ARCHITECTURE_LABELS[key] for key in ARCHITECTURE_ORDER])
        ax.grid(axis="y", color=GRID_COLOR, linewidth=0.5)
        ax.set_axisbelow(True)
    handles, labels = axes.flat[0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="upper center", bbox_to_anchor=(0.52, 0.99), ncol=2, frameon=False)
    fig.subplots_adjust(left=0.12, right=0.99, bottom=0.11, top=0.81, wspace=0.35, hspace=0.48)
    return fig


def make_rag_figure(labels, values):
    """Draw each model's Kendall tau for the seven retrieval configurations."""
    x = np.arange(len(labels))
    width = 0.19
    fig, ax = plt.subplots(figsize=(6.5, 3.8))
    for index, model in enumerate(MODEL_ORDER):
        ax.bar(
            x + (index - 1.5) * width,
            values[model],
            width,
            color=MODEL_COLORS[model],
            label=MODEL_LABELS[model],
            linewidth=0,
        )
    ax.axhline(0, color=TEXT_COLOR, linewidth=0.7)
    ax.set_ylabel(r"Kendall's $\tau$")
    ax.set_ylim(-0.1, 0.55)
    ax.set_yticks(np.arange(-0.1, 0.51, 0.1))
    ax.set_xticks(x, labels)
    ax.grid(axis="y", color=GRID_COLOR, linewidth=0.5)
    ax.set_axisbelow(True)
    handles, legend_labels = ax.get_legend_handles_labels()
    fig.legend(handles, legend_labels, loc="upper center", bbox_to_anchor=(0.5, 0.99), ncol=4, frameon=False)
    fig.subplots_adjust(left=0.12, right=0.99, bottom=0.22, top=0.82)
    return fig


def save_preview(figures, path):
    """Compose the four figures into a single horizontal PNG sheet."""
    preview = plt.figure(figsize=(26, 4.4))
    for index, figure in enumerate(figures):
        buffer = io.BytesIO()
        figure.savefig(buffer, format="png", dpi=120)
        buffer.seek(0)
        ax = preview.add_axes((index / 4 + 0.002, 0.01, 0.246, 0.98))
        ax.imshow(plt.imread(buffer))
        ax.axis("off")
    preview.savefig(path, dpi=120, facecolor="white")
    plt.close(preview)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, help="directory for the PDFs and preview")
    args = parser.parse_args()
    output_dir = args.output_dir.resolve() if args.output_dir else ROOT / "paper" / "Images"
    preview_path = output_dir / "matplotlib_figures_preview.png" if args.output_dir else PREVIEW_PATH
    pdf_paths = [output_dir / name for name in FIGURE_NAMES]
    targets = pdf_paths + [preview_path]
    existing = [path for path in targets if path.exists()]
    if existing:
        raise SystemExit("Refusing to overwrite existing output: " + ", ".join(map(str, existing)))
    output_dir.mkdir(parents=True, exist_ok=True)
    preview_path.parent.mkdir(parents=True, exist_ok=True)

    apply_style()
    lifestyle_data = source_constant(ROOT / "paper" / "Images" / "make_lifestyle_figure.py", "DATA")
    pgfplots = ROOT / "scripts" / "paper_pipeline" / "generate_pgfplots.py"
    grouped_data = source_constant(pgfplots, "DATA")
    grouped_models = source_constant(pgfplots, "GROUPED_BAR_MODELS")
    figures = [
        make_lifestyle_figure(lifestyle_data),
        make_grouped_bars(grouped_data, grouped_models),
        make_criterion_figure(load_criterion_values()),
    ]
    rag_labels, rag_values = load_rag_values()
    figures.append(make_rag_figure(rag_labels, rag_values))
    for figure, path in zip(figures, pdf_paths):
        figure.savefig(path, format="pdf")
    save_preview(figures, preview_path)
    for figure in figures:
        plt.close(figure)
    for path in targets:
        print(path)


if __name__ == "__main__":
    main()
