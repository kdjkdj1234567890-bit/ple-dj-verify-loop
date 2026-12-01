# Copyright 2026 The dj-verify-loop authors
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

"""Deliverable contract extraction and verifier-in-the-loop checks.

`dj-verify-loop` wraps a coding agent (Pi) in three deterministic stages that the
agent cannot skip:

1. **Contract.** The task instruction is read before the agent starts and every
   path the grader reads is extracted from it (`contract`). Those paths are put
   in front of the agent, and the directories are created so that a first
   complete file can be written early.
2. **Verify.** After each agent round the harness writes a checker into the task
   container, runs it over the contract, and gets a machine-readable verdict per
   deliverable (`verify`): existence, type integrity (a zip that opens, a docx
   with text, an IFC that parses as STEP, a JSON/CSV that parses), placeholder
   content, and -- for tasks whose deliverable is a script that must generate an
   artifact -- the script is run and its output is checked (`runtime`).
3. **Repair.** The verdict is fed back to the agent in a second round, and the
   deliverables that were valid before that round are snapshotted and restored
   if the round makes them worse (`snapshot` / `restore`).

Nothing here guesses an answer: it only stops the harness from ending a run with
an empty, truncated or non-parsing deliverable, which is how the baseline lost
`foundation-strategy`, `solar-witness-test-package`, `data-hall-mep-routing` and
`data-hall-mep-routing-offset` on the PLE dev set.
"""

from __future__ import annotations

import dataclasses
import json
import pathlib
import re
from typing import Any

# ---------------------------------------------------------------------------
# Contract extraction
# ---------------------------------------------------------------------------

_TOKEN = r"[A-Za-z0-9_.\-]+"
#: Extensions that can be a graded deliverable.
EXT = (
    "zip|docx|doc|xlsx|xlsm|csv|tsv|json|md|pdf|ifc|dxf|dwg|py|txt|yaml|yml"
    "|xml|svg|png|jpe?g|sh|tar|gz"
)
#: A path with at least one directory component, absolute.
ABS_RE = re.compile(rf"(?<![\w/.])(/(?:{_TOKEN}/)+{_TOKEN}\.(?:{EXT}))(?![\w])")
#: A deliverable-style relative path (`output/submission.zip`).
REL_RE = re.compile(
    rf"(?<![\w/.])((?:output|out|deliverables?|submission|reports?)"
    rf"(?:/{_TOKEN})*/{_TOKEN}\.(?:{EXT}))(?![\w])"
)
#: A file the instruction gives by name only (`named Report.docx`).
NAMED_RE = re.compile(rf"named\s+`?({_TOKEN}\.(?:{EXT}))`?", re.IGNORECASE)
#: "save it as Thelbridge_Verification_Memo.docx" -- a name after a save verb.
SAVE_AS_RE = re.compile(
    rf"\b(?:sav(?:e|ed)|stor(?:e|ed)|fil(?:e|ed)|writ(?:e|ten))"
    rf"\s+(?:it\s+|them\s+|the\s+\w+\s+)?as\s+`?({_TOKEN}(?:/{_TOKEN})*\.(?:{EXT}))`?",
    re.IGNORECASE,
)
#: A deliverable folder ("save what makes up your answer under `output/`").
FOLDER_RE = re.compile(r"`?((?:output|out|deliverables?)/)`?")
#: Any relative path with a folder in it (e.g. `Correspondence/Client/Memo.docx`).
REL_ANY_RE = re.compile(rf"(?<![\w/.])((?:{_TOKEN}/)+{_TOKEN}\.(?:{EXT}))(?![\w])")
#: A verb that makes a path the thing being handed in, not an input.
DELIVER_VERB = re.compile(
    r"\b(write|writes|writing|written|deliver|delivers|deliverable"
    r"|submit|submission|produce|produces|return your work|save|saves|saved"
    r"|file|filed|graded|grade|create|creates|build|builds)\b",
    re.IGNORECASE,
)
#: Wording that marks a name as something the agent only reads.
INPUT_WORD = re.compile(
    r"\b(input|inputs|provided|given|see|reference|template|example|templates"
    r"|screenshot|drawing set is|under|attached)\b",
    re.IGNORECASE,
)
#: A deliverable that lives in a task application (MCP document store, case
#: tracking), not on the task container's filesystem.
EXTERNAL = re.compile(
    r"\b(document store|case tracking|in the `?[A-Za-z][\w ]{2,40}`? folder"
    r"|OpenProject|wiki|record it on the case|log a scheduling item)\b",
    re.IGNORECASE,
)
#: Sentence boundary regex kept for reference by callers that only need a split.
SENTENCE_RE = re.compile(r"[^.!?\n]+[.!?]?")

