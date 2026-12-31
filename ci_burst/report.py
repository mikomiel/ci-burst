"""One read-only report for the operator: state, estimated cost, settings and their history.

It reads the configuration, the ledger, the directory of ``export`` and the pause
file. It makes no provider or queue call, needs no credential and writes nothing
except ``--output``. The ledger is the only source of cost.

The ledger, the history and the export record are untrusted: the container of
every command that runs can write them. A history record is shown only when each
of its values passes the configuration validators, every value is escaped, and a
command holds only values that ``settings.command`` parsed and wrote again. A missing
file is a statement in the report; a ledger that cannot be read refuses the report.
"""

import json
import math
import os
import re
import sqlite3
import stat
import time
from calendar import timegm
from html import escape
from pathlib import Path

from . import pause
from .config import (
    DEFAULT_WATCH_SAVING_PERCENT,
    MAX_INSTANCES,
    MAX_WATCHED_TYPES,
    _instance_types,
    _integer,
    _money,
    _type_names,
)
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
#: The time chart: one day in quarters of an hour, the current one included.
SLOT_SECONDS = 900
SLOTS = 96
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
    "aws.instance_types": "The instance types that may start, in order of preference unless a price moves one to the front.",
    "aws.prefer_cheaper_by_percent": "A listed type that is this many percent cheaper than the first goes first. 0 keeps the listed order.",
    "aws.watch_instance_types": "Instance types that are only watched, not candidates of a new start. export compares their price with the listed types.",
    "aws.watch_saving_percent": "A watched type is reported when it is this many percent cheaper than every listed type.",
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
    snapshot = _with_defaults(_config_snapshot(config))
    record = default_record_path(config.state.database)
    ledger = _read_ledger(config, now)
    try:
        info = os.lstat(record)
        exported = info.st_mtime if stat.S_ISREG(info.st_mode) else None
    except OSError:
        exported = None
    held = pause.read_pause(lambda: now)
    warnings = []
    if held is not None:
        warnings.append(
            "New workers are paused because the pause state cannot be read. Run ci-burst-pause resume on the host, or pause again."
            if held.until is None
            else f"New workers are paused until {pause.utc(held.until)}. Reason: {held.text}"
        )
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
        **({} if held is None else {"pause": held.as_dict()}),
        "warnings": warnings,
        "running": ledger and ledger["running"],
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
        in_use = ledger.nonterminal_operations()
        return {
            "workers": len(in_use),
            "observed": fleet and int(fleet["observed_at"]),
            "running": _running(in_use, rows, now),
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


def _running(in_use, rows, now):
    """The most workers at the same time in each slot, oldest slot first.

    A worker counts as on the first line of the page: from its admission until the ledger saw its end.
    """
    # A clock that stepped back leaves rows in the future; they count as now.
    edges = [(min(row.created_at, now), 1) for row in in_use]
    for row in rows:
        if row.state in TERMINAL_STATES and row.instance_id is not None:
            start = min(row.created_at, now)
            edges += [(start, 1), (max(start, min(row.updated_at, now)), -1)]
    # At one moment an end sorts before a start, so a replacement is not two workers.
    edges.sort()
    peaks, count, position = [], 0, 0
    last = int(now // SLOT_SECONDS)
    for slot in range(last - SLOTS + 1, last + 1):
        # A worker that ends at the first moment of a slot does not count in it.
        while position < len(edges) and edges[position][0] <= slot * SLOT_SECONDS:
            count += edges[position][1]
            position += 1
        peak = count
        while position < len(edges) and edges[position][0] < (slot + 1) * SLOT_SECONDS:
            count += edges[position][1]
            peak = max(peak, count)
            position += 1
        peaks.append({"start": _utc(slot * SLOT_SECONDS), "workers": peak})
    return peaks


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


def _with_defaults(settings):
    """A snapshot or a record with the settings that it names only when they are set."""
    return {
        "aws.prefer_cheaper_by_percent": 0,
        "aws.watch_instance_types": [],
        "aws.watch_saving_percent": DEFAULT_WATCH_SAVING_PERCENT,
        **settings,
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
            records.append(_with_defaults(_history_record(line)))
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
    key = "aws.prefer_cheaper_by_percent"
    if key in raw:
        record[key] = _integer(raw, key, "history", minimum=0, maximum=99)
    key = "aws.watch_instance_types"
    if key in raw:
        record[key] = list(_type_names(raw[key], key, MAX_WATCHED_TYPES))
    key = "aws.watch_saving_percent"
    if key in raw:
        record[key] = _integer(raw, key, "history", minimum=1, maximum=99)
    if not re.fullmatch("[0-9a-f]{64}", raw["other_settings_sha256"]):
        raise ValueError("other_settings_sha256")
    record["other_settings_sha256"] = raw["other_settings_sha256"]
    return record


# -- output -------------------------------------------------------------
def check_output(config, path):
    """Refuse an output path that is an input or in an input directory, or is not a plain file in an existing directory."""
    target = Path(path)
    if not target.parent.is_dir():
        raise Refusal("OUTPUT_REFUSED", "the directory of --output does not exist")
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise Refusal("OUTPUT_REFUSED", "--output is a link or is not a regular file")
    database = config.state.database
    inputs = {p.parent.resolve() for p in (database, database.resolve(), default_record_path(database))}
    inputs.add(pause.PAUSE_FILE.parent.resolve())
    if target.resolve() == config.path.resolve() or inputs.intersection(target.resolve().parents):
        raise Refusal("OUTPUT_REFUSED", "--output is the configuration or is in the directory of the ledger, export or pause")


def write_output(config, path, text):
    """Replace the file by a rename in its own directory, readable for a web server."""
    check_output(config, path)
    _write_atomic(path, text, mode=0o644)


STYLE = """
:root{color-scheme:light dark;--page:#f5f5f4;--card:#fff;--text:#191919;--soft:#666;--line:#e4e4e2;--mark:#257de0}
@media (prefers-color-scheme:dark){:root{--page:#111;--card:#191919;--text:#efefef;--soft:#9c9c9c;--line:#333;--mark:#338ced}}
body{font:16px/1.5 system-ui,sans-serif;max-width:60rem;margin:0 auto;padding:1rem;background:var(--page);color:var(--text)}
h1{font-size:2rem;line-height:1.2;margin:.5rem 0}h2{font-size:1.2rem;margin:2rem 0 .5rem}h3{font-size:1rem;margin:0}
a{color:inherit}p{max-width:46rem}.soft{color:var(--soft);font-size:.875rem;margin:.25rem 0}
.warn{border-left:.3rem solid #c60;padding:.4rem .8rem;font-weight:600}
.tiles,.charts{display:grid;gap:.75rem;grid-template-columns:repeat(auto-fit,minmax(9.5rem,1fr))}
.charts{grid-template-columns:repeat(auto-fit,minmax(min(20rem,100%),1fr));margin-top:.75rem}
.card{background:var(--card);border:1px solid var(--line);border-radius:.5rem;padding:.75rem 1rem;min-width:0}
.tiles strong{display:block;font-size:1.25rem;line-height:1.4}
.plot{position:relative;height:10rem;margin:2rem 0 1.5rem 2.5rem;font-size:.75rem;color:var(--soft)}
.grid{position:absolute;left:0;right:0;border-top:1px solid var(--line)}.grid span{position:absolute;right:100%;margin-right:.4rem;transform:translateY(-50%)}
.limit{position:absolute;left:0;right:0;border-top:1.5px dashed var(--soft)}
.limit span{position:absolute;right:0;bottom:0;padding:0 .2rem;background:var(--card)}
.cols{position:absolute;inset:0;display:flex}.cols>span{flex:1;display:flex;align-items:flex-end;justify-content:center;padding:0 1px}
.cols.thin>span{padding:0 .5px 0 0}.cols span span{width:100%;max-width:24px;background:var(--mark);border-radius:3px 3px 0 0}.thin span span{border-radius:1px 1px 0 0}
.cols>span:hover{background:var(--line)}
.cols>span:hover::after{content:attr(data-value);position:absolute;top:-1.75rem;left:0;color:var(--text);white-space:nowrap}
.at{position:absolute;top:100%;margin-top:.25rem;white-space:nowrap}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%}
code{overflow-wrap:anywhere}th,td{text-align:left;padding:.25rem .5rem .25rem 0;border-bottom:1px solid var(--line);vertical-align:top}
.n{text-align:right;font-variant-numeric:tabular-nums}
summary{cursor:pointer;margin-top:.75rem}
dt{font-weight:600;overflow-wrap:anywhere}dd{margin:0;overflow-wrap:anywhere}
pre{overflow-x:auto;padding:.6rem;border:1px solid var(--line);background:var(--card)}
"""


def _amount(text):
    """An amount rounded to two decimals for display; the JSON report keeps all six."""
    return "under 0.01" if 0 < float(text) < 0.01 else f"{float(text):.2f}"


def _value(key, value):
    """One setting as escaped text, without the padding zeros of an amount."""
    if isinstance(value, list):
        value = ", ".join(value) or ("none" if key == "aws.watch_instance_types" else "the type of the launch template")
    return escape(short_money(str(value)))


def _minute(text):
    return escape(f"{text[:10]} {text[11:16]} UTC")


def _paragraphs(texts, kind=""):
    return "".join(f"<p{kind}>{escape(text)}</p>\n" for text in texts)


def _table(names, rows):
    head = "".join(f"<th>{name}</th>" for name in names)
    return f'<div class="scroll"><table><thead><tr>{head}</tr></thead><tbody>\n{"".join(rows)}</tbody></table></div>\n'


def _axis(top, whole):
    """At most five round steps from zero that reach ``top``; a count has only whole steps."""
    top = top or 1
    step = next(
        unit * 10**power for power in range(0 if whole else -2, 20) for unit in (1, 2, 5) if unit * 10**power * 5 >= top
    )
    return [step * index for index in range(math.ceil(top / step) + 1)]


def _chart(title, note, columns, labels, limit=None):
    """One column chart in plain markup. ``columns`` holds pairs of a number and its text."""
    values = [value for value, _ in columns]
    ticks = _axis(max(*values, limit or 0), isinstance(values[0], int))
    top = ticks[-1]
    grid = "".join(f'<div class="grid" style="bottom:{100 * tick / top:.4g}%"><span>{tick:,.6g}</span></div>' for tick in ticks)
    if limit is not None:
        grid += f'<div class="limit" style="bottom:{100 * limit / top:.4g}%"><span>limit now {limit}</span></div>'
    bars = "".join(
        f'<span data-value="{escape(text)}">' + (f'<span style="height:{100 * value / top:.4g}%"></span>' if value else "") + "</span>"
        for value, text in columns
    )
    marks = "".join(
        f'<div class="at" style="{"right:0" if index == len(columns) - 1 else f"left:{100 * index / len(columns):.4g}%"}">{escape(text)}</div>'
        for index, text in labels
    )
    highest = columns[values.index(max(values))][1]
    thin = " thin" if len(columns) > 31 else ""
    return (
        f'<div class="card"><h3>{escape(title)}</h3>\n<p class="soft">{escape(note)}</p>\n'
        f'<div class="plot" role="img" aria-label="{escape(f"{title}. Highest: {highest}.")}">{grid}'
        f'<div class="cols{thin}">{bars}</div>{marks}</div></div>\n'
    )


def _running_html(slots, limit):
    columns = [
        (slot["workers"], f"{slot['start'][5:10]} {slot['start'][11:16]} UTC: at most {slot['workers']} workers") for slot in slots
    ]
    # Six-hour marks, without one that would touch the last label.
    labels = [
        (index, slot["start"][11:16]) for index, slot in enumerate(slots[:-10]) if slot["start"][11:16] in ("00:00", "06:00", "12:00", "18:00")
    ]
    return _chart(
        "Workers in use, last 24 hours", "The most at the same time in each 15 minutes, by UTC time.",
        columns, [*labels, (len(slots) - 1, "now")], limit,
    )


def _cost_html(costs):
    if costs is None:
        return "<p>There is no ledger, so there is no cost to show.</p>\n"
    window = costs["window"]
    totals = (
        ("Today (UTC)", _amount(costs["today"])),
        ("Current budget window", f"{_amount(window['spend'])} of {_amount(window['allowance'])}"),
        ("The same, with running workers to their end",
         f"{_amount(window['committed'])} of {_amount(window['allowance'])}"),
        ("Last 7 days", _amount(costs["last_7_days"])),
        ("Last 30 days", _amount(costs["last_30_days"])),
    )
    tiles = "".join(f'<div class="card"><span class="soft">{escape(n)}</span><strong>{escape(v)}</strong></div>\n' for n, v in totals)
    notes = [costs["note"], f"The budget window has {window['seconds'] / 3600:g} hours and began at {window['start']}."]
    if costs["unsettled"]:
        notes.append(f"{costs['unsettled']} ended workers have no settled cost; their estimate comes from their run time.")
    days = costs["days"][::-1]
    labels = [(index, days[index]["day"][5:]) for index in range(len(days) - 8, -1, -7)] + [(len(days) - 1, "today")]
    rows = (
        f'<tr><td>{escape(day["day"])}</td><td class="n">{day["workers"]}</td>'
        f'<td class="n">{escape(_amount(day["cost"]))}</td></tr>\n'
        for day in costs["days"]
    )
    return (
        f'<div class="tiles">\n{tiles}</div>\n'
        + _paragraphs(notes, ' class="soft"')
        + '<h2>Each day</h2>\n<p class="soft">A worker counts on the UTC day on which it was requested.</p>\n<div class="charts">\n'
        + _chart("Workers per day", "Workers that started, last 30 days.",
                 [(day["workers"], f"{day['day']}: {day['workers']} workers") for day in days], labels)
        + _chart("Estimated cost per day", "ESTIMATE, last 30 days.",
                 [(float(day["cost"]), f"{day['day']}: {_amount(day['cost'])}") for day in days], labels)
        + "</div>\n<details><summary>The numbers of each day</summary>\n"
        + _table(("Day", "Workers", "ESTIMATE"), rows) + "</details>\n"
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
        + ("changed" if change["old"] is None else f"{_value(change['setting'], change['old'])} &rarr; {_value(change['setting'], change['new'])}")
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
        f'<div class="card"><dt>{escape(key)}</dt><dd><strong>{_value(key, value)}</strong></dd><dd class="soft">{escape(SETTINGS[key])}</dd></div>\n'
        for key, value in report["settings"].items()
    )
    running = "" if report["running"] is None else _running_html(report["running"], limit)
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
{running}<h2>Estimated cost</h2>
{_cost_html(report["costs"])}
<h2>Current settings</h2>
<dl class="charts">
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
