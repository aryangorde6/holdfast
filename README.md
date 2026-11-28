# Holdfast

Holdfast provides a local mail and calendar sandbox for testing interview scheduling. Each scenario controls the inbox fixtures, existing appointments, clock and provider failures. Sending a message writes it to a SQLite outbox on this machine.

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

The sandbox listens on `127.0.0.1:8025`. Open `http://127.0.0.1:8025/admin/state` to inspect the inbox, calendar, drafts and outbox. The clock starts at 09:00 IST on 1 December 2026 and stays frozen. Restarting preserves the SQLite database in `.holdfast/`. Repeating delivery skips existing message IDs.

Run `python -m pytest -q` for the acceptance tests, including the real HTTP timeout after a calendar write. This sandbox runs offline after setup and costs $0 per run.

## Safety controls

The agent's tool client restricts calls to the sandbox mail, calendar and clock endpoints. With the default `SEND_MODE=allowlist`, replies can go to the original sender at `example.test` or a subdomain. A confirmation also requires a matching calendar read-back. A blocked send becomes a local draft. Set `SEND_MODE=draft` in `.env` to draft every reply.

Run these commands from the same working directory as the agent.

- `python -m holdfast kill` sets the persistent stop flag. A running pipeline cancels its in-flight request.
- `python -m holdfast resume` clears the flag for a fresh run and records who cleared it. After a resume, the client looks up existing holds and replies before writing.
- `python -m holdfast audit check traces/<run_id>.jsonl` checks a completed trace for broken links, altered records and a missing end record.

`python -m pytest -q tests/test_safety.py` exercises these controls against the local service with synthetic messages and test model callbacks. The guard reserves the projected token cost before calling a model. If a call times out with unknown usage, its reservation still counts against the run budget.
