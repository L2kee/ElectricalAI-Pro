"""Deterministic checks for eval cases. Pure functions, no network, so they
are unit-tested in backend/tests/test_eval_scoring.py like everything else."""

from __future__ import annotations

import re
from typing import Any

from backend.ai.tools import call_tool

_NUMBER = re.compile(r"(?<![\w.])-?\d[\d,]*(?:\.\d+)?")


def extract_numbers(text: str) -> list[float]:
    numbers = []
    for match in _NUMBER.findall(text or ""):
        try:
            numbers.append(float(match.replace(",", "")))
        except ValueError:
            continue
    return numbers


def number_present(expected: float, text: str) -> bool:
    """True if the answer states `expected`, allowing the model to round
    (6.18 -> 6.2, 208.19 -> 208) but not to be meaningfully wrong."""
    tolerance = max(abs(expected) * 0.015, 0.051)
    return any(abs(value - expected) <= tolerance for value in extract_numbers(text))


def _normalize(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().lower()
    text = re.sub(r"\s*(awg|°c|c|v|volts|hp|ft)$", "", text).strip()
    try:
        return float(text)
    except ValueError:
        return text


def args_match(expected: dict[str, Any], actual: dict[str, Any]) -> bool:
    """Every expected key is present in the actual tool args with an
    equivalent value ("12 AWG" == "12", 120 == "120"). Extra actual keys
    are fine; the model may pass optional args explicitly."""
    if not isinstance(actual, dict):
        return False
    for key, want in expected.items():
        if key not in actual:
            return False
        got, want = _normalize(actual[key]), _normalize(want)
        if isinstance(got, float) and isinstance(want, float):
            if abs(got - want) > max(abs(want) * 0.01, 0.01):
                return False
        elif got != want:
            return False
    return True


def ground_truth(tool: str, args: dict[str, Any], field: str) -> float:
    """Ask the app's own calculator for the correct value, so the answer key
    can never drift from what the calculator screens show."""
    result = call_tool(tool, args)
    if "error" in result:
        raise ValueError(f"Ground-truth call {tool}({args}) failed: {result['error']}")
    return float(result[field])


def check_tools(case: dict, tool_calls: list[dict]) -> list[str]:
    """Return failure reasons (empty list = pass) for the tool-use checks."""
    failures = []
    called = [call["name"] for call in tool_calls]

    if case.get("forbid_tools") and called:
        failures.append(f"called tools on a no-tool question: {called}")

    for expected in case.get("expect_tools", []):
        matches = [c for c in tool_calls if c["name"] == expected["name"]]
        if not matches:
            failures.append(f"never called {expected['name']} (called: {called or 'nothing'})")
        elif expected.get("args") and not any(args_match(expected["args"], c["args"]) for c in matches):
            got = [c["args"] for c in matches]
            failures.append(f"{expected['name']} args wrong: wanted {expected['args']}, got {got}")
    return failures


def check_answer(case: dict, answer: str) -> list[str]:
    failures = []
    for check in case.get("expect_numbers", []):
        value = ground_truth(check["tool"], check["args"], check["field"])
        if not number_present(value, answer):
            failures.append(f"answer missing {check['field']}={value} from {check['tool']}")
    for pattern in case.get("expect_regex", []):
        if not re.search(pattern, answer, re.IGNORECASE):
            failures.append(f"answer missing pattern /{pattern}/")
    return failures


def check_material_list(case: dict, payload: dict) -> list[str]:
    failures = []
    items = payload.get("items", [])
    if len(items) < case.get("min_items", 3):
        failures.append(f"only {len(items)} items")
    bad_qty = [row["item"] for row in items if not row["qty"] or row["qty"] <= 0]
    if bad_qty:
        failures.append(f"non-positive qty on: {bad_qty}")
    blob = " ".join(f"{row['item']} {row['notes']}" for row in items).lower()
    for keyword in case.get("expect_keywords", []):
        if keyword.lower() not in blob:
            failures.append(f"list never mentions '{keyword}'")
    return failures
