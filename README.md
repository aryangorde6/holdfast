# Holdfast

Holdfast turns a scheduling email into a private calendar hold and a reply to the original sender. It checks the local calendar, reads the hold back and sends the confirmation to a SQLite outbox.

## Run the scheduling demo

With Python 3.11 or newer, run these commands from the checkout.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m holdfast demo
python -m holdfast verify
```

The demo delivers nine synthetic emails to a loopback HTTP service, prints each outcome and checks the audit trace against the final SQLite calendar and outbox. With the default settings it produces five verified holds and eight replies. Two replies ask for clarification, one offers two available times, and the newsletter gets a label only. Each completed full demo can be run again with a fresh calendar. An interrupted demo keeps its database for recovery.

Run `python -m holdfast demo --scenario happy` twice to check redelivery. The first run books 3 December 2026 at 11:00–11:45 IST. The second prints `SKIPPED_DUPLICATE`. This scenario retains its database in `.holdfast/demo/happy/`. Standalone `verify` checks the latest demo.

Mock mode costs $0 and needs no keys. It replays recorded extractions for all nine emails and recorded confirmations for exact-time bookings. The inbox, free/busy check, decisions, calendar writes, verification and outbox run locally on every fresh booking. A missing recording sends the message to human review.

## Live model settings

Install `requirements-live.txt` in the same environment to enable the two optional adapters. Set `LLM_MODE=live` in the ignored `.env`. For `LLM_PROVIDER=bedrock`, set `BEDROCK_MODEL_ID` to the inference profile ID and use an AWS profile with model invocation access. The region defaults to `us-east-1`. For `LLM_PROVIDER=secondary`, set `SECONDARY_MODEL` and `SECONDARY_API_KEY`. Put the active model’s rates in `INPUT_USD_PER_MILLION` and `OUTPUT_USD_PER_MILLION`. The default projected usage cap is $0.05 per run.

Live mode sends synthetic scheduling text to the selected provider. Compose receives only the verified interval. `LLM_MODE=record` also saves responses for future offline runs under `fixtures/llm/`. Reserve this mode for synthetic mail. For a time chosen from a window or calendar invite, the agent formats the verified interval directly. It checks single-event invites against the email body, asks about ambiguous dates or zones, and proposes two free times when all offered slots are busy. A reschedule on a completed thread needs human review.

## Run the sandbox

From the repository root, with Python 3.11 or newer, use a virtual environment.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m holdfast sandbox
```

In a second terminal, activate the same environment and load the nine synthetic messages.

```sh
python -m holdfast deliver scenarios/demo-inbox
```

Use `python -m holdfast run --once` to process one batch or `python -m holdfast run` to poll. Use `python -m holdfast verify --port 8025` to check this service and its traces. Run one scheduling process per workspace.

The sandbox listens on `127.0.0.1:8025`. Open `http://127.0.0.1:8025/admin/state` to inspect the inbox, calendar, drafts and outbox. The clock starts at 09:00 IST on 1 December 2026 and stays frozen. Restarting preserves the SQLite database in `.holdfast/`. Repeating delivery skips existing message IDs.

Run `python -m pytest -q` for the acceptance tests, including the real HTTP timeout after a calendar write. This sandbox runs offline after setup and costs $0 per run.

## Reproduce a failure

- `python -m holdfast demo --scenario lie` simulates a calendar that reports success and stores nothing. The agent sends no reply and records `NEEDS_HUMAN`.
- `python -m holdfast demo --scenario http_429` waits for the provider’s retry interval and finishes one booking.
- `python -m holdfast demo --scenario timeout-after-write` recovers the committed hold by key after the client times out.
- `python -m holdfast demo --scenario kill-mid-write` delays the first hold write. From another terminal, run `python -m holdfast kill` during the pending write, then `python -m holdfast resume` and repeat the same demo command to finish the booking.

The individual email scenarios also include `busy-first`, `missing-zone`, `weekday-mismatch`, `all-busy`, `hidden-html`, `newsletter` and `uk-window`. Run `python -m pytest -q tests/scenarios` to exercise them and the negative control that disables reconciliation for one test.

## Safety controls

The agent's tool client restricts calls to the sandbox mail, calendar and clock endpoints. With the default `SEND_MODE=allowlist`, replies can go to the original sender at `example.test` or a subdomain. A confirmation also requires a matching calendar read-back. A blocked send becomes a local draft. Set `SEND_MODE=draft` in `.env` to draft every reply.

Run these commands from the same working directory as the agent.

- `python -m holdfast kill` sets the persistent stop flag. A running pipeline cancels its in-flight request.
- `python -m holdfast resume` clears the flag for a fresh run and records who cleared it. After a resume, the client looks up existing holds and replies before writing.
- `python -m holdfast audit check traces/<run_id>.jsonl` checks a completed trace for broken links, altered records and a missing end record.

`python -m pytest -q tests/test_safety.py` exercises these controls against the local service with synthetic messages and test model callbacks. The guard reserves the projected token cost before calling a model. If a call times out with unknown usage, its reservation still counts against the run budget.
