"""The ExactMerge policy of this repository, value by value.

Every value decides who can approve or what merges without a person, so a change here is deliberate.
"""

import tomllib
import unittest
from pathlib import Path

POLICY = Path(__file__).resolve().parents[1] / ".github" / "exactmerge.toml"
INTENDED = {
    "repository": {
        "name": "mikomiel/ci-burst",
        "base_branch": "main",
        "forge": "github",
    },
    "review": {
        "reviewer_id": 351676210,
        "reviewer_login": "ecomwizards-gandalf[bot]",
        "reviewer_type": "Bot",
        "require_app_approval": True,
        "required_checks": ["planning", "public-content", "dependency-review"],
        "gate_context": "review",
        "review_workflow": "exactmerge.yml",
        "merge_workflow": "exactmerge.yml",
        "carry_unchanged_diff": False,
        "require_reviewed_head": True,
        "allow_clean_refresh": True,
        "human_approval_below": "write",
    },
    "paths": {
        "ordinary": [
            "README.md",
            "CHANGELOG.md",
            "openspec/changes/*/proposal.md",
            "openspec/changes/*/design.md",
            "openspec/changes/*/tasks.md",
            "openspec/changes/*/.openspec.yaml",
            "openspec/changes/*/specs/*/spec.md",
            "tests/fixtures/*.json",
            "tests/fixtures/forgejo/*.json",
            "ci_burst/__main__.py",
            "ci_burst/aws.py",
            "ci_burst/cli.py",
            "ci_burst/config.py",
            "ci_burst/controller.py",
            "ci_burst/cost.py",
            "ci_burst/credit.py",
            "ci_burst/errors.py",
            "ci_burst/explain.py",
            "ci_burst/export.py",
            "ci_burst/forgejo.py",
            "ci_burst/launch_evidence.py",
            "ci_burst/ledger.py",
            "ci_burst/money.py",
            "ci_burst/pause.py",
            "ci_burst/registration_prune.py",
            "ci_burst/report.py",
            "ci_burst/settings.py",
            "docs/admission.md",
            "docs/configuration.md",
            "docs/container.md",
            "docs/contracts.md",
            "docs/costs.md",
            "docs/deployment.md",
            "docs/observation.md",
            "docs/operations.md",
            "docs/panel.md",
            "docs/pilot-checklist.md",
            "docs/region-move.md",
            "docs/router.md",
            "docs/runner-setup.md",
            "docs/scheduling.md",
            "docs/state.md",
            "docs/troubleshooting.md",
            "docs/warm-image.md",
            "tests/support.py",
            "tests/test_aws.py",
            "tests/test_cli.py",
            "tests/test_close_intent.py",
            "tests/test_controller.py",
            "tests/test_cost.py",
            "tests/test_explain.py",
            "tests/test_export.py",
            "tests/test_fault_matrix.py",
            "tests/test_forgejo.py",
            "tests/test_launch_evidence.py",
            "tests/test_ledger.py",
            "tests/test_ledger_properties.py",
            "tests/test_money.py",
            "tests/test_multiaz.py",
            "tests/test_offline_demo.py",
            "tests/test_pause.py",
            "tests/test_registration_prune.py",
            "tests/test_report.py",
            "tests/test_sample_alerts.py",
        ],
        "dependency_update_exemption": False,
    },
    "advance": {"enabled": True, "workflow": "exactmerge.yml", "include_sensitive": True},
}


class ExactMergePolicyTests(unittest.TestCase):
    def test_the_policy_is_exactly_the_intended_one(self) -> None:
        self.assertEqual(tomllib.loads(POLICY.read_text()), INTENDED)

    def test_sensitive_and_removed_paths_do_not_match_ordinary_patterns(self) -> None:
        import fnmatch

        def _matches(path: str, pattern: str) -> bool:
            if pattern.endswith("/**"):
                prefix = pattern[:-3]
                return path == prefix or path.startswith(prefix + "/")
            path_parts = path.split("/")
            pat_parts = pattern.split("/")
            return len(path_parts) == len(pat_parts) and all(
                fnmatch.fnmatchcase(part, pat) for part, pat in zip(path_parts, pat_parts)
            )

        ordinary = tomllib.loads(POLICY.read_text())["paths"]["ordinary"]
        blocked = (
            "docs/AGENTS.md",
            "docs/AGENTS.override.md",
            "docs/new-unlisted.md",
            "tests/fixtures/AGENTS.md",
            "tests/fixtures/forgejo/AGENTS.md",
            "tests/fixtures/test_evil.py",
            "tests/test_runner_bootstrap.py",
            "tests/test_copy_parameter.py",
            "tests/test_create_identity.py",
            "tests/test_cache_environment.py",
            "tests/test_container_lifecycle.py",
            "tests/test_image_refresh.py",
            "tests/test_pause_program.py",
            "tests/test_prerequisites.py",
            "tests/test_refresh_retention.py",
            "tests/test_router_artefact.py",
            "tests/test_router_change_type.py",
            "tests/test_warm_cache.py",
            "tests/test_worker_image.py",
            "tests/test_config.py",
            "tests/test_settings.py",
        )
        for path in blocked:
            with self.subTest(path=path):
                self.assertFalse(any(_matches(path, pat) for pat in ordinary), path)


if __name__ == "__main__":
    unittest.main()
