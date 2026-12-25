#!/usr/bin/env python3
"""Run a task corpus against one worker and emit verified outcome records.

For each task the runner stubs out the function body, asks an adapter to write
a replacement, restores the file, and runs the corpus's verify command. The
command's exit status is the only thing that decides acceptance — no model,
including the one under test, gets a say in whether its own output passed.

The runner holds no credentials. The `command` adapter shells out to a program
you supply, hands it the task as JSON on stdin, and reads the function body
from stdout. Any CLI that can talk to a model works, and the key stays wherever
you already keep it.

Two built-in adapters exist to prove the harness itself is honest before any
money is spent:

- `oracle` restores the repository's own implementation. Every task must pass.
  If one does not, the harness is broken, not the model.
- `stub` leaves the body unimplemented. Every task must fail. If one passes,
  that task measures nothing and should never have been in the corpus.

Run both before trusting a single real result.
"""

from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass
class Attempt:
    task_id: str
    accepted: bool
    latency_ms: int
    input_tokens: int
    output_tokens: int
    cash_micros: int
    failure_detail: str
    # Who failed. "worker" means the model wrote a body and the tests
    # rejected it — real evidence. "harness" means no body ever reached the
    # repository: the adapter crashed, timed out, or was never found. The
    # tests never ran, so there is nothing to hold against the model, and a
    # harness attempt is reported but never written as an outcome. Same rule
    # the front door applies to empty stdout: plumbing is not performance.
    blame: str = "worker"
    # WHY it failed, when the reason is distinguishable from "the tests said
    # no". Only one value so far: "did_not_parse", meaning the spliced file
    # was not valid Python, so pytest could not import it and reported errors
    # during collection rather than a failing assertion.
    #
    # It is still the worker's failure and still scored — a model that writes
    # unparseable text has failed the task. But a bug in the splice path
    # produces the IDENTICAL symptom, and that has now happened twice: once
    # when the signature-dropping rule decapitated a nested helper, and again
    # when a reply indented its first line three spaces and the rest four.
    # Both times a correct implementation was written into the ledger as a
    # model's failure, and both times it took a saved report to notice,
    # because the ledger keeps WHETHER a task failed and never WHY. Labelling
    # it is what makes the next occurrence auditable instead of invisible.
    failure_kind: str = ""
    # WHAT WAS CHANGED before the tests ran, when anything was. Empty means
    # the body went into the repository exactly as the adapter delivered it,
    # which is the normal case and the one a pass rate can be read from
    # without qualification. "first_line_indent" means the first line's
    # leading whitespace was restored from the base the rest of the body
    # sets; see repair_first_line_indent. A repaired pass is a measurement of
    # the model's logic, not of its whitespace, and it must be possible to
    # ask which passes those were -- so this rides along in the report and in
    # the outcome record, never silently.
    repaired: str = ""


def read_file_at_commit(repo: Path, commit: str, relative_path: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repo), "show", f"{commit}:{relative_path}"],
        capture_output=True,
        text=True,
        check=True,
    )
    return completed.stdout


BACKUP_SUFFIX = ".owi-bench-backup"


def restore_abandoned_splices(repo: Path) -> list[str]:
    """Undo any splice a killed run left behind. Returns what was restored."""
    restored = []
    for backup in sorted(repo.rglob("*" + BACKUP_SUFFIX)):
        target = backup.with_name(backup.name[: -len(BACKUP_SUFFIX)])
        target.write_text(backup.read_text())
        backup.unlink()
        restored.append(str(target.relative_to(repo)))
    return restored


