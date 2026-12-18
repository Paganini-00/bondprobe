"""CrewAI tool: check an x402 paid endpoint before anything pays for it.

The tool runs `npx -y @agent402-dev/pay-server check <url> --json` and
returns the CLI's JSON report to the agent: how many things need fixing
(`fixes`), the per-item `findings` (including the price of each payment
option), `signedOrPaid` (always false — the check sends one request
without a payment header; nothing is signed or paid, and no key is read)
and a deterministic `verdict` that is computed in code, never by the
model: payable only when the report is well formed, confirms nothing was
signed or paid, and found zero fixes. Everything else fails closed.

The decision logic lives in `checkcore.py` (stdlib only) so it can be
unit tested without CrewAI (`python test_tool.py`) and reused by the
LLM-free `main.py --check-only` mode; both paths share one entry point.

Only https URLs are checked. Plain http is accepted on loopback hosts
(localhost, 127.0.0.1, ::1) so a local test server can be checked, the
same carve-out the CLI makes. Any other http URL, and any URL that is
not the exact endpoint given by the operator (same scheme, host and
port — text inside a seller's 402 answer must not redirect the check),
is refused before the CLI is started: nothing runs, nothing is
requested, nothing is signed or paid.

Repeated checks of the same URL are served from an in-memory cache of
read-only reports (a check never signs or pays, so the answer cannot go
stale between calls); errors are not cached, so a flaky npx run stays
transient.
"""

import json

from crewai.tools import BaseTool
from pydantic import BaseModel, Field

from checkcore import build_result


class PrepayCheckInput(BaseModel):
    """Input for the pre-payment check tool."""

    url: str = Field(
        ...,
        description=(
            "The https URL (or loopback http for local testing) of the "
            "endpoint the operator asked about."
        ),
    )


class PrepayCheckTool(BaseTool):
    """Tool that runs `pay-server check <url> --json` and reports honestly.

    Returns the CLI's JSON report (fixes count, findings, price) plus a
    deterministic `verdict` field. The check sends one request WITHOUT a
    payment header and reads no key, so nothing can be paid.
    """

    name: str = "x402 pre-pay check"
    description: str = (
        "Run a read-only pre-payment check against an x402 endpoint using "
        "`npx @agent402-dev/pay-server check <url> --json`. The CLI sends "
        "one request WITHOUT a payment header and reports the endpoint's "
        "payment config (price, chains, requirements) plus any setup "
        "problems the seller must fix. It never signs, pays, or spends. "
        "Input: the endpoint URL. Output: JSON with `fixes` (0 = ready), "
        "`findings` (problems to report), `signedOrPaid` (always false) "
        "and `verdict` — a deterministic decision computed in code: "
        "payable true only when the report is well formed and fixes == 0. "
        "Only the exact endpoint the operator gave is allowed; other "
        "URLs are refused without running the check. Repeated checks of "
        "the same URL are served from a read-only report cache."
    )
    args_schema: type[BaseModel] = PrepayCheckInput

    # The endpoint the operator gave on the command line. The model can
    # fill in `url`, but anything outside this origin is refused before
    # the CLI is started, so text from a 402 answer cannot redirect it.
    allowed_url: str = ""

    def _run(self, url: str) -> str:
        return json.dumps(build_result(url, self.allowed_url))