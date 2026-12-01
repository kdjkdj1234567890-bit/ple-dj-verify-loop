# Copyright 2026 The dj-verify-loop authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
"""The phase sequence, end to end, without Docker and without a model.

`harness.solve` runs against a local directory: `taskbridge.Relay`, `configure`
and `agent_round` are replaced by fakes, everything else (the contract, the
in-container checker, the v1 skeleton, the versioned snapshots) is the real code.
This is the test that would have caught the four dev-set zeros: it asserts that a
run whose first round writes nothing still ends with a valid deliverable on every
required path, that the best version wins over the latest, and that each phase
gets the model tier the difficulty router picked.

    python3 -m unittest discover -s tests -v

Needs `websockets` (the competition's `requirements.txt`), so it skips when the
protocol module cannot be imported.
"""

from __future__ import annotations

import asyncio
import pathlib
import subprocess
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

try:
  import harness  # noqa: E402  (imports taskbridge, which needs websockets)
  import taskbridge  # noqa: E402,F401
  HAVE_HARNESS = True
except Exception:  # pragma: no cover - the plain-python case
  HAVE_HARNESS = False


def write_docx(path: pathlib.Path, body: str) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  para = "<w:p><w:r><w:t xml:space='preserve'>" + body + "</w:t></w:r></w:p>"
  with zipfile.ZipFile(path, "w") as z:
    z.writestr("[Content_Types].xml", "<Types/>")
    z.writestr("word/document.xml",
               "<?xml version='1.0'?><w:document>" + para * 40 + "</w:document>")


class FakeSession:
  def __init__(self, root: pathlib.Path, left: float | None, instruction: str):
    self.root, self.workdir = root, str(root)
    self._left = left
    self.instruction = instruction
    self.logs: list[str] = []
    self.final_message = ""
    self.mcp_servers: list[dict] = []
    self.deadline = None
    self.limits: dict = {}

  def time_left(self):
    return self._left

  async def exec(self, command: str, timeout_sec: int = 120):
    p = subprocess.run(["bash", "-c", command], cwd=self.root, capture_output=True,
                       timeout=timeout_sec, check=False)
    return {"exit_code": p.returncode,
            "output": (p.stdout + p.stderr).decode("utf-8", "replace"),
            "truncated": False, "timed_out": False}

  async def write_file(self, path: str, content: bytes, append: bool = False):
    target = pathlib.Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "ab" if append else "wb") as f:
      f.write(content)
    return {"ok": True, "size": len(content)}

  async def read_result(self, path: str):
    import base64
    target = pathlib.Path(path)
    if not target.is_file():
      return {"ok": False}
    return {"ok": True, "content_b64": base64.b64encode(target.read_bytes()).decode()}

  async def log(self, text: str):
    self.logs.append(text)

  async def usage(self, *a, **k):
    return None


class FakeRelay:
  def __init__(self, session):
    self.session = session

  async def __aenter__(self):
    return self

  async def __aexit__(self, *exc):
    return False

  def env(self):
    return {}

  def mcp_url(self, name):
    return "http://127.0.0.1:9/" + name


class RoundOut:
  """What `agent_round` returns: (run, stopped, seconds)."""

  class Run:
    def __init__(self, steps):
      self.steps, self.replies, self.model = steps, 1, ""

  def __init__(self, steps=10, seconds=60.0):
    self.value = (RoundOut.Run(steps), False, seconds)


