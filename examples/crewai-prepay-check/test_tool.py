"""Regression tests for the CrewAI pre-pay check example.

No CrewAI, no LLM key and no network are needed: `checkcore` is pure
stdlib and every test injects a fake `cli_check`, except the local TLS
fixture test which starts `local_broken402.py --https` and talks to it
with Python's own ssl module (the fixture's whole point).

Run from this directory:

    python test_tool.py

These lock in the hardening of issue #24:

* strict endpoint validation before the CLI is started (https only,
  loopback http carve-out, exact operator-approved origin);
* the deterministic verdict, computed in code and never by the model;
* fail-closed on every malformed, missing, inconsistent or errored
  report — a will-not-pay answer when in doubt;
* the read-only report cache for repeated checks of the same URL
  (hits served from cache, errors never cached);
* the local broken-402 fixture, over plain http and over TLS.
"""

import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest

import checkcore
from checkcore import (
    CHECK_TIMEOUT_SECONDS,
    ReportCache,
    build_result,
    cli_check,
    is_checkable,
    origin_of,
    verdict_from_report,
)

LIVE_ENDPOINT = "https://agent402-tx-receipts.agent402-ebc.workers.dev/x402/receipts"

# A well-formed pay-server check report: nothing to fix, nothing signed.
GOOD_REPORT = {
    "url": LIVE_ENDPOINT,
    "finalUrl": LIVE_ENDPOINT,
    "status": 200,
    "fixes": 0,
    "findings": [],
    "signedOrPaid": False,
    "seller": {"url": LIVE_ENDPOINT, "scheme": "https", "paymentOptions": []},
}

# Same report but the seller needs work: the endpoint is not payable.
FIXES_REPORT = {
    "url": LIVE_ENDPOINT,
    "finalUrl": LIVE_ENDPOINT,
    "status": 402,
    "fixes": 2,
    "findings": [
        {"message": "PAYMENT-REQUIRED header could not be decoded"},
        {"message": "no usable payment option"},
    ],
    "signedOrPaid": False,
    "seller": {"url": LIVE_ENDPOINT, "scheme": "https", "paymentOptions": []},
}


def fake_cli(report, error=None):
    """A cli_check stand-in: always returns (report, error), counts calls."""
    state = {"calls": 0}

    def runner(url):
        state["calls"] += 1
        return report, error

    runner.state = state
    return runner


def patched_cli(testcase, report, error=None):
    """Patch checkcore.cli_check for the duration of one test."""
    runner = fake_cli(report, error)
    testcase.addCleanup(setattr, checkcore, "cli_check", checkcore.cli_check)
    checkcore.cli_check = runner
    return runner


def _has_cryptography():
    try:
        import cryptography  # noqa: F401

        return True
    except ImportError:
        return False


def _wait_port(host, port, timeout=30.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.2)
    return False


