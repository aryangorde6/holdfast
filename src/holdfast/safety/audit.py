import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

FIRST_HASH = "0" * 64
FIELDS = ("thread_id", "step", "tool", "tier", "policy", "input", "status", "duration_ms",
          "output_summary", "decision", "reason", "model", "tokens", "cost_usd_total")


def bounded_input(value):
    if isinstance(value, str):
        return value if len(value) <= 1024 else value[:1024] + "…"
    if isinstance(value, list):
        return [bounded_input(item) for item in value[:40]]
    if isinstance(value, dict):
        return {key: bounded_input(item) for key, item in value.items()}
    return value


def digest(event: dict) -> str:
    data = json.dumps(event, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


class Audit:
    def __init__(self, directory: Path):
        self.run_id = uuid4().hex
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / f"{self.run_id}.jsonl"
        self.file = self.path.open("x", encoding="utf-8")
        self.previous = FIRST_HASH
        self.seq = 0

    def event(self, kind: str, **values):
        if values.keys() - set(FIELDS) - {"budget"}:
            raise ValueError("Unknown audit field")
        if "input" in values:
            values["input"] = bounded_input(values["input"])
        event = dict.fromkeys(FIELDS)
        event.update(values, kind=kind, ts=datetime.now(timezone.utc).isoformat(),
                     run_id=self.run_id, seq=self.seq + 1, prev_hash=self.previous)
        event["hash"] = digest(event)
        self.file.write(json.dumps(event, allow_nan=False) + "\n")
        self.file.flush()
        os.fsync(self.file.fileno())
        self.previous = event["hash"]
        self.seq += 1

    def close(self):
        self.file.close()


def checked_events(path: Path):
    previous = FIRST_HASH
    run_id = None
    kind = None
    with path.open(encoding="utf-8") as stream:
        for count, line in enumerate(stream, 1):
            try:
                event = json.loads(line)
                if not isinstance(event, dict) or not set(FIELDS).issubset(event):
                    raise ValueError
                checksum = event.pop("hash")
                if checksum != digest(event) or event["prev_hash"] != previous or event["seq"] != count:
                    raise ValueError
                if count == 1:
                    run_id = event["run_id"]
                    if not run_id or event["kind"] != "run_start":
                        raise ValueError
                if event["run_id"] != run_id or kind == "run_end":
                    raise ValueError
                previous, kind = checksum, event["kind"]
                event["hash"] = checksum
            except (ValueError, KeyError, TypeError):
                raise ValueError(f"Invalid audit record at line {count}") from None
            yield event
    if kind != "run_end":
        raise ValueError("Incomplete trace: missing run_end")


def check_trace(path: Path) -> int:
    return sum(1 for _ in checked_events(path))
