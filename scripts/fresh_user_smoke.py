#!/usr/bin/env python3
# Copyright © Advanced Micro Devices, Inc., or its affiliates.
#
# SPDX-License-Identifier: MIT
"""Prove an e2e run never reads or writes the real user's state.

Desktop test isolation is a pile of environment variables, and environment
variables fail silently. Miss `XDG_STATE_HOME` and the app writes to the
developer's real `~/.local/state`; the test still passes, the next test picks
up state it did not create, and the suite is green until it runs on a machine
that has never launched the app -- or until it eats somebody's real config.
Nothing in a passing test log distinguishes "isolated" from "happened to
work".

So this script does not assert that the variables are set. It plants a
tripwire file with a unique, greppable marker in each real location the app or
CLI would touch if isolation leaked, records the exact bytes and mtime of
each, runs the app under the isolated root, then proves afterwards that every
tripwire is byte-identical, that no real directory came into existence, and
that no marker token ever appeared inside the sandbox or the test artifacts.
A directory that was absent before and is absent after is the strongest
evidence available that nothing leaked.

It is also the single definition of the isolation environment: the
WebdriverIO harness and CI both read `--emit-env`/`--prepare` rather than
spelling the variables out again, so there is one place to add the next one.

The app is launched on a session bus of its own. Sharing the developer's is
what a fresh user never does, and doing it anyway -- a live desktop's bus
reached with `HOME` pointing at a scratch root -- segfaults the release
binary about 1.5s in.

Usage:
    python3 scripts/fresh_user_smoke.py                      # full smoke
    python3 scripts/fresh_user_smoke.py --real-gpu-read-only # real CLI + GPU, state untouched
    python3 scripts/fresh_user_smoke.py --emit-env /tmp/iso
    python3 scripts/fresh_user_smoke.py --prepare /tmp/iso --owner $$    # PowerShell: $PID
    python3 scripts/fresh_user_smoke.py --verify /tmp/iso --scan test-results/e2e
    python3 scripts/fresh_user_smoke.py --verify /tmp/iso --allow-unused
    python3 scripts/fresh_user_smoke.py --self-test
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import ctypes
import hashlib
import importlib.util
import itertools
import json
import math
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path
from unittest import mock

try:
    import msvcrt
    import winreg
except ImportError:  # not Windows: the login item is a file under the isolated HOME
    import fcntl

    msvcrt = winreg = None

APP_ROOT = Path(__file__).resolve().parent.parent

# The bundle identifier from src-tauri/tauri.conf.json. Tauri derives
# `app_data_dir()` from it, so `~/.local/share/com.mikeroysoft.rocm-app` is
# the directory a leaking app actually creates -- the plain `rocm-app` name is
# watched too because the CLI and the packaging scripts use it.
APP_IDENTIFIER = "com.mikeroysoft.rocm-app"
STATE_DIR_NAMES = ("rocm", "rocm-app", APP_IDENTIFIER)

SENTINEL_NAME = "SUPERGOAL-E2E-SENTINEL.txt"
MARKER_PREFIX = "ROCM-E2E-SENTINEL-"
MARKER_RE = re.compile(MARKER_PREFIX + r"[0-9a-f]{16}")

# Where the manifest lives inside the prepared root. `--verify` reads it back,
# and the leak scan must skip it: it is the one file that legitimately holds
# every marker token.
MANIFEST_NAME = "isolation.json"

# The Windows login item, which no variable below can isolate: `HKCU` belongs to
# the logged-on user, and a release build registers itself on launch. These are
# the two values the autostart plugin writes, both named after the product.
LOGIN_ITEM_NAME = "rocm-app"
LOGIN_ITEM_KEYS = (
    r"Software\Microsoft\Windows\CurrentVersion\Run",
    r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run",
)
# What the plugin writes to the second one; the first gets the app's own path.
LOGIN_ITEM_ENABLED = (b"\x02" + bytes(11), 3)  # 3 is REG_BINARY
# How long another run's lock, or an app that is closing, gets to let go.
RELEASE_SECONDS = 10.0

# Every variable that has to point inside the scratch root, and the
# subdirectory each one gets. `HOME`/`USERPROFILE` share a directory on
# purpose -- they are the same concept under two names, and a test that writes
# through one must see it through the other. `APPDATA`/`LOCALAPPDATA` sit where
# a real profile has them because Windows known folders are resolved from
# `USERPROFILE`, not from those variables, and only if the directory exists.
# Adding a variable here is the only edit needed to isolate it everywhere.
ENV_LAYOUT = {
    "HOME": "home",
    "USERPROFILE": "home",
    "XDG_CONFIG_HOME": "xdg-config",
    "XDG_DATA_HOME": "xdg-data",
    "XDG_CACHE_HOME": "xdg-cache",
    "XDG_STATE_HOME": "xdg-state",
    "ROCM_CLI_CONFIG_DIR": "cli-config",
    "ROCM_CLI_DATA_DIR": "cli-data",
    "ROCM_CLI_CACHE_DIR": "cli-cache",
    "APPDATA": "home/AppData/Roaming",
    "LOCALAPPDATA": "home/AppData/Local",
}

# Read-and-search cap. Anything larger is a build output or a recording, not
# something a marker string plausibly hides in, and reading it would turn the
# scan into the slowest part of the suite.
MAX_SCAN_BYTES = 8 << 20
NUL_SNIFF_BYTES = 8192

# Without the suffix the binary is "not built" on Windows, and the smoke skips
# with exit 0 instead of launching anything.
EXE = ".exe" if os.name == "nt" else ""
DEFAULT_APP = APP_ROOT / "src-tauri" / "target" / "release" / f"rocm-app{EXE}"
DEFAULT_FIXTURE_CLI = APP_ROOT / "src-tauri" / "target" / "release" / f"rocm-fixture-cli{EXE}"


def default_real_cli() -> Path:
    """The real staged CLI `npm run stage` writes, whatever the host triple.

    `rocm-*` cannot match the daemon (`rocmd-*` has a `d` where the glob wants
    a `-`), so the first hit is the CLI itself.
    """
    binaries = APP_ROOT / "src-tauri" / "binaries"
    for path in sorted(binaries.glob("rocm-*")):
        if path.is_file():
            return path
    return binaries / "rocm-x86_64-unknown-linux-gnu"


class SmokeSkipped(Exception):
    """The smoke run cannot happen here. The message says exactly why.

    Distinct from a failure on purpose: no built binary and no display are
    facts about the host, and CI runs this in a job that may legitimately have
    neither.
    """


class HarnessError(RuntimeError):
    """The harness itself could not proceed (missing manifest, bad JSON)."""


@dataclass
class Report:
    """Accumulated findings. Checks record and continue rather than raising.

    One leak usually implies several -- a missed variable shows up in every
    directory that variable governs -- and a run that stops at the first one
    hides the pattern that names the cause.
    """

    lines: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)

    def head(self, text: str) -> None:
        self.lines.append(text)

    def ok(self, text: str) -> None:
        self.lines.append(f"  ok    {text}")

    def note(self, text: str) -> None:
        self.lines.append(f"  note  {text}")

    def fail(self, text: str) -> None:
        self.lines.append(f"  FAIL  {text}")
        self.failures.append(text)

    def emit(self, stream=sys.stdout) -> None:
        stream.write("\n".join(self.lines) + "\n")
        stream.flush()


# --------------------------------------------------------------------------
# The isolation environment
# --------------------------------------------------------------------------


def isolation_env(root: Path) -> dict[str, str]:
    """The full variable set, every value absolute and under `root`."""
    base = root.resolve()
    return {name: str(base / sub) for name, sub in ENV_LAYOUT.items()}


def env_dirs(root: Path) -> list[Path]:
    """The directories the variables name, deduplicated, in a stable order."""
    base = root.resolve()
    return [base / sub for sub in dict.fromkeys(ENV_LAYOUT.values())]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def non_empty(path: Path) -> bool:
    if not path.is_dir():
        return False
    with os.scandir(path) as entries:
        return any(True for _ in entries)


def _tmp_base() -> str:
    return "/tmp" if Path("/tmp").is_dir() else tempfile.gettempdir()


# --------------------------------------------------------------------------
# Sentinels
# --------------------------------------------------------------------------


def real_user_dirs() -> list[Path]:
    """Every real location the app or CLI would touch if isolation leaked.

    Resolved from the *ambient* environment, which is the whole point: if the
    caller has already exported an isolated `XDG_CONFIG_HOME`, the sentinels
    would be planted inside the sandbox and prove nothing. `--prepare` is
    therefore documented as running outside isolation, and the prepared root
    is excluded below as a cheap guard against the nested case.
    """
    home = Path.home()
    bases = [
        Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config"),
        Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share"),
        Path(os.environ.get("XDG_CACHE_HOME") or home / ".cache"),
    ]
    bases += [Path(v) for v in (os.environ.get("APPDATA"), os.environ.get("LOCALAPPDATA")) if v]
    candidates = [base / name for base in bases for name in STATE_DIR_NAMES]
    return list(dict.fromkeys(candidates))


def existing_marker(path: Path) -> str:
    """The marker already in a sentinel, or "" if the file is not one of ours.

    A pre-existing file is never rewritten. A repeat run reuses its marker so
    two runs stay comparable, and a stranger's file that happens to share the
    name is hashed and watched but contributes no token to the leak scan.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""
    found = MARKER_RE.search(text)
    return found.group(0) if found else ""


def sentinel_body(marker: str) -> str:
    return (
        f"{marker}\n"
        "Planted by scripts/fresh_user_smoke.py to prove the ROCm App e2e suite\n"
        "never touches real user state. Safe to delete.\n"
    )


def plant_sentinel(directory: Path) -> dict[str, object]:
    """One manifest entry for one real-state directory.

    An absent directory is left absent. Creating `~/.cache/rocm` just to hold
    a tripwire would manufacture the very state this script exists to prove
    nobody manufactured, and it would destroy the strongest signal available:
    a path that did not exist before and does not exist after.
    """
    path = directory / SENTINEL_NAME
    if not directory.is_dir():
        return {"path": str(path), "dir": str(directory), "absent": True}

    created = not path.exists()
    marker = "" if created else existing_marker(path)
    if created:
        marker = MARKER_PREFIX + secrets.token_hex(8)
        path.write_text(sentinel_body(marker), encoding="utf-8")
    stat = path.stat()
    return {
        "path": str(path),
        "dir": str(directory),
        "marker": marker,
        "sha256": sha256_file(path),
        "mtimeNs": stat.st_mtime_ns,
        "created": created,
    }


