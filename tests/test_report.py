import io
import json
import os
import re
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

from ci_burst import pause, report
from ci_burst.cli import main
from ci_burst.config import load
from ci_burst.cost import CostModel
from ci_burst.errors import Refusal
from ci_burst.export import MAX_CONFIG_HISTORY_BYTES, _record_config
from ci_burst.ledger import Ledger, current_window

from support import write_config

ROOT = Path(__file__).resolve().parents[1]
#: 2027-01-15 08:00:00 UTC.
NOW = 1_800_000_000
DAY = 86400
HOSTILE = "\"'><script>alert(1)</script><img src=x onerror=alert(1)>"


class Page(HTMLParser):
    """The tags, attributes and text of a page."""

    def __init__(self, text):
        super().__init__()
        self.tags, self.attributes, self.text = [], [], ""
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        self.attributes.extend((tag, *pair) for pair in attrs)

    def handle_data(self, data):
        self.text += " ".join(data.split()) + " "


def strings_replaced(value, text):
    """Replace every text value except an amount, which this product formats itself."""
    if isinstance(value, dict):
        return {key: strings_replaced(inner, text) for key, inner in value.items()}
    if isinstance(value, list):
        return [strings_replaced(inner, text) for inner in value]
    return text if isinstance(value, str) and not re.fullmatch(r"\d+\.\d{6}", value) else value


class ReportCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.database = self.state / "state.sqlite3"
        self.export = self.state / "export"
        self.export.mkdir()
        self.history = self.export / "config-history.ndjson"
        self.page = self.root / "page" / "index.html"
        self.page.parent.mkdir()
        self.config_path = self.configure()
        self.rows = 0

    def configure(self, **overrides):
        return write_config(self.root, config={"state": {"database": str(self.database)}} | overrides)

    def launch(self, created, state="terminal", *, instance=True, settled=1_000_000, ended=None):
        """Add one operation that was admitted at ``created``."""
        self.rows += 1
        name = f"{self.rows:032x}"
        ledger = Ledger(self.database, clock=lambda: created).connect()
        with ledger.transaction():
            ledger.new_operation(
                operation_id=name, client_token=name, request={}, request_sha256="0" * 64,
                expires_at=created + 3600, reservation_micros=600_000, window_start=current_window(created, DAY),
                region="eu-central-1", account="000000000000", price_micros=20_000, admitted_lifetime_seconds=3600,
            )
            ledger.set_state(name, state, instance_id=f"i-{self.rows:017x}" if instance else None,
                             updated_at=created + 600 if ended is None else ended)
            if settled is not None:
                ledger.settle(name, settled, created + 600)
        ledger.close()

    def heartbeat(self, when):
        record = self.export / "observed.json"
        record.write_text("not read by the report")
        os.utime(record, (when, when))

    def record(self, now=NOW, **overrides):
        """Write one history line exactly as ``export`` does."""
        self.configure(**overrides)
        _record_config(self.history, load(self.config_path), now)

    def build(self, now=NOW):
        return report.build(load(self.config_path), now)

    def render(self, now=NOW):
        return Page(report.render_html(self.build(now)))

    def run_cli(self, *arguments):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = main(["report", "--config", str(self.config_path), *arguments])
        return code, buffer.getvalue()


class StateTests(ReportCase):
    def test_the_first_lines_give_the_time_and_the_workers_out_of_the_limit(self):
        self.configure(controller={"max_instances": 6})
        self.launch(NOW - 60, "running", settled=None)
        self.launch(NOW - 60, "uncertain", instance=False, settled=None)
        self.launch(NOW - 7200)
        self.heartbeat(NOW - 60)
        text = self.render().text
        self.assertIn("2 of 6 workers", text)
        self.assertIn("2027-01-15 08:00 UTC", text)
        self.assertLess(text.index("2 of 6 workers"), text.index("Estimated cost"))
        self.assertEqual(self.build()["warnings"], [])

    def test_old_missing_and_future_export_data_is_a_warning_on_the_page(self):
        self.launch(NOW - 60)
        for when, expected in ((NOW - 7200, "2 hours"), (None, "no export"), (NOW + 7200, "clock")):
            with self.subTest(expected):
                (self.export / "observed.json").unlink(missing_ok=True)
                if when is not None:
                    self.heartbeat(when)
                self.assertRegex(" ".join(self.build()["warnings"]).lower(), expected)
                self.assertIn(self.build()["warnings"][0], self.render().text)

    def test_a_missing_export_record_says_nothing_about_the_history(self):
        # An export whose cloud call failed has recorded the settings and saved no record.
        self.record()
        warning = " ".join(self.build()["warnings"])
        self.assertIn("no export has completed", warning)
        self.assertNotIn("settings", warning)
        self.assertIn("The history begins at", self.render().text)

    def test_an_export_time_outside_the_calendar_still_gives_a_page(self):
        self.launch(NOW - 60)
        self.heartbeat(10**17)
        self.assertIn("Check the clock", self.render().text)

    def test_an_old_controller_record_warns_about_the_worker_count(self):
        self.launch(NOW - 60)
        self.heartbeat(NOW)
        ledger = Ledger(self.database).connect()
        ledger.record_fleet_observation(
            observed_at=NOW - 7200, contract="c", running_attempts=0, active_registrations=0, offline_registrations=0
        )
        ledger.close()
        self.assertRegex(" ".join(self.build()["warnings"]), "controller.*2 hours")

    def test_without_a_ledger_the_page_says_so_and_creates_nothing(self):
        shutil.rmtree(self.state)
        text = self.render().text
        self.assertIn("no ledger", text)
        self.assertIn("no configuration history", text)
        self.assertIsNone(self.build()["costs"])
        self.assertFalse(self.state.exists())


