#!/usr/bin/env python3
# Copyright © Advanced Micro Devices, Inc., or its affiliates.
#
# SPDX-License-Identifier: MIT

"""Prove the desktop harness fails the way it claims to.

A green end-to-end suite says nothing until its failure path has run. This
drives `tests/e2e/wdio.selftest.conf.ts`, whose single spec fails against a
healthy app on purpose, and then asserts the three properties the real suite
leans on:

1. **The run stays red.** `specFileRetries` is turned *up* for this config. If
   a bounded retry could turn a repeated functional failure green, every flake
   allowance in CI would be hiding regressions instead of tolerating noise.
2. **The bound is a number, not a claim.** The spec appends one line per
   attempt, so the retry count is measured rather than trusted. Exactly
   `1 + RETRY_BOUND` attempts must happen: fewer means retries did not run at
   all, more means the bound leaks.
3. **The artifacts survive.** A failed desktop test that leaves nothing behind
   cannot be diagnosed from a CI log. A screenshot, the page source, the
   failure text, the stand-in CLI's journal, and the driver logs must all be
   in a deterministic directory — and none of them may carry a sentinel
   marker, which `fresh_user_smoke.py --verify --scan` re-checks separately.

Run it from the repository root: `npm run test:e2e:fixture`.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

import fresh_user_smoke as smoke

REPO = Path(__file__).resolve().parent.parent
CONFIG = "tests/e2e/wdio.selftest.conf.ts"
#: New every time, so another run's directory is hardly ever in the way.
RUN_ID = f"selftest-{secrets.token_hex(4)}"

#: Mirrors `RETRY_BOUND` in `tests/e2e/wdio.selftest.conf.ts`. Restated here
#: rather than parsed out of TypeScript: a check that reads its expectation
#: from the thing under test can never fail.
RETRY_BOUND = 2
EXPECTED_ATTEMPTS = 1 + RETRY_BOUND

#: What a failed desktop test must leave behind.
REQUIRED_ARTIFACTS = (
    "screenshot.png",
    "page-source.html",
    "failure.txt",
    "browser-log.json",
    "fixture-journal.jsonl",
    "tauri-driver.log",
)

#: `onComplete` in `tests/e2e/wdio.conf.ts` writes this only after
#: `fresh_user_smoke.py --verify` passed, which includes putting the real
#: Windows login item back. The exit code cannot tell: this run is always red.
ISOLATION_PROOF = "isolation-verify.txt"

SENTINEL = re.compile(r"ROCM-E2E-SENTINEL-[0-9a-f]+")


class Report:
    """One line per check, and a non-zero exit if any of them failed."""

    def __init__(self) -> None:
        self.failures: list[str] = []

    def ok(self, message: str) -> None:
        print(f"  ok    {message}")

    def note(self, message: str) -> None:
        print(f"  note  {message}")

    def fail(self, message: str) -> None:
        print(f"  FAIL  {message}")
        self.failures.append(message)

    def check(self, condition: bool, message: str) -> bool:
        if condition:
            self.ok(message)
        else:
            self.fail(message)
        return condition

    def finish(self) -> int:
        if self.failures:
            print(f"{len(self.failures)} violation(s)")
            return 1
        print("harness failure path behaves as designed")
        return 0


def run_suite(report: Report) -> tuple[int, str]:
    """Run the always-failing spec and hand back its exit code and output."""
    env = dict(os.environ)
    env["ROCM_E2E_RUN_ID"] = RUN_ID
    # The run is this process's, not wdio's, so that no other run can take the
    # directory until this one has judged and cleared it.
    env["ROCM_E2E_OWNER"] = str(os.getpid())
    # `tauri build` and friends set CI=1, which the Tauri CLI rejects; nothing
    # here needs it, and inheriting it only creates a confusing failure.
    env.pop("CI", None)
    # Windows ships npx as a batch file, which CreateProcess only finds by its
    # full name.
    npx = "npx.cmd" if os.name == "nt" else "npx"
    completed = subprocess.run(
        [npx, "wdio", "run", CONFIG],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    output = completed.stdout + completed.stderr
    report.note(f"wdio exited {completed.returncode}")
    return completed.returncode, output


def count_attempts(root: Path) -> int:
    log = root / "attempts.log"
    if not log.is_file():
        return 0
    return len([line for line in log.read_text().splitlines() if line.strip()])


def artifact_dirs(root: Path) -> list[Path]:
    artifacts = root / "artifacts"
    if not artifacts.is_dir():
        return []
    return sorted(path for path in artifacts.iterdir() if path.is_dir())


def check_outcome(report: Report, root: Path, code: int) -> int:
    """Judge the intentionally failing run; returns the attempts it made."""
    report.check(code != 0, "a repeated functional failure is still a failure after every retry")
    attempts = count_attempts(root)
    report.check(
        attempts == EXPECTED_ATTEMPTS,
        f"the spec ran {attempts} time(s); the bound allows exactly {EXPECTED_ATTEMPTS}",
    )
    report.check((root / ISOLATION_PROOF).is_file(), "isolation was verified after the failing run")
    return attempts


def check_artifacts(report: Report, root: Path) -> None:
    dirs = artifact_dirs(root)
    if not report.check(bool(dirs), f"a failure artifact directory exists under {root / 'artifacts'}"):
        return
    report.note(f"artifact directory: {dirs[0].relative_to(REPO)}")
    present = {path.name for path in dirs[0].iterdir()}
    report.note("retained: " + ", ".join(sorted(present)))
    for name in REQUIRED_ARTIFACTS:
        report.check(name in present, f"retained {name}")
    screenshot = dirs[0] / "screenshot.png"
    if screenshot.is_file():
        report.check(
            screenshot.stat().st_size > 1024,
            f"the screenshot has real pixels ({screenshot.stat().st_size} bytes)",
        )
    leaked = [
        path.name
        for path in dirs[0].rglob("*")
        if path.is_file() and _has_marker(path)
    ]
    report.check(not leaked, f"no sentinel marker survived sanitisation (checked {len(present)} file(s))")
    if leaked:
        report.note("leaked in: " + ", ".join(leaked))


def _has_marker(path: Path) -> bool:
    try:
        blob = path.read_bytes()
    except OSError:
        return False
    if b"\0" in blob[:8192]:
        return False
    return bool(SENTINEL.search(blob.decode("utf-8", "replace")))


def self_test(report: Report) -> int:
    """Exercise this script's own reasoning with no wdio and no app."""
    print("e2e self-test (dry)")
    cases = [
        ("a red run with the bound reached is correct", 1, EXPECTED_ATTEMPTS, True, True),
        ("a green run means retries hid the failure", 0, EXPECTED_ATTEMPTS, True, False),
        ("too few attempts means retries never ran", 1, 1, True, False),
        ("too many attempts means the bound leaks", 1, EXPECTED_ATTEMPTS + 1, True, False),
        ("a red run whose isolation check failed", 1, EXPECTED_ATTEMPTS, False, False),
    ]
    for label, code, attempts, isolated, expected in cases:
        outcome = Report()
        with tempfile.TemporaryDirectory() as name, contextlib.redirect_stdout(io.StringIO()):
            root = Path(name)
            (root / "attempts.log").write_text("attempt\n" * attempts)
            if isolated:
                (root / "isolation-verify.txt").write_text("isolation held\n")
            check_outcome(outcome, root, code)
        verdict = not outcome.failures
        report.check(verdict == expected, f"{label}: {'accepted' if verdict else 'rejected'}")
    # Every run here has the same id. Each case says which of them got hold of
    # the directory, whether this script passed, and whose files it left behind.
    for label, runs, expected in (
        ("a passing run clears its own directory", ["own"], (["own"], True, None)),
        (
            "another run cannot take the directory between wdio's exit and the verdict",
            ["own", "other"],
            (["own"], True, None),
        ),
        (
            "a finished run that came first is neither this run's proof nor cleared",
            ["other"],
            (["other"], False, "other"),
        ),
        (
            "a live run that came first is neither this run's proof nor cleared",
            ["live", "own"],
            (["live"], False, "live"),
        ),
    ):
        actual = directory_after_main(runs)
        report.check(actual == expected, f"{label}: {actual}")
    report.check(
        SENTINEL.search("x ROCM-E2E-SENTINEL-0123abcd y") is not None,
        "the sentinel pattern matches a real marker",
    )
    report.check(
        SENTINEL.search("nothing here") is None,
        "the sentinel pattern does not match ordinary text",
    )
    return report.finish()


