import asyncio
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace

import inactivity
import records
from constants import SOAP_CHANNEL_CATEGORY_ID, SOAP_CHANNEL_SUFFIX


def channel(channel_id):
    return SimpleNamespace(
        id=channel_id,
        name=f"someone{SOAP_CHANNEL_SUFFIX}",
        category=SimpleNamespace(id=SOAP_CHANNEL_CATEGORY_ID),
        created_at=datetime.now(timezone.utc) - timedelta(days=30),
    )


def run_check(monkeypatch, kept_open):
    checked = []
    guild = SimpleNamespace(text_channels=[channel(1), channel(2)])
    cog = inactivity.InactivityCog(SimpleNamespace(guilds=[guild]))

    async def fake_kept_open():
        if isinstance(kept_open, Exception):
            raise kept_open
        return kept_open

    async def fake_check(ch, is_soap, now):
        checked.append(ch.id)

    monkeypatch.setattr(records, "kept_open_channels", fake_kept_open)
    monkeypatch.setattr(cog, "_check_channel", fake_check)
    asyncio.run(cog._check_channels())
    return checked


def test_channels_that_were_manual_are_skipped(monkeypatch):
    assert run_check(monkeypatch, {2}) == [1]


def test_nothing_is_checked_when_the_database_is_down(monkeypatch):
    assert run_check(monkeypatch, RuntimeError("down")) == []
