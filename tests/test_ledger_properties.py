"""Random command sequences against the real controller, ledger and cost model.

A simulated provider knows which request made which instance and what it billed. Every step compares that and the
rows with ``openspec/specs`` and ``docs/costs.md``. A failure prints the seed and the steps; ``SEEDS`` replays it.
"""

import random
import sqlite3
import tempfile
import unittest
import uuid
from collections import Counter
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

from ci_burst.aws import Instance
from ci_burst.config import load
from ci_burst.controller import Controller
from ci_burst.cost import CostModel
from ci_burst.errors import ProviderRefusal
from ci_burst.ledger import TERMINAL, Ledger
from ci_burst.money import format_money

from support import Clock, FakeAws, FakeObserver, observation_demand, quote, write_config

SEEDS = range(60)
ZONES = ("eu-central-1a", "eu-central-1b")
STEPS = {"apply": 9, "time": 8, "close": 3, "observe": 3, "settings": 2, "write_twice": 1}
CAPACITY, DENIED = "InsufficientInstanceCapacity", "UnauthorizedOperation"
FAULTS = (None,) * 6 + (CAPACITY, CAPACITY, DENIED, "timeout", "lost", "lost", "crash_before", "crash_after")
REACHED = {"launched", "launch_failed", "uncertain", "resumed", "closed", "crash", "fallback", "termination_requested",
           "expiry_cleanup_requested", "cleanup_failed", "budget_allowance_exhausted", "spend_kept_by_an_edit"}


def connect_unsynced(*arguments, connect=sqlite3.connect, **options):
    """Skip the disk flush, which takes most of the run time: these crashes end a process, not the host."""
    connection = connect(*arguments, **options)
    connection.execute("PRAGMA synchronous=OFF")
    return connection


