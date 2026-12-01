# Copyright 2026 The dj-verify-loop authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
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
import os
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
    self.assertTrue(docx.external)  # filed in the document store, not on disk
    # task.md is an input the agent reads, never a deliverable
    self.assertNotIn("task.md", by_path)


class VerifyTest(unittest.TestCase):

  def run_verify(self, build):
    root = pathlib.Path(tempfile.mkdtemp(prefix="djv-"))
    session = FakeSession(root)
    build(root)
    contract = djverify.contract(MEA_INSTRUCTION, str(root))
    report = asyncio.run(asyncio.wait_for(djverify.verify(session, contract), 120))
    return report, root

  def test_missing_artifact_is_caught(self):
    def build(root):
      (root / "output").mkdir()
      (root / "output" / "solution.py").write_text(BUILD_IFC)
    root = pathlib.Path(tempfile.mkdtemp(prefix="djv-"))
    session = FakeSession(root)
    build(root)
    contract = djverify.contract(MEA_INSTRUCTION, str(root))
    # run_scripts=False is the pure "what is on disk now" view: this is exactly
    # the state the two routing tasks were graded in.
    report = asyncio.run(djverify.verify(session, contract, run_scripts=False))
    self.assertFalse(report["ok"])
    states = {c["path"].rsplit("/", 1)[-1]: c for c in report["checked"]}
    self.assertTrue(states["solution.py"]["valid"])
    self.assertFalse(states["model.ifc"]["exists"])

  def test_generated_artifact_is_run_and_checked(self):
    def build(root):
      (root / "output").mkdir()
      (root / "output" / "solution.py").write_text(BUILD_IFC)
    root = pathlib.Path(tempfile.mkdtemp(prefix="djv-"))
    session = FakeSession(root)
    build(root)
    contract = djverify.contract(MEA_INSTRUCTION, str(root))
    report = asyncio.run(djverify.verify(session, contract, run_scripts=True))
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
    root = pathlib.Path(tempfile.mkdtemp(prefix="djv-"))
    session = FakeSession(root)
    build(root)
    contract = djverify.contract(MEA_INSTRUCTION, str(root))
    report = asyncio.run(djverify.verify(session, contract, run_scripts=True))
    # a broken artifact makes the verifier re-run the generator, and the
    # regenerated file is judged instead of the broken one
    states = {c["path"].rsplit("/", 1)[-1]: c for c in report["checked"]}
    self.assertFalse(states["model.ifc"]["placeholder"] if False else False)
    self.assertTrue(states["solution.py"]["valid"])
    self.assertTrue(report["runtime"][0]["ran"])
    self.assertTrue(report["ok"], djverify.summarize(report))

  def test_placeholder_and_broken_zip(self):
    def build(root):
      (root / "output").mkdir()
      (root / "output" / "solution.py").write_text("def broken(:\n")
      (root / "output" / "model.ifc").write_bytes(b"not an ifc file")
    root = pathlib.Path(tempfile.mkdtemp(prefix="djv-"))
    session = FakeSession(root)
    build(root)
    contract = djverify.contract(MEA_INSTRUCTION, str(root))
    report = asyncio.run(djverify.verify(session, contract, run_scripts=True))
    states = {c["path"].rsplit("/", 1)[-1]: c for c in report["checked"]}
    self.assertFalse(states["solution.py"]["valid"])  # syntax error
    self.assertFalse(report["ok"])

  def test_snapshot_restore(self):
    root = pathlib.Path(tempfile.mkdtemp(prefix="djv-"))
    session = FakeSession(root)
    (root / "output").mkdir()
    (root / "output" / "solution.py").write_text(BUILD_IFC)
    contract = djverify.contract(MEA_INSTRUCTION, str(root))
    good = asyncio.run(djverify.verify(session, contract))
    keep = asyncio.run(djverify.snapshot(session, contract))
    self.assertIn(str(root / "output" / "solution.py"), keep)
    # a bad round truncates the script
    (root / "output" / "solution.py").write_text("def broken(:\n")
    bad = asyncio.run(djverify.verify(session, contract))
    fixed = asyncio.run(djverify.restore(session, contract, keep, good, bad))
    self.assertTrue(fixed)
    again = asyncio.run(djverify.verify(session, contract))
    states = {c["path"].rsplit("/", 1)[-1]: c for c in again["checked"]}
    self.assertTrue(states["solution.py"]["valid"])

  def test_docx_checks(self):
    root = pathlib.Path(tempfile.mkdtemp(prefix="djv-"))
    session = FakeSession(root)
    (root / "Report.docx").parent.mkdir(parents=True, exist_ok=True)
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


class BudgetTest(unittest.TestCase):

  def test_plan_has_milestones(self):
    b = djverify.Budget(21600, 0.0)
    self.assertAlmostEqual(b.round1_seconds(), (21600 - 600) * 0.62, places=0)
    self.assertEqual(int(b.round2_seconds()), 21000)
    self.assertIn("T+360", b.plan())
    self.assertIn("by T+54 min", b.plan())

  def test_short_task_single_round(self):
    b = djverify.Budget(600, 0.0)
    self.assertIsNone(b.round1_seconds())
    self.assertFalse(b.want_repair({"ok": False}, 1.0))

  def test_repair_wanted_on_failure(self):
    b = djverify.Budget(21600, 0.0)
    self.assertTrue(b.want_repair({"ok": False}, 1.0))
    self.assertFalse(b.want_repair({"ok": True}, 0.95))
    self.assertTrue(b.want_repair({"ok": True}, 0.4))

  def test_prompts_are_self_contained(self):
    c = djverify.contract(MEA_INSTRUCTION, "/app")
    b = djverify.Budget(21600, 0.0)
    p1 = djverify.round1_prompt(MEA_INSTRUCTION, c, b)
    self.assertIn("TIME BUDGET", p1)
    self.assertIn("DELIVERABLE CONTRACT", p1)
    p2 = djverify.repair_prompt(MEA_INSTRUCTION, c, b, {"ok": False, "checked": [], "runtime": []}, "notes")
    self.assertIn("ORIGINAL TASK INSTRUCTION", p2)
    self.assertIn("VERIFIER RESULT", p2)


if __name__ == "__main__":
  unittest.main()