#: Minimum plausible byte size by extension (an English memo of one line is not
#: a deliverable).
MIN_BYTES = {
    "zip": 200,
    "docx": 1000,
    "doc": 1000,
    "xlsx": 1000,
    "xlsm": 1000,
    "csv": 20,
    "tsv": 20,
    "json": 10,
    "md": 200,
    "txt": 200,
    "pdf": 500,
    "ifc": 1000,
    "dxf": 200,
    "py": 100,
    "yaml": 20,
    "yml": 20,
    "xml": 50,
    "svg": 100,
}
#: Paths inside an Office package (`word/document.xml`) are not deliverables.
ZIP_MEMBER = re.compile(r"^(?:word|xl|ppt|docProps|_rels)/|\[Content_Types\]\.xml$")
#: Files the tasks hand the agent that are never the deliverable.
INPUT_NAMES = {
    "task.md",
    "readme.md",
    "instructions.md",
    "requirements.txt",
    "license",
    "agents.md",
}


@dataclasses.dataclass
class Deliverable:
  """One file the instruction names, and how the harness treats it."""

  path: str  # absolute, or relative to the task workdir
  ext: str
  required: bool = False  # missing => the run is failing a stated requirement
  external: bool = False  # filed in an application (MCP), not on the filesystem
  generated_by: str = ""  # path of the script that must produce this file
  is_dir: bool = False  # a folder the grader reads in full (`output/`)
  why: str = ""  # the sentence fragment the decision came from

  def abs_path(self, workdir: str) -> str:
    p = self.path
    if not p.startswith("/"):
      p = workdir.rstrip("/") + "/" + p.lstrip("./")
    return p


@dataclasses.dataclass
class Contract:
  """The graded surface of one task."""

  workdir: str
  deliverables: list[Deliverable] = dataclasses.field(default_factory=list)
  checked_paths: list[str] = dataclasses.field(default_factory=list)

  @property
  def required(self) -> list[Deliverable]:
    return [d for d in self.deliverables if d.required]

  @property
  def on_disk(self) -> list[Deliverable]:
    return [d for d in self.deliverables if not d.external]

  @property
  def scripts(self) -> list[Deliverable]:
    return [d for d in self.deliverables if d.ext == "py" and not d.external]

  def prompt_lines(self) -> str:
    """Renders the contract as the block the agent sees."""
    if not self.deliverables:
      return ("DELIVERABLE CONTRACT: the instruction names no explicit path. Derive the"
              " paths the grader reads from the instruction, create each one, and keep"
              " the last version on disk valid.")
    out = ["DELIVERABLE CONTRACT (the grader reads exactly these; nothing else counts):"]
    for d in self.deliverables:
      tags = []
      tags.append("REQUIRED" if d.required else "mentioned")
      if d.external:
        tags.append("in the task application (MCP), not on disk")
      if d.generated_by:
        tags.append(f"produced by {d.generated_by}")
      out.append(f"  - {d.path}  [{', '.join(tags)}]")
      if d.is_dir:
        out.append("      a folder: every file under it is read, so leave at least one"
                   " complete file there")
      elif d.ext in MIN_BYTES:
        out.append(f"      minimum size {MIN_BYTES[d.ext]} B; must open as .{d.ext}")
    return "\n".join(out)


#: Sentence separator: whitespace after a period, question or exclamation mark,
#: or a blank line. A single newline inside a wrapped paragraph is not a
#: boundary -- "You may write\n`output/x.json`" is one sentence.
SEP_RE = re.compile(r"(?<=[.!?])\s+|\n\s*\n")


def _segments(text: str) -> list[tuple[int, int]]:
  """Returns the `(start, end)` span of every sentence in `text`."""
  spans, pos = [], 0
  for m in SEP_RE.finditer(text):
    spans.append((pos, m.start()))
    pos = m.end()
  spans.append((pos, len(text)))
  return [(a, b) for a, b in spans if b > a]


def _sentence_of(text: str, start: int, end: int) -> str:
  """Returns the sentence that holds `text[start:end]`."""
  spans = _segments(text)
  for a, b in spans:
    if a <= start and end <= b:
      return text[a:b]
  for a, b in spans:  # a path that straddles a boundary: take both
    if b >= start and a <= end:
      return text[a:b]
  return text[max(0, start - 160) : end + 160]