def baseline_or_exit(repo: Path, verify_command: list[str],
                     timeout: int) -> None:
    """Refuse to grade anything against a suite that already fails.

    extract_bench_tasks.py has always refused to extract tasks from a repo
    whose own suite does not pass. The bench did not check, and a dirty
    working tree is indistinguishable, task by task, from a worker that
    cannot code: every task fails, every failure is blamed on the worker,
    and the numbers look like a measurement. That happened -- a leftover
    benchmark stub in capacity.py turned a 12-task round into 1/12 for the
    strongest worker on the roster, with the one pass being the task whose
    own splice happened to overwrite the stub.
    """
    try:
        completed = subprocess.run(
            verify_command, cwd=repo, capture_output=True, text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise SystemExit(
            "the repository's own test suite timed out before any task was "
            "graded; nothing here would be a measurement"
        )
    if completed.returncode != 0:
        raise SystemExit(
            "the repository's own test suite must pass before any task can "
            "be graded against it -- every task would fail and every failure "
            "would be charged to the worker.\n"
            + _tail(completed.stdout + completed.stderr)
            + f"\n\nif a killed run left a splice behind, `git -C {repo} "
            "status` will show it."
        )


def splice(original: str, start_line: int, end_line: int, replacement: str) -> str:
    """Replace an inclusive 1-indexed line range with `replacement`."""
    lines = original.splitlines(keepends=True)
    body = replacement if replacement.endswith("\n") else replacement + "\n"
    return "".join(lines[: start_line - 1] + [body] + lines[end_line:])


def strip_leading_prose(body: str) -> str:
    """Drop a reply's opening sentence when an indented body follows it.

    A second shape, seen twice in one round on 2026-12-23 from sonnet-5:
    line one is prose at column zero -- "No need to run anything further -- I'll
    write the implementation directly based on the stated contract." and "No
    repo files exist in this environment, so I'll write the function body
    directly from the contract." -- and underneath it sits a complete,
    correctly indented body. Spliced whole, the file does not parse, and the
    reported error is from the prose: `invalid character '\u2014' (U+2014)`.
    Both bodies were otherwise fine.

    This is not the same shape as a short first line, which is why it is a
    separate repair rather than a looser version of that one: there the first
    line is code and is put back on the ladder, here it is not code and is
    removed. The earliest capture of the prose shape, in November, had prose
    and NO body under it; that one is unrepairable and must stay so, which
    is exactly what the compile check decides.

    Only lines at column zero before the first indented line go. Returns ""
    when the shape does not match -- nothing indented below, or the body
    already starts indented. As with every repair here, the caller keeps the
    result only if the spliced file then compiles, so a reply that is prose
    all the way down is still an unusable answer.
    """
    lines = body.split("\n")
    first_indented = next(
        (n for n, line in enumerate(lines)
         if line.strip() and line[:1] in " \t"), None)
    if first_indented is None or first_indented == 0:
        return ""
    # Everything above it must be unindented; a blank line is not a problem.
    if any(line.strip() and line[:1] not in " \t"
           for line in lines[first_indented:]):
        pass  # later unindented lines are fine; only the lead is examined
    if not any(line.strip() for line in lines[:first_indented]):
        return ""
    return "\n".join(lines[first_indented:])


def repair_first_line_indent(body: str) -> str:
    """Restore a first line's indent from the base the rest of the body sets.

    Of the eleven parse failures captured between 18 and 25 November, across
    four workers, ten have one shape: the FIRST line carries less leading
    whitespace than the lines below it, those lines are a consistent ladder
    from a base of four, and nothing else in the body is wrong -- putting the
    first line back on that base is enough to make all ten parse. Eight lost
    exactly one space of the four; two lost all four. The eleventh is not an
    indentation failure at all: the model answered in prose ("No repo
    present, so I will write a self-contained...") and no re-indenting can
    help it, which is why this repair is only ever kept when the result
    compiles.

    A model mis-indenting its own code would not do it on line one only, ten
    times out of ten, while laying out every nested block below it correctly;
    losing exactly one space from exactly the first line is not an authoring
    mistake, it is a text-handling artifact. Where the whitespace goes is
    still not visible from here: the earliest point this repository can
    observe a reply is the CLI's `result` field, and the first line is
    already short there. So this repairs the shape the evidence describes
    and does not pretend to explain it -- and every repair is recorded, so a
    pass that rested on one can be found again if the premise turns out
    wrong.

    The intended indent is not guessed: it is the minimum indent of the
    remaining non-blank lines. Returns "" when the shape does not match --
    fewer than two non-blank lines, or a first line already at or past that
    minimum, which is what a genuinely mis-indented body looks like.
    """
    lines = body.split("\n")
    if not lines or not lines[0].strip():
        return ""
    rest = [line for line in lines[1:] if line.strip()]
    if not rest:
        return ""
    base = min(len(line) - len(line.lstrip(" ")) for line in rest)
    first = len(lines[0]) - len(lines[0].lstrip(" "))
    if first >= base:
        return ""
    return "\n".join([" " * base + lines[0].lstrip(" ")] + lines[1:])


def adapter_oracle(task: dict, repo: Path,
                   commit: str) -> tuple[str, dict, str]:
    """Return the repository's own implementation of the body."""
    pristine = read_file_at_commit(repo, commit, task["patch"]["file"])
    lines = pristine.splitlines(keepends=True)
    start, end = task["patch"]["start_line"], task["patch"]["end_line"]
    return "".join(lines[start - 1 : end]), {}, ""


def adapter_stub(task: dict, repo: Path,
                 commit: str) -> tuple[str, dict, str]:
    """Leave the body unimplemented."""
    return task["patch"]["stub"], {}, ""


def adapter_command(
    task: dict, repo: Path, commit: str, command: list[str], timeout: int
) -> tuple[str, dict, str]:
    """Delegate to an external program: task JSON on stdin, body on stdout.

    Usage metrics are optional. If the program writes a final line of JSON to
    stderr with `input_tokens`, `output_tokens`, or `cash_micros`, those are
    recorded; otherwise they stay zero and the outcome is still valid, just
    less informative about cost.
    """
    payload = json.dumps(
        {
            "task_id": task["task_id"],
            "instruction": task["instruction"],
            "signature": task["signature"],
            "docstring": task["docstring"],
            "source_path": task["source_path"],
            "qualified_name": task["qualified_name"],
            "indent": "    ",
        }
    )
    completed = subprocess.run(
        command,
        input=payload,
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=repo,
    )
    usage: dict = {}
    for line in reversed(completed.stderr.strip().splitlines()):
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            usage = parsed
        break
    # The adapter's own stderr was dropped here. "adapter produced no body"
    # is the one failure shape blamed on the HARNESS, so it is the one that
    # most needs a reason, and it was the only shape that carried none --
    # not in the report, not in an artifact, nowhere. One opus-5 task went
    # that way on 2026-12-25 with a zero receipt and 38 seconds on the
    # clock, and there was nothing to read afterwards.
    return completed.stdout, usage, _tail(completed.stderr)


def _counted(usage: dict, field: str) -> int:
    """A receipt field as a count, or zero if it is not one.

    A receipt comes off somebody else's CLI, so every field in it is a claim
    rather than a fact. `int(usage.get(field, 0))` trusted the claim and
    raised on `null` and on `"1,234"` — and it raised from the `Attempt(...)`
    constructor, which sits after `run_task`'s `finally`, outside every
    `except` in the module. The exception therefore left the loop in `main`,
    so a malformed last line of stderr discarded the whole run's report and
    every outcome record in it, after the calls had been made and billed. The
    bench spends real money; it must not be able to throw the receipt away
    over the shape of the receipt.

    A negative is refused for the same reason zero and unknown are kept
    apart: a CLI that writes -1 for "I don't know" must not have that read
    back as money owed to anyone.
    """
    value = usage.get(field)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return int(value) if value >= 0 else 0


def run_task(
    task: dict,
    repo: Path,
    commit: str,
    verify_command: list[str],
    produce_body,
    verify_timeout: int,
) -> Attempt:
    path = repo / task["patch"]["file"]
    original = path.read_text()
    started = time.monotonic()
    usage: dict = {}
    repaired = ""
    try:
        body, usage, said = produce_body(task)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if not body.strip():
            return Attempt(
                task["task_id"], False, elapsed_ms, 0, 0, 0,
                ("adapter produced no body: " + said if said
                 else "adapter produced no body"), blame="harness"
            )
        spliced = splice(
            original,
            task["patch"]["start_line"],
            task["patch"]["end_line"],
            body.rstrip("\n"),
        )
        # The restore below lives in a `finally`, which a SIGKILL does not
        # run. A calibration run killed at its time limit left
        # c_rate_from_current stubbed in the working tree, and the next
        # bench graded every task against a suite that could never pass --
        # twelve confident `blame: worker` verdicts, eleven of them wrong.
        # The backup outlives the process, so the next run can undo it.
        backup = path.with_name(path.name + BACKUP_SUFFIX)
        backup.write_text(original)
        path.write_text(spliced)
        try:
            compile(spliced, str(path), "exec")
        except SyntaxError:
            # Before calling this an unusable answer, try the repairs the
            # evidence supports, each kept only if it makes the file parse.
            # Order matters: the indent repair PUTS A LINE BACK and the prose
            # repair REMOVES one, so the repair that preserves code is tried
            # first and the one that discards a line is the last resort.
            for mend, label in ((repair_first_line_indent, "first_line_indent"),
                                (strip_leading_prose, "leading_prose")):
                mended = mend(body.rstrip("\n"))
                if not mended:
                    continue
                candidate = splice(
                    original,
                    task["patch"]["start_line"],
                    task["patch"]["end_line"],
                    mended,
                )
                try:
                    compile(candidate, str(path), "exec")
                except SyntaxError:
                    continue
                spliced = candidate
                path.write_text(spliced)
                repaired = label
                break
        try:
            compile(spliced, str(path), "exec")
        except SyntaxError as error:
            # Not a wrong answer — an unusable one. Say so in those words,
            # and skip the suite: pytest would only report "errors during
            # collection", which reads like a test result and is not one.
            return Attempt(
                task["task_id"], False,
                int((time.monotonic() - started) * 1000),
                _counted(usage, "input_tokens"),
                _counted(usage, "output_tokens"),
                _counted(usage, "cash_micros"),
                f"spliced file is not valid Python: {error.msg} "
                f"(line {error.lineno})",
                failure_kind="did_not_parse",
            )
        try:
            completed = subprocess.run(
                verify_command,
                cwd=repo,
                capture_output=True,
                text=True,
                timeout=verify_timeout,
            )
            accepted = completed.returncode == 0
            detail = "" if accepted else _tail(completed.stdout + completed.stderr)
        except subprocess.TimeoutExpired:
            accepted, detail = False, "verify command timed out"
    except subprocess.TimeoutExpired:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return Attempt(task["task_id"], False, elapsed_ms, 0, 0, 0,
                       "adapter timed out", blame="harness")
    except OSError as error:
        # The adapter program does not exist, is not executable, or the
        # working tree could not be written. None of that is the model's
        # doing, and crashing here would lose the whole run's report.
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return Attempt(task["task_id"], False, elapsed_ms, 0, 0, 0,
                       f"adapter could not be started: {error}",
                       blame="harness")
    finally:
        # Always restore, so one failed task cannot corrupt the next.
        path.write_text(original)
        backup = path.with_name(path.name + BACKUP_SUFFIX)
        if backup.exists():
            backup.unlink()

    return Attempt(
        task_id=task["task_id"],
        accepted=accepted,
        latency_ms=int((time.monotonic() - started) * 1000),
        input_tokens=_counted(usage, "input_tokens"),
        output_tokens=_counted(usage, "output_tokens"),
        cash_micros=_counted(usage, "cash_micros"),
        failure_detail=detail,
        repaired=repaired,
    )


def _tail(text: str, lines: int = 2) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", required=True, type=Path)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--worker-id", required=True)
    parser.add_argument(
        "--adapter", required=True, choices=["oracle", "stub", "command"]
    )
    parser.add_argument(
        "--command",
        help="Program for the `command` adapter; task JSON on stdin, body on stdout.",
    )
    parser.add_argument("--adapter-timeout", type=int, default=300)
    parser.add_argument("--verify-timeout", type=int, default=600)
    parser.add_argument("--observed-at", required=True)
    parser.add_argument(
        "--outcome-dir",
        type=Path,
        help="Write one PrivateOutcomeRecord JSON per task, for `owi outcome`.",
    )
    parser.add_argument("--report", type=Path)
    arguments = parser.parse_args()

    corpus = json.loads(arguments.corpus.read_text())
    repo = arguments.repo.resolve()
    commit = corpus["commit"]

    if arguments.adapter == "command":
        if not arguments.command:
            parser.error("--command is required for the `command` adapter")
        # shlex, not .split(): the documented invocation nests a quoted
        # argument -- `bench_chat_adapter.py --command 'claude --model X -p'`
        # -- and a whitespace split tears that apart into `'claude`, `--model`
        # and `X`. The adapter then failed argparse, wrote nothing, and every
        # task came back in forty milliseconds as "adapter produced no body".
        # The blame rule held (nothing was recorded against the model) so the
        # damage was a wasted run rather than a corrupted ledger, but a whole
        # benchmark silently measuring nothing is its own kind of failure.
        try:
            command = shlex.split(arguments.command)
        except ValueError as error:
            parser.error(f"--command is not a valid shell command: {error}")
        if not command:
            parser.error("--command is empty")

        def produce(task: dict):
            return adapter_command(
                task, repo, commit, command, arguments.adapter_timeout
            )

    elif arguments.adapter == "oracle":

        def produce(task: dict):
            return adapter_oracle(task, repo, commit)

    else:

        def produce(task: dict):
            return adapter_stub(task, repo, commit)

    recovered = restore_abandoned_splices(repo)
    for name in recovered:
        print(f"restored {name} — a previous run was killed mid-splice")
    baseline_or_exit(repo, corpus["verify_command"], arguments.verify_timeout)

    attempts: list[Attempt] = []
    for index, task in enumerate(corpus["tasks"], start=1):
        attempt = run_task(
            task,
            repo,
            commit,
            corpus["verify_command"],
            produce,
            arguments.verify_timeout,
        )
        attempts.append(attempt)
        mark = ("PASS" if attempt.accepted
                else "FAIL" if attempt.blame == "worker" else "HARNESS")
        detail = f"  {attempt.failure_detail}" if attempt.blame != "worker" else ""
        print(
            f"[{index}/{len(corpus['tasks'])}] {mark} {task['qualified_name']} "
            f"({attempt.latency_ms} ms){detail}",
            file=sys.stderr,
        )

    scored = [a for a in attempts if a.blame == "worker"]
    unscored = [a for a in attempts if a.blame != "worker"]
    accepted = sum(1 for attempt in scored if attempt.accepted)
    report = {
        "corpus_id": corpus["corpus_id"],
        "commit": commit,
        "worker_id": arguments.worker_id,
        "adapter": arguments.adapter,
        "skill_id": corpus["skill_id"],
        "attempted": len(attempts),
        "scored": len(scored),
        "unscored_harness_failures": len(unscored),
        "accepted": accepted,
        "pass_rate": accepted / len(scored) if scored else 0.0,
        # Scored failures whose body never parsed. A number above zero is
        # worth looking at before believing the pass rate: it is the
        # signature a splice bug leaves, and it is also what a model that
        # cannot write valid Python leaves. The reports tell them apart; the
        # pass rate alone cannot.
        "did_not_parse": sum(1 for a in scored
                             if a.failure_kind == "did_not_parse"),
        # Attempts whose body was mended before the tests ran. These are
        # real test results, but they are results about a repaired file, so
        # the count sits next to the pass rate rather than inside it.
        "repaired": sum(1 for a in scored if a.repaired),
        "total_cash_micros": sum(a.cash_micros for a in attempts),
        "attempts": [asdict(a) for a in attempts],
    }
    if arguments.report:
        arguments.report.write_text(json.dumps(report, indent=2) + "\n")

    if arguments.outcome_dir:
        arguments.outcome_dir.mkdir(parents=True, exist_ok=True)
        for attempt in scored:
            slug = attempt.task_id.replace("/", "_").replace(":", "_")
            # The run's own identity belongs in the id. Without it the id was
            # a pure function of (corpus, worker, task), so a worker could be
            # measured on a corpus exactly ONCE: every later run collided with
            # UNIQUE constraint failed and was rejected, one file at a time,
            # while a shell loop reported nothing. That made re-measurement
            # impossible — and re-measurement is the whole point after a
            # harness fix, because the earlier numbers were taken with the
            # broken harness. The ledger stays append-only: a new run is added
            # alongside the old one, never over it.
            record = {
                "event": {
                    "id": f"outcome:{corpus['corpus_id']}:{arguments.worker_id}"
                          f":{slug}@{arguments.observed_at}",
                    "task_id": attempt.task_id,
                    "worker_id": arguments.worker_id,
                    "skill_id": corpus["skill_id"],
                    "accepted": attempt.accepted,
                    # The test suite decided this, not a model reviewing itself.
                    "validation_kind": "deterministic",
                    "actual_cash_micros": attempt.cash_micros,
                    "actual_quota_milliunits": 0,
                    "latency_ms": attempt.latency_ms,
                    "observed_at": arguments.observed_at,
                    **({"metadata": {
                        **({"failure_kind": attempt.failure_kind}
                           if attempt.failure_kind else {}),
                        **({"repaired": attempt.repaired}
                           if attempt.repaired else {}),
                    }} if (attempt.failure_kind or attempt.repaired) else {}),
                }
            }
            (arguments.outcome_dir / f"{slug}.json").write_text(
                json.dumps(record, indent=2) + "\n"
            )

    print(
        f"\n{arguments.worker_id} via {arguments.adapter}: "
        f"{accepted}/{len(scored)} accepted "
        f"({report['pass_rate']:.1%})",
        file=sys.stderr,
    )
    if report["repaired"]:
        print(
            f"{report['repaired']} of these bodies had the first line's "
            f"indent restored before the tests ran; see `repaired` in the "
            f"report for which."
        )
    if report["did_not_parse"]:
        print(
            f"{report['did_not_parse']} of those failures never parsed, so "
            f"the tests never ran on them. Check the splice before reading "
            f"the pass rate as a fact about the model.",
            file=sys.stderr,
        )
    if unscored:
        print(
            f"{len(unscored)} task(s) never reached the tests and were NOT "
            f"recorded — the harness failed, not the model: "
            f"{unscored[0].failure_detail}",
            file=sys.stderr,
        )
        if not scored:
            print("nothing was measured; fix the adapter and run again",
                  file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