class RunningTests(ReportCase):
    def peaks(self):
        return {slot["start"][11:16]: slot["workers"] for slot in self.build()["running"] if slot["workers"]}

    def test_each_quarter_of_an_hour_has_the_most_workers_at_the_same_time(self):
        self.launch(NOW - 7200, ended=NOW - 6900)  # 06:00 to 06:05
        self.launch(NOW - 6900, ended=NOW - 5400)  # replaces it at 06:05, ends at 06:30
        self.launch(NOW - 6000, ended=NOW - 5700)  # 06:20 to 06:25
        self.launch(NOW - 6000, "failed", instance=False, settled=None)
        self.launch(NOW - 600, "running", settled=None)
        self.launch(NOW - 60, "uncertain", instance=False, settled=None)
        self.assertEqual(self.peaks(), {"06:00": 1, "06:15": 2, "07:45": 2, "08:00": 2})

    def test_the_chart_is_the_last_96_slots_and_keeps_a_worker_that_started_before_them(self):
        self.launch(NOW - 2 * DAY, ended=NOW - 2 * DAY + 60)
        self.launch(NOW - DAY - 60, ended=NOW - DAY + 1000)
        slots = self.build()["running"]
        self.assertEqual((len(slots), slots[0]["start"], slots[-1]["start"]),
                         (96, "2027-01-14T08:15:00Z", "2027-01-15T08:00:00Z"))
        self.assertEqual([slot["workers"] for slot in slots[:3]], [1, 0, 0])

    def test_an_unresolved_launch_older_than_the_reported_days_is_in_every_slot(self):
        self.launch(NOW - 40 * DAY, "uncertain", instance=False, settled=None)
        report_ = self.build()
        self.assertEqual({slot["workers"] for slot in report_["running"]}, {report_["workers"]})

    def test_the_last_slot_agrees_with_the_first_line_after_a_clock_step(self):
        self.launch(NOW + 2 * DAY, "running", settled=None)
        self.launch(NOW - 60, ended=NOW - 7200)
        report_ = self.build()
        self.assertEqual((report_["running"][-1]["workers"], report_["workers"]), (1, 1))
        self.assertEqual(min(slot["workers"] for slot in report_["running"]), 0)


