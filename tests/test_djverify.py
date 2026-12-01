# Copyright 2026 The dj-verify-loop authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
"""Offline tests for djverify: no Docker, no task container, no model.

A local directory stands in for the task container and a small fake `Session`
implements the four protocol calls the verifier uses (`exec`, `write_file`,
`read_result`, `log`). Run with:

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import asyncio
import base64
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import djverify  # noqa: E402


class FakeSession:
  """A `taskbridge.Session` stand-in that runs commands on this machine."""

  def __init__(self, root: pathlib.Path):
    self.root = root
    self.workdir = str(root)
    self.logs: list[str] = []
    self.deadline = None
    self.limits = {"agent_timeout_sec": 21600}
    self.mcp_servers: list[dict] = []
    self.final_message = ""

  def time_left(self):
    return None

  async def exec(self, command: str, timeout_sec: int = 120):
    p = subprocess.run(
        ["bash", "-c", command], cwd=self.root, capture_output=True,
        timeout=timeout_sec, check=False,
    )
    out = (p.stdout + p.stderr).decode("utf-8", "replace")
    return {"exit_code": p.returncode, "output": out, "truncated": False, "timed_out": False}

  async def write_file(self, path: str, content: bytes, append: bool = False):
    target = pathlib.Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "ab" if append else "wb") as f:
      f.write(content)
    return {"ok": True, "size": len(content)}

  async def read_result(self, path: str):
    target = pathlib.Path(path)
    if not target.is_file():
      return {"ok": False, "error": "missing"}
    data = target.read_bytes()
    return {"ok": True, "size": len(data),
            "content_b64": base64.b64encode(data).decode(), "truncated": False}

  async def log(self, text: str):
    self.logs.append(text)

  async def usage(self, *a, **k):
    return None


def make_docx(path: pathlib.Path, chars: int = 4000) -> None:
  body = "<w:p><w:r><w:t>" + ("municipal witness test " * (chars // 22)) + "</w:t></w:r></w:p>"
  with zipfile.ZipFile(path, "w") as z:
    z.writestr("[Content_Types].xml", "<Types/>")
    z.writestr("word/document.xml", f"<?xml version='1.0'?><w:document>{body}</w:document>")


BUILD_IFC = '''import sys, pathlib
out = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "model.ifc")
head = "ISO-10303-21;\\nHEADER;\\nFILE_SCHEMA(('IFC4'));\\nENDSEC;\\nDATA;\\n"
body = "".join(f"#{i}=IFCBUILDINGELEMENTPROXY('{i}',#1,'','',$,$,#2,$,$);\\n" for i in range(1, 400))
out.write_text(head + body + "ENDSEC;\\nEND-ISO-10303-21;\\n")
print("wrote", out)
'''

MEA_INSTRUCTION = """Route the overhead MEP of a data hall from its drawing set, clash-free.

## Deliverable
1. One self-contained Python script at `output/solution.py` that builds the model
   with ifcopenshell and writes the IFC4 file to `sys.argv[1]` (default `output/model.ifc`).
2. You may write `output/reconciliation.json` next to the IFC, listing the numeric
   notes you applied. Its absence is not a gate failure.
"""

CONTRACT_INSTRUCTION = """You are working in `/filesystem/task`. Read the task materials there first.
Write the final deliverable to `/filesystem/task/output/submission.zip`.

Create a complete submission early, then improve it in place.
Return your work as a single Word document named Municipal_Witness_Test_Package.docx,
filed in the Program Office's municipal commissioning folder in the document store.
"""

EXTERNAL_ONLY_INSTRUCTION = """Log a scheduling item in the case tracking for each array, record the batch
determination on the case, and close the case once they agree.
Return your work as a single Word document named Municipal_Witness_Test_Package.docx,
filed in the Program Office's municipal commissioning folder in the document store.
"""

MEMO_INSTRUCTION = """# Cattail Run foundation strategy

