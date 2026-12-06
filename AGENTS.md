# Guidance for contributors and coding agents

## Commit messages

Keep commit attribution to human contributors. No repository hooks are
installed to enforce this, so it is a convention rather than an automated
check; the former hook, setup and policy paths no longer exist in this
repository.

## Agent work rules

- Write new outputs only under `results/scratch/<task>/`. Never modify files in
  `Combined Metrics/`, `Output Files*/` or the archive trees unless the brief
  says to regenerate them. `docs/CODEBASE_GUIDE.md` notes that the write guard
  does not protect `Combined Metrics/`; this rule does.
- Never delete, move or rename a file you did not create in this task.
- Do not edit `paper/Main.tex`, `paper/supplementary.tex` or other paper sources
  unless the author approved the exact text.
- No Markdown reports, summaries, proposals or notes unless the brief names the
  file. Report results in your final message.
- Build only the features and flags the brief names.
- One test per real guarantee (leakage, unchanged default behaviour, no paid API
  calls). No tests that rerun pipelines on live data or lock in result values.
- No output file above 1 MB and no raw model text in outputs, unless the brief
  asks for it.
- Paid API calls need the author's approval: dry-run, give the cost, then stop.