class CostTests(ReportCase):
    def test_days_and_totals_come_from_the_ledger_and_its_cost_model(self):
        self.launch(NOW - 30 * DAY)  # outside the 30 days
        self.launch(NOW - 29 * DAY)
        self.launch(NOW - 6 * DAY, settled=2_000_000)
        self.launch(NOW - 3600, settled=250_000)
        self.launch(NOW - 3600, "failed", instance=False, settled=None)
        self.launch(NOW - 1800, "running", settled=None)
        costs = self.build()["costs"]
        ledger = Ledger(self.database).connect(read_only=True)
        self.addCleanup(ledger.close)
        config = load(self.config_path)
        window = ledger.window_totals(current_window(NOW, DAY), CostModel.from_config(config), NOW, DAY)
        self.assertEqual(costs["window"]["spend"], report.format_money(window["spend"]))
        self.assertEqual(costs["window"]["committed"], report.format_money(window["committed"]))
        self.assertEqual(costs["today"], costs["window"]["spend"])  # the window is one UTC day here
        self.assertEqual(costs["today"], "0.260000")
        self.assertEqual(costs["last_7_days"], "2.260000")
        self.assertEqual(costs["last_30_days"], "3.260000")
        self.assertEqual(len(costs["days"]), 30)
        self.assertEqual(costs["days"][0], {"day": "2027-01-15", "workers": 2, "cost": "0.260000"})
        self.assertEqual(costs["days"][-1], {"day": "2026-12-17", "workers": 1, "cost": "1.000000"})

    def test_an_edited_window_length_keeps_the_spend_of_the_new_window(self):
        self.launch(NOW - 3600, settled=250_000)  # 07:00, admitted in the window of one day
        self.configure(budget={"window_seconds": 21_600})
        window = self.build()["costs"]["window"]
        self.assertEqual((window["start"], window["spend"]), ("2027-01-15T06:00:00Z", "0.250000"))

    def test_the_page_rounds_an_amount_and_never_hides_a_small_one(self):
        for exact, shown in (("0.000000", "0.00"), ("0.004000", "under 0.01"), ("2.086258", "2.09")):
            self.assertEqual(report._amount(exact), shown)

    def test_a_launch_that_is_dated_after_a_clock_step_counts_as_today(self):
        self.launch(NOW + 2 * DAY)
        days = self.build()["costs"]["days"]
        self.assertEqual((days[0]["workers"], days[-2]["workers"]), (1, 0))

    def test_only_an_ended_worker_without_a_settled_cost_is_unsettled(self):
        self.launch(NOW - 60, "failed", instance=False, settled=None)
        self.launch(NOW - 60, "running", settled=None)
        self.launch(NOW - 60)
        self.assertEqual(self.build()["costs"]["unsettled"], 0)
        self.launch(NOW - 60, settled=None)
        self.assertEqual(self.build()["costs"]["unsettled"], 1)

    def test_every_cost_block_is_labelled_an_estimate(self):
        self.launch(NOW - 60)
        text = self.render().text
        self.assertIn("ESTIMATE", text)
        self.assertIn("not the AWS bill", text)
        self.assertIn("Estimated cost per day", text)
        self.assertIn("not the AWS bill", self.build()["costs"]["note"])

    def test_the_cost_note_names_the_configured_hourly_rate_as_included(self):
        self.configure(budget={"incidental_per_hour": "0.005"})
        self.launch(NOW - 3600, "running", settled=None)
        costs = self.build()["costs"]
        self.assertEqual(costs["today"], "0.025000")  # one hour: 0.02 price and 0.005 rate
        included, excluded = costs["note"].split("It does not include")
        self.assertIn("incidental_per_hour", included)
        self.assertNotIn("disk", excluded)

    def test_a_request_that_is_nested_too_deeply_refuses(self):
        self.launch(NOW - 60, "running", settled=None)
        connection = sqlite3.connect(self.database)
        connection.execute("UPDATE operations SET request_json = ?", ("[" * 200_000,))
        connection.commit()
        connection.close()
        with self.assertRaises(Refusal) as raised:
            self.build()
        self.assertEqual(raised.exception.reason, "STATE_UNREADABLE")

    def test_a_row_that_cannot_be_priced_or_too_many_rows_refuse(self):
        self.launch(NOW - 60)
        self.launch(NOW - 60)
        with mock.patch.object(report, "MAX_OPERATIONS", 1), self.assertRaises(Refusal) as raised:
            self.build()
        self.assertEqual(raised.exception.reason, "STATE_UNREADABLE")
        connection = sqlite3.connect(self.database)
        connection.execute("UPDATE operations SET created_at = 'text'")
        connection.commit()
        connection.close()
        with self.assertRaises(Refusal) as raised:
            self.build()
        self.assertEqual(raised.exception.reason, "STATE_UNREADABLE")


