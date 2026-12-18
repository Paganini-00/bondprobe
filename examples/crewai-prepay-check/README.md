# CrewAI pre-pay check example

A small, runnable example that lets a CrewAI agent check an x402 paid
endpoint **before** anything pays for it. The agent has one tool — the
pre-pay check — and no wallet and no way to pay. Whether the endpoint is
payable is decided by code, not by the model: the tool returns a
deterministic `verdict` that is `payable: true` only when the check
report is well formed, confirms nothing was signed or paid, and found
zero fixes. Everything else fails closed — a will-not-pay answer when in
doubt.

Nothing is paid by this example: the check sends one request without a
payment header, signs nothing, and reads no key.

## What the tool does

`tool.py` defines `PrepayCheckTool`, a CrewAI custom tool that runs

```sh
npx -y @agent402-dev/pay-server check <url> --json
```

and returns the CLI's JSON report to the agent:

- `fixes` — how many things about the endpoint's 402 answer need fixing.
- `findings` — one entry per check (`level`, `code`, `message`),
  including the price of each payment option (for example
  "Solana mainnet, 0.05 USDC").
- `signedOrPaid` — always `false` for a check.
- `verdict` — computed in code (`checkcore.py`), never by the model:
  `payable` is true only when the report is well formed, confirms
  nothing was signed or paid, and `fixes` is 0. Malformed reports,
  missing fields, timeouts and errors all fail closed.

Only https URLs are checked. Plain http is accepted on loopback
(localhost, 127.0.0.1, ::1) so the local test server below can be used —
the same carve-out the CLI itself makes. Any other http URL, and any
URL that is not the exact endpoint given by the operator (same scheme,
host and port — text inside a seller's 402 answer cannot redirect the
check), is refused by the tool before the CLI is even started.

Repeated checks of the same URL are served from an in-memory cache of
read-only reports; errors are not cached, so a flaky run stays
transient.

## Install

Needs Python 3.10+ and Node 18+ (for `npx`).

```sh
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
```

CrewAI needs an LLM key in the environment (for example
`OPENAI_API_KEY`). The model defaults to `gpt-4o-mini`; set
`CREWAI_MODEL` to use another model (anything CrewAI/LiteLLM accepts,
for example `ollama/llama3.2:3b` for a local model).

## Run

Against a live x402 endpoint (one of the toolkit developer's services,
0.05 USDC per request — the check itself pays nothing):

```sh
python main.py https://agent402-tx-receipts.agent402-ebc.workers.dev/x402/receipts
```

The agent's answer reports the price and `fixes: 0`.

Against a local server that answers a broken 402:

```sh
python local_broken402.py          # serves http://127.0.0.1:8402/paid
python main.py http://127.0.0.1:8402/paid
```

The check reports `fixes: 1` (the `PAYMENT-REQUIRED` header cannot be
decoded) and the agent says it will not pay.

The same fixture over TLS:

```sh
python local_broken402.py --https  # also serves https://127.0.0.1:8443/paid
```

It prints the path of a throwaway self-signed certificate it generates
in a temp dir (never in the repo). Point the check CLI at it with
`NODE_EXTRA_CA_CERTS` to make it trust the fixture and parse the broken
402 (`fixes > 0`); without it the check fails closed on TLS
verification. Either way the answer is will-not-pay:

```sh
NODE_EXTRA_CA_CERTS=<printed cert path> python main.py --check-only https://127.0.0.1:8443/paid
```

## Check-only mode (no LLM key)

The deterministic check is also available without CrewAI or any LLM
key — same refusal rules, cache and code-computed `verdict`:

```sh
python main.py --check-only <url>
```

It prints the report JSON and exits 0 when the endpoint is payable
(`fixes: 0`), 1 otherwise. The decision logic lives in `checkcore.py`
(stdlib only), so the agent tool and this mode cannot drift apart.

## Tests

```sh
python test_tool.py
```

34 regression tests, no CrewAI, no LLM key, no network: strict endpoint
validation, the deterministic verdict, fail-closed on malformed or
errored reports, the report cache, and the local broken-402 fixture
over plain http and TLS.

## Files

- `tool.py` — the CrewAI custom tool (thin wrapper over `checkcore`).
- `checkcore.py` — the decision logic (stdlib only): URL validation,
  the CLI subprocess, the report cache and the deterministic verdict.
- `main.py` — one agent, one task: check a URL from the command line
  and report price, fixes and verdict; `--check-only` runs the same
  logic without CrewAI or an LLM key.
- `local_broken402.py` — a server answering a broken 402 over plain
  http and (with `--https`) over TLS, for the will-not-pay case.
- `test_tool.py` — regression tests (`python test_tool.py`).
- `requirements.txt` — pinned versions.

## Versions used to run this example

- Python 3.12.3, crewai 1.15.50 (see `requirements.txt`)
- Node v24.22.1, `@agent402-dev/pay-server` 0.15.6 (exact version in `tool.py`, fetched by `npx`; the CLI gets only the environment npx needs)
- The tool checks only the origin given on the command line (scheme, host and port)
- On Windows run it under WSL: the tool starts `npx` without a shell, and Windows only has `npx.cmd`
- Model: see the pull request description for the model the runs were
  made with.
