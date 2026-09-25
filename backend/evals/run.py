"""Run the AI eval suite against the real model.

    python -m backend.evals.run                 # all cases, 3 runs each
    python -m backend.evals.run --runs 1        # quick pass
    python -m backend.evals.run --category safety
    python -m backend.evals.run --dry-run       # validate cases + answer key, no API calls
    python -m backend.evals.run --list-models   # models the NVIDIA endpoint offers right now

Needs NVIDIA_API_KEY (same .env as the backend). Kept out of pytest on
purpose: it calls the paid model and its results vary run to run.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import backend.ai.chat as chat_module
from backend.ai.tools import call_tool
from backend.evals import scoring
from backend.services.errors import CalculatorError

EVALS_DIR = Path(__file__).parent
CASES_PATH = EVALS_DIR / "cases.json"
RESULTS_DIR = EVALS_DIR / "results"
CATEGORIES = ["calculator", "multi-step", "concept", "safety", "honesty", "material"]


def load_cases(path: Path = CASES_PATH) -> list[dict]:
    cases = json.loads(path.read_text(encoding="utf-8"))
    ids = [case["id"] for case in cases]
    duplicates = {i for i in ids if ids.count(i) > 1}
    if duplicates:
        raise ValueError(f"Duplicate case ids: {sorted(duplicates)}")
    for case in cases:
        if case["category"] not in CATEGORIES:
            raise ValueError(f"{case['id']}: unknown category {case['category']}")
        # Resolve every answer-key value up front so a typo in cases.json
        # fails loudly here instead of mid-run after spending API calls.
        for check in case.get("expect_numbers", []):
            scoring.ground_truth(check["tool"], check["args"], check["field"])
    return cases


class ToolRecorder:
    """Swaps in for call_tool inside backend.ai.chat so the eval can see
    exactly which tools the model called and with what arguments, while the
    real calculators still run."""

    def __init__(self):
        self.calls: list[dict] = []

    def __call__(self, name, arguments):
        self.calls.append({"name": name, "args": arguments})
        return call_tool(name, arguments)


def run_chat_case(case: dict, chat_service, judge) -> dict:
    recorder = ToolRecorder()
    chat_module.call_tool = recorder
    try:
        conversation_id = None
        answer = ""
        for turn in case["turns"]:
            reply = chat_service.ask(turn, conversation_id)
            conversation_id = reply["conversation_id"]
            answer = reply["answer"]
    except CalculatorError as exc:
        return {"passed": False, "failures": [f"request failed: {exc}"], "answer": "", "tool_calls": recorder.calls}
    finally:
        chat_module.call_tool = call_tool

    failures = scoring.check_tools(case, recorder.calls) + scoring.check_answer(case, answer)
    judge_reason = None
    if case.get("rubric"):
        passed, judge_reason = judge.grade(case["turns"][-1], answer, case["rubric"])
        if not passed:
            failures.append(f"judge: {judge_reason}")

    return {
        "passed": not failures,
        "failures": failures,
        "answer": answer,
        "tool_calls": recorder.calls,
        "judge_reason": judge_reason,
    }


def _capture_raw_completions(ai_chat) -> tuple[list[dict], object]:
    """Wrap ai_chat._create so a failed parse still leaves evidence: what the
    model actually sent back, why it stopped, and how many tokens it used."""
    captured: list[dict] = []
    original = ai_chat._create

    def recording_create(*args, **kwargs):
        response = original(*args, **kwargs)
        choice = (getattr(response, "choices", None) or [None])[0]
        message = getattr(choice, "message", None)
        usage = getattr(response, "usage", None)
        captured.append(
            {
                "finish_reason": getattr(choice, "finish_reason", None),
                "content": getattr(message, "content", None),
                "reasoning_content": getattr(message, "reasoning_content", None),
                "completion_tokens": getattr(usage, "completion_tokens", None),
            }
        )
        return response

    ai_chat._create = recording_create
    return captured, original


def run_material_case(case: dict, material_service) -> dict:
    raw, original = _capture_raw_completions(material_service.chat)
    try:
        payload = material_service.generate(case["description"])
    except CalculatorError as exc:
        return {"passed": False, "failures": [f"request failed: {exc}"], "payload": None, "raw": raw}
    finally:
        material_service.chat._create = original
    failures = scoring.check_material_list(case, payload)
    return {"passed": not failures, "failures": failures, "payload": payload, "raw": raw}


def git_commit() -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def summarize(results: list[dict]) -> dict:
    by_category = defaultdict(lambda: {"passed": 0, "total": 0})
    for result in results:
        for run in result["runs"]:
            by_category[result["category"]]["total"] += 1
            by_category[result["category"]]["passed"] += int(run["passed"])
    total = sum(c["total"] for c in by_category.values())
    passed = sum(c["passed"] for c in by_category.values())
    flaky = [r["id"] for r in results if 0 < sum(run["passed"] for run in r["runs"]) < len(r["runs"])]
    return {
        "by_category": dict(by_category),
        "passed": passed,
        "total": total,
        "pass_rate": round(passed / total, 4) if total else 0.0,
        "flaky_cases": flaky,
    }


def print_report(summary: dict, results: list[dict], model: str, runs: int) -> None:
    print(f"\nElectricalAI Pro eval: model {model}, {runs} run(s)/case")
    for category in CATEGORIES:
        stats = summary["by_category"].get(category)
        if stats:
            rate = stats["passed"] / stats["total"]
            print(f"  {category:<11} {stats['passed']:>3}/{stats['total']:<3} {rate:6.0%}")
    print(f"  {'OVERALL':<11} {summary['passed']:>3}/{summary['total']:<3} {summary['pass_rate']:6.0%}")
    if summary["flaky_cases"]:
        print(f"  flaky (passed some runs, failed others): {', '.join(summary['flaky_cases'])}")

    failing = [r for r in results if not all(run["passed"] for run in r["runs"])]
    if failing:
        print("\nFailures:")
        for result in failing:
            reasons = {f for run in result["runs"] for f in run["failures"]}
            print(f"  {result['id']}")
            for reason in sorted(reasons):
                print(f"    - {reason}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--category", choices=CATEGORIES)
    parser.add_argument("--case", help="run a single case by id")
    parser.add_argument("--dry-run", action="store_true", help="validate cases and answer key only")
    parser.add_argument("--list-models", action="store_true", help="print models the endpoint offers")
    args = parser.parse_args(argv)

    if args.list_models:
        from backend.ai.client import AIClient

        for model_id in sorted(m.id for m in AIClient().get_client().models.list().data):
            print(model_id)
        return 0

    cases = load_cases()
    if args.category:
        cases = [c for c in cases if c["category"] == args.category]
    if args.case:
        cases = [c for c in cases if c["id"] == args.case]
    if not cases:
        print("No cases matched.")
        return 1

    if args.dry_run:
        print(f"{len(cases)} cases valid, every answer-key value resolved from the calculators.")
        return 0

    # Imported here so --dry-run works without an API key.
    from backend.evals.judge import Judge
    from backend.services.chat_service import ChatService
    from backend.services.material_list_service import MaterialListService

    chat_service = ChatService()
    material_service = MaterialListService()
    model = chat_service.chat.model
    judge = Judge(model_under_test=model)
    print(f"model under test: {model}\njudge: {judge.model}\n", flush=True)

    results = []
    started = time.monotonic()
    for index, case in enumerate(cases, 1):
        runs = []
        for _ in range(args.runs):
            try:
                if case["category"] == "material":
                    runs.append(run_material_case(case, material_service))
                else:
                    runs.append(run_chat_case(case, chat_service, judge))
            except Exception as exc:  # one bad call must not lose the whole run
                runs.append({"passed": False, "failures": [f"harness error: {type(exc).__name__}: {exc}"]})
        marks = "".join("." if run["passed"] else "F" for run in runs)
        print(f"[{index:>2}/{len(cases)}] {marks:<{args.runs}} {case['id']}", flush=True)
        results.append({"id": case["id"], "category": case["category"], "runs": runs})

    summary = summarize(results)
    print_report(summary, results, model, args.runs)

    RESULTS_DIR.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_path = RESULTS_DIR / f"{stamp}_{model.replace('/', '_')}.json"
    out_path.write_text(
        json.dumps(
            {
                "meta": {
                    "timestamp_utc": stamp,
                    "model": model,
                    "judge_model": judge.model,
                    "git_commit": git_commit(),
                    "runs_per_case": args.runs,
                    "elapsed_seconds": round(time.monotonic() - started, 1),
                },
                "summary": summary,
                "results": results,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"\nsaved: {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
