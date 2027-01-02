# ci-burst agent instructions

ci-burst is a small controller that adds AWS Spot runners while one Forgejo
repository has queued jobs. Licence: GPL-3.0-only. GitHub is the only
writable source and pull-request surface; the target branch is `main`.
Non-goals: another scheduler, a web service in the product, a provider plugin
framework, a dependency on a private platform. A generated page that something
outside the product serves is not such a service.

## Checks

```sh
npm ci --ignore-scripts
uv sync --frozen
export PATH="$PWD/.venv/bin:$PATH"
npm run check:lint
npm run check:policy
npm run check:spec
```

- Prerequisites: Node.js 22.20 or newer, Python 3.12 or newer, uv and jq.
  `package-lock.json` pins the planning tools. `uv.lock` pins ruff and boto3.
- One test module: `python3 -m unittest discover -s tests -p test_cli.py`.
- Run these commands without asking. The policy tests use synthetic API
  snapshots and transport substitutes. They need no credential and no cloud
  account.
- A change is ready for a pull request when every command passes.
  `CONTRIBUTING.md` "Review and merge" owns the contexts that `main` requires
  on the exact head.
- Before a push, run the Gitleaks scan that `CONTRIBUTING.md` "Checks"
  describes, with the version that the CI workflow pins. A CI scan after the
  push cannot prevent disclosure.

## Project shape

- The configured forge is the only scheduler and the only job-result authority.
  A VM launch is not a passed job.
- The scope is one repository on one forge, and one AWS Spot backend. The
  accepted forges are Forgejo, GitHub and GitLab. Only Forgejo works today.
- The controller observes by default. It launches only on an explicit
  `apply`. The shipped `qualification = "fixtures-only"` default blocks
  `apply` until an operator records live qualification evidence.
- The controller persists launch intent, ownership and cost commitment
  before each cloud request. Unknown queue, price, ownership or state blocks
  new capacity.
- A worker is untrusted after it accepts job code. Do not give a worker the
  controller's cloud-provisioning identity.
- Product configuration is separate from a deployment. Deployment state and
  live qualification records stay outside this repository.

## Working contract

- Before a design change, read `docs/decisions/`. If the task conflicts with an active
  entry, stop and ask the maintainer.
- Use a task branch and one focused pull request. Keep one writer per branch
  and worktree. Preserve unrelated work.
- An agent may read the operator panel and run a settings preview. Applying a
  setting needs the operator's decision for that change.
- Do not push to protected `main` and do not rewrite published history.
- Required CI and the independent review must describe the exact current
  head. A new commit needs fresh CI and a fresh review.
- The merge automation owns ordinary merges. An authoring agent does not
  merge manually and does not enable a standing auto-merge order.
  When the automation cannot merge, stop and report the pull request and the
  tested head to the maintainer.
- `.github/exactmerge.toml` owns the merge policy (`EXACTMERGE_ACTIVE` stays
  `true` as the emergency kill-switch). An approval must end with the line
  `Reviewed-Head: <full head SHA>`; see `CONTRIBUTING.md` "Review and merge".
  Ordinary paths are `README.md`, `CHANGELOG.md`, the 17 explicit `docs/*.md`
  files, the named OpenSpec documents, the explicit non-version `ci_burst/`
  modules, the explicit pure unit test files, `tests/support.py`,
  `tests/fixtures/*.json`, and `tests/fixtures/forgejo/*.json`. Every other path
  needs a maintainer merge, including these instructions, `ci_burst/__init__.py`,
  `tests/conftest.py`, guard/policy/CI/IAM/deploy/bootstrap/credential/release
  tests, `.github/`, `scripts/`, `deploy/`, the licence and the dependency
  files. Do not narrow that boundary to unblock a pull request.
- A source change does not authorize a release tag. A maintainer merges the
  release pull request to authorize the tag, the controller image, the Python
  package and the GitHub Release. Neither authorizes a warm worker image, a
  deployment, a cloud resource, a credential or an IAM change. [Worker image
  refresh](#worker-image-refresh) is the one standing exception.

## Worker image refresh

This rule applies only to a deployment whose operator has adopted it in the
instructions of that deployment. Without that, ask before each step.

- An agent may do these without asking each time, with the operator's image role:
  - build and prune images with `deploy/runner/image/worker_image.py`, from a
    commit on `main`;
  - promote a version whose only change is the image, with the `promote` command and
    after a passed canary ([Canary and cutover](docs/warm-image.md#canary-and-cutover));
  - run `refresh`, which promotes only after its own canary command passed
    ([Refresh in one command](docs/warm-image.md#refresh-in-one-command));
  - change the order of the instance types in the configured list.
- After a promotion, send the operator a note with the canary evidence, the previous
  and the new version, and the rollback command.
- The operator decides every change of price limits, budget, worker count, bootstrap,
  network, roles and IAM. Stop and ask when `promote` refuses. Do not edit the pin by
  hand to pass a refusal.

## Content boundary

- Use synthetic fixtures, examples and reserved example domains. Do not
  publish deployment names, private addresses, webhook URLs, credentials,
  tokens or a private runbook.
- `deploy/runner/bootstrap.sh` is the one documented exception. Its parameter
  name is published user data, and placeholders stand for the Forgejo URL and
  the labels. `CONTRIBUTING.md` owns that decision. Do not add a second
  exception, do not replace the name with an example and do not write the URL or
  the labels into the file.
- Scan the entire intended commit range and its commit messages before a
  push. Do not put a secret in a command argument or a log.
- Do not run credential-bearing or billable tests without a separately
  approved scope, cost bound and cleanup plan.
- The console reader copies no arbitrary console text. Keep worker output
  bounded and treat it as untrusted input.

## Where to read more

- For the queue contract, configuration, identities, cost scope and rollback,
  read `docs/operations.md`.
- For maintainer activation and rollback of the merge automation, and for
  releases, read `CONTRIBUTING.md`.
- For the product security boundaries and the private reporting route, read
  `SECURITY.md`.
- For requirements, read `openspec/specs/`. `openspec/changes/archive/` holds
  the design and acceptance records of the delivered changes.
- For a specification, use controlled technical English.

## Reporting

Report each check as PASS, FAIL, NOT RUN or UNAVAILABLE. Keep planned, source
present, reviewed, merged, deployed and runtime verified distinct. Source
completion is not deployment or runtime evidence.
