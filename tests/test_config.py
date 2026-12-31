import json
import os
import re
import tempfile
import unittest
from pathlib import Path

from ci_burst.config import MAX_BOOTSTRAP_VALUE_BYTES, WORKER_LIFETIME_SECONDS, load
from ci_burst.errors import ConfigRefusal

from support import write_config


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name)

    def test_valid_configuration_loads(self):
        config = load(write_config(self.root))
        self.assertEqual(config.deployment, "test-deployment")
        self.assertEqual(config.worker.labels, ("ci-burst:host", "homelab:host"))
        self.assertEqual(config.controller.max_instances, 1)
        self.assertEqual(config.aws.max_spot_price, 40_000)
        self.assertEqual(config.state.database, self.root / "state.sqlite3")
        self.assertEqual(config.forgejo.token_env, "CI_BURST_TEST_TOKEN")
        self.assertIsNone(config.forgejo.token_file)

    def test_relative_token_file_resolves_against_the_configuration_directory(self):
        path = write_config(self.root)
        path.write_text(
            path.read_text().replace(
                'token_env = "CI_BURST_TEST_TOKEN"',
                'token_file = "secrets/forgejo.token"',
            )
        )
        config = load(path)
        self.assertIsNone(config.forgejo.token_env)
        self.assertEqual(config.forgejo.token_file, self.root / "secrets" / "forgejo.token")

    def test_forgejo_token_source_requires_exactly_one_of_variable_or_file(self):
        path = write_config(self.root)
        original = path.read_text()
        both = original.replace(
            'token_env = "CI_BURST_TEST_TOKEN"',
            'token_env = "CI_BURST_TEST_TOKEN"\ntoken_file = "forgejo.token"',
        )
        neither = original.replace('token_env = "CI_BURST_TEST_TOKEN"\n', "")
        for text, fragment in (
            (both, "must not be set together with forgejo.token_env"),
            (neither, "forgejo.token_env or forgejo.token_file: exactly one is required"),
        ):
            with self.subTest(fragment=fragment):
                path.write_text(text)
                with self.assertRaises(ConfigRefusal) as raised:
                    load(path)
                self.assertEqual(raised.exception.reason, "CONFIG_INVALID")
                self.assertIn(fragment, raised.exception.detail)

    def test_forgejo_token_file_must_be_a_non_empty_string(self):
        path = write_config(self.root)
        original = path.read_text().replace('token_env = "CI_BURST_TEST_TOKEN"', "UNUSED")
        for value in ("", 5):
            with self.subTest(value=value):
                if isinstance(value, str):
                    rendered = 'token_file = ""'
                else:
                    rendered = "token_file = 5"
                path.write_text(original.replace("UNUSED", rendered))
                with self.assertRaises(ConfigRefusal) as raised:
                    load(path)
                self.assertEqual(raised.exception.reason, "CONFIG_INVALID")
                self.assertIn("forgejo.token_file: must be a non-empty string", raised.exception.detail)

    def test_registration_cleanup_accepts_token_file_resolved_beside_the_config(self):
        path = write_config(
            self.root,
            config={"registration_cleanup": {"token_file": "secrets/prune.token"}},
        )
        settings = load(path).registration_cleanup
        self.assertIsNone(settings.token_env)
        self.assertEqual(settings.token_file, self.root / "secrets" / "prune.token")

    def test_registration_cleanup_refuses_the_same_token_file_as_forgejo(self):
        path = write_config(
            self.root,
            config={"registration_cleanup": {"token_file": "secrets/../secrets/forgejo.token"}},
        )
        path.write_text(
            path.read_text().replace(
                'token_env = "CI_BURST_TEST_TOKEN"',
                'token_file = "secrets/forgejo.token"',
            )
        )
        with self.assertRaises(ConfigRefusal) as raised:
            load(path)
        self.assertEqual(raised.exception.reason, "CONFIG_INVALID")
        self.assertIn("registration_cleanup.token_file: must differ from forgejo.token_file", raised.exception.detail)

    def test_registration_cleanup_refuses_another_path_to_the_same_token_file(self):
        queue = self.root / "queue.token"
        queue.write_text("queue", encoding="utf-8")
        queue.chmod(0o600)
        linked = self.root / "alias.token"
        os.link(queue, linked)
        alias_dir = self.root / "alias-dir"
        alias_dir.symlink_to(self.root, target_is_directory=True)
        for cleanup_path in (str(linked), str(alias_dir / "queue.token")):
            with self.subTest(cleanup_path=cleanup_path):
                config_path = write_config(
                    self.root,
                    config={"registration_cleanup": {"token_file": cleanup_path}},
                )
                config_path.write_text(
                    config_path.read_text(encoding="utf-8").replace(
                        'token_env = "CI_BURST_TEST_TOKEN"',
                        f'token_file = {json.dumps(str(queue))}',
                    ),
                    encoding="utf-8",
                )
                with self.assertRaises(ConfigRefusal) as raised:
                    load(config_path)
                self.assertEqual(raised.exception.reason, "CONFIG_INVALID")
                self.assertIn("must differ from forgejo.token_file", raised.exception.detail)

    def test_registration_cleanup_requires_exactly_one_token_source(self):
        path = write_config(self.root, config={"registration_cleanup": {}})
        with self.assertRaises(ConfigRefusal) as raised:
            load(path)
        self.assertIn(
            "registration_cleanup.token_env or registration_cleanup.token_file: exactly one is required",
            raised.exception.detail,
        )
        both = write_config(
            self.root,
            config={"registration_cleanup": {"token_env": "PRUNE_TOKEN", "token_file": "prune.token"}},
        )
        with self.assertRaises(ConfigRefusal) as raised:
            load(both)
        self.assertIn("must not be set together with registration_cleanup.token_env", raised.exception.detail)

    def test_accepts_a_fleet_of_four(self):
        config = load(write_config(self.root, config={"controller": {"max_instances": 4}}))
        self.assertEqual(config.controller.max_instances, 4)

    def test_accepts_the_ceiling(self):
        config = load(write_config(self.root, config={"controller": {"max_instances": 16}}))
        self.assertEqual(config.controller.max_instances, 16)

    def test_pass_deadline_defaults_to_240_seconds(self):
        self.assertEqual(load(write_config(self.root)).controller.pass_deadline_seconds, 240)

    def test_accepts_the_pass_deadline_range(self):
        for value in (30, 290):
            with self.subTest(value=value):
                config = load(
                    write_config(
                        self.root, config={"controller": {"pass_deadline_seconds": value}}
                    )
                )
                self.assertEqual(config.controller.pass_deadline_seconds, value)

    def test_refuses_a_pass_deadline_outside_the_range(self):
        for value in (29, 291):
            with self.subTest(value=value):
                path = write_config(
                    self.root, config={"controller": {"pass_deadline_seconds": value}}
                )
                with self.assertRaises(ConfigRefusal) as raised:
                    load(path)
                self.assertEqual(raised.exception.reason, "CONFIG_INVALID")
                self.assertEqual(
                    raised.exception.detail,
                    "controller.pass_deadline_seconds: must be between 30 and 290",
                )

    def test_refuses_a_non_integer_pass_deadline(self):
        path = write_config(
            self.root, config={"controller": {"pass_deadline_seconds": 240.0}}
        )
        with self.assertRaises(ConfigRefusal) as raised:
            load(path)
        self.assertIn("controller.pass_deadline_seconds", raised.exception.detail)

    def test_claim_grace_defaults_to_300_seconds(self):
        self.assertEqual(load(write_config(self.root)).controller.claim_grace_seconds, 300)

    def test_claim_grace_default_equals_the_worker_claim_window(self):
        # The grace covers a launch until its worker's claim window ends, so the
        # default must follow the single literal in the shipped bootstrap.
        bootstrap = Path(__file__).resolve().parent.parent / "deploy" / "runner" / "bootstrap.sh"
        windows = re.findall(r"^CLAIM_WINDOW_SECONDS=(\d+)$", bootstrap.read_text(), re.MULTILINE)
        self.assertEqual(len(windows), 1)
        self.assertEqual(
            load(write_config(self.root)).controller.claim_grace_seconds, int(windows[0])
        )

    def test_accepts_the_claim_grace_range(self):
        for value in (60, 300, 1800):
            with self.subTest(value=value):
                config = load(
                    write_config(self.root, config={"controller": {"claim_grace_seconds": value}})
                )
                self.assertEqual(config.controller.claim_grace_seconds, value)

    def test_refuses_a_claim_grace_outside_the_range(self):
        for value in (59, 1801):
            with self.subTest(value=value):
                path = write_config(
                    self.root, config={"controller": {"claim_grace_seconds": value}}
                )
                with self.assertRaises(ConfigRefusal) as raised:
                    load(path)
                self.assertEqual(raised.exception.reason, "CONFIG_INVALID")
                self.assertEqual(
                    raised.exception.detail,
                    "controller.claim_grace_seconds: must be between 60 and 1800",
                )

    def test_refuses_a_non_integer_claim_grace(self):
        # A float, a quoted string and a boolean are all not integers; a boolean
        # is an int subtype in Python but not an integer in the configuration.
        for value in (300.0, "300", True):
            with self.subTest(value=value):
                path = write_config(
                    self.root, config={"controller": {"claim_grace_seconds": value}}
                )
                with self.assertRaises(ConfigRefusal) as raised:
                    load(path)
                self.assertEqual(raised.exception.reason, "CONFIG_INVALID")
                self.assertEqual(
                    raised.exception.detail,
                    "controller.claim_grace_seconds: must be an integer",
                )

    def test_the_controller_table_still_refuses_an_unknown_key(self):
        # The new key joins the allowed list without turning the check off: a
        # near miss of its name is refused and named.
        path = write_config(self.root, config={"controller": {"claim_grace": 300}})
        with self.assertRaises(ConfigRefusal) as raised:
            load(path)
        self.assertEqual(raised.exception.reason, "CONFIG_INVALID")
        self.assertEqual(raised.exception.detail, "controller: unknown key(s) claim_grace")

    def test_min_queue_wait_defaults_to_off(self):
        self.assertEqual(load(write_config(self.root)).controller.min_queue_wait_seconds, 0)

    def test_accepts_the_min_queue_wait_range(self):
        for value in (0, 1, 300, 3600):
            with self.subTest(value=value):
                config = load(write_config(self.root, config={"controller": {"min_queue_wait_seconds": value}}))
                self.assertEqual(config.controller.min_queue_wait_seconds, value)

    def test_refuses_a_min_queue_wait_that_is_out_of_range_or_not_an_integer(self):
        cases = (
            (-1, "must be between 0 and 3600"),
            (3601, "must be between 0 and 3600"),
            (300.0, "must be an integer"),
            ("300", "must be an integer"),
            (True, "must be an integer"),
        )
        for value, problem in cases:
            with self.subTest(value=value):
                path = write_config(self.root, config={"controller": {"min_queue_wait_seconds": value}})
                with self.assertRaises(ConfigRefusal) as raised:
                    load(path)
                self.assertEqual(raised.exception.reason, "CONFIG_INVALID")
                self.assertEqual(raised.exception.detail, f"controller.min_queue_wait_seconds: {problem}")

    def test_the_controller_table_refuses_a_near_miss_of_the_queue_wait_key(self):
        path = write_config(self.root, config={"controller": {"min_queue_wait": 300}})
        with self.assertRaises(ConfigRefusal) as raised:
            load(path)
        self.assertEqual(raised.exception.reason, "CONFIG_INVALID")
        self.assertEqual(raised.exception.detail, "controller: unknown key(s) min_queue_wait")

    def test_the_ledger_may_not_be_named_like_the_queue_wait_record_while_the_wait_is_set(self):
        ledger = {"state": {"database": "queue-seen.json"}}
        with self.assertRaises(ConfigRefusal) as raised:
            load(write_config(self.root, config={**ledger, "controller": {"min_queue_wait_seconds": 1}}))
        self.assertEqual(raised.exception.reason, "CONFIG_INVALID")
        self.assertIn("state.database: must not be named queue-seen.json", raised.exception.detail)
        # With the wait off the record is never written, so the name stays allowed.
        for controller in ({}, {"min_queue_wait_seconds": 0}):
            with self.subTest(controller=controller):
                config = load(write_config(self.root, config={**ledger, "controller": controller}))
                self.assertEqual(config.state.database.name, "queue-seen.json")

    def test_refuses_zero_instances(self):
        path = write_config(self.root, config={"controller": {"max_instances": 0}})
        with self.assertRaises(ConfigRefusal) as raised:
            load(path)
        self.assertEqual(raised.exception.reason, "CONFIG_INVALID")
        self.assertEqual(raised.exception.detail, "controller.max_instances: must be between 1 and 16")

    def test_refuses_a_fleet_above_the_ceiling(self):
        path = write_config(self.root, config={"controller": {"max_instances": 17}})
        with self.assertRaises(ConfigRefusal) as raised:
            load(path)
        self.assertEqual(raised.exception.reason, "CONFIG_INVALID")
        self.assertEqual(raised.exception.detail, "controller.max_instances: must be between 1 and 16")

    def test_instance_types_are_optional_and_ordered(self):
        config = load(
            write_config(
                self.root,
                config={"aws": {"instance_types": ["m7g.xlarge", "m8g.xlarge"]}},
            )
        )
        self.assertEqual(config.aws.instance_types, ("m7g.xlarge", "m8g.xlarge"))

    def test_absent_instance_types_keep_the_template_type(self):
        config = load(write_config(self.root))
        self.assertEqual(config.aws.instance_types, ())

    def test_refuses_an_empty_instance_type_list(self):
        path = write_config(self.root, config={"aws": {"instance_types": []}})
        with self.assertRaises(ConfigRefusal) as raised:
            load(path)
        self.assertEqual(raised.exception.reason, "INSTANCE_TYPES_INVALID")
        self.assertEqual(
            raised.exception.detail,
            "aws.instance_types: must be a non-empty array of instance type names",
        )

    def test_refuses_a_duplicate_instance_type(self):
        path = write_config(
            self.root, config={"aws": {"instance_types": ["m7g.xlarge", "m7g.xlarge"]}}
        )
        with self.assertRaises(ConfigRefusal) as raised:
            load(path)
        self.assertEqual(raised.exception.reason, "INSTANCE_TYPES_INVALID")
        self.assertEqual(raised.exception.detail, "aws.instance_types[1]: must be unique")

    def test_accepts_hyphenated_instance_type_names(self):
        config = load(
            write_config(
                self.root,
                config={"aws": {"instance_types": ["m7i.metal-24xl", "u-6tb1.112xlarge"]}},
            )
        )
        self.assertEqual(
            config.aws.instance_types, ("m7i.metal-24xl", "u-6tb1.112xlarge")
        )

    def test_refuses_an_instance_type_with_a_trailing_hyphen(self):
        path = write_config(self.root, config={"aws": {"instance_types": ["m7i.metal-"]}})
        with self.assertRaises(ConfigRefusal) as raised:
            load(path)
        self.assertEqual(raised.exception.reason, "INSTANCE_TYPES_INVALID")
        self.assertIn("must be an instance type name", raised.exception.detail)

    def test_refuses_a_malformed_instance_type(self):
        path = write_config(self.root, config={"aws": {"instance_types": ["M7G.XLARGE"]}})
        with self.assertRaises(ConfigRefusal) as raised:
            load(path)
        self.assertEqual(raised.exception.reason, "INSTANCE_TYPES_INVALID")
        self.assertIn("must be an instance type name", raised.exception.detail)

    def test_refuses_more_than_four_instance_types(self):
        path = write_config(
            self.root,
            config={
                "aws": {
                    "instance_types": [
                        "m6g.xlarge",
                        "m7g.xlarge",
                        "m8g.xlarge",
                        "c7g.xlarge",
                        "r7g.xlarge",
                    ]
                }
            },
        )
        with self.assertRaises(ConfigRefusal) as raised:
            load(path)
        self.assertEqual(raised.exception.reason, "INSTANCE_TYPES_INVALID")
        self.assertEqual(
            raised.exception.detail,
            "aws.instance_types: must list at most 4 instance types",
        )

    def test_the_price_preference_is_off_unless_set(self):
        types = {"instance_types": ["m7g.xlarge", "m8g.xlarge"]}
        self.assertEqual(load(write_config(self.root)).aws.prefer_cheaper_by_percent, 0)
        for value in (0, 99):
            with self.subTest(value=value):
                path = write_config(self.root, config={"aws": {**types, "prefer_cheaper_by_percent": value}})
                self.assertEqual(load(path).aws.prefer_cheaper_by_percent, value)
        self.assertEqual(
            load(write_config(self.root, config={"aws": {"prefer_cheaper_by_percent": 0}})).aws.instance_types, ()
        )

    def test_refuses_an_unusable_price_preference(self):
        two = ["m7g.xlarge", "m8g.xlarge"]
        needs = "above 0 needs aws.instance_types with at least two types"
        for aws, problem in (
            ({"instance_types": two, "prefer_cheaper_by_percent": -1}, "must be between 0 and 99"),
            ({"instance_types": two, "prefer_cheaper_by_percent": 100}, "must be between 0 and 99"),
            ({"instance_types": two, "prefer_cheaper_by_percent": 2.5}, "must be an integer"),
            ({"instance_types": two, "prefer_cheaper_by_percent": "5"}, "must be an integer"),
            ({"prefer_cheaper_by_percent": 5}, needs),
            ({"instance_types": ["m7g.xlarge"], "prefer_cheaper_by_percent": 5}, needs),
        ):
            with self.subTest(aws=aws):
                with self.assertRaises(ConfigRefusal) as raised:
                    load(write_config(self.root, config={"aws": aws}))
                self.assertEqual(raised.exception.reason, "CONFIG_INVALID")
                self.assertEqual(raised.exception.detail, f"aws.prefer_cheaper_by_percent: {problem}")

    def test_relative_state_path_resolves_against_config(self):
        config = load(write_config(self.root, config={"state": {"database": "var/state.sqlite3"}}))
        self.assertTrue(str(config.state.database).endswith("var/state.sqlite3"))

    def test_refuses_unknown_keys(self):
        path = write_config(self.root)
        path.write_text(path.read_text() + "\nunexpected = true\n")
        with self.assertRaises(ConfigRefusal) as raised:
            load(path)
        self.assertIn("unknown key", raised.exception.detail)

    def test_the_router_instance_id_is_optional(self):
        self.assertIsNone(load(write_config(self.root)).aws.router_instance_id)
        for value in ("i-0123abcd", "i-0123456789abcdef0"):
            with self.subTest(value):
                path = write_config(self.root, config={"aws": {"router_instance_id": value}})
                self.assertEqual(load(path).aws.router_instance_id, value)

    def test_refuses_a_router_instance_id_that_is_not_an_ec2_instance_id(self):
        for value in ("", "eni-0123456789abcdef0", "i-0123456789", "i-0123456789ABCDEF0", "i-0123abcd\n", 7):
            with self.subTest(value):
                path = write_config(self.root, config={"aws": {"router_instance_id": value}})
                with self.assertRaises(ConfigRefusal) as raised:
                    load(path)
                self.assertEqual(raised.exception.reason, "CONFIG_INVALID")
                self.assertIn("aws.router_instance_id", raised.exception.detail)

    def test_refuses_float_money(self):
        path = write_config(self.root)
        path.write_text(path.read_text().replace('max_spot_price = "0.0400"', "max_spot_price = 0.04"))
        with self.assertRaises(ConfigRefusal) as raised:
            load(path)
        self.assertIn("quoted decimal string", raised.exception.detail)

    def test_refuses_mutable_template_version(self):
        path = write_config(self.root, config={"aws": {"launch_template_version": "$Latest"}})
        with self.assertRaises(ConfigRefusal):
            load(path)

    def test_refuses_plain_text_forgejo_url(self):
        path = write_config(self.root, config={"forgejo": {"base_url": "http://forgejo.example"}})
        with self.assertRaises(ConfigRefusal):
            load(path)

    def test_accepts_ordinary_forgejo_urls(self):
        for url in (
            "https://forgejo.example",
            "https://Forge-1.example.com:8443",
            "https://forge_host:3000/git",
            "https://192.0.2.10/code/forgejo_v17.0~1",
            "https://[2001:db8::10]:8443/git",
        ):
            with self.subTest(url=url):
                path = write_config(self.root, config={"forgejo": {"base_url": url}})
                self.assertEqual(load(path).forgejo.base_url, url)

    def test_refuses_a_forgejo_url_outside_scheme_host_port_and_path(self):
        refused = [f"https://forgejo.example/a{character}b" for character in " \t\n,;&|<>$`\"'\\(){}[]*?!#=%@:+^"]
        refused += [
            "https://",
            "https:///git",
            "https://:443",
            "https://forgejo.example:",
            "https://forgejo.example:port",
            "https://user@forgejo.example",
            "https://forgejo.example?page=1",
            "https://forgejo.example//git",
            "https://forgejo.example/git/",
            "HTTPS://forgejo.example",
        ]
        for url in refused:
            with self.subTest(url=url):
                # The test renderer does not escape, so the TOML string is written here.
                path = write_config(self.root)
                path.write_text(path.read_text().replace('"https://forgejo.example"', json.dumps(url)))
                with self.assertRaises(ConfigRefusal) as raised:
                    load(path)
                self.assertIn("forgejo.base_url", raised.exception.detail)

    def test_values_at_the_bootstrap_limit_fit_the_ec2_user_data_limit(self):
        url = "https://forgejo.example"
        # Three labels and two commas fill what the URL leaves.
        labels = ["a" * 100, "b" * 100, "c" * (MAX_BOOTSTRAP_VALUE_BYTES - len(url) - 202)]
        config = load(write_config(self.root, config={"worker": {"labels": labels}}))
        joined = ",".join(config.worker.labels)
        self.assertEqual(len(config.forgejo.base_url + joined), MAX_BOOTSTRAP_VALUE_BYTES)
        script = (Path(__file__).resolve().parents[1] / "deploy" / "runner" / "bootstrap.sh").read_bytes()
        for placeholder, value in ((b"${FORGEJO_BASE_URL:?}", url), (b"${WORKER_LABELS:?}", joined)):
            self.assertEqual(script.count(placeholder), 1)
            script = script.replace(placeholder, value.encode())
        # EC2 limits user data to 16384 bytes before base64.
        self.assertLessEqual(len(script), 16384)

    def test_refuses_values_above_the_bootstrap_limit(self):
        url = "https://forgejo.example"
        labels = ["a" * 100, "b" * 100, "c" * (MAX_BOOTSTRAP_VALUE_BYTES - len(url) - 201)]
        path = write_config(self.root, config={"worker": {"labels": labels}})
        with self.assertRaises(ConfigRefusal) as raised:
            load(path)
        self.assertIn(f"at most {MAX_BOOTSTRAP_VALUE_BYTES} bytes", raised.exception.detail)

    def test_refuses_unknown_contract(self):
        path = write_config(self.root, config={"forgejo": {"contract": "unknown"}})
        with self.assertRaises(ConfigRefusal):
            load(path)

    def test_refuses_unknown_qualification(self):
        path = write_config(self.root, config={"forgejo": {"qualification": "ready"}})
        with self.assertRaises(ConfigRefusal):
            load(path)

    def test_refuses_availability_zone_outside_region(self):
        path = write_config(self.root, config={"aws": {"availability_zone": "us-east-1a"}})
        with self.assertRaises(ConfigRefusal):
            load(path)

    def test_accepts_a_digest_pinned_docker_label(self):
        label = (
            "docker-build:docker://registry.example/library/node:24-trixie@sha256:"
            "d1ad65ef0c4244223de9fb5fb5752cf756231585484fd1de67e1d66e156ca4c5"
        )
        path = write_config(self.root, config={"worker": {"labels": [label]}})
        self.assertEqual(load(path).worker.labels, (label,))

    def test_enforces_worker_label_length_and_leading_character_bounds(self):
        at_limit = "a" + "b" * 199
        path = write_config(self.root, config={"worker": {"labels": [at_limit]}})
        self.assertEqual(load(path).worker.labels, (at_limit,))

        for bad in ("a" * 201, "@sha256:abcdef", "@docker:host"):
            with self.subTest(label=bad):
                path = write_config(self.root, config={"worker": {"labels": [bad]}})
                with self.assertRaises(ConfigRefusal) as raised:
                    load(path)
                self.assertIn("worker.labels[0]", raised.exception.detail)

    def test_refuses_duplicate_labels(self):
        path = write_config(self.root, config={"worker": {"labels": ["ci-burst:host", "ci-burst:host"]}})
        with self.assertRaises(ConfigRefusal):
            load(path)

    def test_refuses_a_label_that_is_not_plain_text_for_the_worker_bootstrap(self):
        # The labels are filled into a root shell script and joined with commas.
        for character in " \t\n,;&|<>$`\"'\\(){}[]*?!#~=%":
            for label in (f"example{character}:host", f"example:host{character}"):
                with self.subTest(label=label):
                    path = write_config(self.root, config={"worker": {"labels": [label]}})
                    with self.assertRaises(ConfigRefusal):
                        load(path)

    def test_keeps_the_order_of_the_labels(self):
        path = write_config(self.root, config={"worker": {"labels": ["b:host", "a:host"]}})
        self.assertEqual(load(path).worker.labels, ("b:host", "a:host"))

    def test_refuses_missing_required_limit(self):
        path = write_config(self.root)
        text = path.read_text()
        path.write_text(text.replace('allowance = "10.00"\n', ""))
        with self.assertRaises(ConfigRefusal) as raised:
            load(path)
        self.assertIn("budget.allowance", raised.exception.detail)

    def test_incidental_rate_defaults_to_zero(self):
        self.assertEqual(load(write_config(self.root)).budget.incidental_per_hour, 0)

    def test_incidental_rate_is_parsed_in_micros(self):
        path = write_config(self.root, config={"budget": {"incidental_per_hour": "0.005"}})
        self.assertEqual(load(path).budget.incidental_per_hour, 5_000)

    def test_incidental_rate_refuses_a_float(self):
        path = write_config(self.root, config={"budget": {"incidental_per_hour": 0.005}})
        with self.assertRaises(ConfigRefusal) as raised:
            load(path)
        self.assertIn("budget.incidental_per_hour", raised.exception.detail)

    def test_refuses_missing_lifetime(self):
        path = write_config(self.root)
        path.write_text(path.read_text().replace("max_lifetime_seconds = 3600\n", ""))
        with self.assertRaises(ConfigRefusal) as raised:
            load(path)
        self.assertIn("aws.max_lifetime_seconds", raised.exception.detail)

    def test_the_loader_accepts_another_lifetime_and_only_admission_refuses_it(self):
        # reap, status, export and plan must keep working on a file that still holds another value (#138).
        for seconds in (60, 1800, 7200):
            with self.subTest(seconds=seconds):
                config = load(write_config(self.root, config={"aws": {"max_lifetime_seconds": seconds}}))
                self.assertEqual(config.aws.max_lifetime_seconds, seconds)
                with self.assertRaises(ConfigRefusal) as raised:
                    config.require_worker_lifetime()
                self.assertEqual(raised.exception.reason, "WORKER_LIFETIME_MISMATCH")
                self.assertIn(str(WORKER_LIFETIME_SECONDS), raised.exception.detail)
        load(write_config(self.root)).require_worker_lifetime()  # the shipped default is the bootstrap's value

    def test_the_worker_bootstrap_ends_a_job_before_the_lifetime(self):
        bootstrap = (Path(__file__).resolve().parents[1] / "deploy" / "runner" / "bootstrap.sh").read_text()
        shutdown = re.findall(r"systemd-run --on-active=(\d+) --unit=runner-lifetime ", bootstrap)
        job_end = re.findall(r"^JOB_END_UPTIME_SECONDS=(\d+)$", bootstrap, re.MULTILINE)
        kill_after = re.findall(r"timeout --signal=TERM --kill-after=(\d+) ", bootstrap)
        self.assertEqual(shutdown, [str(WORKER_LIFETIME_SECONDS)])
        # The shutdown timer starts after boot, so an uptime below the lifetime comes
        # first. A minute is left for the marker and the clean-up.
        self.assertEqual((len(job_end), len(kill_after)), (1, 1))
        self.assertLessEqual(int(job_end[0]) + int(kill_after[0]) + 60, WORKER_LIFETIME_SECONDS)

    def test_missing_file(self):
        with self.assertRaises(ConfigRefusal) as raised:
            load(self.root / "absent.toml")
        self.assertEqual(raised.exception.reason, "CONFIG_MISSING")

    def test_invalid_toml(self):
        path = self.root / "broken.toml"
        path.write_text("deployment = ")
        with self.assertRaises(ConfigRefusal) as raised:
            load(path)
        self.assertEqual(raised.exception.reason, "CONFIG_INVALID")

    def test_fixtures_only_qualification_refuses_live(self):
        config = load(write_config(self.root, config={"forgejo": {"qualification": "fixtures-only"}}))
        with self.assertRaises(ConfigRefusal) as raised:
            config.require_live_contract()
        self.assertEqual(raised.exception.reason, "FORGEJO_CONTRACT_UNQUALIFIED")

    def test_live_verified_qualification_permits_live(self):
        config = load(write_config(self.root))
        config.require_live_contract()

    def test_the_removed_image_table_is_refused_like_any_unknown_one(self):
        # No compatibility layer: a file that still has the table is not half-read, even when it disables the feature.
        with self.assertRaises(ConfigRefusal) as raised:
            load(write_config(self.root, config={"image": {"enabled": False}}))
        self.assertEqual(raised.exception.reason, "CONFIG_INVALID")
        self.assertIn("unknown key(s) image", raised.exception.detail)


class RegistrationCleanupConfigTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def _load(self, table):
        config = None if table is None else {"registration_cleanup": table}
        return load(write_config(self.root, config=config)).registration_cleanup

    def assertRefused(self, table, fragment):
        with self.assertRaises(ConfigRefusal) as raised:
            self._load(table)
        self.assertEqual(raised.exception.reason, "CONFIG_INVALID")
        self.assertIn(fragment, raised.exception.detail)

    def test_an_absent_table_disables_the_prune(self):
        self.assertIsNone(self._load(None))

    def test_the_defaults_and_the_accepted_range_of_each_key(self):
        settings = self._load({"token_env": "PRUNE_TOKEN"})
        self.assertEqual((settings.token_env, settings.cap, settings.margin_seconds), ("PRUNE_TOKEN", 20, 600))
        for key, low, high in (("cap", 1, 100), ("margin_seconds", 300, 3600)):
            for value in (low, high):
                self.assertEqual(getattr(self._load({"token_env": "PRUNE_TOKEN", key: value}), key), value)
            for value in (low - 1, high + 1, True):
                with self.subTest(key=key, refused=value):
                    self.assertRefused({"token_env": "PRUNE_TOKEN", key: value}, f"registration_cleanup.{key}:")

    def test_the_ledger_may_not_be_named_like_the_prune_state_file_while_the_prune_is_configured(self):
        ledger = {"state": {"database": "registrations.json"}}
        with self.assertRaises(ConfigRefusal) as raised:
            load(write_config(self.root, config={**ledger, "registration_cleanup": {"token_env": "PRUNE_TOKEN"}}))
        self.assertEqual(raised.exception.reason, "CONFIG_INVALID")
        self.assertIn("state.database: must not be named registrations.json", raised.exception.detail)
        # Without the table the prune never writes there, so the name stays allowed.
        self.assertEqual(load(write_config(self.root, config=ledger)).state.database.name, "registrations.json")

    def test_the_token_variable_is_required_named_and_never_the_queue_token(self):
        # The base configuration names CI_BURST_TEST_TOKEN for forgejo.token_env.
        cases = (
            ({}, "registration_cleanup.token_env or registration_cleanup.token_file: exactly one is required"),
            ({"token_env": "lower"}, "registration_cleanup.token_env: must match ENV_NAME"),
            ({"token_env": 5}, "registration_cleanup.token_env: must be a non-empty string"),
            ({"token_file": ""}, "registration_cleanup.token_file: must be a non-empty string"),
            ({"token_env": "CI_BURST_TEST_TOKEN"}, "must differ from forgejo.token_env"),
            ({"token_env": "PRUNE_TOKEN", "surprise": 1}, "registration_cleanup: unknown key(s) surprise"),
        )
        for table, fragment in cases:
            with self.subTest(table=table):
                self.assertRefused(table, fragment)


