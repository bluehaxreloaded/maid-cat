""".referencearchive / .staffarchive: an open SOAP/NNID channel is saved then archived like .boom, anything else
(a cya channel too) is only saved, and the channel can be left out with the notes still read in full."""

import asyncio
from types import SimpleNamespace

import pytest
from discord.ext.commands import BadArgument

import reference_archive as ra

SOAP_CAT, NNID_CAT, MANUAL_CAT, ARCHIVE_CAT, OTHER_CAT = 1, 2, 3, 4, 5
TARGET = 900


@pytest.fixture(autouse=True)
def ids(monkeypatch):
    monkeypatch.setattr(ra, "SOAP_CHANNEL_CATEGORY_ID", SOAP_CAT)
    monkeypatch.setattr(ra, "NNID_CHANNEL_CATEGORY_ID", NNID_CAT)
    monkeypatch.setattr(ra, "MANUAL_SOAP_CATEGORY_ID", MANUAL_CAT)
    monkeypatch.setattr(ra, "TEMP_ARCHIVE_CATEGORY_ID", ARCHIVE_CAT)
    monkeypatch.setattr(ra, "SOAP_CHANNEL_SUFFIX", "-soap🧼")
    monkeypatch.setattr(ra, "NNID_CHANNEL_SUFFIX", "-nnid🔑")
    monkeypatch.setattr(ra, "_cant_read", lambda c: None)
    monkeypatch.setattr(ra, "_cant_post", lambda c: None)


def channel(name, category, cid=10):
    return SimpleNamespace(id=cid, name=name, topic=None, mention=f"<#{cid}>",
                           category=SimpleNamespace(id=category) if category else None)


def run(chan_arg, notes, ctx_channel, sent_ok=True, monkeypatch=None):
    saved, archived, replies = [], [], []

    async def fake_send_transcript(bot, ch, reason, archived_at=None, **kw):
        saved.append((ch, reason, kw["notes"]))
        return sent_ok

    monkeypatch.setattr(ra, "send_transcript", fake_send_transcript)

    class Soap:
        async def archive_channel(self, ch, ctx, is_soap):
            archived.append((ch, is_soap))

    class Ctx:
        channel = ctx_channel
        author = SimpleNamespace(id=7)
        guild = SimpleNamespace(get_channel=lambda i: SimpleNamespace(id=i, mention=f"<#{i}>"))

        async def defer(self, **kw):
            pass

        async def respond(self, text, **kw):
            replies.append(text)

    cog = ra.ReferenceArchive(SimpleNamespace(get_cog=lambda name: Soap()))
    asyncio.run(cog._archive(Ctx(), chan_arg, notes, TARGET, "reference archive"))
    return saved, archived, replies


def test_open_soap_channel_is_saved_then_archived(monkeypatch):
    here = channel("bob-soap🧼", SOAP_CAT)
    saved, archived, replies = run(None, "good example", here, monkeypatch=monkeypatch)
    assert saved == [(here, "saved to the reference archive", "good example")]
    assert archived == [(here, True)]


def test_open_nnid_channel_is_archived_as_nnid(monkeypatch):
    here = channel("bob-nnid🔑", NNID_CAT)
    _, archived, _ = run(None, None, here, monkeypatch=monkeypatch)
    assert archived == [(here, False)]


def test_cya_channel_is_only_saved(monkeypatch):
    here = channel("bob-soap🧼-cya", ARCHIVE_CAT)
    saved, archived, _ = run(None, None, here, monkeypatch=monkeypatch)
    assert len(saved) == 1 and archived == []


def test_other_channel_is_only_saved(monkeypatch):
    here = channel("staff-chat", OTHER_CAT)
    saved, archived, _ = run(None, None, here, monkeypatch=monkeypatch)
    assert len(saved) == 1 and archived == []


def test_not_archived_when_the_transcript_fails(monkeypatch):
    here = channel("bob-soap🧼", SOAP_CAT)
    _, archived, replies = run(None, None, here, sent_ok=False, monkeypatch=monkeypatch)
    assert archived == []
    assert "wasn't archived" in replies[-1]


def test_notes_without_a_channel_keep_their_first_word(monkeypatch):
    here = channel("bob-soap🧼", SOAP_CAT)
    # the converter hands back "good" when it isn't a channel
    saved, _, _ = run("good", "example of the fix", here, monkeypatch=monkeypatch)
    assert saved[0][0] is here
    assert saved[0][2] == "good example of the fix"


def test_converter_passes_non_channels_through(monkeypatch):
    async def not_a_channel(self, ctx, argument):
        raise BadArgument()

    monkeypatch.setattr(ra.TextChannelConverter, "convert", not_a_channel)
    assert asyncio.run(ra.ChannelOrText().convert(None, "good")) == "good"
