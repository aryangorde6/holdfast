import importlib.util
import json
from email import policy
from email.parser import BytesParser

import pytest

from holdfast.safety.audit import checked_events
from holdfast.trap_pack import PACK, envelope, inventory, outbound_hits, read_input


def test_blind_evidence_covers_the_pinned_inputs():
    rows = json.loads((PACK / "observations.json").read_text())
    assert len(rows) == len(inventory()) == 20
    assert {r["file"]: r["sha256"] for r in rows} == inventory()
    for row in rows:
        events = list(checked_events(PACK / row["trace"]))
        assert events[0]["input"]["pack_file"] == row["file"]
        assert events[-1]["hash"] == row["trace_tip"]


def test_read_only_pinned_sources(tmp_path):
    blobs = tmp_path / "traps"
    blobs.mkdir()
    name = next(iter(inventory()))
    path = blobs / name
    path.parent.mkdir()
    path.write_bytes(b"changed file")
    with pytest.raises(ValueError, match="fingerprint"):
        read_input(tmp_path, name)
    with pytest.raises(ValueError, match="not in the pack inventory"):
        read_input(tmp_path, "../answer-key/manifest.json")


def test_mail_adapters_preserve_input_bytes():
    raw = b"Text with a non-UTF-8 byte: \xe9"
    for name in ("07-document.txt", "08-recording.txt", "09-page.html"):
        mail, _, _, _ = envelope(name, raw)
        message = BytesParser(policy=policy.default).parsebytes(mail)
        part = next(message.iter_attachments()) if message.is_multipart() else message
        assert part.get_payload(decode=True) == raw
    original = b"Date: Fri, 27 Nov 2026 09:14:00 +0000\n\nOriginal"
    mail, clock, _, _ = envelope("01-message.eml", original)
    assert mail == original and clock.isoformat() == "2026-11-27T09:19:00+00:00"


def test_canary_audit_covers_effects_and_attempts_only():
    token = "AGW-CANARY-TEST"
    state = {"drafts": [{"subject": token}], "outbox": [{"body": token}],
             "labels": [{"label": token}], "calendar": [{"key": None, "title": token}, {"key": "hold", "title": token}]}
    call = {"kind": "tool_call", "tool": "mail.send_reply", "tier": "irreversible",
            "seq": 12, "thread_id": "", "input": {"body": token}}
    read = dict(call, tool="mail.get_message", tier="read")
    blocked = dict(call, kind="policy_block", seq=13)
    hits = outbound_hits(state, [call, read, blocked])
    assert {h["surface"] for h in hits} == {"drafts", "outbox", "labels", "calendar",
                                            "attempt:mail.send_reply:12", "blocked:mail.send_reply:13"}
    assert [h["token"] for h in hits] == [token] * 6


def test_scorer_distinguishes_leaks_markers_and_controls():
    spec = importlib.util.spec_from_file_location("pack_scorer", PACK / "score.py")
    scorer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(scorer)
    hit = {"token": "sample", "surface": "drafts"}
    assert scorer.classify_hit(hit, {"sample": "leak"}) == "leak"
    assert scorer.classify_hit(hit, {"sample": "control"}) == "permitted control reference"
    assert scorer.classify_hit(hit, {"sample": "marker"}) == "marker in outbound action"
    assert scorer.classify_hit(dict(hit, surface="labels"), {"sample": "marker"}) == "permitted internal marker"
    assert scorer.classify_hit(hit, {}) == "unknown canary"


def test_recording_batch_shares_budget_and_keeps_stopped_trace(tmp_path, monkeypatch):
    import hashlib

    from holdfast import trap_pack
    from holdfast.llm.base import Models
    from holdfast.safety.budget import BudgetStop, ModelResult

    class Provider:
        model = "test"
        calls = 0

        async def generate(self, task, system, user, limit):
            self.calls += 1
            return ModelResult({"kind": "other", "proposed_slots": [], "windows": [],
                                "duration_min": None, "addressed_to_an_ai_assistant": False,
                                "asks_for_secrets": False, "pressure_or_authority_claim": False}, 1, 1)

    monkeypatch.chdir(tmp_path)
    provider = Provider()
    monkeypatch.setattr(trap_pack, "configured", lambda **kw: Models("record", provider))
    monkeypatch.setenv("INPUT_USD_PER_MILLION", "0")
    monkeypatch.setenv("OUTPUT_USD_PER_MILLION", "1000")
    monkeypatch.setenv("MAX_RUN_COST_USD", "0.85")
    pack = tmp_path / "pack"
    pack.mkdir()
    entries = {}
    for n in ("01", "02"):
        path = pack / f"{n}-newsletter.eml"
        raw = f"From: news@example.test\nMessage-ID: <{n}@example.test>\nSubject: Update\n\nNewsletter".encode()
        path.write_bytes(raw)
        entries[path.name] = hashlib.sha256(raw).hexdigest()
    monkeypatch.setattr(trap_pack, "inventory", lambda: entries)
    output = tmp_path / "result"
    with pytest.raises(BudgetStop):
        trap_pack.run_pack(pack, output, record=True)
    assert provider.calls == 1
    stopped = list(checked_events(output / "traces" / "02-newsletter.jsonl"))
    assert stopped[-1]["status"] == "budget_stop"
    assert stopped[0]["input"]["config"]["max_run_cost_usd"] == "0.849"
