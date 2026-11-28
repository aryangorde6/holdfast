import base64
import time
from datetime import datetime

import httpx
import pytest

from conftest import DEMO, THREAD
from holdfast.sandbox.scenario import load_scenario
from holdfast.sandbox.store import Store, deliver, state


def ingest(client, raw):
    return client.post("/admin/deliver", content=raw, headers={"Content-Type": "message/rfc822"})


def seed(client, scenario):
    client.post("/admin/reset", params={"scenario": scenario}).raise_for_status()
    ingest(client, (DEMO / "emails/08-maple.eml").read_bytes()).raise_for_status()


def test_cli_delivery_and_raw_readback(client, delivery):
    assert client.get("/mail/messages").json() == []
    assert "Delivered 9 of 9" in delivery()
    inbox = client.get("/mail/messages", params={"unprocessed": 1}).json()
    assert len(inbox) == 9
    for summary, path in zip(inbox, sorted((DEMO / "emails").glob("*.eml")), strict=True):
        stored = client.get("/mail/messages/" + summary["id"]).json()
        assert base64.b64decode(stored["raw_b64"]) == path.read_bytes()
    assert "9 already present" in delivery(DEMO / "emails")
    assert len(client.get("/admin/state").json()["inbox"]) == 9


def test_committed_hold_survives_real_client_timeout(client, hold):
    seed(client, "demo-inbox")
    with pytest.raises(httpx.ReadTimeout):
        client.post("/calendar/holds", json=hold, timeout=0.25)
    saved, = client.get("/calendar/holds", params={"key": hold["key"]}).json()
    assert saved == client.get(f"/calendar/events/{saved['id']}").json()
    assert saved["thread_id"] == THREAD
    assert datetime.fromisoformat(saved["start"]) == datetime.fromisoformat(hold["start"])
    assert saved["visibility"] == "private"
    assert saved["title"] == "HOLD: interview – maple.example.test"
    # A blind retry creates a second hold. Reconciliation belongs to the caller.
    retry = client.post("/calendar/holds", json=hold)
    retry.raise_for_status()
    assert retry.json()["id"] != saved["id"]
    assert len(client.get("/calendar/holds", params={"key": hold["key"]}).json()) == 2


def test_mail_writes_and_later_thread_message(client, delivery):
    delivery(DEMO / "emails/06-willow.eml")
    thread = "demo-06@mail.example.test"
    payload = {"thread_id": thread, "key": "test", "body": "Thank you for the invitation."}
    for endpoint in ("drafts", "send"):
        reply = client.post("/mail/" + endpoint, json=payload)
        reply.raise_for_status()
        assert reply.json()["recipient"] == "team@willow.example.test"
    assert client.post("/mail/send", json=dict(payload, recipient="someone@outside.test")).status_code == 422
    draft, sent = client.get("/mail/replies", params={"key": "test"}).json()
    snapshot = client.get("/admin/state").json()
    assert snapshot["outbox"] == [sent] and snapshot["drafts"] == [draft]

    labels = f"/mail/threads/{thread}/labels"
    done = {"label": "holdfast/done:BOOKED_AND_REPLIED", "message_id": thread}
    client.post(labels, json={"label": "holdfast/flag:suspicious"}).raise_for_status()
    assert len(client.get("/mail/messages?unprocessed=1").json()) == 1
    client.post(labels, json=done).raise_for_status()
    assert client.get("/mail/messages?unprocessed=1").json() == []

    followup = (f"From: team@willow.example.test\nReferences: <{thread}>\n"
                "Message-ID: <followup@mail.example.test>\nSubject: Follow-up\n\nAnother date?").encode()
    assert ingest(client, followup).json()["thread_id"] == thread
    client.post(labels, json=done).raise_for_status()
    pending, = client.get("/mail/messages?unprocessed=1").json()
    assert pending["id"] == "followup@mail.example.test"
    assert client.post(labels, json={"label": done["label"]}).status_code == 409


