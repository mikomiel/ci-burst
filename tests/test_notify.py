import contextlib
import email.message
import io
import json
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
import urllib.response
from pathlib import Path
from unittest import mock

from ci_burst import notify
from ci_burst.aws import SpotQuote
from ci_burst.config import load
from ci_burst.errors import ConfigRefusal, Refusal
from ci_burst.export import Exporter, _config_snapshot, refuse_outputs

from support import FakeAws, instance, write_config

NOW = 1_800_000_000.0
ROUTER = "i-0123456789abcdef0"
#: Every secret holds this text, so one search proves that none left the request.
MARK = "s3cr3t"


class Ledger:
    """The reads that ``export`` makes, with a commitment that a test sets."""

    def __init__(self):
        self.committed = 0

    def window_totals(self, *arguments):
        return {"spend": 0, "committed": self.committed}

    def state_counts(self):
        return {}

    def latest_apply_pass(self):
        return None

    def latest_fleet_observation(self):
        return None


def host(request):
    """The host of the address; a proxy in the environment changes ``request.host``."""
    return urllib.parse.urlsplit(request.full_url).hostname


class NotifyCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.record = self.root / "export" / "notify.json"
        self.sent = []
        #: Host name to an HTTP status or an exception.
        self.answers = {}
        patcher = mock.patch.object(urllib.request.HTTPSHandler, "https_open", lambda handler, request: self.answer(request))
        patcher.start()
        self.addCleanup(patcher.stop)

    def answer(self, request):
        self.sent.append(request)
        result = self.answers.get(host(request), 200)
        if isinstance(result, BaseException):
            raise result
        headers = email.message.Message()
        headers["Location"] = "https://elsewhere.example/"
        response = urllib.response.addinfourl(io.BytesIO(MARK.encode()), headers, request.full_url, result)
        response.msg = MARK
        return response

    def secret(self, name, text):
        path = self.root / name
        path.write_text(text + "\n")
        path.chmod(0o640)
        return str(path)

    def tables(self, *channels):
        tables = {
            "apprise": {"url_file": self.secret("apprise.url", f"https://apprise.example/notify/{MARK}")},
            "ntfy": {
                "url_file": self.secret("ntfy.url", f"https://ntfy.example/{MARK}"),
                "token_file": self.secret("ntfy.token", f"tk_{MARK}"),
            },
            "pushover": {
                "token_file": self.secret("pushover.token", f"app{MARK}"),
                "user_file": self.secret("pushover.user", f"user{MARK}"),
            },
        }
        return {name: tables[name] for name in channels}

    def config(self, tables, router=True, types=None):
        aws = {"router_instance_id": ROUTER} if router else {}
        extra = {"aws": aws | (types or {})}
        path = write_config(self.root, config=extra)
        text = path.read_text()
        for channel, files in tables.items():
            text += f"\n[notify.{channel}]\n" + "".join(f"{key} = {json.dumps(value)}\n" for key, value in files.items())
        path.write_text(text)
        return load(path)

    def run_export(self, config, *, router="running", committed=0, prices=None):
        instances = [] if router is None else [instance(ROUTER, router)]
        aws = FakeAws()
        aws.instances = lambda identifiers, **_: instances
        if router == "unreadable":
            aws.instances = mock.Mock(side_effect=OSError("unreadable"))
        # ``prices`` maps an instance type to its price; ``None`` is a price read that fails.
        quotes = [SpotQuote(micros, NOW, "", name, "eu-central-1a", NOW) for name, micros in (prices or {}).items()]
        aws.spot_quotes = mock.Mock(return_value=quotes, side_effect=OSError("unreadable") if prices is None else None)
        ledger = Ledger()
        ledger.committed = committed
        if committed is None:
            ledger.window_totals = mock.Mock(side_effect=OSError("unreadable"))
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            result = Exporter(config, aws=aws, ledger=ledger, clock=lambda: NOW).run(
                events_file=self.root / "export" / "events.ndjson",
                metrics_file=self.root / "export" / "ci-burst.prom",
                state_file=self.root / "export" / "observed.json",
                now=NOW,
            )
        for text in (json.dumps(result), output.getvalue(), errors.getvalue()):
            self.assertNotIn(MARK, text)
        return result

    def messages(self):
        """Return the message text of each request since the last call."""
        texts = []
        for request in self.sent:
            if host(request) == "apprise.example":
                texts.append(json.loads(request.data)["body"])
            elif host(request) == "api.pushover.net":
                texts.append(urllib.parse.parse_qs(request.data.decode())["message"][0])
            else:
                texts.append(request.data.decode())
        self.sent.clear()
        return texts


