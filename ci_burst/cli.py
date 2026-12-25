"""Command line interface.

Observation is the default: ``plan``, ``explain``, ``status``, ``export`` and
``report`` perform no mutation, and ``settings`` only previews a change. Only ``apply`` may launch, only ``reap --apply`` may terminate, only
``prune-registrations --apply`` may delete a runner registration, and
``close-intent --apply`` changes the ledger only.
Output is one JSON document with stable reason codes and no credentials, tokens,
user data or raw provider payloads; ``explain`` prints text unless ``--json`` and
``report --format html`` prints a page. ``settings --render`` prints the new
configuration file, and its preview on standard error; a refusal prints no file and
goes to standard output.
"""

import argparse
import json
import sys

from . import __version__, registration_prune, report, settings
from .config import load
from .controller import Controller
from .errors import Refusal
from .explain import explain, render
from .export import Exporter, default_record_path, refuse_outputs

FAILED_DECISIONS = ("launch_failed", "cleanup_failed", "cleanup_degraded", "uncertain", "prune_failed")


def build_parser():
    parser = argparse.ArgumentParser(
        prog="ci-burst",
        description="Bounded AWS Spot runner capacity for one Forgejo repository queue.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, summary in (
        ("plan", "report what apply would decide; never mutates"),
        ("apply", "reconcile, then launch or expire workers"),
        ("status", "report known state and evidence gaps; never mutates"),
        ("explain", "say in plain words what plan decides, why and what to do next"),
    ):
        command = commands.add_parser(name, help=summary)
        command.add_argument("--config", required=True, help="path to the deployment TOML file")
    commands.choices["explain"].add_argument(
        "--json", action="store_true", help="print the explanation as one JSON document"
    )
    # These three take a flag that mutates: `--app` must be a usage error, never read as `--apply`.
    reap = commands.add_parser("reap", help="independent expiry cleanup; never launches", allow_abbrev=False)
    reap.add_argument("--config", required=True, help="path to the deployment TOML file")
    reap.add_argument("--apply", action="store_true", help="request termination of expired owned instances")
    prune = commands.add_parser(
        "prune-registrations", help="delete the offline registrations of ended workers", allow_abbrev=False
    )
    prune.add_argument("--config", required=True, help="path to the deployment TOML file")
    prune.add_argument("--apply", action="store_true", help="delete them; without it, a dry run")
    close = commands.add_parser(
        "close-intent", help="close an unresolved launch that left no instance", allow_abbrev=False
    )
    close.add_argument("--config", required=True, help="path to the deployment TOML file")
    close.add_argument("--operation", required=True, help="operation identifier that status reports")
    close.add_argument("--apply", action="store_true", help="close it in the ledger; without it, a dry run")
    export = commands.add_parser(
        "export",
        help="write bounded worker console evidence and a metrics textfile; never mutates",
    )
    export.add_argument("--config", required=True, help="path to the deployment TOML file")
    export.add_argument("--metrics-file", required=True, help="path of the Prometheus textfile to replace atomically")
    export.add_argument(
        "--events-file",
        default=None,
        help="append-only JSON-lines event file (default: <ledger directory>/export/worker-events.ndjson)",
    )
    export.add_argument(
        "--state-file",
        default=None,
        help="dedupe record (default: <ledger directory>/export/observed.json)",
    )
    page = commands.add_parser(
        "report", help="show settings, their history and estimated cost from local files; never mutates"
    )
    page.add_argument("--config", required=True, help="path to the deployment TOML file")
    page.add_argument("--format", choices=("json", "html"), default="json", help="default: json")
    page.add_argument("--output", default=None, help="file to replace atomically (default: standard output)")
    change = commands.add_parser(
        "settings", help="preview a change of an operator setting; never writes the file", allow_abbrev=False
    )
    change.add_argument("--config", required=True, help="path to the deployment TOML file")
    change.add_argument("changes", nargs="+", metavar="SETTING=VALUE", help="for example controller.max_instances=4")
    change.add_argument("--expect", action="append", default=[], metavar="SETTING=VALUE", help="refuse when the file has another value")
    change.add_argument("--allow-raise", action="store_true", help="accept a higher allowance or hourly ceiling")
    change.add_argument("--render", action="store_true", help="print the new file, and the preview on standard error")
    return parser


def main(argv=None):
    arguments = build_parser().parse_args(argv)
    try:
        if arguments.command == "explain":
            return _explain(arguments)
        config = load(arguments.config)
        if arguments.command == "report":
            return _report(config, arguments)
        if arguments.command == "settings":
            return _settings(config, arguments)
        if arguments.command == "export":
            result = _export(config, arguments)
        elif arguments.command == "prune-registrations":
            result = registration_prune.prune(config, apply=arguments.apply)
        else:
            controller = Controller(config)
            if arguments.command == "plan":
                result = controller.plan()
            elif arguments.command == "apply":
                result = controller.apply()
            elif arguments.command == "status":
                result = controller.status()
            elif arguments.command == "close-intent":
                result = controller.close_intent(arguments.operation, apply=arguments.apply)
            else:
                result = controller.reap(apply=arguments.apply)
    except Refusal as refusal:
        print(json.dumps({"error": refusal.as_dict()}, indent=2, sort_keys=True))
        return 2
    except Exception as error:  # noqa: BLE001 - the boundary reports a type name only
        print(json.dumps({"error": {"reason": "UNEXPECTED", "detail": type(error).__name__}}, indent=2))
        return 1
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    if result.get("decision") == "refused":
        return 2
    if result.get("decision") in FAILED_DECISIONS:
        return 1
    return 0


def _explain(arguments):
    """Read ``plan`` in plain words; a refusal that ``plan`` raises is explained too."""
    try:
        result = Controller(load(arguments.config)).plan()
    except Refusal as refusal:
        result = {"decision": "refused", "refusal": refusal.as_dict()}
    report = explain(result)
    print(json.dumps(report, indent=2, sort_keys=True) if arguments.json else render(report))
    return 2 if result["decision"] == "refused" else 0


def _report(config, arguments):
    """Print the report, or replace ``--output`` with it once it is complete."""
    if arguments.output is not None:
        report.check_output(config, arguments.output)
    document = report.build(config)
    if arguments.format == "html":
        text = report.render_html(document)
    else:
        text = json.dumps(document, indent=2, sort_keys=True) + "\n"
    if arguments.output is None:
        print(text, end="")
    else:
        report.write_output(config, arguments.output, text)
        print(json.dumps({"decision": "reported", "output": arguments.output}))
    return 0


def _settings(config, arguments):
    """Print the preview; with ``--render``, print the new file for the host script instead."""
    preview, text = settings.propose(config, arguments.changes, arguments.expect, arguments.allow_raise)
    render = arguments.render and text is not None
    print(json.dumps(preview, indent=2, sort_keys=True), file=sys.stderr if render else sys.stdout)
    if render:
        print(text, end="")
    return 2 if text is None else 0


def _export(config, arguments):
    """One observation run, with paths derived from the deployment state."""
    record = default_record_path(config.state.database)
    events_file = arguments.events_file or str(record.parent / "worker-events.ndjson")
    state_file = arguments.state_file or str(record)
    # Here, before the run reads anything or creates a directory for its locks.
    refuse_outputs(config, {"--metrics-file": arguments.metrics_file, "--events-file": events_file, "--state-file": state_file})
    return Exporter(config).run(
        events_file=events_file,
        metrics_file=arguments.metrics_file,
        state_file=state_file,
    )


if __name__ == "__main__":
    sys.exit(main())
