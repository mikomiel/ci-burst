import assert from 'node:assert/strict';
import { readdirSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { parse } from 'yaml';

const root = fileURLToPath(new URL('../', import.meta.url));
const workflow = (name) => parse(readFileSync(resolve(root, '.github/workflows', name), 'utf8'));
const defaultBranch = '${{ github.event.repository.default_branch }}';

for (const [file, mode, permission] of [
  ['review-gate.yml', 'review', { contents: 'read', 'pull-requests': 'read', statuses: 'write' }],
  ['automerge.yml', 'merge', { contents: 'write', 'pull-requests': 'write', issues: 'write', checks: 'read', statuses: 'read' }],
]) {
  test(`${file}: write token only runs trusted default-branch code`, () => {
    const w = workflow(file);
    assert.deepEqual(w.permissions, permission);
    assert.equal(w.env, undefined);
    assert.equal(w.defaults, undefined);
    assert.equal(w.concurrency['cancel-in-progress'], false);
    for (const job of Object.values(w.jobs).filter((job) => job.uses === undefined)) {
      assert.equal(job.permissions, undefined);
      assert.equal(job.env, undefined);
      assert.equal(job.defaults, undefined);
      assert.equal(job.container, undefined);
      assert.equal(job.services, undefined);
      assert.equal(job.environment, undefined);
      assert.equal(job['runs-on'], 'ubuntu-24.04');
      assert.ok(job['timeout-minutes'] <= 10);
      const [checkout, execute, ...unexpected] = job.steps;
      assert.deepEqual(unexpected, []); // A write-token job has this explicit execution allowlist.
      assert.match(checkout.uses, /^actions\/checkout@[a-f0-9]{40}$/);
      assert.deepEqual(checkout.with, { ref: defaultBranch, 'persist-credentials': false });
      assert.equal(
        execute.run,
        `python3 scripts/github_pr_automation.py ${mode} --apply`
          + (mode === 'merge' ? ' --github-output "$GITHUB_OUTPUT"' : ''),
      );
      assert.equal(execute.env.GH_TOKEN, '${{ github.token }}');
    }
    for (const job of Object.values(w.jobs).filter((job) => job.uses !== undefined)) {
      // A reusable-workflow call is its own allowlist entry, not a step job.
      assert.equal(job.uses, './.github/workflows/release-please.yml');
      assert.equal(job.secrets, 'inherit');
      assert.deepEqual(job.permissions, { contents: 'write', 'pull-requests': 'write' });
      assert.equal(job.needs, 'merge');
      assert.equal(job.if, "needs.merge.outputs.merged == 'true'");
    }
  });

  test(`${file}: no PR-head or caller-selected workflow trigger`, () => {
    const triggers = workflow(file).on;
    assert.equal(triggers.pull_request, undefined);
    assert.equal(triggers.pull_request_review, undefined);
    assert.equal(triggers.workflow_dispatch, undefined);
    assert.equal(triggers.repository_dispatch, undefined);
    assert.deepEqual(triggers.workflow_run.types, ['completed']);
    assert.ok(triggers.workflow_run.workflows.includes('CI'));
    assert.ok(triggers.schedule.length > 0);
  });
}

test('review gate only wakes from trusted workflow completion or its sweep', () => {
  const w = workflow('review-gate.yml');
  assert.deepEqual(Object.keys(w.on).sort(), ['schedule', 'workflow_run']);
  assert.deepEqual(w.on.workflow_run.workflows, ['CI', 'review-signal']);
  assert.equal(w.on.schedule[0].cron, '*/5 * * * *');
});

test('merger only wakes from trusted workflow completion or its sweep', () => {
  const w = workflow('automerge.yml');
  assert.deepEqual(Object.keys(w.on).sort(), ['schedule', 'workflow_run']);
  assert.ok(w.on.workflow_run.workflows.includes('review-gate'));
});

test('the switch lets exactly one gate and one merger run', () => {
  const condition = (name, job) => workflow(name).jobs[job].if;
  assert.equal(condition('review-gate.yml', 'publish-review'), "vars.MERGE_GUARD_ACTIVE != 'true'");
  assert.equal(condition('automerge.yml', 'merge'), "vars.MERGE_GUARD_ACTIVE != 'true'");
  assert.equal(condition('merge-guard-review.yml', 'gate'), "vars.MERGE_GUARD_ACTIVE == 'true'");
  assert.equal(condition('merge-guard-merge.yml', 'merge'), "vars.MERGE_GUARD_ACTIVE == 'true'");
});

for (const [file, id, mode, sources, cron, permission] of [
  ['merge-guard-review.yml', 'gate', 'review', ['CI', 'review relay'], '*/5 * * * *',
    { contents: 'read', 'pull-requests': 'read', checks: 'read', statuses: 'write' }],
  ['merge-guard-merge.yml', 'merge', 'merge', ['merge-guard review'], '17,47 * * * *',
    { contents: 'write', 'pull-requests': 'write', issues: 'write', checks: 'read', actions: 'read', statuses: 'read' }],
]) {
  test(`${file}: merge-guard runs only from the default branch and a full pin`, () => {
    const w = workflow(file);
    assert.deepEqual(Object.keys(w).sort(), ['concurrency', 'jobs', 'name', 'on', 'permissions']);
    assert.deepEqual(Object.keys(w.on).sort(), ['schedule', 'workflow_run']);
    assert.deepEqual(w.on.workflow_run, { workflows: sources, types: ['completed'] });
    assert.deepEqual(w.on.schedule, [{ cron }]);
    assert.deepEqual(w.permissions, permission);
    assert.equal(w.concurrency['cancel-in-progress'], false);
    assert.deepEqual(Object.keys(w.jobs), mode === 'merge' ? ['merge', 'release'] : ['gate']);
    const job = w.jobs[id];
    assert.deepEqual(
      Object.keys(job).sort(),
      ['if', ...(mode === 'merge' ? ['outputs'] : []), 'runs-on', 'steps', 'timeout-minutes'],
    );
    assert.equal(job['runs-on'], 'ubuntu-24.04');
    assert.ok(job['timeout-minutes'] <= 10);
    const [checkout, execute, ...unexpected] = job.steps;
    assert.deepEqual(unexpected, []);
    assert.match(checkout.uses, /^actions\/checkout@[a-f0-9]{40}$/);
    assert.deepEqual(checkout.with, { ref: defaultBranch, 'persist-credentials': false });
    assert.match(execute.uses, /^mikomiel\/merge-guard@[a-f0-9]{40}$/);
    assert.deepEqual(execute.with, { mode, token: '${{ github.token }}' });
  });
}

test('both merge-guard workflows run one commit', () => {
  // The gate and the merger must apply the same rules. The pin itself is not written here.
  const pin = (name, job) => workflow(name).jobs[job].steps[1].uses;
  assert.equal(pin('merge-guard-review.yml', 'gate'), pin('merge-guard-merge.yml', 'merge'));
});

test('every workflow that wakes merge-guard exists', () => {
  // GitHub ignores an unknown name in `workflow_run` without an error, so a rename would go unnoticed.
  const files = readdirSync(resolve(root, '.github/workflows')).filter((name) => name.endsWith('.yml'));
  const names = files.map((name) => workflow(name).name);
  for (const file of ['merge-guard-review.yml', 'merge-guard-merge.yml']) {
    for (const source of workflow(file).on.workflow_run.workflows) assert.ok(names.includes(source), source);
  }
});

test('the merge-guard release call needs a landed merge', () => {
  const { merge, release } = workflow('merge-guard-merge.yml').jobs;
  assert.deepEqual(merge.outputs, { merged: '${{ steps.gate.outputs.merged }}' });
  assert.equal(merge.steps[1].id, 'gate');
  assert.deepEqual(release, {
    needs: 'merge',
    if: "needs.merge.outputs.merged == 'true'",
    uses: './.github/workflows/release-please.yml',
    secrets: 'inherit',
    permissions: { contents: 'write', 'pull-requests': 'write' },
  });
});

test('the review relay holds no permission and wakes on a new base', () => {
  const w = workflow('review-relay.yml');
  assert.equal(w.name, 'review relay');
  assert.deepEqual(w.on, {
    pull_request: {
      branches: ['main'],
      types: ['opened', 'reopened', 'synchronize', 'ready_for_review', 'converted_to_draft', 'closed', 'edited'],
    },
    pull_request_review: { types: ['submitted', 'edited', 'dismissed'] },
  });
  assert.deepEqual(w.permissions, {});
  assert.deepEqual(Object.keys(w.jobs), ['relay']);
  assert.deepEqual(Object.keys(w.jobs.relay).sort(), ['if', 'runs-on', 'steps', 'timeout-minutes']);
  assert.equal(
    w.jobs.relay.if,
    "github.event_name != 'pull_request' || github.event.action != 'edited' || github.event.changes.base",
  );
  assert.deepEqual(w.jobs.relay.steps, [{ run: 'echo "Pull request or review event received"' }]);
});

test('the release workflow is called only when the merge landed', () => {
  const w = workflow('automerge.yml');
  assert.equal(w.jobs.merge.outputs.merged, '${{ steps.merge.outputs.merged }}');
  const execute = w.jobs.merge.steps.find((step) => step.id === 'merge');
  assert.ok(execute, 'the job output reads this step id');
  assert.ok(execute.run.endsWith('--github-output "$GITHUB_OUTPUT"'));
  assert.equal(w.jobs.release.needs, 'merge');
  assert.equal(w.jobs.release.if, "needs.merge.outputs.merged == 'true'");
  assert.equal(w.jobs.release.uses, './.github/workflows/release-please.yml');
});

test('validation CI stays read-only and checks policy alongside OpenSpec', () => {
  const w = workflow('ci.yml');
  assert.deepEqual(w.permissions, { contents: 'read' });
  assert.equal(w.jobs.planning.name, 'planning');
  assert.equal(w.jobs['public-content'].name, 'public-content');
  for (const job of Object.values(w.jobs)) assert.equal(job.permissions, undefined);
  const commands = w.jobs.planning.steps.map((s) => s.run).filter(Boolean);
  assert.ok(commands.includes('npm run check:policy'));
  assert.ok(commands.includes('npm run check:spec'));
  assert.ok(commands.includes('npm run check:lint'));
  assert.ok(commands.some((c) => c.startsWith('npm ci --ignore-scripts')));
});

test('CI retries the scanner download and cancels only superseded pull request runs', () => {
  const w = workflow('ci.yml');
  // A push run gets a group of its own: a shared group would also drop a pending main run.
  assert.deepEqual(w.concurrency, {
    group: 'ci-${{ github.event.pull_request.number || github.run_id }}',
    'cancel-in-progress': "${{ github.event_name == 'pull_request' }}",
  });
  const scan = w.jobs['public-content'].steps.map((s) => s.run).find((c) => c?.includes('curl '));
  assert.ok(scan.includes('--retry 3 --retry-all-errors'));
});

test('release-please observes automated merges and requires its token', () => {
  const w = workflow('release-please.yml');
  assert.deepEqual(Object.keys(w.on).sort(), ['push', 'workflow_call', 'workflow_dispatch']);
  assert.deepEqual(w.on.push.branches, ['main']);
  assert.equal(w.on.workflow_call, null);
  assert.deepEqual(w.permissions, { contents: 'read' });
  assert.deepEqual(w.concurrency, { group: 'release-please', 'cancel-in-progress': false });
  assert.equal(w.env, undefined);
  assert.equal(w.defaults, undefined);

  const job = w.jobs['release-please'];
  assert.equal(job['runs-on'], 'ubuntu-24.04');
  assert.ok(job['timeout-minutes'] <= 10);
  assert.equal(
    job.if.replace(/\s+/g, ' ').trim(),
    "github.event_name != 'workflow_dispatch' || github.ref == 'refs/heads/main'",
  );
  for (const key of ['permissions', 'env', 'defaults', 'container', 'services', 'environment']) {
    assert.equal(job[key], undefined, `the release job must not set ${key}`);
  }

  const [step, ...unexpected] = job.steps;
  assert.deepEqual(unexpected, []);
  assert.match(step.uses, /^googleapis\/release-please-action@[a-f0-9]{40}$/);
  assert.deepEqual(step.with, {
    token: '${{ secrets.RELEASE_PLEASE_TOKEN }}',
    'config-file': 'release-please-config.json',
    'manifest-file': '.release-please-manifest.json',
  });
  assert.equal(step.env, undefined);
});

test('the release publishes the image before the GitHub release and runs no own code', () => {
  const w = workflow('release.yml');
  assert.deepEqual(w.on, { push: { tags: ['v*.*.*'] }, workflow_dispatch: null });
  assert.deepEqual(w.permissions, {});
  assert.deepEqual(Object.keys(w.jobs), ['verify', 'image', 'finalize']);
  const { verify, image, finalize } = w.jobs;
  assert.deepEqual([verify.needs, image.needs, finalize.needs], [undefined, 'verify', ['verify', 'image']]);
  assert.deepEqual(verify.permissions, { contents: 'read' });
  assert.deepEqual(image.permissions, {
    contents: 'read', packages: 'write', 'id-token': 'write', attestations: 'write',
  });
  assert.deepEqual(finalize.permissions, { contents: 'write' });
  for (const [name, job] of Object.entries(w.jobs)) {
    assert.equal(job.if, undefined, `${name} must not run after a failed job`);
    const [step, ...unexpected] = job.steps;
    assert.deepEqual(unexpected, []);
    assert.match(step.uses, new RegExp(`^mikomiel/merge-guard/actions/release-${name}@[a-f0-9]{40}$`));
  }
  assert.deepEqual(image.steps[0].with, { image: 'ghcr.io/mikomiel/ci-burst' });
  assert.deepEqual(finalize.steps[0].with, { files: 'false' });
});

// The container image job is a build proof, not a publication path. These
// checks read the effective YAML, so quoting, bracket access and defaults are
// all resolved before they are judged; the Python suite keeps only the narrow
// text shape of the committed job.
const ciImageJob = 'container-image';
const ciImageCommand = 'docker build --tag ci-burst:ci .';
const credentialReference =
  /\bsecrets\s*(?:\.\s*[A-Za-z_][A-Za-z0-9_]*|\[)|\bgithub\s*(?:\.\s*token\b|\[\s*['"]token['"]\s*\])/i;
const publishOrLogin =
  /(?:^|\/)(?:login-action|build-push-action)(?:@|$)|\b(?:docker|podman|buildah)\b[\s\S]*\b(?:push|login)\b|\s--push\b/i;

function allStrings(value) {
  if (typeof value === 'string') return [value];
  if (Array.isArray(value)) return value.flatMap(allStrings);
  if (value && typeof value === 'object') {
    return Object.entries(value).flatMap(([key, item]) => [key, ...allStrings(item)]);
  }
  return [];
}

function ciImageViolations(w) {
  const violations = [];
  const job = w.jobs?.[ciImageJob];
  if (!job) return [`jobs.${ciImageJob} is missing`];

  for (const value of allStrings(w)) {
    if (credentialReference.test(value)) violations.push(`credential reference: ${value}`);
    if (publishOrLogin.test(value)) violations.push(`publish or login operation: ${value}`);
  }

  const permissions = w.permissions ?? {};
  if (permissions.contents !== 'read' || Object.keys(permissions).length !== 1) {
    violations.push(`workflow permissions are not exactly contents: read: ${JSON.stringify(permissions)}`);
  }
  for (const [name, other] of Object.entries(w.jobs)) {
    if (other.permissions !== undefined) violations.push(`job ${name} overrides permissions`);
  }

  if (w.defaults?.run?.['working-directory'] !== undefined) {
    violations.push(`workflow defaults set working-directory: ${w.defaults.run['working-directory']}`);
  }
  if (job.defaults?.run?.['working-directory'] !== undefined) {
    violations.push(`job defaults set working-directory: ${job.defaults.run['working-directory']}`);
  }
  for (const [index, step] of (job.steps ?? []).entries()) {
    if (step['working-directory'] !== undefined) {
      violations.push(`step ${index + 1} sets working-directory: ${step['working-directory']}`);
    }
  }

  const buildStep = (job.steps ?? []).find((step) => step.run === ciImageCommand);
  if (!buildStep) violations.push(`the image job must run exactly: ${ciImageCommand}`);

  const checkout = (job.steps ?? []).find((step) => step.uses?.startsWith('actions/checkout@'));
  if (checkout?.with?.path !== undefined && checkout.with.path !== '.') {
    violations.push(`checkout path moves the repository root: ${checkout.with.path}`);
  }

  const buildRoot =
    buildStep?.['working-directory'] ??
    job.defaults?.run?.['working-directory'] ??
    w.defaults?.run?.['working-directory'] ??
    '.';
  if (buildRoot !== '.') violations.push(`effective build working directory is ${buildRoot}`);
  return violations;
}

test('container image CI job is credential-free and builds at the repository root', () => {
  assert.deepEqual(ciImageViolations(workflow('ci.yml')), []);
});

test('container image CI checker rejects credential and working-directory spellings', () => {
  const source = readFileSync(resolve(root, '.github/workflows/ci.yml'), 'utf8');
  const jobHeader = '    name: container-image builds\n';
  const withJobEnv = (entry) => source.replace(jobHeader, `    env:\n      ${entry}\n${jobHeader}`);
  const mutations = [
    [
      'dot-access secret in the job env',
      withJobEnv('CI_TEST_TOKEN: ${{ secrets.CI_TEST_TOKEN }}'),
      /credential reference/,
    ],
    [
      'bracket-access secret in the job env',
      withJobEnv("CI_TEST_TOKEN: ${{ secrets['CI_TEST_TOKEN'] }}"),
      /credential reference/,
    ],
    [
      'double-quoted bracket secret in the job env',
      withJobEnv('CI_TEST_TOKEN: ${{ secrets["CI_TEST_TOKEN"] }}'),
      /credential reference/,
    ],
    [
      'bracketed github token in the job env',
      withJobEnv("CI_TEST_TOKEN: ${{ github['token'] }}"),
      /credential reference/,
    ],
    [
      'quoted working-directory on the build step',
      source.replace(
        `        run: ${ciImageCommand}`,
        `        "working-directory": ci_burst\n        run: ${ciImageCommand}`,
      ),
      /working-directory/,
    ],
    [
      'quoted workflow defaults working-directory',
      source.replace(
        'jobs:\n',
        'defaults:\n  run:\n    "working-directory": elsewhere\njobs:\n',
      ),
      /working-directory/,
    ],
    [
      'job defaults working-directory',
      source.replace(
        '    timeout-minutes: 10\n',
        '    timeout-minutes: 10\n    defaults:\n      run:\n        working-directory: elsewhere\n',
      ),
      /working-directory/,
    ],
    [
      'workflow-level package permission',
      source.replace(
        'permissions:\n  contents: read',
        'permissions:\n  contents: read\n  packages: write',
      ),
      /permissions/,
    ],
    [
      'job-level permission',
      source.replace(
        '    timeout-minutes: 10\n',
        '    timeout-minutes: 10\n    permissions:\n      contents: write\n',
      ),
      /permissions/,
    ],
    [
      'registry login action',
      source.replace(
        '      - name: Build the image from the repository root\n',
        '      - uses: docker/login-action@v3\n      - name: Build the image from the repository root\n',
      ),
      /publish or login/,
    ],
    [
      'registry push step',
      source.replace(
        '      - name: Build the image from the repository root\n',
        '      - name: Publish the image\n        run: docker image push ci-burst:ci\n'
          + '      - name: Build the image from the repository root\n',
      ),
      /publish or login/,
    ],
  ];
  for (const [label, mutated, reason] of mutations) {
    assert.notEqual(mutated, source, `${label}: the mutation must apply`);
    const violations = ciImageViolations(parse(mutated));
    assert.ok(
      violations.some((violation) => reason.test(violation)),
      `${label}: expected ${reason}, got ${JSON.stringify(violations)}`,
    );
  }
});

test('planning CI installs the locked boto3 and requires it before the policy tests', () => {
  const steps = workflow('ci.yml').jobs.planning.steps;
  const index = (predicate) => steps.findIndex(predicate);
  const python = index((s) => s.uses?.startsWith('actions/setup-python@'));
  const install = index((s) => s.run?.includes('uv sync --frozen'));
  const guard = index((s) => s.run === "python3 -c 'import boto3'");
  const tests = index((s) => s.run === 'npm run check:policy');
  assert.ok(python >= 0 && install >= 0 && guard >= 0 && tests >= 0, 'every step must be present');
  assert.ok(python < install && install < guard && guard < tests, 'install and guard must precede the tests');
  for (const step of [steps[python], steps[install], steps[guard]]) {
    assert.equal(step.if, undefined, 'the SDK steps must run unconditionally');
    assert.equal(step['continue-on-error'], undefined, 'the SDK steps must fail the job');
  }
  assert.match(steps[python].uses, /^actions\/setup-python@[a-f0-9]{40}$/);
  const declared = /requires-python\s*=\s*">=(\d+\.\d+)"/.exec(readFileSync(resolve(root, 'pyproject.toml'), 'utf8'))?.[1];
  assert.equal(steps[python]['with']['python-version'], declared);
});
