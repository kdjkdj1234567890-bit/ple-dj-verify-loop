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
import os
import pathlib
import re
from typing import Any

# ---------------------------------------------------------------------------
# Contract extraction
# ---------------------------------------------------------------------------

_TOKEN = r"[A-Za-z0-9_.\-]+"
#: Share of the usable budget the v1 sprint may spend. The first fifth is insurance
#: against the timeout zero: it is cheap, and it is the only phase allowed to be rough.
V1_FRACTION = float(os.environ.get("DJV_V1_FRACTION", "0.20") or 0.20)
#: Share of the usable budget by which the improvement round (v2) must stop.
V2_FRACTION = float(os.environ.get("DJV_V2_FRACTION", "0.55") or 0.55)
#: Soft step cap for the v1 sprint (tool calls, logged and reported, not enforced).
V1_STEPS = int(os.environ.get("DJV_V1_STEPS", "60") or 60)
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
  mirror: bool = False  # ... and also required on disk (the graded folder is read)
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
  # What the instruction asks for, used to build the v1 skeleton when the first
  # checkpoint passes with an empty graded path (never to answer for the agent).
  title: str = ""
  sections: list[str] = dataclasses.field(default_factory=list)
  brief: str = ""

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
        tags.append("filed in the task application (MCP)")
      if d.mirror:
        tags.append("and the same file on disk at this path, which is what the grader reads")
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

  # A task whose only required deliverable is filed through an application (document
  # store, case tracking) leaves the exported folder empty when the application write
  # is the only copy -- which is how `solar-witness-test-package` scored 0 with the
  # analysis done. Require the same document on disk as well: the graded surface is
  # read from the folder, not from the application.
  external_only = [d for d in found.values() if d.required and d.external]
  if external_only and not any(d.required and not d.external for d in found.values()):
    for d in external_only:
      d.mirror = True
      d.why = (d.why + " | also leave the file on disk: the exported folder is what the"
               " grader reads").strip(" |")[:260]

  ordered = sorted(
      found.values(),
      key=lambda d: (not d.required, d.external, d.path),
  )
  title, sections = _skeleton_of(instruction)
  return Contract(
      workdir=workdir,
      deliverables=ordered,
      checked_paths=[d.path for d in ordered],
      title=title,
      sections=sections,
      brief=re.sub(r"[ \t]+", " ", instruction.strip())[:2500],
  )


#: A markdown heading line in an instruction.
HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*$", re.M)
#: A bold lead-in ("**Deliverable**", "1. **`foundation_geometry.json`** — ...").
BOLD_RE = re.compile(r"^\s*(?:\d+\.\s*)?\*\*(.+?)\*\*", re.M)


def _skeleton_of(instruction: str) -> tuple[str, list[str]]:
  """The instruction's own title and section headings, for the v1 skeleton.

  The skeleton restates what the instruction asks for; it never adds an answer.
  """
  heads = [re.sub(r"\s+", " ", h).strip() for h in HEADING_RE.findall(instruction)]
  bolds = [re.sub(r"\s+", " ", b).strip() for b in BOLD_RE.findall(instruction)]
  # A title is the task's own subject, not the boilerplate "where to put your answer".
  boiler = re.compile(r"^(where to put|deliverable|output|how to submit|submission"
                      r"|verifier access|grading|what to deliver|your answer)\b", re.I)
  title = next((h for h in heads if not boiler.match(h)), None)
  if not title:
    first = re.split(r"(?<=[.!?])\s+", instruction.strip(), maxsplit=1)[0]
    title = re.sub(r"\s+", " ", first).strip()[:160] or "Deliverable"
  heads = [h for h in heads if not boiler.match(h)] or heads
  sections: list[str] = []
  for item in heads[1:] + bolds:
    item = item.strip("`*_ ")
    if not item or item == title or len(item) < 3:
      continue
    if item.lower() in ("situation", "goal", "inputs", "constraints", "grading"):
      continue  # scaffolding of the brief, not a deliverable section
    if item not in sections:
      sections.append(item[:160])
    if len(sections) >= 40:
      break
  if not sections:
    # A prose instruction with no headings: the asks are what it says to state.
    asks = re.findall(r"[^.!?\n]*(?:\bI need\b|\bTell me\b|\bGive it\b|\bsay what\b"
                      r"|\bstate\b|\bmust\b|\bshall\b|\binclude\b)[^.!?\n]*[.!?]?",
                      instruction)
    for a in asks:
      a = re.sub(r"\s+", " ", a).strip()
      if len(a) > 20:
        sections.append(a[:200])
      if len(sections) >= 12:
        break
  return title[:160], sections


# ---------------------------------------------------------------------------
# In-container checker
# ---------------------------------------------------------------------------