@unittest.skipUnless(HAVE_HARNESS, "websockets/taskbridge not installed")
class PhaseSequenceTest(unittest.TestCase):

  INSTRUCTION = """# Review memo

## Deliverable
Write `output/report.docx` reporting the review with its basis.
Write `output/model.ifc` for the geometry.
"""

  def run_solve(self, behaviour, left=21000.0):
    root = pathlib.Path(tempfile.mkdtemp(prefix="djv-seq-"))
    session = FakeSession(root, left, self.INSTRUCTION)
    calls: list[str] = []
    models: list[tuple[str, str]] = []

    async def fake_round(label, prompt, seconds, *, agent_dir, work, env, name, model,
                         session):
      calls.append(label)
      models.append((label, model))
      behaviour(label, root, prompt)
      return RoundOut().value

    original = (harness.taskbridge.Relay, harness.configure, harness.agent_round,
                harness.asyncio.to_thread)
    harness.taskbridge.Relay = FakeRelay
    harness.configure = lambda *a, **k: "provider"
    harness.agent_round = fake_round
    try:
      message = asyncio.run(asyncio.wait_for(harness.solve(session), 180))
    finally:
      (harness.taskbridge.Relay, harness.configure, harness.agent_round,
       harness.to_thread) = original[0], original[1], original[2], original[3]
    return message, calls, models, root, session

  def test_silent_v1_still_leaves_a_valid_tree(self):
    """The dev-set zero: the first round writes nothing at all."""
    def behaviour(label, root, prompt):
      if label == "v2":
        write_docx(root / "output" / "report.docx", "real memo text " * 10)
    message, calls, _models, root, _s = self.run_solve(behaviour)
    self.assertEqual(calls[:2], ["v1", "v2"])
    self.assertTrue((root / "output" / "report.docx").is_file())
    self.assertTrue((root / "output" / "model.ifc").is_file())
    self.assertIn("harness skeleton", message)
    self.assertIn("versions on disk", message)

  def test_best_version_survives_a_worse_later_round(self):
    """v2 writes a real memo; v3 truncates it; the run still ends on v2."""
    def behaviour(label, root, prompt):
      docx = root / "output" / "report.docx"
      if label == "v1":
        write_docx(docx, "v1 memo " * 20)
      elif label == "v2":
        write_docx(docx, "v2 memo, complete " * 20)
      elif label == "v3":
        docx.write_text("")          # a repair round that destroys the file
    message, calls, _models, root, _s = self.run_solve(behaviour)
    self.assertIn("v3", calls)         # the repair round did run
    self.assertGreater((root / "output" / "report.docx").stat().st_size, 1000)
    self.assertIn("present", message)

  def test_phases_get_the_routed_tiers(self):
    def behaviour(label, root, prompt):
      if label == "v1":
        write_docx(root / "output" / "report.docx", "memo " * 50)
        with open(root / "output" / "model.ifc", "w") as f:
          f.write("ISO-10303-21;\nHEADER;\nFILE_SCHEMA(('IFC4'));\nENDSEC;\nDATA;\n"
                  + "".join(f"#{i}=IFCBUILDINGELEMENTPROXY('{i}',#1,'','',$,$,#2,$,$);\n"
                            for i in range(1, 80))
                  + "ENDSEC;\nEND-ISO-10303-21;\n")
    _message, calls, models, _root, _s = self.run_solve(behaviour)
    self.assertEqual(calls, ["v1", "v2", "v3"])
    route = harness.djverify.route(harness.djverify.difficulty(
        self.INSTRUCTION, harness.djverify.contract(self.INSTRUCTION, "/x")))
    expected = [harness.TIERS[route.v1], harness.TIERS[route.v2], harness.TIERS[route.v3]]
    self.assertEqual([m for _l, m in models], expected)
    # the v1 sprint is always the cheap tier: it buys insurance, not quality
    self.assertEqual(models[0][1], harness.TIERS["cheap"])

  def test_short_task_skips_the_sprint(self):
    def behaviour(label, root, prompt):
      write_docx(root / "output" / "report.docx", "memo " * 50)
      (root / "output" / "model.ifc").write_text(
          "ISO-10303-21;\nHEADER;\nFILE_SCHEMA(('IFC4'));\nENDSEC;\nDATA;\n" + "".join(
              f"#{i}=IFCBUILDINGELEMENTPROXY('{i}',#1,'','',$,$,#2,$,$);\n"
              for i in range(1, 80)) + "ENDSEC;\nEND-ISO-10303-21;\n")
    _m, calls, _models, _root, _s = self.run_solve(behaviour, left=900.0)
    self.assertEqual(calls, ["round1"])   # no sprint, no improvement round


if __name__ == "__main__":
  unittest.main()
