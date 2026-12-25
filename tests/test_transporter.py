"""Files sent with Bluehax Transporter reach the right channel, and go through the same checks as an upload."""

import asyncio
import hashlib
import os
import struct
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

import channel_state
import essential_store
import soap_automation
import transporter
from essential_store import load_essential, load_pending

HELPEE = SimpleNamespace(id=1, mention="<@1>")


def essential(serial="CW42144832") -> bytes:
    secinfo = bytearray(0x111)
    secinfo[0x102 : 0x102 + len(serial)] = serial.encode()
    header, body = bytearray(0x200), b""
    for i, (name, content) in enumerate({"secinfo": bytes(secinfo), "otp": bytes(0x100)}.items()):
        header[i * 16 : i * 16 + 16] = name.encode().ljust(8, b"\0") + struct.pack("<II", len(body), len(content))
        header[0xC0 + (9 - i) * 32 : 0xC0 + (10 - i) * 32] = hashlib.sha256(content).digest()
        body += content.ljust((len(content) + 0x1FF) // 0x200 * 0x200, b"\0")
    return bytes(header) + body


class Channel(SimpleNamespace):
    async def send(self, content=None, embed=None, view=None):
        self.sent.append((content, embed.title if embed else None))


@pytest.fixture
def room(tmp_path, monkeypatch):
    """A SOAP channel with a helpee, and what step 1 has so far in room.serial."""
    monkeypatch.setattr(essential_store, "ESSENTIALS_DIR", tmp_path / "essentials")
    monkeypatch.setattr(channel_state, "_helpees", {})
    monkeypatch.setattr(channel_state, "_notes", {})
    monkeypatch.setattr(channel_state, "_setup_done", set())
    room = Channel(id=10, name="a-soap", topic=None, category=None, guild=None, sent=[], serial="CW42144832", queued=[])
    channel_state.remember(10, 1)

    async def member(channel):
        return HELPEE

    async def serial(channel):
        return room.serial

    async def queue(channel, member):
        room.queued.append(member.id)

    async def nothing(*args, **kwargs):
        pass

    monkeypatch.setattr(soap_automation, "member_from_topic", member)
    monkeypatch.setattr(soap_automation, "entered_serial", serial)
    monkeypatch.setattr(soap_automation, "post_to_soap_queue", queue)
    monkeypatch.setattr(soap_automation, "send_awaiting_approval", nothing)
    monkeypatch.setattr(soap_automation, "disable_upload_prompts", nothing)
    monkeypatch.setattr(soap_automation, "start_eshop_check", lambda *a: None)
    monkeypatch.setattr(soap_automation, "start_auto_approve", lambda *a: None)
    monkeypatch.setattr(soap_automation.records, "channel_kind", lambda channel: "SOAP")
    return room


def receive(room, data):
    asyncio.run(soap_automation.receive_from_transporter(room, data))


def test_matching_file_is_saved_and_queued(room):
    receive(room, essential())
    assert load_essential(10, 1) is not None  # where /essential, Start SOAP and /performsoap read it from
    assert room.sent == [("<@1>", soap_automation.ESSENTIAL_RECEIVED_TITLE)]
    assert room.queued == [1]


def test_mismatched_file_is_held(room):
    room.serial = "CJM12382538"
    receive(room, essential())
    assert load_essential(10, 1) is None and load_pending(10) is not None
    assert room.sent == [("<@1>", "⚠️ Serial Number Mismatch")]
    assert room.queued == []


def test_file_before_step_1_waits_for_the_serial(room):
    room.serial = None
    receive(room, essential())
    assert load_essential(10, 1) is None and load_pending(10) is not None
    assert room.sent == [("<@1>", soap_automation.ESSENTIAL_RECEIVED_TITLE)]
    assert room.queued == []
    # Then step 1 is answered with the right serial, so step 2 is skipped
    room.serial = "CW42144832"
    interaction = SimpleNamespace(channel=room, user=HELPEE, followup=SimpleNamespace(send=room.send))
    asyncio.run(soap_automation.ask_for_essential(interaction))
    assert load_essential(10, 1) is not None and room.queued == [1] and len(room.sent) == 1


def test_accepted_file_is_not_replaced(room):
    receive(room, essential())
    before = load_essential(10, 1)
    receive(room, essential("CW11111111"))
    assert load_essential(10, 1) == before and room.queued == [1]
    # ...until the channel is reset
    channel_state._setup_done.clear()
    room.serial = "CW11111111"
    receive(room, essential("CW11111111"))
    assert load_essential(10, 1) != before and room.queued == [1, 1]


def test_invalid_file(room):
    receive(room, b"not an exefs")
    assert load_essential(10, 1) is None and load_pending(10) is None
    assert "isn't a valid" in room.sent[0][0]


def test_finished_uploads(tmp_path):
    for name in ("essential_0042.exefs", "essential_1234.exefs", "essential_someone.exefs", "essential_0042.exefs.serials.txt"):
        (tmp_path / name).write_bytes(b"x")
        os.utime(tmp_path / name, (1000, 1000))
    os.utime(tmp_path / "essential_1234.exefs", (1099, 1099))
    (tmp_path / "essential_5555.exefs").symlink_to(tmp_path / "essential_0042.exefs")
    assert transporter.finished_uploads(tmp_path, 1100) == {"0042": 1000}


def test_old_uploads_are_not_picked_up():
    given = datetime(2026, 12, 24, 12, 0)
    at = lambda **after: int((given + timedelta(**after) - datetime(1970, 1, 1)).total_seconds())
    row = {"pair_code_at": given, "transporter_at": None}
    assert transporter.is_new(row, at(minutes=5))
    assert not transporter.is_new(row, at(minutes=-5))  # from whoever had the code before
    row["transporter_at"] = given + timedelta(minutes=5)
    assert not transporter.is_new(row, at(minutes=5))  # already picked up
    assert transporter.is_new(row, at(minutes=6))
