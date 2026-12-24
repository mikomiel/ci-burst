"""One read-only report for the operator: state, estimated cost, settings and their history.

It reads the configuration, the ledger and the directory of ``export``. It makes
no provider or queue call, needs no credential and writes nothing except
``--output``. The ledger is the only source of cost.

The ledger, the history and the export record are untrusted: the container of
every command that runs can write them. A history record is shown only when each
of its values passes the configuration validators, every value is escaped, and a
command holds only values that ``settings.command`` parsed and wrote again. A missing
file is a statement in the report; a ledger that cannot be read refuses the report.
"""

import json
import os
import re
import sqlite3
import stat
import time
from calendar import timegm
from html import escape
from pathlib import Path

from .config import MAX_INSTANCES, _instance_types, _integer, _money
from .cost import TERMINAL_STATES, CostModel
from .errors import ConfigRefusal, Refusal, StateRefusal
from .export import (
    CONFIG_HISTORY_FILE,
    FLEET_STALE_SECONDS,
    MAX_CONFIG_HISTORY_BYTES,
    _config_snapshot,
    _read_event_file,
    _refuse_repeated_member,
    _write_atomic,
    default_record_path,
)
from .ledger import Ledger, current_window
from .money import format_money, short_money
from .settings import AMOUNTS, COUNTS, command

DAY_SECONDS = 86400
DAYS = 30
HISTORY_ROWS = 40
#: More launches than this in the reported days refuse the report, so that one read stays bounded.
MAX_OPERATIONS = 100_000
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
DOCS = "https://github.com/mikomiel/ci-burst/blob/main/docs/"
COST_NOTE = (
    "Every amount is an ESTIMATE from the ledger, not the AWS bill, in the currency of the configured prices. "
    "It includes the public address and disk of a worker only at the rate budget.incidental_per_hour that applied when the worker started. "
    "It does not include data transfer, image storage and surplus CPU credits."
)
#: The settings on the page, each with what it does.
SETTINGS = {
    "controller.max_instances": "The largest number of workers that run at the same time.",
    "controller.min_queue_wait_seconds": "How many seconds a job waits before a worker may start for it.",
    "budget.allowance": "The most that one budget window may spend or reserve, by the estimate.",
    "aws.max_spot_price": "The highest price for one hour of one worker. A higher Spot price stops new workers.",
    "aws.launch_template_version": "The launch template version, which selects the worker image, except in a zone that has its own version.",
    "aws.instance_types": "The instance types that may start, in order of preference.",
    "aws.region": "The AWS Region of the workers.",
}
#: docs/container.md, "Rollback", step 1. A test compares the two.
STOP_COMMANDS = (
    "systemctl disable --now ci-burst-apply.timer",
    "systemctl stop ci-burst-apply.service",
    "systemctl is-active ci-burst-apply.service",
    "podman rm --force --ignore --time 5 ci-burst-apply",
    "podman ps -a --filter name=ci-burst-apply",
)


def build(config, now=None):
    """Return the report as one bounded JSON document."""
    now = time.time() if now is None else now
    snapshot = _config_snapshot(config)
    record = default_record_path(config.state.database)
    ledger = _read_ledger(config, now)
    try:
        info = os.lstat(record)
        exported = info.st_mtime if stat.S_ISREG(info.st_mode) else None
    except OSError:
        exported = None
    warnings = []
    if ledger is None:
        warnings.append("There is no ledger at the configured path, so there are no workers and no costs to show.")
    if exported is None:
        warnings.append("There is no export record beside the ledger: no export has completed here.")
    else:
        warnings += _age_warning("The last export", exported, now)
    observed = ledger and ledger["observed"]
    if observed is not None:
        warnings += _age_warning("The last controller record of the runners", observed, now)
    return {
        "decision": "reported",
        "generated_at": _utc(now),
        "deployment": config.deployment,
        "workers": ledger and ledger["workers"],
        "max_instances": config.controller.max_instances,
        "warnings": warnings,
        "costs": ledger and ledger["costs"],
        "settings": {key: snapshot.get(key, config.aws.region) for key in SETTINGS},
        "history": _history(record.parent / CONFIG_HISTORY_FILE, snapshot),
    }


def _utc(seconds):
    return time.strftime(TIME_FORMAT, time.gmtime(seconds))


def _seconds(text):
    return timegm(time.strptime(text, TIME_FORMAT))


