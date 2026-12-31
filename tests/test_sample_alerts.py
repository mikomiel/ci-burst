"""The sample alerts in ``docs/observation.md`` use only names that ``export`` publishes."""

import re
import unittest
from pathlib import Path

from ci_burst.export import APPLY_DECISIONS, LEDGER_STATES, RunSummary, render_metrics
from ci_burst.pause import Pause

PAGE = Path(__file__).resolve().parents[1] / "docs" / "observation.md"

#: Series of the Prometheus node exporter, which ci-burst does not publish.
OTHER_EXPORTER = "node_"


def published():
    """Return the label sets of each series, with every optional series present."""
    series = {}
    for decision in APPLY_DECISIONS:
        summary = RunSummary(
            deployment="example",
            states={"running": 1},
            spend_micros=1,
            committed_micros=1,
            allowance_micros=1,
            remaining_micros=1,
            ledger_operations=dict.fromkeys(LEDGER_STATES, 1),
            fleet={"observed_at": 1, "running_attempts": 0, "active_registrations": 0},
            apply_pass={"finished_at": 1, "decision": decision, "reason": "none", "unmet_demand": 1},
            router_running=True,
            spot_prices=[
                {"instance_type": "m7g.xlarge", "availability_zone": "eu-central-1a", "use": "watched", "price_micros": 1}
            ],
            cheaper_types=[],
            pause=Pause("paused", 1, "example"),
        )
        for name, labels in re.findall(r"^(\w+)\{(.*)\} ", render_metrics(summary, 1, 1), re.MULTILINE):
            series.setdefault(name, []).append(dict(re.findall(r'(\w+)="([^"]*)"', labels)))
    return series


class SampleAlertTests(unittest.TestCase):
    def test_every_ci_burst_name_in_the_section_is_published(self):
        section = PAGE.read_text().split("\n## Sample alerts\n", 1)[1].split("\n## ", 1)[0]
        series = published()
        names = set(re.findall(r"\b(?:ci_burst|node)_[a-z0-9_]+", section))
        own = {name for name in names if not name.startswith(OTHER_EXPORTER)}
        self.assertTrue(own)
        self.assertEqual(own - series.keys(), set())
        for name, selector in re.findall(r"\b(ci_burst_\w+)\{([^}]*)\}", section):
            for matcher in selector.split(","):
                match = re.fullmatch(r'\s*(\w+)(?:="([^"]*)")?\s*', matcher)
                self.assertIsNotNone(match, matcher)
                label, value = match.groups()
                self.assertTrue(
                    any(label in labels and value in (None, labels[label]) for labels in series[name]),
                    f"{name}: {matcher}",
                )
        every_label = {label for samples in series.values() for labels in samples for label in labels}
        for group in re.findall(r"\b(?:ignoring|on)\(([^)]*)\)", section):
            self.assertLessEqual({label.strip() for label in group.split(",")}, every_label)

    def test_a_readable_pause_silences_both_parts_of_the_waiting_jobs_alert(self):
        row = re.search(r"^\| Jobs wait and no worker comes \| `([^`]*)` \|", PAGE.read_text(), re.MULTILINE)
        exclusion = " unless on(deployment) ci_burst_pause_until_timestamp_seconds"
        self.assertTrue(row.group(1).endswith(exclusion), row.group(1))
        condition = row.group(1).removesuffix(exclusion)
        # ``unless`` binds tighter than ``or``: only one pair of parentheses around everything makes it cover both.
        depth, closed_at = 0, []
        for index, character in enumerate(condition):
            depth += {"(": 1, ")": -1}.get(character, 0)
            if depth == 0:
                closed_at.append(index)
        self.assertEqual(closed_at, [len(condition) - 1])
        self.assertIn("ci_burst_apply_unmet_demand > 0 or (ci_burst_apply_last_decision unless", condition)


if __name__ == "__main__":
    unittest.main()
