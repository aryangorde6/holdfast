import asyncio
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .pipeline import process


@contextmanager
def single_runner(directory=Path(".holdfast")):
    directory.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(directory / "runner.lock.sqlite3", timeout=0)
    try:
        try:
            db.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            raise ValueError("Another runner is active in this workspace") from None
        yield
    finally:
        db.close()


async def run_inbox(run, models, settings, *, once=True, delivered=()):
    outcomes = []
    while True:
        pending = await run.guarded_call("mail.list_unprocessed")
        by_id = {message.id: message for message in pending}
        for message in delivered:
            by_id.setdefault(message.id, message)
        for message in by_id.values():
            outcome = await process(run, message, models, settings)
            print(f"{message.id}  {outcome}", flush=True)
            if once:
                outcomes.append(outcome)
        if once:
            return outcomes
        await asyncio.sleep(1)