class RequestTests(NotifyCase):
    def test_each_channel_gets_its_own_request(self):
        result = self.run_export(self.config(self.tables("apprise", "ntfy", "pushover")), router="stopped")
        self.assertNotIn("notify_failures", result)
        apprise, ntfy, pushover = self.sent
        message = "test-deployment: The router is not running."
        title = "ci-burst test-deployment"
        self.assertEqual({request.get_method() for request in self.sent}, {"POST"})
        self.assertEqual(apprise.full_url, f"https://apprise.example/notify/{MARK}")
        self.assertEqual(apprise.get_header("Content-type"), "application/json")
        self.assertEqual(json.loads(apprise.data), {"title": title, "body": message, "type": "warning"})
        self.assertEqual(ntfy.full_url, f"https://ntfy.example/{MARK}")
        self.assertEqual(ntfy.data, message.encode())
        self.assertEqual(ntfy.get_header("Title"), title)
        self.assertEqual(ntfy.get_header("Authorization"), f"Bearer tk_{MARK}")
        self.assertEqual(pushover.full_url, "https://api.pushover.net/1/messages.json")
        self.assertEqual(pushover.get_header("Content-type"), "application/x-www-form-urlencoded")
        self.assertEqual(
            urllib.parse.parse_qs(pushover.data.decode()),
            {"token": [f"app{MARK}"], "user": [f"user{MARK}"], "title": [title], "message": [message]},
        )

    def test_ntfy_without_a_token_sends_no_authorization(self):
        tables = self.tables("ntfy")
        del tables["ntfy"]["token_file"]
        self.run_export(self.config(tables), router="stopped")
        self.assertIsNone(self.sent[0].get_header("Authorization"))

    def test_a_failed_request_is_reported_by_reason_only(self):
        config = self.config(self.tables("ntfy"))
        for answer, reason in (
            (302, "NOTIFY_REDIRECT_REFUSED"),
            (307, "NOTIFY_REDIRECT_REFUSED"),
            (403, "NOTIFY_STATUS"),
            (500, "NOTIFY_STATUS"),
            (TimeoutError(MARK), "NOTIFY_TIMEOUT"),
            (OSError(MARK), "NOTIFY_UNAVAILABLE"),
            (ValueError(MARK), "NOTIFY_UNAVAILABLE"),
        ):
            with self.subTest(answer=answer):
                self.sent.clear()
                self.answers["ntfy.example"] = answer
                result = self.run_export(config, router="stopped")
                self.assertEqual(result["notify_failures"], [{"channel": "ntfy", "reason": reason}])
                self.assertEqual((result["decision"], len(self.sent)), ("reported", 1))
        self.assertIn("ci_burst_router_running", (self.root / "export" / "ci-burst.prom").read_text())

    def test_any_success_status_is_a_delivery(self):
        self.answers["ntfy.example"] = 204
        self.assertNotIn("notify_failures", self.run_export(self.config(self.tables("ntfy")), router="stopped"))

    def test_a_request_has_a_wall_clock_bound(self):
        release = threading.Event()
        self.addCleanup(release.set)
        config = self.config(self.tables("ntfy"))
        with mock.patch.object(urllib.request.HTTPSHandler, "https_open", lambda *_: release.wait(30)):
            with mock.patch.object(notify, "TIMEOUT_SECONDS", 0.05):
                result = self.run_export(config, router="stopped")
        self.assertEqual(result["notify_failures"], [{"channel": "ntfy", "reason": "NOTIFY_TIMEOUT"}])

    def test_an_address_that_is_not_plain_https_is_refused(self):
        config = self.config(self.tables("ntfy"))
        for url in (
            f"http://ntfy.example/{MARK}",
            f"https://user:{MARK}@ntfy.example/topic",
            f"https:///{MARK}",
            f"https://ntfy.example:{MARK}/topic",
        ):
            with self.subTest(url=url):
                self.secret("ntfy.url", url)
                result = self.run_export(config, router="stopped")
                self.assertEqual(result["notify_failures"], [{"channel": "ntfy", "reason": "NOTIFY_URL_REFUSED"}])
                self.assertEqual(self.sent, [])

    def test_a_refused_file_fails_its_channel_only(self):
        config = self.config(self.tables("apprise", "ntfy"))
        token = self.root / "ntfy.token"

        def world_readable():
            token.write_text(MARK)
            token.chmod(0o644)

        def link():
            token.symlink_to(self.root / "ntfy.url")

        def two_words():
            self.secret(token.name, f"{MARK} {MARK}")

        for prepare, reason in (
            (lambda: None, "NOTIFY_FILE_MISSING"),
            (world_readable, "NOTIFY_FILE_INVALID"),
            (link, "NOTIFY_FILE_INVALID"),
            (two_words, "NOTIFY_FILE_INVALID"),
        ):
            with self.subTest(reason=reason):
                token.unlink(missing_ok=True)
                self.record.unlink(missing_ok=True)
                prepare()
                result = self.run_export(config, router="stopped")
                self.assertEqual(result["notify_failures"], [{"channel": "ntfy", "reason": reason}])
                self.assertEqual(len(self.messages()), 1)


