"""Gate RAM check: 2 workers at >= 3 GB free, 1 at 2-3 GB, under 2 GB re-check for 10 min, then
report instead of starting."""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load() -> ModuleType:
    path = ROOT / "scripts" / "gate_ram_check.py"
    spec = importlib.util.spec_from_file_location("tj_gate_ram_check", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


gate = _load()


def _run(
    readings: list[float | None], env: dict[str, str] | None = None
) -> tuple[int | None, list[float], list[str]]:
    values: Iterator[float | None] = iter(readings)
    slept: list[float] = []
    said: list[str] = []
    ok = gate.wait_for_memory(
        env or {}, read=lambda: next(values), sleep=slept.append, say=said.append
    )
    return ok, slept, said


def test_enough_free_ram_starts_at_once() -> None:
    workers, slept, said = _run([5.2])
    assert workers == 2
    assert slept == []
    assert "5.20 GB" in said[0]


@pytest.mark.parametrize(("free", "expected"), [(3.0, 2), (2.99, 1), (2.5, 1), (2.0, 1), (16.0, 2)])
def test_workers_by_free_ram_without_waiting(free: float, expected: int) -> None:
    workers, slept, said = _run([free])
    assert workers == expected
    assert slept == []
    assert f"starting with {expected}" in said[0]


@pytest.mark.parametrize(("freed", "expected"), [(2.1, 1), (3.4, 2)])
def test_low_ram_waits_and_starts_when_memory_frees(freed: float, expected: int) -> None:
    workers, slept, _said = _run([1.5, 1.99, freed])
    assert workers == expected
    assert slept == [gate.RECHECK_S, gate.RECHECK_S]


def test_low_ram_for_ten_minutes_reports_instead_of_starting() -> None:
    checks = gate.WAIT_S // gate.RECHECK_S + 1
    workers, slept, said = _run([1.5] * checks)
    assert workers is None
    assert sum(slept) == gate.WAIT_S
    assert said[-1].startswith("[gate] NOT STARTED")
    assert "1.50 GB" in said[-1]


def test_unknown_ram_does_not_block_the_gate() -> None:
    workers, _slept, said = _run([None])
    assert workers == 2
    assert "unknown" in said[0]


def test_limits_can_be_set_for_one_run() -> None:
    workers, slept, _said = _run([1.5], {gate.MIN_ENV: "1", gate.WAIT_ENV: "0"})
    assert workers == 1
    assert slept == []
    workers, slept, said = _run([0.5], {gate.MIN_ENV: "1", gate.WAIT_ENV: "0"})
    assert workers is None
    assert slept == []
    assert said[-1].startswith("[gate] NOT STARTED")


def test_this_machine_reports_a_plausible_value() -> None:
    free = gate.free_gb()
    assert free is None or 0 < free < 4096


# --- the gate run ----------------------------------------------------------------------------


def _gate(
    free: float, env: dict[str, str] | None = None, code: int = 0
) -> tuple[int, list[tuple[list[str], dict[str, str]]], list[str]]:
    calls: list[tuple[list[str], dict[str, str]]] = []
    said: list[str] = []

    def run(command: Sequence[str], full_env: Mapping[str, str]) -> int:
        calls.append((list(command), dict(full_env)))
        return code

    result: int = gate.run_gate(
        "mk", env or {}, read=lambda: free, sleep=lambda _: None, say=said.append, run=run
    )
    return result, calls, said


@pytest.mark.parametrize(("free", "n"), [(2.4, "1"), (3.2, "2")])
def test_gate_runs_every_step_with_the_mode_and_prints_it(free: float, n: str) -> None:
    code, [(command, env)], said = _gate(free)
    assert code == 0
    assert command == ["mk", "lint", "typecheck", "test"]
    assert (env["PYTEST_WORKERS"], env["VITEST_WORKERS"]) == (n, n)
    mode = f"pytest -n {n}, vitest --maxWorkers={n}"
    assert said[-2:] == [f"[gate] Mode: {mode}", f"[gate] PASS (mode: {mode})"]


def test_a_failed_step_fails_the_gate() -> None:
    code, _calls, said = _gate(5.0, code=2)
    assert code == 2
    assert said[-1].startswith("[gate] FAIL")


def test_too_little_ram_runs_no_step() -> None:
    code, calls, said = _gate(1.5)
    assert (code, calls) == (1, [])
    assert said[-1].startswith("[gate] NOT STARTED")


def test_worker_counts_of_the_caller_win() -> None:
    _code, [(_command, env)], said = _gate(2.4, {"PYTEST_WORKERS": "3", "OTHER": "x"})
    assert (env["PYTEST_WORKERS"], env["VITEST_WORKERS"], env["OTHER"]) == ("3", "1", "x")
    assert "pytest -n 3, vitest --maxWorkers=1" in said[-1]
