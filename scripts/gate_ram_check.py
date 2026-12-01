"""Free-RAM check and worker mode of the full gate (owner rules 2026-11-24, 2026-12-01).

`make check` runs this script, which runs the gate steps itself (`--make <make>`):
- >= 3 GB free: pytest -n 2, vitest --maxWorkers=2;
- 2-3 GB: pytest -n 1, vitest --maxWorkers=1 at once, no waiting;
- under 2 GB: re-check for up to 10 minutes, then stop with a report instead of starting: a
  gate killed half way for low memory proves nothing.
The mode is printed at the start and at the end. PYTEST_WORKERS / VITEST_WORKERS given by the
caller win. Standard library only; the Windows reading uses GlobalMemoryStatusEx.
"""

from __future__ import annotations

import argparse
import ctypes
import os
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STEPS = ("lint", "typecheck", "test")
WORKER_VARS = ("PYTEST_WORKERS", "VITEST_WORKERS")
FULL_WORKERS = 2
LOW_WORKERS = 1
FULL_FREE_GB = 3.0
MIN_FREE_GB = 2.0
WAIT_S = 600
RECHECK_S = 30
MIN_ENV = "TJ_GATE_MIN_FREE_GB"
WAIT_ENV = "TJ_GATE_WAIT_S"
GB = 1024**3


class _MemoryStatus(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def free_gb() -> float | None:
    """Available physical memory in GB; None when it cannot be read (not Windows, API error)."""
    if sys.platform != "win32":
        return None
    status = _MemoryStatus()
    status.dwLength = ctypes.sizeof(_MemoryStatus)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None
    return float(status.ullAvailPhys) / GB


def _number(env: Mapping[str, str], name: str, default: float) -> float:
    try:
        return float(env.get(name, default))
    except ValueError:
        return default


def _say(text: str) -> None:
    print(text, flush=True)  # make shows each line at once


def wait_for_memory(
    env: Mapping[str, str],
    read: Callable[[], float | None] = free_gb,
    sleep: Callable[[float], None] = time.sleep,
    say: Callable[[str], None] | None = None,
) -> int | None:
    """Workers the gate may start with, None = do not start. Re-checks every 30 s up to the wait
    limit."""
    if say is None:
        say = _say
    need = _number(env, MIN_ENV, MIN_FREE_GB)
    budget = _number(env, WAIT_ENV, WAIT_S)
    waited = 0.0
    while True:
        free = read()
        if free is None:
            say("[gate] Free RAM unknown on this system: starting the gate without the check.")
            return FULL_WORKERS
        if free >= need:
            workers = FULL_WORKERS if free >= FULL_FREE_GB else LOW_WORKERS
            say(
                f"[gate] Free RAM {free:.1f} GB (minimum {need:.1f} GB, {FULL_WORKERS} workers "
                f"from {FULL_FREE_GB:.1f} GB): starting with {workers}."
            )
            return workers
        if waited >= budget:
            say(
                f"[gate] NOT STARTED: free RAM {free:.1f} GB is under {need:.1f} GB after waiting "
                f"{waited / 60:.0f} min. Free memory (close heavy apps) and run make check again."
            )
            return None
        say(f"[gate] Free RAM {free:.1f} GB is under {need:.1f} GB: re-checking in {RECHECK_S} s.")
        sleep(RECHECK_S)
        waited += RECHECK_S


def gate_env(env: Mapping[str, str], workers: int) -> dict[str, str]:
    """Environment of the gate steps; worker counts already given by the caller win."""
    return {**dict.fromkeys(WORKER_VARS, str(workers)), **env}


def _run_make(command: Sequence[str], env: Mapping[str, str]) -> int:
    # our own make and fixed target names, no shell
    return subprocess.run(command, cwd=ROOT, env=dict(env), check=False).returncode  # noqa: S603


def run_gate(
    make: str,
    env: Mapping[str, str],
    read: Callable[[], float | None] = free_gb,
    sleep: Callable[[float], None] = time.sleep,
    say: Callable[[str], None] = _say,
    run: Callable[[Sequence[str], Mapping[str, str]], int] = _run_make,
) -> int:
    """Wait for memory, then lint, typecheck and test; the exit code of the gate."""
    workers = wait_for_memory(env, read, sleep, say)
    if workers is None:
        return 1
    full_env = gate_env(env, workers)
    pytest_n, vitest_n = (full_env[name] or "default" for name in WORKER_VARS)
    mode = f"pytest -n {pytest_n}, vitest --maxWorkers={vitest_n}"
    say(f"[gate] Mode: {mode}")
    code = run([make, *STEPS], full_env)
    say(f"[gate] {'PASS' if code == 0 else 'FAIL'} (mode: {mode})")
    return code


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gate_ram_check")
    parser.add_argument("--make", default="make", help="the make program that runs the steps")
    args = parser.parse_args(argv)
    return run_gate(args.make, os.environ)


if __name__ == "__main__":
    sys.exit(main())