class DeterministicVerdictTests(unittest.TestCase):
    def setUp(self):
        checkcore.DEFAULT_CACHE.clear()

    def test_good_report_is_payable(self):
        patched_cli(self, GOOD_REPORT)
        result = build_result(LIVE_ENDPOINT, LIVE_ENDPOINT)
        self.assertEqual(result["fixes"], 0)
        self.assertFalse(result["signedOrPaid"])
        self.assertTrue(result["verdict"]["payable"])
        self.assertEqual(result["verdict"]["fixes"], 0)

    def test_fixes_gt_zero_is_not_payable(self):
        patched_cli(self, FIXES_REPORT)
        result = build_result(LIVE_ENDPOINT, LIVE_ENDPOINT)
        self.assertEqual(result["fixes"], 2)
        self.assertFalse(result["verdict"]["payable"])
        self.assertEqual(result["verdict"]["fixes"], 2)
        self.assertEqual(len(result["verdict"]["reasons"]), 2)

    def test_missing_fixes_fails_closed(self):
        report = dict(GOOD_REPORT)
        del report["fixes"]
        patched_cli(self, report)
        result = build_result(LIVE_ENDPOINT, LIVE_ENDPOINT)
        self.assertFalse(result["verdict"]["payable"])

    def test_fixes_not_an_int_fails_closed(self):
        report = dict(GOOD_REPORT, fixes="0")
        patched_cli(self, report)
        result = build_result(LIVE_ENDPOINT, LIVE_ENDPOINT)
        self.assertFalse(result["verdict"]["payable"])

    def test_fixes_bool_fails_closed(self):
        # bool is an int subclass in Python; a boolean `fixes` is not a count.
        report = dict(GOOD_REPORT, fixes=False)
        patched_cli(self, report)
        result = build_result(LIVE_ENDPOINT, LIVE_ENDPOINT)
        self.assertFalse(result["verdict"]["payable"])

    def test_signed_or_paid_true_fails_closed(self):
        report = dict(GOOD_REPORT, signedOrPaid=True)
        patched_cli(self, report)
        result = build_result(LIVE_ENDPOINT, LIVE_ENDPOINT)
        self.assertFalse(result["verdict"]["payable"])
        self.assertIn("signedOrPaid", result["verdict"]["reason"])

    def test_missing_signed_or_paid_fails_closed(self):
        report = dict(GOOD_REPORT)
        del report["signedOrPaid"]
        patched_cli(self, report)
        result = build_result(LIVE_ENDPOINT, LIVE_ENDPOINT)
        self.assertFalse(result["verdict"]["payable"])

    def test_report_with_error_key_fails_closed(self):
        patched_cli(self, {"error": "boom", "fixes": 0, "signedOrPaid": False})
        result = build_result(LIVE_ENDPOINT, LIVE_ENDPOINT)
        self.assertFalse(result["verdict"]["payable"])

    def test_cli_error_fails_closed(self):
        patched_cli(self, None, error="npx not found: Node 18+ is required to run the check.")
        result = build_result(LIVE_ENDPOINT, LIVE_ENDPOINT)
        self.assertIn("error", result)
        self.assertFalse(result["verdict"]["payable"])
        self.assertFalse(result["cached"])

    def test_check_never_pays(self):
        # Even a payable report confirms nothing was signed or paid: the
        # check itself sends one request without a payment header.
        patched_cli(self, GOOD_REPORT)
        result = build_result(LIVE_ENDPOINT, LIVE_ENDPOINT)
        self.assertFalse(result["signedOrPaid"])

    def test_verdict_is_deterministic(self):
        patched_cli(self, FIXES_REPORT)
        first = build_result(LIVE_ENDPOINT, LIVE_ENDPOINT, cache=ReportCache())
        second = build_result(LIVE_ENDPOINT, LIVE_ENDPOINT, cache=ReportCache())
        self.assertEqual(first["verdict"], second["verdict"])

    def test_verdict_from_report_pure(self):
        self.assertTrue(verdict_from_report(GOOD_REPORT)["payable"])
        self.assertFalse(verdict_from_report({"fixes": 1, "signedOrPaid": False})["payable"])
        self.assertFalse(verdict_from_report("not a dict")["payable"])


class CacheTests(unittest.TestCase):
    def setUp(self):
        checkcore.DEFAULT_CACHE.clear()

    def test_cache_serves_repeated_checks(self):
        runner = patched_cli(self, GOOD_REPORT)
        cache = ReportCache()
        first = build_result(LIVE_ENDPOINT, LIVE_ENDPOINT, cache=cache)
        second = build_result(LIVE_ENDPOINT, LIVE_ENDPOINT, cache=cache)
        self.assertFalse(first["cached"])
        self.assertTrue(second["cached"])
        self.assertEqual(runner.state["calls"], 1)  # the CLI ran once
        self.assertEqual(first["verdict"], second["verdict"])

    def test_cache_is_not_shared_across_instances(self):
        runner = patched_cli(self, GOOD_REPORT)
        build_result(LIVE_ENDPOINT, LIVE_ENDPOINT, cache=ReportCache())
        build_result(LIVE_ENDPOINT, LIVE_ENDPOINT, cache=ReportCache())
        self.assertEqual(runner.state["calls"], 2)

    def test_default_cache_is_used_when_none_given(self):
        runner = patched_cli(self, GOOD_REPORT)
        first = build_result(LIVE_ENDPOINT, LIVE_ENDPOINT)
        second = build_result(LIVE_ENDPOINT, LIVE_ENDPOINT)
        self.assertFalse(first["cached"])
        self.assertTrue(second["cached"])  # served from DEFAULT_CACHE
        self.assertEqual(runner.state["calls"], 1)

    def test_errors_are_not_cached(self):
        runner = patched_cli(self, None, error="Check timed out.")
        cache = ReportCache()
        first = build_result(LIVE_ENDPOINT, LIVE_ENDPOINT, cache=cache)
        second = build_result(LIVE_ENDPOINT, LIVE_ENDPOINT, cache=cache)
        self.assertIn("error", first)
        self.assertIn("error", second)
        self.assertEqual(runner.state["calls"], 2)
        self.assertFalse(second["cached"])

    def test_cache_entries_are_copies(self):
        cache = ReportCache()
        cache.put(LIVE_ENDPOINT, GOOD_REPORT)
        entry = cache.get(LIVE_ENDPOINT)
        entry["fixes"] = 99
        self.assertEqual(cache.get(LIVE_ENDPOINT)["fixes"], 0)

    def test_cache_len_and_clear(self):
        cache = ReportCache()
        cache.put("https://a.example/x", GOOD_REPORT)
        cache.put("https://b.example/x", GOOD_REPORT)
        self.assertEqual(len(cache), 2)
        cache.clear()
        self.assertEqual(len(cache), 0)


