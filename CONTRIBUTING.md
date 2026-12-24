# Contributing

ci-burst is implemented and released. The OpenSpec change that delivered it is
archived, and the next behavioural change needs its own proposal before
implementation. Keep changes small and testable without a private platform,
cloud account or production credentials.

## Reporting an issue

Open an issue before a behaviour change; a bug fix can go straight to a pull
request. Use the issue form and keep reports synthetic: no cloud account
identifiers, queue or host names, or credentials.

## Pull requests

Use an isolated branch/worktree with one writer. After bootstrap, do not push
directly to main or rewrite published history. Required CI and independent
review must apply to the exact current head. An authoring agent does not
merge its own PR, enable a standing automerge order or bypass protection.
If approved merge automation is unavailable, stop at the maintainer gate.

Changes to automation/review policy, permissions, agent instructions,
`.github/`, `scripts/`, `tests/`, dependencies or packaging need a human
maintainer decision. Keep that boundary intact; a green check alone is not
permission to change it. No release, tag, package, image or cloud deployment
is authorized by a source PR.

## One owner for each fact

Write a fact in one place. Every other place links to it and does not repeat it.

| Fact | Owner |
|---|---|
| Requirement | the capability specification in `openspec/specs/` |
| Setting, its range and its default | `docs/configuration.md`, or the topic page that it links for that setting |
| Behaviour and procedure | the topic page in `docs/` |
| Commands, exit codes and the map of the pages | `docs/operations.md` |
| Reason code of the controller or an adapter | the table in `ci_burst/explain.py`. The codes of `close-intent` are in `docs/troubleshooting.md` |
| Reason code of `export`, `settings`, `report` or `prune-registrations` | the topic page of that command |

- A pull request that changes a fact edits its owner and removes each copy that it finds.
- When the code and a page disagree, the pull request corrects the wrong one. It does not add a third text.
- A documentation-only pull request gets at most two rounds of fixes. After that, split it or close it.

## Review and merge

After maintainer-controlled activation, main requires the exact-head
`planning`, `public-content`, `review` and `dependency-review` checks.
`dependency-review` fails a pull request that introduces a known-vulnerable
dependency. The `review` status comes
from the trusted default-branch publisher and is distinct from its publisher
job completing successfully. Native approval requirements remain additional
constraints: a posted App approval is not proof that GitHub counted it.
A human maintainer can click Merge only when all effective rules pass;
repository automation can merge eligible ordinary PRs under the same rules.

Automation's merge scope is exactly the ordinary-path allowlist: `README.md`,
`CHANGELOG.md` and the named OpenSpec documents. Changes under `ci_burst/`,
`docs/`, `tests/`, `.github/` and dependency files such as `pyproject.toml`,
`package.json`, `package-lock.json`, `release-please-config.json` and
`.release-please-manifest.json` are merged by a person. That is the
intended scope, not a gap.

`scripts/pr_policy.py` is the shared rule owner. It accepts the pinned Gandalf
bot identity or a different human reviewer whose write/maintain/admin access
was verified through GitHub. The verified-maintainer fallback serves the
manual merge path; unattended merges still require Gandalf itself at the
current head. Outstanding change requests from eligible reviewers block both
paths. Dismissal or unreadable evidence is a refusal. Comments do not erase
decisive reviews. There is no dependency-bot review exemption.

The one review exemption is the generated release-please pull request: the
publisher records the `review` status as success only for the fixed
`release-please--branches--main--components--ci-burst` branch, opened by the
token owner, changing only `CHANGELOG.md`, `pyproject.toml`,
`ci_burst/__init__.py`, `uv.lock` and `.release-please-manifest.json`, each as an
in-place modification (an addition, deletion or rename keeps the normal review). Any
other branch, author or path keeps the normal review requirement, and an
explicit `CHANGES_REQUESTED` from an eligible reviewer still fails the release
PR: the exemption removes the approval requirement, not a veto. Release-please
derives that branch from the package name and the base branch, so changing
either requires updating `scripts/pr_policy.py`; until then the exemption fails
closed. The release artifact is generated from already-merged commits, still
needs the same exact-head CI, and its sensitive paths keep it out of unattended
merging: a maintainer merges it.

The publisher and merger run only trusted default-branch scripts. Neither
executes PR-head code or consumes PR-produced artifacts with a write token.
The merger checks complete API results, both CI checks from GitHub Actions,
the official `review` status, the immutable base/head file comparison and
fresh refs/reviews/checks before a head-pinned squash merge. It admits at most
one merge per run and verifies the remote result. A timeout is not permission
to repeat a merge blindly.

