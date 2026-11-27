"""Shared visual settings for the paper's matplotlib figures."""

import matplotlib as mpl


ARCHITECTURE_ORDER = ("A_D", "A_E", "A_H")
ARCHITECTURE_LABELS = {
    "A_D": r"$\mathcal{A}_{\mathrm{D}}$",
    "A_E": r"$\mathcal{A}_{\mathrm{E}}$",
    "A_H": r"$\mathcal{A}_{\mathrm{H}}$",
}
ARCHITECTURE_COLORS = {
    # Tints of the paper PDF's colorLLMBox green.
    "A_D": "#CEE2D6",
    "A_E": "#80AF93",
    "A_H": "#3C8D5A",
}
LIFESTYLE_TECHNICAL_COLOR = "#CEE2D6"
LIFESTYLE_RAER_COLOR = "#3C8D5A"

MODEL_ORDER = ("gemini", "deepseek", "gptoss", "qwen")
MODEL_LABELS = {
    "gemini": "Gemini 3.8 Flash",
    "deepseek": "DeepSeek V4 Flash",
    "gptoss": "GPT-OSS 20B",
    "qwen": "Qwen3.5 9B",
}
MODEL_TICK_LABELS = {
    "gemini": "Gemini\n3.8 Flash",
    "deepseek": "DeepSeek\nV4 Flash",
    "gptoss": "GPT-OSS\n20B",
    "qwen": "Qwen3.5\n9B",
}
MODEL_COLORS = {
    # Distinct model colors retained from the compiled paper figures.
    "gemini": "#E69F00",
    "deepseek": "#56B4E9",
    "gptoss": "#009E73",
    "qwen": "#D55E00",
}
MODEL_MARKERS = {
    "gemini": "o",
    "deepseek": "s",
    "gptoss": "^",
    "qwen": "D",
}

LINE_WIDTH = 1.1
MARKER_SIZE = 4.0
ERRORBAR_CAPSIZE = 2.0
ERRORBAR_KWARGS = {"elinewidth": 0.8, "capthick": 0.8, "ecolor": "#263238"}
GRID_COLOR = "#E5E8EB"
TEXT_COLOR = "#263238"


def apply_style():
    """Apply the shared publication style to Matplotlib."""
    mpl.rcParams.update({
        "font.family": "serif",
        "font.serif": ["DejaVu Serif"],
        "font.size": 9.0,
        "axes.labelsize": 9.0,
        "xtick.labelsize": 9.0,
        "ytick.labelsize": 9.0,
        "legend.fontsize": 9.0,
        "text.color": TEXT_COLOR,
        "axes.labelcolor": TEXT_COLOR,
        "xtick.color": TEXT_COLOR,
        "ytick.color": TEXT_COLOR,
        "axes.edgecolor": TEXT_COLOR,
        "axes.linewidth": 0.7,
        "lines.linewidth": LINE_WIDTH,
        "lines.markersize": MARKER_SIZE,
        "xtick.major.width": 0.7,
        "ytick.major.width": 0.7,
        "xtick.major.size": 3.0,
        "ytick.major.size": 3.0,
        "axes.spines.top": False,
        "axes.spines.right": False,
        "axes.grid": False,
        "mathtext.fontset": "dejavuserif",
        "pdf.fonttype": 42,
        "ps.fonttype": 42,
        "figure.facecolor": "white",
        "savefig.facecolor": "white",
    })
