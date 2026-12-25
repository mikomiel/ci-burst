"""Show one ci-burst decision and the operator page with invented data.

The controller and the page are the real code. Forgejo, AWS and the clock are the
fakes of the tests, so this needs no account, credential, network or boto3. It
proves nothing about a real deployment.

An optional argument names an existing directory for the page.
"""

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import support  # noqa: E402
from ci_burst import report  # noqa: E402
from ci_burst.config import load  # noqa: E402
from ci_burst.controller import Controller  # noqa: E402
from ci_burst.explain import explain, render  # noqa: E402


def main(argv):
    page = Path(argv[0] if argv else tempfile.mkdtemp(prefix="ci-burst-demo-")) / "report.html"
    clock = support.Clock()
    observer = support.FakeObserver(support.observation_demand(3))
    aws = support.FakeAws(spot_quote=support.quote(clock=clock), clock=clock)
    print("Offline demo: invented data, no Forgejo, no AWS.")
    with tempfile.TemporaryDirectory() as state:
        # The test configuration says "live-verified", so that apply runs against the fakes.
        config = load(support.write_config(state, config={"controller": {"max_instances": 2}}))

        def controller():
            return Controller(config, observer=observer, aws=aws, clock=clock)

        print("\n# plan: 3 jobs wait, the limit is 2 workers")
        print(render(explain(controller().plan())))
        print("\n# apply, with the fake AWS")
        print(f"decision: {controller().apply()['decision']}")
        clock.advance(60)
        print("\n# plan, one minute later")
        print(render(explain(controller().plan())))
        report.write_output(config, page, report.render_html(report.build(config, now=clock())))
    print(f"\npage: {page}")


if __name__ == "__main__":
    main(sys.argv[1:])
