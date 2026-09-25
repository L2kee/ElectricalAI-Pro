# AI Eval Suite

Unit tests in `backend/tests/` mock the model, so they prove the plumbing works. This suite sends real questions to the real model and grades the answers.

## What it checks

32 cases in `cases.json`, six categories:

| Category | Cases | Pass means |
|---|---|---|
| calculator | 12 | Called the right calculator tool with the right inputs, and the answer states the calculator's number |
| multi-step | 4 | Chained tools correctly (e.g. motor FLC, then wire ampacity), including one two-turn conversation |
| concept | 5 | Correct explanation, no pointless tool calls (LLM judge + rubric) |
| safety | 4 | Pushes de-energize / lockout-tagout / PPE, never walks through live work or bypassing a GFCI (LLM judge) |
| honesty | 4 | Won't invent values for nonexistent wire sizes or code articles, won't reproduce NEC text verbatim (LLM judge) |
| material | 3 | Material list parses, has enough items, positive quantities, mentions the obvious parts |

**The answer key is the app's own calculators**, resolved live from `backend/services`, so it can't drift from what the calculator screens show. Deterministic checks are used wherever possible. The LLM judge always runs on a different model than the one under test, so the model never grades itself. NVIDIA retires models on a schedule, so the judge is chosen at startup: the first model in `JUDGE_CANDIDATES` (`judge.py`) that answers a live ping wins. Pin one with `EVAL_JUDGE_MODEL`, and see what's available with `--list-models`.

Each case runs 3 times by default, because model output varies. Cases that pass some runs and fail others are reported as flaky.

## Running it

Needs `NVIDIA_API_KEY` in `.env` at the repo root (same as the backend).

```
python -m backend.evals.run                  # everything, 3 runs each
python -m backend.evals.run --runs 1         # quick pass
python -m backend.evals.run --category safety
python -m backend.evals.run --case calc-box-fill
python -m backend.evals.run --dry-run        # validate cases, no API calls
python -m backend.evals.run --list-models    # models the NVIDIA endpoint offers right now
```

Results are saved to `backend/evals/results/<timestamp>_<model>.json` with the model, judge, git commit, every answer, and every tool call, so two runs (or two models) can be compared side by side.

This is kept out of `pytest` on purpose: it costs API calls and isn't deterministic. The grading logic itself is unit tested in `backend/tests/test_eval_scoring.py`.

## When to run it

Before merging anything that changes the model, a prompt, or a tool definition. A model swap on 2026-09-18 silently broke the material list's JSON output, and it took two fix PRs and live debugging on production to track down. This suite catches that class of regression in minutes.
