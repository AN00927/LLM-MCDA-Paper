# LLM-MCDA

**Benchmarking LLM integration strategies for MCDA-assisted household energy decision support**

[![CI](https://github.com/AN00927/LLM-MCDA-Paper/actions/workflows/test.yml/badge.svg)](https://github.com/AN00927/LLM-MCDA-Paper/actions/workflows/test.yml)

Code, scenario workbooks, deterministic reference calculators, collected model
outputs and statistical analyses for the study by Ahaan Nigam and River Huang.
The study asks where a large language model (LLM) belongs in a multi-criteria
decision analysis (MCDA) workflow for routine household energy decisions.
Results, methods and limitations are reported in the manuscript; this README
covers what is in the repository and how to reproduce it.

The repository includes the per-run outputs used by the paper, so the analysis
can be reproduced without an API key. Collecting new model responses requires an
OpenRouter account and incurs provider charges.

## What is compared

Three architectures are scored against a deterministic, physics-based
multi-attribute value theory (MAVT) reference:

| Label | Runner | What the LLM does |
|---|---|---|
| `A_D` | [`architectures/Direct_LLM_Scoring.py`](architectures/Direct_LLM_Scoring.py) | Assigns four criterion scores to each alternative |
| `A_E` | [`architectures/Example-Guided_LLM_Scoring.py`](architectures/Example-Guided_LLM_Scoring.py) | Scores each alternative after one retrieved, solved example |
| `A_H` | [`architectures/LLM-Parameterized_Reference_Scoring.py`](architectures/LLM-Parameterized_Reference_Scoring.py) | Extracts withheld engineering parameters; the calculators score and rank |

[`architectures/calculator_rules_prompt.py`](architectures/calculator_rules_prompt.py)
builds the optional calculator-rules prompt for `A_D` and `A_E`. It reads every
constant from the calculators and `common/model_config.py`, so the prompt cannot
drift from the reference.

The 195 test scenarios and 90 disjoint retrieval scenarios are:

| Decision type | Test | Retrieval | Total |
|---|---:|---:|---:|
| Thermostat / HVAC | 70 | 35 | 105 |
| Appliance scheduling | 65 | 35 | 100 |
| Shower duration | 60 | 20 | 80 |
| **Total** | **195** | **90** | **285** |

Retrieval scenarios are used only for the `A_E` index and the non-LLM baselines.
Each test scenario has three alternatives, scored on Environmental Impact (35%),
Energy Cost (30%), Comfort (20%) and Practicality (15%).

The HVAC, appliance and shower calculators are in [`calculators/`](calculators/).
Each constant carries a source or modeling-assumption comment.
[`scripts/validation/solar_irradiance.py`](scripts/validation/solar_irradiance.py)
derives the HVAC seasonal window-irradiance constants from TMY3 weather files; it
is not imported at run time.

## Models, API calls and cost

One fixed OpenRouter route and provider pin per model; fallbacks are disabled.

| Key | Model | OpenRouter model ID | Provider pin | Reasoning |
|---|---|---|---|---|
| `gemini` | Gemini 3.8 Flash | `google/gemini-3.8-flash:floor` | `google-ai-studio/flex` | `minimal` |
| `deepseek` | DeepSeek V4 Flash | `deepseek/deepseek-v4-flash-0731:floor` | `relace/fp4` | `none` |
| `gptoss` | GPT-OSS 20B | `openai/gpt-oss-20b:floor` | `darkbloom/fp8` | `low` |
| `qwen` | Qwen3.5 9B | `qwen/qwen3.5-9b:floor` | `venice/fp8` | `none` |

Defaults: `MODEL_KEY=gemini`, `N_RUNS=5`, `TEMPERATURE=0.3`, set in
[`common/model_config.py`](common/model_config.py) with the retry policy and
criterion weights.

`A_D` and `A_E` make 3 calls per scenario (585 per run); `A_H` makes 1 (195 per
run). The main benchmark is 27,300 calls: 4 models x 5 runs x (585 + 585 + 195).

Recorded cost and tokens (prompt + completion) per run over the 195 test
scenarios. Multiply by five for a five-run cell. Provider prices change; these
are the recorded costs, not a quote.

| Architecture | Gemini | DeepSeek | GPT-OSS | Qwen |
|---|---:|---:|---:|---:|
| `A_D` | $0.4812 / 569.7k | $0.0140 / 397.1k | $0.0145 / 492.2k | $0.0435 / 423.7k |
| `A_E` | $0.4284 / 531.8k | $0.0136 / 385.7k | $0.0143 / 479.7k | $0.0419 / 407.8k |
| `A_H` | $0.0800 / 121.7k | $0.0056 / 103.0k | $0.0039 / 123.0k | $0.0119 / 112.4k |

## Reproducing

### Install

Python 3.11 or newer; CI uses 3.12, which is the recommended version. No GPU is
needed. Keep the pinned versions in [`requirements.txt`](requirements.txt) when
reproducing published numbers.

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv -r requirements.txt
uv pip install --python .venv -e .
```

Without uv, create a `.venv` with `python -m venv .venv` and install the same two
targets with `pip`. Commands below are written as `python ...`; on Windows use
`.\.venv\Scripts\python` and backslash paths.

The raw model responses (`*_raw.jsonl`) are stored with Git LFS. After cloning,
run `git lfs install && git lfs pull`; otherwise those files are pointers.

### Reproduce the analysis (no API key)

```bash
python -m scripts.paper_pipeline.run_paper_pipeline --list   # show stages
python -m scripts.paper_pipeline.run_paper_pipeline
```

The pipeline makes no API calls. It recomputes metrics, confidence intervals,
baselines, ablation and sensitivity analyses and statistical tests from the
tracked outputs. The `weights` and `sensitivity` stages overwrite tracked
methodology workbooks and are skipped unless you pass
`--allow-tracked-output-writes`.

### Collect new responses

Copy [`.env.example`](.env.example) to `.env` and set `OPENROUTER_API_KEY`. Build
the `A_E` retrieval index (rebuild whenever the retrieval workbooks change):

```bash
python scripts/collection/build_rag_index.py
```

Then run each architecture per model into a new scratch directory:

```bash
export MODEL_KEY=gemini   # PowerShell: $env:MODEL_KEY = "gemini"
python architectures/Direct_LLM_Scoring.py --output-dir results/scratch/gemini/direct
python architectures/Example-Guided_LLM_Scoring.py --output-dir results/scratch/gemini/example-guided
python architectures/LLM-Parameterized_Reference_Scoring.py --output-dir results/scratch/gemini/parameterized
```

Runners resume from completed run files and fail loudly on malformed responses.
`--output-dir` is required: [`common/paths.py`](common/paths.py) refuses writes
into the frozen `Output Files ...` folders.

### Tests

```bash
python -m pytest -v
```

The tests check that each calculator regenerates its frozen ground-truth
workbook, the MAVT weights, aggregation and ranking, the per-scenario metrics,
the RAG-ablation scenario sampler, that the calculator-rules prompt matches the
calculators, and that the rule-based baseline sees only what `A_H`'s extraction
step sees. CI ([`.github/workflows/test.yml`](.github/workflows/test.yml)) also
runs the `weights` stage in a clean checkout and two offline analysis scripts.

## Repository layout

```text
architectures/          The three runners and the calculator-rules prompt builder
calculators/            Deterministic HVAC, appliance and shower reference models
common/                 Paths and write guards, model config, MAVT, weighting
data/scenarios/         Test/retrieval partition used to build the scenario workbooks
workbooks/
  scenarios/            Test and retrieval scenario workbooks
  ground_truth/         Frozen calculator outputs
  methodology/          Objective-weight and weight-discrimination diagnostics
  older_runs/           Pre-rerun (Sept 2026) workbooks
Output Files <model>/   Frozen per-model outputs: run workbooks, raw responses,
                        diagnostics, ablations, metrics/
Combined Metrics/       Cross-model metrics, confidence intervals and tests
archive/                Pre-rerun per-model outputs
results/                Legacy nearest-neighbor baseline metrics; scratch/ for new runs
scripts/
  collection/           Scenario workbooks and the retrieval index
  experiments/          Baselines and ablation runners
  analysis/             Metric and diagnostic calculations
  validation/           CIs, significance, sensitivity, constant derivations
  paper_pipeline/       Offline paper-analysis entry point and figures
tests/                  Unit and calculator regression tests
run_registry.py         Run metadata and artifact registration
```

The manuscript source (`paper/`) is not tracked.

## Workbook columns

Column names are snake_case and match across workbooks. When editing a workbook,
keep time-like values as text so Excel does not convert them, and leave blank
placeholder columns blank.

| Workbook | Notes |
|---|---|
| `workbooks/scenarios/TestScenarios.xlsx` | What the LLMs see. Stores **band labels**, not raw values: `house_age` (5-yr bands to 20, then 10-yr), `appliance_age` (3-yr bands to 12, then 5-yr), `flow_rate` (`low_flow` / `standard` / `high_flow`). Each label column is filled only for its decision type. No `hvac_age` or `gpm`. Alternatives are text (setpoints including `Off`, clock times, durations). |
| `workbooks/scenarios/{HVAC,Appliance,Shower}Scenarios.xlsx` | Full engineering inputs per test scenario, including the parameters withheld from the LLM. Appliance alternatives are clock times stored as text; HVAC alternatives are setpoints; shower alternatives are durations in minutes. |
| `workbooks/scenarios/*RAGScenarios.xlsx` | Retrieval scenarios, one row per alternative, with criterion scores, `mavt_score`, `rank` and raw quantities (`raw_kwh`, `raw_cost`, `raw_emissions`, `raw_water_gallons`). Appliance `alternative` is a time string. Raw `appliance_age` is shown to `A_E` as a band label, matching the test side. |
| `workbooks/ground_truth/ground_truth_{hvac,appliance,shower}.xlsx` | Reference calculator output for the test scenarios, in the same layout as the retrieval workbooks. |
| `workbooks/methodology/*.xlsx` | Entropy and MEREC objective weights, weight discrimination and cost/environment collinearity. |

## License and citation

Software: [MIT](LICENSE). Scenario workbooks, reference scores, collected
outputs and derived metrics: [CC BY 4.0](DATA_LICENSE); third-party source data
keep their own terms. Cite via [`CITATION.cff`](CITATION.cff), and the
manuscript once published:

```bibtex
@dataset{nigam2026llmmcda,
  author    = {Nigam, Ahaan and Huang, River},
  title     = {LLM-MCDA: AI-Assisted Multi-Criteria Decision Analysis
               for Household Energy Optimization},
  year      = {2026},
  publisher = {GitHub},
  url       = {https://github.com/AN00927/LLM-MCDA-Paper}
}
```

Questions: [Ahaan Nigam](mailto:ishaannigam27@gmail.com). For reproducibility
issues, include the commit, model, architecture and command.
