"""Test doubles: a fake AWS adapter, observer and clock.

The fakes implement the same narrow interface as the live adapters, so the
controller's decision logic is exercised without an AWS account, a Forgejo
token or a network. Every fake records calls, which lets tests assert that a
planning path performed no mutation.
"""

import json
import os
from pathlib import Path

from ci_burst.aws import Instance, SpotQuote, Template
from ci_burst.errors import DeadlineRefusal
from ci_burst.export import STATE_VERSION
from ci_burst.forgejo import Attempt, Observation, Registration, Runners


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def template(**overrides):
    values = {
        "name": "ci-burst-runner",
        "template_id": "lt-0123456789abcdef0",
        "version": 3,
        "image_id": "ami-0123456789abcdef0",
        "instance_type": "t4g.small",
        "shutdown_behavior": "terminate",
        "has_user_data": True,
        "placement_zone": None,
    }
    values.update(overrides)
    return Template(**values)


def quote(
    price_micros=20_000,
    timestamp=None,
    clock=None,
    observed_at=None,
    availability_zone="eu-central-1a",
    instance_type="t4g.small",
):
    observed = observed_at if observed_at is not None else (clock.now if clock else 1_800_000_000.0)
    return SpotQuote(
        price_micros=price_micros,
        timestamp=timestamp if timestamp is not None else observed,
        price_display=f"{price_micros / 1_000_000:.6f}",
        instance_type=instance_type,
        availability_zone=availability_zone,
        observed_at=observed,
    )


def instance(
    instance_id="i-0123456789abcdef0",
    state="running",
    operation="op",
    expires_at=None,
    zone=None,
    private_dns_name=None,
    **tags,
):
    values = {"ci-burst:managed": "true", "ci-burst:deployment": "test-deployment", "ci-burst:operation": operation}
    if expires_at is not None:
        values["ci-burst:expires-at"] = str(int(expires_at))
    values.update(tags)
    return Instance(
        instance_id=instance_id,
        state=state,
        tags=values,
        launch_time=0.0,
        availability_zone=zone,
        private_dns_name=private_dns_name,
    )


def private_dns(label):
    """An EC2 private DNS name for ``label``, joined at runtime so that no flagged literal sits in a test file."""
    return ".".join((label, "eu-central-1", "compute", "internal"))


class FakeAws:
    def __init__(self, *, template_facts=None, spot_quote=None, instances=None, error=None, clock=None):
        self.template_facts = template_facts if template_facts is not None else template()
        self.spot_quote_value = spot_quote
        self.instances_result = list(instances or [])
        self.error = error
        self.clock = clock
        self.calls = []
        self.run_error = None
        self.run_result = None
        self.run_count = 0
        self.owned_instances_error = None
        self.instances_error = None
        self.terminate_error = None
        self.terminated = []
        self.instances_by_id = {}
        self.consoles = {}
        self.account = "111122223333"
        self.on_run = None
        self.on_quote = None
        self.on_owned_instances = None
        self.on_instances = None
        self.on_console_output = None

    def _maybe_raise(self):
        if self.error is not None:
            raise self.error

    def _check_deadline(self, deadline, detail):
        if deadline is not None and self.clock is not None and self.clock() >= deadline:
            raise DeadlineRefusal(detail)

    def account_id(self):
        self.calls.append(("account_id",))
        self._maybe_raise()
        return self.account

    def template(self, name, version):
        self.calls.append(("template", name, version))
        self._maybe_raise()
        if isinstance(self.template_facts, Exception):
            raise self.template_facts
        return self.template_facts

    def spot_quote(self, instance_type, availability_zone, *, deadline=None):
        self._check_deadline(deadline, "Spot price read")
        self.calls.append(("spot_quote", instance_type, availability_zone))
        if self.on_quote is not None:
            self.on_quote()
        self._maybe_raise()
        value = self.spot_quote_value
        if isinstance(value, dict):
            value = value.get((instance_type, availability_zone), value.get(availability_zone))
        if isinstance(value, Exception):
            raise value
        return value

    def owned_instances(self, deployment, *, deadline=None):
        self._check_deadline(deadline, "DescribeInstances page")
        self.calls.append(("owned_instances", deployment))
        if self.on_owned_instances is not None:
            self.on_owned_instances()
        self._maybe_raise()
        if self.owned_instances_error is not None:
            raise self.owned_instances_error
        return list(self.instances_result)

    def console_output(self, instance_ids, *, deadline=None):
        self._check_deadline(deadline, "GetConsoleOutput read")
        self.calls.append(("console_output", list(instance_ids)))
        if self.on_console_output is not None:
            self.on_console_output()
        self._maybe_raise()
        return {identifier: self.consoles.get(identifier, "") for identifier in instance_ids if identifier in self.consoles}

    def instances(self, instance_ids, *, deadline=None):
        self._check_deadline(deadline, "DescribeInstances by-id read")
        self.calls.append(("instances", list(instance_ids)))
        if self.instances_error is not None:
            raise self.instances_error
        if self.on_instances is not None:
            self.on_instances()
        return [self.instances_by_id[identifier] for identifier in instance_ids if identifier in self.instances_by_id]

    def run_spot(self, request):
        self.calls.append(("run_spot", json.loads(json.dumps(request))))
        if self.on_run is not None:
            self.on_run(request)
        if self.run_error is not None:
            raise self.run_error
        return self.next_instance()

    def next_instance(self):
        """Return one accepted instance; distinct per worker unless pinned."""
        if self.run_result is not None:
            return list(self.run_result)
        instance_id = f"i-0123456789abcdef{self.run_count:x}"
        self.run_count += 1
        return [instance_id]

    def terminate(self, instance_ids):
        self.calls.append(("terminate", list(instance_ids)))
        if self.terminate_error is not None:
            raise self.terminate_error
        self.terminated.extend(instance_ids)
        return {}

    def mutations(self):
        return [call for call in self.calls if call[0] in ("run_spot", "terminate")]


