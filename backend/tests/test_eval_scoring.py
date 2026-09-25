import unittest
import unittest.mock

import backend.ai.chat as chat_module
from backend.ai.tools import call_tool
from backend.evals import scoring
from backend.evals.run import load_cases, run_chat_case, summarize


class NumberMatchingTests(unittest.TestCase):
    def test_extracts_commas_and_decimals(self):
        self.assertEqual(scoring.extract_numbers("1,500 W draws 12.5 A"), [1500.0, 12.5])

    def test_accepts_model_rounding(self):
        self.assertTrue(scoring.number_present(6.18, "about 6.2 volts"))
        self.assertTrue(scoring.number_present(208.19, "roughly 208 A"))

    def test_rejects_wrong_value(self):
        self.assertFalse(scoring.number_present(5.15, "about 4.8% drop"))
        self.assertFalse(scoring.number_present(20, "25 amps"))


class ArgsMatchTests(unittest.TestCase):
    def test_equivalent_spellings(self):
        self.assertTrue(scoring.args_match({"wire_size": "12 AWG", "voltage": 120}, {"wire_size": "12", "voltage": "120"}))

    def test_extra_actual_args_ok(self):
        self.assertTrue(scoring.args_match({"current": 16}, {"current": 16, "material": "copper"}))

    def test_missing_or_wrong_arg(self):
        self.assertFalse(scoring.args_match({"length_ft": 100}, {"current": 16}))
        self.assertFalse(scoring.args_match({"wire_size": "12 AWG"}, {"wire_size": "10 AWG"}))


class CheckTests(unittest.TestCase):
    def test_forbid_tools(self):
        failures = scoring.check_tools({"forbid_tools": True}, [{"name": "ohms_law", "args": {}}])
        self.assertEqual(len(failures), 1)

    def test_expected_tool_missing(self):
        failures = scoring.check_tools({"expect_tools": [{"name": "motor_flc"}]}, [])
        self.assertIn("never called motor_flc", failures[0])

    def test_answer_checked_against_calculator(self):
        case = {"expect_numbers": [{"tool": "ohms_law", "args": {"voltage": 120, "resistance": 15}, "field": "current"}]}
        self.assertEqual(scoring.check_answer(case, "It draws 8 amps."), [])
        self.assertEqual(len(scoring.check_answer(case, "It draws 10 amps.")), 1)

    def test_material_list_checks(self):
        payload = {"items": [{"item": "GFCI receptacle", "qty": 2, "unit": "ea", "notes": ""}]}
        failures = scoring.check_material_list({"min_items": 1, "expect_keywords": ["GFCI", "EMT"]}, payload)
        self.assertEqual(failures, ["list never mentions 'EMT'"])


class CasesFileTests(unittest.TestCase):
    def test_cases_file_is_valid(self):
        cases = load_cases()
        self.assertGreaterEqual(len(cases), 30)


class RunnerWiringTests(unittest.TestCase):
    def test_records_tool_calls_and_restores_call_tool(self):
        class FakeChatService:
            def ask(self, text, conversation_id=None):
                result = chat_module.call_tool("ohms_law", {"voltage": 120, "resistance": 15})
                return {"answer": f"It draws {result['current']} A.", "conversation_id": "c1"}

        case = {
            "id": "t",
            "turns": ["q"],
            "expect_tools": [{"name": "ohms_law", "args": {"voltage": 120, "resistance": 15}}],
            "expect_numbers": [{"tool": "ohms_law", "args": {"voltage": 120, "resistance": 15}, "field": "current"}],
        }
        result = run_chat_case(case, FakeChatService(), judge=None)
        self.assertTrue(result["passed"], result["failures"])
        self.assertEqual(result["tool_calls"][0]["name"], "ohms_law")
        self.assertIs(chat_module.call_tool, call_tool)

    def test_material_failure_keeps_raw_model_output(self):
        from types import SimpleNamespace

        from backend.evals.run import run_material_case
        from backend.services.material_list_service import MaterialListService

        class FakeChat:
            def _create(self, *args, **kwargs):
                message = SimpleNamespace(content='{"items": [', reasoning_content=None)
                choice = SimpleNamespace(message=message, finish_reason="length")
                return SimpleNamespace(choices=[choice], usage=SimpleNamespace(completion_tokens=1200))

            def ask(self, *args, **kwargs):
                return self._create().choices[0].message.content

        service = MaterialListService.__new__(MaterialListService)
        service.chat = FakeChat()
        original = service.chat._create
        result = run_material_case({"id": "m", "description": "x"}, service)
        self.assertFalse(result["passed"])
        self.assertEqual(result["raw"][0]["finish_reason"], "length")
        self.assertEqual(service.chat._create, original)

    def test_summary_flags_flaky_cases(self):
        results = [
            {"id": "a", "category": "calculator", "runs": [{"passed": True}, {"passed": False}]},
            {"id": "b", "category": "calculator", "runs": [{"passed": True}, {"passed": True}]},
        ]
        summary = summarize(results)
        self.assertEqual(summary["passed"], 3)
        self.assertEqual(summary["flaky_cases"], ["a"])


class JudgeSelectionTests(unittest.TestCase):
    def _client(self, live_models):
        from openai import OpenAIError

        class Completions:
            def create(self, model, **kwargs):
                if model not in live_models:
                    raise OpenAIError("gone")
                return object()

        class Model:
            def __init__(self, model_id):
                self.id = model_id

        class Models:
            def list(self):
                class Page:
                    data = [Model("vendor/listed-instruct"), Model("vendor/embedding-model")]

                return Page()

        class Client:
            class chat:
                completions = Completions()

            models = Models()

        return Client()

    def test_skips_dead_models_and_the_model_under_test(self):
        from backend.evals.judge import JUDGE_CANDIDATES, pick_judge_model

        live = {JUDGE_CANDIDATES[0], JUDGE_CANDIDATES[2]}
        with unittest.mock.patch.dict("os.environ", {}, clear=False) as env:
            env.pop("EVAL_JUDGE_MODEL", None)
            chosen = pick_judge_model(self._client(live), model_under_test=JUDGE_CANDIDATES[0])
        self.assertEqual(chosen, JUDGE_CANDIDATES[2])

    def test_no_live_candidate_raises(self):
        from backend.evals.judge import pick_judge_model

        with unittest.mock.patch.dict("os.environ", {}, clear=False) as env:
            env.pop("EVAL_JUDGE_MODEL", None)
            with self.assertRaises(RuntimeError):
                pick_judge_model(self._client(set()), model_under_test="x")

    def test_falls_back_to_listed_models(self):
        from backend.evals.judge import pick_judge_model

        with unittest.mock.patch.dict("os.environ", {}, clear=False) as env:
            env.pop("EVAL_JUDGE_MODEL", None)
            chosen = pick_judge_model(self._client({"vendor/listed-instruct"}), model_under_test="x")
        self.assertEqual(chosen, "vendor/listed-instruct")