The ordinary-path allowlist in `scripts/pr_policy.py` is enforced, not
advisory. Unknown paths need a human decision; they are not implicitly safe.
The allowlist admits only root README/changelog and the named OpenSpec proposal,
design, tasks, metadata and capability-spec files. Arbitrary Markdown is not
implicitly ordinary: new documentation areas and agent-instruction variants
still require a human. Workflows, scripts wherever introduced, tests and
dependency/packaging definitions are not admitted. New ordinary areas require a
reviewed policy change and tests. Both rename endpoints count; an incomplete
file list cannot clear the guard.

### The merge automation switch

The repository variable `MERGE_GUARD_ACTIVE` selects the merge automation.
Exactly one of the two runs:

| Value | Workflows | Policy |
|---|---|---|
| unset, or not `true` | `review-gate`, `automerge` | `scripts/pr_policy.py` |
| `true` | `merge-guard review`, `merge-guard merge` | `.github/merge-guard.toml` |

Only the maintainer changes the variable. Both policies have the same ordinary
paths. With `true`, two rules differ from the text above:

- Every approval, also one from a maintainer, must end with the line
  `Reviewed-Head: <full head SHA>` and must not be edited later. A new head needs
  a new approval, and so does a change of the base branch.
- The release pull request has no exemption. It needs an approval too.

When the policy changes, change both files until the previous automation is
removed.

### Status freshness and failure behavior

A commit status is a stored assertion, not an atomic live review query.
CI completion, a review event and a five-minute sweep refresh the
`review` status. A human click relies on the last published evaluation; a
withdrawal may take until the next successful sweep to appear. Automation
independently reads the reviews again immediately before its merge request.
An unchanged draft keeps its own pending verdict without invalidating an
unrelated ready PR. An unreadable snapshot revokes known heads and fails the
job. Negative status updates are attempted before new successes, and one
per-head publication failure does not suppress other known revocations. Any
failed revocation fails the run without publishing new successes. If PR
enumeration itself fails, no head can be revoked; the job fails loudly rather
than claiming a fresh evaluation.

### Maintainer-controlled activation and rollback

Source tests do not establish an active merge gate. Use this order:

1. Keep existing protection while the policy PR receives green exact-head CI
   and independent review. Land it through an authorised maintainer/bootstrap
   path; an authoring agent does not self-merge or invent a green status.
2. Verify the default-branch publisher runs successfully and posts `review`
   on the exact current PR head. Verify a changed or unapproved head is refused.
3. Require `planning`, `public-content`, `dependency-review` and the semantic
   `review` status from GitHub Actions (App 15368). Preserve the configured native approval count,
   stale-review dismissal, strict freshness, administrator enforcement,
   conversation resolution and force-push/deletion bans. If the App approval
   does not satisfy the native count, stop for a separate owner policy decision;
   do not lower the count or broaden App permissions to work around it.
4. Read the effective rules back. Check a valid owner-click path and one
   ordinary reviewed automation candidate; sensitive policy PRs remain human.
   The repository's `allow_auto_merge` capability can be enabled without
   arming a merge. An authoring agent must not place a standing `--auto` order;
   this workflow owns its bounded, freshly checked merge request.

If activation fails, retain or restore the native maintainer-review requirement
and disable the automerge workflow. Preserve CI, state truth and published
history. Revert defective source through a reviewed PR. Never lower protection
merely to get the policy PR merged.

Local observation is safe and does not publish statuses or merge:

```sh
python3 scripts/github_pr_automation.py review
python3 scripts/github_pr_automation.py merge
```

`--apply` is refused outside the expected default-branch GitHub workflow
context. Do not use it from an authoring session. No policy operation creates
a release, deployment or cloud resource.

## Response expectations

This is a spare-time project with one maintainer. Expect an acknowledgement
within a few days, not an immediate review. A new commit restarts CI and the
review cycle; an approval from before the latest commit does not count.

## Releases

