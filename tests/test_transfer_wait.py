""".cooldown: when a console can system transfer again, and what it shows about whose console it is."""

import asyncio
from datetime import timedelta, timezone
from types import SimpleNamespace

import pytest

import records
import transfer_wait as tw


def _wait(serial="CW412345678", days_ago=None):
    last = records.now() - timedelta(days=days_ago) if days_ago is not None else None
    return {"serial": serial, "serial_base": records.serial_base(serial), "last_soap": records.now(), "last_transfer": last}


def test_wait_is_seven_days_from_the_transfer():
    wait = _wait(days_ago=2)
    at = int((wait["last_transfer"] + timedelta(days=7)).replace(tzinfo=timezone.utc).timestamp())
    assert records.wait_text(wait) == f"⏳ Can system transfer <t:{at}:R>, on <t:{at}:f>"
    assert records.wait_text(_wait(days_ago=7.01)) == "✅ Can system transfer now"
    assert records.wait_text(_wait()) == "✅ Can system transfer now"  # only lotteries


def test_hidden_serial():
    assert tw.hidden_serial("CW412345678") == "CW••••••678"
    assert tw.hidden_serial("YJM12345678") == "YJM•••••678"
    assert tw.hidden_serial(None) == "No serial on record"


def test_soonest_wait_is_first_and_serials_are_hidden():
    embed = tw.wait_embed([_wait("CW400000111"), _wait("CW400000222", 1), _wait("CW400000333", 5)], "<@1>")
    assert [f.name[-3:] for f in embed.fields] == ["333", "222", "111"]
    assert "CW400000" not in str(embed.to_dict())


@pytest.fixture
def ask(monkeypatch):
    def _ask(search=None, waits=(), soaper=True):
        said, asked = [], []

        async def fake_waits(*, user_id=None, serials=()):
            asked.append((user_id, serials))
            return waits if waits is None else list(waits)

        async def respond(text=None, embed=None, allowed_mentions=None):
            assert allowed_mentions.users is False
            said.append(embed or text)

        monkeypatch.setattr(tw.db, "enabled", lambda: True)
        monkeypatch.setattr(records, "transfer_waits", fake_waits)
        monkeypatch.setattr(records, "is_soaper", lambda member: soaper)
        guild = SimpleNamespace(get_member_named=lambda name: SimpleNamespace(id=7) if name == "sam" else None)
        ctx = SimpleNamespace(author=SimpleNamespace(id=5), guild=guild, respond=respond)
        asyncio.run(tw.TransferWaitCog.cooldown.callback(tw.TransferWaitCog(None), ctx, search=search))
        return asked, said[0]

    return _ask


def test_who_is_looked_up(ask):
    assert ask()[0] == [(5, ())]
    assert ask("<@123456789012345678>")[0] == [(123456789012345678, ())]
    assert ask("@sam")[0] == [(7, ())]
    assert ask("cw 41234567")[0] == [(None, ("CW41234567",))]


def test_helpees_only_see_their_own(ask):
    mine = [_wait("CW412345678", 1), _wait("YJM12345678", 2)]
    assert len(ask(waits=mine, soaper=False)[1].fields) == 2
    assert ask("<@123456789012345678>", mine, soaper=False) == (
        [], "You can only check your own consoles. Use `.cooldown` by itself to see them."
    )
    assert ask("@sam", mine, soaper=False)[0] == []
    asked, embed = ask("CW41234567", mine, soaper=False)  # one of theirs, without the check digit
    assert asked == [(5, ())] and len(embed.fields) == 1
    asked, said = ask("SW11111111", mine, soaper=False)  # only their own records are read
    assert asked == [(5, ())] and "isn't a console you've had SOAPed here" in said
    assert "Couldn't read" in ask("CW41234567", None, soaper=False)[1]


def test_answers_when_there_is_nothing_to_show(ask):
    assert "no SOAPs on record for <@5>" in ask()[1]
    assert "Couldn't read" in ask(waits=None)[1]
    asked, said = ask("nobody `here`")
    assert not asked and "Couldn't find" in said


def test_typed_serial_is_shown_in_full(ask):
    embed = ask("CW41234567", [_wait("CW41234567", 1)])[1]
    assert "CW41234567" in embed.fields[0].name
