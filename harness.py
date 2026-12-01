# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""dj-verify-loop: Pi with a deliverable contract and a verifier in the loop.

`@earendil-works/pi-coding-agent` runs headless against the task container, as in
the official sample. This entry adds a deterministic wrapper around it, because
the failures that cost the sample its dev-set points were not model failures but
run-shape failures:

* `foundation-strategy` and `solar-witness-test-package` spent the whole six-hour
  budget exploring and ended with **no file at the graded path** (0.0).
* `data-hall-mep-routing` and `data-hall-mep-routing-offset` wrote the generator
  script but never left the artifact it must produce (`output/model.ifc`), so the
  grader had nothing to read (0.0).

So each task now runs as up to two agent rounds with a machine check between
them (`djverify`):

1. **Contract first.** The instruction is parsed for the paths the grader reads;
   the directories are created and the contract, the budget milestones and the
   "never end with an empty required path" rule are put in the prompt.
2. **Round 1** gets most of the budget. Before it ends it must have a complete
   first deliverable on disk.
3. **Verify.** A stdlib checker is written into the task container and run: file
   exists, opens in its format (zip/docx/xlsx, IFC STEP, JSON, CSV, Python), is
   not placeholder text, and -- for a script deliverable -- the script is run and
   the artifact it must produce is checked.
4. **Round 2 (repair)** runs only when the check failed or round 1 stopped well
   before its budget. It gets the verifier output, the agent's own progress log
   and the remaining time, and it is self-contained (fresh context).
5. Deliverables are snapshotted before round 2 and restored if that round makes
   a previously valid file invalid.
6. The final message carries the harness-verified status of every deliverable.

Everything here is deterministic and content-agnostic: the verifier checks the
shape and integrity of what the agent produced, never the engineering answer.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import time
from typing import Any

import djverify
import taskbridge

HERE = pathlib.Path(__file__).resolve().parent
# npm ci, from package-lock.json
PI = shutil.which("pi") or str(HERE / "node_modules" / ".bin" / "pi")
# pi's --thinking level: off, minimal, low, medium, high, xhigh or max
THINKING = os.environ.get("DJV_THINKING", "max")
# stop pi this long before the deadline (less on short tasks) so its answer
# arrives
STOP_BEFORE_SEC = 90
# the per-round margin run_process keeps inside a round
ROUND_MARGIN_SEC = 15
CATALOG_TIMEOUT_SEC = 30
# Request features the Google Cloud route for Claude refuses. pi leaves them
# out, and the Anthropic API works without them too.
COMPAT = {
    "supportsStrictTools": False,
    "supportsMidConvoEffort": False,
    "supportsMidConvoSystemMessages": False,
    "supportsMidConvoToolChanges": False,
}
# A model pi's catalog does not know gets these limits; tune them for yours.
UNKNOWN_MODEL = {"input": ["text"], "contextWindow": 128000, "maxTokens": 16384}
NOTE = (
    "You are working on an engineering task. Your tools act on the task's Linux"
    " container, whose working directory is {workdir}; it has no internet"
    " access. Read the whole instruction and the files it points to, put every"
    " deliverable exactly where and in the format the instruction asks, and"
    " check what you wrote. The files at the graded paths, not your description"
    " of them, are what is scored: never end a run with a required path empty."
    " Keep .ple/PROGRESS.md current -- it is the only state a later round sees."
    " When you are done, reply with a short summary of what you delivered and"
    " where."
)
# Set DJV_ROUNDS=1 to run the single-round baseline (for ablations).
ROUNDS = int(os.environ.get("DJV_ROUNDS", "2") or 2)


def provider() -> tuple[str, dict[str, Any]]:
  """Returns the Pi provider name and its `models.json` entry.

  Returns:
    A tuple of `(provider_name, provider_config)`.
  """
  if os.environ.get("ANTHROPIC_BASE_URL"):
    return "anthropic", {
        "baseUrl": os.environ["ANTHROPIC_BASE_URL"],
        "api": "anthropic-messages",
        "apiKey": "$ANTHROPIC_API_KEY",
        "compat": COMPAT,
    }
  if os.environ.get("GOOGLE_GEMINI_BASE_URL"):
    return "google", {
        "baseUrl": os.environ["GOOGLE_GEMINI_BASE_URL"] + "/v1beta",
        "api": "google-generative-ai",
        "apiKey": "$GEMINI_API_KEY",
    }
  return "model", {
      "baseUrl": os.environ["MODEL_BASE_URL"],
      "api": "openai-completions",
      "apiKey": "$MODEL_API_KEY",
  }