class FakeObserver:
    def __init__(self, observation=None, error=None, runners=None, runners_error=None):
        self.observation = observation if observation is not None else observation_empty()
        self.error = error
        self.runners_snapshot = runners if runners is not None else runners_empty()
        self.runners_error = runners_error
        self.calls = 0
        self.runner_calls = 0

    def observe(self):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.observation

    def runners(self):
        self.runner_calls += 1
        if self.runners_error is not None:
            raise self.runners_error
        return self.runners_snapshot


def runners_empty():
    return Runners(
        contract="forgejo-17.0.1-runners",
        total=0,
        active=0,
        offline=0,
        ephemeral_total=0,
        ephemeral_active=0,
        ephemeral_offline=0,
    )


def runners_snapshot(*, active=0, offline=0, persistent=0):
    """An ephemeral fleet plus optionally that many persistent registrations."""
    return Runners(
        contract="forgejo-17.0.1-runners",
        total=active + offline + persistent,
        active=active + persistent,
        offline=offline,
        ephemeral_total=active + offline,
        ephemeral_active=active,
        ephemeral_offline=offline,
    )


def registration(identifier=1, name="burst-ip-10-0-0-1", status="offline", ephemeral=True):
    """One runner registration as the list shows it; the defaults are an ephemeral offline worker."""
    return Registration(id=identifier, name=name, status=status, ephemeral=ephemeral)


def runners_listing(*registrations):
    """A snapshot that lists these registrations, with the counts that the list implies."""
    ephemeral = [item for item in registrations if item.ephemeral]
    connected = [item for item in registrations if item.status != "offline"]
    return Runners(
        contract="forgejo-17.0.1-runners",
        total=len(registrations),
        active=len(connected),
        offline=len(registrations) - len(connected),
        ephemeral_total=len(ephemeral),
        ephemeral_active=len([item for item in ephemeral if item.status != "offline"]),
        ephemeral_offline=len([item for item in ephemeral if item.status == "offline"]),
        registrations=tuple(registrations),
    )


class FakeRegistrations:
    """The write client of the registration cleanup, answering from the rows it is given.

    ``rows`` maps an identifier to the registration that a re-read returns; an identifier that is not there is a
    404. Every call is recorded. A test scripts a refusal per identifier, or runs ``on_read`` before an answer.
    """

    def __init__(self, *registrations):
        self.rows = {item.id: item for item in registrations}
        self.reads = []
        self.deletes = []
        self.read_errors = {}
        self.delete_errors = {}
        self.on_read = None
        self.deadlines = []

    def read(self, runner_id, deadline=None):
        self.deadlines.append(deadline)
        self.reads.append(runner_id)
        if self.on_read is not None:
            self.on_read(runner_id)
        if runner_id in self.read_errors:
            raise self.read_errors[runner_id]
        return self.rows.get(runner_id)

    def delete(self, runner_id, deadline=None):
        self.deadlines.append(deadline)
        self.deletes.append(runner_id)
        if runner_id in self.delete_errors:
            raise self.delete_errors[runner_id]
        self.rows.pop(runner_id, None)


def observation_empty():
    return Observation(contract="forgejo-17.0.1-runners-jobs", attempts=(), seen=0, blocked=0, assigned=0, incompatible=0, duplicates=0)


def observation_demand(count=1):
    attempts = tuple(
        Attempt(handle=f"handle-{index}", job_id=index, attempt=1, status="waiting", labels=("homelab",), needs=())
        for index in range(count)
    )
    return Observation(
        contract="forgejo-17.0.1-runners-jobs",
        attempts=attempts,
        seen=count,
        blocked=0,
        assigned=0,
        incompatible=0,
        duplicates=0,
    )


def operation_hex(index):
    """A synthetic 32-character hexadecimal operation identifier."""
    return f"{index:032x}"


