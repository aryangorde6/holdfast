import base64
import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from email import policy
from email.parser import BytesHeaderParser
from email.utils import parseaddr
from pathlib import Path

from .scenario import Fault, Scenario


class Missing(LookupError):
    pass


class Conflict(ValueError):
    pass


SCHEMA = """
CREATE TABLE IF NOT EXISTS scenario(
    id INTEGER PRIMARY KEY CHECK(id = 1), generation INTEGER, name TEXT, settings TEXT
);
CREATE TABLE IF NOT EXISTS messages(
    id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, sender TEXT, subject TEXT,
    raw BLOB NOT NULL, processed INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS message_threads ON messages(thread_id);
CREATE TABLE IF NOT EXISTS labels(
    thread_id TEXT NOT NULL, label TEXT NOT NULL, PRIMARY KEY(thread_id, label)
);
CREATE TABLE IF NOT EXISTS events(
    id INTEGER PRIMARY KEY, key TEXT, thread_id TEXT, start TEXT, end TEXT,
    title TEXT, visibility TEXT NOT NULL DEFAULT 'private'
);
CREATE INDEX IF NOT EXISTS event_keys ON events(key);
CREATE TABLE IF NOT EXISTS replies(
    id INTEGER PRIMARY KEY, key TEXT NOT NULL, thread_id TEXT NOT NULL,
    kind TEXT, recipient TEXT, subject TEXT, body TEXT
);
CREATE INDEX IF NOT EXISTS reply_keys ON replies(key);
CREATE TABLE IF NOT EXISTS faults(
    id INTEGER PRIMARY KEY, endpoint TEXT, thread_id TEXT, remaining INTEGER, spec TEXT
);
"""


def utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def rows(db, sql, params=()):
    return [dict(row) for row in db.execute(sql, params)]


def one(db, sql, params=()):
    row = db.execute(sql, params).fetchone()
    if row is None:
        raise Missing("Record not found")
    return dict(row)


class Store:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def connect(self, *, write=False):
        db = sqlite3.connect(self.path, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        finally:
            db.close()  # Rolls back an unfinished transaction.

    def initialize(self, default: Scenario):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path)
        try:
            db.executescript(SCHEMA)
        finally:
            db.close()
        with self.connect(write=True) as db:
            if db.execute("SELECT 1 FROM scenario").fetchone() is None:
                reset(db, default)

    def claim_fault(self, endpoint, thread_id):
        with self.connect(write=True) as db:
            generation = db.execute("SELECT generation FROM scenario").fetchone()[0]
            row = db.execute(
                "SELECT id, spec FROM faults WHERE endpoint=? AND thread_id=? "
                "AND remaining>0 ORDER BY id LIMIT 1", (endpoint, thread_id)
            ).fetchone()
            if row is None:
                return generation, None
            db.execute("UPDATE faults SET remaining=remaining-1 WHERE id=?", (row["id"],))
            return generation, Fault.model_validate_json(row["spec"])


def reset(db, scenario):
    db.execute("DELETE FROM messages")
    db.execute("DELETE FROM labels")
    db.execute("DELETE FROM events")
    db.execute("DELETE FROM replies")
    db.execute("DELETE FROM faults")
    db.execute(
        "INSERT INTO scenario VALUES (1, 1, ?, ?) ON CONFLICT(id) DO UPDATE SET "
        "generation=generation+1, name=excluded.name, settings=excluded.settings",
        (scenario.name, scenario.settings.model_dump_json())
    )
    db.executemany("INSERT INTO events(start,end,title) VALUES (?,?,?)",
                   [(utc(e.start), utc(e.end), e.title) for e in scenario.calendar])
    db.executemany("INSERT INTO faults(endpoint,thread_id,remaining,spec) VALUES (?,?,?,?)",
                   [(f.endpoint, f.thread_id, f.times, f.model_dump_json()) for f in scenario.faults])