def directory_after_main(runs: list[str]) -> tuple[list[str], bool, str | None]:
    """What `main` makes of its run directory after `runs` have wanted it.

    Each run is a wdio process that prepares the directory the way `harness.ts`
    does, leaves everything a passing run leaves, and exits. Only "own" was
    started by this script, and only "live" does not exit.
    """
    with (
        tempfile.TemporaryDirectory() as name,
        smoke.synthetic_login_item(Path(name) / "profile") as live,
    ):
        root = Path(name).resolve() / "test-results" / "e2e" / RUN_ID
        entered: list[str] = []
        left: dict[Path, bytes] = {}

        def held() -> dict[Path, bytes]:
            return {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}

        def run(who: str, pid: int, parent: int, owner: int) -> None:
            live[pid] = 2, parent
            try:
                with mock.patch.object(os, "getpid", return_value=pid):
                    smoke.prepare(root / "state", smoke.Report(), [], owner=owner, run_dir=root)
            except smoke.HarnessError:
                return
            finally:
                if who != "live":
                    del live[pid]
            entered.append(who)
            kept = root / "artifacts" / "kept"
            kept.mkdir(parents=True)
            for artifact in REQUIRED_ARTIFACTS:
                (kept / artifact).write_text(who * 2048)
            (root / "attempts.log").write_text("attempt\n" * EXPECTED_ATTEMPTS)
            (root / ISOLATION_PROOF).write_text("isolation held\n")
            left.clear()
            left.update(held())

        def wdio(_command, env, **_kwargs) -> subprocess.CompletedProcess:
            for pid, who in enumerate(runs, start=-len(runs)):
                if who == "own":
                    run(who, pid, os.getpid(), int(env.get("ROCM_E2E_OWNER", pid)))
                else:
                    run(who, pid, 0, pid)
            return subprocess.CompletedProcess([], 1, "", "")

        with (
            mock.patch.dict(globals(), REPO=Path(name).resolve()),
            mock.patch.object(subprocess, "run", wdio),
            mock.patch.object(sys, "argv", ["e2e_selftest.py"]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            passed = main() == 0
        intact = bool(left) and held() == left
        return entered, passed, entered[-1] if intact else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="check this script's own reasoning; runs no browser and no app",
    )
    parser.add_argument(
        "--keep",
        action="store_true",
        help="leave the run directory in place for inspection",
    )
    args = parser.parse_args()

    report = Report()
    if args.self_test:
        return self_test(report)

    root = REPO / "test-results" / "e2e" / RUN_ID
    print(f"e2e harness self-test  (config {CONFIG}, retry bound {RETRY_BOUND}, run {RUN_ID})")
    code, output = run_suite(report)
    attempts = 0
    try:
        owner = smoke.load_manifest(root / "state").get("owner")
    except smoke.HarnessError as error:
        report.fail(f"wdio prepared no run directory: {error}")
    else:
        # wdio may have failed before it got the directory, and then everything
        # in it is another run's, even if that one has finished.
        ours = owner == list(smoke.name_owner(os.getpid()))
        report.check(ours, f"the run directory was prepared for this run (owner {owner})")
    if not report.failures:
        attempts = check_outcome(report, root, code)
        check_artifacts(report, root)

    if report.failures:
        tail = "\n".join(output.splitlines()[-40:])
        print("--- wdio output (tail) ---")
        print(tail)
    elif not args.keep:
        # A failure keeps everything. The claim and its lock stay here too: they
        # protect the directory until this process exits.
        shutil.rmtree(root, ignore_errors=True)
    else:
        report.note(f"kept {root}")

    print(json.dumps({"exit": code, "attempts": attempts}, sort_keys=True))
    return report.finish()


if __name__ == "__main__":
    sys.exit(main())