def _ext(path: str) -> str:
  name = path.rsplit("/", 1)[-1]
  return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def contract(instruction: str, workdir: str) -> Contract:
  """Extracts every path the grader reads from a task instruction.

  Args:
    instruction: The task text, verbatim.
    workdir: The task container's working directory.

  Returns:
    A `Contract` with one `Deliverable` per path, marked required when the
    sentence it appears in is about handing something in.
  """
  found: dict[str, Deliverable] = {}

  def add(raw: str, sentence: str) -> None:
    path = raw.strip().rstrip(".,;:)`'\"")
    name = path.rsplit("/", 1)[-1].lower()
    ext = _ext(path)
    if not ext or name in INPUT_NAMES:
      return
    if ZIP_MEMBER.match(path):  # a path inside a docx/xlsx, not a deliverable
      return
    deliv = DELIVER_VERB.search(sentence)
    inp = INPUT_WORD.search(sentence)
    # A path mentioned only as an input is advisory; a sentence that hands
    # something in makes it required.
    required = bool(deliv) and not (inp and not re.search(
        r"\b(write|deliver|submit|produce|return your work|graded|filed|save|saved"
        r"|store|stored)\b",
        sentence, re.IGNORECASE))
    # "an optional side file", "you may write", "its absence is not a gate
    # failure": present is reported, absent is not a failure.
    if re.search(r"\boptional\b|\bmay write\b|\babsence is not\b|\bnot a gate\b",
                 sentence, re.IGNORECASE):
      required = False
    external = bool(EXTERNAL.search(sentence))
    prev = found.get(path)
    if prev is None or (required and not prev.required):
      found[path] = Deliverable(
          path=path,
          ext=ext,
          required=required,
          external=external,
          why=re.sub(r"\s+", " ", sentence).strip()[:220],
      )

  for m in ABS_RE.finditer(instruction):
    # An absolute path under the workdir is fine; keep it as written so that the
    # grader's path and ours cannot drift.
    add(m.group(1), _sentence_of(instruction, m.start(), m.end()))
  for m in REL_RE.finditer(instruction):
    add(m.group(1), _sentence_of(instruction, m.start(), m.end()))
  for m in REL_ANY_RE.finditer(instruction):
    add(m.group(1), _sentence_of(instruction, m.start(), m.end()))
  for m in SAVE_AS_RE.finditer(instruction):
    add(m.group(1), _sentence_of(instruction, m.start(), m.end()))
  # A deliverable folder: "save the files that make up your answer under
  # `output/`" -- the grader reads the folder, so one complete file in it is
  # what a run must never end without.
  for m in FOLDER_RE.finditer(instruction):
    sentence = _sentence_of(instruction, m.start(), m.end())
    if not re.search(r"(save|saved|put|place|under|graded|read|answer|deliver)",
                     sentence, re.IGNORECASE):
      continue
    folder = m.group(1).rstrip("/")
    if any(d.is_dir and d.path == folder for d in found.values()):
      continue
    found["dir:" + folder] = Deliverable(
        path=folder,
        ext="",
        required=True,
        is_dir=True,
        why=re.sub(r"\s+", " ", sentence).strip()[:220],
    )
  for m in NAMED_RE.finditer(instruction):
    name = m.group(1)
    if any(d.path.endswith("/" + name) or d.path == name for d in found.values()):
      continue
    sentence = _sentence_of(instruction, m.start(), m.end())
    found[name] = Deliverable(
        path=name,
        ext=_ext(name),
        required=True,
        external=bool(EXTERNAL.search(sentence)),
        why=re.sub(r"\s+", " ", sentence).strip()[:220],
    )

  # A script deliverable that must produce another deliverable: the instruction
  # names output/model.ifc next to output/solution.py or says argv/default.
  scripts = [d for d in found.values() if d.ext == "py"]
  if scripts:
    script = sorted(scripts, key=lambda d: len(d.path))[0]
    for d in found.values():
      if d is script or d.external or d.generated_by:
        continue
      if d.path.rsplit("/", 1)[0] == script.path.rsplit("/", 1)[0]:
        d.generated_by = script.path
        # The instruction ties this artifact to the script's argv/default or to
        # the score in its own sentence; that is what makes it mandatory.
        if re.search(r"argv|default|graded|score|\bmust\b|\brequired\b", d.why,
                     re.IGNORECASE):
          d.required = True

  # A folder is redundant when a specific required file already lives in it.
  for key, d in list(found.items()):
    if not d.is_dir:
      continue
    inside = any(
        f.required and not f.is_dir and f.path.startswith(d.path.rstrip("/") + "/")
        for f in found.values()
    )
    if inside:
      del found[key]

  # The same deliverable is usually named twice -- absolute and relative to the
  # task directory. Keep one, preferring the absolute spelling.
  for key, d in list(found.items()):
    if d.is_dir or d.path.startswith("/"):
      continue
    for other in found.values():
      if (other is not d and other.path.startswith("/")
          and other.path.endswith("/" + d.path)
          and (other.required or not d.required)):
        del found[key]
        break

  ordered = sorted(
      found.values(),
      key=lambda d: (not d.required, d.external, d.path),
  )
  return Contract(
      workdir=workdir,
      deliverables=ordered,
      checked_paths=[d.path for d in ordered],
  )


# ---------------------------------------------------------------------------
# In-container checker
# ---------------------------------------------------------------------------