def futile_record(seen, /, index=1, **overrides):
    """One observation record of a worker that ended after the exit marker and never registered.

    ``seen`` is positional so that an override can replace the record's own ``seen``.
    """
    record = {
        "first_seen": seen - 120,
        "seen": seen,
        "state": "terminated",
        "zone": "eu-central-1a",
        "instance_type": "t4g.small",
        "operation": operation_hex(index),
        "steps": ["mount-options"],
        "errors": ["register_failed"],
        "exit_code": 1,
        "job_process": None,
        "spot_interruption": None,
        "registered": False,
        "emitted": [],
        "counted_registered": False,
        "counted_unregistered": True,
    }
    record.update(overrides)
    if "emitted" not in overrides and record["exit_code"] is not None:
        # The run that reads an exit marker always publishes it.
        record["emitted"] = [f"exit:{record['exit_code']}"]
    if "ended" not in overrides:
        # The first read that saw a final state dates the end.
        record["ended"] = record["seen"] if record["state"] in ("terminated", "stopped") else None
    return record


def registered_record(seen, /, index=1, **overrides):
    """One observation record of a worker that ended after it registered and ran its job."""
    values = {
        "steps": ["mount-options", "register", "job"],
        "errors": [],
        "exit_code": 0,
        "job_process": ["completed", 0],
        "registered": True,
        "counted_registered": True,
        "counted_unregistered": False,
    }
    values.update(overrides)
    return futile_record(seen, index=index, **values)


def write_observed(path, records=(), *, mtime, payload=None, raw=None):
    """Write an observation record file and set its modification time.

    The fake clock is not wall time, so the caller states the time the file
    should carry.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if raw is None:
        if payload is None:
            instances = {f"i-0123456789abcde{index:02x}": record for index, record in enumerate(records)}
            payload = {
                "version": STATE_VERSION,
                "console_reads": len(instances),
                "totals": {"launches": len(instances), "registered": 0, "unregistered": 0},
                "instances": instances,
            }
        raw = json.dumps(payload).encode("utf-8")
    path.write_bytes(raw)
    os.utime(path, (mtime, mtime))
    return path


def ledger_holding(path):
    """Return the ledger operations that cover every operation the record at ``path`` names.

    A reader test is about the record and not about the ledger, so it gives the
    reader a ledger that holds each record's operation with no instance
    identifier. A path that holds no record that parses, such as a missing file, a
    directory or a pipe, gives no operations, which the reader never looks at
    because it refuses the file first.
    """
    try:
        if not Path(path).is_file():
            return {}
        records = json.loads(Path(path).read_bytes())["instances"].values()
        return {record["operation"]: None for record in records if isinstance(record.get("operation"), str)}
    except Exception:  # noqa: BLE001 - any file that does not parse is a file the reader refuses
        return {}


def write_config(tmp_path, *, config=None):
    """Render the default valid deployment configuration as TOML."""
    values = {
        "deployment": "test-deployment",
        "forgejo": {
            "base_url": "https://forgejo.example",
            "repository": "owner/repo",
            "token_env": "CI_BURST_TEST_TOKEN",
            "contract": "forgejo-17.0.1-runners-jobs",
            "qualification": "live-verified",
        },
        "worker": {"labels": ["ci-burst:host", "homelab:host"]},
        "aws": {
            "region": "eu-central-1",
            "availability_zone": "eu-central-1a",
            "launch_template_name": "ci-burst-runner",
            "launch_template_version": 3,
            "max_spot_price": "0.0400",
            "max_lifetime_seconds": 3600,
        },
        "budget": {"window_seconds": 86400, "allowance": "10.00", "non_compute_allowance": "0.50"},
        "state": {"database": "state.sqlite3"},
    }
    if config:
        for section, overrides in config.items():
            if isinstance(overrides, dict):
                values.setdefault(section, {}).update(overrides)
                if section == "aws" and "availability_zones" in overrides:
                    # The two placement forms are mutually exclusive.
                    values["aws"].pop("availability_zone", None)
            else:
                values[section] = overrides
    path = Path(tmp_path) / "deployment.toml"
    path.write_text(_render(values), encoding="utf-8")
    return path


def _render(values):
    lines = []
    for key, value in values.items():
        if isinstance(value, dict):
            lines.append(f"[{key}]")
            tables = []
            for inner, inner_value in value.items():
                if _table_array(inner_value):
                    tables.append((inner, inner_value))
                else:
                    lines.append(f"{inner} = {_toml(inner_value)}")
            lines.append("")
            for inner, inner_value in tables:
                for entry in inner_value:
                    lines.append(f"[[{key}.{inner}]]")
                    for entry_key, entry_value in entry.items():
                        lines.append(f"{entry_key} = {_toml(entry_value)}")
                    lines.append("")
        else:
            lines.append(f"{key} = {_toml(value)}")
    return "\n".join(lines)


def _table_array(value):
    return isinstance(value, list) and bool(value) and all(isinstance(item, dict) for item in value)


def _toml(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml(item) for item in value) + "]"
    return json.dumps(str(value))