## Deliverable
Write `output/report.docx` and `output/schedule.xlsx`, plus `output/notes.md` and
`output/data.json`. Tell me the governing criterion and give the basis for it.
"""

#: One deliverable, one format, no script, no application: the light shape.
SINGLE_MEMO_INSTRUCTION = """# Review memo

## Deliverable
Write `output/memo.docx` summarising the review and its basis.
"""


def new_root(prefix: str = "djv-") -> pathlib.Path:
  return pathlib.Path(tempfile.mkdtemp(prefix=prefix))


class ContractTest(unittest.TestCase):

  def test_script_and_generated_artifacts(self):
    c = djverify.contract(MEA_INSTRUCTION, "/app")
    by_path = {d.path: d for d in c.deliverables}
    self.assertIn("output/solution.py", by_path)
    self.assertTrue(by_path["output/solution.py"].required)
    self.assertIn("output/model.ifc", by_path)
    self.assertTrue(by_path["output/model.ifc"].required)
    self.assertEqual(by_path["output/model.ifc"].generated_by, "output/solution.py")
    # "You may write ... Its absence is not a gate failure" is optional.
    self.assertFalse(by_path["output/reconciliation.json"].required)

  def test_absolute_and_named_and_external(self):
    c = djverify.contract(CONTRACT_INSTRUCTION, "/filesystem/task")
    by_path = {d.path: d for d in c.deliverables}
    self.assertTrue(by_path["/filesystem/task/output/submission.zip"].required)
    docx = by_path["Municipal_Witness_Test_Package.docx"]
    self.assertTrue(docx.required)
    self.assertTrue(docx.external)  # filed in the document store
    # ... but a zip deliverable exists on disk, so no disk mirror is needed.
    self.assertFalse(docx.mirror)
    # task.md is an input the agent reads, never a deliverable
    self.assertNotIn("task.md", by_path)

  def test_application_only_deliverable_is_mirrored_on_disk(self):
    """"Filed in the document store" alone leaves the exported folder empty."""
    c = djverify.contract(EXTERNAL_ONLY_INSTRUCTION, "/filesystem")
    docx = {d.path: d for d in c.deliverables}["Municipal_Witness_Test_Package.docx"]
    self.assertTrue(docx.external)
    self.assertTrue(docx.mirror)
    self.assertIn("on disk", " ".join(c.prompt_lines().split()))

  def test_skeleton_sections_come_from_the_instruction(self):
    c = djverify.contract(MEMO_INSTRUCTION, "/app")
    self.assertTrue(c.title.startswith("Cattail Run"))
    # no deliverable headings in this fixture, so the asks themselves are listed
    self.assertTrue(c.sections)
    self.assertIn("governing criterion", " ".join(c.sections))
    self.assertIn("report.docx", c.brief)


class VerifyTest(unittest.TestCase):

  def run_verify(self, build, instruction=MEA_INSTRUCTION, run_scripts=True):
    root = new_root()
    session = FakeSession(root)
    build(root)
    contract = djverify.contract(instruction, str(root))
    report = asyncio.run(asyncio.wait_for(
        djverify.verify(session, contract, run_scripts=run_scripts), 120))
    return report, root

  def test_missing_artifact_is_caught(self):
    def build(root):
      (root / "output").mkdir()
      (root / "output" / "solution.py").write_text(BUILD_IFC)
    # run_scripts=False is the pure "what is on disk now" view: this is exactly
    # the state the two routing tasks were graded in.
    report, _ = self.run_verify(build, run_scripts=False)
    self.assertFalse(report["ok"])
    states = {c["path"].rsplit("/", 1)[-1]: c for c in report["checked"]}
    self.assertTrue(states["solution.py"]["valid"])
    self.assertFalse(states["model.ifc"]["exists"])

  def test_generated_artifact_is_run_and_checked(self):
    def build(root):
      (root / "output").mkdir()
      (root / "output" / "solution.py").write_text(BUILD_IFC)
    report, _ = self.run_verify(build)
    # The verifier runs the script itself, so the missing artifact is produced
    # and then judged -- the exact failure of the two routing tasks.
    rt = report["runtime"][0]
    self.assertTrue(rt["ran"])
    self.assertEqual(rt["exit_code"], 0)
    required = [o for o in rt["outputs"] if o["required"]]
    self.assertTrue(required)
    self.assertTrue(all(o["valid"] for o in required), required)
    self.assertTrue(report["ok"], djverify.summarize(report))
    # the optional side file is reported, not demanded
    optional = [o for o in rt["outputs"] if not o["required"]]
    self.assertTrue(all(not o["exists"] for o in optional))

  def test_broken_artifact_is_regenerated(self):
    def build(root):
      (root / "output").mkdir()
      (root / "output" / "solution.py").write_text(BUILD_IFC)
      (root / "output" / "model.ifc").write_bytes(b"not an ifc file")
    report, _ = self.run_verify(build)
    states = {c["path"].rsplit("/", 1)[-1]: c for c in report["checked"]}
    self.assertTrue(states["solution.py"]["valid"])
    self.assertTrue(report["runtime"][0]["ran"])
    self.assertTrue(report["ok"], djverify.summarize(report))

  def test_placeholder_and_broken_zip(self):
    def build(root):
      (root / "output").mkdir()
      (root / "output" / "solution.py").write_text("def broken(:\n")
      (root / "output" / "model.ifc").write_bytes(b"not an ifc file")
    report, _ = self.run_verify(build)
    states = {c["path"].rsplit("/", 1)[-1]: c for c in report["checked"]}
    self.assertFalse(states["solution.py"]["valid"])  # syntax error
    self.assertFalse(report["ok"])

  def test_docx_checks(self):
    root = new_root()
    session = FakeSession(root)
    make_docx(root / "Report.docx")
    contract = djverify.Contract(
        workdir=str(root),
        deliverables=[djverify.Deliverable(path="Report.docx", ext="docx", required=True)],
    )
    report = asyncio.run(djverify.verify(session, contract))
    self.assertTrue(report["ok"], djverify.summarize(report))
    make_docx(root / "Report.docx", chars=10)
    report = asyncio.run(djverify.verify(session, contract))
    self.assertFalse(report["ok"])


class ScaffoldTest(unittest.TestCase):
  """The v1 gate: the first checkpoint never ends with an empty graded path."""

  def scaffold_then_check(self, instruction, build=None):
    root = new_root()
    session = FakeSession(root)
    if build:
      build(root)
    contract = djverify.contract(instruction, str(root))
    before = asyncio.run(djverify.verify(session, contract, run_scripts=False))
    wrote = asyncio.run(djverify.scaffold(session, contract))
    after = asyncio.run(djverify.verify(session, contract))
    return before, wrote, after, contract, root

  def test_every_required_path_ends_valid(self):
    before, wrote, after, contract, _root = self.scaffold_then_check(MEMO_INSTRUCTION)
    self.assertFalse(before["ok"])
    self.assertTrue(wrote["written"])
    states = {c["path"].rsplit("/", 1)[-1]: c for c in after["checked"]}
    for name in ("report.docx", "schedule.xlsx", "notes.md", "data.json"):
      self.assertTrue(states[name]["valid"], (name, states[name]))
    self.assertTrue(after["ok"], djverify.summarize(after))

  def test_script_and_artifact_skeleton_runs(self):
    """A script deliverable is not enough: the skeleton script must run."""
    before, wrote, after, contract, root = self.scaffold_then_check(MEA_INSTRUCTION)
    self.assertFalse(before["ok"])
    self.assertTrue((root / "output" / "solution.py").is_file())
    self.assertTrue((root / "output" / "model.ifc").is_file())
    ifc = after["checked"][[c["path"].endswith(".ifc") for c in after["checked"]].index(True)]
    self.assertTrue(ifc["valid"], ifc)
    self.assertGreaterEqual(ifc["info"].get("entities", 0), 50)
    self.assertEqual(after["runtime"][0]["exit_code"], 0)
    self.assertTrue(after["ok"], djverify.summarize(after))

  def test_valid_file_is_not_overwritten(self):
    def build(root):
      (root / "output").mkdir()
      (root / "output" / "notes.md").write_text("# real answer\n\n" + "n" * 400)
    before, wrote, after, _contract, root = self.scaffold_then_check(
        MEMO_INSTRUCTION, build)
    self.assertIn(str(root / "output" / "notes.md"), wrote["already_valid"])
    self.assertTrue((root / "output" / "notes.md").read_text().startswith("# real answer"))

  def test_skeleton_says_it_holds_no_answer(self):
    _b, _w, _a, _c, root = self.scaffold_then_check(MEMO_INSTRUCTION)
    text = (root / "output" / "notes.md").read_text()
    self.assertIn("SKELETON", text)
    self.assertIn("no answer", text)
    self.assertNotIn("PLACEHOLDER", text.upper())

  def test_folder_deliverable_gets_one_file(self):
    instr = """# Memo

