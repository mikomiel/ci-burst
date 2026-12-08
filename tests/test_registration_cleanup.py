"""The registration cleanup selects and deletes only the registration of a worker that is known to have ended.

These tests cover the module on its own, over synthetic rows. The controller tests show the same step inside one
pass; the forgejo tests show the client that sends the requests.
"""

import json
import unittest
from types import SimpleNamespace

from ci_burst import registration_cleanup
from ci_burst.errors import DeadlineRefusal, ObservationRefusal
from ci_burst.ledger import INSTANCE_TERMINATED, NONTERMINAL

from support import FakeRegistrations, instance, private_dns, registration

NAME = "burst-ip-10-0-0-1"
OTHER = "burst-ip-10-0-0-2"


def operation(name, state="terminal", detail=INSTANCE_TERMINATED):
    """The three fields of a ledger row that the cleanup reads."""
    return SimpleNamespace(runner_name=name, state=state, detail=detail)


def refusal(reason, detail=""):
    return ObservationRefusal(reason, detail)


def always():
    return True


class SelectTests(unittest.TestCase):
    def select(self, registrations, operations, instances=()):
        return registration_cleanup.select(registrations, operations, instances)

    def reasons(self, skips):
        return [(reason, item.id) for reason, item in skips]

    def test_the_exact_name_of_an_ended_worker_is_a_candidate(self):
        row = registration(7, NAME)
        candidates, skips = self.select([row], [operation(NAME)])
        self.assertEqual((candidates, skips), ([row], []))

    def test_a_name_that_no_ended_worker_recorded_is_not_judged_at_all(self):
        # None of these is a candidate, and none is counted as a skip: the cleanup does not look at them.
        names = (
            NAME + "0",  # the recorded name is a prefix of it
            NAME + "-b",
            "x" + NAME,
            NAME.upper(),
            " " + NAME,
            NAME + " ",
            "burst-",
            OTHER,
            "steady-runner",
        )
        rows = [registration(index + 1, name) for index, name in enumerate(names)]
        self.assertEqual(self.select(rows, [operation(NAME)]), ([], []))

    def test_a_recorded_name_that_extends_a_listed_name_matches_nothing(self):
        rows = [registration(1, NAME)]
        self.assertEqual(self.select(rows, [operation(NAME + "0")]), ([], []))
        self.assertEqual(self.select(rows, [operation("burst-")]), ([], []))

    def test_every_registration_is_judged_by_its_own_name(self):
        rows = [registration(9, NAME), registration(3, OTHER), registration(5, "burst-ip-10-0-0-3")]
        candidates, skips = self.select(rows, [operation(NAME), operation(OTHER)])
        # Ascending identifier, whatever the order of the list.
        self.assertEqual([item.id for item in candidates], [3, 9])
        self.assertEqual(skips, [])

    def test_an_operation_without_a_recorded_name_matches_nothing(self):
        self.assertEqual(self.select([registration(1, NAME)], [operation(None)]), ([], []))
        self.assertEqual(self.select([registration(1, "")], [operation("")]), ([], []))

    def test_a_recorded_name_that_is_not_burst_and_a_label_matches_nothing_even_if_a_defect_recorded_it(self):
        for recorded in ("steady-runner", "ip-10-0-0-1", "Burst-ip-10-0-0-1", " burst-ip-10-0-0-1", "burst-", "burst", ""):
            with self.subTest(recorded=recorded):
                rows = [registration(1, recorded), registration(2, recorded, ephemeral=False)]
                self.assertEqual(self.select(rows, [operation(recorded)]), ([], []))

    def test_only_a_terminal_operation_that_the_provider_ended_counts_as_ended(self):
        rows = [registration(1, NAME)]
        never_ended = [
            operation(NAME, state="terminal", detail="instance_not_retained"),
            operation(NAME, state="terminal", detail=""),
            operation(NAME, state="terminal", detail="AWS_REFUSED"),
            operation(NAME, state="failed", detail=INSTANCE_TERMINATED),
            operation(NAME, state="failed", detail=""),
            *(operation(NAME, state=state, detail=INSTANCE_TERMINATED) for state in NONTERMINAL),
            *(operation(NAME, state=state, detail="") for state in NONTERMINAL),
        ]
        for row in never_ended:
            with self.subTest(state=row.state, detail=row.detail):
                self.assertEqual(self.select(rows, [row]), ([], []))

    def test_an_instance_that_aged_out_of_the_listing_is_not_an_ended_worker(self):
        # ``instance_not_retained`` ends an operation without the provider reporting a final state.
        rows = [registration(1, NAME)]
        self.assertEqual(self.select(rows, [operation(NAME, detail="instance_not_retained")]), ([], []))

    def test_a_row_without_an_identifier_is_unparseable_and_never_a_candidate(self):
        row = registration(None, NAME)
        self.assertEqual(self.select([row], [operation(NAME)]), ([], [("unparseable", row)]))

    def test_a_persistent_registration_is_never_a_candidate(self):
        row = registration(1, NAME, ephemeral=False)
        self.assertEqual(self.select([row], [operation(NAME)]), ([], [("not_ephemeral", row)]))

    def test_a_connected_registration_is_not_offline(self):
        for status in ("active", "idle"):
            with self.subTest(status=status):
                row = registration(1, NAME, status=status)
                self.assertEqual(self.select([row], [operation(NAME)]), ([], [("not_offline", row)]))

    def test_a_name_listed_twice_is_ambiguous_and_neither_row_is_a_candidate(self):
        rows = [registration(1, NAME), registration(2, NAME)]
        candidates, skips = self.select(rows, [operation(NAME)])
        self.assertEqual(candidates, [])
        self.assertEqual(self.reasons(skips), [("ambiguous_name", 1), ("ambiguous_name", 2)])

    def test_a_name_listed_twice_is_ambiguous_even_when_one_row_is_persistent(self):
        rows = [registration(1, NAME), registration(2, NAME, ephemeral=False)]
        candidates, skips = self.select(rows, [operation(NAME)])
        self.assertEqual(candidates, [])
        self.assertEqual(self.reasons(skips), [("ambiguous_name", 1), ("not_ephemeral", 2)])

    def test_a_name_that_two_ended_workers_recorded_is_still_a_candidate(self):
        # A reused private address gives two ended workers one name. Both ended, so the registration is an
        # ended worker's either way; a live worker with the name is name_in_use (the next test).
        row = registration(1, NAME)
        self.assertEqual(self.select([row], [operation(NAME), operation(NAME)]), ([row], []))

    def test_a_reused_name_that_a_live_worker_holds_is_in_use(self):
        row = registration(1, NAME)
        live = operation(NAME, state=NONTERMINAL[0], detail="")
        self.assertEqual(
            self.select([row], [operation(NAME), operation(NAME), live]), ([], [("name_in_use", row)])
        )

    def test_a_name_that_a_live_operation_recorded_is_in_use(self):
        for state in NONTERMINAL:
            with self.subTest(state=state):
                row = registration(1, NAME)
                live = operation(NAME, state=state, detail="")
                self.assertEqual(self.select([row], [operation(NAME), live]), ([], [("name_in_use", row)]))

    def test_a_name_that_a_listed_instance_that_is_not_final_derives_is_in_use(self):
        row = registration(1, NAME)
        for state in ("pending", "running", "shutting-down", "stopping", "stopped", "unknown"):
            with self.subTest(state=state):
                live = instance(state=state, private_dns_name=private_dns("ip-10-0-0-1"))
                self.assertEqual(
                    self.select([row], [operation(NAME)], [live]), ([], [("name_in_use", row)])
                )

    def test_a_terminated_listed_instance_does_not_hold_a_name(self):
        row = registration(1, NAME)
        gone = instance(state="terminated", private_dns_name=private_dns("ip-10-0-0-1"))
        self.assertEqual(self.select([row], [operation(NAME)], [gone]), ([row], []))

    def test_an_instance_that_derives_another_name_holds_nothing(self):
        row = registration(1, NAME)
        for dns_name in (private_dns("ip-10-0-0-2"), private_dns("i-0123456789abcdef0")):
            with self.subTest(dns_name=dns_name):
                live = instance(state="running", private_dns_name=dns_name)
                self.assertEqual(self.select([row], [operation(NAME)], [live]), ([row], []))

    def test_a_live_instance_that_derives_no_name_blocks_every_candidate(self):
        row = registration(1, NAME)
        for state in ("pending", "running", "shutting-down", "stopping", "stopped", "unknown"):
            for dns_name in (None, "", "localhost", private_dns("IP-10-0-0-1")):
                with self.subTest(state=state, dns_name=dns_name):
                    live = instance(state=state, private_dns_name=dns_name)
                    self.assertEqual(
                        self.select([row], [operation(NAME)], [live]), ([], [("identity_unknown", row)])
                    )

    def test_a_terminated_instance_that_derives_no_name_blocks_nothing(self):
        row = registration(1, NAME)
        gone = instance(state="terminated", private_dns_name=None)
        self.assertEqual(self.select([row], [operation(NAME)], [gone]), ([row], []))

    def test_an_unnamed_live_instance_does_not_change_a_reason_that_is_already_decided(self):
        unnamed = instance(state="pending", private_dns_name=None)
        holder = instance(state="running", private_dns_name=private_dns("ip-10-0-0-1"))
        cases = (
            (registration(None, NAME), "unparseable"),
            (registration(1, NAME, ephemeral=False), "not_ephemeral"),
            (registration(1, NAME, status="active"), "not_offline"),
        )
        for row, reason in cases:
            with self.subTest(reason=reason):
                self.assertEqual(self.select([row], [operation(NAME)], [unnamed]), ([], [(reason, row)]))
        row = registration(1, NAME)
        self.assertEqual(self.select([row], [operation(NAME)], [unnamed, holder]), ([], [("name_in_use", row)]))

    def test_an_unnamed_live_instance_leaves_a_name_that_no_ended_worker_recorded_unjudged(self):
        unnamed = instance(state="pending", private_dns_name=None)
        self.assertEqual(self.select([registration(1, OTHER)], [operation(NAME)], [unnamed]), ([], []))

    def test_a_connected_row_that_is_also_in_use_is_in_use(self):
        row = registration(1, NAME, status="active")
        live = instance(state="running", private_dns_name=private_dns("ip-10-0-0-1"))
        self.assertEqual(self.select([row], [operation(NAME)], [live]), ([], [("name_in_use", row)]))

    def test_the_reasons_are_judged_in_a_fixed_order(self):
        live = instance(state="running", private_dns_name=private_dns("ip-10-0-0-1"))
        ended = [operation(NAME)]
        cases = (
            # An unusable identifier outranks everything: no delete can address the row.
            (registration(None, NAME, status="active", ephemeral=False), "unparseable", [live]),
            (registration(1, NAME, status="active", ephemeral=False), "not_ephemeral", [live]),
            (registration(1, NAME, status="active"), "name_in_use", [live]),
            (registration(1, NAME, status="active"), "not_offline", []),
        )
        for row, reason, instances in cases:
            with self.subTest(reason=reason):
                self.assertEqual(self.select([row], ended, instances), ([], [(reason, row)]))
        twin = [registration(1, NAME, status="active"), registration(2, NAME, status="active")]
        candidates, skips = self.select(twin, ended, [live])
        self.assertEqual((candidates, self.reasons(skips)), ([], [("ambiguous_name", 1), ("ambiguous_name", 2)]))

    def test_select_leaves_its_inputs_alone(self):
        rows = [registration(2, NAME), registration(1, OTHER)]
        operations = [operation(NAME), operation(OTHER)]
        before = (list(rows), list(operations))
        self.select(rows, operations)
        self.assertEqual((rows, operations), before)


