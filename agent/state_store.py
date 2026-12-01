"""Incident-local simulation state, reset whenever a scenario is loaded."""

import copy
import json
from pathlib import Path

SCENARIO_DIR = Path(__file__).parent / "scenarios"
_current = None


def load_scenario(scenario_id: str) -> dict:
    """Load an incident by ID and reset its state and fault counters.

    Expected answers are deliberately retained only in the fixture, not runtime state.
    """
    global _current
    if not scenario_id or not scenario_id.replace("_", "").isalnum():
        raise ValueError("Invalid scenario ID")
    with (SCENARIO_DIR / f"{scenario_id}.json").open(encoding="utf-8") as f:
        scenario = json.load(f)
    if scenario["id"] != scenario_id:
        raise ValueError("Scenario ID does not match filename")
    _current = {k: copy.deepcopy(v) for k, v in scenario.items() if k != "expected"}
    _current["_fault_counts"] = {}
    return copy.deepcopy({k: v for k, v in _current.items() if not k.startswith("_")})


def current() -> dict:
    """Return mutable runtime state; internal use by tools only."""
    if _current is None:
        raise RuntimeError("Load a scenario first")
    return _current