## Where to put your answer
Save the files that make up your answer under `output/` in this workspace.
"""
    _b, wrote, after, _c, root = self.scaffold_then_check(instr)
    self.assertTrue((root / "output" / "answer.md").is_file())
    self.assertTrue(after["ok"], djverify.summarize(after))

  def test_mirrored_application_deliverable_gets_a_disk_file(self):
    _b, wrote, after, _c, root = self.scaffold_then_check(EXTERNAL_ONLY_INSTRUCTION)
    docx = root / "Municipal_Witness_Test_Package.docx"
    self.assertTrue(docx.is_file())
    self.assertTrue(after["ok"], djverify.summarize(after))


class VersionTest(unittest.TestCase):
  """Versions: a later round may not cost the run a file it already had."""

  def test_snapshot_and_restore_round_trip(self):
    root = new_root()
    session = FakeSession(root)
    (root / "output").mkdir()
    (root / "output" / "solution.py").write_text(BUILD_IFC)
    contract = djverify.contract(MEA_INSTRUCTION, str(root))
    good = asyncio.run(djverify.verify(session, contract))
    snap = asyncio.run(djverify.snapshot(session, contract, "v1"))
    self.assertIn(str(root / "output" / "solution.py"), snap["kept"])
    # a bad round truncates the script
    (root / "output" / "solution.py").write_text("def broken(:\n")
    bad = asyncio.run(djverify.verify(session, contract))
    self.assertFalse(bad["ok"])
    fixed = asyncio.run(djverify.restore(session, contract, "v1"))
    self.assertIn(str(root / "output" / "solution.py"), fixed["restored"])
    again = asyncio.run(djverify.verify(session, contract))
    self.assertTrue(again["ok"], djverify.summarize(again))

  def test_best_version_is_ranked_not_just_latest(self):
    good = {"checked": [{"path": "/a", "required": True, "valid": True},
                        {"path": "/b", "required": True, "valid": True}], "ok": True}
    half = {"checked": [{"path": "/a", "required": True, "valid": True},
                        {"path": "/b", "required": True, "valid": False}], "ok": False}
    self.assertFalse(djverify.better(half, good))
    self.assertTrue(djverify.better(good, half))
    self.assertTrue(djverify.better(good, None))
    self.assertFalse(djverify.better({"error": "x", "checked": []}, good))
    self.assertEqual(djverify.score(good), (2, 2, 2))


class BudgetTest(unittest.TestCase):

  def test_v1_sprint_is_the_first_fifth(self):
    b = djverify.Budget(21600, 0.0)
    self.assertAlmostEqual(b.v1_seconds(), b.usable * 0.20, places=6)
    # v2's cap is the time left until 55% of the usable budget is spent
    self.assertAlmostEqual(b.v2_seconds(), b.usable * 0.55, places=6)
    # after the v1 sprint has spent its fifth, v2's cap shrinks by the time spent
    left = b.total - b.usable * 0.20
    self.assertAlmostEqual(b.v2_seconds(left),
                           b.usable * 0.55 - (b.usable - left), places=6)

  def test_plan_has_milestones(self):
    b = djverify.Budget(21600, 0.0)
    plan = b.plan()
    self.assertIn("T+360 min", plan)
    self.assertIn("by T+52 min", plan)     # 15% of the 21000 s usable
    self.assertIn("T+70 min", plan)        # the v1 sprint's cap, 20%
    self.assertIn("around T+192 min", plan)  # 55%
    self.assertIn("skeleton", plan)

  def test_short_task_single_round(self):
    b = djverify.Budget(600, 0.0)
    self.assertIsNone(b.v1_seconds())
    self.assertIsNone(b.round1_seconds())
    self.assertFalse(b.want_repair({"ok": False}, 1.0))

  def test_repair_wanted_on_failure(self):
    b = djverify.Budget(21600, 0.0)
    self.assertTrue(b.want_repair({"ok": False}, 1.0))
    self.assertFalse(b.want_repair({"ok": True}, 0.95))
    self.assertTrue(b.want_repair({"ok": True}, 0.4))


class DifficultyTest(unittest.TestCase):
  """Difficulty decides the model tier, so it must separate shape from prose."""

  def test_script_task_is_heavy(self):
    c = djverify.contract(MEA_INSTRUCTION, "/app")
    d = djverify.difficulty(MEA_INSTRUCTION, c)
    self.assertGreaterEqual(d.signals.get("script", 0), 2.0)
    self.assertIn(d.band, ("standard", "heavy"))

  def test_short_memo_is_light(self):
    c = djverify.contract(SINGLE_MEMO_INSTRUCTION, "/app")
    d = djverify.difficulty(SINGLE_MEMO_INSTRUCTION, c)
    self.assertEqual(d.band, "light")
    self.assertLess(d.score, 2.0)

  def test_application_and_drawings_push_the_band_up(self):
    c = djverify.contract(EXTERNAL_ONLY_INSTRUCTION, "/filesystem")
    d = djverify.difficulty(EXTERNAL_ONLY_INSTRUCTION, c)
    self.assertGreaterEqual(d.signals.get("mcp", 0), 1.5)

  def test_route_bands(self):
    light = djverify.Difficulty(1.0, "light")
    heavy = djverify.Difficulty(6.0, "heavy")
    self.assertEqual((djverify.route(light).v1, djverify.route(light).v2,
                      djverify.route(light).v3), ("cheap", "cheap", "strong"))
    r = djverify.route(heavy)
    self.assertEqual((r.v1, r.v2, r.v3), ("cheap", "strong", "strong"))
    self.assertEqual(djverify.route(heavy, "cheap").v3, "cheap")
    self.assertEqual(djverify.route(light, "strong").v1, "strong")

  def test_route_is_jsonable_for_the_log(self):
    r = djverify.route(djverify.Difficulty(3.0, "standard"))
    self.assertEqual(json.loads(json.dumps(r.as_dict()))["band"], "standard")


#: The gated dev set, when this checkout has it next to the harness. The tests that
#: read it are skipped otherwise; nothing from it is ever committed.
DEV_SET = pathlib.Path(__file__).resolve().parents[2] / "dataset" / "tasks"
ZERO_TASKS = ("foundation-strategy", "solar-witness-test-package",
              "data-hall-mep-routing", "data-hall-mep-routing-offset")


@unittest.skipUnless(DEV_SET.is_dir(), "the PLE dev set is not downloaded here")
class DevSetCalibrationTest(unittest.TestCase):
  """The router's bands against the 29 real instructions (measured, not assumed)."""

  def instruction(self, tid: str) -> str:
    d = DEV_SET / tid
    for name in ("instruction.md", "task.md"):
      if (d / name).is_file():
        return (d / name).read_text()
    self.skipTest(f"no instruction for {tid}")

  def test_the_four_zero_tasks_reach_the_strong_tier(self):
    for tid in ZERO_TASKS:
      text = self.instruction(tid)
      c = djverify.contract(text, "/app")
      d = djverify.difficulty(text, c)
      self.assertIn(d.band, ("standard", "heavy"), (tid, d.reason))
      self.assertEqual(djverify.route(d).v2, "strong", tid)

  def test_bands_are_not_all_heavy(self):
    bands = {}
    for p in sorted(DEV_SET.iterdir()):
      if not (p / "instruction.md").is_file() and not (p / "task.md").is_file():
        continue
      text = self.instruction(p.name)
      c = djverify.contract(text, "/app")
      band = djverify.difficulty(text, c).band
      bands[band] = bands.get(band, 0) + 1
    self.assertGreaterEqual(sum(bands.values()), 25)
    self.assertGreaterEqual(bands.get("light", 0), 5, bands)
    self.assertLessEqual(bands.get("heavy", 0), 12, bands)