def _age_warning(what, when, now):
    """One warning when ``when`` is old, or later than this run."""
    age = int(now - when)
    if age < -60:
        return [f"{what} has a time after this page. Check the clock of the host."]
    if age <= FLEET_STALE_SECONDS:
        return []
    size, unit = next((s, u) for s, u in ((DAY_SECONDS, "days"), (3600, "hours"), (60, "minutes")) if age >= 2 * s)
    return [f"OLD DATA: {what[0].lower()}{what[1:]} is {age // size} {unit} old, so this page can be wrong."]


def _read_ledger(config, now):
    """Workers and costs from the ledger, or ``None`` when there is no ledger."""
    ledger = Ledger(config.state.database, clock=lambda: now)
    try:
        ledger.connect(create=False, read_only=True)
        if not ledger.available:
            return None
        today = int(now // DAY_SECONDS)
        rows = ledger.recent_operations((today - DAYS + 1) * DAY_SECONDS, MAX_OPERATIONS + 1)
        if len(rows) > MAX_OPERATIONS:
            raise StateRefusal("STATE_UNREADABLE", f"more than {MAX_OPERATIONS} launches in {DAYS} days")
        cost = CostModel.from_config(config)
        window = current_window(now, config.budget.window_seconds)
        totals = ledger.window_totals(window, cost, now, config.budget.window_seconds)
        fleet = ledger.latest_fleet_observation()
        return {
            "workers": len(ledger.nonterminal_operations()),
            "observed": fleet and int(fleet["observed_at"]),
            "costs": _costs(rows, cost, now, today) | {
                "window": {
                    "start": _utc(window),
                    "seconds": config.budget.window_seconds,
                    "spend": format_money(totals["spend"]),
                    "committed": format_money(totals["committed"]),
                    "allowance": format_money(config.budget.allowance),
                },
            },
        }
    except (sqlite3.Error, OSError, ArithmeticError, RecursionError, TypeError, ValueError) as error:
        raise StateRefusal("STATE_UNREADABLE", type(error).__name__) from None
    finally:
        ledger.close()


def _costs(rows, cost, now, today):
    """Total each day by the rule of the budget window: settled where known, else accrued."""
    workers, micros, unsettled = [0] * DAYS, [0] * DAYS, 0
    for row in rows:
        ended = row.state in TERMINAL_STATES
        # A clock that stepped back leaves rows in the future; they count as today.
        age = today - int(min(row.created_at, now) // DAY_SECONDS)
        micros[age] += cost.committed_micros(row, now) if ended else cost.accrued_micros(row, now)
        if row.instance_id is not None:
            workers[age] += 1
            unsettled += ended and row.settled_micros is None
    return {
        "note": COST_NOTE,
        "today": format_money(micros[0]),
        "last_7_days": format_money(sum(micros[:7])),
        "last_30_days": format_money(sum(micros)),
        "unsettled": unsettled,
        "days": [
            {"day": _utc((today - age) * DAY_SECONDS)[:10], "workers": workers[age], "cost": format_money(micros[age])}
            for age in range(DAYS)
        ],
    }


def _history(path, snapshot):
    """The newest configuration changes; a line that does not validate is only counted."""
    records, damaged, state = [], 0, "read"
    try:
        content = _read_event_file(path, MAX_CONFIG_HISTORY_BYTES)
    except OSError:
        content, state = b"", "unreadable"
    if content is None:
        content, state = b"", "missing"
    for line in content.splitlines():
        try:
            records.append(_history_record(line))
        except (ConfigRefusal, KeyError, TypeError, ValueError, RecursionError):
            damaged += 1
    changes = [
        {
            "seen": new["ts"],
            "setting": key if key in SETTINGS else "other settings",
            "old": old[key] if key in SETTINGS else None,
            "new": new[key] if key in SETTINGS else None,
            "restore": None,
        }
        for old, new in zip(records[-2::-1], records[:0:-1])
        for key in snapshot
        if old[key] != new[key]
    ]
    # Only the newest change of a setting can still be in force: a value can come back later.
    for key, change in {change["setting"]: change for change in reversed(changes)}.items():
        if key in COUNTS + AMOUNTS and change["new"] == snapshot[key]:
            change["restore"] = command({key: change["old"]}, {key: change["new"]})
    return {
        "state": state,
        "since": records[0]["ts"] if records else None,
        "current_settings_recorded": bool(records) and records[-1] == {"ts": records[-1]["ts"], **snapshot},
        "damaged_lines": damaged,
        "older_changes": max(0, len(changes) - HISTORY_ROWS),
        "changes": changes[:HISTORY_ROWS],
    }


def _history_record(line):
    """Return one record with only validated values, or raise."""
    raw = json.loads(line, object_pairs_hook=_refuse_repeated_member)
    record = {"ts": _utc(_seconds(raw["ts"]))}
    # The bounds of the configuration parser.
    for key, minimum, maximum in (
        ("controller.max_instances", 1, MAX_INSTANCES),
        ("controller.min_queue_wait_seconds", 0, 3600),
        ("aws.launch_template_version", 1, 10_000),
    ):
        record[key] = _integer(raw, key, "history", minimum=minimum, maximum=maximum)
    for key in ("budget.allowance", "aws.max_spot_price"):
        if len(raw[key]) > 32:
            raise ValueError(key)
        record[key] = format_money(_money(raw, key, "history"))
    types = raw["aws.instance_types"]
    if not isinstance(types, list):
        raise ValueError("aws.instance_types")
    record["aws.instance_types"] = list(_instance_types({"instance_types": types})) if types != [] else []
    if not re.fullmatch("[0-9a-f]{64}", raw["other_settings_sha256"]):
        raise ValueError("other_settings_sha256")
    record["other_settings_sha256"] = raw["other_settings_sha256"]
    return record


# -- output -------------------------------------------------------------
def check_output(config, path):
    """Refuse an output path that is an input, or is not a plain file in an existing directory."""
    target = Path(path)
    if not target.parent.is_dir():
        raise Refusal("OUTPUT_REFUSED", "the directory of --output does not exist")
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise Refusal("OUTPUT_REFUSED", "--output is a link or is not a regular file")
    database = config.state.database
    inputs = {p.parent.resolve() for p in (database, database.resolve(), default_record_path(database))}
    if target.resolve() == config.path.resolve() or inputs.intersection(target.resolve().parents):
        raise Refusal("OUTPUT_REFUSED", "--output is the configuration or is in the directory of the ledger or export")


def write_output(config, path, text):
    """Replace the file by a rename in its own directory, readable for a web server."""
    check_output(config, path)
    _write_atomic(path, text, mode=0o644)


STYLE = """
:root{color-scheme:light dark}
body{font:16px/1.5 system-ui,sans-serif;max-width:46rem;margin:0 auto;padding:1rem}
h1{font-size:1.5rem;margin:0}h2{font-size:1.2rem;margin:2rem 0 .5rem}
.warn{border-left:.3rem solid #c60;padding:.4rem .8rem;font-weight:600}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%}
code{overflow-wrap:anywhere}th,td{text-align:left;padding:.25rem .5rem .25rem 0;border-bottom:1px solid #8884;vertical-align:top}
.n{text-align:right;font-variant-numeric:tabular-nums}.bar{width:35%}.day{white-space:nowrap}
.bar span{display:block;height:.8rem;margin-top:.35rem;background:#37c}
dt{font-weight:600;margin-top:.7rem}dd{margin:0;overflow-wrap:anywhere}
pre{overflow-x:auto;padding:.6rem;border:1px solid #8886}
"""


def _amount(text):
    """An amount rounded to two decimals for display; the JSON report keeps all six."""
    return "under 0.01" if 0 < float(text) < 0.01 else f"{float(text):.2f}"


def _value(value):
    """One setting as escaped text, without the padding zeros of an amount."""
    if isinstance(value, list):
        value = ", ".join(value) or "the type of the launch template"
    return escape(short_money(str(value)))


def _minute(text):
    return escape(f"{text[:10]} {text[11:16]} UTC")


def _paragraphs(texts, kind=""):
    return "".join(f"<p{kind}>{escape(text)}</p>\n" for text in texts)


def _table(names, rows):
    head = "".join(f"<th>{name}</th>" for name in names)
    return f'<div class="scroll"><table><thead><tr>{head}</tr></thead><tbody>\n{"".join(rows)}</tbody></table></div>\n'


def _cost_html(costs):
    if costs is None:
        return "<p>There is no ledger, so there is no cost to show.</p>\n"
    window = costs["window"]
    totals = (
        ("Today (UTC)", _amount(costs["today"])),
        ("Current budget window", f"{_amount(window['spend'])} of {_amount(window['allowance'])}"),
        ("The same, with what running workers can still cost",
         f"{_amount(window['committed'])} of {_amount(window['allowance'])}"),
        ("Last 7 days", _amount(costs["last_7_days"])),
        ("Last 30 days", _amount(costs["last_30_days"])),
    )
    notes = [costs["note"], f"The budget window has {window['seconds'] / 3600:g} hours and began at {window['start']}."]
    if costs["unsettled"]:
        notes.append(f"{costs['unsettled']} ended workers have no settled cost; their estimate comes from their run time.")
    amounts = [float(day["cost"]) for day in costs["days"]]
    top = max(amounts) or 1
    rows = (
        f'<tr><td class="day">{escape(day["day"])}</td><td class="n">{day["workers"]}</td>'
        f'<td class="n">{escape(_amount(day["cost"]))}</td>'
        f'<td class="bar"><span style="width:{100 * amount / top:.0f}%"></span></td></tr>\n'
        for day, amount in zip(costs["days"], amounts)
    )
    return (
        _table(("Period", "ESTIMATE"), (f"<tr><td>{escape(n)}</td><td>{escape(v)}</td></tr>\n" for n, v in totals))
        + _paragraphs(notes)
        + "<h2>Estimated cost per day</h2>\n<p>A worker counts on the UTC day on which it was requested.</p>\n"
        + _table(("Day", "Workers", "ESTIMATE", ""), rows)
    )


def _history_html(history):
    notes = []
    if history["state"] == "missing":
        notes.append("There is no configuration history yet. The next run of export records the current settings.")
    elif history["state"] == "unreadable":
        notes.append("The configuration history cannot be read. Export records no change until a person removes that file.")
    elif not history["current_settings_recorded"]:
        notes.append("The current settings are not in the history yet. The next run of export records them.")
    if history["damaged_lines"]:
        notes.append(f"{history['damaged_lines']} damaged lines are left out, so changes can be missing here.")
    if history["since"]:
        notes.append(f"The history begins at {history['since']}. A time is when export saw the change.")
    if history["older_changes"]:
        notes.append(f"{history['older_changes']} older changes are not shown.")
    rows = [
        f"<tr><td>{_minute(change['seen'])}</td><td>{escape(change['setting'])}<br>"
        + ("changed" if change["old"] is None else f"{_value(change['old'])} &rarr; {_value(change['new'])}")
        + (f"<br>Restore: <code>{escape(change['restore'])}</code>" if change["restore"] else "")
        + "</td></tr>\n"
        for change in history["changes"]
    ]
    return _paragraphs(notes) + (_table(("Seen", "Change"), rows) if rows else "")


def render_html(report):
    """Return the report as one self-contained page: no script, no form, no external resource."""
    made = _minute(report["generated_at"])
    workers, limit = report["workers"], report["max_instances"]
    state = f"Workers unknown, limit {limit}" if workers is None else f"{workers} of {limit} workers in use"
    settings = "".join(
        f"<dt>{escape(key)}</dt><dd><strong>{_value(value)}</strong> <br>{escape(SETTINGS[key])}</dd>\n"
        for key, value in report["settings"].items()
    )
    stop = "\n".join(STOP_COMMANDS)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<meta name="referrer" content="no-referrer">
<title>ci-burst: {escape(report["deployment"])}</title>
<style>{STYLE}</style>
</head>
<body>
<h1>{state}</h1>
<p>Deployment {escape(report["deployment"])}. Page made at <strong>{made}</strong>. This page does not update itself.
If that time is more than 15 minutes ago, load the page again. If the time stays, the page is old: do not trust it.</p>
{_paragraphs(report["warnings"], ' class="warn"')}
<h2>Estimated cost</h2>
{_cost_html(report["costs"])}
<h2>Current settings</h2>
<dl>
{settings}</dl>
<h2>Changes of settings</h2>
{_history_html(report["history"])}
<h2>Change a setting</h2>
<p>This page cannot change anything. Settings change only in the deployment TOML on the controller host.
There, as root, <code>ci-burst-settings SETTING=VALUE</code> shows the effect of a change of one of the first four
settings. It changes the file only with <code>--apply</code>: read <a href="{DOCS}panel.md#change-a-setting">the steps</a>.
<a href="{DOCS}configuration.md">The configuration guide</a> describes each setting.</p>
<h2>Stop new workers</h2>
<p>Run all of these commands on the controller host, as root. The timer command alone does not end a run in progress.
The last command must list nothing. Keep the cleanup timer on. A run that you stop can already have requested a worker:
then follow <a href="{DOCS}container.md#rollback">the rollback steps</a>.</p>
<pre>{escape(stop)}</pre>
</body>
</html>
"""
