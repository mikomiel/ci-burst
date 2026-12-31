"""Preview a change of one of the four settings that an operator changes often.

It writes nothing: the deployment TOML stays the only owner of a setting, and
``deploy/ci-burst-settings.sh`` installs the text that ``propose`` returns. Only
the value itself is replaced, so comments and every other byte stay. ``load``
owns every limit: the new text must pass it before a caller gets the text.
"""

import re
import tempfile
import tomllib
from pathlib import Path

from .config import load
from .errors import ConfigRefusal
from .export import _config_snapshot
from .money import format_money, parse_money, short_money

COUNTS = ("controller.max_instances", "controller.min_queue_wait_seconds")
AMOUNTS = ("budget.allowance", "aws.max_spot_price")
#: Two facts of ``ci-burst-apply``: 60 seconds after a pass ends, and at most 300 seconds for one pass.
TAKES_EFFECT = (
    "The next apply pass uses the new value: normally after about a minute, and up to about six minutes while a "
    "pass runs. To stop new workers now, use docs/container.md, \"Rollback\", step 1."
)


def _refuse(message):
    raise ConfigRefusal("SETTING_REFUSED", message)


def canonical(key, text):
    """Return a value as this product writes it, so that no other text reaches the file or a command."""
    if key in AMOUNTS:
        try:
            return short_money(format_money(parse_money(text, key)))
        except ValueError as error:
            _refuse(str(error))
    if key not in COUNTS:
        _refuse(f"the settings are {', '.join(COUNTS + AMOUNTS)}")
    if not re.fullmatch("[0-9]{1,19}", text):
        _refuse(f"{key} must be a whole number")
    return str(int(text))


def command(values, expected):
    """The host command that previews ``values`` and refuses when ``expected`` is no longer true."""
    words = [f"{key}={canonical(key, str(value))}" for key, value in values.items()]
    words += [f"--expect {key}={canonical(key, str(value))}" for key, value in expected.items()]
    return " ".join(["ci-burst-settings", *words])


def _parse(arguments):
    values = {}
    for argument in arguments:
        key, _, text = argument.partition("=")
        if key in values:
            _refuse(f"{key} is given twice")
        values[key] = canonical(key, text)
    return values


def _replace(text, key, value):
    """Replace the value on its own plain line. Only the right line gives the expected document."""
    table, name = key.split(".")
    document = tomllib.loads(text)
    document.setdefault(table, {})[name] = value if key in AMOUNTS else int(value)
    literal = f'"{value}"' if key in AMOUNTS else value
    line = rf'^[ \t]*{name}[ \t]*=[ \t]*("[^"\\\n]*"|[0-9]+)(?=[ \t\r]*(?:#.*)?$)'
    for match in re.finditer(line, text, re.MULTILINE):
        candidate = text[: match.start(1)] + literal + text[match.end(1) :]
        if tomllib.loads(candidate) == document:
            return candidate
    _refuse(f"{key} is missing or is not on one plain line of its own in the file: edit it by hand")


def propose(config, changes, expected=(), allow_raise=False):
    """Return the preview and the new text of the file, or the preview and ``None`` for a raise that is not allowed."""
    snapshot = _config_snapshot(config)
    current = {key: canonical(key, str(snapshot[key])) for key in COUNTS + AMOUNTS}
    for key, value in _parse(expected).items():
        if current[key] != value:
            _refuse(f"{key} is {current[key]} and not {value}")
    new = {key: value for key, value in _parse(changes).items() if value != current[key]}
    if not new:
        _refuse("the file already has these values")
    old = {key: current[key] for key in new}
    text = config.path.read_bytes().decode("utf-8")
    for key, value in new.items():
        text = _replace(text, key, value)
    with tempfile.TemporaryDirectory() as directory:
        candidate = Path(directory, "candidate.toml")
        candidate.write_bytes(text.encode("utf-8"))
        after = load(candidate)
    ceilings = config.hourly_ceiling, after.hourly_ceiling
    preview = {
        "decision": "preview",
        "changes": [{"setting": key, "old": old[key], "new": new[key]} for key in new],
        "hourly_ceiling": dict(zip(("old", "new"), map(format_money, ceilings))),
        "takes_effect": TAKES_EFFECT,
        "undo": command(old, new),
    }
    if (ceilings[1] > ceilings[0] or after.budget.allowance > config.budget.allowance) and not allow_raise:
        detail = "this raises the allowance or the hourly ceiling: add --allow-raise if that is intended"
        return preview | {"decision": "refused", "refusal": {"reason": "RAISE_REFUSED", "detail": detail}}, None
    return preview, text
