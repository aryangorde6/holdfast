import argparse
from pathlib import Path

import httpx
import uvicorn

from .safety.audit import check_trace
from .safety.killswitch import KillSwitch
from .sandbox.scenario import SCENARIOS
from .sandbox.server import MAX_EMAIL_BYTES, create_app


def deliver(path: Path, port: int):
    if path.is_dir():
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

    commands.add_parser("kill", help="Stop pending and future agent work")
    commands.add_parser("resume", help="Clear the stop flag for a fresh run")
    audit = commands.add_parser("audit", help="Inspect a run trace")
    checks = audit.add_subparsers(dest="action", required=True)
    checks.add_parser("check").add_argument("trace", type=Path)

    args = parser.parse_args()
    if args.command == "kill":
        KillSwitch(Path(".holdfast")).trigger()
        print("Kill switch active.")
        return
    if args.command == "resume":
        cleared = KillSwitch(Path(".holdfast")).resume(Path("traces"))
        print("Resumed." if cleared else "Kill switch already clear.")
        return
    if args.command == "audit":
        try:
            count = check_trace(args.trace)
        except (ValueError, OSError) as exc:
            parser.exit(1, f"FAIL: {exc}\n")
        print(f"PASS ({count} events)")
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
