import ast
import io
import json
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from ci_burst.cli import main
from ci_burst.controller import Controller
from ci_burst.errors import ProviderRefusal
from ci_burst.explain import REASONS, explain, render

from support import FakeAws, FakeObserver, observation_demand, quote, write_config

ROOT = Path(__file__).resolve().parents[1]
#: The controller and the adapters whose refusals it reports.
SOURCES = ("controller.py", "aws.py", "forgejo.py", "ledger.py", "config.py", "errors.py", "pause.py")


def _strings(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        yield node.value
    elif isinstance(node, ast.IfExp):
        yield from _strings(node.body)
        yield from _strings(node.orelse)
    elif isinstance(node, (ast.List, ast.Tuple)):
        for element in node.elts:
            yield from _strings(element)


def _reason_positions(tree):
    """The expressions that give a lower-case reason or note its value."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "append":
            if re.search(r"\b(reasons|notes)\b", ast.unparse(node.func.value)):
                yield from node.args
        elif isinstance(node, ast.keyword) and node.arg == "reason":
            yield node.value
        elif isinstance(node, ast.Assign) and re.search(r"\breasons?\b", ast.unparse(node.targets[0])):
            yield node.value
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and key.value in ("reason", "reasons"):
                    yield value
        elif isinstance(node, ast.FunctionDef) and node.name.endswith("_refusal"):
            yield from (child.value for child in ast.walk(node) if isinstance(child, ast.Return))


def emitted_codes():
    codes = set()
    for name in SOURCES:
        tree = ast.parse((ROOT / "ci_burst" / name).read_text(encoding="utf-8"))
        skipped = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.keyword) and n.arg == "pattern_name"}
        # Every UPPER_SNAKE literal in these modules is a refusal code, however it is passed on.
        codes.update(
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
            and id(node) not in skipped and re.fullmatch(r"[A-Z]+(_[A-Z]+)+", node.value)
        )
        for expression in _reason_positions(tree):
            codes.update(_strings(expression))
        if name == "errors.py":
            codes.update(text for n in tree.body if isinstance(n, ast.Assign) for text in _strings(n.value))
    return codes


class ReasonTableTests(unittest.TestCase):
    def test_every_emitted_code_has_an_owner_and_no_entry_is_dead(self):
        document = (ROOT / "docs" / "troubleshooting.md").read_text(encoding="utf-8")
        section = document.split("\n## Close an unresolved launch\n", 1)[1].split("\n## ", 1)[0]
        close_intent = set(re.findall(r"^\| `(\w+)` \|", section, re.MULTILINE))
        emitted = emitted_codes()
        self.assertEqual(emitted - close_intent - set(REASONS), set(), "add these to ci_burst/explain.py")
        self.assertEqual(set(REASONS) - emitted, set(), "nothing emits these")

    def test_an_unknown_code_is_printed(self):
        report = explain({"decision": "refused", "reasons": ["brand_new_code"]})
        self.assertIn("reason: brand_new_code - No explanation is recorded", render(report))


class ExplainCommandTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = str(write_config(self.root))

    def run_cli(self, arguments, aws=None, demand=1):
        def controller(config):
            return Controller(config, aws=aws, observer=FakeObserver(observation_demand(demand)), clock=lambda: 1_800_000_000.0)

        buffer = io.StringIO()
        with mock.patch("ci_burst.cli.Controller", controller), redirect_stdout(buffer):
            code = main([*arguments, "--config", self.config])
        return code, buffer.getvalue()

    def test_it_reads_what_plan_reads_and_writes_nothing(self):
        planned, explained = FakeAws(spot_quote=quote()), FakeAws(spot_quote=quote())
        self.run_cli(["plan"], planned)
        code, text = self.run_cli(["explain"], explained)
        self.assertEqual(code, 0, text)
        self.assertIn("decision: would_launch - ", text)
        self.assertIn("first_pool: eu-central-1a/t4g.small\n", text)
        self.assertEqual(explained.calls, planned.calls)
        self.assertEqual([path.name for path in self.root.iterdir()], ["deployment.toml"])

    def test_a_skipped_pool_is_named_with_its_reason_and_next_step(self):
        aws = FakeAws(spot_quote=quote(price_micros=900_000))
        code, text = self.run_cli(["explain", "--json"], aws)
        report = json.loads(text)
        above = next(reason for reason in report["reasons"] if reason["code"] == "spot_price_above_cap")
        self.assertEqual((code, report["decision"]), (2, "refused"))
        self.assertEqual(above["details"], ["eu-central-1a/t4g.small"])
        self.assertEqual(above["next_step"], REASONS["spot_price_above_cap"][1])

    def test_an_unresolved_launch_is_what_apply_handles_first(self):
        for limit, decision in ((1, "wait"), (2, "would_launch")):
            with self.subTest(decision=decision):
                (self.root / "state.sqlite3").unlink(missing_ok=True)
                self.config = str(write_config(self.root, config={"controller": {"max_instances": limit}}))
                aws = FakeAws(spot_quote=quote())
                aws.run_error = ProviderRefusal("AWS_UNCERTAIN", "ReadTimeout", uncertain=True)
                self.run_cli(["apply"], aws)
                report = json.loads(self.run_cli(["explain", "--json"], aws, demand=limit)[1])
                self.assertEqual(report["decision"], decision)
                self.assertIn("unresolved launch", report["summary"])
                self.assertIn("Close an unresolved launch", report["next_step"])
                for reason in report["reasons"]:
                    if reason["code"] == "slot_busy":
                        self.assertIn("Close an unresolved launch", reason["next_step"])

    def test_a_ledger_that_cannot_be_opened_is_not_called_damaged(self):
        (self.root / "state.sqlite3").mkdir()
        report = json.loads(self.run_cli(["explain", "--json"], FakeAws())[1])
        reason = report["reasons"][0]
        self.assertEqual(reason["code"], "STATE_UNREADABLE")
        self.assertIn("locked", reason["meaning"])
        self.assertIn("only if an integrity check shows damage", reason["next_step"])

    def test_a_refusal_raised_before_a_plan_result_is_explained(self):
        self.config = str(self.root / "absent.toml")
        code, text = self.run_cli(["explain"])
        self.assertEqual(code, 2)
        self.assertIn("reason: CONFIG_MISSING [", text)
        self.assertIn(f"  next: {REASONS['CONFIG_MISSING'][1]}\n", text)


if __name__ == "__main__":
    unittest.main()