class ChangeTests(NotifyCase):
    def test_one_message_for_the_start_and_one_for_the_end(self):
        config = self.config(self.tables("ntfy"))
        self.run_export(config)
        self.assertEqual(self.messages(), [])
        self.assertFalse(self.record.exists())
        self.run_export(config, router="stopped")
        self.assertEqual(self.messages(), ["test-deployment: The router is not running."])
        self.run_export(config, router="stopped")
        self.assertEqual(self.messages(), [])
        self.run_export(config)
        self.assertEqual(self.messages(), ["test-deployment: The router is running again."])
        self.run_export(config)
        self.assertEqual(self.messages(), [])

    def test_the_budget_is_used_up_below_the_reservation_of_one_launch(self):
        config = self.config(self.tables("ntfy"), router=False)
        # A worst-case launch of the default configuration costs 0.54 of 10.00.
        self.run_export(config, committed=9_460_000)
        self.assertEqual(self.messages(), [])
        self.run_export(config, committed=9_460_001)
        self.assertEqual(self.messages(), ["test-deployment: The launch budget is used up."])
        self.run_export(config, committed=0)
        self.assertEqual(self.messages(), ["test-deployment: The launch budget allows a launch again."])

    def test_an_unknown_state_changes_nothing(self):
        config = self.config(self.tables("ntfy"))
        self.run_export(config, router="unreadable", committed=None)
        self.assertEqual(self.messages(), [])
        self.run_export(config, router="stopped", committed=10_000_000)
        self.assertEqual(
            self.messages(), ["test-deployment: The launch budget is used up. The router is not running."]
        )
        record = self.record.read_text()
        self.run_export(config, router="unreadable", committed=None)
        self.assertEqual((self.messages(), self.record.read_text()), ([], record))

    def test_a_failed_channel_gets_the_message_again_and_the_other_does_not(self):
        config = self.config(self.tables("apprise", "ntfy"))
        self.answers["ntfy.example"] = 500
        result = self.run_export(config, router="stopped")
        self.assertEqual(result["notify_failures"], [{"channel": "ntfy", "reason": "NOTIFY_STATUS"}])
        self.assertEqual(len(self.messages()), 2)
        del self.answers["ntfy.example"]
        self.run_export(config, router="stopped")
        self.assertEqual([host(request) for request in self.sent], ["ntfy.example"])
        self.assertEqual(json.loads(self.record.read_text()), {"apprise": ["router_down"], "ntfy": ["router_down"]})

    def test_an_event_that_ended_before_its_delivery_is_not_sent(self):
        config = self.config(self.tables("ntfy"))
        self.answers["ntfy.example"] = 500
        self.run_export(config, router="stopped")
        self.sent.clear()
        del self.answers["ntfy.example"]
        self.run_export(config)
        self.assertEqual(self.messages(), [])

    def test_a_damaged_state_counts_as_empty(self):
        config = self.config(self.tables("ntfy"))
        self.record.parent.mkdir()
        for content in (b"\xff", b"[1]", b'{"ntfy": 1}', b'{"ntfy": [[1]]}', b'{"ntfy": ["other"]}', b" " * 5000):
            with self.subTest(content=content[:20]):
                self.record.write_bytes(content)
                self.run_export(config, router="stopped")
                self.assertEqual(len(self.messages()), 1)
                self.assertEqual(json.loads(self.record.read_text()), {"ntfy": ["router_down"]})

    def test_a_state_that_cannot_be_saved_does_not_fail_the_run(self):
        config = self.config(self.tables("ntfy"))
        self.record.mkdir(parents=True)
        result = self.run_export(config, router="stopped")
        self.assertEqual((result["decision"], result["notes"].count("notify_failed")), ("reported", 1))