class HistoryTests(ReportCase):
    def test_changes_are_newest_first_with_the_old_and_the_new_value(self):
        self.record(NOW - 300)
        self.record(NOW - 200, controller={"max_instances": 4})
        self.record(NOW - 100, controller={"max_instances": 6}, budget={"allowance": "42.50"})
        history = self.build()["history"]
        self.assertEqual(
            [(change["setting"], change["old"], change["new"]) for change in history["changes"]],
            [("controller.max_instances", 4, 6), ("budget.allowance", "10.000000", "42.500000"),
             ("controller.max_instances", 1, 4)],
        )
        self.assertEqual(history["changes"][0]["seen"], "2027-01-15T07:58:20Z")
        self.assertTrue(history["current_settings_recorded"])
        self.assertNotIn("not in the history yet", self.render().text)

    def test_a_fleet_at_the_ceiling_is_part_of_the_history(self):
        self.record(NOW - 100)
        self.record(NOW, controller={"max_instances": 16})
        history = self.build()["history"]
        self.assertEqual(history["damaged_lines"], 0)
        self.assertEqual([(c["old"], c["new"]) for c in history["changes"]], [(1, 16)])

    def test_only_a_change_that_is_still_in_force_has_a_command_that_restores_it(self):
        for workers, price in ((6, "0.1200"), (4, "0.1200"), (2, "0.0850")):
            self.record(controller={"max_instances": workers}, aws={"max_spot_price": price})
        self.assertEqual([change["restore"] for change in self.build()["history"]["changes"]], [
            "ci-burst-settings controller.max_instances=4 --expect controller.max_instances=2",
            "ci-burst-settings aws.max_spot_price=0.12 --expect aws.max_spot_price=0.085",
            None,
        ])
        self.assertIn("Restore: ci-burst-settings aws.max_spot_price=0.12 --expect", self.render().text)
        # The value 2 comes back: the older change to 2 stays replaced.
        for workers in (4, 2):
            self.record(controller={"max_instances": workers}, aws={"max_spot_price": "0.0850"})
        self.assertEqual([bool(change["restore"]) for change in self.build()["history"]["changes"]], [True, False, False, True, False])

    def test_the_page_says_when_the_current_settings_are_not_recorded_yet(self):
        self.record()
        self.configure(controller={"max_instances": 5})
        self.assertFalse(self.build()["history"]["current_settings_recorded"])
        self.assertIn("not in the history yet", self.render().text)

    def test_another_setting_shows_only_that_it_changed(self):
        self.record(NOW - 100)
        self.record(NOW, forgejo={"base_url": "https://other-forge.example", "repository": "other-owner/other-repo"})
        self.assertEqual([c["setting"] for c in self.build()["history"]["changes"]], ["other settings"])
        for form in ("json", "html"):
            shown = self.run_cli("--format", form)[1]
            for private in ("forge.example", "forgejo.example", "other-owner", "owner/repo", "CI_BURST_TEST_TOKEN"):
                self.assertNotIn(private, shown)

    def test_a_damaged_or_hostile_line_is_counted_and_never_shown(self):
        self.record(NOW - 100)
        good = json.loads(self.history.read_text())
        bad = [
            b"{half", b"\xff\xfe", b"[]", b"[" * 100_000, b'{"ts": 1, "ts": 2}',
            *(json.dumps(good | change).encode() for change in (
                {"controller.max_instances": "4; touch /tmp/x"}, {"controller.max_instances": True},
                {"budget.allowance": "1$(reboot)"}, {"budget.allowance": "9" * 3000}, {"aws.max_spot_price": 1.5},
                {"aws.instance_types": [HOSTILE]}, {"aws.instance_types": "m8g.xlarge"},
                {"aws.launch_template_version": 10**9}, {"other_settings_sha256": HOSTILE}, {"ts": HOSTILE},
                {"controller.max_instances": 17}, {"controller.min_queue_wait_seconds": 3601},
                {"aws.launch_template_version": 0}, {"aws.instance_types": None},
            )),
        ]
        with self.history.open("ab") as stream:
            stream.write(b"\n".join(bad) + b"\n")
        self.record(NOW, controller={"max_instances": 3})
        history = self.build()["history"]
        self.assertEqual(history["damaged_lines"], len(bad))
        self.assertEqual([(c["old"], c["new"]) for c in history["changes"]], [(1, 3)])
        for form in ("json", "html"):
            shown = self.run_cli("--format", form)[1]
            for text in ("touch /tmp", "reboot", "alert(1)", "9999"):
                self.assertNotIn(text, shown)
        self.assertIn(f"{len(bad)} damaged", self.render().text)

    def test_a_history_that_cannot_be_read_is_named_and_a_link_is_not_followed(self):
        target = self.root / "target"
        target.write_text("target-content")
        for name, create in (
            ("fifo", lambda: os.mkfifo(self.history)),
            ("link", lambda: self.history.symlink_to(target)),
            ("oversized", lambda: self.history.write_bytes(bytes(MAX_CONFIG_HISTORY_BYTES + 1))),
        ):
            with self.subTest(name):
                self.history.unlink(missing_ok=True)  # also after a failed case: a write to the FIFO would block
                create()
                self.assertEqual(self.build()["history"]["state"], "unreadable")
                text = self.render().text
                self.assertIn("cannot be read", text)
                self.assertIn("until a person removes", text)
                self.assertNotIn("next run of export", text)
                with self.assertRaises(OSError):  # the claim on the page is true
                    self.record()

    def test_rows_and_page_stay_bounded_with_a_full_history(self):
        self.record()
        line = json.loads(self.history.read_text())
        long = [f"{letter * 30}.{letter * 30}" for letter in "abcd"]
        lines, size = [], 0
        while True:
            index = len(lines)
            text = json.dumps(line | {
                "controller.max_instances": index % 9, "aws.instance_types": long if index % 2 else long[::-1],
                "budget.allowance": f"{10**9 + index}.000001", "aws.launch_template_version": index % 9 + 1,
            })
            size += len(text) + 1
            if size > MAX_CONFIG_HISTORY_BYTES:
                break
            lines.append(text)
        self.history.write_text("\n".join(lines) + "\n")
        for day in range(30):
            self.launch(NOW - day * DAY)
        history = self.build()["history"]
        self.assertEqual(len(history["changes"]), report.HISTORY_ROWS)
        self.assertGreater(history["older_changes"], 100)
        self.assertIn(f"{history['older_changes']} older", self.render().text)
        self.assertLess(len(report.render_html(self.build())), 64 * 1024)


