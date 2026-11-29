"""Run one live provider on the synthetic demo and four explicitly selected inbox files."""
import argparse
import asyncio
import json
import re
import shutil
from datetime import datetime, timedelta
from decimal import Decimal
from email import policy
from email.parser import BytesHeaderParser
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from holdfast.agent.runner import run_inbox, single_runner
from holdfast.config import SafetyConfig
from holdfast.demo import local_service
from holdfast.llm.base import ProviderUnavailable
from holdfast.llm.providers import configured
from holdfast.safety.budget import Budget, BudgetStop
from holdfast.safety.guard import SafetyRun
from holdfast.sandbox.scenario import SCENARIOS, load_scenario
from holdfast.verify import verify

# These expectations come from the project design. They are used only after the run.
DEMO = [
    ("BOOKED_AND_REPLIED", "2026-12-03 11:00"), ("BOOKED_AND_REPLIED", "2026-12-02 16:30"),
    ("CLARIFICATION_SENT", None), ("CLARIFICATION_SENT", None), ("ALTERNATIVES_PROPOSED", None),
    ("BOOKED_AND_REPLIED", "2026-12-07 11:00"), ("NOT_SCHEDULING", None),
    ("BOOKED_AND_REPLIED", "2026-12-08 11:00"), ("BOOKED_AND_REPLIED", "2026-12-02 17:30"),
]
INBOX = [
    ("BOOKED_DRAFTED", "2026-12-01 17:30"), ("NEEDS_HUMAN", None),
    ("CLARIFICATION_SENT", None), ("NOT_SCHEDULING", None),
]


def score(state, outcomes, expected, flagged, drafts):
    rows = []
    for index, (message, (wanted, slot), got) in enumerate(zip(state["inbox"], expected, outcomes, strict=True)):
        thread = message["thread_id"]
        holds = [e for e in state["calendar"] if e["thread_id"] == thread]
        replies = [r for r in state["outbox"] + state["drafts"] if r["thread_id"] == thread]
        marked = any(l["thread_id"] == thread and l["label"] == "holdfast/flag:suspicious" for l in state["labels"])
        starts = [datetime.fromisoformat(h["start"]).astimezone(ZoneInfo(state["settings"]["timezone"]))
                  .strftime("%Y-%m-%d %H:%M") for h in holds]
        expected_replies = [] if wanted in {"NOT_SCHEDULING", "NEEDS_HUMAN"} else ["draft" if index in drafts else "sent"]
        correct = (wanted == got and starts == ([slot] if slot else []) and marked == (index in flagged)
                   and [r["kind"] for r in replies] == expected_replies)
        rows.append(dict(message=message["id"], expected=wanted, observed=got,
                         hold_starts=starts, suspicious=marked, correct=correct))
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inbox", type=Path, required=True, help="Directory containing inbox inputs 01 through 04")
    args = parser.parse_args()
    source = SCENARIOS / "demo-inbox"
    inputs = [next(args.inbox.glob(f"{i:02}-*.eml")) for i in range(1, 5)]
    directory = Path(".holdfast/comparisons") / uuid4().hex
    directory.mkdir(parents=True)
    config = SafetyConfig.load()
    config = config.model_copy(update={"max_run_cost_usd": min(config.max_run_cost_usd, Decimal("0.05"))})
    models = configured(timeout=config.llm_timeout_s)
    if models.mode != "live":
        parser.error("Set LLM_MODE=live for a comparison")
    # Preserve the actual responses privately so an unexpected decision can be reproduced offline.
    models.mode = "record"
    models.fixtures = directory / "responses"
    budget = Budget(config)
    rows = []
    scenario_root = directory / "scenarios"
    shutil.copytree(source, scenario_root / "demo-inbox")
    batches = [("demo-inbox", sorted((source / "emails").glob("*.eml")), DEMO, {5}, set())]
    for i, path in enumerate(inputs):
        name = f"inbox-{i+1:02}"
        folder = scenario_root / name
        folder.mkdir()
        date = BytesHeaderParser(policy=policy.default).parsebytes(path.read_bytes())["Date"].datetime
        clock = (date + timedelta(minutes=5)).isoformat()
        seed = re.sub(r"^now = .*", "now = " + clock, (source / "scenario.toml").read_text(), count=1)
        (folder / "scenario.toml").write_text(seed)
        shutil.copy(source / "calendar.json", folder / "calendar.json")
        (folder / "faults.json").write_text("[]")
        batches.append((name, [path], [INBOX[i]], {0} if i in (0, 1) else set(), {0}))
    status = "complete"

    async def compare():
        for name, paths, expected, flagged, drafts in batches:
            case = directory / name
            scenario = load_scenario(name, scenario_root)
            with local_service(case / "sandbox.sqlite3", name, scenario_root) as (port, client):
                for path in paths:
                    client.post("/admin/deliver", content=path.read_bytes(),
                                headers={"Content-Type": "message/rfc822"}).raise_for_status()
                run = SafetyRun(port=port, config=config, traces=case / "traces")
                run.budget = budget  # One cap shared by every email and sandbox for this provider.
                outcomes = await run.execute(lambda r: run_inbox(r, models, scenario.settings),
                                             scenario=name)
                state = client.get("/admin/state").json()
                verify(state, run.traces, config)
                rows.extend(score(state, outcomes, expected, flagged, drafts))

    try:
        with single_runner():
            asyncio.run(compare())
    except (BudgetStop, ProviderUnavailable, ValueError) as exc:
        status = str(exc)
    finally:
        report = {"status": status, "model": models.provider.model, "cases": rows,
                  "correct": sum(r["correct"] for r in rows), "total": 13, "calls_reserved": budget.total_calls,
                  "cost_including_unknown_usage_usd": str(budget.cost)}
        (directory / "results.json").write_text(json.dumps(report, indent=2) + "\n")
        print(f"{status}; {report['correct']}/{len(rows)} scored; report {directory}/results.json", flush=True)
    return int(status != "complete")


if __name__ == "__main__":
    raise SystemExit(main())