class PromptTest(unittest.TestCase):

  def test_v1_prompt_states_the_only_objective(self):
    c = djverify.contract(MEA_INSTRUCTION, "/app")
    b = djverify.Budget(21600, 0.0)
    p = djverify.v1_prompt(MEA_INSTRUCTION, c, b, 3000, 60)
    self.assertIn("v1 sprint", p)
    self.assertIn("ONE objective", p)
    self.assertIn("DELIVERABLE CONTRACT", p)
    self.assertIn("HONESTY RULE", p)
    self.assertIn("50 min", p)
    self.assertIn(MEA_INSTRUCTION.strip()[:40], p)

  def test_v2_prompt_carries_the_verdict(self):
    c = djverify.contract(MEA_INSTRUCTION, "/app")
    b = djverify.Budget(21600, 0.0)
    report = {"ok": False, "checked": [{"path": "/app/output/model.ifc", "required": True,
                                        "exists": False, "problems": ["missing"]}],
              "runtime": []}
    p = djverify.round1_prompt(MEA_INSTRUCTION, c, b, report, "notes so far")
    self.assertIn("VERIFIER RESULT for v1", p)
    self.assertIn("MISSING", p)
    self.assertIn("notes so far", p)
    self.assertIn("TIME BUDGET", p)

  def test_repair_prompt_is_self_contained(self):
    c = djverify.contract(MEA_INSTRUCTION, "/app")
    b = djverify.Budget(21600, 0.0)
    p = djverify.repair_prompt(MEA_INSTRUCTION, c, b, {"ok": False, "checked": [],
                                                      "runtime": []}, "notes")
    self.assertIn("ORIGINAL TASK INSTRUCTION", p)
    self.assertIn("VERIFIER RESULT", p)

  def test_final_summary_reports_versions_and_skeletons(self):
    c = djverify.contract(MEA_INSTRUCTION, "/app")
    report = {"ok": True, "checked": [{"path": "/app/output/solution.py", "required": True,
                                       "exists": True, "valid": True, "bytes": 900}],
              "runtime": []}
    out = djverify.final_summary("done", c, report, [
        {"label": "v1", "model": "flash", "seconds": 600, "steps": 40, "ok": False,
         "scaffold": True},
        {"label": "v2", "model": "pro", "seconds": 3000, "steps": 120, "ok": True},
    ])
    self.assertIn("versions on disk", out)
    self.assertIn("harness skeleton", out)
    self.assertIn("pro", out)
    self.assertIn("present, 900 bytes", out)


if __name__ == "__main__":
  unittest.main()