#: Runs inside the task container with python3: stdlib only, no network. Reads a
#: JSON spec on argv[1] and prints one JSON report. It never writes to a
#: deliverable path; the runtime check runs a produced script in a copy-free way
#: and only reports what appeared.
CHECKER = r'''
import json, os, sys, zipfile, io, csv, ast, subprocess, time

PLACEHOLDERS = ("TODO", "TBD", "PLACEHOLDER", "LOREM IPSUM", "YOUR ANSWER",
                "INSERT HERE", "<insert", "XXX-XXX", "EXAMPLE ONLY")

def text_like(data):
    return data.decode("utf-8", "replace")

def check_ooxml(path, data):
    problems = []
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        names = z.namelist()
    except Exception as e:
        return ["not a readable zip container: %s" % e], {}
    if "[Content_Types].xml" not in names:
        problems.append("no [Content_Types].xml (not an Office Open XML package)")
    body = ""
    for n in names:
        if n.endswith(".xml") and ("document" in n or "sheet" in n or "slide" in n):
            try:
                body += text_like(z.read(n))
            except Exception:
                pass
    if len(body) < 1500:
        problems.append("package text is only %d chars" % len(body))
    return problems, {"chars": len(body), "parts": len(names)}

def check_zip(path, data):
    problems = []
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        names = [n for n in z.namelist() if not n.endswith("/")]
    except Exception as e:
        return ["not a readable zip: %s" % e], {}
    if not names:
        problems.append("zip holds no files")
    return problems, {"files": len(names), "sample": names[:8]}

def check_ifc(data):
    problems = []
    head = data[:4096]
    if not head.lstrip().startswith(b"ISO-10303-21"):
        problems.append("missing STEP header ISO-10303-21")
    if b"FILE_SCHEMA" not in head:
        problems.append("missing FILE_SCHEMA")
    body = text_like(data)
    ents = body.count("=IFC")
    if ents < 50:
        problems.append("only %d IFC entities" % ents)
    return problems, {"entities": ents}

def check_py(data):
    try:
        ast.parse(text_like(data))
    except SyntaxError as e:
        return ["python syntax error: %s" % e], {}
    return [], {}

def check_one(d):
    path = d["path"]
    rec = {"path": path, "required": d.get("required", False),
           "external": d.get("external", False), "exists": False,
           "bytes": 0, "valid": False, "problems": [], "info": {}}
    if rec["external"]:
        rec["problems"].append("filed in an application; not on disk")
        return rec
    if d.get("dir"):
        # A folder deliverable: the grader reads every file under it.
        if not os.path.isdir(path):
            rec["problems"].append("folder missing")
            return rec
        rec["exists"] = True
        files = []
        for base, _dirs, names in os.walk(path):
            for n in names:
                fp = os.path.join(base, n)
                if os.path.isfile(fp):
                    files.append((fp, os.path.getsize(fp)))
        total = sum(s for _f, s in files)
        rec["bytes"] = total
        rec["info"] = {"files": len(files), "names": [os.path.basename(f) for f, _ in files[:10]]}
        if not files:
            rec["problems"].append("folder holds no file")
        elif total < max(d.get("min_bytes", 0), 200):
            rec["problems"].append("folder holds only %d bytes" % total)
        rec["valid"] = not rec["problems"]
        return rec
    if not os.path.exists(path):
        rec["problems"].append("missing")
        return rec
    if os.path.islink(path):
        rec["problems"].append("is a symlink; the grader receives regular files only")
        return rec
    if not os.path.isfile(path):
        rec["problems"].append("not a regular file")
        return rec
    rec["exists"] = True
    size = os.path.getsize(path)
    rec["bytes"] = size
    with open(path, "rb") as f:
        data = f.read(80 * 1024 * 1024)
    ext = d.get("ext", "")
    floor = d.get("min_bytes", 0)
    if size < floor:
        rec["problems"].append("only %d bytes (needs >= %d)" % (size, floor))
    probs, info = [], {}
    if ext in ("zip", "docx", "doc", "xlsx", "xlsm", "pptx"):
        probs, info = (check_zip if ext == "zip" else check_ooxml)(path, data)
    elif ext == "ifc":
        probs, info = check_ifc(data)
    elif ext == "py":
        probs, info = check_py(data)
    elif ext == "json":
        try:
            obj = json.loads(text_like(data))
            if obj in ({}, [], None, ""):
                probs.append("json is empty")
        except Exception as e:
            probs.append("json does not parse: %s" % e)
    elif ext in ("csv", "tsv"):
        try:
            rows = list(csv.reader(io.StringIO(text_like(data)),
                                   delimiter="\t" if ext == "tsv" else ","))
            cells = sum(len(r) for r in rows)
            info = {"rows": len(rows), "cells": cells}
            if len(rows) < 2 or cells < 4:
                probs.append("table is nearly empty (%d rows)" % len(rows))
        except Exception as e:
            probs.append("does not parse as a table: %s" % e)
    elif ext == "pdf":
        if not data[:5].startswith(b"%PDF"):
            probs.append("missing %PDF header")
    elif ext in ("png", "jpg", "jpeg"):
        magic = data[:4]
        if not (magic.startswith(b"\x89PNG") or magic.startswith(b"\xff\xd8")):
            probs.append("not a png/jpeg")
    else:
        body = text_like(data)
        if len(body.strip()) < 200:
            probs.append("text is only %d chars" % len(body.strip()))
    if ext in ("md", "txt", "csv", "json", "xml", "svg", "yaml", "yml"):
        up = text_like(data[:200000]).upper()
        for p in PLACEHOLDERS:
            if p in up:
                probs.append("placeholder text %r" % p)
                break
    rec["problems"].extend(probs)
    rec["info"] = info
    rec["valid"] = not rec["problems"]
    return rec

def run(spec):
    delivs = spec.get("deliverables", [])
    recs = [check_one(d) for d in delivs]
    by_path = {r["path"]: r for r in recs}
    by_spec = {d["path"]: d for d in delivs}
    runtime = []

    # A deliverable the instruction says a script must produce: run the script,
    # but only when that artifact is missing or broken -- never to overwrite one
    # that is already valid.
    for r in spec.get("runtime", []):
        args = [os.path.abspath(p) for p in r.get("args", [])]
        needs = []
        for p in args:
            rec = by_path.get(p) or by_path.get(os.path.abspath(p))
            if rec is None or not rec.get("valid"):
                needs.append(p)
        rrec = {"script": r["script"], "ran": False, "exit_code": None,
                "seconds": 0, "needed": [p for p in r.get("args", [])],
                "outputs": [], "output": ""}
        if needs:
            if not os.path.isfile(r["script"]):
                rrec["output"] = "script missing"
            else:
                cwd = os.path.dirname(os.path.abspath(r["script"])) or "."
                argv = [sys.executable or "python3", os.path.basename(r["script"])]
                argv += args
                t0 = time.time()
                try:
                    p = subprocess.run(argv, cwd=cwd, capture_output=True,
                                       timeout=r.get("timeout", 600))
                    rrec["ran"] = True
                    rrec["exit_code"] = p.returncode
                    rrec["output"] = (p.stderr or p.stdout or b"")[-2000:].decode("utf-8", "replace")
                except subprocess.TimeoutExpired:
                    rrec["output"] = "script timed out"
                except Exception as e:
                    rrec["output"] = "could not run: %s" % e
                rrec["seconds"] = round(time.time() - t0, 1)
                # Re-check what the script was supposed to produce.
                for p in args:
                    spec_d = by_spec.get(p) or by_spec.get(os.path.relpath(p, os.getcwd()), {})
                    fresh = check_one(spec_d or {"path": p, "ext": p.rsplit(".", 1)[-1]})
                    by_path[p] = fresh
                    for i, rec in enumerate(recs):
                        if rec["path"] == p:
                            recs[i] = fresh
        for p in args:
            rec = by_path.get(p)
            rrec["outputs"].append({"path": p,
                                    "exists": bool(rec and rec.get("exists")),
                                    "bytes": int(rec.get("bytes") or 0) if rec else 0,
                                    "valid": bool(rec and rec.get("valid")),
                                    "required": bool(rec and rec.get("required"))})
        runtime.append(rrec)

    ok = True
    for rec in recs:
        if rec["required"] and not rec["valid"]:
            ok = False
    for rrec in runtime:
        if rrec["ran"] and rrec["exit_code"] not in (0, None):
            ok = False
        for o in rrec["outputs"]:
            if o["required"] and not o["valid"]:
                ok = False
    return {"checked": recs, "runtime": runtime, "ok": ok}

if __name__ == "__main__":
    spec = json.load(open(sys.argv[1]))
    print(json.dumps(run(spec)))
'''


