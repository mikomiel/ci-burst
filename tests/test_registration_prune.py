"""The registration prune: identity is the id and uuid, age counts from first sight, a dry run is the default."""

import contextlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ci_burst.config import WORKER_LIFETIME_SECONDS, load
from ci_burst.errors import ConfigRefusal, ObservationRefusal
from ci_burst.forgejo import Registration
from ci_burst.registration_prune import STATE_FILE, prune

from support import Clock, fed_fifo, write_config

THRESHOLD = WORKER_LIFETIME_SECONDS + 600  # the default margin
REFUSAL = ObservationRefusal("FORGEJO_UNEXPECTED_STATUS", "HTTP 403")


def reg(identifier, *, uuid=None, name="burst-host-a", status="offline", ephemeral=True):
    return Registration(identifier, uuid or f"uuid-{identifier}", name, status, ephemeral)


def listing(*items, error=None):
    """The observer: a fixed list, or the refusal it raises."""
    return mock.Mock(registrations=mock.Mock(return_value=items, side_effect=error))


def writer(*current, read_error=None, delete_error=None):
    """The write client: a re-read by id answers from ``current``."""
    found = {item.id: item for item in current}
    return mock.Mock(read=mock.Mock(side_effect=read_error or found.get), delete=mock.Mock(side_effect=delete_error))


class PruneTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.clock = Clock()
        self.config = self.load()
        self.state = self.root / STATE_FILE

    def load(self, **table):
        return load(write_config(self.root, config={"registration_cleanup": {"token_env": "PRUNE_TOKEN", **table}}))

    def run_prune(self, observer, client=None, *, apply=False, config=None):
        return prune(config or self.config, apply=apply, clock=self.clock, observer=observer, client=client)

    def seed(self, **ages):
        """Write a state in which ``id<n>`` was first seen ``age`` seconds ago, under the uuid that ``reg`` gives it."""
        now = int(self.clock.now)
        seen = {key[2:]: {"uuid": f"uuid-{key[2:]}", "first_seen": now - age} for key, age in ages.items()}
        self.state.write_text(json.dumps({"version": 1, "seen": seen}), encoding="utf-8")

    def stored(self):
        return json.loads(self.state.read_text(encoding="utf-8"))["seen"]

    def test_a_reused_name_or_a_new_uuid_starts_a_new_clock(self):
        self.seed(id1=THRESHOLD + 50_000, id3=THRESHOLD + 50_000)
        report = self.run_prune(listing(reg(1, name="burst-ip-a"), reg(2, name="burst-ip-a"), reg(3, uuid="another")))
        self.assertEqual((report["candidates"], report["would_delete"]), (1, [1]))
        seen, now = self.stored(), int(self.clock.now)
        self.assertEqual((seen["2"]["first_seen"], seen["3"]), (now, {"uuid": "another", "first_seen": now}))

    def test_first_sight_is_recorded_once_and_the_age_counts_from_it(self):
        self.run_prune(listing(reg(1)))
        self.clock.advance(THRESHOLD - 1)
        self.assertEqual(self.run_prune(listing(reg(1)))["would_delete"], [])
        self.clock.advance(1)
        self.assertEqual(self.run_prune(listing(reg(1)))["would_delete"], [1])

    def test_the_clock_is_read_once_after_the_list_returns(self):
        self.seed(id2=THRESHOLD - 30)  # old enough only when the clock is read after a list that took thirty seconds
        start = int(self.clock.now)

        def slow_list():
            self.clock.advance(30)
            return (reg(1), reg(2))

        report = self.run_prune(mock.Mock(registrations=slow_list))
        self.assertEqual((report["would_delete"], self.stored()["1"]["first_seen"]), ([2], start + 30))

    def test_the_threshold_is_inclusive_a_future_first_sight_is_never_old_and_the_margin_is_configured(self):
        for age, expected in ((THRESHOLD, [1]), (THRESHOLD - 1, []), (-THRESHOLD, [])):
            with self.subTest(age=age):
                self.seed(id1=age)
                self.assertEqual(self.run_prune(listing(reg(1)))["would_delete"], expected)
        self.seed(id1=WORKER_LIFETIME_SECONDS + 300)
        for margin, expected in ((300, [1]), (301, [])):
            with self.subTest(margin=margin):
                config = self.load(margin_seconds=margin)
                self.assertEqual(self.run_prune(listing(reg(1)), config=config)["would_delete"], expected)

    def test_only_an_ephemeral_offline_burst_registration_is_a_candidate_or_tracked(self):
        ours = reg(1)
        others = (reg(2, ephemeral=False), reg(3, status="active"), reg(4, status="idle"))
        others += (reg(5, name="runner-5"), reg(6, name="old-burst-6"))
        self.seed(**{f"id{item.id}": THRESHOLD + 1 for item in (ours, *others)})
        report = self.run_prune(listing(ours, *others))
        self.assertEqual((report["listed"], report["candidates"], report["would_delete"]), (6, 1, [1]))
        # An online worker is tracked, so its age counts if it goes offline; a foreign runner never is.
        self.assertEqual(set(self.stored()), {"1", "3", "4"})

    def test_the_oldest_candidates_go_first_up_to_the_cap(self):
        self.seed(id1=THRESHOLD + 10, id2=THRESHOLD + 30, id3=THRESHOLD + 30, id4=THRESHOLD + 20, id5=THRESHOLD)
        report = self.run_prune(listing(*(reg(number) for number in range(1, 6))), config=self.load(cap=3))
        self.assertEqual((report["candidates"], report["would_delete"]), (5, [2, 3, 4]))

    def test_a_dry_run_deletes_nothing_and_saves_the_clocks_of_the_listed_ids_only(self):
        client = writer(reg(1))
        self.seed(id1=THRESHOLD, id9=5)
        report = self.run_prune(listing(reg(1), reg(2)), client)
        self.assertEqual((report["decision"], report["apply"], report["deleted"]), ("planned", False, []))
        self.assertEqual((client.read.call_args_list, client.delete.call_args_list), ([], []))
        self.assertEqual(set(self.stored()), {"1", "2"})

    def test_apply_reads_each_candidate_again_then_deletes_it_and_forgets_it(self):
        self.seed(id1=THRESHOLD, id2=THRESHOLD, id3=0)
        client = writer(reg(1), reg(2))
        report = self.run_prune(listing(reg(1), reg(2), reg(3)), client, apply=True)
        self.assertEqual((report["decision"], report["deleted"], report["would_delete"]), ("pruned", [1, 2], []))
        calls = [mock.call(1), mock.call(2)]
        self.assertEqual((client.read.call_args_list, client.delete.call_args_list), (calls, calls))
        self.assertEqual(set(self.stored()), {"3"})

    def test_apply_skips_what_the_second_read_contradicts(self):
        cases = (("gone", None), ("uuid_changed", reg(1, uuid="another")), ("not_eligible", reg(1, status="active")))
        cases += (("not_eligible", reg(1, ephemeral=False)), ("not_eligible", reg(1, name="runner-1")))
        for reason, current in cases:
            with self.subTest(reason=reason, current=current):
                self.seed(id1=THRESHOLD)
                client = writer(*([current] if current else []))
                report = self.run_prune(listing(reg(1)), client, apply=True)
                self.assertEqual((report["skipped"], report["deleted"]), ({"1": reason}, []))
                self.assertEqual((report["decision"], client.delete.call_count), ("pruned", 0))
                # A registration that is gone is forgotten; any other keeps its clock.
                self.assertEqual("1" in self.stored(), reason != "gone")

    def test_apply_reports_a_delete_that_finds_the_registration_gone_as_skipped_and_goes_on(self):
        self.seed(id1=THRESHOLD + 1, id2=THRESHOLD)
        client = writer(reg(1), reg(2))
        client.delete.side_effect = [False, True]  # id 1 answers 404 to the delete, id 2 is deleted
        report = self.run_prune(listing(reg(1), reg(2)), client, apply=True)
        self.assertEqual((report["skipped"], report["deleted"], report["decision"]), ({"1": "gone"}, [2], "pruned"))
        self.assertEqual((client.delete.call_args_list, self.stored()), ([mock.call(1), mock.call(2)], {}))

    def test_apply_skips_an_answer_for_another_id_even_when_its_uuid_matches(self):
        self.seed(id1=THRESHOLD)
        client = mock.Mock(read=mock.Mock(return_value=reg(2, uuid="uuid-1")), delete=mock.Mock())
        report = self.run_prune(listing(reg(1)), client, apply=True)
        self.assertEqual((report["skipped"], report["deleted"]), ({"1": "id_mismatch"}, []))
        self.assertEqual(client.delete.call_count, 0)
        self.assertIn("1", self.stored())  # a skipped registration keeps its clock

    def test_a_refusal_about_one_registration_does_not_stop_the_later_deletions(self):
        broken = ObservationRefusal("FORGEJO_UNEXPECTED_STATUS", "HTTP 500")
        garbled = ObservationRefusal("FORGEJO_RUNNERS_INVALID_JSON")
        for operation, failure in (("delete", broken), ("read", broken), ("read", garbled)):
            with self.subTest(operation=operation, reason=failure.reason):
                self.seed(id1=THRESHOLD + 1, id2=THRESHOLD)
                client = writer(reg(1), reg(2))
                getattr(client, operation).side_effect = [failure, reg(2) if operation == "read" else True]
                report = self.run_prune(listing(reg(1), reg(2)), client, apply=True)
                self.assertEqual(report["failed"], {"1": failure.as_dict()})
                self.assertEqual((report["decision"], report["deleted"]), ("prune_failed", [2]))
                self.assertEqual(set(self.stored()), {"1"})

    def test_a_failed_registration_counts_against_the_cap(self):
        self.seed(id1=THRESHOLD + 2, id2=THRESHOLD + 1, id3=THRESHOLD)
        client = writer(reg(1), reg(2), reg(3))
        client.delete.side_effect = [ObservationRefusal("FORGEJO_UNEXPECTED_STATUS", "HTTP 500"), True]
        report = self.run_prune(listing(reg(1), reg(2), reg(3)), client, apply=True, config=self.load(cap=2))
        self.assertEqual((report["deleted"], client.read.call_args_list), ([2], [mock.call(1), mock.call(2)]))

    def test_a_refusal_that_every_request_would_meet_ends_the_run_and_the_state_is_still_saved(self):
        refusals = (
            ObservationRefusal("FORGEJO_UNEXPECTED_STATUS", "HTTP 401"),
            REFUSAL,
            ObservationRefusal("FORGEJO_UNAVAILABLE", "URLError"),
            ObservationRefusal("FORGEJO_TOKEN_MISSING", "PRUNE_TOKEN"),
            ObservationRefusal("FORGEJO_TOKEN_INVALID", "PRUNE_TOKEN"),
        )
        for refusal in refusals:
            for failure in ({"delete_error": refusal}, {"read_error": refusal}):
                with self.subTest(**failure):
                    self.seed(id1=THRESHOLD + 1, id2=THRESHOLD)
                    client = writer(reg(1), reg(2), **failure)
                    report = self.run_prune(listing(reg(1), reg(2), reg(3)), client, apply=True)
                    self.assertEqual(report["failed"], {"1": refusal.as_dict()})
                    self.assertEqual((report["decision"], report["deleted"]), ("prune_failed", []))
                    self.assertEqual(client.read.call_count, 1)
                    self.assertEqual(set(self.stored()), {"1", "2", "3"})

    def test_a_refused_list_leaves_the_state_as_it_was(self):
        self.seed(id1=5)
        before = self.state.read_bytes()
        with self.assertRaises(ObservationRefusal):
            self.run_prune(listing(error=REFUSAL), writer(), apply=True)
        self.assertEqual(self.state.read_bytes(), before)
        self.state.unlink()
        with self.assertRaises(ObservationRefusal):
            self.run_prune(listing(error=REFUSAL))
        self.assertFalse(self.state.exists())

    def test_a_state_that_cannot_be_used_is_replaced_and_every_clock_restarts(self):
        entry = {"uuid": "uuid-1", "first_seen": 1}
        documents = (
            {"version": 2, "seen": {}},
            {"version": 1},
            {"version": 1, "seen": []},
            {"version": 1, "seen": {"one": entry}},
            {"version": 1, "seen": {"1": {**entry, "uuid": 1}}},
            {"version": 1, "seen": {"1": {**entry, "first_seen": True}}},
            {"version": 1, "seen": {"1": [1]}},
        )
        documents += (
            {"version": True, "seen": {}},
            {"version": 1.0, "seen": {}},
            {"version": 1, "seen": {"1": {**entry, "first_seen": -1}}},
            {"version": 1, "seen": {"01": entry}},
            {"version": 1, "seen": {"+1": entry}},
            {"version": 1, "seen": {"0": entry}},
            {"version": 1, "seen": {"-1": entry}},
        )
        damaged = [b"\xff", b"not json", b"[]", b"null", b"[" * 100_000]
        damaged += [json.dumps(item).encode() for item in documents]
        damaged += [
            b'{"version": 1, "seen": {"1": {"uuid": "uuid-1", "first_seen": 1}, "1": {"uuid": "uuid-1", "first_seen": 1}}}',
            b'{"version": 1, "version": 1, "seen": {}}',
            b'{"version": 1, "seen": {"1": {"uuid": "uuid-1", "first_seen": NaN}}}',
            b'{"version": 1, "seen": {"1": {"uuid": "uuid-1", "first_seen": Infinity}}}',
        ]
        self.assertFalse(self.run_prune(listing(reg(1)))["state_reset"])  # a missing file is empty, not a reset
        for content in damaged:
            with self.subTest(content=content[:40]):
                self.state.write_bytes(content)
                report = self.run_prune(listing(reg(1)))
                self.assertEqual((report["state_reset"], report["candidates"]), (True, 0))
                self.assertEqual(self.stored()["1"]["first_seen"], int(self.clock.now))
        self.assertFalse(self.run_prune(listing(reg(1)))["state_reset"])

    def test_a_link_a_fifo_or_an_oversized_state_is_replaced(self):
        content = json.dumps({"version": 1, "seen": {}}).encode()
        target = self.root / "elsewhere.json"
        target.write_bytes(content)
        for name in ("a link", "a fifo", "above 16 MiB"):
            with self.subTest(name):
                self.state.unlink(missing_ok=True)
                if name == "a link":
                    self.state.symlink_to(target)
                elif name == "above 16 MiB":
                    self.state.write_bytes(content.ljust(16 * 1024 * 1024 + 1))
                feed = fed_fifo(self.state, content) if name == "a fifo" else contextlib.nullcontext()
                with feed:
                    report = self.run_prune(listing(reg(1)))
                self.assertTrue(report["state_reset"])
                self.assertEqual(self.stored()["1"]["first_seen"], int(self.clock.now))

    def test_without_the_table_nothing_is_read_or_written(self):
        config = load(write_config(self.root))
        report = self.run_prune(listing(error=AssertionError("listed")), apply=True, config=config)
        self.assertEqual((report, self.state.exists()), ({"decision": "disabled"}, False))

    def test_a_state_file_that_is_the_ledger_is_refused_before_anything_is_listed_or_written(self):
        ledger = self.root / STATE_FILE
        ledger.write_bytes(b"synthetic ledger bytes")
        link = self.root / "state.sqlite3"  # not named like the state file, so the loader accepts it
        link.symlink_to(ledger)
        cleanup = {"registration_cleanup": {"token_env": "PRUNE_TOKEN"}}
        config = load(write_config(self.root, config={"state": {"database": str(link)}, **cleanup}))
        observer = listing(reg(1))
        with self.assertRaises(ConfigRefusal) as raised:
            self.run_prune(observer, config=config)
        self.assertEqual((raised.exception.reason, ledger.read_bytes()), ("CONFIG_INVALID", b"synthetic ledger bytes"))
        self.assertEqual(observer.registrations.call_count, 0)

    def test_a_state_file_that_is_a_hard_link_to_the_ledger_is_refused_before_anything_is_listed_or_written(self):
        ledger = self.root / "state.sqlite3"
        ledger.write_bytes(b"synthetic ledger bytes")
        os.link(ledger, self.state)  # a hard link resolves to no other path: only the file identity shows it
        observer = listing(reg(1))
        with self.assertRaises(ConfigRefusal) as raised:
            self.run_prune(observer)
        self.assertEqual((raised.exception.reason, ledger.read_bytes()), ("CONFIG_INVALID", b"synthetic ledger bytes"))
        self.assertEqual(observer.registrations.call_count, 0)

    def test_apply_refuses_one_token_under_two_names_before_any_request_and_never_prints_it(self):
        self.seed(id1=THRESHOLD)
        before, secret = self.state.read_bytes(), "sentinel-shared-token"
        observer, client = listing(reg(1)), writer(reg(1))
        with mock.patch.dict("os.environ", {"CI_BURST_TEST_TOKEN": secret, "PRUNE_TOKEN": secret}):
            with self.assertRaises(ConfigRefusal) as raised:
                self.run_prune(observer, client, apply=True)
            self.assertEqual(self.state.read_bytes(), before)
            self.assertEqual(self.run_prune(listing(reg(1)))["decision"], "planned")  # a dry run is not refused
        self.assertNotIn(secret, json.dumps(raised.exception.as_dict()))
        calls = (observer.registrations.call_count, client.read.call_count, client.delete.call_count)
        self.assertEqual(calls, (0, 0, 0))
        with mock.patch.dict("os.environ", {"CI_BURST_TEST_TOKEN": secret, "PRUNE_TOKEN": "sentinel-another-token"}):
            self.assertEqual(self.run_prune(listing(reg(1)), client, apply=True)["deleted"], [1])

    def test_the_default_write_client_uses_the_prune_token_and_no_other(self):
        self.seed(id1=THRESHOLD)
        with mock.patch("ci_burst.registration_prune.ForgejoRegistrations", return_value=writer(reg(1))) as client:
            self.run_prune(listing(reg(1)), apply=True)
        forgejo = self.config.forgejo
        self.assertEqual(client.call_args.args, (forgejo.base_url, forgejo.repository, "PRUNE_TOKEN"))
        self.assertIsNone(client.call_args.kwargs["token_file"])

    def load_with_token_files(self, queue_token, prune_token):
        config_path = write_config(
            self.root,
            config={"registration_cleanup": {"token_file": str(prune_token)}},
        )
        config_path.write_text(
            config_path.read_text(encoding="utf-8").replace(
                'token_env = "CI_BURST_TEST_TOKEN"',
                f"token_file = {json.dumps(str(queue_token))}",
            ),
            encoding="utf-8",
        )
        return load(config_path)

    def test_apply_refuses_distinct_token_files_holding_one_token_before_any_request(self):
        self.seed(id1=THRESHOLD)
        before = self.state.read_bytes()
        queue_token, prune_token = self.root / "queue.token", self.root / "prune.token"
        secret = "sentinel-shared-token"
        for path in (queue_token, prune_token):
            path.write_text(secret, encoding="utf-8")
            path.chmod(0o600)
        config = self.load_with_token_files(queue_token, prune_token)
        observer, client = listing(reg(1)), writer(reg(1))
        with self.assertRaises(ConfigRefusal) as raised:
            self.run_prune(observer, client, apply=True, config=config)
        self.assertEqual(self.state.read_bytes(), before)
        self.assertEqual(raised.exception.reason, "CONFIG_INVALID")
        self.assertIn("registration_cleanup.token_file", raised.exception.detail)
        self.assertNotIn(secret, json.dumps(raised.exception.as_dict()))
        calls = (observer.registrations.call_count, client.read.call_count, client.delete.call_count)
        self.assertEqual(calls, (0, 0, 0))
        self.assertEqual(self.run_prune(listing(reg(1)), config=config)["decision"], "planned")

    def test_distinct_file_and_variable_sources_with_one_value_are_refused_on_apply(self):
        self.seed(id1=THRESHOLD)
        queue_token = self.root / "queue.token"
        queue_token.write_text("sentinel-shared-token", encoding="utf-8")
        queue_token.chmod(0o600)
        config = load(write_config(self.root, config={"registration_cleanup": {"token_env": "PRUNE_TOKEN"}}))
        config_path = config.path
        config_path.write_text(
            config_path.read_text(encoding="utf-8").replace(
                'token_env = "CI_BURST_TEST_TOKEN"',
                f"token_file = {json.dumps(str(queue_token))}",
            ),
            encoding="utf-8",
        )
        config = load(config_path)
        with mock.patch.dict("os.environ", {"PRUNE_TOKEN": "sentinel-shared-token"}):
            with self.assertRaises(ConfigRefusal) as raised:
                self.run_prune(listing(reg(1)), apply=True, config=config)
        self.assertEqual(raised.exception.reason, "CONFIG_INVALID")
        self.assertIn("registration_cleanup.token_env", raised.exception.detail)

    def test_the_default_write_client_uses_a_configured_prune_token_file(self):
        self.seed(id1=THRESHOLD)
        prune_token = self.root / "prune.token"
        prune_token.write_text("prune-secret", encoding="utf-8")
        prune_token.chmod(0o600)
        config = load(write_config(self.root, config={"registration_cleanup": {"token_file": str(prune_token)}}))
        with mock.patch.dict("os.environ", {"CI_BURST_TEST_TOKEN": "queue-secret"}):
            with mock.patch("ci_burst.registration_prune.ForgejoRegistrations", return_value=writer(reg(1))) as client:
                self.run_prune(listing(reg(1)), apply=True, config=config)
        self.assertEqual(client.call_args.args[:3], (config.forgejo.base_url, config.forgejo.repository, None))
        self.assertEqual(client.call_args.kwargs["token_file"], prune_token)


if __name__ == "__main__":
    unittest.main()
