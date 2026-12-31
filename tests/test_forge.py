import re
import tempfile
import unittest
from pathlib import Path

from ci_burst import forge, forgejo
from ci_burst.config import load
from ci_burst.errors import ObservationRefusal

from support import write_config

URL = "https://forge.example/api"


class FakeResponse:
    def __init__(self, status=200, body=b"[]", headers=None, length=None):
        self.status = status
        self.body = body
        self.headers = headers or {}
        self.length = length

    def read(self, limit):
        return self.body[:limit]

    def __enter__(self):
        return self

    def __exit__(self, *arguments):
        return False


def transport(response, **keywords):
    built = forge.UrllibTransport(timeout_seconds=1, max_response_bytes=16, **keywords)
    built._open = lambda request: response
    return built


class TransportTests(unittest.TestCase):
    def test_header_names_are_lower_case_and_get_returns_the_body_alone(self):
        built = transport(FakeResponse(headers={"X-Total-Count": "3", "Link": "<next>"}))
        self.assertEqual(built.get_with_headers(URL, {}), (b"[]", {"x-total-count": "3", "link": "<next>"}))
        self.assertEqual(built.get(URL, {}), b"[]")

    def test_the_bound_and_a_short_body_are_refused_with_the_prefix(self):
        cases = {
            "RESPONSE_TOO_LARGE": FakeResponse(body=b"x" * 32),
            "UNEXPECTED_STATUS": FakeResponse(status=503),
            "RESPONSE_TRUNCATED": FakeResponse(length=10),
        }
        for prefix, keywords in (("FORGEJO", {}), ("GITLAB", {"reason_prefix": "GITLAB"})):
            for suffix, response in cases.items():
                with self.subTest(prefix=prefix, suffix=suffix):
                    with self.assertRaises(ObservationRefusal) as raised:
                        transport(response, **keywords).get(URL, {})
                    self.assertEqual(raised.exception.reason, f"{prefix}_{suffix}")

    def test_a_redirect_and_a_rejected_url_are_refused_with_the_prefix(self):
        for prefix, keywords in (("FORGEJO", {}), ("GITLAB", {"reason_prefix": "GITLAB"})):
            with self.subTest(prefix=prefix):
                with self.assertRaises(ObservationRefusal) as raised:
                    forge._RefuseRedirects(**keywords).redirect_request(None, None, 302, "Found", {}, URL)
                self.assertEqual(raised.exception.reason, f"{prefix}_REDIRECT_REFUSED")
                with self.assertRaises(ObservationRefusal) as raised:
                    transport(FakeResponse(), **keywords).get("no-scheme", {})
                self.assertEqual(raised.exception.reason, f"{prefix}_UNAVAILABLE")

    def test_forgejo_names_every_code_that_the_transport_builds(self):
        source = Path(forge.__file__).read_text(encoding="utf-8")
        built = re.findall(r'f"\{(?:self\._prefix|reason_prefix)\}_([A-Z_]+)"', source)
        self.assertEqual({f"FORGEJO_{suffix}" for suffix in built}, set(forgejo.TRANSPORT_REFUSALS))


class ObserverForTests(unittest.TestCase):
    def test_the_configured_forge_is_forgejo(self):
        with tempfile.TemporaryDirectory() as directory:
            config = load(write_config(Path(directory)))
        self.assertIsInstance(forge.observer_for(config), forgejo.ForgejoObserver)
        self.assertEqual(config.forge_timeout_seconds, config.forgejo.timeout_seconds)


if __name__ == "__main__":
    unittest.main()
