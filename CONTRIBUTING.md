# Contributing

Keep changes small and testable without a private platform, cloud account or
production credentials.

## Your first pull request

1. Fork the repository and make a branch from `main`.
2. Make one small change. A bug fix or a docs fix needs no issue. For a
   behaviour change, open an issue first.
3. Run the [checks](#checks).
4. Open a pull request against `main`. Start the title with `fix:`, `feat:`,
   `perf:`, `docs:`, `test:`, `ci:`, `chore:` or `refactor:`.
5. Wait. For a first contribution, CI starts only after the maintainer approves
   the run. The review bot (`ecomwizards-gandalf[bot]`, a GitHub App) does not
   start by itself: a maintainer starts it, also for a fork.

A merge needs green checks, an approval of the current head, a branch that is up
to date with `main` and no open review thread
([Review and merge](#review-and-merge)). A new commit needs a new approval.

A behaviour change also needs an OpenSpec change before the implementation:
`proposal.md`, `design.md`, `tasks.md` and `specs/<capability>/spec.md` in
`openspec/changes/<id>/`. [`openspec/changes/`](openspec/changes/) has examples.

Parts of this project are written with AI agents. A pull request written with an
AI tool is welcome when its author understands and has tested it.

## Reporting an issue

Use the issue form and keep reports synthetic: no cloud account identifiers,
queue or host names, or credentials.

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

[ExactMerge](https://github.com/mikomiel/exactmerge) is live, and
[`.github/exactmerge.toml`](.github/exactmerge.toml) owns the merge policy.
`main` requires the exact-head `planning`, `public-content`, `dependency-review`
and `review` checks. `dependency-review` fails a pull request that introduces a
known-vulnerable dependency. The `review` status comes from the trusted
default-branch publisher and is distinct from its publisher job completing
successfully. Native approval requirements remain additional constraints: a
posted App approval is not proof that GitHub counted it.

- Every merge needs an approval from the review bot's App, also when a
  maintainer clicks Merge. An approval from a maintainer does not replace it.
- A pull request from an author without write access also needs an approval of
  the same head from a maintainer, after the approval of the App.
- The last line of each approval must be `Reviewed-Head: <full head SHA>`, and
  the approval must not be edited later. A new head needs a new approval, and so
  does a change of the base branch.
- A change request from an eligible reviewer blocks the merge. A dismissed
  approval or unreadable evidence is a refusal. There is no dependency-bot or
  release-PR review exemption: the release pull request needs CI and an
  exact-head approval like every other PR, and a maintainer merges it.
- A maintainer can click Merge only when all effective rules pass.

Automation's merge scope is exactly the ordinary-path allowlist: `README.md`,
`CHANGELOG.md`, the 17 explicit `docs/*.md` files, the named OpenSpec proposal,
design, tasks, metadata and capability-spec files, the explicit non-version
`ci_burst/` modules, the explicit pure unit test files, `tests/support.py`,
`tests/fixtures/*.json`, and `tests/fixtures/forgejo/*.json`. A person merges
everything else, including `ci_burst/__init__.py`, `tests/conftest.py`,
guard/policy/CI/IAM/deploy/bootstrap/credential/release tests, `.github/`,
workflows, scripts, `deploy/`, agent instructions and dependency or packaging
files. That is the intended scope, not a gap. Unknown paths are not implicitly
safe. A rename counts with both its names, and an incomplete file list is a
refusal. A person also merges every pull request from a fork, whatever it
changes. New ordinary areas require a reviewed policy change and tests.

The publisher and merger run only trusted default-branch definitions. Neither
executes PR-head code or consumes PR-produced artifacts with a write token. The
merger admits at most one head-pinned squash merge per run. A timeout is not
permission to repeat a merge blindly. A commit status is a stored assertion: a
human click relies on the last published evaluation, and a withdrawn approval
may take until the next successful sweep to appear.

### The merge automation kill-switch

The repository variable `EXACTMERGE_ACTIVE` stays `true` while the `gate`,
`merge` and `advance` jobs in `.github/workflows/exactmerge.yml` are active.
Setting it to any other value pauses all three as an emergency kill-switch. Only
the maintainer changes the variable. `.github/exactmerge.toml` is the sole owner
of the merge policy.

After each merge job, `advance` updates one approved pull request of
this repository that is behind `main`, so that its checks run again. It never
merges.

### Maintainer-controlled activation and rollback

Source tests do not establish an active merge gate. Protection of `main` requires
the four checks from GitHub Actions (App 15368), the configured native approval
count, stale-review dismissal, strict freshness, administrator enforcement,
conversation resolution and force-push/deletion bans. If the App approval does
not satisfy the native count, stop for a separate owner policy decision; do not
lower the count or broaden App permissions to work around it. The repository's
`allow_auto_merge` capability can be enabled without arming a merge. An authoring
agent must not place a standing `--auto` order.

If activation fails, retain or restore the native maintainer-review requirement
and disable the merge workflow. Preserve CI, state truth and published history.
Revert defective source through a reviewed PR. Never lower protection merely to
get a policy PR merged. No policy operation creates a release, deployment or
cloud resource.

## Response expectations

This is a spare-time project with one maintainer. Expect an acknowledgement
within a few days, not an immediate review. If a pull request receives review
feedback or a follow-up question and there is no reply within 48 hours, the
maintainer may take over the task to finish it in a fresh pull request
(crediting you) and close the stalled pull request.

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
shared release actions of [ExactMerge](https://github.com/mikomiel/exactmerge).
It refuses a tag whose commit is not on `main` or whose version differs from the
manifest or `pyproject.toml`. It publishes `ghcr.io/mikomiel/ci-burst:MAJOR.MINOR.PATCH`
for amd64 and arm64 with an SBOM and a build attestation, then the wheel and the sdist
on [PyPI](https://pypi.org/project/ci-burst/), and last the immutable GitHub Release
with the same files. To continue a failed release, run its failed jobs again, or
start a new run on the same tag:

```sh
gh workflow run release.yml --ref vMAJOR.MINOR.PATCH
```

GitHub creates the package as private, so the first release stops at the anonymous
pull. Make the package `ci-burst` public, then run the failed jobs again.

The `pypi` job uses no stored token. PyPI trusts the file name `release.yml` and the
environment `pypi` of this repository. That environment must exist before the first
release and must allow only tags that match `v*`: GitHub creates a missing environment
without that limit. PyPI never accepts the same file name twice, so correct a bad version
with the next release and mark the bad one as yanked.

Before 1.0, a `feat` commit is a minor release, a `fix` or `perf` commit is a
patch, and a breaking change is a minor release. A released section lists
`feat`, `fix` and `perf` entries; `docs`, `ci`, `chore`, `test` and `refactor`
commits are hidden and do not open a release pull request by themselves, unless
the commit is breaking. release-please opens a release pull request only when
its changelog entry is non-empty, so those hidden sections are what keep a
documentation-only or CI-only merge from releasing. The release pull request
needs CI and an exact-head approval like every other PR. It always changes a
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
evidence. A release publishes the image and the package: deployment and cloud
decisions remain separate operator decisions and are not authorized by it.

## Checks

Use Node.js 22.20+, Python 3.12+, uv, `jq` and the committed lockfiles:

```sh
npm ci --ignore-scripts
uv sync --frozen
export PATH="$PWD/.venv/bin:$PATH"
npm run check:lint
npm run check:policy
npm run check:spec
```

Without the `uv sync` and `export` lines, tests that need boto3 are skipped.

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
parameter name is a literal rather than an example value. The Forgejo URL and the
labels are not in the file: `${FORGEJO_BASE_URL:?}` and `${WORKER_LABELS:?}` stand
for them, and the publish command fills them in. The file carries no credential, no private address
and no account id; every other file keeps the reserved example domains.

## Evidence and live tests

Distinguish planned behavior, source present, reviewed, merged, deployed and
runtime verified. Report checks as PASS, FAIL, NOT RUN or UNAVAILABLE.
Structural OpenSpec validation does not validate a real queue or cloud API.

Live/billable tests require a separate explicit scope, least-privilege machine
identity, Region, cost/lifetime/concurrency bounds and cleanup/rollback plan.
Default PR checks must not need those permissions. No human login cache or
provisioning credential belongs on a worker.
