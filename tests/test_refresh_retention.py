"""Behaviour tests for the refresh script's image retention and pinned release.

Retention deletes local images, so it is the one irreversible act in
``deploy/ci-burst-refresh.sh``. The whole script runs against a stub engine that
keeps a table of image names and a table of dangling images. The tests assert the
names and images that survive.
"""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "ci-burst-refresh.sh"

IMAGE = "localhost/ci-burst"
WANT = "6e1451e7080726b62dd0f69bdd4f705b17bfae58"
OLD = "a" * 40
BUILT_ID = "3" * 64
NEW_BUILD = f"{IMAGE}:sha-{WANT[:12]}"

# The builds of this host, by the letter of their commit and image ID. `latest`
# is d and `previous` is a, so b and c are the ones to remove.
BUILD = {letter: f"{IMAGE}:sha-{letter * 12}" for letter in "abcd"}
# Another product gave the image of build b a second name with the same tag.
FOREIGN = "localhost/other:sha-" + "b" * 12
KEPT = {f"{IMAGE}:latest", f"{IMAGE}:previous", BUILD["a"], BUILD["d"], FOREIGN}
PROMOTED = {f"{IMAGE}:latest", f"{IMAGE}:previous", NEW_BUILD, BUILD["d"], FOREIGN}

SOURCE_LABEL = "org.opencontainers.image.source=https://github.com/mikomiel/ci-burst"
RELEASE = "0.17.0@sha256:" + "9" * 64
PULLED = "ghcr.io/mikomiel/ci-burst@sha256:" + "9" * 64
RELEASE_ID = "7" * 64

# A call that contains a line of the file `refuse` fails like a storage error.
ENGINE = r"""#!/bin/bash
cd "$FAKE_ROOT" || exit 125
printf '%s\n' "$*" >>calls
grep -Fqf refuse <<<"$*" && exit 125
ref=${!#}
id_of() {
  case "$1" in
    sha256:*) echo "${1#sha256:}" ;;
    *) awk -F'|' -v r="$1" '$1 == r {print $2}' names ;;
  esac
}
drop() {
  id=$(id_of "$1")
  awk -F'|' -v r="$1" '$1 != r' names >names.new
  mv names.new names
}
move() {
  drop "$1"
  [ -z "$2" ] || echo "$1|$2" >>names
  [ -z "$id" ] || grep -q "|$id$" names || echo "$id|org.ci-burst.build=refresh" >>dangling
}
case "$1 $2" in
  "--version ") echo "podman version 5.0.0" ;;
  "build "*) move localhost/ci-burst:candidate "$FAKE_BUILT_ID" ;;
  "pull "*) move "$ref" "$FAKE_RELEASE_ID" ;;
  "run "*) case "$*" in *"pip list"*) echo requests==2.0 ;; *) echo '{"decision":"wait"}' ;; esac ;;
  "tag "*) move "$3" "$(id_of "$2")" ;;
  "rmi "*) drop "$ref" ;;
  "untag "*)
    [ $# -gt 2 ] || { : >names; exit 0; }
    shift 2
    for name; do move "$name" ""; done ;;
  "images "*) awk -F'|' '{print "sha256:" $2 "|" $1}' names ;;
  "image exists") [ -n "$(id_of "$ref")" ] || exit 1 ;;
  "image prune")
    grep -Fv "|${ref#label=}" dangling >dangling.new
    mv dangling.new dangling ;;
  "image inspect")
    id=$(id_of "$ref")
    case "$*" in
      *.Config.Labels*) echo "$FAKE_REVISION" ;;
      *) [ -n "$id" ] || exit 125; echo "$id" ;;
    esac ;;
esac
exit 0
"""

GIT = r"""#!/bin/bash
[ "$1" = "-C" ] && shift 2
printf 'git %s\n' "$*" >>"$FAKE_ROOT/calls"
case "$1 $2" in
  "rev-parse FETCH_HEAD") echo "$FAKE_WANT" ;;
  "rev-parse "*) echo 1111111111111111111111111111111111111111 ;;
  "archive "*)
    while [ $# -gt 0 ]; do [ "$1" = "--output" ] && out=$2; shift; done
    tar -cf "$out" -C "$FAKE_ROOT/fixture" Dockerfile ci_burst ;;
esac
exit 0
"""

LOGGER = '#!/bin/bash\necho "$*" >>"$FAKE_ROOT/logged"\n'