class PageTests(ReportCase):
    def test_the_page_has_no_script_no_form_and_no_external_resource(self):
        self.launch(NOW - 60)
        self.record()
        page = self.render()
        self.assertLessEqual(set(page.tags), {
            "html", "head", "meta", "title", "style", "body", "h1", "h2", "p", "strong", "div", "table", "thead",
            "tbody", "tr", "th", "td", "span", "dl", "dt", "dd", "pre", "a", "br", "code", "h3", "details", "summary",
        })
        metas = [dict(pair[1:] for pair in [item]) for item in page.attributes if item[0] == "meta"]
        content = " ".join(str(value) for meta in metas for value in meta.values())
        self.assertIn(
            "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'", content
        )
        self.assertIn("noindex", content)
        self.assertIn("width=device-width", content)
        for tag, name, value in page.attributes:
            self.assertNotIn(name, ("src", "srcset", "action", "background"))
            self.assertFalse(name.startswith("on"), name)
            if name == "href":
                self.assertEqual(tag, "a")
                self.assertTrue(value.startswith("https://github.com/mikomiel/ci-burst/blob/main/docs/"), value)
        self.assertNotIn("url(", report.render_html(self.build()))

    def test_every_text_value_is_escaped(self):
        self.launch(NOW - 60)
        self.heartbeat(NOW - 7200)
        self.record(NOW - 100)
        self.record(NOW, controller={"max_instances": 2}, aws={"instance_types": ["m8g.xlarge"]})
        clean = self.build()
        hostile = strings_replaced(clean, HOSTILE)
        page = report.render_html(hostile)
        self.assertIn("&lt;script&gt;", page)
        self.assertNotIn("<script", page)
        self.assertNotIn("<img", page)
        self.assertEqual(set(Page(page).tags), set(Page(report.render_html(clean)).tags))

    def test_the_charts_have_a_column_for_each_value_and_the_current_limit(self):
        self.configure(controller={"max_instances": 6})
        self.launch(NOW - 60, "running", settled=None)
        page = self.render()
        columns = [value for _, name, value in page.attributes if name == "data-value"]
        self.assertEqual(len(columns), 96 + 30 + 30)
        self.assertEqual(columns[95], "01-15 08:00 UTC: at most 1 workers")
        self.assertEqual(columns[125], "2027-01-15: 1 workers")
        self.assertIn("limit now 6", page.text)
        names = [value for _, name, value in page.attributes if name == "aria-label"]
        self.assertIn("Workers per day. Highest: 2027-01-15: 1 workers.", names)

    def test_the_scale_of_a_chart_covers_its_values_in_round_steps(self):
        for top, whole, ticks in ((0, True, [0, 1]), (2, True, [0, 1, 2]), (16, True, [0, 5, 10, 15, 20]),
                                  (0.3, False, [0, 0.1, 0.2, 0.3]), (10**18, True, [0, 2e17, 4e17, 6e17, 8e17, 1e18])):
            with self.subTest(top):
                for expected, tick in zip(ticks, report._axis(top, whole), strict=True):
                    self.assertAlmostEqual(tick, expected)

    def test_the_page_says_how_it_ages(self):
        self.assertRegex(self.render().text, r"more than 15 minutes ago.*old")

    def test_a_change_of_the_price_preference_is_shown_in_both_directions(self):
        types = {"instance_types": ["m8g.xlarge", "r8g.xlarge"]}
        self.record(NOW - 200, aws=types)
        self.record(NOW - 100, aws=types | {"prefer_cheaper_by_percent": 5})
        self.record(NOW, aws=types)
        built = self.build()
        history = built["history"]
        self.assertEqual(
            [(change["setting"], change["old"], change["new"]) for change in history["changes"]],
            [("aws.prefer_cheaper_by_percent", 5, 0), ("aws.prefer_cheaper_by_percent", 0, 5)],
        )
        self.assertTrue(history["current_settings_recorded"])
        self.assertEqual(history["damaged_lines"], 0)
        self.assertEqual(built["settings"]["aws.prefer_cheaper_by_percent"], 0)

    def test_each_setting_has_its_value_and_a_sentence(self):
        self.configure(
            controller={"max_instances": 6, "min_queue_wait_seconds": 45}, budget={"allowance": "42.50"},
            aws={"max_spot_price": "0.12", "launch_template_version": 7, "instance_types": ["m8g.xlarge", "r8g.xlarge"]},
        )
        text = self.render().text
        for value in ("6", "45", "42.50", "0.12", "7", "m8g.xlarge, r8g.xlarge", "eu-central-1"):
            self.assertRegex(text, rf"(^|\s){re.escape(value)}\s")
        self.assertEqual(set(self.build()["settings"]), set(report.SETTINGS))

    def test_the_template_version_says_that_a_zone_can_have_its_own(self):
        self.configure(aws={"launch_template_version": 9, "availability_zones": [
            {"zone": "eu-central-1a", "subnet_id": "subnet-0123456789abcdef0", "launch_template_version": 3},
        ]})
        self.assertRegex(self.render().text, r"aws\.launch_template_version 9 [^.]*zone that has its own")

    def test_the_stop_procedure_is_the_one_of_the_container_guide(self):
        guide = (ROOT / "docs" / "container.md").read_text(encoding="utf-8").split("\n## Rollback\n", 1)[1]
        block = re.search(r"```sh\n(.*?)```", guide, re.S).group(1)
        commands = [line.split("#")[0].strip() for line in block.splitlines() if line.strip()]
        self.assertEqual(list(report.STOP_COMMANDS), commands)
        text = self.render().text
        for command in commands:
            self.assertIn(command, text)