class DecideTests(unittest.TestCase):
    def decide(self, cap, rows, operations, instances=()):
        report = registration_cleanup.new_report(cap)
        return report, registration_cleanup.decide(report, rows, operations, instances)

    def candidates(self, identifiers):
        rows = [registration(identifier, f"burst-ip-10-0-0-{identifier}") for identifier in identifiers]
        return rows, [operation(row.name) for row in rows]

    def test_at_most_the_cap_is_wanted_lowest_identifiers_first(self):
        rows, operations = self.candidates([50, 10, 40, 20, 30])
        report, wanted = self.decide(3, rows, operations)
        self.assertEqual([item.id for item in wanted], [10, 20, 30])
        self.assertEqual((report["skipped"], report["reasons"]), (2, {"cap_reached": 2}))
        self.assertEqual((report["deleted"], report["failed"]), (0, 0))

    def test_fewer_candidates_than_the_cap_skip_nothing_for_the_cap(self):
        rows, operations = self.candidates([2, 1])
        for cap in (2, 3, 100):
            with self.subTest(cap=cap):
                report, wanted = self.decide(cap, rows, operations)
                self.assertEqual([item.id for item in wanted], [1, 2])
                self.assertEqual((report["skipped"], report["reasons"]), (0, {}))

    def test_a_cap_of_one_takes_the_lowest_identifier_only(self):
        rows, operations = self.candidates([8, 4, 6])
        report, wanted = self.decide(1, rows, operations)
        self.assertEqual([item.id for item in wanted], [4])
        self.assertEqual(report["reasons"], {"cap_reached": 2})

    def test_the_skips_are_counted_by_reason_beside_the_cap(self):
        rows = [
            registration(1, NAME),
            registration(2, OTHER, ephemeral=False),
            registration(3, "burst-ip-10-0-0-3", status="idle"),
            registration(4, "burst-ip-10-0-0-4"),
            registration(5, "burst-ip-10-0-0-5"),
            registration(6, "burst-ip-10-0-0-9"),  # not judged
        ]
        operations = [operation(row.name) for row in rows[:5]]
        report, wanted = self.decide(1, rows, operations)
        self.assertEqual([item.id for item in wanted], [1])
        self.assertEqual(
            report["reasons"], {"not_ephemeral": 1, "not_offline": 1, "cap_reached": 2}
        )
        self.assertEqual(report["skipped"], sum(report["reasons"].values()))

    def test_no_row_gives_an_empty_report(self):
        report, wanted = self.decide(20, [], [])
        self.assertEqual(wanted, [])
        self.assertEqual(report, registration_cleanup.new_report(20))


