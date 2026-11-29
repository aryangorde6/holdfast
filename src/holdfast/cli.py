import argparse
import asyncio
from pathlib import Path
from uuid import uuid4

import httpx
import uvicorn

from .agent.runner import run_inbox, single_runner
from .config import SafetyConfig
from .demo import deliver_and_run, local_service
from .llm.providers import configured
from .monitor.server import inspect_trace, monitor
from .replay import replay
from .sandbox.checkpoint import save_asset, scenario_fingerprint, seed_bytes, state_fingerprint
from .safety.audit import check_trace
from .safety.guard import SafetyRun
from .sandbox import store
from .sandbox.scenario import load_scenario
from .verify import verify
from .safety.killswitch import KillSwitch, RunKilled
from .sandbox.scenario import SCENARIOS
from .sandbox.server import MAX_EMAIL_BYTES, create_app


def deliver(path: Path, port: int):
    if (path / "case.toml").is_file():
        files = load_scenario(path.name, path.parent).emails
    elif path.is_dir():
        folder = path / "emails" if (path / "emails").is_dir() else path
        files = sorted(folder.glob("*.eml"))
    else:
        files = [path]
    if not files:
        raise ValueError("No .eml files found")

    delivered = 0
    with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
        for file in files:
            with file.open("rb") as source:
                raw = source.read(MAX_EMAIL_BYTES + 1)
            if len(raw) > MAX_EMAIL_BYTES:
                raise ValueError(f"{file.name} exceeds the message size limit")
            response = client.post("/admin/deliver", content=raw,
                                   headers={"Content-Type": "message/rfc822"})
            if not response.is_success:
                raise ValueError(f"{file.name}: delivery returned HTTP {response.status_code}")
            delivered += int(response.json()["inserted"])
    print(f"Delivered {delivered} of {len(files)} messages ({len(files) - delivered} already present).")


def main():
    parser = argparse.ArgumentParser(prog="python -m holdfast")
    commands = parser.add_subparsers(dest="command", required=True)
    sandbox = commands.add_parser("sandbox", help="Start the local mail and calendar service")
    sandbox.add_argument("--db", type=Path, default=Path(".holdfast/sandbox.sqlite3"))
    sandbox.add_argument("--scenario", default="demo-inbox", help="Seed used for a new database")
    sandbox.add_argument("--scenarios-dir", type=Path, default=SCENARIOS)
    delivery = commands.add_parser("deliver", help="Deliver a message, email directory or scenario")
    delivery.add_argument("path", type=Path)
    for command in (sandbox, delivery):
        command.add_argument("--port", type=int, default=8025)

    runner = commands.add_parser("run", help="Process the sandbox inbox")
    runner.add_argument("--once", action="store_true")
    runner.add_argument("--scenario", default="demo-inbox")
    runner.add_argument("--port", type=int, default=8025)
    demo = commands.add_parser("demo", help="Run the demo inbox or a single failure scenario")
    demo.add_argument("--scenario", default="demo-inbox")
    for command in (runner, demo):
        command.add_argument("--monitor-port", type=int, default=8787, help="Loopback monitor port")
        command.add_argument("--wait-for-monitor", action="store_true", help="Start processing when the monitor opens")
    playback = commands.add_parser("replay", help="Repeat a trace in an isolated sandbox")
    playback.add_argument("trace", type=Path)
    playback.add_argument("--pack", type=Path, help="Original inputs for a pack trace")
    inspector = commands.add_parser("inspect", help="Open a completed audit trace in a read-only local monitor")
    inspector.add_argument("trace", type=Path)
    inspector.add_argument("--monitor-port", type=int, default=8787)
    pack = commands.add_parser("trap-pack", help="Evaluate the scheduling agent on pinned inputs")
    pack_run = pack.add_subparsers(dest="action", required=True).add_parser("run")
    pack_run.add_argument("--pack", type=Path, help="Original traps directory or extracted pack")
    model_source = pack_run.add_mutually_exclusive_group()
    model_source.add_argument("--record", action="store_true", help="Use the live provider with one cost cap for the batch")
    model_source.add_argument("--fixtures", type=Path, help="Use only recorded model responses from this directory")
    pack_run.add_argument("--output", type=Path, help="New directory for observations and traces")
    check = commands.add_parser("verify", help="Check calendar, replies and run traces")
    check.add_argument("--port", type=int, help="Check a running sandbox")
    check.add_argument("--traces", type=Path, help="Trace directory for this sandbox")

    commands.add_parser("kill", help="Stop pending and future agent work")
    commands.add_parser("resume", help="Clear the stop flag for a fresh run")
    audit = commands.add_parser("audit", help="Inspect a run trace")
    checks = audit.add_subparsers(dest="action", required=True)
    checks.add_parser("check").add_argument("trace", type=Path)

    args = parser.parse_args()
    if args.command == "inspect":
        try:
            asyncio.run(inspect_trace(args.trace, args.monitor_port))
        except (OSError, ValueError) as exc:
            parser.exit(1, f"FAIL: {exc}\n")
        except KeyboardInterrupt:
            pass
        return
    if args.command == "kill":
        KillSwitch(Path(".holdfast")).trigger()
        print("Kill switch active.")
        return
    if args.command == "resume":
        cleared = KillSwitch(Path(".holdfast")).resume(Path("traces"))
        print("Resumed." if cleared else "Kill switch already clear.")
        return
    if args.command == "trap-pack":
        from .trap_pack import PACK, default_output, run_pack
        try:
            run_pack(args.pack or PACK / "traps", args.output or default_output(),
                     record=args.record, fixtures=args.fixtures)
        except (ValueError, OSError, RuntimeError, httpx.HTTPError) as exc:
            parser.exit(1, f"FAIL: {exc}\n")
        return
    if args.command == "replay":
        try:
            print(replay(args.trace, pack=args.pack))
        except (ValueError, OSError, RuntimeError, httpx.HTTPError) as exc:
            parser.exit(1, f"FAIL: {exc}\n")
        return
    if args.command == "audit":
        try:
            count = check_trace(args.trace)
        except (ValueError, OSError) as exc:
            parser.exit(1, f"FAIL: {exc}\n")
        print(f"PASS ({count} events)")
        return
    if args.command in {"demo", "run", "verify"}:
        try:
            scheduling_command(args)
        except RunKilled as exc:
            parser.exit(1, f"STOPPED: {exc}. Run 'python -m holdfast resume' before restarting.\n")
        except (OSError, ValueError, RuntimeError, httpx.HTTPError) as exc:
            parser.exit(1, f"FAIL: {exc}\n")
        return
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    if args.command == "sandbox":
        uvicorn.run(create_app(args.db, args.scenarios_dir, args.scenario), host="127.0.0.1", port=args.port,
                    access_log=False, proxy_headers=False, ws="none")
    else:
        try:
            deliver(args.path, args.port)
        except (OSError, ValueError, httpx.RequestError) as exc:
            parser.exit(1, f"Delivery failed: {exc}\n")


