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
| repair making things worse | every valid deliverable is copied to `.ple/backup/` before round 2 and restored if round 2 breaks it |

## 4. Measurements taken while building the wrapper

* `python3 -m unittest discover -s tests -v` → **12 tests, OK**: contract parsing on the real
  instruction shapes (script + generated artifact, absolute paths, `save it as`, named file in
  the document store, `output/` folder), checker verdicts (missing, broken IFC, broken Python,
  placeholder text, docx package), snapshot/restore, budget milestones.
* Contract extraction over all **29 dev instructions**: **29/29** produce at least one required
  deliverable; the optional side files (`output/reconciliation.json`, templates, `docs/example.ifc`)
  stay optional; the document-store memo in `solar-witness-test-package` is marked external.
* `python -m kit validate ../my-harness` → `ok: dj-verify-loop, google-cloud/gemini-3.8-flash; egress …`.

## 5. What is not measured yet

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
