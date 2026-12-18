"""Deterministic pre-pay check logic — no CrewAI, no LLM, stdlib only.

Split out of ``tool.py`` so the parts that decide *whether to pay* can be
unit tested anywhere (``python test_tool.py``), with or without CrewAI
installed, and so ``main.py --check-only`` can run the whole flow without
an LLM key. Both the CrewAI tool and ``--check-only`` go through the
single entry point :func:`build_result`, so the two paths cannot drift.

Fail-closed rule: an endpoint is payable only when the CLI produced a
well-formed report that confirms nothing was signed or paid and found
zero fixes. Everything else — a missing npx, a timeout, a non-JSON
answer, a report with malformed fields, detected fixes — is a refusal.
No ambiguity, and no LLM in the loop.
"""

import json
import os
import subprocess
import tempfile
from urllib.parse import urlparse

# Exact version: a later release is not run until this line is changed on purpose
PAY_SERVER_PACKAGE = "@agent402-dev/pay-server@0.15.6"
# Only what npx needs to run; LLM provider keys and other secrets stay out of the child process
CHILD_ENV_KEYS = ("PATH", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR",
                  # proxies, private registries and private CAs keep working
                  "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy",
                  "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE")
CHILD_ENV_PREFIXES = ("npm_config_", "NPM_CONFIG_")
# Hosts the check itself allows plain http for (local testing), the same
# carve-out the CLI makes.
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
CHECK_TIMEOUT_SECONDS = 120

_DEFAULT_PORTS = {"https": 443, "http": 80}


def origin_of(url):
    """(scheme, host, port) of *url*, or None when it is malformed.

    A bad port (``:99999``, ``:abc``) or a missing scheme/host yields
    None so callers can refuse before anything is started.
    """
    try:
        parsed = urlparse(url)
        port = parsed.port or _DEFAULT_PORTS.get(parsed.scheme)
    except ValueError:
        return None
    if not parsed.scheme or not parsed.hostname or port is None:
        return None
    return (parsed.scheme, parsed.hostname.lower(), port)


def is_checkable(url):
    """https anywhere; http only on loopback (the CLI's own carve-out)."""
    parsed = urlparse(url)
    if parsed.scheme == "https" and parsed.hostname:
        return True
    return parsed.scheme == "http" and (parsed.hostname or "") in LOOPBACK_HOSTS


def cli_check(url):
    """Run the pinned CLI read-only against *url*.

    Returns ``(report, error)``: exactly one is not None. *report* is the
    parsed JSON object when the CLI produced one; *error* is a human
    readable reason when it did not (npx missing, timeout, no JSON).
    The check sends one request without a payment header: it never signs
    or pays, so repeating it is safe — see :class:`ReportCache`.
    """
    try:
        proc = subprocess.run(
            ["npx", "-y", PAY_SERVER_PACKAGE, "check", url, "--json"],
            capture_output=True,
            text=True,
            timeout=CHECK_TIMEOUT_SECONDS,
            # The check is non-interactive: never let the child wait on stdin.
            stdin=subprocess.DEVNULL,
            # Run npx from a neutral directory: inside an npm
            # workspaces repo, npx would resolve the package to the
            # local workspace instead of the published one.
            cwd=tempfile.gettempdir(),
            env={k: v for k, v in os.environ.items()
                 if k in CHILD_ENV_KEYS or k.startswith(CHILD_ENV_PREFIXES)},
        )
    except FileNotFoundError:
        return None, "npx not found: Node 18+ is required to run the check."
    except subprocess.TimeoutExpired:
        return None, f"Check timed out after {CHECK_TIMEOUT_SECONDS}s."
    except OSError as exc:
        return None, f"Could not run the check CLI: {exc}"
    # Exit code 1 from the CLI means "fixes found"; the JSON report is
    # still on stdout and is the result the caller needs.
    try:
        report = json.loads(proc.stdout)
    except ValueError:
        detail = (proc.stderr or "").strip().splitlines()
        tail = detail[-1][:200] if detail else "no output"
        return None, f"The check produced no JSON report (exit {proc.returncode}: {tail})."
    if not isinstance(report, dict):
        return None, "The check report is not a JSON object."
    return report, None


