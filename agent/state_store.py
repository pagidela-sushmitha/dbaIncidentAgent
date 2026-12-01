"""Incident-local simulation state, reset whenever a scenario is loaded."""

import copy
import json
from contextvars import ContextVar
from pathlib import Path

SCENARIO_DIR = Path(__file__).parent / "scenarios"
_current: ContextVar[dict | None] = ContextVar("incident_runtime", default=None)


def load_scenario(scenario_id: str) -> dict:
    """Load an incident by ID and reset its state and fault counters.

    Expected answers are deliberately retained only in the fixture, not runtime state.
    """
    if not scenario_id or not scenario_id.replace("_", "").isalnum():
        raise ValueError("Invalid scenario ID")
    with (SCENARIO_DIR / f"{scenario_id}.json").open(encoding="utf-8") as f:
        scenario = json.load(f)
    if scenario["id"] != scenario_id:
        raise ValueError("Scenario ID does not match filename")
    runtime = {k: copy.deepcopy(v) for k, v in scenario.items() if k != "expected"}
    runtime["_fault_counts"] = {}
    _current.set(runtime)
    return copy.deepcopy({k: v for k, v in runtime.items() if not k.startswith("_")})


def snapshot() -> dict:
    """Include fault counters and simulated effects in the graph checkpoint."""
    return copy.deepcopy(current())


def restore(runtime: dict) -> None:
    """Restore an isolated incident context, including in tool worker threads."""
    _current.set(copy.deepcopy(runtime))


def current() -> dict:
    """Return mutable runtime state; internal use by tools only."""
    runtime = _current.get()
    if runtime is None:
        raise RuntimeError("Load a scenario first")
    return runtime