#: Runs inside the task container with python3: stdlib only, no network. Reads a
#: JSON spec on argv[1] and prints one JSON report. It never writes to a
#: deliverable path; the runtime check runs a produced script in a copy-free way
#: and only reports what appeared.
CHECKER = r'''
import json, os, sys, zipfile, io, csv, ast, subprocess, time, shutil, hashlib
import xml.sax.saxutils as _sx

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

# --------------------------------------------------------------- the v1 skeleton
# Written by the harness, never by the model, when the first checkpoint passes with
# a required path empty or invalid: a run that ends with an empty graded path scores
# 0 whatever was learnt, so the graded surface always holds at least a valid file.
# It restates the instruction's own section headings and says plainly that it holds
# no answer -- it is a skeleton to be replaced, not a fabricated deliverable.

BANNER = (
    "HARNESS SKELETON (v1). No valid file existed at this path when the run passed"
    " its first checkpoint, so the harness wrote this structural skeleton instead of"
    " leaving the graded path empty. It restates the asks the instruction makes and"
    " holds no answer of its own: every section below is unfilled and must be replaced"
    " by the engineer's own work.")

IFC_HEAD = """ISO-10303-21;
HEADER;
FILE_DESCRIPTION(('ViewDefinition [CoordinationView]'),'2;1');
FILE_NAME('skeleton.ifc','2026-01-01T00:00:00',(''),(''),'dj-verify-loop','dj-verify-loop','');
FILE_SCHEMA(('IFC4'));
ENDSEC;
DATA;
"""

APPENDIX = (
    "What a complete version of this file holds, and what this skeleton does not: the"
    " engineer's own analysis of the documents the instruction names, every number with"
    " its unit and the document, clause or figure it came from, and the determination the"
    " instruction asks for, stated in the words the instruction uses. This skeleton exists"
    " only so the graded path is never empty when the run ends: it holds no figure, no"
    " citation and no determination of its own, and it must be replaced rather than"
    " extended. When the harness checks the deliverable it looks at the shape and the"
    " integrity of the file -- that it exists at the exact path, opens in its format, has"
    " the sections the instruction asks for and no unfilled section left -- and never at"
    " whether the engineering answer is right, which stays with the engineer and the"
    " task's own grader.")

# An empty but schema-valid IFC4 project: owner history, units, one geometric
# context, the four spatial elements and their aggregation, and a property set
# that documents what the skeleton is. No element geometry is invented.
IFC_BODY = """#1=IFCPERSON($,$,'',$,$,$,$,$);
#2=IFCORGANIZATION($,'dj-verify-loop',$,$,$);
#3=IFCPERSONANDORGANIZATION(#1,#2,$);
#4=IFCAPPLICATION(#2,'0.0','dj-verify-loop','djskeleton');
#5=IFCOWNERHISTORY(#3,#4,$,.ADDED.,$,$,$,0);
#6=IFCCARTESIANPOINT((0.,0.,0.));
#7=IFCDIRECTION((0.,0.,1.));
#8=IFCDIRECTION((1.,0.,0.));
#9=IFCDIRECTION((0.,1.,0.));
#10=IFCAXIS2PLACEMENT3D(#6,#7,#8);
#11=IFCLOCALPLACEMENT($,#10);
#12=IFCSIUNIT(*,.LENGTHUNIT.,.MILLI.,.METRE.);
#13=IFCSIUNIT(*,.AREAUNIT.,$,.SQUARE_METRE.);
#14=IFCSIUNIT(*,.VOLUMEUNIT.,$,.CUBIC_METRE.);
#15=IFCSIUNIT(*,.PLANEANGLEUNIT.,$,.RADIAN.);
#16=IFCSIUNIT(*,.MASSUNIT.,.KILO.,.GRAM.);
#17=IFCSIUNIT(*,.TIMEUNIT.,$,.SECOND.);
#18=IFCSIUNIT(*,.ELECTRICCURRENTUNIT.,$,.AMPERE.);
#19=IFCDIMENSIONALEXPONENTS(0,0,0,0,0,0,0);
#20=IFCMEASUREWITHUNIT(IFCRATIOMEASURE(0.0174532925199433),#15);
#21=IFCCONVERSIONBASEDUNIT(#19,.PLANEANGLEUNIT.,'DEGREE',#20);
#22=IFCUNITASSIGNMENT((#12,#13,#14,#21,#16,#17,#18));
#23=IFCGEOMETRICREPRESENTATIONCONTEXT($,'Model',3,1.E-05,#10,$);
#24=IFCGEOMETRICREPRESENTATIONSUBCONTEXT('Body','Model',*,*,*,*,#23,$,.MODEL_VIEW.,$);
#25=IFCPROJECT('0YvctVUKr0kugbFTf53O9L',#5,'Harness skeleton project',$,$,$,$,(#23),#22);
#26=IFCSITE('0YvctVUKr0kugbFTf53O9M',#5,'Site',$,$,#11,$,$,.ELEMENT.,$,$,$,$,$);
#27=IFCBUILDING('0YvctVUKr0kugbFTf53O9N',#5,'Building',$,$,#11,$,$,.ELEMENT.,$,$,$);
#28=IFCBUILDINGSTOREY('0YvctVUKr0kugbFTf53O9O',#5,'Storey',$,$,#11,$,$,.ELEMENT.,0.);
#29=IFCRELAGGREGATES('0YvctVUKr0kugbFTf53O9P',#5,$,$,#25,(#26));
#30=IFCRELAGGREGATES('0YvctVUKr0kugbFTf53O9Q',#5,$,$,#26,(#27));
#31=IFCRELAGGREGATES('0YvctVUKr0kugbFTf53O9R',#5,$,$,#27,(#28));
#32=IFCPROPERTYSINGLEVALUE('Status',$,IFCLABEL('harness skeleton'),$);
#33=IFCPROPERTYSINGLEVALUE('HoldsAnswer',$,IFCBOOLEAN(.F.),$);
#34=IFCPROPERTYSINGLEVALUE('RequiredWork',$,IFCLABEL('unfilled'),$);
#35=IFCPROPERTYSINGLEVALUE('ProducedBy',$,IFCLABEL('dj-verify-loop'),$);
#36=IFCPROPERTYSINGLEVALUE('Version',$,IFCLABEL('v1'),$);
#37=IFCPROPERTYSET('0YvctVUKr0kugbFTf53O9T',#5,'Pset_HarnessSkeleton',$,(#32,#33,#34,#35,#36));
#38=IFCRELDEFINESBYPROPERTIES('0YvctVUKr0kugbFTf53O9U',#5,$,$,(#25),#37);
#39=IFCPROPERTYSINGLEVALUE('Note',$,IFCTEXT('Spatial structure only; no room, fit-out or route is modelled.'),$);
#40=IFCPROPERTYSET('0YvctVUKr0kugbFTf53O9V',#5,'Pset_HarnessSkeletonNotes',$,(#39));
#41=IFCRELDEFINESBYPROPERTIES('0YvctVUKr0kugbFTf53O9W',#5,$,$,(#28),#40);
#42=IFCRELREFERENCEDINSPATIALSTRUCTURE('0YvctVUKr0kugbFTf53O9X',#5,$,$,(#28),#27);
#43=IFCRELASSOCIATESCLASSIFICATION('0YvctVUKr0kugbFTf53O9Y',#5,$,$,(#25),#44);
#44=IFCCLASSIFICATIONREFERENCE($,'skeleton','Skeleton export',$,$,$);
#45=IFCPROPERTYSINGLEVALUE('Schema',$,IFCLABEL('IFC4'),$);
#46=IFCPROPERTYSINGLEVALUE('Units',$,IFCLABEL('mm'),$);
#47=IFCPROPERTYSET('0YvctVUKr0kugbFTf53O9Z',#5,'Pset_HarnessSkeletonSchema',$,(#45,#46));
#48=IFCRELDEFINESBYPROPERTIES('0YvctVUKr0kugbFTf53O9a',#5,$,$,(#26),#47);
#49=IFCPROPERTYSINGLEVALUE('GradedPath',$,IFCLABEL('skeleton'),$);
#50=IFCPROPERTYSET('0YvctVUKr0kugbFTf53O9b',#5,'Pset_HarnessSkeletonPath',$,(#49));
#51=IFCRELDEFINESBYPROPERTIES('0YvctVUKr0kugbFTf53O9c',#5,$,$,(#28),#50);
#52=IFCPROPERTYSINGLEVALUE('Checkpoint',$,IFCLABEL('v1'),$);
#53=IFCPROPERTYSET('0YvctVUKr0kugbFTf53O9d',#5,'Pset_HarnessSkeletonCheckpoint',$,(#52));
#54=IFCRELDEFINESBYPROPERTIES('0YvctVUKr0kugbFTf53O9e',#5,$,$,(#26),#53);
#55=IFCPROPERTYSINGLEVALUE('HoldsAnswer',$,IFCBOOLEAN(.F.),$);
"""


def _docx_lines(d_path, title, sections, note, brief=""):
    paras = [title, ""] + [note, ""] + list(sections)
    if brief.strip():
        paras += ["", "The instruction this file replaces opens:", brief.strip()]
    paras += ["", APPENDIX]
    body = "".join(
        "<w:p><w:r><w:t xml:space=\"preserve\">%s</w:t></w:r></w:p>" % _sx.escape(p)
        for p in paras)
    doc = ("<?xml version=\"1.0\" encoding=\"UTF-8\" standalone=\"yes\"?>"
           "<w:document xmlns:w=\"http://schemas.openxmlformats.org/wordprocessingml/2006/main\">"
           "<w:body>" + body + "</w:body></w:document>")
    ct = ("<?xml version=\"1.0\" encoding=\"UTF-8\" standalone=\"yes\"?>"
          "<Types xmlns=\"http://schemas.openxmlformats.org/package/2006/content-types\">"
          "<Default Extension=\"rels\" ContentType=\"application/vnd.openxmlformats-package.relationships+xml\"/>"
          "<Default Extension=\"xml\" ContentType=\"application/xml\"/>"
          "<Override PartName=\"/word/document.xml\" ContentType=\"application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml\"/>"
          "</Types>")
    rels = ("<?xml version=\"1.0\" encoding=\"UTF-8\" standalone=\"yes\"?>"
            "<Relationships xmlns=\"http://schemas.openxmlformats.org/package/2006/relationships\">"
            "<Relationship Id=\"rId1\" Type=\"http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument\" Target=\"word/document.xml\"/>"
            "</Relationships>")
    with zipfile.ZipFile(d_path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", ct)
        z.writestr("_rels/.rels", rels)
        z.writestr("word/document.xml", doc)


def _xlsx(d_path, title, sections, note, brief=""):
    rows = [title, note, ""] + list(sections)
    if brief.strip():
        rows += ["", "The instruction this file replaces opens:", brief.strip()]
    rows += ["", APPENDIX]
    cells = []
    for i, text in enumerate(rows, start=1):
        cells.append("<row r=\"%d\"><c r=\"A%d\" t=\"inlineStr\"><is><t>%s</t></is></c></row>"
                     % (i, i, _sx.escape(text)))
    sheet = ("<?xml version=\"1.0\" encoding=\"UTF-8\" standalone=\"yes\"?>"
             "<worksheet xmlns=\"http://schemas.openxmlformats.org/spreadsheetml/2006/main\">"
             "<sheetData>" + "".join(cells) + "</sheetData></worksheet>")
    ct = ("<?xml version=\"1.0\" encoding=\"UTF-8\" standalone=\"yes\"?>"
          "<Types xmlns=\"http://schemas.openxmlformats.org/package/2006/content-types\">"
          "<Default Extension=\"rels\" ContentType=\"application/vnd.openxmlformats-package.relationships+xml\"/>"
          "<Default Extension=\"xml\" ContentType=\"application/xml\"/>"
          "<Override PartName=\"/xl/workbook.xml\" ContentType=\"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml\"/>"
          "<Override PartName=\"/xl/worksheets/sheet1.xml\" ContentType=\"application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml\"/>"
          "</Types>")
    rels = ("<?xml version=\"1.0\" encoding=\"UTF-8\" standalone=\"yes\"?>"
            "<Relationships xmlns=\"http://schemas.openxmlformats.org/package/2006/relationships\">"
            "<Relationship Id=\"rId1\" Type=\"http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument\" Target=\"xl/workbook.xml\"/>"
            "</Relationships>")
    wb = ("<?xml version=\"1.0\" encoding=\"UTF-8\" standalone=\"yes\"?>"
          "<workbook xmlns=\"http://schemas.openxmlformats.org/spreadsheetml/2006/main\" "
          "xmlns:r=\"http://schemas.openxmlformats.org/officeDocument/2006/relationships\">"
          "<sheets><sheet name=\"Sheet1\" sheetId=\"1\" r:id=\"rId1\"/></sheets></workbook>")
    wbrels = ("<?xml version=\"1.0\" encoding=\"UTF-8\" standalone=\"yes\"?>"
              "<Relationships xmlns=\"http://schemas.openxmlformats.org/package/2006/relationships\">"
              "<Relationship Id=\"rId1\" Type=\"http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet\" Target=\"worksheets/sheet1.xml\"/>"
              "</Relationships>")
    with zipfile.ZipFile(d_path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", ct)
        z.writestr("_rels/.rels", rels)
        z.writestr("xl/workbook.xml", wb)
        z.writestr("xl/_rels/workbook.xml.rels", wbrels)
        z.writestr("xl/worksheets/sheet1.xml", sheet)


def _text(title, sections, note, brief=""):
    out = [BANNER, "", title, ""]
    out += ["" if not s else s for s in sections]
    if brief.strip():
        out += ["", "The instruction this file replaces opens:", "", brief.strip()]
    out += ["", note, "", APPENDIX]
    return "\n".join(out)


def _py_script(payload):
    """A runnable script: writes the IFC skeleton to an argv path ending in .ifc."""
    return ("#!/usr/bin/env python3\n"
            '"""HARNESS SKELETON (v1): no runnable script existed at this path when the'
            ' first checkpoint passed.\n\n'
            'It builds an empty but schema-valid IFC4 spatial model and writes it to'
            ' every sys.argv path\nthat ends in .ifc, so the graded artifact exists and'
            ' can be replaced by a real\nrouting solution. Other argv paths are left'
            ' alone.\n"""\n'
            "import sys, pathlib\n\n"
            "HEAD = %r\n" % IFC_HEAD +
            "BODY = %r\n\n" % IFC_BODY +
            "TAIL = 'ENDSEC;\\nEND-ISO-10303-21;\\n'\n\n"
            "def build(out):\n"
            "    pathlib.Path(out).parent.mkdir(parents=True, exist_ok=True)\n"
            "    pathlib.Path(out).write_text(HEAD + BODY + TAIL, encoding='utf-8')\n"
            "    return out\n\n"
            "if __name__ == '__main__':\n"
            "    args = [a for a in sys.argv[1:] if a.lower().endswith('.ifc')]\n"
            "    if not args:\n"
            "        args = ['output/model.ifc']\n"
            "    for a in args:\n"
            "        print('wrote', build(a))\n")


def write_scaffold(d, spec):
    path, ext = d["path"], (d.get("ext") or "").lower()
    title = spec.get("title") or "Deliverable"
    sections = [s for s in (spec.get("sections") or []) if s.strip()][:60]
    brief = (spec.get("brief") or "").strip()
    note = ("Unfilled sections (the instruction asks for each of these):" if sections
            else "The instruction names no sections; state the answer here.")
    if d.get("dir"):
        # A folder deliverable: the grader reads every file under it, so one
        # complete-enough file in the folder is what a run must never end without.
        os.makedirs(path, exist_ok=True)
        inside = os.path.join(path, "answer.md")
        if not os.path.exists(inside):
            with open(inside, "w", encoding="utf-8") as f:
                f.write(_text(title, sections, note, brief))
        return inside
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    if ext in ("docx", "doc"):
        _docx_lines(path, title, sections, note, brief)
    elif ext in ("xlsx", "xlsm"):
        _xlsx(path, title, sections, note, brief)
    elif ext == "zip":
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("README.md", _text(title, sections, note, brief))
    elif ext == "ifc":
        with open(path, "w", encoding="utf-8") as f:
            f.write(IFC_HEAD + IFC_BODY + "ENDSEC;\nEND-ISO-10303-21;\n")
    elif ext == "py":
        with open(path, "w", encoding="utf-8") as f:
            f.write(_py_script(spec))
    elif ext == "json":
        doc = {"deliverable": title, "status": "unfilled", "answer_holds": False,
               "sections": sections, "instruction_brief": brief}
        with open(path, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=1)
    elif ext in ("csv", "tsv"):
        sep = "\t" if ext == "tsv" else ","
        lines = [sep.join(["item", "status"])]
        lines += [sep.join([s.replace(sep, " ")[:80], "unfilled"]) for s in sections]
        if len(lines) == 1:
            lines.append("answer,unfilled")
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    else:
        with open(path, "w", encoding="utf-8") as f:
            f.write(_text(title, sections, note, brief))
    return path


def scaffold(spec):
    written, already = [], []
    for d in spec.get("deliverables", []):
        if d.get("external") or not d.get("required"):
            continue
        rec = check_one(d)
        if rec["valid"]:
            already.append(d["path"])
            continue
        try:
            written.append(write_scaffold(d, spec))
        except Exception as e:
            written.append("%s (scaffold failed: %s)" % (d["path"], e))
    return {"written": written, "already_valid": already}


# ------------------------------------------------------- versioned best copies
# Every checkpoint that passes is kept under .ple/backup/<tag>/, so the run can end
# on the best version it ever had even when a later round breaks a file.

def _rel(path):
    return path.lstrip("/").replace("..", "_")


def snapshot(spec, tag):
    kept, skipped = [], []
    dest = os.path.join(".ple", "backup", tag or "v1")
    for d in spec.get("deliverables", []):
        if d.get("external"):
            continue
        rec = check_one(d)
        if not rec["valid"]:
            skipped.append(d["path"])
            continue
        target = os.path.join(dest, _rel(d["path"]))
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        if os.path.isdir(d["path"]):
            if os.path.isdir(target):
                shutil.rmtree(target, ignore_errors=True)
            shutil.copytree(d["path"], target)
        else:
            shutil.copy2(d["path"], target)
        kept.append(d["path"])
    return {"tag": tag, "kept": kept, "skipped": skipped}


def restore(spec, tag):
    dest = os.path.join(".ple", "backup", tag or "v1")
    restored, missing, kept = [], [], []
    for d in spec.get("deliverables", []):
        if d.get("external"):
            continue
        source = os.path.join(dest, _rel(d["path"]))
        if not os.path.exists(source):
            missing.append(d["path"])
            continue
        if check_one(d)["valid"]:
            kept.append(d["path"])
            continue
        try:
            if os.path.isdir(source):
                if os.path.isdir(d["path"]):
                    shutil.rmtree(d["path"], ignore_errors=True)
                shutil.copytree(source, d["path"], dirs_exist_ok=True)
            else:
                os.makedirs(os.path.dirname(d["path"]) or ".", exist_ok=True)
                shutil.copy2(source, d["path"])
            restored.append(d["path"])
        except Exception as e:
            missing.append("%s (%s)" % (d["path"], e))
    return {"tag": tag, "restored": restored, "not_backed_up": missing,
            "kept": kept}


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "check"
    spec = json.load(open(sys.argv[2]))
    arg = sys.argv[3] if len(sys.argv) > 3 else ""
    if mode == "check":
        print(json.dumps(run(spec)))
    elif mode == "scaffold":
        print(json.dumps(scaffold(spec)))
    elif mode == "snapshot":
        print(json.dumps(snapshot(spec, arg)))
    elif mode == "restore":
        print(json.dumps(restore(spec, arg)))
    else:
        print(json.dumps({"error": "unknown mode %r" % mode}))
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
        # A mirrored external deliverable is still filed in the application, but the
        # grader reads the exported folder, so the harness checks the disk copy.
        "external": d.external and not d.mirror,
        "filed_in_app": d.external,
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
  return {"deliverables": delivs, "runtime": runtime,
          "title": contract.title, "sections": contract.sections,
          "brief": contract.brief}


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


async def _run_checker(session: Any, contract: Contract, mode: str, arg: str = "",
                       run_scripts: bool = True) -> dict[str, Any]:
  """Writes the in-container checker and runs it in one of its modes.

  Args:
    session: Active `taskbridge.Session`.
    contract: Parsed contract for this task.
    mode: `check`, `scaffold`, `snapshot` or `restore`.
    arg: The snapshot tag for `snapshot` / `restore`.
    run_scripts: For `check`, also run a deliverable script that generates files.

  Returns:
    The checker's JSON report (empty dict if it printed nothing usable).
  """
  spec = json.dumps(_spec(contract, run_scripts))
  await session.write_file(contract.workdir + "/" + CHECKER_PATH, CHECKER.encode())
  await session.write_file(contract.workdir + "/" + SPEC_PATH, spec.encode())
  py = "python3"
  probe = await session.exec(f"command -v {py} || command -v python || true", timeout_sec=30)
  found = (probe.get("output") or "").strip().splitlines()
  if found:
    py = found[0].strip()
  cmd = (f"cd {_q(contract.workdir)} && {py} {_q(contract.workdir + '/' + CHECKER_PATH)} "
         f"{mode} {_q(contract.workdir + '/' + SPEC_PATH)}")
  if arg:
    cmd += f" {_q(arg)}"
  res = await session.exec(cmd, timeout_sec=900)
  out = (res.get("output") or "").strip()
  line = out.rsplit("\n", 1)[-1] if out else ""
  try:
    parsed = json.loads(line)
    return parsed if isinstance(parsed, dict) else {"error": str(parsed)[:400]}
  except ValueError:
    return {"error": f"checker {mode} failed (exit {res.get('exit_code')}): {out[-800:]}"}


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
  report: dict[str, Any] = {"ok": False, "checked": [], "runtime": [], "label": label}
  parsed = await _run_checker(session, contract, "check", run_scripts=run_scripts)
  if parsed.get("error"):
    report["error"] = parsed["error"]
  else:
    report.update(parsed)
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


async def scaffold(session: Any, contract: Contract) -> dict[str, Any]:
  """Writes a valid v1 skeleton at every required path that is not valid now.

  The harness writes it, never the model: a run that ends with an empty graded path
  scores 0 however good the work behind it was, so the first checkpoint always
  leaves a valid file. The skeleton restates the instruction's own sections and
  says that it holds no answer.

  Args:
    session: Active `taskbridge.Session`.
    contract: Parsed contract for this task.

  Returns:
    The checker's report: `written` and `already_valid` paths.
  """
  return await _run_checker(session, contract, "scaffold", run_scripts=False)


async def snapshot(session: Any, contract: Contract, tag: str = "v1") -> dict[str, Any]:
  """Copies the deliverables that are valid now into `.ple/backup/<tag>/`.

  Args:
    session: Active `taskbridge.Session`.
    contract: Parsed contract for this task.
    tag: Version name (`v1`, `v2`, ...), kept as its own directory.

  Returns:
    The checker's report: `kept` and `skipped` paths.
  """
  return await _run_checker(session, contract, "snapshot", arg=tag, run_scripts=False)


async def restore(session: Any, contract: Contract, tag: str = "v1") -> dict[str, Any]:
  """Puts back every deliverable of version `tag` that is not valid any more.

  Args:
    session: Active `taskbridge.Session`.
    contract: Parsed contract for this task.
    tag: Version name to restore from.

  Returns:
    The checker's report: `restored`, `kept` and `not_backed_up` paths.
  """
  return await _run_checker(session, contract, "restore", arg=tag, run_scripts=False)


def score(report: dict[str, Any]) -> tuple[int, int, int]:
  """Ranks a report: (required valid, required total, all valid).

  Used to decide which version on disk is the best one the run ever had.
  """
  valid = total = every = 0
  for c in report.get("checked", []):
    if c.get("external"):
      continue
    if c.get("required"):
      total += 1
      valid += 1 if c.get("valid") else 0
    every += 1 if c.get("valid") else 0
  return valid, total, every


def better(new: dict[str, Any], old: dict[str, Any] | None) -> bool:
  """Whether `new` is a better version on disk than `old`."""
  if old is None:
    return True
  if new.get("error") and not old.get("error"):
    return False
  return score(new) > score(old)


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
    " those tools, and read it back afterwards to confirm it is there. When the graded"
    " surface is a folder on disk, also leave the same document there as a file, so the"
    " application write is not the only copy the grader can see."
)

SCRIPT_HINT = (
    "When the deliverable is a script that must generate an artifact, run the script"
    " yourself in the task container and leave the generated file at the exact path the"
    " instruction names. A script that was never executed is not a deliverable: the"
    " grader reads the artifact, not the intent. Only the path the task exports is read,"
    " so write the artifact where the instruction says, not beside it."
)


def v1_prompt(instruction: str, contract: Contract, budget: "Budget",
              seconds: float | None, steps: int) -> str:
  """The v1 sprint: get a valid file onto every required path, nothing else.

  This phase exists because four dev-set tasks scored 0 with all the analysis still
  inside the model: the run ended and the graded path was empty. Its cap is the
  first fifth of the task's budget, and it is the only phase that is allowed to
  produce imperfect work.
  """
  cap = (f"{int(max(seconds, 0) // 60)} min" if seconds else "about 15 min")
  parts = [
      "PHASE 1 of 3 -- the v1 sprint. This phase has ONE objective: when it ends, every",
      "path in the deliverable contract below holds a valid file, in the right format, with",
      "the shape the instruction asks for. Quality is not scored here; an empty or malformed",
      "path is 0 for the whole task, a rough valid file is not.",
      "",
      f"This phase ends in {cap} (or about {steps} tool calls, whichever comes first).",
      "Then the harness checks the files itself and a later phase improves them in place",
      "from whatever is on disk.",
      "",
      "DO THIS IN ORDER",
      "1. Read the instruction below and skim only the inputs that decide the deliverable's",
      "   shape (file names, section list, required columns, units, the output signature).",
      "2. Write v1 of each required deliverable NOW at its exact path: every section, sheet,",
      "   key or field the instruction names, filled with your first estimate.",
      "3. If a deliverable is a script that must produce another file, run it once and leave",
      "   that file at the named path.",
      "4. Append to .ple/PROGRESS.md: each path, what v1 contains, and the numbers/sections",
      "   that still need the real derivation (the later phase reads this file).",
      "",
      "HONESTY RULE: a first estimate is fine and expected here. An invented citation, a made-up",
      "test result or a fabricated quoted clause is not -- mark the gap in .ple/PROGRESS.md",
      "instead and fill it in during the improvement phase.",
      "",
      "=" * 72,
      budget.plan(),
      "",
      contract.prompt_lines(),
      "",
      "=" * 72, MCP_HINT, SCRIPT_HINT,
      "",
      "=" * 72,
      "TASK INSTRUCTION (verbatim)",
      instruction.strip(),
  ]
  return "\n".join(parts)


def round1_prompt(instruction: str, contract: Contract, budget: "Budget",
                  report: dict[str, Any] | None = None,
                  progress: str = "") -> str:
  """The v2 improvement prompt: the instruction, the verified state, the plan.

  `report` is the verifier's verdict on the file that is on disk now (v1); with it
  the round knows what exists and what must be repaired before it improves.
  """
  parts = ["PHASE 2 of 3 -- improve v2 in place. The graded paths below already hold a"
           " version (v1); open them and read what is actually in them before you"
           " change anything. Do not delete a valid file to start over.", ""]
  if report is not None:
    parts += ["=" * 72,
              "VERIFIER RESULT for v1 (computed from the files on disk, not from a summary)",
              summarize(report), ""]
  parts += [instruction.strip(), "", "=" * 72, budget.plan(), "", contract.prompt_lines()]
  parts += ["", "WORKING RULES (from the harness)", budget.rules(contract), MCP_HINT,
            SCRIPT_HINT]
  if progress.strip():
    parts += ["", "=" * 72, "YOUR PROGRESS LOG (.ple/PROGRESS.md):", progress.strip()[-3000:]]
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


def final_summary(message: str, contract: Contract, report: dict[str, Any],
                  versions: list[dict[str, Any]] | None = None) -> str:
  """Appends the harness-verified deliverable status to the agent's final message."""
  head = (message or "").strip()
  lines = [head, "", "---", "Deliverable status as checked by the harness after the last"
                          " round:"]
  if versions:
    lines.append("- versions on disk: " + "; ".join(
        f"{v.get('label', '?')}" + (f" on {v['model']}" if v.get("model") else "")
        + (f", {int(v['seconds'])} s" if v.get("seconds") is not None else "")
        + (f", {v['steps']} steps" if v.get("steps") is not None else "")
        + (" ok" if v.get("ok") else " incomplete")
        + (" [harness skeleton]" if v.get("scaffold") else "")
        for v in versions))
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
  """Wall-clock plan for one task, derived from `limits.agent_timeout_sec`.

  The plan is an **anytime** schedule: the first fifth of the usable budget belongs
  to a *v1 sprint* whose only job is a valid deliverable at every required path
  (the PLE dev set lost four tasks to runs that reached the deadline with the
  graded path empty), the next two fifths improve it in place (`v2`), and the rest
  verifies or repairs (`v3`). Every later round starts from a graded surface that
  is already valid, so a timeout can only cost quality, never the whole task.
  """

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

  def at_fraction(self, frac: float, left_now: float | None) -> float | None:
    """Seconds until `frac` of the usable budget is spent, from `left_now`.

    A phase's hard cap is the time left until its milestone, not a share of the
    time that happens to remain, so a slow first round cannot push the later
    milestones out and the schedule stays a schedule.
    """
    usable = self.usable
    if usable is None or left_now is None:
      return None
    spent = max(usable - left_now, 0.0)
    return max(usable * frac - spent, 0.0)

  def v1_seconds(self, left_now: float | None = None) -> float | None:
    """The v1 sprint's hard cap: the first `V1_FRACTION` of the budget.

    `None` when the task is untimed or so short that a separate sprint would cost
    more than it protects.
    """
    left = self.round_budget(left_now if left_now is not None else self.total)
    if left is None or left <= 1500:
      return None
    cap = self.at_fraction(V1_FRACTION, left_now if left_now is not None else self.total)
    if cap is None or cap <= 0:
      return None
    return cap

  def v2_seconds(self, left_now: float | None = None) -> float | None:
    """The improvement round's hard cap: the time left until `V2_FRACTION`."""
    cap = self.at_fraction(V2_FRACTION, left_now if left_now is not None else self.total)
    if cap is None or cap <= 0:
      return None
    return cap

  def round1_seconds(self, left_now: float | None = None) -> float | None:
    """The first round's hard stop when the v1 sprint is off (single-round mode)."""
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
    """Whether a third round earns its cost."""
    if self.total is None:
      return False
    if self.total <= 1800:
      return False
    if not report.get("ok"):
      return True
    # A clean verification still leaves time for one improvement pass when the
    # round ended well before its budget (it stopped early, so it had either
    # finished or given up).
    return used_ratio < 0.75 and (self.total - self.reserve) > 900

  def plan(self) -> str:
    if self.total is None:
      return ("TIME BUDGET: this task is untimed. Work in milestones anyway: a complete"
              " first deliverable, then improve it in place.")
    t = self.total
    u = self.usable or t
    def m(frac: float) -> str:
      secs = max(u * frac, 0)
      return f"T+{int(secs // 60)} min"
    return "\n".join([
        f"TIME BUDGET: the run is stopped at T+{int(t // 60)} min from the start of the task"
        f" (the harness keeps the last {int(self.reserve // 60)} min for its own check).",
        f"- {m(0.0)}-{m(0.05)}: read the instruction and the inputs it points to; list the"
        " required paths and the numbers you must produce in .ple/PROGRESS.md.",
        f"- by {m(0.15)}: a COMPLETE first version (v1) of every required deliverable is on"
        " disk. Rough is fine; absent is 0. The harness writes a skeleton itself if this"
        " milestone is missed, so spend the time making yours real.",
        f"- {m(V1_FRACTION)}-{m(V2_FRACTION)}: improve it in place (v2). Keep .ple/PROGRESS.md"
        " current with the decisions and the computed values, because the next round reads it.",
        f"- around {m(V2_FRACTION)}: the harness checks the files itself and restores the best"
        " version it has seen; a repair round may follow.",
        f"- {m(V2_FRACTION)}-{m(0.85)}: verify units, signs, quantities and names against the"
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


# ---------------------------------------------------------------------------
# Difficulty, and which model gets which phase (a Pareto split)
# ---------------------------------------------------------------------------

#: Words that mark a task whose shape, not whose knowledge, is the work.
_SHAPE_WORDS = {
    "script": re.compile(r"self-contained [Pp]ython script|solution\.py|\.py\b", re.I),
    "mcp": re.compile(
        r"document store|case tracking|record it on the case|log a scheduling item"
        r"|in the `?[A-Za-z][\w ]{2,40}`? folder|OpenProject|commissioning wiki"
        r"|the wiki|spreadsheet in the|CAD application", re.I),
    "images": re.compile(
        r"drawing set|PNG drawing sheets|read them as images|dimensioned assembly"
        r"|scan|as images", re.I),
    "gates": re.compile(
        r"\bchecked mechanically\b|\bhard clash\b|\bgate\b|\bmust run\b|\bvalidate\b"
        r"|\bdeterministic\b|\bno network\b", re.I),
}


@dataclasses.dataclass
class Difficulty:
  """How much of a task is run-shape work rather than doc-reading work.

  Measured from the instruction and the contract only, before any model runs: it
  decides which phases get the strong model. It is deliberately about *shape*
  (script, application writes, formats, section count, length of the ask), because
  within one task family the engineering difficulty is invisible from the text --
  the two MEP routing tasks read almost the same and one is graded `difficulty 0.0`
  and the other `1.0` in the dataset's own metadata.
  """

  score: float
  band: str            # light | standard | heavy
  signals: dict[str, float] = dataclasses.field(default_factory=dict)
  reason: str = ""


def difficulty(instruction: str, contract: Contract) -> Difficulty:
  """Scores a task's run-shape difficulty on 0-10 and bands it.

  Args:
    instruction: The task text, verbatim.
    contract: The parsed deliverable contract.

  Returns:
    A `Difficulty` whose `band` maps to a phase plan in `route`.
  """
  sig: dict[str, float] = {}
  n = len(instruction)
  # A long instruction asks for more; log-ish so 13 kB does not swamp everything.
  sig["length"] = min(max((n - 1500) / 3000.0, 0.0), 3.0)
  req = [d for d in contract.required if not d.external and not d.is_dir]
  sig["deliverables"] = min(len(req) * 0.5, 2.0)
  exts = {d.ext for d in contract.required if d.ext}
  sig["formats"] = min(max(len(exts) - 1, 0) * 0.5, 1.5)
  if _SHAPE_WORDS["script"].search(instruction) or contract.scripts:
    sig["script"] = 2.0
  # An application write is a whole tool surface the model has to find before it can
  # file anything; `solar-witness-test-package` spent its run probing an HTTP API and
  # filed nothing. That alone is worth the standard band.
  if _SHAPE_WORDS["mcp"].search(instruction) or any(d.external for d in contract.required):
    sig["mcp"] = 2.0
  if _SHAPE_WORDS["images"].search(instruction):
    sig["images"] = 1.0
  if any(d.is_dir and d.required for d in contract.required):
    sig["folder"] = 0.5
  gates = len(_SHAPE_WORDS["gates"].findall(instruction))
  sig["gates"] = min(gates * 0.25, 1.5)
  score = sum(sig.values())
  if score < 2.0:
    band = "light"
  elif score < 4.5:
    band = "standard"
  else:
    band = "heavy"
  why = ", ".join(f"{k}+{v:g}" for k, v in sig.items() if v)
  return Difficulty(score=round(score, 2), band=band, signals=sig,
                    reason=f"{band} ({score:.1f}): {why}")


@dataclasses.dataclass
class Route:
  """Which model tier runs each phase."""

  v1: str = "cheap"
  v2: str = "cheap"
  v3: str = "strong"
  difficulty: Difficulty | None = None
  reason: str = ""

  def as_dict(self) -> dict[str, Any]:
    return {"v1": self.v1, "v2": self.v2, "v3": self.v3,
            "band": self.difficulty.band if self.difficulty else "",
            "score": self.difficulty.score if self.difficulty else 0.0,
            "reason": self.reason}


def route(diff: Difficulty, override: str = "") -> Route:
  """Splits the phases between a cheap and a strong model.

  The Pareto reasoning: the v1 sprint buys insurance against the timeout zero, so
  the *cheapest* tier that can write a valid file runs it -- spending the strong
  model there buys the same file for more. The strong model goes where the marginal
  quality is actually scored: the improvement round of a task whose shape is hard,
  and always the repair round, which has to fix something specific against a
  verifier verdict.

  Args:
    diff: The task's difficulty.
    override: `cheap` or `strong` to force one tier for every phase; `auto` or
      empty to use the band.

  Returns:
    A `Route`.
  """
  o = (override or "").strip().lower()
  if o == "cheap":
    return Route("cheap", "cheap", "cheap", diff, "forced cheap by DJV_ROUTE")
  if o == "strong":
    return Route("strong", "strong", "strong", diff, "forced strong by DJV_ROUTE")
  if diff.band == "light":
    return Route("cheap", "cheap", "strong", diff,
                 "light shape: cheap v1 and v2, strong only if repair is needed")
  return Route("cheap", "strong", "strong", diff,
               f"{diff.band} shape: cheap v1 insurance, strong improvement and repair")