def verdict_from_report(report):
    """Deterministic payable / will-not-pay verdict for a CLI report.

    Fail closed: a report is payable only when it is a JSON object,
    carries no error, confirms ``signedOrPaid`` is false, and found
    zero fixes. Every other shape — missing or non-integer ``fixes``,
    a truthy ``signedOrPaid``, detected fixes — is a refusal with the
    reasons quoted from the findings.
    """
    if not isinstance(report, dict):
        return {"payable": False, "reason": "The report is not a JSON object.", "fixes": None}
    if report.get("error"):
        return {"payable": False, "reason": str(report["error"]), "fixes": None}
    fixes = report.get("fixes")
    if isinstance(fixes, bool) or not isinstance(fixes, int):
        return {"payable": False, "reason": "The report has no integer `fixes` field.", "fixes": None}
    if report.get("signedOrPaid") is not False:
        return {"payable": False, "reason": "The report does not confirm signedOrPaid is false.", "fixes": fixes}
    if fixes != 0:
        reasons = []
        for finding in report.get("findings") or []:
            if isinstance(finding, dict):
                message = finding.get("message") or finding.get("code")
                if message:
                    reasons.append(str(message))
        return {"payable": False, "reason": "The check found fixes.", "fixes": fixes, "reasons": reasons[:10]}
    return {"payable": True, "reason": "The check found no fixes.", "fixes": 0}


def refusal(url, reason):
    """A deterministic refusal issued before the CLI ever starts."""
    return {
        "url": url,
        "refused": True,
        "reason": reason,
        "verdict": {"payable": False, "reason": reason, "fixes": None},
    }


class ReportCache:
    """In-memory cache of read-only CLI reports, keyed by exact URL.

    A check never signs or pays, so re-running it for the same URL only
    burns time and rate limit; a cached entry answers identically without
    touching the network. Only well-formed reports are cached — errors
    stay transient, so one flaky npx run does not become sticky.
    """

    def __init__(self):
        self._store = {}

    def get(self, url):
        entry = self._store.get(url)
        return None if entry is None else dict(entry)

    def put(self, url, report):
        entry = dict(report)
        entry["verdict"] = verdict_from_report(report)
        self._store[url] = entry
        return dict(entry)

    def clear(self):
        self._store.clear()

    def __len__(self):
        return len(self._store)


DEFAULT_CACHE = ReportCache()

_ORIGIN_REFUSAL = (
    "This tool only checks the endpoint the operator gave "
    "(same scheme, host and port). The check was not started; "
    "nothing was requested, signed or paid."
)
_SCHEME_REFUSAL = (
    "Only https URLs are checked (http is allowed on loopback "
    "for local testing). The check was not started; "
    "nothing was requested, signed or paid."
)


def build_result(url, allowed_url, cache=None, use_cache=True):
    """The single entry point: validate, check (or cache-hit), verdict.

    Used by both the CrewAI tool (``tool.py``) and the LLM-free
    ``main.py --check-only`` mode, so both share one deterministic
    behaviour. *allowed_url* is the origin binding: any URL that is not
    the same (scheme, host, port) as the operator-provided endpoint is
    refused before the CLI starts — text from a seller's 402 answer
    cannot steer the check somewhere else.
    """
    if not allowed_url or origin_of(url) is None or origin_of(url) != origin_of(allowed_url):
        return refusal(url, _ORIGIN_REFUSAL)
    if not is_checkable(url):
        return refusal(url, _SCHEME_REFUSAL)
    if use_cache and cache is None:
        cache = DEFAULT_CACHE
    if cache is not None:
        hit = cache.get(url)
        if hit is not None:
            hit["cached"] = True
            return hit
    report, error = cli_check(url)
    if error is not None:
        return {
            "url": url,
            "cached": False,
            "error": error,
            "verdict": {"payable": False, "reason": error, "fixes": None},
        }
    result = dict(report)
    result["cached"] = False
    result["verdict"] = verdict_from_report(report)
    if cache is not None:
        cache.put(url, report)
    return result