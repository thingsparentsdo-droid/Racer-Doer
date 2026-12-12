import ast
import json
import re
import subprocess
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent


def _load_functions(path, names, namespace):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    functions = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in names
    ]
    module = ast.Module(body=functions, type_ignores=[])
    exec(compile(module, str(path), "exec"), namespace)


def _load_ui_method(path):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    method = next(
        node
        for class_node in tree.body
        if isinstance(class_node, ast.ClassDef) and class_node.name == "AgentUI"
        for node in class_node.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "choose_prompt_option"
    )
    namespace = {}
    exec(
        compile(ast.Module(body=[method], type_ignores=[]), str(path), "exec"),
        namespace,
    )
    return namespace["choose_prompt_option"]


RACER_DOER = ROOT / "racer-doer.py"
UI_HANDLER = ROOT / "ui_handler.py"
RACER_NAMESPACE = {"ast": ast, "json": json, "re": re}
_load_functions(
    RACER_DOER,
    {
        "build_essay_page_choice_request",
        "parse_prompt_choice_request",
        "resolve_prompt_choice_request",
    },
    RACER_NAMESPACE,
)
CHOICE_METHOD = _load_ui_method(UI_HANDLER)


class FakeConsole:
    def __init__(self):
        self.lines = []

    def print(self, message):
        self.lines.append(str(message))


class FakePrompt:
    responses = []
    calls = []

    @classmethod
    def ask(cls, prompt, **kwargs):
        cls.calls.append((prompt, kwargs))
        return cls.responses.pop(0)


class FakeUI:
    def __init__(self):
        self.console = FakeConsole()
        self.info_messages = []

    def stop_live(self):
        pass

    def print_info(self, message):
        self.info_messages.append(message)


CHOICE_METHOD.__globals__["Prompt"] = FakePrompt


class CompileSmokeTests(unittest.TestCase):
    def test_all_repository_python_files_compile(self):
        excluded_parts = {".venv", "__pycache__"}
        python_files = [
            path
            for path in ROOT.rglob("*.py")
            if not excluded_parts.intersection(path.parts)
        ]
        self.assertTrue(python_files)
        for path in python_files:
            with self.subTest(path=path.relative_to(ROOT)):
                compile(
                    path.read_text(encoding="utf-8"),
                    str(path),
                    "exec",
                )

    def test_prompt_rewrite_template_formats_choice_object(self):
        messages = json.loads(
            (ROOT / "system_messages.json").read_text(encoding="utf-8")
        )
        formatted = messages["prompt_rewrite"].format(
            user_input="write an essay on space shuttles"
        )
        self.assertIn('{"question":', formatted)
        self.assertIn('"prompt":"Write a {choice} page essay."', formatted)


class PromptChoiceSmokeTests(unittest.TestCase):
    def test_parse_and_resolve_choice_request(self):
        parse = RACER_NAMESPACE["parse_prompt_choice_request"]
        resolve = RACER_NAMESPACE["resolve_prompt_choice_request"]
        request = parse(
            json.dumps({
                "question": "How many pages?",
                "choices": [1, 2, 3],
                "prompt": "Write a {choice} page essay.",
                "you_decide_prompt": "Choose an appropriate page count.",
            })
        )
        self.assertEqual(request["choices"], ["1", "2", "3"])
        self.assertEqual(
            resolve(request, {"kind": "value", "value": "2"}),
            "Write a 2 page essay.",
        )
        self.assertEqual(
            resolve(request, {"kind": "you_decide"}),
            "Choose an appropriate page count.",
        )

    def test_parse_fenced_choice_request(self):
        parse = RACER_NAMESPACE["parse_prompt_choice_request"]
        request = parse(
            "```json\n"
            '{"question":"How many pages?","choices":[1,2,3],'
            '"prompt":"Write a {choice} page essay.",'
            '"you_decide_prompt":"Choose an appropriate page count."}\n'
            "```"
        )
        self.assertEqual(request["choices"], ["1", "2", "3"])

    def test_essay_fallback_skips_explicit_lengths(self):
        build = RACER_NAMESPACE["build_essay_page_choice_request"]
        fallback = build("Write an essay about space shuttles.")
        self.assertEqual(
            fallback["question"],
            "How many pages should the essay be?",
        )
        self.assertIsNone(build("Write a 10 page essay."))
        self.assertIsNone(build("Write a 500 word essay."))
        self.assertIsNone(build("Write a report."))


class InstallerSmokeTests(unittest.TestCase):
    def test_installer_help(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "installer.py"), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Install Racer Doer", result.stdout)


class ChoiceUISmokeTests(unittest.TestCase):
    def setUp(self):
        FakePrompt.responses = []
        FakePrompt.calls = []

    def test_numbered_choice_maps_to_model_choice(self):
        FakePrompt.responses = ["2"]
        ui = FakeUI()
        selection = CHOICE_METHOD(
            ui,
            "How many pages?",
            ["1 page", "2 pages", "3 pages"],
        )
        self.assertEqual(
            selection,
            {"kind": "value", "value": "2 pages"},
        )
        self.assertEqual(
            FakePrompt.calls[0][1]["choices"],
            ["1", "2", "3", "C", "Y"],
        )
        self.assertIn("2) 2 pages", ui.console.lines)

    def test_custom_choice_reprompts_empty_value(self):
        FakePrompt.responses = ["C", "", "C", "formal"]
        ui = FakeUI()
        selection = CHOICE_METHOD(
            ui,
            "Which tone?",
            ["casual", "professional"],
        )
        self.assertEqual(
            selection,
            {"kind": "value", "value": "formal"},
        )
        self.assertEqual(
            ui.info_messages,
            ["Custom value cannot be empty."],
        )

    def test_you_decide_choice(self):
        FakePrompt.responses = ["Y"]
        ui = FakeUI()
        selection = CHOICE_METHOD(
            ui,
            "Which audience?",
            ["students", "experts"],
        )
        self.assertEqual(selection, {"kind": "you_decide"})


if __name__ == "__main__":
    unittest.main()