def charge(price, incidental, seconds):
    return sum(-(-rate * int(seconds) // 3600) for rate in (price, incidental))


class Cloud(FakeAws):
    """EC2 with idempotent tokens, a late inventory and one hour of retention."""

    def __init__(self, clock, before_send):
        super().__init__(clock=clock)
        self.before_send, self.machines, self.last_fault = before_send, {}, {}

    def run_spot(self, request):
        token = request["ClientToken"]
        self.before_send(request)
        self.clock.advance(self.latency)
        fault = self.last_fault[token] = self.faults.pop() if self.faults else None
        if fault == "crash_before":
            raise SystemExit
        if fault in (CAPACITY, DENIED):
            raise ProviderRefusal("AWS_REFUSED", fault)
        if fault != "timeout" and token not in self.machines:
            tags = {tag["Key"]: tag["Value"] for tag in request["TagSpecifications"][0]["Tags"]}
            self.machines[token] = SimpleNamespace(id=f"i-{token[-17:]}", launch=self.clock.now, end=None, tags=tags)
        if fault == "crash_after":
            raise SystemExit
        if fault is not None:
            raise ProviderRefusal("AWS_UNCERTAIN", fault, uncertain=True)
        return [self.machines[token].id]

    def instances(self, instance_ids=None, *, deadline=None):
        found, now = [], self.clock.now
        for machine in self.machines.values():
            left = 60 if machine.end is None else machine.end - now
            state = "running" if left > 50 else "shutting-down" if left > 0 else "terminated"
            if now >= machine.launch + 10 and left > -3600 and machine.id in (instance_ids or [machine.id]):
                found.append(Instance(machine.id, state, machine.tags, machine.launch))
        return found

    def owned_instances(self, deployment, *, deadline=None):
        return self.instances()

    def terminate(self, instance_ids):
        if self.deny:
            raise ProviderRefusal("AWS_REFUSED", DENIED)
        for machine in self.machines.values():
            if machine.id in instance_ids:
                assert int(machine.tags["ci-burst:expires-at"]) <= self.clock.now, "terminated before its expiry"
                machine.end = machine.end or self.clock.now + 60


class LedgerPropertyTests(unittest.TestCase):
    def test_random_sequences_keep_the_money_and_ownership_rules(self):
        self.reached = set()
        for seed in SEEDS:
            steps = []
            try:
                with tempfile.TemporaryDirectory() as directory:
                    self.run_sequence(random.Random(seed), directory, steps)
            except Exception as error:
                error.add_note(f"seed {seed}\n" + "\n".join(steps))
                raise
        self.assertEqual(REACHED - self.reached, set(), "the sequences no longer reach these outcomes")

    def run_sequence(self, rng, directory, steps):
        self.rng, self.clock, self.allowance = rng, Clock(), rng.randrange(150_000, 400_000)
        zones = [{"zone": zone, "subnet_id": f"subnet-0123456789abcdef{index}"} for index, zone in enumerate(ZONES)]
        config = {"aws": {"availability_zones": zones}, "budget": {"allowance": format_money(self.allowance)}}
        self.config = load(write_config(directory, config=config))
        self.cloud, self.observer = Cloud(self.clock, self.before_send), FakeObserver()
        self.pick, self.rows, self.facts = rng.choice, {}, {}
        identifiers = mock.patch("ci_burst.controller.uuid.uuid4", lambda: uuid.UUID(int=rng.getrandbits(128)))
        with identifiers, mock.patch("ci_burst.ledger.sqlite3.connect", connect_unsynced):
            for name in ["settings", *rng.choices(list(STEPS), STEPS.values(), k=45), "drain"]:
                steps.append(f"{self.clock.now:.0f} {name}")
                steps[-1] += f": {getattr(self, 'step_' + name)()}"
                self.check()

    def controller(self):
        self.started = self.clock.now
        self.window = self.started // self.config.budget.window_seconds * self.config.budget.window_seconds
        return Controller(self.config, observer=self.observer, aws=self.cloud, clock=self.clock)

    def read(self):
        with closing(Ledger(self.config.state.database).connect(create=False, read_only=True)) as ledger:
            return {row.id: row for row in ledger.operations()} if ledger.available else {}

    def outcome(self, result):
        found = [result["decision"], *result.get("reasons", ())]
        self.reached.update(found)
        self.assertNotIn("owned_state_discrepancy", found, "every instance here has an owner")
        return found

    def step_apply(self, demands=range(5), faults=FAULTS):
        demand, self.cloud.faults = self.pick(demands), self.rng.choices(faults, k=3)
        self.observer.observation = observation_demand(demand)
        self.cloud.spot_quote_value = {zone: quote(self.pick((10_000, 20_000, 40_000)), clock=self.clock,
                                                   availability_zone=zone) for zone in ZONES}
        self.cloud.latency, self.cloud.deny = self.pick((0, 0, 7, 90)), self.pick((0, 0, 0, 0, 1))
        try:
            return demand, self.outcome(self.controller().apply())
        except SystemExit:
            return demand, self.outcome({"decision": "crash"})

    def step_time(self):
        """Time passes, a job can end and the timer of the independent reaper can fire."""
        self.clock.advance(self.pick((5, 45, 400, 900, 3100, 8000)))
        for machine in [each for each in self.cloud.machines.values() if each.end is None][:self.pick((0, 1))]:
            machine.end = self.clock.now
        return self.pick((0, 0, 1)) and self.outcome(self.controller().reap(apply=True))

    def step_close(self):
        for row in [row for row in self.read().values() if row.state in ("intent", "uncertain")][:1]:
            return self.outcome(self.controller().close_intent(row.id, apply=True))

    def step_observe(self):
        self.controller().plan()
        budget, committed = self.controller().status()["budget"], format_money(self.exposure(self.rows))
        self.assertEqual(self.read(), self.rows, "a read-only command wrote to the ledger")
        self.assertEqual((budget["window_start"], budget["committed"]), (self.window, committed))

    def step_write_twice(self):
        """A final cost and a launch time are written once, whoever writes them again."""
        with closing(Ledger(self.config.state.database).connect()) as ledger:
            for row in [row for row in ledger.operations() if row.settled_micros and row.launch_time]:
                ledger.settle(row.id, 1, self.clock.now)
                ledger.set_launch_time(row.id, self.clock.now)

    def step_settings(self):
        config, pick = self.config, self.pick
        budget = replace(config.budget, window_seconds=pick((7200, 21600)), incidental_per_hour=pick((0, 5_000)),
                         non_compute_allowance=pick((10_000, 50_000)))
        self.config = replace(config, budget=budget, aws=replace(config.aws, max_spot_price=pick((40_000, 80_000))),
                              controller=replace(config.controller, max_instances=pick((1, 2, 3, 4))))

    def step_drain(self):
        """Once every instance has ended, each slot comes free and the next window admits a worker again."""
        for machine in self.cloud.machines.values():
            machine.end = machine.end or self.clock.now
        self.clock.advance(7200)
        self.step_apply([0], [None])
        while closed := self.step_close():
            self.assertEqual(closed, ["closed"])
        self.assertEqual([row.id for row in self.read().values() if row.state not in TERMINAL], [], "a slot stays")
        self.clock.advance(self.config.budget.window_seconds)
        self.assertEqual(self.step_apply([1], [None]), (1, ["launched"]))

    def before_send(self, request):
        """The rules that hold when a request leaves: what is on disk now is all that a restart would know."""
        token, rows, config = request["ClientToken"], self.read(), self.config
        [row] = [row for row in rows.values() if row.client_token == token]
        self.assertEqual((row.request(), row.instance_id, row.state in TERMINAL), (request, None, False))
        self.assertLessEqual(self.clock.now - row.created_at, 900, "a stale intent was sent")
        price = self.cloud.spot_quote_value[request["Placement"]["AvailabilityZone"]].price_micros
        if row.id not in self.facts:
            self.facts[row.id] = SimpleNamespace(request=request, price=price, config=config, admitted=self.started)
            live = [other for other in rows.values() if other.state not in TERMINAL]
            self.assertLessEqual(len(live), config.controller.max_instances)
            self.assertEqual([other for other in live if not other.instance_id], [row], "an open launch was passed")
            self.assertEqual(row.reservation_window, self.window, "not the window of docs/costs.md")
            self.assertLessEqual(self.exposure(rows), self.allowance, "admission overspends")
        elif request != self.facts[row.id].request:
            self.assertNotIn(token, self.cloud.last_fault, "a token was used for a second request")
            self.assertEqual(self.cloud.last_fault[self.facts[row.id].request["ClientToken"]], CAPACITY, "abandoned")
            self.reached.add("fallback")
            vars(self.facts[row.id]).update(request=request, price=price, config=config)

    def exposure(self, rows):
        """Spend charged to ``self.window`` in the rows plus the worst case of each live one (docs/costs.md)."""
        total = 0
        for row in rows.values():
            fact, lived = self.facts[row.id], 0
            mine = fact.admitted >= self.window  # whatever window_seconds was then
            budget, cap = fact.config.budget, max(fact.config.aws.max_spot_price, self.config.aws.max_spot_price)
            if row.state in TERMINAL:
                total += (row.settled_micros or 0) * mine
                if mine and row.settled_micros and row.reservation_window != self.window:
                    self.reached.add("spend_kept_by_an_edit")
                continue
            if row.instance_id:
                lived = max(60, min(self.clock.now, row.expires_at) - (row.launch_time or row.created_at))
                total += charge(fact.price, budget.incidental_per_hour, lived) * mine
            left = max(0, row.expires_at - row.created_at - lived)
            total += charge(cap, budget.incidental_per_hour, left) + budget.non_compute_allowance
        return total

    def check(self):
        rows, now, spent, cost = self.read(), self.clock.now, Counter(), CostModel.from_config(self.config)
        for identifier, old in self.rows.items():
            self.assertIn(identifier, rows, "an operation was lost")
            new = rows[identifier]
            self.assertEqual((new.expires_at, new.reservation_window), (old.expires_at, old.reservation_window))
            self.assertIn(old.instance_id, (None, new.instance_id), "a confirmed instance was replaced")
            if old.state in TERMINAL:
                self.assertEqual(new, old, "a finished operation changed")
            if old.state == "terminating":
                self.assertIn(new.state, ("terminating", *TERMINAL), "an ending worker is live again")
        machines = {machine.tags["ci-burst:operation"]: machine for machine in self.cloud.machines.values()}
        self.assertEqual(len(machines), len(self.cloud.machines), "one operation made two instances")
        for identifier, row in rows.items():
            machine, fact, billed = machines.get(identifier), self.facts[identifier], 0
            if machine:
                seconds = min(machine.end or now, now, row.expires_at) - machine.launch
                billed = charge(fact.price, fact.config.budget.incidental_per_hour, max(60, seconds))
                spent[row.reservation_window] += billed
            if row.state in TERMINAL:
                self.assertFalse(machine and now < (machine.end or now + 1), "a live instance lost its owner")
                self.assertGreaterEqual(row.settled_micros or 0, billed, "the settlement is below the bill")
                self.assertEqual(cost.committed_micros(row, now), row.settled_micros or 0, "a settled cost moved")
        self.assertLessEqual(max(spent.values(), default=0), self.allowance, "a window was billed above its allowance")
        self.rows = rows
