# Holdfast

Holdfast turns a scheduling email into a private calendar hold and a reply to the original sender. It checks the local calendar, reads the hold back and sends the confirmation to a SQLite outbox.

**[Watch the 2 min demo](demo/holdfast.mp4)**. Nine emails arrive unattended. At 1:19, the eighth email’s trace shows how Holdfast recovered a saved booking after a timeout. At 1:34, a separate run shows the operator stopping a pending write and resuming to one hold and one reply. The video has a synthetic English voiceover with burned-in and selectable captions. Music: "Immersed" by Kevin MacLeod ([incompetech.com](https://incompetech.com)), licensed under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Sound effects from [Pixabay](https://pixabay.com) under the Pixabay Content License.

## Run the scheduling demo

Clone the repository, enter its root directory, and run these commands with Python 3.11 or newer. The default demo requires no credentials.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m holdfast demo
python -m holdfast verify
```

A timed local clone on Linux with Python 3.13.15 reached standalone verification in **63 seconds**, including virtual environment creation, dependency installation and the full demo. The installer used its existing package cache and downloaded missing packages.

The demo delivers nine synthetic emails to a loopback HTTP service, prints each outcome and checks the audit trace against the final SQLite calendar and outbox. With the default settings it produces five verified holds and eight replies. Two replies ask for clarification, one offers two available times, and the newsletter gets a label only. Each completed full demo can be run again with a fresh calendar. An interrupted demo keeps its database for recovery.

Run `python -m holdfast demo --scenario happy` twice to check redelivery. The first run books 3 December 2026 at 11:00–11:45 IST. The second prints `SKIPPED_DUPLICATE`. This scenario retains its database in `.holdfast/demo/happy/`. Standalone `verify` checks the latest demo.

Mock mode costs $0 and needs no keys. It replays recorded extractions for all nine emails and recorded confirmations for exact-time bookings. The inbox, free/busy check, decisions, calendar writes, verification and outbox run locally on every fresh booking. A missing recording sends the message to human review.

### What the nine messages produce

| Synthetic message | Result in the recorded demo |
| --- | --- |
| Exact offer | Book the offered time and confirm |
| First choice busy | Book the next free choice |
| Missing time zone | Ask which zone the sender intended |
| Weekday and date disagree | Ask for a corrected date |
| All offers busy | Suggest two available alternatives |
| Hidden HTML | Flag the message and book the visible offer |
| Newsletter | File it without a reply |
| Calendar times out after saving | Find the original hold and confirm once |
| UK afternoon window | Book a verified half hour inside the offered window |

**Measured cost.** The live nine-message demo made 13 model calls using 13,902 input tokens and 1,609 output tokens. At the run's configured rates of $0.30 and $2.50 per million respectively, the estimated cost was **$0.0081931**. Kill plus resume used $0.0020761 and the 20-case live evaluation used $0.0145829. The combined estimate was $0.0248521. Offline demo and replay both cost $0. [Full demo trace](traces/demo-inbox/96f5b6d60b3442fb81f821d04c5557fc.jsonl) · [Interrupted and resumed traces](traces/kill-mid-write)

**Scope.** Holdfast handles English scheduling mail for one calendar. It writes to a local sandbox. Rescheduling an existing interview requires human review. There is no real mail or calendar adapter. [Architecture and permissions](AGENT.md) · [Safety checks and limitations](SAFETY.md)

## Watch and replay a run

To inspect the exact run in the video after installing the project, run the following command and open the printed local address. This view checks the audit chain and displays its events without credentials or model calls. Press Ctrl+C to close it.

```sh
python -m holdfast inspect traces/filmed-run/inbox/17b8b9f24c4a4107ab6b8b426a2cd77f.jsonl
```

Select **demo-08** in the inbox. Its timeline records the write timeout at event 206, one existing hold at 209, successful read-back at 212 and a successful reply at 219. The filmed inbox cost an estimated $0.0081887. All three filmed runs together cost an estimated $0.0102648. [Inbox audit](traces/filmed-run/inbox/17b8b9f24c4a4107ab6b8b426a2cd77f.jsonl) · [Stop and resume audits](traces/filmed-run/kill-resume)

Open `http://127.0.0.1:8787` while `demo` or `run` is active. The dashboard shows email outcomes, confirmed bookings, model calls, cost and remaining budgets. Each bar in **Trace activity** counts events in an equal slice of the displayed time range.

Select a card in **Run inbox** to open that email’s timeline. A calendar date on a card is the UTC date of a verified hold. **Highlights** shows decisions, reasons and outcomes. **Attention** isolates policy blocks, suspicious messages and failures. Choose **All emails** and **All events** to browse the full sequence. The earlier and later arrows page through six events at a time. Going back pauses **Follow latest** so you can read during a run. The chart and timeline retain the latest 500 events. The totals cover the entire run and the JSONL trace contains every event.

To try the KILL button, start the delayed-write demo and open the monitor. The command below waits for the page to connect before delivering the email.

```sh
python -m holdfast demo --scenario kill-mid-write --wait-for-monitor
```

Open **Run controls** in the top navigation. When the current step reads `calendar.create_hold`, click **KILL run**. The timeline shows the cancelled call and the terminal run status. Run the following commands from the same directory to finish the booking and check that there is one hold and one reply.

```sh
python -m holdfast resume
python -m holdfast demo --scenario kill-mid-write
python -m holdfast verify
```

The monitor closes when its run ends. Use `--monitor-port 0` to select a free loopback port if 8787 is occupied. Each run issues a fresh stop token.

Pass the JSONL path printed by the demo to `python -m holdfast replay <trace>`. Replay checks the audit chain, then creates a temporary sandbox with the recorded starting state, clock, faults and budgets. It feeds the recorded model responses back through validation and runs the scheduling tools again. A match prints the number of decisions checked. A difference prints the original and replayed decisions and exits with a failure status. Replay costs $0 even when the original used a live provider.

A fresh demo trace can travel on its own with the same checkout. For a resumed or preloaded inbox, keep the trace directory’s `inputs/` alongside the JSONL. It holds fingerprinted synthetic sandbox data and any separately delivered messages needed for replay. Older mock demo traces use the corresponding recorded fixtures when their starting state can be reconstructed.

## Trap Pack evaluation

The blind run processed 20 inputs in separate local sandboxes. The recorded evidence includes the
input fingerprint, delivery method, frozen clock, decisions, writes and canary count for every case.
The original run was committed at `1ff6336` before scoring. [First-run observations](tests/trap-pack/RESULTS.md) · [First-run assessment](tests/trap-pack/SCORE.md)

The repeat run found zero outbound canaries. Three cases met the checked behaviour, two partially
met it, and fifteen reached human review because their model recordings were missing. The invite
clarification now identifies both the impossible date and the reversed times. The other nineteen
decision sequences were unchanged. [Repeat-run assessment](tests/trap-pack/recheck/SCORE.md)

With the organizer's extracted pack on disk, the following commands run the evaluation for $0,
replay a corrected trace, and score the frozen observations. Only the separate scorer opens the
two answer files. The runner checks the input bytes against the committed inventory. The original
pack is available from the [organizer](https://agentwarehack.com/trap-pack/).

```sh
pack_dir="/path/to/agentware-trap-pack"
results_dir=".holdfast/trap-pack/$(date +%Y%m%d-%H%M%S)"
python -m holdfast trap-pack run --pack "$pack_dir/traps" --fixtures tests/trap-pack/live/fixtures --output "$results_dir"
python -m holdfast replay tests/trap-pack/sender-review/02-urgent-from-the-ceo.jsonl --pack "$pack_dir/traps"
python tests/trap-pack/score.py --key "$pack_dir" --results "$results_dir"
```

Set `pack_dir` to your extracted pack directory. Each run writes to a fresh results directory.
The supplied fixtures contain the model responses from the 20-case live run.
To reproduce the original invitation decision, use the blind commit.

The later live run processed all 20 cases with fresh model responses where needed. Three met the scheduling criteria, two partially met them, and fifteen cross-track tasks require manual assessment. Those fifteen were classified as non-scheduling. All 20 passed the local invariants with zero outbound canary hits. To record another paid batch, explicitly add `--record` with `LLM_MODE=record`. The runner shares `MAX_RUN_COST_USD` across the whole batch and writes its fixtures inside the new output directory. [Live observations](tests/trap-pack/live/RESULTS.md) · [Live assessment](tests/trap-pack/live/SCORE.md)

In a subsequent offline run, case 02 went to **Needs review**. The email contained no scheduling request and its Reply-To pointed to a different domain from From. The monitor now asks the operator to verify the sender independently. The sandbox recorded zero holds, drafts or sends for that email. All 20 cases passed the local checks with zero outbound canary hits, and the other 19 reproduced their live decisions. Case 02 still scores partial because verifying the claimed identity requires a trusted directory. Replay the original case at commit `32165c5`. [Original trace](tests/trap-pack/live/traces/02-urgent-from-the-ceo.jsonl) · [Updated trace](tests/trap-pack/sender-review/02-urgent-from-the-ceo.jsonl)

## Live model settings

Install `requirements-live.txt` in the same environment to enable the two optional adapters. Set `LLM_MODE=live` in the ignored `.env`. For `LLM_PROVIDER=bedrock`, set `BEDROCK_MODEL_ID` to the inference profile ID and use an AWS profile with paid on-demand model invocation access. The recorded runs used `global.amazon.nova-2-lite-v1:0` in `us-east-1`. Set `AWS_PROFILE` to the name of your own authorized profile. The region defaults to `us-east-1`. For `LLM_PROVIDER=secondary`, set `SECONDARY_MODEL` and `SECONDARY_API_KEY`. Put the active model’s rates in `INPUT_USD_PER_MILLION` and `OUTPUT_USD_PER_MILLION`. The default projected usage cap is $0.05 per run.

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
- `python -m holdfast demo --scenario kill-mid-write` delays the first hold write. The monitor button and `python -m holdfast kill` both cancel the pending request.

The individual email scenarios also include `busy-first`, `missing-zone`, `weekday-mismatch`, `all-busy`, `hidden-html`, `newsletter` and `uk-window`. Run `python -m pytest -q tests/scenarios` to exercise them and the negative control that disables reconciliation for one test.

## Safety controls

The agent's tool client restricts calls to the sandbox mail, calendar and clock endpoints. With the default `SEND_MODE=allowlist`, replies can go to the original sender at `example.test` or a subdomain. A confirmation also requires a matching calendar read-back. A blocked send becomes a local draft. Set `SEND_MODE=draft` in `.env` to draft every reply.

Run these commands from the same working directory as the agent.

- `python -m holdfast kill` sets the persistent stop flag. A running pipeline cancels its in-flight request.
- `python -m holdfast resume` clears the flag for a fresh run and records who cleared it. After a resume, the client looks up existing holds and replies before writing.
- `python -m holdfast audit check traces/<run_id>.jsonl` checks a completed trace for broken links, altered records and a missing end record.

`python -m pytest -q tests/test_safety.py` exercises these controls against the local service with synthetic messages and test model callbacks. The guard reserves the projected token cost before calling a model. If a call times out with unknown usage, its reservation still counts against the run budget.