class RunTests(unittest.TestCase):
    def run_step(self, rows, *, fake=None, has_time=always, cap=20):
        """Run the step over ``rows`` that are all wanted; ``fake`` answers the re-reads."""
        fake = fake if fake is not None else FakeRegistrations(*rows)
        report = registration_cleanup.new_report(cap)
        registration_cleanup.run(fake, rows, report, has_time)
        return report, fake

    def test_an_unchanged_offline_row_is_re_read_and_deleted(self):
        rows = [registration(7, NAME)]
        report, fake = self.run_step(rows)
        self.assertEqual((report["deleted"], report["skipped"], report["failed"]), (1, 0, 0))
        self.assertEqual((fake.reads, fake.deletes), ([7], [7]))
        self.assertEqual(fake.rows, {})

    def test_the_re_read_comes_before_the_delete_of_each_row(self):
        events = []
        fake = FakeRegistrations(registration(1, NAME), registration(2, OTHER))
        fake.on_read = lambda identifier: events.append(("read", identifier))
        real_delete = fake.delete
        fake.delete = lambda identifier, deadline=None: (events.append(("delete", identifier)), real_delete(identifier))[1]
        self.run_step([registration(1, NAME), registration(2, OTHER)], fake=fake)
        self.assertEqual(events, [("read", 1), ("delete", 1), ("read", 2), ("delete", 2)])

    def test_a_row_that_is_gone_at_the_re_read_is_deleted_without_a_delete_call(self):
        report, fake = self.run_step([registration(7, NAME)], fake=FakeRegistrations())
        self.assertEqual((report["deleted"], report["skipped"], report["failed"]), (1, 0, 0))
        self.assertEqual((fake.reads, fake.deletes), ([7], []))
        self.assertEqual(report["reasons"], {})

    def test_a_row_that_is_gone_at_the_delete_is_deleted(self):
        # The client treats a 404 of the delete as success, so the step sees a normal return.
        fake = FakeRegistrations(registration(7, NAME))
        fake.delete = lambda identifier, deadline=None: fake.deletes.append(identifier)
        report, _ = self.run_step([registration(7, NAME)], fake=fake)
        self.assertEqual((report["deleted"], report["skipped"], report["failed"]), (1, 0, 0))

    def test_a_re_read_that_is_connected_is_skipped_as_not_offline(self):
        for status in ("active", "idle"):
            with self.subTest(status=status):
                fake = FakeRegistrations(registration(7, NAME, status=status))
                report, _ = self.run_step([registration(7, NAME)], fake=fake)
                self.assertEqual((report["deleted"], report["skipped"], report["failed"]), (0, 1, 0))
                self.assertEqual(report["reasons"], {"not_offline": 1})
                self.assertEqual((fake.reads, fake.deletes), ([7], []))

    def test_a_re_read_that_differs_from_the_listed_row_is_skipped_as_changed(self):
        changed = {
            "another name": registration(7, OTHER),
            "persistent": registration(7, NAME, ephemeral=False),
            "another identifier": registration(8, NAME),
            "no identifier": registration(None, NAME),
        }
        for label, current in changed.items():
            with self.subTest(change=label):
                fake = FakeRegistrations()
                fake.rows[7] = current
                report, _ = self.run_step([registration(7, NAME)], fake=fake)
                self.assertEqual((report["deleted"], report["skipped"], report["failed"]), (0, 1, 0))
                self.assertEqual(report["reasons"], {"changed": 1})
                self.assertEqual(fake.deletes, [])

    def test_a_connected_row_that_is_also_changed_is_changed(self):
        fake = FakeRegistrations()
        fake.rows[7] = registration(7, OTHER, status="active")
        report, _ = self.run_step([registration(7, NAME)], fake=fake)
        self.assertEqual(report["reasons"], {"changed": 1})

    def test_a_re_read_that_cannot_be_parsed_is_skipped_as_unparseable(self):
        for reason in (
            "FORGEJO_RUNNERS_INVALID_JSON",
            "FORGEJO_RUNNERS_UNEXPECTED_SHAPE",
            "FORGEJO_RUNNERS_UNKNOWN_STATUS",
        ):
            with self.subTest(reason=reason):
                fake = FakeRegistrations(registration(7, NAME))
                fake.read_errors[7] = refusal(reason, "sentinel-body-text")
                report, _ = self.run_step([registration(7, NAME)], fake=fake)
                self.assertEqual((report["deleted"], report["skipped"], report["failed"]), (0, 1, 0))
                self.assertEqual(report["reasons"], {"unparseable": 1})
                self.assertEqual(fake.deletes, [])

    def test_a_failure_of_either_request_is_counted_with_its_status_and_is_not_retried(self):
        for code in (400, 401, 403, 404 + 1, 409, 500, 502, 503):
            for request in ("read", "delete"):
                with self.subTest(code=code, request=request):
                    fake = FakeRegistrations(registration(7, NAME))
                    errors = fake.read_errors if request == "read" else fake.delete_errors
                    errors[7] = refusal("FORGEJO_UNEXPECTED_STATUS", f"HTTP {code}")
                    report, _ = self.run_step([registration(7, NAME)], fake=fake)
                    self.assertEqual((report["deleted"], report["skipped"], report["failed"]), (0, 0, 1))
                    self.assertEqual(report["reasons"], {f"http_{code}": 1})
                    self.assertEqual(fake.reads, [7])
                    self.assertEqual(fake.deletes, [7] if request == "delete" else [])

    def test_a_failure_is_classified_from_its_code_and_never_from_its_text(self):
        cases = (
            (refusal("FORGEJO_UNAVAILABLE", "sentinel-detail"), "forgejo_unavailable"),
            (refusal("FORGEJO_RESPONSE_TOO_LARGE", "limit 1 bytes"), "forgejo_response_too_large"),
            (refusal("FORGEJO_RESPONSE_TRUNCATED", "received 1 of 2 bytes"), "forgejo_response_truncated"),
            (refusal("FORGEJO_REDIRECT_REFUSED", "HTTP 302"), "forgejo_redirect_refused"),
            # A status line of another shape is not echoed.
            (refusal("FORGEJO_UNEXPECTED_STATUS", "sentinel-detail"), "forgejo_unexpected_status"),
            (refusal("FORGEJO_UNEXPECTED_STATUS", "HTTP 99"), "forgejo_unexpected_status"),
            (refusal("FORGEJO_UNEXPECTED_STATUS", "HTTP 600"), "forgejo_unexpected_status"),
            (refusal("FORGEJO_UNEXPECTED_STATUS", "HTTP 5000"), "forgejo_unexpected_status"),
            (refusal("FORGEJO_UNEXPECTED_STATUS", "HTTP 500\nsentinel"), "forgejo_unexpected_status"),
            (refusal("FORGEJO_UNEXPECTED_STATUS", ""), "forgejo_unexpected_status"),
        )
        for failure, reason in cases:
            with self.subTest(reason=reason, detail=failure.detail):
                fake = FakeRegistrations(registration(7, NAME))
                fake.delete_errors[7] = failure
                report, _ = self.run_step([registration(7, NAME)], fake=fake)
                self.assertEqual((report["deleted"], report["skipped"], report["failed"]), (0, 0, 1))
                self.assertEqual(report["reasons"], {reason: 1})
                self.assertNotIn("sentinel", json.dumps(report))

    def test_a_failed_row_does_not_stop_the_rows_after_it(self):
        rows = [registration(1, NAME), registration(2, OTHER), registration(3, "burst-ip-10-0-0-3")]
        fake = FakeRegistrations(*rows)
        fake.delete_errors[1] = refusal("FORGEJO_UNEXPECTED_STATUS", "HTTP 500")
        fake.read_errors[2] = refusal("FORGEJO_UNAVAILABLE", "TimeoutError")
        report, _ = self.run_step(rows, fake=fake)
        self.assertEqual((report["deleted"], report["skipped"], report["failed"]), (1, 0, 2))
        self.assertEqual(report["reasons"], {"http_500": 1, "forgejo_unavailable": 1})
        self.assertEqual(fake.reads, [1, 2, 3])
        # Each request is sent once: nothing is retried within the pass.
        self.assertEqual(fake.deletes, [1, 3])

    def test_a_token_problem_stops_the_step_and_skips_every_row_that_is_left(self):
        for reason, code in (("FORGEJO_TOKEN_MISSING", "token_missing"), ("FORGEJO_TOKEN_INVALID", "token_invalid")):
            with self.subTest(reason=reason):
                rows = [registration(1, NAME), registration(2, OTHER), registration(3, "burst-ip-10-0-0-3")]
                fake = FakeRegistrations(*rows)
                fake.read_errors[1] = refusal(reason, "CI_BURST_TEST_CLEANUP_TOKEN")
                report, _ = self.run_step(rows, fake=fake)
                self.assertEqual((report["deleted"], report["skipped"], report["failed"]), (0, 3, 0))
                self.assertEqual(report["reasons"], {code: 3})
                # One request showed that the token cannot be used; the others are not sent.
                self.assertEqual((fake.reads, fake.deletes), ([1], []))
                self.assertNotIn("deferred", report)

    def test_a_token_problem_at_the_delete_stops_the_step_too(self):
        rows = [registration(1, NAME), registration(2, OTHER)]
        fake = FakeRegistrations(*rows)
        fake.delete_errors[1] = refusal("FORGEJO_TOKEN_INVALID", "CI_BURST_TEST_CLEANUP_TOKEN")
        report, _ = self.run_step(rows, fake=fake)
        self.assertEqual((report["deleted"], report["skipped"], report["failed"]), (0, 2, 0))
        self.assertEqual(report["reasons"], {"token_invalid": 2})
        self.assertEqual((fake.reads, fake.deletes), ([1], [1]))

    def test_no_request_is_sent_when_there_is_no_time_left_at_the_start(self):
        rows = [registration(1, NAME), registration(2, OTHER)]
        report, fake = self.run_step(rows, has_time=lambda: False)
        self.assertEqual((report["deleted"], report["skipped"], report["failed"]), (0, 2, 0))
        self.assertEqual(report["reasons"], {"deferred": 2})
        self.assertIs(report["deferred"], True)
        self.assertEqual((fake.reads, fake.deletes), ([], []))

    def test_a_request_that_the_wall_clock_deadline_cut_off_defers_that_row_and_the_rest(self):
        cut_off = DeadlineRefusal("forgejo request")
        for label, scripted in (("re-read", "read_errors"), ("delete", "delete_errors")):
            with self.subTest(label):
                rows = [registration(1, NAME), registration(2, OTHER), registration(3, "burst-ip-10-0-0-3")]
                fake = FakeRegistrations(*rows)
                getattr(fake, scripted)[2] = cut_off
                report, _ = self.run_step(rows, fake=fake)
                self.assertEqual((report["deleted"], report["skipped"], report["failed"]), (1, 2, 0))
                self.assertEqual(report["reasons"], {"deferred": 2})
                self.assertIs(report["deferred"], True)
                self.assertEqual(fake.reads, [1, 2])
                self.assertEqual(fake.deletes, [1] if scripted == "read_errors" else [1, 2])

    def test_the_deadline_goes_to_every_request(self):
        rows = [registration(1, NAME)]
        fake = FakeRegistrations(*rows)
        report = registration_cleanup.new_report(20)
        registration_cleanup.run(fake, rows, report, always, deadline=123.0)
        self.assertEqual(fake.deadlines, [123.0, 123.0])

    def test_the_budget_is_asked_before_the_re_read_and_before_the_delete(self):
        asked = []

        def has_time():
            asked.append(len(asked))
            return True

        self.run_step([registration(1, NAME), registration(2, OTHER)], has_time=has_time)
        self.assertEqual(len(asked), 4)

    def test_a_budget_that_ends_between_the_re_read_and_the_delete_defers_that_row_and_the_rest(self):
        rows = [registration(1, NAME), registration(2, OTHER), registration(3, "burst-ip-10-0-0-3")]
        answers = iter([True, True, True, False])
        report, fake = self.run_step(rows, has_time=lambda: next(answers))
        # Row 1 is deleted; row 2 is re-read, and the delete that would follow cannot finish in time.
        self.assertEqual((report["deleted"], report["skipped"], report["failed"]), (1, 2, 0))
        self.assertEqual(report["reasons"], {"deferred": 2})
        self.assertIs(report["deferred"], True)
        self.assertEqual((fake.reads, fake.deletes), ([1, 2], [1]))

    def test_every_wanted_row_is_counted_exactly_once(self):
        rows = [registration(index, f"burst-ip-10-0-0-{index}") for index in range(1, 9)]
        fake = FakeRegistrations(*rows)
        fake.rows[2] = registration(2, "burst-ip-10-0-0-2", status="active")
        fake.rows[3] = registration(3, "burst-ip-10-0-0-9")
        del fake.rows[4]
        fake.read_errors[5] = refusal("FORGEJO_RUNNERS_INVALID_JSON")
        fake.delete_errors[6] = refusal("FORGEJO_UNEXPECTED_STATUS", "HTTP 500")
        fake.read_errors[7] = refusal("FORGEJO_UNAVAILABLE", "OSError")
        report, _ = self.run_step(rows, fake=fake)
        self.assertEqual(report["deleted"] + report["skipped"] + report["failed"], len(rows))
        self.assertEqual(sum(report["reasons"].values()), report["skipped"] + report["failed"])
        self.assertEqual((report["deleted"], report["skipped"], report["failed"]), (3, 3, 2))