class CheaperTypeTests(NotifyCase):
    TYPES = {"instance_types": ["m8g.xlarge"], "watch_instance_types": ["m7g.xlarge", "m6g.xlarge"]}
    START = "test-deployment: A watched instance type is cheaper than every listed type by the set percentage: "
    END = "test-deployment: No watched instance type is cheaper than every listed type by the set percentage now."

    def prices(self, m7g, m6g=20_000):
        return {"m8g.xlarge": 20_000, "m7g.xlarge": m7g, "m6g.xlarge": m6g}

    def test_one_message_at_the_start_and_one_at_the_end(self):
        config = self.config(self.tables("ntfy"), router=False, types=self.TYPES)
        self.run_export(config, prices=self.prices(20_000))
        self.assertEqual(self.messages(), [])
        self.run_export(config, prices=self.prices(19_000))
        self.assertEqual(self.messages(), [self.START + "m7g.xlarge."])
        # Another type joins while the event is active.
        self.run_export(config, prices=self.prices(19_000, 18_000))
        self.assertEqual(self.messages(), [])
        self.run_export(config, prices=self.prices(20_000))
        self.assertEqual(self.messages(), [self.END])

    def test_the_start_names_every_cheaper_type(self):
        config = self.config(self.tables("ntfy"), router=False, types=self.TYPES)
        self.run_export(config, prices=self.prices(19_000, 18_000))
        self.assertEqual(self.messages(), [self.START + "m7g.xlarge, m6g.xlarge."])

    def test_unknown_prices_change_nothing(self):
        config = self.config(self.tables("ntfy"), router=False, types=self.TYPES)
        self.run_export(config, prices=self.prices(19_000))
        self.messages()
        for prices in (None, {"m7g.xlarge": 20_000}):
            with self.subTest(prices=prices):
                self.run_export(config, prices=prices)
                self.assertEqual(self.messages(), [])
                self.assertEqual(json.loads(self.record.read_text()), {"ntfy": ["cheaper_type"]})

    def test_a_missing_watched_price_ends_the_event(self):
        config = self.config(self.tables("ntfy"), router=False, types=self.TYPES)
        self.run_export(config, prices=self.prices(19_000))
        self.messages()
        self.run_export(config, prices={"m8g.xlarge": 20_000, "m6g.xlarge": 20_000})
        self.assertEqual(self.messages(), [self.END])

    def test_without_a_watch_list_nothing_is_sent(self):
        config = self.config(self.tables("ntfy"), router=False)
        self.run_export(config, prices=self.prices(1))
        self.assertEqual(self.messages(), [])