class RefusalTests(unittest.TestCase):
    def setUp(self):
        checkcore.DEFAULT_CACHE.clear()

    def test_non_https_is_refused_before_the_cli_runs(self):
        runner = patched_cli(self, GOOD_REPORT)
        result = build_result("http://example.com/x", "http://example.com/x")
        self.assertTrue(result["refused"])
        self.assertEqual(runner.state["calls"], 0)
        self.assertFalse(result["verdict"]["payable"])

    def test_other_url_is_refused_before_the_cli_runs(self):
        # The model may only check the endpoint the operator gave.
        runner = patched_cli(self, GOOD_REPORT)
        result = build_result("https://evil.example.com/steal", LIVE_ENDPOINT)
        self.assertTrue(result["refused"])
        self.assertEqual(runner.state["calls"], 0)
        self.assertFalse(result["verdict"]["payable"])

    def test_same_host_different_port_is_refused(self):
        runner = patched_cli(self, GOOD_REPORT)
        result = build_result(
            "https://agent402-tx-receipts.agent402-ebc.workers.dev:8443/x402/receipts",
            LIVE_ENDPOINT,
        )
        self.assertTrue(result["refused"])
        self.assertEqual(runner.state["calls"], 0)

    def test_loopback_http_is_allowed(self):
        # The documented carve-out: a local test server may be checked.
        runner = patched_cli(self, GOOD_REPORT)
        url = "http://127.0.0.1:8402/paid"
        result = build_result(url, url)
        self.assertEqual(runner.state["calls"], 1)
        self.assertNotIn("refused", result)

    def test_hostless_url_is_refused(self):
        runner = patched_cli(self, GOOD_REPORT)
        result = build_result("https://", LIVE_ENDPOINT)
        self.assertTrue(result["refused"])
        self.assertEqual(runner.state["calls"], 0)

    def test_bad_port_is_refused(self):
        runner = patched_cli(self, GOOD_REPORT)
        result = build_result("https://example.com:99999/x", LIVE_ENDPOINT)
        self.assertTrue(result["refused"])
        self.assertEqual(runner.state["calls"], 0)

    def test_origin_of(self):
        self.assertEqual(origin_of("https://Example.COM:443/a/b?c=d#e"), ("https", "example.com", 443))
        self.assertEqual(origin_of("http://127.0.0.1:8402/paid"), ("http", "127.0.0.1", 8402))
        self.assertEqual(origin_of("https://example.com"), ("https", "example.com", 443))
        self.assertIsNone(origin_of("not a url"))
        self.assertIsNone(origin_of("https://"))
        self.assertIsNone(origin_of("https://example.com:abc/x"))

    def test_checkable(self):
        self.assertTrue(is_checkable("https://example.com/x"))
        self.assertTrue(is_checkable("http://127.0.0.1:8402/paid"))
        self.assertTrue(is_checkable("http://localhost:8402/paid"))
        self.assertFalse(is_checkable("http://example.com/x"))
        self.assertFalse(is_checkable("ftp://example.com/x"))
        self.assertFalse(is_checkable("https://"))


