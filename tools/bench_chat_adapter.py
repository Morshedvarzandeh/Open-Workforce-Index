#!/usr/bin/env python3
"""Bridge a chat CLI to run_bench's body-on-stdout contract.

    python3 tools/run_bench.py ... --adapter command \
      --command "python3 tools/bench_chat_adapter.py claude --model <id> -p"

run_bench hands the adapter a task as JSON on stdin and inserts stdout as the
function body, verbatim. A chat CLI is the wrong shape for that twice over:
agentic CLIs try to go visit the repository instead of answering ("I can't
reach the docs from here"), and chat models wrap code in fences and prose.
This shim closes the gap without touching the harness contract:

- the prompt states that NO files exist and everything needed is inline, so
  there is nothing to wander off to;
- the reply is normalised into a bare body: code fences stripped, a repeated
  `def` line dropped, indentation raised to the requested base;
- a cost receipt the wrapped command wrote is relayed on, untouched.

The wrapped command is everything after the script name. It runs from a
neutral temporary directory so an agentic CLI has no repository to inherit.

That last point was missing for eleven benchmark rounds and it cost the loop
its own accounts. `run_bench.py` reads the adapter's final stderr line as a
receipt; this shim captured the wrapped command's stderr and then printed it
only on failure. So a run through `owi-claude-runner` — a runner written
specifically to report what a call cost — produced `total_cash_micros: 0`,
and every outcome record it wrote claimed `actual_cash_micros: 0`. Not
unknown: zero. The one number the benchmark could not afford to get wrong is
the one it silently invented, on the most expensive calls the loop makes,
while `owi-coach` reported spend from the cheap interactive calls alone and
looked complete doing it.

This shim does not interpret the receipt — it relays the last line, if that
line is a JSON object, and lets `run_bench.py` decide what the fields mean.
Parsing it here would make a fifth near-copy of a reader that `owi_runner.py`
already warns about keeping one of.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PROMPT = """You are completing exactly one Python function. There are NO files
and NO repository — everything you need is below. Do not ask questions.

Reply with ONLY the function body: indented Python statements. No `def` line,
no code fences, no explanation before or after.

SIGNATURE:
{signature}

DOCSTRING:
\"\"\"{docstring}\"\"\"

