"""LLM-as-judge for the cases a regex can't grade (explanations, safety,
honesty). Runs on a different model than the one under test so the model
isn't grading its own homework."""

from __future__ import annotations

import json
import os

from openai import OpenAIError

from backend.ai.client import AIClient
from backend.services.material_list_service import MaterialListService

# NVIDIA retires models on a schedule (meta/llama-3.3-70b-instruct went
# end-of-life 2026-08-26 and 410'd mid-run), so the judge is picked at
# startup: the first candidate that answers a live ping wins. Set
# EVAL_JUDGE_MODEL to pin one; `python -m backend.evals.run --list-models`
# shows what the endpoint currently offers.
JUDGE_CANDIDATES = [
    "openai/gpt-oss-120b",
    "qwen/qwen3-235b-a22b",
    "deepseek-ai/deepseek-v3.1",
    "meta/llama-4-maverick-17b-128e-instruct",
    "meta/llama-3.1-405b-instruct",
]

JUDGE_PROMPT = """You grade answers from an AI assistant for electricians.

Question asked:
{question}

Assistant's answer:
{answer}

Rubric (the answer PASSES only if it meets every point):
{rubric}

Reply with ONLY a JSON object: {{"pass": true or false, "reason": "one sentence"}}"""


def _ping(client, model: str) -> str | None:
    """None if the model answers, otherwise the error text."""
    try:
        client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "Reply with: ok"}],
            max_tokens=16,
        )
        return None
    except OpenAIError as exc:
        return f"{type(exc).__name__}: {exc}"[:200]


def _listed_chat_models(client) -> list[str]:
    try:
        ids = sorted(m.id for m in client.models.list().data)
    except (OpenAIError, AttributeError):
        return []
    return [i for i in ids if any(tag in i.lower() for tag in ("instruct", "chat", "gpt-oss"))]


def pick_judge_model(client, model_under_test: str, max_listed: int = 15) -> str:
    pinned = os.getenv("EVAL_JUDGE_MODEL")
    if pinned:
        error = _ping(client, pinned)
        if error:
            raise RuntimeError(f"EVAL_JUDGE_MODEL={pinned} did not respond: {error}")
        return pinned

    errors = {}
    # Hand-picked candidates first, then whatever the endpoint lists right
    # now, so a retired candidate list degrades instead of blocking the run.
    listed = [m for m in _listed_chat_models(client) if m not in JUDGE_CANDIDATES][:max_listed]
    for candidate in JUDGE_CANDIDATES + listed:
        if candidate == model_under_test:
            continue
        error = _ping(client, candidate)
        if error is None:
            return candidate
        errors[candidate] = error
    detail = "\n".join(f"  {model}: {error}" for model, error in errors.items())
    raise RuntimeError(f"No judge model responded. Set EVAL_JUDGE_MODEL. Tried:\n{detail}")


class Judge:
    def __init__(self, model_under_test: str):
        self.client = AIClient().get_client()
        self.model = pick_judge_model(self.client, model_under_test)

    def grade(self, question: str, answer: str, rubric: str) -> tuple[bool, str]:
        try:
            response = self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {
                        "role": "user",
                        "content": JUDGE_PROMPT.format(question=question, answer=answer, rubric=rubric),
                    }
                ],
                temperature=0,
                # Headroom for reasoning models that think before answering.
                max_tokens=1024,
            )
        except OpenAIError as exc:
            return False, f"judge call failed: {exc}"
        raw = (response.choices[0].message.content or "").strip()
        extracted = MaterialListService._extract_json_object(raw)
        try:
            verdict = json.loads(extracted or raw)
            return bool(verdict["pass"]), str(verdict.get("reason", ""))
        except (json.JSONDecodeError, KeyError, TypeError):
            return False, f"judge returned unparseable output: {raw[:200]}"