def in_catalog(name: str, model: str, env: dict[str, str]) -> bool:
  """Checks whether Pi's built-in model catalog recognizes `model`.

  If the probe hangs beyond `CATALOG_TIMEOUT_SEC` or fails, returns `False` so
  the model is configured explicitly with `UNKNOWN_MODEL` limits.

  Args:
    name: Provider name (`anthropic`, `google`, or `model`).
    model: Model identifier string.
    env: Subprocess environment variables for the Pi CLI probe.

  Returns:
    `True` if `(name, model)` appears in `pi --list-models`, else `False`.
  """
  try:
    out = subprocess.run(
        [PI, "--offline", "--list-models", model],
        env=env,
        capture_output=True,
        text=True,
        timeout=CATALOG_TIMEOUT_SEC,
        check=False,
    ).stdout
  except (subprocess.TimeoutExpired, OSError):
    return False
  return any(line.split()[:2] == [name, model] for line in out.splitlines())


def configure(
    agent_dir: pathlib.Path,
    relay: taskbridge.Relay,
    session: taskbridge.Session,
    env: dict[str, str],
) -> tuple[str, str]:
  """Writes Pi's model, settings, and MCP configuration files for a task.

  Args:
    agent_dir: Directory where Pi reads its configuration files.
    relay: Local HTTP relay for the task container and its MCP servers.
    session: Active task session.
    env: Environment dictionary passed to Pi subprocesses.

  Returns:
    A tuple of `(provider_name, model_name)`.
  """
  model = os.environ["MODEL_NAME"]
  name, config = provider()
  models = agent_dir / "models.json"
  # `pi --list-models` reads the provider here
  models.write_text(json.dumps({"providers": {name: config}}))
  if not in_catalog(name, model, env):
    config["models"] = [{"id": model, "name": model, **UNKNOWN_MODEL}]
    models.write_text(json.dumps({"providers": {name: config}}))
  settings = {
      "defaultProjectTrust": "never",
      "quietStartup": True,
      "cacheWarming": "off",
      "retry": {"maxRetries": 6, "maxAgentDelayMs": 60000},
  }
  (agent_dir / "settings.json").write_text(json.dumps(settings))
  servers = {
      s["name"]: {"url": relay.mcp_url(s["name"]), "timeout": 300}
      for s in session.mcp_servers
  }
  (agent_dir / "mcp.json").write_text(json.dumps({"mcpServers": servers}))
  return name, model


class Run:
  """Tracks JSON stream events from a single Pi subprocess run."""

  def __init__(self, session: taskbridge.Session, model: str):
    self.session, self.model, self.replies = session, model, 0

  async def on_event(self, event: dict[str, Any]) -> None:
    """Processes a parsed JSON event from Pi, updating final message and usage.

    Args:
      event: Decoded JSON event dictionary from Pi's stdout stream.
    """
    kind, message = event.get("type"), event.get("message") or {}
    if kind == "message_end" and message.get("role") == "assistant":
      self.replies += 1
      text = "\n".join(
          b.get("text", "")
          for b in message.get("content") or []
          if b.get("type") == "text"
      )
      if text.strip():
        self.session.final_message = text.strip()
      if message.get("stopReason") == "error":
        await self.session.log(
            f"pi: model error: {message.get('errorMessage')}"
        )
      # input_tokens counts cached prompt tokens too
      u = message.get("usage") or {}
      await self.session.usage(
          self.model,
          input_tokens=u.get("input", 0)
          + u.get("cacheRead", 0)
          + u.get("cacheWrite", 0),
          output_tokens=u.get("output", 0),
          cache_read_tokens=u.get("cacheRead", 0),
      )
    elif kind == "tool_execution_start":
      await self.session.log(
          f"pi: {event.get('toolName')} {json.dumps(event.get('args'))[:300]}"
      )
    elif kind in ("auto_retry_start", "compaction_start"):
      await self.session.log(f"pi: {kind} {json.dumps(event)[:300]}")

  async def on_line(self, line: bytes) -> None:
    """Parses a raw stdout line from Pi as JSON and forwards it to `on_event`.

    Args:
      line: Raw line bytes emitted by Pi.
    """
    try:
      event = json.loads(line)
    except ValueError:
      return
    if isinstance(event, dict):
      await self.on_event(event)


class RoundSession:
  """A `Session` proxy whose time budget is one round, for `run_process`.

  `taskbridge.run_process` stops a subprocess `stop_before_sec` before the
  session's deadline. Handing it this proxy makes that deadline the end of the
  round instead of the end of the task, so a round can be capped without
  touching the protocol code.
  """

  def __init__(self, session: taskbridge.Session, seconds: float):
    self.session, self._seconds, self._start = session, seconds, time.monotonic()

  def time_left(self) -> float:
    return max(self._seconds - (time.monotonic() - self._start), 0.0)

  async def log(self, text: str) -> None:
    await self.session.log(text)