@unittest.skipUnless(shutil.which("sh"), "the refresh script runs under sh")
class RefreshHarness(unittest.TestCase):
    """The whole script, with the engine and the source stubbed."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.state = self.root / "state"
        for path in ("bin", "state", "source", "fixture/ci_burst"):
            (self.root / path).mkdir(parents=True)
        for name, text in (("podman", ENGINE), ("git", GIT), ("logger", LOGGER)):
            (self.root / "bin" / name).write_text(text)
            (self.root / "bin" / name).chmod(0o755)
        (self.root / "fixture/Dockerfile").write_text("FROM debian:13\n")
        (self.root / "fixture/ci_burst/__init__.py").write_text('__version__ = "0.6.0"\n')
        self.calls = self.root / "calls"
        for name in ("calls", "logged", "refuse", "deployment.toml"):
            (self.root / name).touch()
        names = {f"{IMAGE}:latest": "d", f"{IMAGE}:previous": "a", FOREIGN: "b"}
        names.update({name: letter for letter, name in BUILD.items()})
        (self.root / "names").write_text(
            "".join(f"{name}|{letter * 64}\n" for name, letter in names.items())
        )
        # The unrelated image has the standard revision label, so that label
        # cannot scope a prune.
        (self.root / "dangling").write_text(
            "unrelated|org.opencontainers.image.revision=deadbeef\n"
            f"replaced-release|{SOURCE_LABEL}\n"
        )
        (self.state / "deployed-sha").write_text("d" * 40 + "\n")

    def refuse(self, *calls):
        (self.root / "refuse").write_text("".join(f"{call}\n" for call in calls))

    def names(self):
        return dict(line.split("|") for line in (self.root / "names").read_text().splitlines())

    def dangling(self):
        return {line.split("|")[0] for line in (self.root / "dangling").read_text().splitlines()}

    def removals(self):
        calls = self.calls.read_text().splitlines()
        return [call for call in calls if call.startswith(("untag ", "image prune "))]

    def run_script(self, now_current=False, revision=WANT):
        if now_current:
            # A host that already serves the channel commit runs only retention.
            (self.state / "deployed-sha").write_text(f"{WANT}\n")
        config = str(self.root / "deployment.toml")
        environment = dict(
            os.environ,
            FAKE_ROOT=str(self.root),
            FAKE_WANT=WANT,
            FAKE_REVISION=revision,
            FAKE_BUILT_ID=BUILT_ID,
            FAKE_RELEASE_ID=RELEASE_ID,
            CI_BURST_SOURCE=str(self.root / "source"),
            CI_BURST_IMAGE_STATE=str(self.state),
            CI_BURST_CONFIG=config,
            CI_BURST_AWS_DIR=config,
            CI_BURST_TOKEN_FILE="",
            CI_BURST_UNITS="",
            CI_BURST_SMOKE_COMMAND="plan",
            # A removed setting: a host that still has it, with any value, works.
            CI_BURST_RETAIN_BUILDS="seven",
            PATH=f"{self.root / 'bin'}:/usr/local/bin:/usr/bin:/bin",
        )
        return subprocess.run(
            ["sh", str(SCRIPT)], capture_output=True, text=True, timeout=120, env=environment
        )


class RetentionTests(RefreshHarness):
    def test_only_the_images_of_latest_and_previous_keep_their_build_tag(self):
        done = self.run_script(now_current=True)
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        self.assertEqual(set(self.names()), KEPT)
        # The selector and one name: without a name, every name of the image goes.
        self.assertEqual(
            self.removals(),
            [
                f"untag {BUILD['b']} {BUILD['b']}",
                f"untag {BUILD['c']} {BUILD['c']}",
                "image prune -f --filter label=org.ci-burst.build=refresh",
                f"image prune -f --filter label={SOURCE_LABEL}",
            ],
        )
        self.assertEqual(self.dangling(), {"unrelated"})
        self.assertIn("retention: removed 2 build tags", done.stdout)
        self.assertEqual(done.stderr, "")

    def test_a_promotion_removes_builds_only_after_latest_moved(self):
        done = self.run_script()
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        self.assertEqual(set(self.names()), PROMOTED)
        calls = self.calls.read_text().splitlines()
        self.assertLess(
            calls.index(f"tag {IMAGE}:candidate {IMAGE}:latest"), calls.index(self.removals()[0])
        )

    def test_a_failed_promotion_removes_nothing(self):
        self.refuse(f"tag {IMAGE}:candidate {IMAGE}:latest")
        done = self.run_script()
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn(f"promote_failed: {WANT}", done.stdout)
        self.assertLessEqual(set(BUILD.values()), set(self.names()))
        self.assertEqual(self.removals(), [])

    def test_an_error_while_reading_the_images_removes_nothing(self):
        before = self.names()
        # The listing is where the image of `previous` is read.
        for call in (f"{{{{.Id}}}} {IMAGE}:latest", "images "):
            with self.subTest(call=call):
                self.refuse(call)
                done = self.run_script(now_current=True)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertRegex(done.stderr, "retention_failed: .*, removing nothing")
                self.assertEqual(self.names(), before)
                self.assertEqual(self.removals(), [])

    def test_a_host_without_previous_keeps_only_the_image_of_latest(self):
        names = self.root / "names"
        names.write_text(names.read_text().replace(f"{IMAGE}:previous|{'a' * 64}\n", ""))
        done = self.run_script(now_current=True)
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        self.assertEqual(set(self.names()), {f"{IMAGE}:latest", BUILD["d"], FOREIGN})
        self.assertEqual(done.stderr, "")

    def test_a_refused_tag_stays_and_is_reported(self):
        self.refuse(f"untag {BUILD['b']}")
        done = self.run_script(now_current=True)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(set(self.names()), KEPT | {BUILD["b"]})
        expected = f"retention_failed: cannot untag {BUILD['b']}"
        self.assertIn(expected, done.stderr)
        self.assertIn(
            f"-t ci-burst-refresh -p user.warning -- {expected}",
            (self.root / "logged").read_text(),
        )

    def test_a_refused_prune_is_retried_on_an_already_current_run(self):
        self.refuse("image prune")
        first = self.run_script()
        self.assertEqual(first.returncode, 0, first.stderr + first.stdout)
        self.assertIn("retention_failed: prune refused", first.stderr)
        self.assertIn("c" * 64, self.dangling())
        self.refuse()
        second = self.run_script()
        self.assertEqual(second.returncode, 0, second.stderr + second.stdout)
        self.assertIn(f"current: {WANT}", second.stdout)
        self.assertIn("removed 0 build tags", second.stdout)
        self.assertEqual(self.dangling(), {"unrelated"})


class PinnedReleaseTests(RefreshHarness):
    def pin(self, content=RELEASE + "\n"):
        (self.state / "release").write_text(content)

    def test_a_pinned_release_is_pulled_by_digest_and_never_built(self):
        self.pin()
        done = self.run_script()
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        calls = self.calls.read_text().splitlines()
        self.assertIn("git fetch --quiet --depth=1 origin refs/tags/v0.17.0", calls)
        self.assertIn(f"pull --quiet {PULLED}", calls)
        self.assertEqual([call for call in calls if call.startswith("build ")], [])
        # The promotion is the ordinary one, and the digest name is gone.
        names = self.names()
        self.assertEqual(names[f"{IMAGE}:latest"], RELEASE_ID)
        self.assertEqual(names[f"{IMAGE}:previous"], "d" * 64)
        self.assertEqual(set(names), PROMOTED)
        self.assertEqual(self.dangling(), {"unrelated"})

    def test_a_pinned_release_is_current_only_while_its_image_serves(self):
        # The host already serves its own build of the same commit.
        self.pin()
        first = self.run_script(now_current=True)
        self.assertIn(f"promoted: {WANT}", first.stdout)
        second = self.run_script()
        self.assertIn(f"current: {WANT}", second.stdout)
        # The same commit under another digest is another image.
        self.pin(f"0.17.0@sha256:{'8' * 64}\n")
        self.assertIn(f"promoted: {WANT}", self.run_script().stdout)
        # Without the file, the host builds main again.
        (self.state / "release").unlink()
        (self.state / "deployed-sha").write_text(f"{OLD}\n")
        self.calls.write_text("")
        done = self.run_script()
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        calls = self.calls.read_text()
        self.assertIn("git fetch --quiet --depth=1 origin main", calls)
        self.assertNotIn("pull ", calls)
        self.assertFalse((self.state / "deployed-release").exists())

    def test_an_image_of_another_commit_is_refused(self):
        self.pin()
        before = self.names()
        done = self.run_script(revision=OLD)
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn(f"release_mismatch: {RELEASE} is built from {OLD}", done.stdout)
        self.assertEqual(self.names(), before)

    def test_an_unusable_release_file_is_refused_before_any_fetch(self):
        cases = ("", "0.17.0", "main", f"v{RELEASE}", f"{RELEASE}\n{RELEASE}", f"0.17.0@sha256:{'9' * 63}")
        for content in cases:
            with self.subTest(content=content):
                self.pin(content)
                self.calls.write_text("")
                done = self.run_script()
                self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
                self.assertIn("release_invalid", done.stdout)
                self.assertEqual(self.calls.read_text(), "")
        (self.state / "release").unlink()
        os.mkfifo(self.state / "release")
        self.assertEqual(self.run_script().returncode, 2)