# ---------------------------------------------------------------------------
# Stages that talk to the task container
# ---------------------------------------------------------------------------

SPEC_PATH = ".ple/spec.json"
CHECKER_PATH = ".ple/check.py"
BACKUP_DIR = ".ple/backup"


def _spec(contract: Contract, run_scripts: bool) -> dict[str, Any]:
  delivs = []
  for d in contract.deliverables:
    delivs.append({
        "path": d.abs_path(contract.workdir),
        "ext": d.ext,
        "required": d.required,
        "external": d.external,
        "dir": d.is_dir,
        "min_bytes": MIN_BYTES.get(d.ext, 0),
    })
  runtime = []
  if run_scripts:
    for d in contract.deliverables:
      if not d.generated_by:
        continue
      script = next((s for s in contract.deliverables if s.path == d.generated_by), None)
      if script is None:
        continue
      entry = next((r for r in runtime if r["script"] == script.abs_path(contract.workdir)), None)
      if entry is None:
        entry = {"script": script.abs_path(contract.workdir), "args": [], "timeout": 600}
        runtime.append(entry)
      entry["args"].append(d.abs_path(contract.workdir))
  return {"deliverables": delivs, "runtime": runtime}


async def prepare(session: Any, contract: Contract) -> None:
  """Creates the deliverable directories and writes the contract file.

  Args:
    session: Active `taskbridge.Session`.
    contract: Parsed contract for this task.
  """
  dirs = set()
  for d in contract.on_disk:
    target = d.abs_path(contract.workdir)
    parent = target if d.is_dir else target.rsplit("/", 1)[0]
    if parent:
      dirs.add(parent)
  cmds = [f"mkdir -p {_q(contract.workdir + '/.ple')}"]
  for parent in sorted(dirs):
    cmds.append(f"mkdir -p {_q(parent)}")
  await session.exec(" && ".join(cmds), timeout_sec=60)
  body = ["# Contract read from the task instruction by the harness", ""]
  body.append(contract.prompt_lines())
  if contract.scripts:
    body.append("")
    body.append("Run every generated deliverable's script yourself and leave the output"
                " at the exact path above:")
    for d in contract.deliverables:
      if d.generated_by:
        body.append(f"  - {d.generated_by} -> {d.path}")
  await session.write_file(contract.workdir + "/.ple/CONTRACT.md",
                           ("\n".join(body) + "\n").encode())