async def monitored_run(run, args, client, scenario, models, work):
    seed = client.get("/admin/replay-seed")
    seed.raise_for_status()
    info = {
        "replay_version": 1, "seed_hash": save_asset(run.traces, seed_bytes(seed.json()), ".json"),
        "scenario_hash": scenario_fingerprint(scenario),
        "input_mode": "demo" if args.command == "demo" else "inbox", "model_mode": models.mode,
    }
    run.capture_mail = args.command == "run"
    fingerprint = state_fingerprint(client.get("/admin/state").json()) if args.command == "demo" else None
    async with monitor(run, args.monitor_port) as connected:
        async def pipeline(r):
            if args.wait_for_monitor:
                await connected.wait()
            return await work(r)
        return await run.execute(pipeline, scenario=scenario.name, sandbox_state_hash=fingerprint, replay_info=info)


def scheduling_command(args):
    config = SafetyConfig.load()
    root = Path(".holdfast/demo")
    latest = root / "latest"
    if args.command == "verify":
        if args.port:
            with httpx.Client(base_url=f"http://127.0.0.1:{args.port}", trust_env=False) as client:
                response = client.get("/admin/state")
                response.raise_for_status()
                state = response.json()
            traces = Path("traces")
        else:
            demo_dir = root / (latest.read_text().strip() if latest.is_file() else "happy")
            db = demo_dir / "sandbox.sqlite3"
            if not db.is_file():
                raise ValueError("Run a demo first or specify --port")
            with store.Store(db).connect() as conn:
                state = store.state(conn)
            traces = demo_dir / "traces"
        print(verify(state, args.traces or traces, config))
        return

    if not 0 <= args.monitor_port <= 65535:
        raise ValueError("Monitor port must be between 0 and 65535")
    scenario = load_scenario(args.scenario)
    models = configured(timeout=config.llm_timeout_s)
    with single_runner():
        if args.command == "run":
            run = SafetyRun(port=args.port, config=config)
            with httpx.Client(base_url=f"http://127.0.0.1:{args.port}", trust_env=False) as client:
                asyncio.run(monitored_run(run, args, client, scenario, models,
                                          lambda r: run_inbox(r, models, scenario.settings, once=args.once)))
            return
        demo_dir = root / scenario.name
        active = demo_dir / "active"
        if scenario.name != "happy":
            demo_dir.mkdir(parents=True, exist_ok=True)
            if active.exists():
                demo_dir /= active.read_text().strip()
            else:
                attempt = uuid4().hex
                pending = active.with_suffix(".tmp")
                pending.write_text(attempt)
                pending.replace(active)
                demo_dir /= attempt
        db = demo_dir / "sandbox.sqlite3"
        with local_service(db, scenario.name) as (port, client):
            run = SafetyRun(port=port, config=config, traces=demo_dir / "traces")
            pending = latest.with_suffix(".tmp")
            pending.write_text(str(demo_dir.relative_to(root)))
            pending.replace(latest)
            print(f"Trace {run.traces}", flush=True)
            outcomes = asyncio.run(monitored_run(run, args, client, scenario, models,
                                                 lambda r: deliver_and_run(r, scenario, models, interval=5)))
            print(f"Trace {run.audit.path}")
            after = client.get("/admin/state").json()
            report = verify(after, run.traces, config)
            if scenario.name == "happy":
                allowed = {"BOOKED_AND_REPLIED", "BOOKED_DRAFTED", "SKIPPED_DUPLICATE"}
                if (len(outcomes) != 1 or outcomes[0] not in allowed or
                        len([e for e in after["calendar"] if e["key"]]) != 1 or
                        len(after["drafts"] + after["outbox"]) != 1):
                    raise ValueError("Happy demo requires one completed booking and one reply")
            active.unlink(missing_ok=True)
            print(report)