class ReportTests(unittest.TestCase):
    def test_a_new_report_names_the_cap_and_every_count(self):
        self.assertEqual(
            registration_cleanup.new_report(5),
            {"enabled": True, "cap": 5, "deleted": 0, "skipped": 0, "failed": 0, "reasons": {}},
        )

    def test_the_plan_report_lists_identifiers_and_carries_no_count_of_a_mutation(self):
        report = registration_cleanup.new_report(5)
        rows = [registration(4, NAME), registration(6, OTHER)]
        plan = registration_cleanup.plan_report(report, rows)
        self.assertEqual(plan, {"enabled": True, "cap": 5, "candidates": [4, 6], "skipped": 0, "reasons": {}})
        for key in ("deleted", "failed"):
            self.assertNotIn(key, plan)

    def test_the_plan_report_keeps_the_skips_that_decide_counted(self):
        report = registration_cleanup.new_report(1)
        rows = [registration(1, NAME), registration(2, OTHER), registration(3, "burst-ip-10-0-0-3", ephemeral=False)]
        wanted = registration_cleanup.decide(report, rows, [operation(row.name) for row in rows])
        self.assertEqual(
            registration_cleanup.plan_report(report, wanted),
            {"enabled": True, "cap": 1, "candidates": [1], "skipped": 2, "reasons": {"not_ephemeral": 1, "cap_reached": 1}},
        )

    def test_a_deferred_step_says_so(self):
        report = registration_cleanup.new_report(5)
        registration_cleanup.defer(report)
        self.assertIs(report["deferred"], True)

    def test_an_unexpected_exception_is_one_failure_that_keeps_only_its_class_name(self):
        report = registration_cleanup.new_report(5)
        registration_cleanup.fail(report, ValueError("sentinel-message"))
        self.assertEqual((report["deleted"], report["skipped"], report["failed"]), (0, 0, 1))
        self.assertEqual(report["reasons"], {"step_error": 1})
        self.assertEqual(report["error"], "ValueError")
        self.assertNotIn("sentinel", json.dumps(report))


if __name__ == "__main__":
    unittest.main()