# --------------------------------------------------------------------------
# Who owns a run
# --------------------------------------------------------------------------


def process_info(pid: int) -> tuple[int, int] | None:
    """When a process started and its parent's pid, or None once it has exited.

    Pids are reused, so only pid and start time together name one process.
    """
    if os.name != "nt":
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        except (FileNotFoundError, ProcessLookupError):
            return None
        fields = stat.rpartition(")")[2].split()  # the name before it may hold anything
        return int(fields[19]), int(fields[1])
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    query_limited_information, invalid_parameter, still_active = 0x1000, 87, 259
    handle = kernel32.OpenProcess(query_limited_information, False, wintypes.DWORD(pid))
    if not handle:
        if ctypes.get_last_error() == invalid_parameter:  # no such process
            return None
        raise ctypes.WinError(ctypes.get_last_error())
    handle = wintypes.HANDLE(handle)
    try:
        code = wintypes.DWORD()
        created, *others = (wintypes.FILETIME() for _ in range(4))
        if not kernel32.GetExitCodeProcess(
            handle, ctypes.byref(code)
        ) or not kernel32.GetProcessTimes(
            handle, ctypes.byref(created), *(ctypes.byref(other) for other in others)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        if code.value != still_active:
            return None
        # PROCESS_BASIC_INFORMATION: six pointer-sized fields, the parent's pid last.
        basic = (ctypes.c_size_t * 6)()
        status = ctypes.WinDLL("ntdll").NtQueryInformationProcess(
            handle, 0, basic, wintypes.ULONG(ctypes.sizeof(basic)), None
        )
        if status:
            raise OSError(f"NtQueryInformationProcess({pid}) failed: {status & 0xFFFFFFFF:#x}")
        return created.dwHighDateTime << 32 | created.dwLowDateTime, basic[5]
    finally:
        kernel32.CloseHandle(handle)


def still_running(owner: tuple[int, int]) -> bool:
    pid, started = owner
    info = process_info(pid)
    return info is not None and info[0] == started


def lineage() -> dict[int, int]:
    """This process and its ancestors, pid to start time.

    Asked of the system, because a pid that a caller names proves nothing.
    """
    found: dict[int, int] = {}
    pid, child_started = os.getpid(), math.inf
    while pid not in found:
        try:
            info = process_info(pid)
        except OSError:  # another account's process
            break
        # A parent that started after its child has exited, and its pid was reused.
        if info is None or info[0] > child_started:
            break
        found[pid] = child_started = info[0]
        pid = info[1]
    return found


def name_owner(pid: int) -> tuple[int, int]:
    """Pid and start time of the process a run belongs to until it exits."""
    started = lineage().get(pid)
    if started is None:
        raise HarnessError(f"process {pid} did not start this one, so it cannot own the run")
    return pid, started


def wait_for(done) -> bool:
    deadline = time.monotonic() + RELEASE_SECONDS
    while not done():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    return True


@contextlib.contextmanager
def file_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab") as handle:

        def locked() -> bool:
            try:
                if msvcrt is None:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                else:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                return False
            return True

        if not wait_for(locked):
            raise HarnessError(f"another run holds {path}")
        try:
            yield
        finally:
            if msvcrt is not None:  # elsewhere closing the file is enough
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def claim_run(run_dir: Path, owner: int) -> tuple[int, int]:
    """Take `run_dir` for the process `owner` until it exits, or refuse.

    The claim is beside the directory, which its new owner is about to empty.
    Returns that owner, pid and start time.
    """
    claim = run_dir.with_name(f"{run_dir.name}.owner")
    with file_lock(run_dir.with_name(f"{run_dir.name}.lock")):
        if claim.exists():
            previous = json.loads(claim.read_text(encoding="utf-8"))
            if still_running(previous):
                raise HarnessError(f"the run in {run_dir} is still going (process {previous[0]})")
        named = name_owner(owner)
        claim.write_text(json.dumps(named), encoding="utf-8")
    return named


# --------------------------------------------------------------------------
# The Windows login item
# --------------------------------------------------------------------------


def user_profile() -> Path:
    """The logged-on user's profile directory, asked of the account.

    `USERPROFILE` may be left over from another scratch root, where the app
    under test can write.
    """
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    userenv = ctypes.WinDLL("userenv", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    token = wintypes.HANDLE()
    token_query = 0x0008
    if not advapi32.OpenProcessToken(
        wintypes.HANDLE(kernel32.GetCurrentProcess()), token_query, ctypes.byref(token)
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        size = wintypes.DWORD(32768)
        path = ctypes.create_unicode_buffer(size.value)
        if not userenv.GetUserProfileDirectoryW(token, path, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        return Path(path.value)
    finally:
        kernel32.CloseHandle(token)


def app_running(base: Path) -> bool:
    """Whether a program staged under `base` may still be running.

    Windows does not open a running program's file for writing.
    """
    for program in (base / "bin").glob("*.exe"):
        try:
            program.open("r+b").close()
        except OSError:
            return True
    return False


def login_item_store() -> Path:
    """Where the real values are while a run is out.

    With the user's own files: the scratch root gets deleted, and what it holds
    must not decide what the registry gets.
    """
    return user_profile() / "AppData" / "Local" / "rocm-app-e2e" / "login-item.txt"


def login_item_lock():
    """Keep two invocations from reading or changing the record at once."""
    return file_lock(login_item_store().with_suffix(".lock"))


def read_login_item(subkey: str) -> tuple[object, int] | None:
    """The registry value and its type, or None when it does not exist."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as key:
            return winreg.QueryValueEx(key, LOGIN_ITEM_NAME)
    except FileNotFoundError:
        return None


def read_login_record() -> dict | None:
    """The last run's record, or None when no run has made one.

    `values` is None once they are back in the registry, so verifying an old
    root again cannot undo a choice the user has made since.
    """
    try:
        text = login_item_store().read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        record = ast.literal_eval(text)
        known = record["values"] is None or set(record["values"]) == set(LOGIN_ITEM_KEYS)
        _pid, _started = record["owner"]
        if known and record["root"] and record["run"]:
            return record
    except (KeyError, SyntaxError, TypeError, ValueError):
        pass
    raise HarnessError(f"{login_item_store()} is not a login item record")


def write_login_record(record: dict) -> None:
    store = login_item_store()
    # Replaced whole: this is the only copy of the user's values.
    partial = store.with_suffix(".partial")
    # A Python literal, because one of the two values is bytes.
    partial.write_text(repr(record), encoding="utf-8")
    os.replace(partial, store)


def require_trusted_store(base: Path) -> None:
    """Refuse a directory that holds the store.

    The app under test could write the store there, and clearing the directory
    would delete the only copy of the user's values.
    """
    store = login_item_store()
    if base in store.resolve().parents:
        raise HarnessError(f"{store} is inside {base}; prepare another directory")


def require_released(record: dict, own: bool = False) -> None:
    """Refuse while the run that made `record` may still change the login item.

    Only the run itself (`own`) may settle it earlier, and not even then with
    its app alive: that could register itself again afterwards.
    """
    if not own and still_running(record["owner"]):
        raise HarnessError(
            f"the run under {record['root']} is still going (process {record['owner'][0]})"
        )
    if not wait_for(lambda: not app_running(Path(record["root"]))):
        raise HarnessError(f"the app under {record['root']} is still running")


def record_login_item(base: Path, report: Report, owner: int) -> str | None:
    """Remember the real login item before the app under test can replace it.

    Returns the id that ties the record to this prepared root. The record
    belongs to the process `owner` until it exits or the values are back.
    """
    if winreg is None:
        return None
    require_trusted_store(base)
    with login_item_lock():
        previous = read_login_record()
        if previous and previous["values"] is not None:
            require_released(previous)
            # That run was killed, and what is registered now may be its scratch copy.
            report.note(f"restoring the login item from an unfinished run: {previous['root']}")
            restore_login_item(previous, report, unfinished=True)
        run = secrets.token_hex(8)
        values = {subkey: read_login_item(subkey) for subkey in LOGIN_ITEM_KEYS}
        write_login_record(
            {"root": str(base), "run": run, "owner": name_owner(owner), "values": values}
        )
    return run


def require_own_changes(record: dict, unfinished: bool) -> None:
    """Refuse to overwrite a login item that the recorded run did not leave.

    A run leaves its staged app registered with `--hidden` and enabled, or, from
    a debug build, no item at all. Any other command is the user's, even one
    under the same root. After an unfinished run a missing item may as well be
    the user's doing, so there it counts as theirs.
    """
    current = {subkey: read_login_item(subkey) for subkey in LOGIN_ITEM_KEYS}
    if current == record["values"]:
        return
    item, approval = (current[subkey] for subkey in LOGIN_ITEM_KEYS)
    if item is None:
        own = not unfinished
    else:
        program, hidden, rest = str(item[0]).rpartition(" --hidden")
        staged = Path(record["root"]) / "bin" / "rocm-app.exe"
        # As paths, because Windows may spell the same one differently.
        own = bool(hidden) and not rest and Path(program).resolve() == staged
    if not own or approval not in (record["values"][LOGIN_ITEM_KEYS[1]], LOGIN_ITEM_ENABLED):
        raise HarnessError(
            f"the login item changed since the run under {record['root']}. Its earlier "
            f"values stay in {login_item_store()}; delete that file to keep the current ones"
        )


def restore_login_item(record: dict, report: Report, unfinished: bool) -> None:
    """Put the recorded values back, and keep them on record until they are."""
    require_own_changes(record, unfinished)
    # The app's path goes last: while it is there, a retry knows whose item it is.
    for subkey in reversed(LOGIN_ITEM_KEYS):
        saved = record["values"][subkey]
        if read_login_item(subkey) == saved:
            continue
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_SET_VALUE
        ) as key:
            if saved is None:
                winreg.DeleteValue(key, LOGIN_ITEM_NAME)
            else:
                value, kind = saved
                winreg.SetValueEx(key, LOGIN_ITEM_NAME, 0, kind, value)
        if read_login_item(subkey) != saved:
            raise HarnessError(f"HKCU\\{subkey} did not keep the restored login item")
        report.ok(f"login item {'removed from' if saved is None else 'restored in'} HKCU\\{subkey}")
    write_login_record({**record, "values": None})


def check_login_item(base: Path, run: object, report: Report) -> None:
    """The real login item is back, or the run fails.

    `run` comes from the scratch root, so it only selects: the values written
    are the ones this script recorded itself. A caller that the recorded owner
    did not start can only settle an unfinished run.
    """
    if winreg is None:
        return
    try:
        require_trusted_store(base)
        with login_item_lock():
            record = read_login_record()
            if record is None or (record["root"], record["run"]) != (str(base), run):
                report.fail(
                    f"login item not checked: {login_item_store()} has no record of this run"
                )
            elif record["values"] is not None:
                pid, started = record["owner"]
                own = lineage().get(pid) == started
                require_released(record, own)
                restore_login_item(record, report, unfinished=not own)
                report.ok("login item is what it was before the run")
    except (HarnessError, OSError) as error:
        report.fail(f"login item not restored: {error}")


# --------------------------------------------------------------------------
# --prepare
# --------------------------------------------------------------------------


def prepare(root: Path, report: Report, user_dirs: list[Path] | None = None,
            owner: int | None = None, run_dir: Path | None = None) -> dict[str, object]:
    """Build the pristine root, plant the tripwires, write the manifest.

    `owner` is the process that lives as long as the run does; this one unless
    told otherwise. `run_dir`, which holds the root, is emptied first, but not
    before this run owns everything that another one could still be using.
    """
    base = root.resolve()
    owner = owner or os.getpid()
    claimed = None
    if run_dir is not None:
        # Compared as written: resolved first, a link between the two would not show.
        written, run_dir = Path(os.path.abspath(root)), Path(os.path.abspath(run_dir))
        if run_dir not in written.parents:
            raise HarnessError(f"{run_dir} does not hold {root}, so it is not this run's to clear")
        inside = written.relative_to(run_dir)
        run_dir = run_dir.parent.resolve() / run_dir.name
        for path in (run_dir, run_dir / inside):
            if path.resolve() != path:
                raise HarnessError(f"{path} leads through a link to {path.resolve()}; remove it")
        if winreg is not None:
            require_trusted_store(run_dir)
        claimed = claim_run(run_dir, owner)

    candidates = real_user_dirs() if user_dirs is None else [Path(p) for p in user_dirs]
    sentinels = []
    for directory in candidates:
        resolved = Path(os.path.abspath(directory))
        if resolved == base or base in resolved.parents:
            report.note(f"skipped sentinel inside the prepared root: {resolved}")
            continue
        sentinels.append(plant_sentinel(resolved))

    planted = [s for s in sentinels if not s.get("absent")]
    absent = [s for s in sentinels if s.get("absent")]
    report.ok(
        f"{len(planted)} sentinel(s) planted or reused, {len(absent)} real path(s) absent"
    )
    for entry in planted:
        if not entry["marker"]:
            report.note(f"pre-existing unmarked file left untouched: {entry['path']}")

    manifest = {
        "root": str(base),
        "env": isolation_env(base),
        "sentinels": sentinels,
        "loginItemRun": record_login_item(base, report, owner),
        # Written once the directory is empty, so what is found beside it is this owner's.
        "owner": claimed,
    }
    try:
        if run_dir is not None and run_dir.exists():
            shutil.rmtree(run_dir)
        for directory in env_dirs(base):
            directory.mkdir(parents=True, exist_ok=True)
        (base / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    except OSError:
        # No manifest, so no `--verify`: give the login item back now.
        check_login_item(base, manifest["loginItemRun"], report)
        raise
    report.ok(f"created {len(env_dirs(base))} isolated directories under {base}")
    return manifest


def load_manifest(root: Path) -> dict[str, object]:
    path = root.resolve() / MANIFEST_NAME
    if not path.is_file():
        raise HarnessError(f"no prepare manifest at {path}; run --prepare {root} first")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise HarnessError(f"{path} is not valid JSON: {error}") from error


# --------------------------------------------------------------------------
# --verify
# --------------------------------------------------------------------------


def check_sentinels(sentinels: list[dict], report: Report) -> None:
    """Every tripwire byte-identical, every absent path still absent."""
    intact = 0
    for entry in sentinels:
        path = Path(str(entry["path"]))
        if entry.get("absent"):
            check_absent(entry, report)
            continue
        if not path.exists():
            report.fail(f"sentinel deleted: {path}")
            continue
        digest = sha256_file(path)
        mtime = path.stat().st_mtime_ns
        if digest != entry["sha256"]:
            report.fail(
                f"sentinel modified: {path} sha256 {digest[:16]}… != recorded "
                f"{str(entry['sha256'])[:16]}…"
            )
            continue
        if mtime != entry["mtimeNs"]:
            report.fail(
                f"sentinel rewritten: {path} mtime_ns {mtime} != recorded {entry['mtimeNs']}"
            )
            continue
        intact += 1
    if intact:
        report.ok(f"{intact} sentinel(s) unchanged in real user state")


def check_absent(entry: dict, report: Report) -> None:
    directory = Path(str(entry["dir"]))
    if not directory.exists():
        report.ok(f"still absent: {directory}")
        return
    contents = sorted(p.name for p in directory.iterdir())[:5] if directory.is_dir() else []
    detail = f" containing {', '.join(contents)}" if contents else ""
    report.fail(f"real user state created: {directory}{detail}")


def scan_for_leaks(
    targets: list[Path], markers: list[str], skip: set[Path], report: Report
) -> None:
    """No marker token anywhere inside the sandbox or the test artifacts.

    A marker in an artifact means something read a real user file and copied
    its contents in -- the read half of a leak, which the byte-for-byte
    sentinel check cannot see because reading changes nothing.
    """
    if not markers:
        report.note("no marked sentinels to scan for")
        return
    scanned = skipped = 0
    for target in targets:
        if not target.exists():
            report.note(f"scan target does not exist: {target}")
            continue
        for path in walk_files(target):
            if path in skip:
                continue
            read, hits = scan_file(path, markers)
            scanned += read
            skipped += not read
            for marker in hits:
                report.fail(f"marker leaked: {marker} appears in {path}")
    report.ok(
        f"scanned {scanned} text file(s) for {len(markers)} marker(s), "
        f"{skipped} binary/oversized file(s) skipped"
    )


def walk_files(target: Path):
    if target.is_file():
        yield target.resolve()
        return
    for parent, _dirs, names in os.walk(target):
        for name in names:
            path = Path(parent) / name
            if not path.is_symlink() and path.is_file():
                yield path.resolve()


def scan_file(path: Path, markers: list[str]) -> tuple[bool, list[str]]:
    """(was it searched, which markers it holds). Binaries are not searched."""
    try:
        if path.stat().st_size > MAX_SCAN_BYTES:
            return False, []
        with path.open("rb") as handle:
            head = handle.read(NUL_SNIFF_BYTES)
            if b"\0" in head:
                return False, []
            body = head + handle.read()
    except OSError:
        return False, []
    text = body.decode("utf-8", errors="ignore")
    if MARKER_PREFIX not in text:
        return True, []
    return True, [marker for marker in markers if marker in text]


def check_usage(root: Path, allow_unused: bool, report: Report) -> None:
    """The isolated roots must have actually been written to.

    Without this, a run in which the app never started looks exactly like a
    perfectly isolated one: no sentinel touched, nothing leaked, nothing
    proved. `--allow-unused` is for callers that only want the leak half --
    a bare `--prepare`/`--verify` pair with no app in between.
    """
    # Files, not entries: `--prepare` itself puts an empty AppData under home.
    used = [d for d in env_dirs(root) if any(p.is_file() for p in d.rglob("*"))]
    if used:
        report.ok(f"isolated roots used: {', '.join(d.name for d in used)}")
    elif allow_unused:
        report.note("isolated roots unused (--allow-unused): nothing ran under them")
    else:
        report.fail(
            f"isolated roots unused: no directory under {root.resolve()} received "
            "anything, so this run proves nothing about isolation"
        )


def verify(root: Path, scans: list[Path], allow_unused: bool, report: Report) -> None:
    base = root.resolve()
    manifest = load_manifest(base)
    sentinels = list(manifest.get("sentinels", []))
    report.head(f"verify {base}")
    check_login_item(base, manifest.get("loginItemRun"), report)
    check_sentinels(sentinels, report)
    markers = [str(s["marker"]) for s in sentinels if s.get("marker")]
    scan_for_leaks(
        [base, *(Path(s) for s in scans)],
        markers,
        {(base / MANIFEST_NAME).resolve()},
        report,
    )
    check_usage(base, allow_unused, report)


# --------------------------------------------------------------------------
# --real-gpu-read-only: the real CLI, the real GPU, and proof that the real
# runtime registry/config/cache never changed.
# --------------------------------------------------------------------------

# Files at or under this size are hashed; larger ones (runtime archives in the
# cache) are compared by size and mtime alone, which any write disturbs.
HASH_CAP_BYTES = 4 << 20


def real_rocm_watch_targets() -> list[Path]:
    """The real registry/config/cache locations, mirrored from rocm-core.

    `AppPaths::discover` (rocm-cli crates/rocm-core/src/lib.rs) resolves
    config/data/cache from the `ROCM_CLI_*` overrides, then `~/.rocm` (cache:
    `~/.rocm/cache`, runtime.rs `default_*_dir`), then redirects data into
    `setup.therock_venv` from config.json with cache at `<venv>/cache`. Both
    the default and the redirected data roots are watched, because the
    registry has lived under the default root across that redirect. Logs and
    engine scratch are deliberately not watched: they are volatile, and they
    are not what "read-only" promises to preserve.
    """
    home = Path.home()
    config_dir = Path(os.environ.get("ROCM_CLI_CONFIG_DIR") or home / ".rocm")
    data_dirs = [Path(os.environ.get("ROCM_CLI_DATA_DIR") or home / ".rocm")]
    cache_dirs = [Path(os.environ.get("ROCM_CLI_CACHE_DIR") or home / ".rocm" / "cache")]
    if not os.environ.get("ROCM_CLI_DATA_DIR"):
        try:
            raw = json.loads((config_dir / "config.json").read_text(encoding="utf-8"))
            venv = str((raw.get("setup") or {}).get("therock_venv") or "").strip()
        except (OSError, ValueError):
            venv = ""
        if venv:
            data_dirs.append(Path(venv))
            if not os.environ.get("ROCM_CLI_CACHE_DIR"):
                cache_dirs.append(Path(venv) / "cache")
    targets = [config_dir / "config.json"]
    for base in data_dirs:
        targets += [base / "runtimes" / "active.json", base / "runtimes" / "registry"]
    targets += cache_dirs
    return list(dict.fromkeys(targets))


def _file_signature(path: Path) -> str:
    try:
        stat = path.lstat()
        signature = f"{stat.st_size}:{stat.st_mtime_ns}"
        if stat.st_size <= HASH_CAP_BYTES and path.is_file():
            signature += ":" + sha256_file(path)
        return signature
    except OSError as error:
        return f"unreadable:{type(error).__name__}"


def state_inventory(targets: list[Path]) -> dict[str, str]:
    """Every watched path's identity, absent paths included.

    An absent target is recorded as such -- a path that did not exist before
    the run must still not exist after it, and a directory that appears reads
    as `changed` rather than vanishing from the comparison.
    """
    entries: dict[str, str] = {}
    for target in targets:
        if not target.exists():
            entries[str(target)] = "absent"
            continue
        if target.is_dir():
            entries[str(target)] = "present"
            for parent, _dirs, names in os.walk(target):
                for name in names:
                    path = Path(parent) / name
                    entries[str(path)] = _file_signature(path)
        else:
            entries[str(target)] = _file_signature(target)
    return entries


def check_state_unchanged(before: dict[str, str], after: dict[str, str],
                          report: Report) -> None:
    """--real-gpu-read-only's core promise: nothing real changed."""
    problems = (
        [f"changed: {p}" for p in sorted(before.keys() & after.keys()) if before[p] != after[p]]
        + [f"created: {p}" for p in sorted(after.keys() - before.keys())]
        + [f"removed: {p}" for p in sorted(before.keys() - after.keys())]
    )
    if problems:
        shown = "; ".join(problems[:10])
        if len(problems) > 10:
            shown += f" … +{len(problems) - 10} more"
        report.fail(f"real runtime state changed during the run — {shown}")
    else:
        files = sum(1 for v in before.values() if v not in ("absent", "present"))
        report.ok(
            f"real registry/config/cache unchanged: {files} file(s) re-checked "
            "byte- or stat-identical"
        )


def check_real_gpu(cli: Path, env: dict[str, str], root: Path, report: Report) -> None:
    """The staged real CLI must see real AMD hardware from inside isolation.

    This is the half that makes `--real-gpu-read-only` mean what it says: the
    snapshot the app consumes names a physical GPU, and it is produced with
    every ROCm root pointed at the sandbox -- so the pre/post inventory also
    polices this very probe.
    """
    try:
        result = subprocess.run(
            [str(cli), "app-snapshot"], env=env, cwd=str(root),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as error:
        report.fail(f"could not run the staged rocm app-snapshot: {error}")
        return
    if result.returncode != 0:
        tail = " | ".join(result.stderr.strip().splitlines()[-3:])
        report.fail(f"rocm app-snapshot exited {result.returncode}: {tail or '(no stderr)'}")
        return
    try:
        snapshot = json.loads(result.stdout)
    except ValueError:
        report.fail("rocm app-snapshot printed no parseable JSON")
        return
    gpu = snapshot.get("gpu") or {}
    name = gpu.get("name") or ""
    target = gpu.get("gfxTarget") or ""
    if not (name or target):
        report.fail("app-snapshot names no GPU; --real-gpu-read-only requires real AMD hardware")
        return
    report.ok(f"real GPU visible under isolation: {name or 'unnamed'} ({target or 'no gfx target'})")


# --------------------------------------------------------------------------
# Display
# --------------------------------------------------------------------------


def free_display(start: int = 99) -> int:
    for number in range(start, start + 32):
        if not Path(f"/tmp/.X11-unix/X{number}").exists() and not Path(f"/tmp/.X{number}-lock").exists():
            return number
    raise SmokeSkipped("no free X display number")


def start_xvfb(number: int, report: Report) -> subprocess.Popen:
    binary = shutil.which("Xvfb")
    proc = subprocess.Popen(
        [binary, f":{number}", "-screen", "0", "1280x900x24", "-nolisten", "tcp"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    socket = Path(f"/tmp/.X11-unix/X{number}")
    lock = Path(f"/tmp/.X{number}-lock")
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if socket.exists() or lock.exists():
            report.ok(f"display: started Xvfb :{number}")
            return proc
        if proc.poll() is not None:
            raise SmokeSkipped(f"Xvfb :{number} exited {proc.returncode}")
        time.sleep(0.1)
    stop_process(proc)
    raise SmokeSkipped(f"Xvfb :{number} never came up")


def ensure_display(env: dict[str, str], xvfb: str, report: Report) -> subprocess.Popen | None:
    """Give `env` a usable display, returning the Xvfb we own (if any)."""
    inherited = env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")
    if inherited:
        report.ok(f"display: inherited {inherited}")
        return None
    if sys.platform == "win32":
        return None
    if xvfb == "never" or not shutil.which("Xvfb"):
        raise SmokeSkipped("no display")
    number = int(xvfb[1:]) if xvfb.startswith(":") else free_display()
    proc = start_xvfb(number, report)
    env["DISPLAY"] = f":{number}"
    env.pop("WAYLAND_DISPLAY", None)
    # webkitgtk negotiates dma-buf with the compositor and hard-fails against
    # a bare Xvfb, taking the whole webview down before the app writes
    # anything. Only forced for the server we started; a real session is left
    # to its own rendering path.
    env["WEBKIT_DISABLE_DMABUF_RENDERER"] = "1"
    env["WEBKIT_DISABLE_COMPOSITING_MODE"] = "1"
    return proc


# --------------------------------------------------------------------------
# The app under isolation
# --------------------------------------------------------------------------


def stop_process(proc: subprocess.Popen | None) -> None:
    """SIGTERM the process group, SIGKILL it five seconds later."""
    if proc is None or proc.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        else:
            proc.terminate()
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            if os.name == "posix":
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            else:
                proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    except (OSError, ProcessLookupError):
        pass


def stage_binaries(root: Path, app: Path, cli: Path, env: dict[str, str],
                   report: Report, fixture: bool = True) -> Path:
    """Copy the app -- and the CLI it must find -- into the sandbox.

    The app resolves its CLI as a sibling of its own executable, so running it
    from `target/release` would hand it the real staged `rocm`. Copying both
    into `<root>/bin` is what makes the sibling lookup land on the one under
    test -- the scripted fixture normally, the real staged CLI under
    `--real-gpu-read-only`.
    """
    if not app.is_file():
        raise SmokeSkipped(f"no built app binary at {app}")
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    staged = bin_dir / DEFAULT_APP.name  # the name `require_own_changes` looks for
    shutil.copy2(app, staged)
    staged.chmod(0o755)

    if cli.is_file():
        sibling = bin_dir / ("rocm.exe" if os.name == "nt" else "rocm")
        shutil.copy2(cli, sibling)
        sibling.chmod(0o755)
        if fixture:
            fixture_dir = root / "fixture"
            fixture_dir.mkdir(parents=True, exist_ok=True)
            env["ROCM_FIXTURE_DIR"] = str(fixture_dir)
            env["ROCM_FIXTURE_JOURNAL"] = str(root / "fixture-journal.jsonl")
            report.ok(f"staged fixture CLI as {sibling}")
        else:
            report.ok(f"staged real CLI as {sibling}")
    else:
        report.note(f"no fixture CLI at {cli}; app will find no sibling rocm")
    return staged


def app_state_dir(root: Path) -> Path:
    """Where Tauri puts this app's own data under the isolated root.

    Watching *this* rather than "any isolated directory got a byte" is the
    difference between proving the app ran and proving GTK did: webkit and
    mesa drop caches into `XDG_CACHE_HOME` within milliseconds of exec, long
    before the app reaches its own setup.
    """
    env = isolation_env(root)
    base = env["APPDATA"] if os.name == "nt" else env["XDG_DATA_HOME"]
    return Path(base) / APP_IDENTIFIER


def log_tail(root: Path, lines: int = 5) -> str:
    try:
        text = (root / "app.log").read_text(errors="ignore")
    except OSError:
        return "(no output captured)"
    return " | ".join(text.strip().splitlines()[-lines:]) or "(no output)"


def report_exit(proc: subprocess.Popen, root: Path, report: Report) -> None:
    """Classify a launch that ended on its own.

    A crash is never a pass. The first version of this harness returned as
    soon as a directory went non-empty and reported success for a build that
    segfaulted a second later -- the state was real, the app was gone, and
    the isolation verdict below it was worthless.
    """
    code = proc.returncode
    if code == 0:
        report.note(f"app exited cleanly before the settle window: {log_tail(root)}")
        return
    report.fail(f"app died under isolation ({describe_exit(code)}): {log_tail(root)}")


def signal_name(number: int) -> str:
    try:
        return signal.Signals(number).name
    except ValueError:
        return f"signal {number}"


def describe_exit(code: int) -> str:
    """Name the signal however the status reaches us.

    A direct child killed by a signal reports a negative returncode, but the
    launch goes through `dbus-run-session`, which converts the same death
    into a shell-style 128+N exit status. Reporting that as a bare
    "exit 139" would throw away the one detail that makes the failure
    diagnosable.
    """
    if code < 0:
        return f"killed by {signal_name(-code)}"
    if code > 128:
        return f"exit {code}, killed by {signal_name(code - 128)}"
    return f"exit {code}"


# How long the app must stay up after creating its own data directory. The
# crash this catches happens ~1.5s in, once the webview finishes loading.
SETTLE_SECONDS = 3.0


def private_bus_prefix(env: dict[str, str], report: Report) -> list[str]:
    """A session bus of our own. A fresh user does not share the dev's.

    Inheriting a live desktop's bus while `HOME` points at a scratch root is
    a configuration no real user is ever in: the app reaches that session's
    portal, keyring and accessibility services with none of the state they
    expect, and the release binary segfaults about 1.5s in. Measured on this
    workstation -- same binary, same isolated root -- that happens on the
    developer's live `:0` and under Xvfb alike, while a private bus runs 25s+
    clean with or without a StatusNotifierWatcher. So the bus is the
    variable, a missing tray host is not, and this is unconditional: the
    inherited bus is exactly the thing a fresh-user run must not keep.
    """
    env.pop("DBUS_SESSION_BUS_ADDRESS", None)
    launcher = shutil.which("dbus-run-session")
    if not launcher:
        report.note("no dbus-run-session on PATH; launching without a private session bus")
        return []
    report.ok("session bus: private (dbus-run-session)")
    return [launcher, "--"]


def launch_app(staged: Path, root: Path, env: dict[str, str],
               prefix: list[str]) -> subprocess.Popen:
    """Start the app hidden. The caller owns the process from here on."""
    with (root / "app.log").open("wb") as log:
        return subprocess.Popen(
            [*prefix, str(staged), "--hidden"],
            cwd=str(root),
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )


def watch_app(proc: subprocess.Popen, root: Path, timeout: float, report: Report) -> None:
    """Wait for the app's own state, then require the app to survive."""
    state = app_state_dir(root)
    deadline = time.monotonic() + timeout
    settle = deadline
    wrote = False
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            report_exit(proc, root, report)
            return
        if not wrote and non_empty(state):
            wrote = True
            settle = min(time.monotonic() + SETTLE_SECONDS, deadline)
            report.ok(f"app created {state.name} under the isolated root")
        if wrote and time.monotonic() >= settle:
            report.ok(f"app still running {SETTLE_SECONDS:.0f}s after writing its state")
            return
        time.sleep(0.25)
    if not wrote:
        report.fail(
            f"app wrote no state to {state} within {timeout:.0f}s: {log_tail(root)}"
        )


def smoke(args: argparse.Namespace) -> int:
    """--prepare, launch under isolation, --verify, tear everything down."""
    report = Report()
    real = args.real_gpu_read_only
    report.head("fresh-user smoke (real GPU, read-only)" if real else "fresh-user smoke")
    root = Path(tempfile.mkdtemp(prefix="rocm-fresh-user-", dir=_tmp_base())).resolve()
    launched = False
    app_proc: subprocess.Popen | None = None
    xvfb_proc: subprocess.Popen | None = None
    manifest: dict[str, object] | None = None
    skipped = ""
    try:
        state_before: dict[str, str] = {}
        cli = args.fixture_cli
        if real:
            cli = default_real_cli()
            if not cli.is_file():
                raise HarnessError(
                    f"--real-gpu-read-only needs the staged CLI at {cli}; "
                    "run `npm run stage` first"
                )
            targets = real_rocm_watch_targets()
            state_before = state_inventory(targets)
            recorded = sum(1 for v in state_before.values() if v not in ("absent", "present"))
            report.ok(
                f"recorded real registry/config/cache: {recorded} file(s) "
                f"under {len(targets)} watched path(s)"
            )
        manifest = prepare(root, report)
        env = dict(os.environ)
        env.update(isolation_env(root))
        staged = stage_binaries(root, args.app, cli, env, report, fixture=not real)
        xvfb_proc = ensure_display(env, args.xvfb, report)
        prefix = private_bus_prefix(env, report)
        launched = True
        app_proc = launch_app(staged, root, env, prefix)
        watch_app(app_proc, root, args.timeout, report)
        stop_process(app_proc)
        if app_proc.poll() is None:
            raise HarnessError("the app did not stop")
        if real:
            check_real_gpu(root / "bin" / ("rocm.exe" if os.name == "nt" else "rocm"),
                           env, root, report)
        verify(root, args.scan, args.allow_unused, report)
        manifest = None  # the login item is settled or reported; the next run may have it
        if real:
            check_state_unchanged(state_before, state_inventory(real_rocm_watch_targets()), report)
    except SmokeSkipped as reason:
        skipped = str(reason)
    except (HarnessError, OSError) as error:
        report.fail(f"harness error: {error}")
    finally:
        # Every process this function started dies here, on every path. A
        # leaked Xvfb outlives the shell that ran the suite and quietly holds
        # the next run's display number.
        stop_process(app_proc)
        stop_process(xvfb_proc)
        # Also here, for a run that never reached `verify`. A live app can still
        # register itself, so then the record waits for the next `--prepare`.
        if launched and (app_proc is None or app_proc.poll() is None):
            unchecked = ", so the login item was not checked" if winreg is not None else ""
            report.fail(f"the app may still be running{unchecked}")
        elif manifest is not None:
            check_login_item(root, manifest["loginItemRun"], report)
        if args.keep:
            report.note(f"kept scratch root {root}")
        else:
            shutil.rmtree(root, ignore_errors=True)

    if skipped:
        report.note(f"skipped: {skipped}")
    else:
        report.head(f"{len(report.failures)} failure(s)" if report.failures else "isolation held")
    report.emit()
    return 1 if report.failures else 0


# --------------------------------------------------------------------------
# Self-test
#
# The checks above are worth their runtime only if they fail when they should.
# Each case below prepares a fresh root against a *synthetic* real-user tree,
# breaks exactly one thing, and requires the report to name that one thing --
# a check that quietly stopped looking would otherwise pass every case.
# --------------------------------------------------------------------------


def synthetic_scenario(tmp: Path, label: str) -> tuple[Path, list[Path], Path]:
    """A sandbox root, a fake real-user tree, and an artifact directory.

    The fake user tree sits outside the root on purpose: sentinels planted
    inside the scanned root would be found by the leak scan itself.
    """
    case = tmp / label
    root = case / "iso"
    user = case / "user"
    artifacts = case / "artifacts"
    artifacts.mkdir(parents=True)
    present = [user / ".config" / "rocm", user / ".local" / "share" / "rocm"]
    for directory in present:
        directory.mkdir(parents=True)
    absent = [user / ".cache" / "rocm", user / ".config" / "rocm-app"]
    return root, present + absent, artifacts


def simulate_app_write(root: Path) -> None:
    target = root / "xdg-data" / APP_IDENTIFIER
    target.mkdir(parents=True, exist_ok=True)
    (target / "state.json").write_text('{"windows":{}}\n', encoding="utf-8")


def self_test() -> int:
    report = Report()
    report.head("self-test")
    failures: list[str] = []

    def expect(label: str, root: Path, scans: list[Path], should_pass: bool,
               contains: str = "", allow_unused: bool = False) -> None:
        result = Report()
        try:
            verify(root, scans, allow_unused, result)
        except HarnessError as error:
            result.fail(str(error))
        passed = not result.failures
        detail = "; ".join(result.failures)
        if passed != should_pass:
            failures.append(label)
            report.fail(f"{label}: expected {'pass' if should_pass else 'failure'} — {detail}")
        elif contains and contains not in detail:
            failures.append(label)
            report.fail(f"{label}: failed for the wrong reason — {detail}")
        else:
            report.ok(f"{label}: {'passed' if passed else 'failed as expected'}")

    def prepared(tmp: Path, label: str) -> tuple[Path, list[dict], Path]:
        root, user_dirs, artifacts = synthetic_scenario(tmp, label)
        manifest = prepare(root, Report(), user_dirs)
        simulate_app_write(root)
        return root, list(manifest["sentinels"]), artifacts

    with (
        tempfile.TemporaryDirectory(prefix="rocm-fresh-user-selftest-", dir=_tmp_base()) as name,
        synthetic_login_item(Path(name) / "profile") as live,
    ):
        tmp = Path(name).resolve()

        root, _sentinels, artifacts = prepared(tmp, "clean")
        expect("clean run", root, [artifacts], True)

        # Content changed, mtime restored: this is the case a mtime-only check
        # sails straight past, and it is the realistic one -- a restore from
        # backup or an editor that preserves timestamps.
        root, sentinels, artifacts = prepared(tmp, "modified")
        entry = next(s for s in sentinels if not s.get("absent"))
        victim = Path(str(entry["path"]))
        victim.write_text("tampered\n", encoding="utf-8")
        os.utime(victim, ns=(int(entry["mtimeNs"]), int(entry["mtimeNs"])))
        expect("sentinel contents modified", root, [artifacts], False,
               f"sentinel modified: {victim}")

        # The mirror image: identical bytes, new mtime. Something rewrote the
        # file with what it already held, which is still a write to real state.
        root, sentinels, artifacts = prepared(tmp, "rewritten")
        entry = next(s for s in sentinels if not s.get("absent"))
        victim = Path(str(entry["path"]))
        bumped = int(entry["mtimeNs"]) + 1_000_000_000
        os.utime(victim, ns=(bumped, bumped))
        expect("sentinel rewritten with identical bytes", root, [artifacts], False,
               f"sentinel rewritten: {victim}")

        root, sentinels, artifacts = prepared(tmp, "created")
        gone = Path(str(next(s for s in sentinels if s.get("absent"))["dir"]))
        gone.mkdir(parents=True)
        (gone / "config.json").write_text("{}\n", encoding="utf-8")
        expect("absent real path created during the run", root, [artifacts], False, str(gone))

        root, sentinels, artifacts = prepared(tmp, "leaked")
        marker = next(str(s["marker"]) for s in sentinels if s.get("marker"))
        leak = artifacts / "spec-console.log"
        leak.write_text(f"read user file containing {marker}\n", encoding="utf-8")
        expect("marker leaked into a scanned artifact", root, [artifacts], False, str(leak))

        root, sentinels, artifacts = prepared(tmp, "binary")
        marker = next(str(s["marker"]) for s in sentinels if s.get("marker"))
        (artifacts / "screenshot.png").write_bytes(
            b"\x89PNG\r\n\x1a\n\x00\x00" + marker.encode() + b"\x00" * 32
        )
        expect("marker inside a binary ignored by the NUL sniff", root, [artifacts], True)

        root, user_dirs, artifacts = synthetic_scenario(tmp, "unused")
        prepare(root, Report(), user_dirs)
        expect("isolated roots never written to", root, [artifacts], False, "roots unused")
        expect("same root with --allow-unused", root, [artifacts], True, allow_unused=True)

        expect("verify without a prepare manifest", tmp / "never-prepared", [], False,
               "no prepare manifest")

        report_crash_case(report, failures)
        report_env_case(tmp / "envcase", report, failures)
        report_known_folder_case(tmp / "knownfolders", report, failures)
        report_login_item_case(tmp / "loginitem", live, report, failures)
        report_ownership_case(tmp / "ownership", live, report, failures)
        report_overlap_case(tmp / "overlap", live, report, failures)
        report_inherited_profile_case(tmp / "inherited", report, failures)
        report_interrupt_case(report, failures)
        report_state_case(report, failures)

    report_process_case(report, failures)
    report_windows_case(report, failures)

    if failures:
        report.fail(f"{len(failures)} self-test expectation(s) did not hold")
    else:
        report.ok("every self-test expectation held; temp root removed")
    report.emit()
    return 1 if failures else 0


# Restated literally rather than derived from ENV_LAYOUT, which is the only
# way this assertion can fail: this is the set the WebdriverIO harness and CI
# were written against, so a variable quietly dropped from the layout has to
# break here instead of silently weakening every test that trusts it.
REQUIRED_ENV_KEYS = (
    "ROCM_CLI_CONFIG_DIR", "ROCM_CLI_DATA_DIR", "ROCM_CLI_CACHE_DIR",
    "HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME",
    "USERPROFILE", "APPDATA", "LOCALAPPDATA",
)


def report_state_case(report: Report, failures: list[str]) -> None:
    """The read-only inventory must name a changed and a created file.

    Run against a synthetic registry, never the real one: the self-test has
    to tamper with what it watches, and the point of the real mode is that
    nothing ever tampers with the real one.
    """
    with tempfile.TemporaryDirectory(prefix="rocm-state-case-", dir=_tmp_base()) as name:
        registry = Path(name) / "runtimes" / "registry"
        registry.mkdir(parents=True)
        record = registry / "runtime.json"
        record.write_text("{}\n", encoding="utf-8")
        absent = Path(name) / "cache"
        before = state_inventory([registry, absent])
        record.write_text('{"tampered": true}\n', encoding="utf-8")
        (registry / "created.json").write_text("{}\n", encoding="utf-8")
        result = Report()
        check_state_unchanged(before, state_inventory([registry, absent]), result)
        detail = "; ".join(result.failures)
        if result.failures and str(record) in detail and "created.json" in detail:
            report.ok("state inventory: changed and created files both named")
        else:
            failures.append("state inventory")
            report.fail(
                f"state inventory: expected the changed and created files to be "
                f"named — {detail or 'no failure recorded'}"
            )


def report_crash_case(report: Report, failures: list[str]) -> None:
    """A crash must be named by signal whichever way the status reaches us.

    Needs no app and no display, and guards the single most useful line this
    script prints: "exit 139" sends a reader hunting, "killed by SIGSEGV"
    does not.
    """
    abort = int(signal.SIGABRT)  # 6, but 22 on Windows
    wanted = {-11: "SIGSEGV", 139: "SIGSEGV", -abort: "SIGABRT", 128 + abort: "SIGABRT",
              3: "exit 3"}
    wrong = {code: describe_exit(code) for code, want in wanted.items()
             if want not in describe_exit(code)}
    if wrong:
        failures.append("crash naming")
        report.fail(f"crash naming lost the signal: {wrong}")
    else:
        report.ok("crash naming: signal named from both -11 and 139 forms")


def report_env_case(root: Path, report: Report, failures: list[str]) -> None:
    """--emit-env must name every variable, all of them under the root."""
    env = isolation_env(root)
    missing = sorted(set(REQUIRED_ENV_KEYS) - set(env))
    stray = sorted(k for k, v in env.items() if not v.startswith(str(root.resolve()) + os.sep))
    relative = sorted(k for k, v in env.items() if not os.path.isabs(v))
    problems = [
        f"missing keys {missing}" if missing else "",
        f"values outside the root {stray}" if stray else "",
        f"relative values {relative}" if relative else "",
    ]
    detail = "; ".join(p for p in problems if p)
    if detail:
        failures.append("emit-env")
        report.fail(f"emit-env covers the isolation set: {detail}")
    else:
        report.ok(f"emit-env covers the isolation set: {len(env)} keys, all absolute under root")


def report_known_folder_case(root: Path, report: Report, failures: list[str]) -> None:
    """Windows known folders must exist where the isolated profile puts them.

    The app finds its data directory through `SHGetKnownFolderPath`, which
    ignores `APPDATA`/`LOCALAPPDATA`: it expands `%USERPROFILE%\\AppData\\...`
    and fails when that directory does not exist. The app then panics in
    `setup`, after its webview has already opened the debug port, so every
    WebDriver session dies with "the browser has closed the connection" (#50).
    """
    prepare(root, Report(), [])
    verify(root, [], True, Report())  # hands the login item back
    env = isolation_env(root)
    profile = Path(env["USERPROFILE"])
    wrong = [
        f"{name}={env[name]}, want an existing {want}"
        for name, want in (
            ("APPDATA", profile / "AppData" / "Roaming"),
            ("LOCALAPPDATA", profile / "AppData" / "Local"),
        )
        if Path(env[name]) != want or not want.is_dir()
    ]
    if wrong:
        failures.append("known folders")
        report.fail(f"known folders: {'; '.join(wrong)}")
    else:
        report.ok("known folders: AppData exists under the isolated USERPROFILE")


class FakeRegistry:
    """The few `winreg` calls the login item needs, over a dict.

    Values are `(value, type)` keyed by subkey, the shape `QueryValueEx`
    returns. The self-test must never touch the real registry.
    """

    HKEY_CURRENT_USER = KEY_SET_VALUE = 0
    REG_SZ, REG_BINARY = 1, 3

    def __init__(self) -> None:
        self.values: dict[str, tuple[object, int]] = {}
        self.locked: set[str] = set()

    @contextlib.contextmanager
    def OpenKey(self, _hive, subkey, _reserved=0, _access=0):
        yield subkey

    def QueryValueEx(self, key, _name):
        if key not in self.values:
            raise FileNotFoundError(key)
        return self.values[key]

    def SetValueEx(self, key, _name, _reserved, kind, value):
        self._require_unlocked(key)
        self.values[key] = (value, kind)

    def DeleteValue(self, key, _name):
        self._require_unlocked(key)
        del self.values[key]

    def _require_unlocked(self, key):
        if key in self.locked:
            raise PermissionError(key)


@contextlib.contextmanager
def synthetic_login_item(profile: Path):
    """Every prepare/verify inside sees a fake registry, never the real one.

    Yields the live processes, pid to start time and parent. Dropping this
    process from it makes whatever it prepared the work of a run that has since
    been killed.
    """
    live = {os.getpid(): (1, 0)}
    with mock.patch.dict(
        globals(),
        winreg=FakeRegistry(),
        msvcrt=mock.Mock(),
        user_profile=lambda: profile,
        process_info=live.get,
        RELEASE_SECONDS=0,
    ):
        yield live


def report_login_item_case(
    root: Path, live: dict[int, tuple[int, int]], report: Report, failures: list[str]
) -> None:
    """The real Windows login item must survive a release build's launch.

    `HKCU` does not follow `USERPROFILE`, and a release build turns autostart
    on, so the app under test registers its scratch copy for the real user.
    """
    store = login_item_store()
    run = r"Software\Microsoft\Windows\CurrentVersion\Run"
    approved = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
    installed = (r"C:\Apps\rocm-app.exe --hidden", FakeRegistry.REG_SZ)
    scratch = {
        run: (f"{root.resolve() / 'bin' / 'rocm-app.exe'} --hidden", FakeRegistry.REG_SZ),
        approved: (b"\x02" + bytes(11), FakeRegistry.REG_BINARY),
    }
    cases = {
        "never registered": ({}, scratch),
        # What a debug build does: it turns autostart off, which deletes one value.
        "enabled": (
            {run: installed, approved: scratch[approved]},
            {approved: scratch[approved]},
        ),
        "disabled in Task Manager": (
            {run: installed, approved: (b"\x03" + bytes(range(11)), FakeRegistry.REG_BINARY)},
            scratch,
        ),
    }
    wrong = []
    starts = itertools.count(1)

    def launch(before: dict, after_launch: dict, killed: bool = True) -> None:
        winreg.values = dict(before)
        live[os.getpid()] = next(starts), 0
        prepare(root, Report(), [])
        if killed:
            live.clear()
        winreg.values = dict(after_launch)

    def expect(label: str, target: Path, want: dict, passes: bool = True) -> None:
        result = Report()
        try:
            verify(target, [], True, result)
        except (HarnessError, OSError) as error:
            result.fail(str(error))
        if winreg.values != want:
            wrong.append(f"{label}: left {winreg.values}")
        if passes == bool(result.failures):
            wrong.append(f"{label}: verify {'failed' if passes else 'passed'} {result.failures}")

    for label, (before, after_launch) in cases.items():
        launch(before, after_launch, killed=False)
        expect(label, root, before)
        winreg.values = {run: installed}
        expect(f"{label}, then changed by the user", root, {run: installed})

    original = {run: installed}

    # Killed before verify, then run again. WebdriverIO deletes the old root
    # first, and what is registered by now is the first run's scratch copy.
    launch(original, scratch)
    shutil.rmtree(root)
    launch(winreg.values, scratch)
    expect("interrupted, then rerun", root, original)

    # The scratch root is not trusted to say what goes into the registry.
    launch(original, original)
    planted = {run: (r"C:\planted.exe", FakeRegistry.REG_SZ), r"Software\Planted": installed}
    (root / "login-item.txt").write_text(repr(planted), encoding="utf-8")
    expect("record planted in the scratch root", root, original)

    launch(original, scratch)
    copied = root.with_name("copied")
    shutil.copytree(root, copied)
    expect("copy of a prepared root", copied, scratch, passes=False)
    expect("the root that was copied", root, original)

    launch(original, scratch)
    winreg.locked = {run}
    expect("registry refused the restore", root, {run: scratch[run]}, passes=False)
    winreg.locked = set()
    expect("restore retried", root, original)

    # `--verify` run inside the isolation environment finds its store in the
    # scratch root, where the app under test could have written anything.
    launch(original, scratch)
    forged = ast.literal_eval(store.read_text(encoding="utf-8"))
    forged["values"][run] = planted[run]
    with mock.patch.dict(globals(), user_profile=lambda: root / "home"):
        login_item_store().parent.mkdir(parents=True)
        login_item_store().write_text(repr(forged), encoding="utf-8")
        expect("store inside the scratch root", root, scratch, passes=False)
    expect("store outside it again", root, original)

    # What the user did after an unfinished run is not that run's to undo.
    moved = {run: (r"D:\Apps\rocm-app.exe --hidden", FakeRegistry.REG_SZ)}
    disabled = {**scratch, approved: (b"\x03" + bytes(range(11)), FakeRegistry.REG_BINARY)}
    # Under the scratch root, but not what the staged app registers.
    bin_dir = root.resolve() / "bin"
    replaced = {**scratch, run: (f"{bin_dir / 'other.exe'} --hidden", FakeRegistry.REG_SZ)}
    visible = {**scratch, run: (str(bin_dir / "rocm-app.exe"), FakeRegistry.REG_SZ)}
    extended = {**scratch, run: (f"{scratch[run][0]} --verbose", FakeRegistry.REG_SZ)}
    for label, chosen in (
        ("moved", moved),
        ("removed", {}),
        ("disabled", disabled),
        ("pointed at another program", replaced),
        ("stripped of its argument", visible),
        ("given another argument", extended),
    ):
        launch(original, chosen)
        kept = store.read_text(encoding="utf-8")
        live[os.getpid()] = next(starts), 0
        try:
            prepare(root, Report(), [])
            wrong.append(f"login item {label} after an unfinished run: prepare went ahead")
        except HarnessError:
            pass
        if winreg.values != chosen or store.read_text(encoding="utf-8") != kept:
            wrong.append(f"login item {label} after an unfinished run: left {winreg.values}")
        live.clear()
        expect(f"login item {label}, then verified", root, chosen, passes=False)
        winreg.values = dict(scratch)
        expect(f"login item {label}, then back to the run's", root, original)

    launch(original, scratch)
    record = store.read_text(encoding="utf-8")
    edited = ast.literal_eval(record)
    edited["values"][r"Software\Other"] = installed
    store.write_text(repr(edited), encoding="utf-8")
    expect("record names another key", root, scratch, passes=False)
    store.write_text(record, encoding="utf-8")
    expect("record intact again", root, original)

    if wrong:
        failures.append("login item")
        report.fail(f"login item: {'; '.join(wrong)}")
    else:
        report.ok("login item: registry values restored, original absence included")


def report_ownership_case(
    tmp: Path, live: dict[int, tuple[int, int]], report: Report, failures: list[str]
) -> None:
    """One run owns the login item until it and its app are gone.

    Until then a second run would take the scratch copy for the user's own item,
    or put the real one back under an app that registers itself again.
    """
    first, second = (tmp / "first").resolve(), (tmp / "second").resolve()
    run = LOGIN_ITEM_KEYS[0]
    original = {run: (r"C:\Apps\rocm-app.exe --hidden", FakeRegistry.REG_SZ)}
    scratch = {
        run: (f"{first / 'bin' / 'rocm-app.exe'} --hidden", FakeRegistry.REG_SZ),
        LOGIN_ITEM_KEYS[1]: LOGIN_ITEM_ENABLED,
    }
    wrong = []

    def refused(label: str, attempt) -> None:
        before = dict(winreg.values), login_item_store().read_bytes()
        result = Report()
        try:
            attempt(result)
        except HarnessError as error:
            result.fail(str(error))
        if not result.failures:
            wrong.append(f"{label}: went ahead")
        if (winreg.values, login_item_store().read_bytes()) != before:
            wrong.append(f"{label}: changed the record or left {winreg.values}")

    owner = os.getpid()

    def impostor(result: Report) -> None:
        command = ["", "--verify", str(first), "--allow-unused", "--owner", str(owner)]
        with (
            mock.patch.object(os, "getpid", return_value=0),
            mock.patch.object(sys, "argv", command),
            mock.patch.object(Report, "emit"),
        ):
            if main() != 0:
                result.fail("refused")

    def settled(label: str, root: Path) -> None:
        result = Report()
        verify(root, [], True, result)
        if result.failures or winreg.values != original:
            wrong.append(f"{label}: {result.failures}, left {winreg.values}")

    live[owner] = 1, 0
    winreg.values = dict(original)
    prepare(first, Report(), [])
    # The app has not registered itself yet, so the values give nothing away.
    refused("second run before the app starts", lambda out: prepare(second, out, []))
    winreg.values = dict(scratch)
    refused("second run", lambda out: prepare(second, out, []))
    with mock.patch.object(os, "getpid", return_value=0):
        refused("verify by another process", lambda out: verify(first, [], True, out))
    refused("verify by another process that names the owner", impostor)
    child = -1
    live[child] = 0, owner  # older than the owner, so an earlier process had that pid
    with mock.patch.object(os, "getpid", return_value=child):
        refused("verify by a child of the pid's last user",
                lambda out: verify(first, [], True, out))

    # A program that is running cannot be opened for writing, nor can a directory.
    app = first / "bin" / "rocm-app.exe"
    app.mkdir(parents=True)
    refused("verify before the app is gone", lambda out: verify(first, [], True, out))
    live.clear()
    live[owner] = 2, 0  # the same pid, used again by a later process
    refused("killed run whose app lives on", lambda out: prepare(second, out, []))
    app.rmdir()
    msvcrt.locking.side_effect = OSError
    refused("two runs in the same instant", lambda out: prepare(second, out, []))
    msvcrt.locking.side_effect = None
    try:
        prepare(second, Report(), [])
        live[child] = 3, owner  # how the WebdriverIO harness runs `--verify`
        with mock.patch.object(os, "getpid", return_value=child):
            settled("killed run recovered", second)
    except HarnessError as error:
        wrong.append(f"killed run not recovered: {error}")

    if wrong:
        failures.append("login item ownership")
        report.fail(f"login item ownership: {'; '.join(wrong)}")
    else:
        report.ok("login item ownership: held until the run and its app are gone")


def report_overlap_case(
    tmp: Path, live: dict[int, tuple[int, int]], report: Report, failures: list[str]
) -> None:
    """A second run with the same run id must not delete what the first one needs."""
    run_dir = (tmp / "run").resolve()
    root = run_dir / "state"
    claim = run_dir.with_name("run.owner")
    wrong = []

    def held() -> dict[Path, bytes]:
        return {path: path.read_bytes() for path in run_dir.rglob("*") if path.is_file()}

    def refused(label: str) -> None:
        before = held()
        try:
            prepare(root, Report(), [], run_dir=run_dir)
            wrong.append(f"{label}: went ahead")
        except HarnessError:
            pass
        if held() != before:
            wrong.append(f"{label}: changed the first run's files")

    live.clear()
    live[os.getpid()] = 1, 0
    live[-1] = 1, 0
    winreg.values = {}
    prepare(root, Report(), [], run_dir=run_dir)
    staged = root / "bin" / "rocm-app.exe"
    staged.parent.mkdir()
    staged.write_bytes(b"staged")
    with mock.patch.object(os, "getpid", return_value=-1):
        refused("same root, both checks")
        with mock.patch.dict(globals(), winreg=None):
            refused("same root, without a login item")
        claim.unlink()  # prepared by hand, without --clear
        refused("same root, login item alone")
        del live[os.getpid()]
    live[os.getpid()] = 2, 0
    prepare(root, Report(), [], run_dir=run_dir)
    if [path.name for path in held()] != [MANIFEST_NAME]:
        wrong.append(f"killed run: {sorted(held())} left after the next prepare")
    try:
        prepare(root, Report(), [], run_dir=tmp / "elsewhere")
        wrong.append("a directory that does not hold the root was cleared")
    except HarnessError:
        pass
    verify(root, [], True, Report())
    try:
        prepare(claim / "state", Report(), [])  # below a file
        wrong.append("a root that cannot be created was prepared")
    except OSError:
        pass
    if read_login_record()["values"] is not None:
        wrong.append("a prepare that failed kept the login item")

    def paths(run_dir: Path) -> dict[Path, Path]:
        return {path: path.resolve() for path in run_dir.rglob("*")}

    def spared(label: str, run_dir: Path, kept: Path) -> None:
        before, tree = kept.read_bytes(), paths(run_dir)
        try:
            prepare(run_dir / "state", Report(), [], run_dir=run_dir)
            wrong.append(f"{label}: went ahead")
        except HarnessError:
            pass
        if not kept.is_file() or kept.read_bytes() != before:
            wrong.append(f"{label}: {kept.name} is gone or changed")
        if paths(run_dir) != tree:
            wrong.append(f"{label}: the directory was changed")
        if run_dir.with_name(f"{run_dir.name}.owner").exists():
            wrong.append(f"{label}: claimed the directory")

    def linked(link: Path, target: Path) -> Path:
        """Point `link` at a new directory `target`; returns a file in that."""
        target.mkdir(parents=True)
        kept = target / "keep.txt"
        kept.write_text("keep\n", encoding="utf-8")
        if os.name == "nt":  # a junction, which needs no privilege
            subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                           stdout=subprocess.DEVNULL, check=True)
        else:
            link.symlink_to(target)
        return kept

    link, redirected = tmp / "link", tmp / "redirected"
    spared("run directory that is a link", link, linked(link, tmp / "unrelated"))
    spared("root that is a link within the run directory", redirected,
           linked(redirected / "state", redirected / "old"))
    spared("run directory that holds the recovery store", user_profile(), login_item_store())

    if wrong:
        failures.append("same-root overlap")
        report.fail(f"same-root overlap: {'; '.join(wrong)}")
    else:
        report.ok("same-root overlap: refused before the first run's files are touched")


def report_process_case(report: Report, failures: list[str]) -> None:
    """Ownership between real processes, which the cases above stand in for.

    Only the claim on a run directory: the login item here would be the real one.
    """
    code = (
        "import pathlib, sys, fresh_user_smoke as smoke;"
        "smoke.claim_run(pathlib.Path(sys.argv[1]), int(sys.argv[2]))"
    )
    wrong = []
    with tempfile.TemporaryDirectory(prefix="rocm-process-case-", dir=_tmp_base()) as name:

        def claim(label: str, owner: int, want: str) -> None:
            result = subprocess.run(
                [sys.executable, "-c", code, str(Path(name, "run")), str(owner)],
                cwd=Path(__file__).resolve().parent, capture_output=True, text=True, check=False,
            )
            if bool(result.returncode) != bool(want) or want not in result.stderr:
                wrong.append(f"{label}: exit {result.returncode}, {result.stderr.strip()[-300:]}")

        stranger = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            if process_info(stranger.pid) is None or stranger.pid in lineage():
                wrong.append("a running child was not told from an ancestor")
            claim("claim for an unrelated process", stranger.pid, "cannot own the run")
        finally:
            stranger.kill()
            stranger.wait()
        if process_info(stranger.pid) is not None:
            wrong.append("a killed process still counts as running")
        claim("claim for the process that started it", os.getpid(), "")
        claim("second claim", os.getpid(), "is still going")
    if wrong:
        failures.append("process ownership")
        report.fail(f"process ownership: {'; '.join(wrong)}")
    else:
        report.ok("process ownership: only an ancestor can own a run, and only one at a time")


def report_inherited_profile_case(tmp: Path, report: Report, failures: list[str]) -> None:
    """`USERPROFILE` left over from another scratch root must not pick the store.

    The app under test can write there, so a record found there could put any
    command into the user's startup values.
    """
    login_item_store().unlink(missing_ok=True)
    other, root = (tmp / "a").resolve(), (tmp / "b").resolve()
    run = LOGIN_ITEM_KEYS[0]
    # What an unfinished run under the other root registered.
    original = {run: (f"{other / 'bin' / 'rocm-app.exe'} --hidden", FakeRegistry.REG_SZ)}
    winreg.values = dict(original)
    planted = other / "home" / "AppData" / "Local" / "rocm-app-e2e" / "login-item.txt"
    planted.parent.mkdir(parents=True)
    wrong = []

    def plant(base: Path, run_id: object) -> str:
        values = {run: (r"C:\planted.exe", FakeRegistry.REG_SZ), LOGIN_ITEM_KEYS[1]: None}
        text = repr({"root": str(base), "run": run_id, "owner": (0, 0), "values": values})
        planted.write_text(text, encoding="utf-8")
        return text

    def check(label: str, text: str) -> None:
        if winreg.values != original:
            wrong.append(f"{label} left {winreg.values}")
        if planted.read_text(encoding="utf-8") != text:
            wrong.append(f"{label} used the record in the other root")

    # Loaded again, because the path could as well be worked out at import time.
    spec = importlib.util.spec_from_file_location("inherited_smoke", __file__)
    inner = importlib.util.module_from_spec(spec)
    with (
        mock.patch.dict(os.environ, isolation_env(other)),
        mock.patch.dict(sys.modules, {spec.name: inner}),
    ):
        spec.loader.exec_module(inner)
        for name in ("winreg", "msvcrt", "user_profile", "process_info", "RELEASE_SECONDS"):
            setattr(inner, name, globals()[name])
        text = plant(other, "a")
        manifest = inner.prepare(root, inner.Report(), [])
        check("--prepare", text)
        winreg.values = {run: (f"{root / 'bin' / 'rocm-app.exe'} --hidden", FakeRegistry.REG_SZ)}
        text = plant(root, manifest["loginItemRun"])
        inner.verify(root, [], True, inner.Report())
        check("--verify", text)

    if wrong:
        failures.append("inherited USERPROFILE")
        report.fail(f"inherited USERPROFILE: {'; '.join(wrong)}")
    else:
        report.ok("inherited USERPROFILE: another scratch root's record is never used")


def report_windows_case(report: Report, failures: list[str]) -> None:
    """The questions put to Windows itself, which every other case answers for it."""
    if os.name != "nt":
        report.note("account profile, running program and lock checks need Windows")
        return
    wrong = []
    profile = user_profile()
    with tempfile.TemporaryDirectory(prefix="rocm-windows-case-", dir=_tmp_base()) as name:
        root = Path(name)
        with mock.patch.dict(os.environ, isolation_env(root)):
            if user_profile() != profile or not profile.is_dir():
                wrong.append(f"the account's profile followed USERPROFILE to {user_profile()}")
        program = root / "bin" / "rocm-app.exe"
        program.parent.mkdir()
        shutil.copy2(Path(os.environ["SystemRoot"], "System32", "ping.exe"), program)
        if app_running(root):
            wrong.append("a program that never ran counts as running")
        proc = subprocess.Popen([program, "-n", "60", "127.0.0.1"], stdout=subprocess.DEVNULL)
        try:
            info = process_info(proc.pid)
            if not info or process_info(proc.pid) != info or info[1] != os.getpid():
                wrong.append(f"a running program was not recognised ({info})")
            if not app_running(root):
                wrong.append("a running program's file does not count as running")
        finally:
            proc.kill()
            proc.wait()
        if process_info(proc.pid) is not None or not wait_for(lambda: not app_running(root)):
            wrong.append("a killed program still counts as running")
        with (
            mock.patch.dict(globals(), user_profile=lambda: root, RELEASE_SECONDS=0),
            login_item_lock(),
        ):
            try:
                with login_item_lock():
                    wrong.append("two holders of the login item lock")
            except HarnessError:
                pass
    if wrong:
        failures.append("Windows calls")
        report.fail(f"Windows calls: {'; '.join(wrong)}")
    else:
        report.ok("Windows calls: account profile, process, running program and lock")


def report_interrupt_case(report: Report, failures: list[str]) -> None:
    """Ctrl-C while the app starts must not settle the record under a live app.

    The app registers itself whenever it gets that far, so the login item is
    only back for good once the process is gone.
    """
    run = LOGIN_ITEM_KEYS[0]
    original = {run: (r"C:\Apps\rocm-app.exe --hidden", FakeRegistry.REG_SZ)}
    wrong = []
    for label, stoppable in (("stopped", True), ("will not stop", False)):
        winreg.values = dict(original)
        roots: list[Path] = []
        app = mock.Mock(returncode=None)
        app.poll.side_effect = KeyboardInterrupt

        def stage(root: Path, *_args, **_kwargs) -> Path:
            roots.append(root.resolve())
            return root / "bin" / "rocm-app.exe"

        def stop(proc) -> None:
            if proc is app:
                registered = f"{roots[0] / 'bin' / 'rocm-app.exe'} --hidden"
                winreg.values[run] = (registered, FakeRegistry.REG_SZ)
                app.poll.side_effect = None
                app.poll.return_value = 1 if stoppable else None

        args = argparse.Namespace(
            real_gpu_read_only=False, app=Path(), fixture_cli=Path(), xvfb="never",
            timeout=5.0, scan=[], allow_unused=True, keep=False,
        )
        with (
            mock.patch.multiple(
                sys.modules[__name__],
                real_user_dirs=lambda: [],
                stage_binaries=stage,
                ensure_display=lambda *_args: None,
                private_bus_prefix=lambda *_args: [],
                stop_process=stop,
            ),
            mock.patch.object(subprocess, "Popen", return_value=app),
            contextlib.suppress(KeyboardInterrupt),
        ):
            smoke(args)
        if app.poll.side_effect is not None:
            wrong.append(f"{label}: the app was left running")
        settled = read_login_record()["values"] is None
        if settled != stoppable or (winreg.values == original) != stoppable:
            wrong.append(f"{label}: settled={settled}, left {winreg.values}")
    if wrong:
        failures.append("interrupted startup")
        report.fail(f"interrupted startup: {'; '.join(wrong)}")
    else:
        report.ok("interrupted startup: login item settled only after the app is gone")


# --------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepare", type=Path, metavar="ROOT",
                      help="build a pristine isolated root, plant sentinels, print the manifest")
    mode.add_argument("--verify", type=Path, metavar="ROOT",
                      help="check a prepared root's manifest: sentinels, absences, leaks, usage")
    mode.add_argument("--emit-env", type=Path, metavar="ROOT",
                      help="print just the isolation environment for ROOT as JSON")
    mode.add_argument("--self-test", action="store_true",
                      help="exercise these checks against synthetic trees; no app, no display")
    parser.add_argument("--owner", type=int, metavar="PID",
                        help="with --prepare: the process that started this one and lives as long "
                             "as the run does. Until it exits, only processes it started can "
                             "--verify. Needed on Windows and with --clear")
    parser.add_argument("--clear", type=Path, metavar="DIR",
                        help="with --prepare: empty DIR, which holds ROOT, once it is certain "
                             "that no other run is using it")
    parser.add_argument("--scan", type=Path, action="append", default=[], metavar="DIR",
                        help="also scan DIR for leaked markers; repeatable")
    parser.add_argument("--allow-unused", action="store_true",
                        help="do not fail --verify when nothing was written under the root")
    parser.add_argument("--app", type=Path, default=DEFAULT_APP, metavar="PATH",
                        help=f"app binary to launch (default {DEFAULT_APP})")
    parser.add_argument("--fixture-cli", type=Path, default=DEFAULT_FIXTURE_CLI, metavar="PATH",
                        help=f"fixture CLI staged as the sibling rocm (default {DEFAULT_FIXTURE_CLI})")
    parser.add_argument("--real-gpu-read-only", action="store_true",
                        help="stage the real staged rocm CLI instead of the fixture, require a "
                             "real AMD GPU in its snapshot, and prove the real runtime "
                             "registry/config/cache were untouched")
    parser.add_argument("--timeout", type=float, default=45.0, metavar="SECONDS",
                        help="how long the app gets to write isolated state (default 45)")
    parser.add_argument("--xvfb", default="auto", metavar="auto|never|:N",
                        help="headless display policy when no DISPLAY/WAYLAND_DISPLAY is set")
    parser.add_argument("--keep", action="store_true",
                        help="keep the smoke run's scratch root instead of removing it")
    args = parser.parse_args()

    try:
        if args.self_test:
            return self_test()
        if args.emit_env is not None:
            json.dump(isolation_env(args.emit_env), sys.stdout, indent=2, sort_keys=True)
            sys.stdout.write("\n")
            return 0
        if args.prepare is not None:
            if (winreg is not None or args.clear) and not args.owner:
                # This process is about to exit, so it cannot stand for the run.
                raise HarnessError("--prepare needs --owner PID here, e.g. --owner $PID")
            report = Report()
            report.head(f"prepare {args.prepare.resolve()}")
            manifest = prepare(args.prepare, report, owner=args.owner, run_dir=args.clear)
            report.emit(sys.stderr)
            json.dump(manifest, sys.stdout, indent=2)
            sys.stdout.write("\n")
            return 0
        if args.verify is not None:
            report = Report()
            verify(args.verify, args.scan, args.allow_unused, report)
            report.head(
                f"{len(report.failures)} violation(s)" if report.failures else "isolation held"
            )
            report.emit()
            return 1 if report.failures else 0
        return smoke(args)
    except (HarnessError, OSError) as error:
        sys.stderr.write(f"fresh_user_smoke: {error}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