class PauseTests(ReportCase):
    def setUp(self):
        super().setUp()
        self.pause_file = self.root / "pause" / "pause.json"
        self.pause_file.parent.mkdir()
        patcher = mock.patch.object(pause, "PAUSE_FILE", self.pause_file)
        patcher.start()
        self.addCleanup(patcher.stop)

    def pause(self, **overrides):
        state = {"version": 1, "since": NOW - 60, "until": NOW + 3600, "reason": "router work"} | overrides
        self.pause_file.write_text(json.dumps(state))

    def test_the_report_and_the_top_of_the_page_show_the_pause_with_an_escaped_reason(self):
        self.pause(reason=HOSTILE)
        document = self.build()
        self.assertEqual(document["pause"], {"until": NOW + 3600, "reason": HOSTILE})
        page = report.render_html(document)
        self.assertNotIn("<script", page)
        self.assertNotIn("<img", page)
        text = Page(page).text
        warning = f"New workers are paused until 2027-01-15T09:00:00Z. Reason: {HOSTILE}"
        self.assertIn(warning, text)
        self.assertLess(text.index(warning), text.index("Estimated cost"))
        self.assertEqual(document["warnings"][0], warning)

    def test_no_pause_and_an_ended_pause_say_nothing(self):
        for until in (None, NOW):
            with self.subTest(until=until):
                if until is not None:
                    self.pause(until=until)
                self.assertNotIn("pause", self.build())
                self.assertNotIn("paused", self.render().text)

    def test_an_unreadable_state_warns_and_does_not_refuse(self):
        self.pause_file.write_text("{")
        self.assertEqual(self.build()["pause"], {"unreadable": True})
        self.assertIn("paused because the pause state cannot be read", self.render().text)
        self.assertEqual(self.run_cli("--format", "html", "--output", str(self.page))[0], 0)