class ConfigurationTests(NotifyCase):
    def test_without_a_notify_table_nothing_changes(self):
        config = self.config({})
        result = self.run_export(config, router="stopped", committed=10_000_000)
        self.assertIsNone(config.notify)
        self.assertEqual((self.sent, self.record.exists()), ([], False))
        self.assertNotIn("notify_failures", result)

    def test_the_table_reaches_the_history_digest(self):
        without = _config_snapshot(self.config({}))["other_settings_sha256"]
        with_table = _config_snapshot(self.config(self.tables("ntfy")))["other_settings_sha256"]
        self.assertNotEqual(without, with_table)

    def test_an_output_cannot_be_the_notification_state(self):
        config = self.config(self.tables("ntfy"))
        outputs = {"--state-file": self.root / "export" / "observed.json", "--metrics-file": self.record}
        with self.assertRaises(Exception) as refused:
            refuse_outputs(config, outputs)
        self.assertEqual(refused.exception.reason, "OUTPUT_REFUSED")

    def test_an_output_cannot_replace_a_channel_file(self):
        config = self.config(self.tables("ntfy", "pushover"))
        (self.root / "linked").hardlink_to(self.root / "ntfy.token")
        for name in ("ntfy.url", "ntfy.token", "pushover.token", "pushover.user", "linked"):
            with self.subTest(name=name), self.assertRaises(Refusal) as refused:
                refuse_outputs(config, {"--state-file": self.root / "observed.json", "--metrics-file": self.root / name})
            self.assertEqual(refused.exception.reason, "OUTPUT_REFUSED")

    def test_a_file_beside_the_record_cannot_be_an_input(self):
        config = self.config(self.tables("ntfy"))
        self.record.parent.mkdir()
        outputs = {"--state-file": self.root / "export" / "observed.json"}
        refuse_outputs(config, outputs)
        Path(config.state.database).touch()
        record, history = (self.record.with_name(name) for name in ("notify.json", "config-history.ndjson"))
        targets = (config.path, config.state.database, self.root / "ntfy.url")
        links = [(link, target) for link in (record.symlink_to, record.hardlink_to) for target in targets]
        for link, target in [*links, (history.hardlink_to, self.root / "ntfy.url")]:
            with self.subTest(link=link.__name__, target=target):
                link(target)
                with self.assertRaises(Refusal) as refused:
                    refuse_outputs(config, outputs)
                self.assertEqual(refused.exception.reason, "OUTPUT_REFUSED")
            record.unlink(missing_ok=True)
            history.unlink(missing_ok=True)

    def test_a_link_at_the_history_path_does_not_stop_the_run(self):
        self.record.parent.mkdir()
        history = self.record.with_name("config-history.ndjson")
        outputs = {"--state-file": self.root / "export" / "observed.json"}
        for tables in ({}, self.tables("ntfy")):
            config = self.config(tables)
            for target in (config.path, self.root / "ntfy.url", self.record, self.root / "missing"):
                with self.subTest(notify=bool(tables), target=target):
                    history.symlink_to(target)
                    refuse_outputs(config, outputs)
                    result = self.run_export(config)
                    self.assertEqual(result["decision"], "reported")
                    self.assertIn("config_history_failed", result["notes"])
                history.unlink()

    def test_an_invalid_table_is_refused(self):
        for tail in (
            "[notify]\n",
            "[notify.mail]\nurl_file = '/etc/x'\n",
            "[notify.ntfy]\n",
            "[notify.ntfy]\nurl_file = 'relative'\n",
            "[notify.ntfy]\nurl = 'https://ntfy.example/x'\n",
            "[notify.pushover]\ntoken_file = '/etc/x'\n",
        ):
            with self.subTest(tail=tail):
                path = write_config(self.root)
                path.write_text(path.read_text() + "\n" + tail)
                with self.assertRaises(ConfigRefusal) as refused:
                    load(path)
                self.assertEqual(refused.exception.reason, "CONFIG_INVALID")


if __name__ == "__main__":
    unittest.main()
