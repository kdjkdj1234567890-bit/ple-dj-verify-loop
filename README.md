# dj-verify-loop — a coding-agent harness with a verifier in the loop

Entry for the **Google – Agent Harness on Physical-Engineering's Last Exam** competition
(Kaggle, $400k, closes 2027-01-06 08:59 KST). This repository is the whole submission: the
harness (`submission.yaml`, `serve.py`, `harness.py`, `djverify.py`), its offline tests, and
the dev-set `artifacts/` the portal grades.

## What this harness is

The agent is [Pi](https://github.com/badlogic/pi-mono) (`@earendil-works/pi-coding-agent`) running
headless with its `read`/`write`/`edit`/`bash` tools redirected into the task container through
the competition protocol, exactly as in the official sample. `dj-verify-loop` wraps it in a
deterministic shell that fixes the failures the sample hits on the dev set:

| Dev task (sample, Claude Opus 5.5 baseline) | Reward | What actually happened |
|---|---|---|
| `foundation-strategy` | 0.0 | 73 steps, then killed at the deadline with **no file** at the graded path |
| `solar-witness-test-package` | 0.0 | 22 steps spent probing an application API; **nothing filed** |
| `data-hall-mep-routing` | 0.0 | wrote `output/solution.py`, never left `output/model.ifc` |
| `data-hall-mep-routing-offset` | 0.0 | same: generator script on disk, artifact missing |

None of those four is a knowledge failure. Each run ends with the graded surface empty: no
file, a script that was never executed, or an application write that never happened. So the
harness does what a careful engineer does around a strong but over-eager assistant:

1. **Contract before generation.** `djverify.contract()` parses the instruction and extracts
   every path the grader reads — absolute paths, `output/...` paths, `save it as X.docx`,
   `named Y.pdf`, deliverable folders (`output/`), and artifacts a script must produce
   (`output/model.ifc` next to `output/solution.py`). Required vs optional is decided from the
   sentence ("optional side file" and "its absence is not a gate failure" stay optional), and
   paths filed in a task application (document store, case tracking) are marked external
   instead of being looked for on disk. On the 29 dev instructions this finds a required
   deliverable for **29/29** tasks (measured, see `tests/`).
2. **An anytime schedule, enforced not suggested.** The task's `limits.agent_timeout_sec`
   becomes three phases: a **v1 sprint** capped at the first 20% of the budget whose only job is
   a valid file at every required path, a **v2 improvement** round to 55%, and a **v3 repair**
   round for the rest. If the sprint ends with a required path still empty the harness writes a
   v1 *skeleton* there itself — a valid file that restates the instruction's own sections and
   says it holds no answer — so a timeout can cost quality, never the whole task. See
   [Anytime v1 → v2 → v3](#anytime-v1--v2--v3).
3. **A verifier between rounds.** After round 1 a stdlib-only checker is written into the task
   container and run over the contract: existence, non-empty, opens in its format (zip/OOXML,
   STEP/IFC, JSON, CSV, Python AST, PDF magic), placeholder text, symlinks, and — for a
   generator script — the script is executed and its output re-checked.
4. **A repair round, only when it earns its cost.** If a required deliverable failed, or the
   improvement round finished far below its time budget, a third self-contained round gets the
   verifier verdict, the progress log and the remaining time. Every phase that checks out is
   snapshotted under `.ple/backup/<tag>/` and the **best** version seen is restored before the
   run ends, so no late regression can undo work already earned.
5. **Honest final message.** The last message carries the harness-verified state of every
   deliverable, so a partial run reads as a partial run.

Nothing in the wrapper knows the engineering answer: it checks the *shape* and *integrity* of
what the agent produced and forces the run to end with a valid file on disk.

### Anytime v1 → v2 → v3

| Phase | Budget | Model tier | Objective |
|---|---|---|---|
| **v1 sprint** | first 20% (`DJV_V1_FRACTION`) | cheap | a valid file at every required path, every section/field present, script run once |
| **v1 skeleton** | 0 (no model) | — | only if a required path is still empty: the harness writes a valid skeleton there and says so |
| **v2 improve** | to 55% (`DJV_V2_FRACTION`) | routed by difficulty | improve the same files in place, against the verifier's verdict on v1 |
| **v3 repair** | the rest | strong | fix what the check still fails, or spend a clean check on a second improvement pass |

The four zero-reward dev tasks are the reason the first phase exists and is *enforced*: the
instruction already told the baseline to "create a complete submission early", and the run still
reached the deadline with the graded path empty. A milestone in a prompt is a suggestion; a
hard phase cap plus a harness-written skeleton is not.

### Difficulty routing (a Pareto split)

`djverify.difficulty()` scores the *run shape* of the task before any model call — instruction
length, number of required deliverables, distinct formats, a script that must run, application
(MCP) writes, drawings to read as images, mechanically checked gates — and bands it
`light` / `standard` / `heavy`. `djverify.route()` spends the tiers accordingly:

* the **v1 sprint is always the cheap tier**: it buys insurance against the timeout zero, and the
  strong model buys the same file for more;
* the **v2 improvement is strong when the shape is hard** (script, application writes, several
  formats) and stays cheap when a single-format memo is all that is asked;
* the **v3 repair is always strong**, because it has to fix something specific against a verdict.

Measured on the 29 dev instructions: `light` 10, `standard` 14, `heavy` 5; all four zero-reward
tasks land `standard` or above, and two are `heavy` (the routing pair, score 7.3 and 7.8). The
tiers are environment knobs and default to `MODEL_NAME`, so the entry runs unchanged: set
`DJV_MODEL_CHEAP` / `DJV_MODEL_STRONG` (both read by one provider block, each phase passing its
own `--model`) and `DJV_ROUTE=cheap|strong` to force a tier.

## Layout

| File | Purpose |
|---|---|
| `submission.yaml` | entry name, `model_api`, install and serve commands |
| `serve.py` | WebSocket endpoint: hands each task to `harness.solve` |
| `harness.py` | two-round orchestration, budget, snapshots, final message |
| `djverify.py` | contract extraction, in-container checker, v1 skeleton, versioned snapshots, prompts, budget phases, difficulty routing |
| `task-tools.ts`, `taskbridge.py` | Pi tool bridge and the competition protocol (unchanged) |
| `tests/test_djverify.py` | 32 offline tests: contract parsing, checker verdicts, the v1 skeleton, versioned snapshot/restore, budget phases, difficulty routing |
| `tests/test_phases.py` | 4 sequence tests: a silent v1 still ends with a valid tree, the best version beats the latest, the routed tiers reach each phase (needs `websockets`) |
| `docs/EXPERIMENTS.md` | baseline failure analysis and the measurements behind the design |
| `artifacts/` | dev-set artifacts (regenerated by `eval/run.py`) |

## Run it

```bash
uv run python -m kit validate  ../ple-dj-verify-loop      # submission.yaml only, no Docker
uv run python -m kit check     ../ple-dj-verify-loop      # full local check (Docker + model proxy)
uv run python eval/run.py      ../ple-dj-verify-loop --env-file local.env --tasks <ids>
python3 -m unittest discover -s tests -v                  # the harness' own tests
```

Knobs (environment, optional): `DJV_ROUNDS=1` runs the single-round baseline for ablations,
`DJV_THINKING=max|high|low` forwards Pi's thinking level, `DJV_V1_FRACTION` / `DJV_V2_FRACTION`
move the phase caps, `DJV_V1_STEPS` sets the v1 sprint's step target, `DJV_MODEL_CHEAP` /
`DJV_MODEL_STRONG` / `DJV_ROUTE` set the tiers.

## Results so far

* `python -m kit validate`: **ok** (see `docs/EXPERIMENTS.md` for the exact output).
* Contract coverage over the 29 dev instructions: **29/29** tasks yield at least one required
  deliverable; the four 0.0 tasks resolve to `output/submission.zip`, `output/model.ifc` +
  `output/solution.py`, and a document-store filing (`external`), respectively.
* Offline tests: **36 tests, OK** (`python3 -m unittest discover -s tests`; the four sequence
  tests skip when `websockets` is absent, as in a plain checkout).
* Difficulty routing over the 29 dev instructions: `light` 10 / `standard` 14 / `heavy` 5; the
  four zero-reward tasks are `standard`+ (routing pair `heavy`, 7.3 / 7.8).
* The v1 skeleton is a *valid* file in every format it writes: `.ifc` opens in ifcopenshell
  0.9.0 with **0 express-rule violations** (55 entities), `.docx` in python-docx, `.xlsx` in
  openpyxl.
* Dev-set artifacts in `artifacts/` are the **sample's** Opus 5.5 run and must be regenerated
  with this harness on a Docker host before the final submit; `eval/run.py` writes them.

## Licence

Apache-2.0 (`LICENSE`). Portions (`harness.py` base, `task-tools.ts`, `taskbridge.py`,
`AGENTS.md`) are the official submission template © 2026 Google LLC.