Releases use [release-please](https://github.com/googleapis/release-please) so
the version, the changelog and the tag cannot disagree. A merged
release-relevant conventional commit on `main` makes release-please open or
update one release pull request: it bumps `pyproject.toml`, `uv.lock` and
`ci_burst/__init__.py`, writes `CHANGELOG.md` and records the version in
`.release-please-manifest.json`. That update is observed after both a
maintainer merge and a merge by the repository's own automation. Merging the
release pull request authorizes publication. Release Please creates a lightweight
`vMAJOR.MINOR.PATCH` tag on the release commit and a draft GitHub Release.

The tag starts [`release.yml`](.github/workflows/release.yml), which uses the
shared release actions of [merge-guard](https://github.com/mikomiel/merge-guard).
It refuses a tag whose commit is not on `main` or whose version differs from the
manifest or `pyproject.toml`. It publishes `ghcr.io/mikomiel/ci-burst:MAJOR.MINOR.PATCH`
for amd64 and arm64 with an SBOM and a build attestation, and the immutable GitHub
Release last. To continue a failed release, run its failed jobs again, or start a
new run on the same tag:

```sh
gh workflow run release.yml --ref vMAJOR.MINOR.PATCH
```

GitHub creates the package as private, so the first release stops at the anonymous
pull. Make the package `ci-burst` public, then run the failed jobs again.

Before 1.0, a `feat` commit is a minor release, a `fix` or `perf` commit is a
patch, and a breaking change is a minor release. A released section lists
`feat`, `fix` and `perf` entries; `docs`, `ci`, `chore`, `test` and `refactor`
commits are hidden and do not open a release pull request by themselves, unless
the commit is breaking. release-please opens a release pull request only when
its changelog entry is non-empty, so those hidden sections are what keep a
documentation-only or CI-only merge from releasing. The release pull request
needs CI but not the independent review status: the publisher recognises its
generated shape (above) and records the status itself. It always changes a
sensitive path, so the merge policy never auto-merges it: a maintainer merges
it.

A version names a release, not a working copy. Between releases `pyproject.toml`
and `ci_burst/__init__.py` carry the last released version, and that is the
documented development-snapshot policy: an unreleased build is identified by its
commit SHA, never by a version suffix such as `-dev` or a post-release increment.
A source fix does not bump the version by hand; the next release pull request
owns that value, and `tests/test_release_state.py` fails when the manifest,
`pyproject.toml`, `uv.lock`, `ci_burst/__init__.py` and the newest released
`CHANGELOG.md` section disagree.

`release-please-config.json` and `.release-please-manifest.json` are part of
the release boundary. The workflow authenticates as the fine-grained personal
access token stored in the `RELEASE_PLEASE_TOKEN` secret; the default
`GITHUB_TOKEN` cannot be used because a pull request it creates does not
trigger the pull-request workflows, so the required checks would never run.

`CHANGELOG.md` records released source history, never deployment or runtime
evidence. A release publishes the image and nothing else: deployment and cloud
decisions remain separate operator decisions and are not authorized by it.

## Checks

Use Node.js 22.20+, Python 3.12+, uv and the committed lockfiles:

```sh
npm ci --ignore-scripts
npm run check:lint
npm run check:policy
npm run check:spec
```

Policy tests use synthetic API snapshots and transport substitutes, not a
GitHub write token. The pinned YAML parser is a development-only dependency
for semantic workflow tests; it was already present in the planning tool's
locked dependency graph.

The CI workflow pins the Gitleaks version and binary checksum. Before any
public push, run that version against the full intended commit range and an
export of its intended files with `.gitleaks.toml`, `--redact` and
`--no-banner`. Also scan the complete intended blob stream through
`gitleaks stdin`, so filename allowlists do not exempt generated lockfiles.
The CI workflow includes that step. Scan commit messages as content as well.
Inspect generated files, fixtures and example values, not just the working-tree
diff. CI after push cannot prevent disclosure. Never upload a scan report
containing a secret; use redacted diagnostics.

Tests and examples must use synthetic data and reserved example domains.
Do not publish real private deployment names, addresses, URLs or credentials.
An ignore file is not a secret scanner.

`deploy/runner/bootstrap.sh` is the one deliberate exception: it is the source
of the user data published to this deployment's launch template, so its SSM
parameter name and label set are literals rather than example values. The
Forgejo URL is not in the file: `${FORGEJO_BASE_URL:?}` stands for it, and the
publish command fills it in. The file carries no credential, no private address
and no account id; every other file keeps the reserved example domains.

## Evidence and live tests

Distinguish planned behavior, source present, reviewed, merged, deployed and
runtime verified. Report checks as PASS, FAIL, NOT RUN or UNAVAILABLE.
Structural OpenSpec validation does not validate a real queue or cloud API.

Live/billable tests require a separate explicit scope, least-privilege machine
identity, Region, cost/lifetime/concurrency bounds and cleanup/rollback plan.
Default PR checks must not need those permissions. No human login cache or
provisioning credential belongs on a worker.
