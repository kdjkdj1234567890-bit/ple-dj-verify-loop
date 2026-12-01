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
# Model tiers for the phase routing (a Pareto split: the cheap tier buys the v1
# insurance, the strong tier is spent where marginal quality is scored). Both fall
# back to MODEL_NAME, so the entry runs unchanged when no tiers are configured.
TIERS = {
    "cheap": os.environ.get("DJV_MODEL_CHEAP") or os.environ.get("MODEL_NAME", ""),
    "strong": os.environ.get("DJV_MODEL_STRONG") or os.environ.get("MODEL_NAME", ""),
}
# `auto` (default), or `cheap` / `strong` to force one tier for every phase.
ROUTE_OVERRIDE = os.environ.get("DJV_ROUTE", "")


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
    models: list[str],
) -> str:
  """Writes Pi's model, settings, and MCP configuration files for a task.

  Args:
    agent_dir: Directory where Pi reads its configuration files.
    relay: Local HTTP relay for the task container and its MCP servers.
    session: Active task session.
    env: Environment dictionary passed to Pi subprocesses.
    models: The model ids this run may use (the routing tiers).

  Returns:
    The provider name; each round picks its model with `--model`.
  """
  name, config = provider()
  known, unknown = [], []
  for model in dict.fromkeys(m for m in models if m):
    (known if in_catalog(name, model, env) else unknown).append(model)
  if unknown:
    config["models"] = [{"id": m, "name": m, **UNKNOWN_MODEL} for m in unknown]
  models_json = agent_dir / "models.json"
  models_json.write_text(json.dumps({"providers": {name: config}}))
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
  return name


class Run:
  """Tracks JSON stream events from a single Pi subprocess run."""

  def __init__(self, session: taskbridge.Session, model: str):
    self.session, self.model, self.replies = session, model, 0
    self.steps = 0  # tool calls: the step budget, alongside the time budget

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
      self.steps += 1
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
    model: Model name for this round (the routing tier).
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
      f"dj: {label} starts on {model}"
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
      f" {run.replies} assistant replies, {run.steps} tool calls"
  )
  return run, done.stopped, used