class CommandTests(ReportCase):
    def setUp(self):
        super().setUp()
        self.launch(NOW - 60)
        self.record()

    def snapshot(self):
        return {str(p): (p.stat().st_mtime_ns, p.read_bytes()) for p in self.state.rglob("*") if p.is_file()}

    def test_it_prints_json_by_default_and_reads_only_local_files(self):
        before = self.snapshot()
        forbidden = AssertionError("the report must not use this")
        with (
            mock.patch.dict("os.environ", {}, clear=True),
            mock.patch.object(socket, "socket", side_effect=forbidden),
            mock.patch("ci_burst.cli.Controller", side_effect=forbidden),
            mock.patch("ci_burst.export.Aws", side_effect=forbidden),
        ):
            code, text = self.run_cli()
            self.assertEqual(self.run_cli("--format", "html")[0], 0)
        self.assertEqual((code, json.loads(text)["decision"]), (0, "reported"))
        self.assertEqual(self.snapshot(), before)

    def test_output_replaces_the_page_with_mode_0644_and_leaves_no_other_file(self):
        self.page.write_text("old page")
        self.page.chmod(0o600)
        before = self.page.stat().st_ino
        code, text = self.run_cli("--format", "html", "--output", str(self.page))
        self.assertEqual((code, json.loads(text)), (0, {"decision": "reported", "output": str(self.page)}))
        self.assertTrue(self.page.read_text().startswith("<!doctype html>"))
        self.assertEqual(stat.S_IMODE(self.page.stat().st_mode), 0o644)
        self.assertNotEqual(self.page.stat().st_ino, before)
        self.assertEqual(os.listdir(self.page.parent), ["index.html"])

    def test_output_refuses_a_link_a_directory_and_a_missing_directory(self):
        target = self.root / "target"
        target.write_text("untouched")
        self.page.symlink_to(target)
        for path in (self.page, self.page.parent, self.root / "missing" / "index.html"):
            with self.subTest(path.name):
                code, text = self.run_cli("--format", "html", "--output", str(path))
                self.assertEqual((code, json.loads(text)["error"]["reason"]), (2, "OUTPUT_REFUSED"))
        self.assertEqual(target.read_text(), "untouched")
        self.assertTrue(self.page.is_symlink())
        self.assertFalse((self.root / "missing").exists())

    def test_output_refuses_the_inputs_of_the_report(self):
        self.heartbeat(NOW)
        before, settings = self.snapshot(), self.config_path.read_bytes()
        alias = self.root / "alias"
        alias.symlink_to(self.state)
        for path in (self.config_path, self.database, self.history, self.export / "observed.json",
                     self.state / "index.html", alias / self.database.name):
            with self.subTest(path.name):
                code, text = self.run_cli("--format", "html", "--output", str(path))
                self.assertEqual((code, json.loads(text)["error"]["reason"]), (2, "OUTPUT_REFUSED"))
        self.assertTrue((self.snapshot(), self.config_path.read_bytes()) == (before, settings))
        # The same files through a linked name in the configuration.
        self.database = alias / self.database.name
        self.configure()
        code, _ = self.run_cli("--output", str(self.state / "state.sqlite3"))
        self.assertEqual(code, 2)
        self.assertTrue(self.snapshot() == before)
        # A linked export directory.
        self.export.rename(self.root / "elsewhere")
        self.export.symlink_to(self.root / "elsewhere")
        self.assertEqual(self.run_cli("--output", str(self.root / "elsewhere" / "observed.json"))[0], 2)

    def test_output_refuses_the_pause_directory(self):
        directory = self.root / "pause"
        directory.mkdir()
        (directory / "pause.json").write_text("untouched")
        (self.root / "pause-alias").symlink_to(directory)
        with mock.patch.object(pause, "PAUSE_FILE", directory / "pause.json"):
            for path in (directory / "pause.json", directory / "index.html", self.root / "pause-alias" / "pause.json"):
                with self.subTest(path=str(path)):
                    code, text = self.run_cli("--format", "html", "--output", str(path))
                    self.assertEqual((code, json.loads(text)["error"]["reason"]), (2, "OUTPUT_REFUSED"))
        self.assertEqual(os.listdir(directory), ["pause.json"])
        self.assertEqual((directory / "pause.json").read_text(), "untouched")

    def test_an_unreadable_configuration_or_ledger_leaves_the_old_page(self):
        self.page.write_text("old page")
        good = self.config_path.read_text()
        for reason, damage in (
            ("CONFIG_INVALID", lambda: self.config_path.write_text("not toml [")),
            ("STATE_UNREADABLE", lambda: self.database.write_bytes(b"not a database" * 100)),
        ):
            with self.subTest(reason):
                self.config_path.write_text(good)
                damage()
                code, text = self.run_cli("--format", "html", "--output", str(self.page))
                self.assertEqual((code, json.loads(text)["error"]["reason"]), (2, reason))
                self.assertEqual(self.page.read_text(), "old page")
                self.assertEqual(os.listdir(self.page.parent), ["index.html"])

    def test_a_failed_write_leaves_the_old_page_and_no_temporary_file(self):
        self.page.write_text("old page")
        with mock.patch("ci_burst.export.os.replace", side_effect=OSError("disk")):
            code, _ = self.run_cli("--format", "html", "--output", str(self.page))
        self.assertEqual((code, self.page.read_text(), os.listdir(self.page.parent)), (1, "old page", ["index.html"]))

    def test_a_journal_of_a_crashed_writer_refuses_and_is_left_for_the_next_apply(self):
        # A hot journal needs a rollback, which a read-only reader cannot do.
        writer = sqlite3.connect(self.database, isolation_level=None)
        self.addCleanup(writer.close)
        writer.execute("PRAGMA cache_size=1")
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("CREATE TABLE filler (data BLOB)")
        for _ in range(50):
            writer.execute("INSERT INTO filler VALUES (zeroblob(4096))")
        crashed = self.root / "crashed"
        crashed.mkdir()
        for name in ("state.sqlite3", "state.sqlite3-journal"):
            shutil.copy(self.state / name, crashed / name)
        writer.execute("ROLLBACK")
        self.database = crashed / "state.sqlite3"
        self.configure()
        before = {p.name: p.read_bytes() for p in crashed.iterdir()}
        code, text = self.run_cli("--format", "html", "--output", str(self.page))
        self.assertEqual((code, json.loads(text)["error"]["reason"]), (2, "STATE_UNREADABLE"))
        self.assertFalse(self.page.exists())
        self.assertEqual({p.name: p.read_bytes() for p in crashed.iterdir()}, before)

    def test_it_reads_a_state_directory_that_it_cannot_write(self):
        # File modes do not bind root, so root runs the command as another user.
        user = {"user": 65534, "group": 65534, "extra_groups": []} if os.geteuid() == 0 else {}
        self.root.chmod(0o755)
        self.page.parent.chmod(0o777)
        paused = self.root / "pause"
        paused.mkdir()
        now = int(time.time())
        (paused / "pause.json").write_text(json.dumps({"version": 1, "since": now, "until": now + 3600, "reason": "router work"}))
        for path in (self.state, *self.state.rglob("*"), paused, paused / "pause.json"):
            path.chmod(0o555 if path.is_dir() else 0o444)
        self.addCleanup(lambda: [p.chmod(0o755) for p in (self.state, self.export, paused)])
        def run(*arguments):
            return subprocess.run([sys.executable, *arguments], cwd=ROOT, capture_output=True, text=True, **user)

        try:
            probe = run("-c", "import os, sys, ci_burst; print(os.access(sys.argv[1], os.W_OK))", str(self.state))
        except PermissionError:
            probe = None
        if probe is None or probe.returncode:
            self.skipTest("another user cannot start this interpreter or read this checkout")
        self.assertEqual(probe.stdout, "False\n")
        # The command in its own process, with the pause path replaced there, so it never reads the one of this host.
        command = (
            "import sys; from pathlib import Path; from ci_burst import cli, pause; "
            "pause.PAUSE_FILE = Path(sys.argv[1]); sys.exit(cli.main(sys.argv[2:]))"
        )
        done = run("-c", command, str(paused / "pause.json"), "report", "--config", str(self.config_path),
                   "--format", "html", "--output", str(self.page))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("Estimated cost per day", self.page.read_text())
        self.assertIn("Reason: router work", self.page.read_text())

    def test_the_time_of_the_page_is_the_time_of_the_run(self):
        made = json.loads(self.run_cli()[1])["generated_at"]
        self.assertLess(abs(time.time() - report._seconds(made)), 60)


class WatchedTypeReportTests(ReportCase):
    def test_the_watch_settings_are_shown_and_recorded_only_when_set(self):
        types = {"instance_types": ["m8g.xlarge"]}
        self.record(NOW - 100, aws=types)
        self.assertNotIn("aws.watch_", self.history.read_text())
        self.record(NOW, aws=types | {"watch_instance_types": ["m6g.xlarge"], "watch_saving_percent": 7})
        built = self.build()
        self.assertEqual(built["history"]["damaged_lines"], 0)
        self.assertTrue(built["history"]["current_settings_recorded"])
        self.assertEqual(
            [(change["setting"], change["old"], change["new"]) for change in built["history"]["changes"]],
            [("aws.watch_instance_types", [], ["m6g.xlarge"]), ("aws.watch_saving_percent", 5, 7)],
        )
        self.assertEqual(built["settings"]["aws.watch_instance_types"], ["m6g.xlarge"])
        self.assertEqual(built["settings"]["aws.watch_saving_percent"], 7)
        self.assertIn("none &rarr; m6g.xlarge", report.render_html(built))


if __name__ == "__main__":
    unittest.main()
