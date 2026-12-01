# Baseline failure analysis (why the wrapper exists)

All numbers below were measured on the committed `artifacts/` of the official submission
template (**Pi 1.1.0 + `google-cloud/claude-opus-5-5`**, 29 dev tasks), by reading
`artifacts/manifest.json` and `artifacts/<task>/trajectory.json`. Nothing here is a guess about
the hidden set: it is what the sample actually produced.

## 1. The score surface

| Metric | Value |
|---|---|
| Dev tasks | 29 |
| Mean reward | **0.4912** |
| Reward 1.00 | 2 (`backfeed-energization-reply`, `data-center-site-model`) |
| Reward 0.00 | **4** (`foundation-strategy`, `solar-witness-test-package`, `data-hall-mep-routing`, `data-hall-mep-routing-offset`) |
| Tasks with **no file** at any graded path | 2 |

## 2. The four zeroes are run-shape failures, not knowledge failures

| Task | Steps | Last agent event | Files captured at graded paths |
|---|---|---|---|
| `foundation-strategy` | 73 | `[tool call]` (killed mid-call at the deadline) | **none** |
| `solar-witness-test-package` | 22 | "Now the case tracking in OpenProject. Let me check API access." | **none** |
| `data-hall-mep-routing` | 124 | "I've written `output/solution.py` … writes … `sys.argv[1]` (default `output/model.ifc`)" | `output/solution.py` only |
| `data-hall-mep-routing-offset` | 160 | same shape: generator claimed, `reconciliation.json` claimed "already run" | `output/solution.py` only |

What those four have in common:

1. **The graded path was never populated.** `foundation-strategy` says in its own instruction
   "create a complete submission early, then improve it in place" and still ended with nothing.
   Spending the full six hours and dying at the deadline with an empty `output/` scores 0
   regardless of the quality of the analysis.
2. **A generator is not an artifact.** For the two routing tasks the grader reads the IFC model
   (`output/model.ifc`); the run left the script that would have produced it. The instruction
   names both paths, so a single `ls` before finishing would have caught it.
3. **Application writes were attempted as API probes.** `solar-witness-test-package` needed a
   document filed in the Program Office's document store and items logged in case tracking (MCP
   servers). The run tried to reach the application over HTTP instead of calling its MCP tools,
   and never filed anything.

## 3. What the wrapper changes

| Failure | Mechanism in `dj-verify-loop` |
|---|---|
| empty graded path at the deadline | contract extraction + 15%-of-budget "complete first deliverable" milestone + a rule that a rough valid file beats a plan; the checker makes an empty required path a hard failure that triggers a repair round |
| generator shipped without its artifact | the contract marks `output/model.ifc` as *produced by* `output/solution.py`; the checker **runs the script** when the artifact is missing or broken and re-checks the output |
| application writes attempted as HTTP probes | the prompt states the MCP servers are the only route to the applications, with `tools/list` first; external deliverables are tracked as "filed, not on disk" instead of being demanded from the filesystem |
| repair making things worse | every phase that checks out is snapshotted under `.ple/backup/<tag>/` and the best-scoring version is restored before the run ends (§6.3) |

## 4. Measurements taken while building the wrapper

* `python3 -m unittest discover -s tests -v` → **12 tests, OK** at this point (36 after the
  anytime/routing work, §6.4): contract parsing on the real
  instruction shapes (script + generated artifact, absolute paths, `save it as`, named file in
  the document store, `output/` folder), checker verdicts (missing, broken IFC, broken Python,
  placeholder text, docx package), snapshot/restore, budget milestones.
* Contract extraction over all **29 dev instructions**: **29/29** produce at least one required
  deliverable; the optional side files (`output/reconciliation.json`, templates, `docs/example.ifc`)
  stay optional; the document-store memo in `solar-witness-test-package` is marked external.
* `python -m kit validate ../my-harness` → `ok: dj-verify-loop, google-cloud/gemini-3.8-flash; egress …`.

## 6. The dev-set specs, read from the gated dataset (2026-12-01)

The 29 dev instructions and their `task.toml` files were downloaded from
`google/physical-engineerings-last-exam` (commit `9ca4de8`, gated access, `HF_TOKEN` from
`work/ple/local.env`; the download lives outside this repository and is gitignored — no task text,
input file or token is committed here). What they say, measured:

### 6.1 The graded surface is the `artifacts` list, not the prose

| Measurement | Result |
|---|---|
| Tasks | 29 (rubric 14, checks 12, checks-judge 3) |
| Export roots | `/filesystem` + `/app/output` + `/app/tools/.apps_data` + `/logs/agent` for the 14 rubric tasks; a specific `output/submission.zip` or `output/solution.py` for the checks tasks; `/app/files` for two rubric tasks |
| Tasks with a required deliverable **inside** an export root | **29/29** with the disk-mirror rule, **28/29** on the instruction alone |
| Tasks whose export is only a **script** | 3 (`data-hall-mep-routing`, `-offset`, `data-center-site-model`) |
| Tasks that demand an application write (document store, case tracking) | 4 |
| Tasks whose deliverable is a `.docx` | 12 |
| Deliverables that are a whole folder (`output/`) | 2 |