async def agent_round(
    label: str,
    prompt: str,
    seconds: float | None,
    *,
    agent_dir: pathlib.Path,
    work: pathlib.Path,
    env: dict[str, str],
    name: str,
    model: str,
    session: taskbridge.Session,
) -> tuple[Run, bool, float]:
  """Runs one Pi round against the task container.

  Args:
    label: Round name used in the task log.
    prompt: The complete prompt for this round.
    seconds: Hard cap for this round, or `None` for the rest of the task.
    agent_dir: Pi's configuration directory.
    work: Working directory for this round's Pi process.
    env: Environment for the subprocess.
    name: Provider name.
    model: Model name.
    session: Active task session.

  Returns:
    A tuple of `(run, stopped_by_time, seconds_used)`.
  """
  argv = [
      PI,
      "--print",
      "--mode",
      "json",
      "--no-session",
      "-nc",
      "-ns",
      "-np",
      "-na",
      "-e",
      str(HERE / "task-tools.ts"),
      "--provider",
      name,
      "--model",
      model,
      "--thinking",
      THINKING,
      "--append-system-prompt",
      NOTE.format(workdir=session.workdir),
  ]
  run = Run(session, model)
  began = time.monotonic()
  if seconds is None:
    budget_session: Any = session
    margin = STOP_BEFORE_SEC
  else:
    # Keep a small margin inside the round so the last model answer can land.
    usable = max(seconds - ROUND_MARGIN_SEC, 15.0)
    budget_session = RoundSession(session, usable)
    margin = ROUND_MARGIN_SEC
  await session.log(
      f"dj: {label} starts"
      + (f" with a {int(seconds // 60)} min cap" if seconds else " (rest of task)")
  )
  done = await taskbridge.run_process(
      argv,
      budget_session,
      env=env,
      cwd=str(work),
      on_line=run.on_line,
      stdin=prompt.encode(),
      stop_before_sec=margin,
      log_prefix=f"pi[{label}]: ",
  )
  used = time.monotonic() - began
  await session.log(
      f"dj: {label} ended after {int(used)} s"
      f" (exit {done.code}{', stopped by the round cap' if done.stopped else ''}),"
      f" {run.replies} assistant replies"
  )
  return run, done.stopped, used


async def solve(session: taskbridge.Session) -> str:
  """Runs the contract, the agent round(s) and the verifier for one task.

  Args:
    session: Active task session.

  Returns:
    The final message, with the harness-verified deliverable status appended.
  """
  contract = djverify.contract(session.instruction, session.workdir)
  budget = djverify.Budget(session.time_left(), time.monotonic())
  await session.log("dj: " + contract.prompt_lines().replace("\n", " | ")[:1500])
  try:
    await djverify.prepare(session, contract)
  except Exception as e:  # never let the wrapper stop the task
    await session.log(f"dj: prepare failed: {e}")

  with tempfile.TemporaryDirectory(
      prefix="pi-",
      dir=os.environ.get("HOME") or None,
      ignore_cleanup_errors=True,
  ) as scratch:
    agent_dir = pathlib.Path(scratch) / "agent"
    agent_dir.mkdir()
    async with taskbridge.Relay(session) as relay:
      env = relay.env()
      env.update(
          PI_CODING_AGENT_DIR=str(agent_dir),
          PI_OFFLINE="1",
          PI_SKIP_VERSION_CHECK="1",
          PI_TELEMETRY="0",
          NODE_NO_WARNINGS="1",
          TASK_WORKDIR=session.workdir,
      )
      name, model = await asyncio.to_thread(
          configure, agent_dir, relay, session, env
      )

      def round_work(label: str) -> pathlib.Path:
        path = pathlib.Path(scratch) / f"work-{label}"
        path.mkdir()
        return path

      first_seconds = budget.round1_seconds(session.time_left())
      run1, stopped1, used1 = await agent_round(
          "round1",
          djverify.round1_prompt(session.instruction, contract, budget),
          first_seconds,
          agent_dir=agent_dir,
          work=round_work("r1"),
          env=env,
          name=name,
          model=model,
          session=session,
      )
      if not run1.replies and not session.final_message:
        await session.log("dj: round1 produced no assistant reply; continuing to verify")

      report = await djverify.verify(session, contract, label="after-round1")
      await session.log("dj: verify after-round1 | " + djverify.summarize(report).replace("\n", " | ")[:1500])

      final_report = report
      if ROUNDS > 1 and budget.want_repair(
          report, used_ratio=used1 / first_seconds if first_seconds else 1.0
      ):
        try:
          keep = await djverify.snapshot(session, contract)
          progress = await djverify.notes(session, contract)
          second_seconds = budget.round2_seconds(session.time_left())
          await agent_round(
              "round2",
              djverify.repair_prompt(session.instruction, contract, budget, report, progress),
              second_seconds,
              agent_dir=agent_dir,
              work=round_work("r2"),
              env=env,
              name=name,
              model=model,
              session=session,
          )
          after = await djverify.verify(session, contract, label="after-round2")
          restored = await djverify.restore(session, contract, keep, report, after)
          if restored:
            await session.log(
                "dj: restored deliverable(s) that round2 broke: " + ", ".join(restored))
            after = await djverify.verify(session, contract, label="after-restore")
          final_report = after
          await session.log(
              "dj: verify after-round2 | "
              + djverify.summarize(after).replace("\n", " | ")[:1500])
        except Exception as e:  # keep the round-1 result and its message
          await session.log(f"dj: repair round failed: {type(e).__name__}: {e}")

  return djverify.final_summary(session.final_message, contract, final_report)
