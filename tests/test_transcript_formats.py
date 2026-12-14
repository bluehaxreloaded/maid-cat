"""Transcripts read older SOAP channels too (renamed channels, plain-text welcomes, Soapy's old completion
message), and a channel too big for one file is split into parts."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import discord
import pytest

import channel_state
import transcript

BOT_ID = 99
SOAPY_ID = 98
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def empty_state():
    stores = (channel_state._helpees, channel_state._notes, channel_state._setup_done, channel_state._delete_at)
    for store in stores:
        store.clear()
    yield
    for store in stores:
        store.clear()


def user(uid, name, bot=False):
    return SimpleNamespace(id=uid, name=name, display_name=name, bot=bot, color=discord.Color.default(),
                           display_avatar=SimpleNamespace(url="x"))


MAIDY, SOAPY = user(BOT_ID, "Maidy the Cat", bot=True), user(SOAPY_ID, "Soapy the Cat", bot=True)
HELPEE, SOAPER = user(1, "helpee"), user(2, "soaper")


def msg(mid, author, content="", embeds=(), minutes=0):
    return SimpleNamespace(
        id=mid, author=author, content=content, embeds=list(embeds), attachments=[], stickers=[], reactions=[],
        components=[], mentions=[], role_mentions=[], channel_mentions=[], reference=None, type=discord.MessageType.default, edited_at=None, interaction_metadata=None,
        created_at=NOW + timedelta(minutes=minutes), is_system=lambda: False,
    )


def channel(name, topic=None, cid=10):
    guild = SimpleNamespace(get_role=lambda i: None, roles=[], get_member=lambda i: None,
                            get_channel=lambda i: None, emojis=[])
    return SimpleNamespace(id=cid, name=name, topic=topic, guild=guild, created_at=NOW)


BOT = SimpleNamespace(user=MAIDY, get_user=lambda i: None, get_channel=lambda i: None)


def summary(ch, messages):
    return transcript._Summary(BOT, ch, messages)


def test_oldest_format_plain_text_welcome_and_soapy_completion():
    ch = channel("prosoccerplaya-reference")  # renamed by hand, no topic
    messages = [
        msg(1, MAIDY, "<@1> # Welcome!\nMake sure your console is modded and region changed"),
        msg(2, HELPEE, "hi", minutes=1),
        msg(3, SOAPY, "The SOAP Transfer has completed! Please boot normally (with the SD inserted)", minutes=5),
    ]
    s = summary(ch, messages)
    assert s.kind == "SOAP"
    assert s.helpee_id == 1
    assert s.helpee_messages == 1
    assert [label for _, label in s.completions] == ["Transfer"]


def test_renamed_channel_kind_from_topic_even_when_archived():
    topic = "Archived. Deletion scheduled: 2026-10-01 16:33:06 UTC. This is the NNID channel for <@5>, please follow"
    s = summary(channel("plushifoxed-odd-error", topic), [msg(1, MAIDY, "<@5>")])
    assert s.kind == "NNID"
    assert s.helpee_id == 5


def test_kind_from_welcome_embed():
    welcome = discord.Embed(title="🧼 Welcome to your SOAP Channel!")
    s = summary(channel("izori293"), [msg(1, MAIDY, "<@7>", [welcome])])
    assert s.kind == "SOAP"
    assert s.helpee_id == 7


def test_plain_channel_stays_plain():
    s = summary(channel("old-soap-requests"), [msg(1, SOAPER, "<@1> hello"), msg(2, MAIDY, "<@3> pong")])
    assert s.kind == "Channel"
    assert s.helpee_id is None


def test_huge_channel_is_split_into_parts(monkeypatch):
    monkeypatch.setattr(transcript, "MAX_FILE_BYTES", 60_000)
    monkeypatch.setattr(transcript, "TRANSCRIPT_CHANNEL_ID", 500)
    monkeypatch.setattr(transcript, "case_notes", lambda c: [])
    messages = [msg(i, SOAPER if i % 2 else HELPEE, f"message {i} " + "x" * 300, minutes=i) for i in range(1, 400)]
    ch = channel("big-chat")

    async def history(limit=None, oldest_first=True):
        for m in messages:
            yield m
    ch.history = history

    sent = []

    class Target:
        async def send(self, **kwargs):
            sent.append(kwargs)

    bot = SimpleNamespace(user=MAIDY, get_user=lambda i: None, get_channel=lambda i: Target())
    assert asyncio.run(transcript.send_transcript(bot, ch, "test", deleting=False)) is True
    assert len(sent) > 1
    assert sent[0]["embed"] is not None and all(k["embed"] is None for k in sent[1:])
    pages = [k["file"].fp.getvalue().decode() for k in sent]
    assert all(len(p.encode()) <= 60_000 for p in pages)
    assert f"Part 1 of {len(sent)}" in pages[0]
    # every message is in exactly one part
    for i in (1, 200, 399):
        assert sum(f'id="m{i}"' in p for p in pages) == 1


def test_nested_links_never_end_up_inside_an_href():
    from transcript import render_markdown

    class Resolver:
        def __getattr__(self, name):
            return lambda *args: "?"

    for text in (
        "https://a.com/<https://b.com/x/onmouseover=alert(1)//>",
        "https://a.com/[x](https://b.com/x/onmouseover=alert(1)//)",
    ):
        html = render_markdown(text, Resolver())
        for href in html.split('href="')[1:]:
            assert "<" not in href.split('"')[0]