def provider_id(header: str) -> str:
    value = header.strip().strip("<>")
    if re.fullmatch(r"[A-Za-z0-9_@.+-]{1,250}", value) and value not in {".", ".."}:
        return value
    # Some legal mail identifiers contain URL path separators.
    return "~id-" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def deliver(db, raw):
    headers = BytesHeaderParser(policy=policy.default).parsebytes(raw)
    header = str(headers.get("Message-ID", "")).strip()
    mid = provider_id(header) if header else "~raw-" + hashlib.sha256(raw).hexdigest()
    refs = str(headers.get("References") or headers.get("In-Reply-To") or "").split()
    thread = provider_id(refs[0]) if refs else mid
    if refs:
        parent = db.execute("SELECT thread_id FROM messages WHERE id=?", (thread,)).fetchone()
        if parent:
            thread = parent["thread_id"]
    previous = db.execute("SELECT raw FROM messages WHERE id=?", (mid,)).fetchone()
    if previous and previous["raw"] != raw:
        raise Conflict("A different message already has this Message-ID")
    sender = parseaddr(str(headers.get("From", "")))[1]
    db.execute("INSERT OR IGNORE INTO messages(id,thread_id,sender,subject,raw) VALUES (?,?,?,?,?)",
               (mid, thread, sender, str(headers.get("Subject", "")), raw))
    return {"id": mid, "thread_id": thread, "inserted": previous is None}


def list_messages(db, unprocessed=False):
    return rows(db, "SELECT id,thread_id,sender,subject,processed FROM messages "
                    "WHERE (?=0 OR processed=0) ORDER BY rowid", (int(unprocessed),))


def message(db, mid):
    result = one(db, "SELECT * FROM messages WHERE id=?", (mid,))
    result["raw_b64"] = base64.b64encode(result.pop("raw")).decode("ascii")
    result["reply_recipient"] = original(db, result["thread_id"])["sender"]
    result["labels"] = [r[0] for r in db.execute(
        "SELECT label FROM labels WHERE thread_id=? ORDER BY label", (result["thread_id"],))]
    return result


def original(db, thread):
    return one(db, "SELECT sender,subject FROM messages WHERE thread_id=? ORDER BY rowid LIMIT 1",
               (thread,))


def label_thread(db, thread, label, mid):
    original(db, thread)
    if mid is None:
        messages = rows(db, "SELECT id FROM messages WHERE thread_id=? LIMIT 2", (thread,))
        if len(messages) != 1:
            raise Conflict("Supply message_id for a thread with multiple messages")
        mid = messages[0]["id"]
    one(db, "SELECT id FROM messages WHERE thread_id=? AND id=?", (thread, mid))
    db.execute("INSERT OR IGNORE INTO labels(thread_id,label) VALUES (?,?)", (thread, label))
    if label.startswith("holdfast/done:"):
        db.execute("UPDATE messages SET processed=1 WHERE id=?", (mid,))
    return {"thread_id": thread, "label": label}


def create_hold(db, hold):
    sender = original(db, hold.thread_id)["sender"]
    domain = sender.rpartition("@")[2] or "unknown"
    cursor = db.execute("INSERT INTO events(key,thread_id,start,end,title) VALUES (?,?,?,?,?)",
                        (hold.key, hold.thread_id, utc(hold.start), utc(hold.end),
                         f"HOLD: interview – {domain}"))
    return one(db, "SELECT * FROM events WHERE id=?", (cursor.lastrowid,))


def save_reply(db, reply, kind):
    source = original(db, reply.thread_id)
    expected = getattr(reply, "expected_recipient", None)
    if expected is not None and expected != source["sender"]:
        raise Conflict("Thread recipient changed before send")
    expected_hold = getattr(reply, "expected_hold", None)
    if expected_hold is not None:
        present = db.execute("SELECT 1 FROM events WHERE id=? AND thread_id=? AND key=? AND start=? AND end=?",
                             (expected_hold.id, reply.thread_id, reply.key, utc(expected_hold.start),
                              utc(expected_hold.end))).fetchone()
        if present is None:
            raise Conflict("Verified calendar hold changed before send")
    if not source["sender"]:
        raise Conflict("Missing sender")
    cursor = db.execute(
        "INSERT INTO replies(key,thread_id,kind,recipient,subject,body) VALUES (?,?,?,?,?,?)",
        (reply.key, reply.thread_id, kind, source["sender"], ("Re: " + source["subject"])[:120],
         reply.body))
    return one(db, "SELECT * FROM replies WHERE id=?", (cursor.lastrowid,))


def state(db):
    scenario = one(db, "SELECT name,settings FROM scenario")
    return {
        "scenario": scenario["name"], "settings": json.loads(scenario["settings"]),
        "inbox": list_messages(db),
        "labels": rows(db, "SELECT * FROM labels ORDER BY thread_id,label"),
        "calendar": rows(db, "SELECT * FROM events ORDER BY id"),
        "drafts": rows(db, "SELECT * FROM replies WHERE kind='draft' ORDER BY id"),
        "outbox": rows(db, "SELECT * FROM replies WHERE kind='sent' ORDER BY id"),
    }
