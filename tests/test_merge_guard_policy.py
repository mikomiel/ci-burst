"""The merge-guard policy of this repository, value by value.

Every value decides who can approve or what merges without a person, so a change here is deliberate.
"""

import tomllib
import unittest
from pathlib import Path

POLICY = Path(__file__).resolve().parents[1] / ".github" / "merge-guard.toml"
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
        "require_app_approval": False,
        "required_checks": ["planning", "public-content", "dependency-review"],
        "gate_context": "review",
        "review_workflow": "merge-guard-review.yml",
        "merge_workflow": "merge-guard-merge.yml",
        "carry_unchanged_diff": False,
        "require_reviewed_head": True,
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
            "ci_burst/*.py",
            "docs/*.md",
            "tests/test_*.py",
            "tests/support.py",
            "tests/fixtures/**",
        ],
        "dependency_update_exemption": False,
    },
}


class MergeGuardPolicyTests(unittest.TestCase):
    def test_the_policy_is_exactly_the_intended_one(self) -> None:
        self.assertEqual(tomllib.loads(POLICY.read_text()), INTENDED)


if __name__ == "__main__":
    unittest.main()
