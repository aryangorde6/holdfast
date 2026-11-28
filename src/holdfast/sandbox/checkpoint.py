"""Portable data for a local replay. Only fixed tables and columns are restored."""
import base64
import hashlib
import json
import re
from pathlib import Path
from uuid import uuid4

from .store import Store

# Row order matters for inbox polling, fault selection and provider IDs.
TABLES = {
    "scenario": "id,generation,name,settings",
    "messages": "id,thread_id,sender,subject,raw,processed",
    "labels": "thread_id,label",
    "events": "id,key,thread_id,start,end,title,visibility",
    "replies": "id,key,thread_id,kind,recipient,subject,body",
    "faults": "id,endpoint,thread_id,remaining,spec",
}


def snapshot(db):
    data = {table: [list(row) for row in db.execute(f"SELECT {columns} FROM {table} ORDER BY rowid")]
            for table, columns in TABLES.items()}
    for row in data["messages"]:
        row[4] = base64.b64encode(row[4]).decode("ascii")
    return data


def restore(database, data):
    with Store(database).connect(write=True) as conn:
        for table, columns in TABLES.items():
            rows = data[table]
            if table == "messages":
                rows = [row[:4] + [base64.b64decode(row[4], validate=True)] + row[5:] for row in rows]
            params = ",".join("?" for _ in columns.split(","))
            conn.execute(f"DELETE FROM {table}")
            conn.executemany(f"INSERT INTO {table}({columns}) VALUES ({params})", rows)


def save_asset(directory: Path, data: bytes, extension: str):
    name = hashlib.sha256(data).hexdigest()
    folder = directory / "inputs"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / (name + extension)
    if not target.exists():
        tmp = folder / (uuid4().hex + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(target)
    return name


def read_asset(directory, name, extension):
    if not isinstance(name, str) or not re.fullmatch("[0-9a-f]{64}", name):
        raise ValueError("Invalid replay input fingerprint")
    data = (directory / "inputs" / (name + extension)).read_bytes()
    if hashlib.sha256(data).hexdigest() != name:
        raise ValueError("Replay input fingerprint mismatch")
    return data


def seed_bytes(data):
    return json.dumps(data, separators=(",", ":")).encode()


def save_mail(directory, raw_b64):
    return save_asset(directory, base64.b64decode(raw_b64, validate=True), ".eml")


def scenario_fingerprint(scenario):
    value = scenario.model_dump(mode="json", exclude={"emails"})
    value["emails"] = [hashlib.sha256(path.read_bytes()).hexdigest() for path in scenario.emails]
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def state_fingerprint(state):
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()