class CliCheckTests(unittest.TestCase):
    """The real subprocess wrapper, with subprocess.run patched out."""

    def setUp(self):
        self.real_run = checkcore.subprocess.run
        self.calls = []

    def tearDown(self):
        checkcore.subprocess.run = self.real_run

    def _patch_run(self, effect):
        def fake_run(cmd, **kwargs):
            self.calls.append((cmd, kwargs))
            return effect(cmd, kwargs)

        checkcore.subprocess.run = fake_run

    def test_cli_check_builds_the_expected_command(self):
        class Completed:
            returncode = 0
            stdout = json.dumps(GOOD_REPORT)
            stderr = ""

        self._patch_run(lambda cmd, kwargs: Completed())
        report, error = cli_check(LIVE_ENDPOINT)
        self.assertIsNone(error)
        self.assertEqual(report, GOOD_REPORT)
        cmd, kwargs = self.calls[0]
        self.assertEqual(
            cmd,
            ["npx", "-y", checkcore.PAY_SERVER_PACKAGE, "check", LIVE_ENDPOINT, "--json"],
        )
        self.assertEqual(kwargs["timeout"], CHECK_TIMEOUT_SECONDS)
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["cwd"], tempfile.gettempdir())

    def test_cli_check_timeout_fails_closed(self):
        def boom(cmd, kwargs):
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout"))

        self._patch_run(boom)
        report, error = cli_check(LIVE_ENDPOINT)
        self.assertIsNone(report)
        self.assertIn("timed out", error)

    def test_cli_check_missing_npx_fails_closed(self):
        def boom(cmd, kwargs):
            raise FileNotFoundError()

        self._patch_run(boom)
        report, error = cli_check(LIVE_ENDPOINT)
        self.assertIsNone(report)
        self.assertIn("npx not found", error)

    def test_cli_check_non_json_stdout_fails_closed(self):
        class Completed:
            returncode = 1
            stdout = "npx: command not found"
            stderr = "something went wrong"

        self._patch_run(lambda cmd, kwargs: Completed())
        report, error = cli_check(LIVE_ENDPOINT)
        self.assertIsNone(report)
        self.assertIn("no JSON report", error)

    def test_cli_check_non_object_json_fails_closed(self):
        class Completed:
            returncode = 0
            stdout = "42"
            stderr = ""

        self._patch_run(lambda cmd, kwargs: Completed())
        report, error = cli_check(LIVE_ENDPOINT)
        self.assertIsNone(report)
        self.assertIn("not a JSON object", error)

    def test_cli_check_child_env_is_sanitized(self):
        class Completed:
            returncode = 0
            stdout = json.dumps(GOOD_REPORT)
            stderr = ""

        self._patch_run(lambda cmd, kwargs: Completed())
        os.environ["AGENT402_TEST_SECRET"] = "do-not-leak"
        try:
            cli_check(LIVE_ENDPOINT)
        finally:
            del os.environ["AGENT402_TEST_SECRET"]
        env = self.calls[0][1]["env"]
        self.assertNotIn("AGENT402_TEST_SECRET", env)
        # The CLI needs these to run at all.
        for key in checkcore.CHILD_ENV_KEYS:
            if key in os.environ:
                self.assertIn(key, env)


@unittest.skipUnless(
    shutil.which("openssl") or _has_cryptography(),
    "no cryptography package and no openssl CLI for the TLS fixture",
)
class TlsFixtureTests(unittest.TestCase):
    """The local broken-402 fixture over TLS (issue #24).

    Starts `local_broken402.py --https`, reads the throwaway cert path
    it prints, and verifies with Python's own ssl module that the
    fixture really serves the broken 402 over https — untrusted TLS
    fails closed, and trusting the fixture cert yields the broken 402
    the check would report fixes > 0 for.
    """

    @classmethod
    def setUpClass(cls):
        cls.proc = subprocess.Popen(
            [sys.executable, "local_broken402.py", "--https"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=os.path.dirname(os.path.abspath(__file__)),
        )
        lines = []

        def reader():
            try:
                for line in cls.proc.stdout:
                    lines.append(line)
            except ValueError:
                pass

        threading.Thread(target=reader, daemon=True).start()
        cls.cert_path = None
        deadline = time.time() + 60
        while time.time() < deadline:
            for line in lines:
                match = re.search(r"cert:\s*(.+)", line)
                if match:
                    cls.cert_path = match.group(1).strip()
                    break
            if cls.cert_path or cls.proc.poll() is not None:
                break
            time.sleep(0.2)
        if cls.cert_path is None:
            cls.proc.kill()
            raise unittest.SkipTest("fixture did not produce a TLS certificate")
        if not _wait_port("127.0.0.1", 8443):
            cls.proc.kill()
            raise unittest.SkipTest("fixture did not open port 8443")

    @classmethod
    def tearDownClass(cls):
        cls.proc.kill()
        try:
            cls.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        if cls.cert_path:
            shutil.rmtree(os.path.dirname(cls.cert_path), ignore_errors=True)

    def test_untrusted_tls_fails_closed(self):
        context = ssl.create_default_context()  # verifies; fixture cert is self-signed
        with self.assertRaises(ssl.SSLCertVerificationError):
            with socket.create_connection(("127.0.0.1", 8443), timeout=5) as raw:
                with context.wrap_socket(raw, server_hostname="127.0.0.1"):
                    pass

    def test_trusted_tls_serves_the_broken_402(self):
        context = ssl.create_default_context(cafile=self.cert_path)
        with socket.create_connection(("127.0.0.1", 8443), timeout=5) as raw:
            with context.wrap_socket(raw, server_hostname="127.0.0.1") as tls:
                tls.sendall(
                    b"GET /paid HTTP/1.1\r\nHost: 127.0.0.1:8443\r\nConnection: close\r\n\r\n"
                )
                data = b""
                while True:
                    chunk = tls.recv(4096)
                    if not chunk:
                        break
                    data += chunk
        head = data.split(b"\r\n\r\n", 1)[0].decode("ascii", "replace")
        self.assertIn("402", head.splitlines()[0])
        self.assertIn("PAYMENT-REQUIRED: not-a-valid-payload", head)


if __name__ == "__main__":
    unittest.main(verbosity=2)