INSTRUCTION:
{instruction}"""


def parses_as_body(body: str) -> bool:
    """Whether `body` is a syntactically valid function body.

    Parsed, not executed: undefined names and missing imports are fine, an
    indentation that cannot belong to a function is not. The dummy header
    takes any arguments so a body referring to its own parameters still
    parses.
    """
    try:
        compile(f"def _probe(*args, **kwargs):\n{body}", "<body>", "exec")
    except (SyntaxError, ValueError):
        return False
    return True


def extract_body(reply: str, indent: str, name: str = "") -> str:
    # rstrip, never strip: leading whitespace on the first line IS the body's
    # indentation. Removing it made the min-indent shift below see column zero
    # and push every deeper line four spaces further in, breaking the block
    # structure of any reply that was not fenced. Fenced replies already took
    # the rstrip path, so the two shapes of the same answer were normalised
    # differently — one of them wrongly.
    text = reply.rstrip()
    fenced = re.findall(r"```(?:python)?\s*\n(.*?)```", text, re.S)
    if fenced:
        text = max(fenced, key=len).rstrip()
    lines = text.splitlines()
    # Drop a repeated signature: everything through the line that ends the
    # `def ...:` header — but ONLY when the model restated THIS function at
    # column zero.
    #
    # The earlier rule matched any `def` at any indentation, which silently
    # decapitated a nested helper: a body opening with `def _to_float(...)`
    # lost that header and kept its indented block, so the spliced file could
    # not even be imported. Pytest reported "errors during collection", the
    # runner scored it as a failed implementation, and the bench was really
    # measuring which models avoid nested helpers. That is a style, not a
    # capability, and it was being written into the ledger as one.
    for position, line in enumerate(lines):
        stripped = line.lstrip()
        if not stripped.startswith(("def ", "async def ")):
            continue
        if line != stripped:
            break                      # indented: a helper the body needs
        if name and not re.match(rf"(async\s+)?def\s+{re.escape(name)}\s*\(",
                                 stripped):
            break                      # a different function: leave it alone
        for end in range(position, len(lines)):
            if lines[end].rstrip().endswith(":"):
                lines = lines[end + 1:]
                break
        break
    body = [line for line in lines]
    while body and not body[0].strip():
        body.pop(0)
    while body and not body[-1].strip():
        body.pop()
    if not body:
        return ""
    filled = [line for line in body if line.strip()]
    current = min(len(line) - len(line.lstrip()) for line in filled)
    # Re-base the block from whatever indent arrived to the one the splice
    # needs, keeping every line's depth RELATIVE to the shallowest.
    #
    # This used to normalise only when `current` was exactly 0 and pass
    # everything else through untouched, which is an asymmetry with nothing
    # behind it: a reply uniformly indented two spaces, or eight, needs the
    # same treatment as one at column zero, and silently got the opposite.
    #
    # It does NOT rescue a reply that is internally inconsistent — a block
    # whose `if` sits at three spaces and whose closing `return` sits at four
    # does not become valid Python at any base, and pretending otherwise
    # would mean guessing at code the model did not write. That case is now
    # caught and labelled by run_bench instead of being scored blind.
    # Which is why the re-based body is only used if it actually parses.
    # `min()` is not a robust estimate of the base a reply intended: one
    # under-indented line drags every other line with it. sonnet-5 returned
    # this body twice, a week apart, for scalar_or_array:
    #
    #        if hasattr(value, "shape") and value.shape == ():   <- 3
    #            return float(value)                             <- 8
    #        return value                                        <- 4
    #
    # min() reads the base as 3 and pads every line by one, so 3/8/4 became
    # 4/9/5. Still broken, and now broken in OUR arithmetic rather than the
    # model's text, with a reported error line that no longer matches what
    # the model sent. Re-basing earns its place when it produces something
    # that parses; when it does not, the model's own text is the evidence
    # and is handed back untouched.
    drop = max(0, current - len(indent))
    pad = " " * max(0, len(indent) - current)
    rebased = "\n".join((pad + line[drop:]) if line.strip() else ""
                        for line in body)
    if (drop or pad) and not parses_as_body(rebased):
        return "\n".join(line if line.strip() else "" for line in body)
    return rebased


def relay_receipt(stderr: str) -> None:
    """Pass a wrapped command's cost receipt through to our own stderr.

    Only the final line, and only if it is a JSON object: the rest of a CLI's
    stderr is its own business, and forwarding all of it would put eleven
    rounds of warnings in front of whoever is reading the bench. Nothing is
    read out of the object here — a receipt whose fields this shim understood
    would be a receipt this shim could get wrong.
    """
    lines = (stderr or "").strip().splitlines()
    if not lines:
        return
    last = lines[-1].strip()
    if not (last.startswith("{") and last.endswith("}")):
        return
    try:
        if isinstance(json.loads(last), dict):
            sys.stderr.write(last + "\n")
    except json.JSONDecodeError:
        return


# Where a reply that will not parse is kept, so the next investigation reads
# the artifact instead of re-running and hoping.
UNUSABLE_DIR = Path(os.environ.get("OWI_BENCH_UNUSABLE")
                    or Path(tempfile.gettempdir()) / "owi-unusable-bodies")


def free_path(stem: str, suffix: str = ".json") -> Path:
    """A path in UNUSABLE_DIR that is not already taken.

    The name was a UTC timestamp to the second plus the qualified name, and
    two artifacts for the same task inside one second therefore collided --
    the second silently overwrote the first. Proved on the two no-body paths,
    which both fired within the same second of a probe and left one file
    where there should have been two. The failure this evidence exists to
    diagnose is a misconfigured adapter returning in forty milliseconds, over
    and over, so same-second collisions are the normal case for it, not a
    corner.
    """
    candidate = UNUSABLE_DIR / f"{stem}{suffix}"
    serial = 2
    while candidate.exists():
        candidate = UNUSABLE_DIR / f"{stem}-{serial}{suffix}"
        serial += 1
    return candidate


def keep_if_unusable(reply: str, body: str, task: dict) -> None:
    """Save the raw reply when the body extracted from it is not valid Python.

    Every did_not_parse outcome in the ledger belongs to one worker --
    sonnet-5, two per round across four rounds, none from the other three.
    That is a strong enough signal to want the actual text, and twice now
    the only way to look was to re-run the task and hope the model repeated
    itself. Both times it did not: the reply came back clean and the
    question stayed open.

    So the artifact is kept at the moment it happens, which costs nothing
    and needs no second call. It holds the raw reply and the body derived
    from it, because the interesting question is which of the two is at
    fault -- a malformed reply is the worker's, a malformed body from a
    well-formed reply is this shim's.
    """
    if parses_as_body(body):
        return
    try:
        UNUSABLE_DIR.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
        name = re.sub(r"[^A-Za-z0-9_.-]", "_",
                      str(task.get("qualified_name") or "body"))
        path = free_path(f"{stamp}-{name}")
        path.write_text(json.dumps({
            "task_id": task.get("task_id"),
            "qualified_name": task.get("qualified_name"),
            "raw_reply": reply,
            "extracted_body": body,
            "raw_reply_parses": parses_as_body(reply),
        }, indent=2), encoding="utf-8")
        sys.stderr.write(f"adapter: body does not parse; reply kept at {path}\n")
    except OSError as error:
        # Never fail a measured call over bookkeeping.
        sys.stderr.write(f"adapter: could not keep unusable reply: {error}\n")


def keep_silence(reply: str, said: str, code: int, task: dict) -> None:
    """Save what came back when no body could be made of it.

    keep_if_unusable only runs once a body HAS been extracted, so the two
    paths that produce none kept nothing: a non-zero exit from the CLI, and a
    reply that yielded an empty body. That is the shape run_bench blames on
    the harness -- "adapter produced no body" -- so it is the shape that most
    needs a reason, and it was the only one with no artifact, no stderr in
    the report, and the raw reply thrown away while it sat in a local
    variable. One opus-5 task went that way on 2026-12-25 with a zero
    receipt, 38 seconds on the clock, and nothing left to read.
    """
    try:
        UNUSABLE_DIR.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
        name = re.sub(r"[^A-Za-z0-9_.-]", "_",
                      str(task.get("qualified_name") or "silence"))
        path = free_path(f"{stamp}-{name}-nobody")
        path.write_text(json.dumps({
            "task_id": task.get("task_id"),
            "qualified_name": task.get("qualified_name"),
            "returncode": code,
            "raw_reply": reply,
            "stderr_tail": said[-4000:],
            "reply_length": len(reply),
        }, indent=2), encoding="utf-8")
        sys.stderr.write(f"adapter: no body; reply kept at {path}\n")
    except OSError as error:
        # Never fail a measured call over bookkeeping.
        sys.stderr.write(f"adapter: could not keep the silence: {error}\n")


def main() -> int:
    command = sys.argv[1:]
    if not command:
        print("usage: bench_chat_adapter.py <command...>", file=sys.stderr)
        return 2
    # The command is positional, and getting that wrong is easy to do and
    # expensive to diagnose: passing `--command 'claude ...'` made subprocess
    # try to execute a file literally named `--command`, and the resulting
    # FileNotFoundError said nothing about the real mistake. Eleven benchmark
    # tasks came back in forty milliseconds each as "adapter produced no
    # body". The blame rule held -- nothing was recorded against the model --
    # but a whole run measured nothing.
    if command[0].startswith("-"):
        print(f"bench_chat_adapter.py takes the command positionally, not as "
              f"a flag.\n  got:      {' '.join(command)}\n"
              f"  meant:    {' '.join(command).replace('--command ', '', 1)}",
              file=sys.stderr)
        return 2
    task = json.load(sys.stdin)
    prompt = PROMPT.format(signature=task["signature"],
                           docstring=task["docstring"],
                           instruction=task["instruction"])
    with tempfile.TemporaryDirectory() as neutral:
        completed = subprocess.run(command, input=prompt, text=True,
                                   capture_output=True, cwd=neutral)
    if completed.returncode != 0:
        keep_silence(completed.stdout, completed.stderr,
                     completed.returncode, task)
        sys.stderr.write(completed.stderr[-1000:])
        return completed.returncode
    relay_receipt(completed.stderr)
    body = extract_body(completed.stdout, task.get("indent") or "    ",
                        task.get("qualified_name", ""))
    if not body:
        keep_silence(completed.stdout, completed.stderr, 0, task)
        sys.stderr.write("adapter: reply contained no usable body\n")
        return 1
    keep_if_unusable(completed.stdout, body, task)
    print(body)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