async def verify(session: Any, contract: Contract, *, run_scripts: bool = True,
                 label: str = "") -> dict[str, Any]:
  """Runs the in-container checker and returns its verdict.

  Args:
    session: Active `taskbridge.Session`.
    contract: Parsed contract for this task.
    run_scripts: Also run a deliverable script that must generate other files.
    label: Name used in the task log.

  Returns:
    A report dictionary; `ok` is False when a required deliverable failed, and
    `error` is set when the check itself could not run.
  """
  spec = json.dumps(_spec(contract, run_scripts))
  await session.write_file(contract.workdir + "/" + CHECKER_PATH, CHECKER.encode())
  await session.write_file(contract.workdir + "/" + SPEC_PATH, spec.encode())
  py = "python3"
  probe = await session.exec(f"command -v {py} || command -v python || true", timeout_sec=30)
  found = (probe.get("output") or "").strip().splitlines()
  if found:
    py = found[0].strip()
  cmd = (f"{py} {_q(contract.workdir + '/' + CHECKER_PATH)} "
         f"{_q(contract.workdir + '/' + SPEC_PATH)}")
  res = await session.exec(cmd, timeout_sec=900)
  report: dict[str, Any] = {"ok": False, "checked": [], "runtime": [], "label": label}
  out = (res.get("output") or "").strip()
  line = out.rsplit("\n", 1)[-1] if out else ""
  try:
    report.update(json.loads(line))
  except ValueError:
    report["error"] = f"checker failed (exit {res.get('exit_code')}): {out[-800:]}"
    report["ok"] = False
  report["label"] = label
  return report


def summarize(report: dict[str, Any]) -> str:
  """Renders a report as a few lines for the log and the repair prompt."""
  if report.get("error"):
    return "verifier error: " + str(report["error"])[:600]
  lines = []
  for c in report.get("checked", []):
    if c.get("external"):
      state = "external"
    elif not c.get("exists"):
      state = "MISSING"
    elif c.get("valid"):
      state = f"ok {c.get('bytes', 0)} B"
    else:
      state = "INVALID: " + "; ".join(c.get("problems") or [])
    flag = "required" if c.get("required") else "optional"
    lines.append(f"- {c['path']} [{flag}] {state}")
  for r in report.get("runtime", []):
    outs = ", ".join(
        f"{o['path']}={'ok' if o.get('exists') and o.get('bytes', 0) >= 200 else 'BAD'}"
        for o in r.get("outputs", [])
    )
    lines.append(
        f"- ran {r['script']} -> exit {r.get('exit_code')} in {r.get('seconds')}s"
        + (f"; outputs: {outs}" if outs else "")
        + (f"; stderr: {r['output'][:300]}" if r.get("output") else "")
    )
  return "\n".join(lines) or "no deliverables in the contract"


async def snapshot(session: Any, contract: Contract) -> list[str]:
  """Copies the deliverables that are valid now, so a repair round cannot lose them."""
  keep = []
  await session.exec(f"mkdir -p {_q(contract.workdir + '/' + BACKUP_DIR)}", timeout_sec=60)
  for d in contract.on_disk:
    path = d.abs_path(contract.workdir)
    res = await session.exec(
        f"test -f {_q(path)} && cp -p {_q(path)} {_q(contract.workdir + '/' + BACKUP_DIR)}/",
        timeout_sec=120,
    )
    if res.get("exit_code") == 0:
      keep.append(path)
  return keep


