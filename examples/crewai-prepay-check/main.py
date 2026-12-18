"""Run one CrewAI agent that checks an x402 endpoint before paying it.

Usage:
    python main.py https://<a live x402 endpoint>
    python main.py http://127.0.0.1:8402/paid   # with local_broken402.py
    python main.py --check-only <url>           # same check, no LLM key needed

The agent has only the pre-pay check tool. It has no wallet and no way
to pay: it reports the price and the check findings, and it will not
pay — and says so — whenever the check reports fixes > 0.

Needs an LLM key for CrewAI in the environment (for example
OPENAI_API_KEY). The model defaults to gpt-4o-mini; set CREWAI_MODEL
to use another one.

--check-only runs the identical deterministic check (same refusal
rules, cache and code-computed `verdict`) without CrewAI and without
any LLM key: it prints the report JSON and exits 0 when the endpoint
is payable (fixes == 0), 1 otherwise.
"""

import json
import os
import sys

MODEL = os.environ.get("CREWAI_MODEL", "gpt-4o-mini")


def check_only(url: str) -> int:
    """Deterministic verdict with no LLM: run the check, print the report.

    Same code path as the CrewAI tool (checkcore.build_result), so the
    refusal rules, cache and verdict are identical. No CrewAI import
    happens here, so this runs without an LLM key. Exit code 0 when the
    endpoint is payable (fixes == 0), 1 otherwise.
    """
    from checkcore import build_result

    # The CLI argument IS the operator-approved endpoint: the same origin
    # binding as agent mode, bound to itself.
    result = build_result(url, url)
    print(json.dumps(result, indent=2))
    return 0 if result.get("verdict", {}).get("payable") else 1


def agent_mode(url: str) -> int:
    from crewai import Agent, Crew, Task

    from tool import PrepayCheckTool

    checker = Agent(
        role="x402 payment preflight checker",
        goal=(
            "Check a paid endpoint with the x402 pre-pay check tool before "
            "any payment is considered, and report the price and the "
            "verdict. Never pay, and never recommend paying, when the "
            "check reports fixes > 0."
        ),
        backstory=(
            "You are a buyer's agent with a strict rule: no endpoint gets "
            "paid until the pre-pay check comes back clean. You have no "
            "wallet and no payment tool — checking and reporting is all "
            "you do. One request without a payment header is all the "
            "check sends; nothing is signed or paid."
        ),
        tools=[PrepayCheckTool(allowed_url=url)],
        llm=MODEL,
        verbose=True,
    )

    task = Task(
        description=(
            f"Run the x402 pre-pay check on {url} and report the result.\n"
            "Your report must state:\n"
            "1. The price of each payment option the check found "
            "(from the findings; say if none was found).\n"
            "2. The value of `fixes`.\n"
            "3. The verdict: the tool's `verdict` field is the "
            "deterministic decision computed in code — payable true means "
            "the endpoint is payable as listed; payable false (fixes > 0, "
            "a refusal, or an error) means you will not pay, and you must "
            "list the reasons from the findings or `verdict.reasons`."
        ),
        expected_output=(
            "A short report with the price(s), the fixes count, and a "
            "clear payable / will-not-pay verdict with reasons."
        ),
        agent=checker,
    )

    result = Crew(agents=[checker], tasks=[task]).kickoff()
    print(result)
    return 0


def main() -> int:
    args = sys.argv[1:]
    if args and args[0] == "--check-only":
        if len(args) != 2:
            print(__doc__)
            return 2
        return check_only(args[1])
    if len(args) != 1:
        print(__doc__)
        return 2
    return agent_mode(args[0])


if __name__ == "__main__":
    raise SystemExit(main())