The two exceptions are the MEP routing pair: the portal exports `output/solution.py` only, so the
IFC the script writes is never shipped — the grader runs the script itself in a scratch directory
(`tests/evaluator/frontier_eval/evaluate_submission.py`, 300 s, unprivileged, `stub_sha256`
recognised so "wrote nothing" and "wrote something wrong" are told apart). That is why the
verifier **runs** the generator instead of only looking for the model next to it.

### 6.2 The four zeroes, in the dataset's own words

* `foundation-strategy` — 13.3 kB instruction, `output/submission.zip` with six files inside
  (geometry JSON, ground-improvement JSON, two xlsx on owner templates, a feasibility matrix,
  `design_basis.md` opening with a fenced JSON block). The instruction already asks the solver for
  a first complete version of the archive within roughly its first hundred steps — and the
  baseline still died at the deadline with the archive absent. **A prompt-level milestone does
  not survive a strong model's own plan; a phase cap does.**
* `solar-witness-test-package` — the only required deliverable is *filed in the Program Office's
  municipal commissioning folder in the document store* (`external`). The export roots are still
  `/filesystem`, `/app/output`, `/app/tools/.apps_data`, so a run that files into the application
  and leaves no disk copy gives the grader an empty folder. The determinination is `rubric` with
  `expected_file_type: Word Documents (.docx)`.
* `data-hall-mep-routing` / `-offset` — `difficulty 0.0` and `1.0` in the dataset's `meta.json`
  for two instructions that read almost the same. Within one family, difficulty is invisible from
  the text, which is why the router reads *shape* (script, formats, application writes) and not
  prose.

### 6.3 What changed in the harness because of that

| Finding | Change |
|---|---|
| A milestone in the prompt is not enforcement | the schedule is three phases with hard caps (20% / 55% / rest); the v1 sprint's only objective is a valid file at every required path |
| A run can still miss the first phase | the harness writes a **v1 skeleton** at any required path that is still empty: valid in its format, restating the instruction's own headings, stating that it holds no answer. The final message says it did |
| An application-only deliverable leaves the exported folder empty | when every required deliverable is external, the contract **mirrors** it on disk and requires the file there too |
| Repair rounds can lose a file that was already valid | every phase that checks out is snapshotted under `.ple/backup/<tag>/`; the run restores the **best-scoring** version, not the latest |
| The strong model is wasted on insurance work | the v1 sprint always runs the cheap tier; the difficulty router gives the strong tier only to the improvement and repair rounds of `standard`/`heavy` tasks |

### 6.4 Measurements taken after the change

* `python3 -m unittest discover -s tests -v` → **36 tests, OK** (4 skipped without `websockets`):
  contract parsing, checker verdicts, the v1 skeleton in every format, "a valid file is not
  overwritten", versioned snapshot/restore, "the best version beats the latest", budget phases
  (20% / 55%), the difficulty bands and the route table, and the prompts' contents.
* `tests/test_phases.py` runs `harness.solve` against a local directory with `Relay`,
  `configure` and `agent_round` faked: a **silent v1** still ends with a valid deliverable on
  every required path, a v3 that truncates the file still ends on the v2 copy, and each phase
  receives the tier the router picked.
* Skeleton validity, checked with the real libraries rather than our own parser: `.ifc` opens in
  **ifcopenshell 0.9.0**, 55 entities, **0 express-rule violations**; `.docx` opens in
  **python-docx** (10 paragraphs); `.xlsx` opens in **openpyxl** (1 sheet, 9 rows).
* `python -m kit validate ../my-harness` → `ok: dj-verify-loop, google-cloud/gemini-3.8-flash
  (Gemini 3.8 Flash); egress none`.
* Difficulty bands over the 29 instructions: **light 10 / standard 14 / heavy 5**; all four
  zero-reward tasks land `standard` or above (`data-hall-mep-routing` 7.3 and `-offset` 7.8 are
  `heavy`).

## 7. What is not measured yet

No dev-set run has been made with this harness: `eval/run.py` needs a Docker daemon (about 10 GB
of images, 16 GB RAM) and a model proxy key, neither of which exists on the authoring machine.
The committed `artifacts/` are still the sample's Opus 5.5 run and **must be regenerated**
before the final submit:

```bash
uv run python eval/run.py ../ple-dj-verify-loop --env-file local.env --tasks <4 targets first>
uv run python -m kit check ../ple-dj-verify-loop
```

Until then the table above describes the *baseline* the design targets, not an achieved result,
and the writeup must say so.