async def restore(session: Any, contract: Contract, keep: list[str],
                  before: dict[str, Any], after: dict[str, Any]) -> list[str]:
  """Restores a deliverable that was valid before the repair round and is not now."""
  def valid(report: dict[str, Any], path: str) -> bool:
    for c in report.get("checked", []):
      if c.get("path") == path:
        return bool(c.get("valid"))
    return False

  fixed = []
  for path in keep:
    if valid(before, path) and not valid(after, path):
      name = path.rsplit("/", 1)[-1]
      res = await session.exec(
          f"cp -p {_q(contract.workdir + '/' + BACKUP_DIR + '/' + name)} {_q(path)}",
          timeout_sec=120,
      )
      if res.get("exit_code") == 0:
        fixed.append(path)
  return fixed


async def notes(session: Any, contract: Contract, limit: int = 4000) -> str:
  """Reads the agent's progress log, if it kept one."""
  res = await session.read_result(contract.workdir + "/.ple/PROGRESS.md")
  if not res.get("ok"):
    return ""
  import base64

  try:
    text = base64.b64decode(res.get("content_b64") or "").decode("utf-8", "replace")
  except Exception:
    return ""
  return text[-limit:]


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------

MCP_HINT = (
    "If the task lists MCP servers, they are the only route to the applications in it"
    " (document store, case tracking, spreadsheets, CAD). Call `tools/list` on each"
    " server first and use the tools it returns -- do not probe an application's HTTP"
    " API or look for credentials. File every artifact the instruction asks for through"
    " those tools, and read it back afterwards to confirm it is there."
)

SCRIPT_HINT = (
    "When the deliverable is a script that must generate an artifact, run the script"
    " yourself in the task container and leave the generated file at the exact path the"
    " instruction names. A script that was never executed is not a deliverable: the"
    " grader reads the artifact, not the intent."
)


def round1_prompt(instruction: str, contract: Contract, budget: "Budget") -> str:
  """The instruction plus the contract, the budget plan and the checkpoint rules."""
  parts = [instruction.strip(), "", "=" * 72, budget.plan(), "", contract.prompt_lines()]
  parts += ["", "WORKING RULES (from the harness)", budget.rules(contract), MCP_HINT,
            SCRIPT_HINT]
  return "\n".join(parts)


def repair_prompt(instruction: str, contract: Contract, budget: "Budget",
                  report: dict[str, Any], progress: str) -> str:
  """A self-contained second round: what failed, what is left, what to fix."""
  parts = [
      "You are resuming the same engineering task with a fresh context. The harness",
      "already ran one agent round on it and then checked the deliverables itself.",
      "",
      "=" * 72,
      "VERIFIER RESULT (computed from the files on disk, not from your description)",
      summarize(report),
      "",
      "=" * 72,
      contract.prompt_lines(),
      "",
      "=" * 72,
      budget.plan(),
      "",
      "WHAT TO DO, in this order",
      "1. Open the required deliverables that exist and read what is actually in them;",
      "   do not trust a summary. If a required path is MISSING, create it now, even a",
      "   rough complete version, before anything else.",
      "2. Fix every problem the verifier lists: wrong path, missing file, a package that",
      "   will not open, placeholder text, an artifact the script did not produce.",
      "3. Re-read the task instruction below and check each explicit requirement against",
      "   the deliverable: units, signs, quantities, names, dates, the basis cited.",
      "4. Run the produced script (if any) again, confirm its output exists at the named",
      "   path, and leave the last valid version on disk.",
      "5. End with a short summary of what is where and what remains uncertain.",
      "",
      "A previous version of each valid deliverable is backed up under .ple/backup/.",
      "Do not overwrite a valid file with an untested one; keep the version that passes.",
    ]
  if progress.strip():
    parts += ["", "=" * 72, "PROGRESS LOG the previous round kept (.ple/PROGRESS.md):",
              progress.strip()[-3000:]]
  parts += ["", "=" * 72, MCP_HINT, SCRIPT_HINT,
            "", "=" * 72, "ORIGINAL TASK INSTRUCTION (verbatim)", instruction.strip()]
  return "\n".join(parts)


def final_summary(message: str, contract: Contract, report: dict[str, Any]) -> str:
  """Appends the harness-verified deliverable status to the agent's final message."""
  head = (message or "").strip()
  lines = [head, "", "---", "Deliverable status as checked by the harness after the last"
                          " round:"]
  if report.get("error"):
    lines.append("- the harness could not check the files: " + str(report["error"])[:300])
  for c in report.get("checked", []):
    if c.get("external"):
      lines.append(f"- {c['path']}: filed through the task application (checked by the agent)")
    elif not c.get("exists"):
      lines.append(f"- {c['path']}: MISSING")
    elif c.get("valid"):
      lines.append(f"- {c['path']}: present, {c.get('bytes', 0)} bytes, opens correctly")
    else:
      lines.append(f"- {c['path']}: present but FAILS checks: "
                   + "; ".join(c.get("problems") or []))
  for r in report.get("runtime", []):
    outs = ", ".join(f"{o['path']} {'ok' if o.get('exists') else 'missing'}"
                     for o in r.get("outputs", []))
    lines.append(f"- {r['script']} re-run: exit {r.get('exit_code')}" + (f" ({outs})" if outs else ""))
  return "\n".join(lines)