class WatchTypesConfigTests(unittest.TestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)

    def load(self, **aws):
        return load(write_config(self._directory.name, config={"aws": aws})).aws

    def test_the_defaults_and_the_limits(self):
        absent = self.load(instance_types=["m8g.xlarge"])
        self.assertEqual((absent.watch_instance_types, absent.watch_saving_percent), ((), 5))
        self.assertEqual(self.load(watch_instance_types=[]).watch_instance_types, ())
        names = [f"w{index}.large" for index in range(8)]
        for percent in (1, 99):
            loaded = self.load(instance_types=["m8g.xlarge"], watch_instance_types=names, watch_saving_percent=percent)
            self.assertEqual((loaded.watch_instance_types, loaded.watch_saving_percent), (tuple(names), percent))

    def test_invalid_settings_are_refused(self):
        listed = {"instance_types": ["m8g.xlarge"]}
        watched = listed | {"watch_instance_types": ["m6g.xlarge"]}
        nine = [f"w{index}.large" for index in range(9)]
        cases = (
            ("CONFIG_INVALID", {"watch_instance_types": ["m6g.xlarge"]}),
            ("CONFIG_INVALID", listed | {"watch_instance_types": ["m8g.xlarge"]}),
            ("CONFIG_INVALID", listed | {"watch_saving_percent": 5}),
            ("CONFIG_INVALID", listed | {"watch_instance_types": [], "watch_saving_percent": 5}),
            ("CONFIG_INVALID", watched | {"watch_saving_percent": 0}),
            ("CONFIG_INVALID", watched | {"watch_saving_percent": 100}),
            ("CONFIG_INVALID", watched | {"watch_saving_percent": "5"}),
            ("INSTANCE_TYPES_INVALID", listed | {"watch_instance_types": "m6g.xlarge"}),
            ("INSTANCE_TYPES_INVALID", listed | {"watch_instance_types": ["M6G"]}),
            ("INSTANCE_TYPES_INVALID", listed | {"watch_instance_types": ["m6g.xlarge", "m6g.xlarge"]}),
            ("INSTANCE_TYPES_INVALID", listed | {"watch_instance_types": nine}),
        )
        for reason, aws in cases:
            with self.subTest(aws=aws):
                with self.assertRaises(ConfigRefusal) as raised:
                    self.load(**aws)
                self.assertEqual(raised.exception.reason, reason)