async def solve(session: taskbridge.Session) -> str:
  """Runs the anytime phases, the contract and the verifier for one task.

  Phases (each ends with the harness checking the files itself):

  * **v1 sprint** -- the first fifth of the budget, run on the cheap tier. Its only
    objective is a valid file at every required path, because the four dev tasks
    that scored 0 all ended with the graded path empty. If the sprint misses one,
    the harness writes a v1 skeleton there itself and says so.
  * **v2 improvement** -- up to 55% of the budget, on the tier the difficulty
    router picks. It starts from a valid tree and reads the verifier's verdict.
  * **v3 repair** -- the rest, on the strong tier, only when the check failed or v2
    stopped well short of its budget.

  Every phase that checks out is snapshotted under `.ple/backup/<tag>/`, and the
  best version seen is restored before the run ends, so a late regression cannot
  cost a task it had already earned.

  Args:
    session: Active task session.

  Returns:
    The final message, with the harness-verified deliverable status appended.
  """
  contract = djverify.contract(session.instruction, session.workdir)
  diff = djverify.difficulty(session.instruction, contract)
  plan = djverify.route(diff, ROUTE_OVERRIDE)
  budget = djverify.Budget(session.time_left(), time.monotonic())
  await session.log("dj: " + contract.prompt_lines().replace("\n", " | ")[:1500])
  await session.log(f"dj: difficulty {diff.reason}")
  await session.log(
      "dj: route " + json.dumps({k: TIERS.get(v, v) for k, v in plan.as_dict().items()})
  )
  try:
    await djverify.prepare(session, contract)
  except Exception as e:  # never let the wrapper stop the task
    await session.log(f"dj: prepare failed: {e}")

  # Versions on disk, in the order they were attempted: (tag, model, seconds,
  # steps, ok, whether the harness wrote the v1 skeleton).
  versions: list[dict[str, Any]] = []
  best: dict[str, Any] = {"tag": "", "report": None}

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
      name = await asyncio.to_thread(
          configure, agent_dir, relay, session, env, list(TIERS.values())
      )

      def round_work(label: str) -> pathlib.Path:
        path = pathlib.Path(scratch) / f"work-{label}"
        path.mkdir()
        return path

      def tier(phase: str) -> str:
        return TIERS.get(getattr(plan, phase)) or os.environ["MODEL_NAME"]

      async def checkpoint(tag: str, seconds: float | None = None,
                           steps: int | None = None, scaffolded: bool = False,
                           model: str = "") -> dict[str, Any]:
        """Verifies the tree, keeps the best version, and records the version."""
        report = await djverify.verify(session, contract, label=tag)
        await session.log(
            f"dj: verify {tag} | "
            + djverify.summarize(report).replace("\n", " | ")[:1500]
        )
        improved = djverify.better(report, best["report"])
        if improved:
          snap = await djverify.snapshot(session, contract, tag)
          best["tag"], best["report"] = tag, report
          await session.log(
              f"dj: {tag} is the best version so far ({len(snap.get('kept', []))} file(s))")
        versions.append({"label": tag, "model": model or tier_of(tag),
                         "seconds": seconds, "steps": steps,
                         "ok": bool(report.get("ok")), "scaffold": scaffolded,
                         "best": improved})
        return report

      def tier_of(tag: str) -> str:
        return {"v1": plan.v1, "v2": plan.v2, "v3": plan.v3}.get(tag, "v2")

      # ---- phase 1: the v1 sprint -------------------------------------------------
      # A task too short for three phases keeps the single-round shape (`phased`
      # false): splitting a fifteen-minute budget would cost more than it protects.
      phased = ROUNDS > 1 and budget.total is not None and budget.total > 1800
      v1_seconds = budget.v1_seconds(session.time_left()) if phased else None
      scaffolded = False
      if v1_seconds:
        run1, _stopped, used1 = await agent_round(
            "v1",
            djverify.v1_prompt(session.instruction, contract, budget, v1_seconds,
                               djverify.V1_STEPS),
            v1_seconds,
            agent_dir=agent_dir,
            work=round_work("v1"),
            env=env,
            name=name,
            model=tier("v1"),
            session=session,
        )
        if not run1.replies and not session.final_message:
          await session.log("dj: v1 produced no assistant reply")
        report = await checkpoint("v1", used1, run1.steps, model=tier("v1"))
        if not report.get("ok"):
          # The insurance: never let the first fifth end with an empty graded path.
          try:
            wrote = await djverify.scaffold(session, contract)
            if wrote.get("written"):
              scaffolded = True
              await session.log(
                  "dj: v1 skeleton written by the harness (no answer, replaceable): "
                  + ", ".join(str(w) for w in wrote["written"])[:600])
              report = await checkpoint("v1-skeleton", 0.0, 0, scaffolded=True,
                                        model=tier("v1"))
          except Exception as e:
            await session.log(f"dj: skeleton failed: {type(e).__name__}: {e}")
      else:
        # Untimed or short task: one round, still checked before it ends.
        first_seconds = budget.round1_seconds(session.time_left())
        run1, _stopped, used1 = await agent_round(
            "round1",
            djverify.round1_prompt(session.instruction, contract, budget),
            first_seconds,
            agent_dir=agent_dir,
            work=round_work("r1"),
            env=env,
            name=name,
            model=tier("v2"),
            session=session,
        )
        if not run1.replies and not session.final_message:
          await session.log("dj: round1 produced no assistant reply; continuing to verify")
        report = await checkpoint("v1", used1, run1.steps, model=tier("v2"))

      # ---- phase 2: improve v2 in place ------------------------------------------
      final_report = report
      if phased:
        v2_seconds = budget.v2_seconds(session.time_left())
        try:
          progress = await djverify.notes(session, contract)
          run2, _stopped2, used2 = await agent_round(
              "v2",
              djverify.round1_prompt(session.instruction, contract, budget,
                                     report, progress),
              v2_seconds,
              agent_dir=agent_dir,
              work=round_work("v2"),
              env=env,
              name=name,
              model=tier("v2"),
              session=session,
          )
          final_report = await checkpoint("v2", used2, run2.steps, model=tier("v2"))
        except Exception as e:  # keep the v1 result and its message
          await session.log(f"dj: v2 round failed: {type(e).__name__}: {e}")

        # ---- phase 3: repair, only when it earns its cost -------------------------
        used_ratio = 1.0
        if v2_seconds:
          used_ratio = min(used2 / v2_seconds, 1.0) if v2_seconds else 1.0
        if budget.want_repair(final_report, used_ratio=used_ratio):
          try:
            progress = await djverify.notes(session, contract)
            run3, _stopped3, used3 = await agent_round(
                "v3",
                djverify.repair_prompt(session.instruction, contract, budget,
                                       final_report, progress),
                budget.round2_seconds(session.time_left()),
                agent_dir=agent_dir,
                work=round_work("v3"),
                env=env,
                name=name,
                model=tier("v3"),
                session=session,
            )
            final_report = await checkpoint("v3", used3, run3.steps, model=tier("v3"))
          except Exception as e:
            await session.log(f"dj: repair round failed: {type(e).__name__}: {e}")

  # ---- land on the best version this run ever had ------------------------------
  try:
    if best["tag"] and best["tag"] not in ("", final_report.get("label")):
      restored = await djverify.restore(session, contract, best["tag"])
      if restored.get("restored"):
        await session.log(
            f"dj: restored the best version ({best['tag']}) for "
            + ", ".join(restored["restored"])[:400])
        final_report = await djverify.verify(session, contract, label=best["tag"])
        await session.log("dj: verify final (best) | "
                          + djverify.summarize(final_report).replace("\n", " | ")[:1500])
  except Exception as e:
    await session.log(f"dj: restoring the best version failed: {type(e).__name__}: {e}")

  return djverify.final_summary(session.final_message, contract, final_report, versions)