@dataclasses.dataclass
class Budget:
  """Wall-clock plan for one task, derived from `limits.agent_timeout_sec`."""

  total: float | None  # seconds left when the task arrived; None = untimed
  started: float  # time.monotonic() at start
  reserve: float = 0.0  # seconds kept for the final verification and summary

  def __post_init__(self) -> None:
    if self.total is None:
      self.reserve = 120.0
    else:
      self.reserve = min(600.0, max(90.0, self.total * 0.04))

  @property
  def usable(self) -> float | None:
    if self.total is None:
      return None
    return max(self.total - self.reserve, 0.0)

  def round_budget(self, left_now: float | None) -> float | None:
    """Seconds a round may use when it starts with `left_now` seconds left."""
    if left_now is None:
      return None
    return max(left_now - self.reserve, 0.0)

  def round1_seconds(self, left_now: float | None = None) -> float | None:
    """The first round's hard stop, in seconds from now."""
    usable = self.round_budget(left_now if left_now is not None else self.total)
    if usable is None:
      return None
    if usable <= 1200:  # a short task: one round, no repair
      return None
    return usable * 0.62

  def round2_seconds(self, left_now: float | None = None) -> float | None:
    left = self.round_budget(left_now if left_now is not None else self.total)
    return left if left and left > 0 else None

  def want_repair(self, report: dict[str, Any], used_ratio: float) -> bool:
    """Whether a second round earns its cost."""
    if self.total is None:
      return False
    if self.total <= 1800:
      return False
    if not report.get("ok"):
      return True
    # A clean verification still leaves time for one improvement pass when the
    # first round ended well before its budget (it stopped early, so it had
    # either finished or given up).
    return used_ratio < 0.75 and (self.total - self.reserve) > 900

  def plan(self) -> str:
    if self.total is None:
      return ("TIME BUDGET: this task is untimed. Work in milestones anyway: a complete"
              " first deliverable, then improve it in place.")
    t = self.total
    def m(frac: float) -> str:
      secs = max(t * frac, 0)
      return f"T+{int(secs // 60)} min"
    return "\n".join([
        f"TIME BUDGET: the run is stopped at T+{int(t // 60)} min from the start of the task"
        f" (the harness keeps the last {int(self.reserve // 60)} min for its own check).",
        f"- {m(0.0)}-{m(0.10)}: read task.md and every input; write .ple/PROGRESS.md with the"
        " deliverable list, the method, and the numbers you must produce.",
        f"- by {m(0.15)}: a COMPLETE first version of every required deliverable exists on"
        " disk. Rough is fine; absent is 0.",
        f"- {m(0.15)}-{m(0.55)}: improve it in place. Keep .ple/PROGRESS.md current with the"
        " decisions and the computed values, because the next round reads it.",
        f"- around {m(0.55)}: the harness checks the files itself and may send a repair"
        " round. Leave the tree in a state where the last file on disk is a valid one.",
        f"- {m(0.55)}-{m(0.85)}: verify units, signs, quantities and names against the"
        " sources; fix what does not reconcile.",
        f"- {m(0.85)}-{m(1.0)}: final check that each path exists, opens in its format and"
        " reflects the numbers you computed. Then stop.",
    ])

  def rules(self, contract: Contract) -> str:
    rules = [
        "1. The files at the paths in the contract are what is graded, and so is your final",
        "   message. A run that ends with a required path empty scores 0 for that task, so a",
        "   rough complete deliverable always beats a better plan.",
        "2. Keep .ple/PROGRESS.md (append, do not rewrite): what you read, the values you",
        "   computed with their sources, what is done, what is left. It survives compaction",
        "   and is the only memory the repair round gets.",
        "3. Check your own work before you finish: re-open each deliverable, confirm it",
        "   parses in its format, and re-derive at least one controlling number.",
        "4. Do not stop early because the hard part is done; spend the remaining time on the",
        "   checks the grader runs, then finish.",
    ]
    if contract.scripts:
      rules.append("5. Your deliverable includes a script that must run and produce an"
                   " artifact. Execute it in the task container and leave the artifact at"
                   " the named path.")
    return "\n".join(rules)


def _q(text: str) -> str:
  """Shell-quotes a path."""
  return "'" + text.replace("'", "'\"'\"'") + "'"


def load_report(path: pathlib.Path) -> dict[str, Any]:
  """Reads a report written next to a run, for offline analysis."""
  try:
    return json.loads(path.read_text())
  except (OSError, ValueError):
    return {}