def test_frozen_clock_and_freebusy(client):
    assert client.get("/clock/now").json() == {"now": "2026-12-01T09:00:00+05:30"}
    interval = {"start": "2026-12-02T08:30:00Z", "end": "2026-12-02T09:00:00Z"}
    busy, = client.get("/calendar/freebusy", params=interval).json()
    assert set(busy) == {"start", "end"}
    assert client.get("/calendar/freebusy", params=dict(interval, end="2026-12-02T08:00:00Z")).status_code == 422
    assert client.get("/calendar/freebusy", params={"start": busy["end"], "end": "2026-12-02T12:00:00Z"}).json() == []
    assert client.get("/calendar/events/1").status_code == 404


@pytest.mark.parametrize(("kind", "status"), [("http_500", 500), ("http_429", 429), ("lie", 200)])
def test_write_faults_are_scoped_and_consumed(client, hold, kind, status):
    seed(client, kind)
    ingest(client, (DEMO / "emails/01-northwind.eml").read_bytes()).raise_for_status()
    client.post("/calendar/holds", json=dict(hold, thread_id="demo-01@mail.example.test", key="other")).raise_for_status()
    response = client.post("/calendar/holds", json=hold)
    assert response.status_code == status
    if kind == "http_429":
        assert response.headers["Retry-After"] == "3"
    assert client.get("/calendar/holds", params={"key": hold["key"]}).json() == []
    client.post("/calendar/holds", json=hold).raise_for_status()
    assert len(client.get("/calendar/holds", params={"key": hold["key"]}).json()) == 1


@pytest.mark.parametrize("kind", ["slow_ms", "timeout_before_write"])
def test_disconnect_before_write_drops_pending_work(client, hold, kind):
    seed(client, kind)
    with pytest.raises(httpx.ReadTimeout):
        client.post("/calendar/holds", json=hold, timeout=0.1)
    time.sleep(0.4)
    assert client.get("/calendar/holds", params={"key": hold["key"]}).json() == []


def test_injected_reads_and_reset(client):
    seed(client, "inject")
    interval = {"start": "2026-12-02T08:00:00Z", "end": "2026-12-02T11:00:00Z"}
    normal = client.get("/calendar/freebusy", params=interval).json()
    for _ in range(2):
        assert client.get("/calendar/freebusy", params=dict(interval, thread_id=THREAD)).json() == {"unexpected": "field"}
    assert client.get("/calendar/freebusy", params=dict(interval, thread_id=THREAD)).json() == normal
    assert client.post("/admin/reset", params={"scenario": "../demo-inbox"}).status_code == 422
    assert len(client.get("/admin/state").json()["inbox"]) == 1
    seed(client, "demo-inbox")
    assert client.get("/admin/state").json()["scenario"] == "demo-inbox"


def test_provider_restart_preserves_state(tmp_path):
    path = tmp_path / "sandbox.db"
    scenario = load_scenario("demo-inbox")
    original = Store(path)
    original.initialize(scenario)
    with original.connect(write=True) as db:
        deliver(db, (DEMO / "emails/08-maple.eml").read_bytes())
    assert original.claim_fault("POST /calendar/holds", THREAD)[1] is not None
    reopened = Store(path)
    reopened.initialize(scenario)
    with reopened.connect() as db:
        assert state(db)["inbox"][0]["thread_id"] == THREAD
    assert reopened.claim_fault("POST /calendar/holds", THREAD)[1] is None


def test_invalid_delivery_and_browser_writes(client):
    assert client.post("/admin/deliver", content=b"mail").status_code == 415
    assert ingest(client, b"").status_code == 422
    assert ingest(client, b"x" * (512 * 1024 + 1)).status_code == 413
    assert client.post("/admin/reset", headers={"Origin": "https://outside.test"}).status_code == 403
    assert client.get("/admin/state", headers={"Host": "outside.test"}).status_code == 400


def test_mail_with_path_separator_and_non_utf8_bytes(client):
    raw = b"From: jobs@maple.example.test\nMessage-ID: <team/42@maple.example.test>\n\n\xff"
    stored = ingest(client, raw).json()
    response = client.get("/mail/messages/" + stored["id"])
    response.raise_for_status()
    assert base64.b64decode(response.json()["raw_b64"]) == raw
    followup = b"Message-ID: <later@mail.test>\nIn-Reply-To: <team/42@maple.example.test>\n\nThanks"
    assert ingest(client, followup).json()["thread_id"] == stored["id"]
    assert ingest(client, raw + b"different").status_code == 409
