# Campaign budget agent

**An LLM agent that decides where a marketing budget goes, and an evaluator that measures how often it is wrong.**

Built for HackerRank Orchestrate (December 2026), *"Are the Campaigns Working?"*. Final result: **909th of 4,448 finishers** (60,000+ registrants reported). Component scores: output quality (CSV) 23.1/30, code 21.3/30, interview 13.2/30, AI chat 8.7/10.

The core idea: **code owns every number; Claude only makes the judgments code cannot make.** That means reading an ad's image or video against a placement rule, deciding whether an A/B arm is contaminated, and writing the plan's prose. Claude changes a decision only through small, validated *directives*. The engine then re-solves, and every change is logged per case.

## Results (500 scored requests, one clean run with the cache off)

| | |
|---|---|
| Evaluator verdicts | **499 PASS · 1 WARN · 0 FAIL**, with 0 fallbacks to code-only plans |
| Cost | **$14.23 for 500 requests**, about $0.03 per request (~9× below the first all-Opus estimate) |
| Golden score on the 37 public samples | code only 79.9 → Haiku 98.2 → routed Haiku/Sonnet 98.3 |
| LLM-judge error rates (measured) | wrong-FAIL **65% → 2.7%** after calibration · wrong-PASS **13% → 0%** on 15 deliberately broken plans |
| Run-to-run stability | 0.8% of allocations differ between two clean runs; 0 metric-status changes |
| Consistency | 171 byte-identical request pairs with different data: 0 cases where the same evidence gave a different plan |

## How it works

```mermaid
flowchart LR
  R[Request<br/>budget, question, as_of] --> E[Deterministic engine<br/>evidence at as_of, eligibility,<br/>limits, ranking, allocation]
  E --> C[Claude<br/>intent, media reading,<br/>judgment, prose]
  C --> D{Directive validator<br/>quotes required,<br/>bad directives dropped}
  D --> E2[Engine re-solves]
  E2 --> V[Prose validator<br/>citations, timestamps,<br/>one repair call]
  V --> O[output row + per-case trace]
  V -. fails twice .-> F[Deterministic fallback]
```

1. **Deterministic engine** (`code/agent/engine.py`). Only evidence reported on or before `as_of` exists. Dashboards, planning decks and placeholders never override signed reports, and an unreviewed snapshot counts as *pending*. On top of that the engine applies eligible scopes, the latest effective ad limits and exact-fraction secondary limits (equality passes). It ranks by the request's objective (cost per outcome, net value, or outcomes per dollar; indivisible blocks by projected total) and allocates greedily within every cap.
2. **Claude layer** (`code/agent/llm_layer.py`).
   - A Haiku intent parse and Haiku media inspection (video contact sheets with timestamps, or images), both cached.
   - One structured main call. Haiku is the default; code routes to Sonnet only when the data shows pooled A/B arms, conditional ad limits or a priced or dated test.
   - Hard cases get a second, independent draw (*self-consistency*), and disagreements are flagged.
   - **Directives** are the only way to change a decision: exclude a pair or a delivery, shared cap, value per outcome, minimum outcomes, fixed blocks, maximum pairs. A numeric directive needs a verbatim quote from the request or the limit text. Exclusions that only re-argue a limit or a report version are dropped.
3. **Validation and repair** (`code/agent/validator.py`, `writer.py`). Citations must exist, be visible at `as_of` and describe the cited record correctly. Pooled records are cited with their own values. Malformed JSON gets a tolerant parse plus one repair call; after that, the deterministic plan is used and the fallback is marked.

## The evaluator, and why it can be trusted

`code/evaluation/` has two layers:

- **Deterministic checks on every case**, re-run from the trace: the output contract, budget and caps, cutoff dates, the citation match, secondary limits, and twin-pair consistency.
- **A calibrated LLM judge** (`judge.py`). It receives verified facts, the content of every cited record (records from other cases or published after the cutoff are marked as such) and the media descriptions. It returns typed findings: decision, evidence or wording, each major or minor. Only a major decision or evidence finding can FAIL a case.

Its error rates were *measured*, not assumed:
- `judge_calibration.py` runs the judge on the 37 golden plans: the wrong-FAIL rate went from 64.9% (first version) to 2.7%.
- `judge_mutation.py` breaks 15 golden plans on purpose (over budget, post-cutoff citation, nonexistent source, …). The wrong-PASS rate went from 13.3% to 0% after one adjustment, and the deterministic layer alone catches 15/15.

Supporting studies:
- `ablation.py`: code only, Haiku, router, router + self-consistency.
- `metamorphic.py`: twin pairs and counterfactual perturbations.
- `make_dev_slice.py`: a fixed slice of hard cases by trap family.

## Three things I learned

1. **Self-consistency found a bug in my code, not in the model.** Two draws on the same case disagreed while passing identical directives, so the error had to be deterministic. A hand calculation on one case showed the engine ranked indivisible budget blocks per dollar instead of by projected total. The fix became a general rule with a unit test, and it changed 9 allocations.
2. **An LLM judge is a flagger, not an oracle.** The first judge failed 65% of *correct* plans. Verified facts, typed findings and a mutation test made it usable, and I still overrode it when scope caps proved it wrong.
3. **Measure a fix as a trade.** An experiment gave each self-consistency draw its own media reading. It fixed one image-judgment case, but its re-sampling broke another one. One for one, so I shipped the clean, reproducible run and kept the experiment on a branch.

Every decision, with its reason and its measured effect, is in [`docs/DECISIONS.md`](docs/DECISIONS.md).

## Running it

The challenge dataset is **not included** (it belongs to HackerRank). Place the challenge's `dataset/` folder at the repository root.

```bash
python3 -m venv .venv && .venv/bin/pip install -r code/requirements.txt
echo "ANTHROPIC_API_KEY=..." > .env          # gitignored; never committed

.venv/bin/python code/main.py --no-llm --sample          # deterministic engine only, $0
.venv/bin/python -m unittest discover -s code/tests       # unit tests (need the dataset)
.venv/bin/python code/main.py --run-id full               # all requests -> output.csv + code/traces/
.venv/bin/python code/evaluation/main.py --judge --judge-random 40 --usage-run-id full
```

- **Cost guard.** `code/config/budget.json` sets hard USD caps per run label. They are checked against a local usage ledger before every API call, and the run stops cleanly at the cap.
- **Reproducibility.** Model responses are cached on disk, so re-running the same command replays them at $0. `NO_DISK_CACHE=1` forces a fresh run. Between two fresh runs, numbers, eligibility and gating were identical; the remaining variance (~1% of allocations) is in judging an image against a placement rule.
- **Traces.** Every case writes `code/traces/<set>/<case_id>.jsonl`: retrieval, engine baseline, each model call with its tokens, the directives applied and why, validation, and the final row.

## Repository layout

```
code/
  main.py              entry point
  agent/               engine, Claude layer, validator, writer, media tools, tracing
  prompts/             system, intent and vision prompts
  evaluation/          evaluator, judge, calibration, mutation, ablation, metamorphic tests
  config/              budget caps and model prices
  tests/               unit tests
docs/DECISIONS.md      decision log with reasons and measured effects
```

Models: Claude Haiku 5.5 and Claude Sonnet 5.5 via the Anthropic API. Built with Claude Code.

Licensed under the MIT License (see `LICENSE`).

*Not affiliated with or endorsed by HackerRank. The challenge data and media are not redistributed here.*
