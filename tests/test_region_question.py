"""The "which region did you change to" question: what each answer notes, and whether it goes on to step 2."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

import soap_automation as sa
from serial import read_serial

HELPEE = 5


@pytest.fixture
def press(monkeypatch):
    """Press buttons on the question for a US serial. Returns what happened."""
    seen = SimpleNamespace(notes=[], step2=0, view=None, sent=[], refused=[])

    async def ask(_interaction):
        seen.step2 += 1

    def resolve(_channel, is_resolved):
        seen.notes = [n + sa.RESOLVED if is_resolved(n) else n for n in seen.notes]

    monkeypatch.setattr(sa, "helpee_id", lambda channel: HELPEE)
    monkeypatch.setattr(sa, "entered_serial", AsyncMock(return_value="CW12345678"))
    monkeypatch.setattr(sa, "add_case_note", lambda channel, note: seen.notes.append(note))
    monkeypatch.setattr(sa, "resolve_notes", resolve)
    monkeypatch.setattr(sa, "ask_for_essential", ask)

    def _press(*keys, user=HELPEE):
        async def run():
            for key in keys:
                async def edit(view):
                    seen.view = view

                async def refuse(text, ephemeral):
                    seen.refused.append((text, ephemeral))

                async def send(embed):
                    seen.sent.append(embed)

                interaction = SimpleNamespace(
                    channel=object(), user=SimpleNamespace(id=user),
                    response=SimpleNamespace(edit_message=edit, send_message=refuse),
                    followup=SimpleNamespace(send=send),
                )
                button = next(b for b in sa.RegionChangedView().children if b.custom_id == f"region_changed_{key}")
                await button.callback(interaction)

        asyncio.run(run())
        return seen

    return _press


def test_usual_region_goes_on_without_a_note(press):
    seen = press("japan")
    assert (seen.notes, seen.step2) == ([], 1)
    assert all(b.disabled for b in seen.view.children)
    green = [b.label for b in seen.view.children if b.style == discord.ButtonStyle.success]
    assert green == ["Japan"]


@pytest.mark.parametrize("key, note", [
    ("usa", "Said they changed their console to USA, the same region as their serial"),
    ("korea", "Said they changed their console to Korea"),
    ("unsure", sa.UNSURE_REGION_NOTE),
])
def test_answers_a_soaper_should_see(press, key, note):
    seen = press(key)
    assert (seen.notes, seen.step2) == ([note], 1)


def test_not_changed_stays_open_until_they_change_it(press):
    seen = press("no")
    assert (seen.notes, seen.step2) == ([sa.NOT_CHANGED_NOTE], 0)
    assert [b.label for b in seen.view.children if b.disabled] == ["I haven't changed it"]
    assert "region-changing.html" in seen.sent[0].description
    seen = press("japan")
    assert (seen.notes, seen.step2) == ([sa.NOT_CHANGED_NOTE + sa.RESOLVED], 1)


def test_only_the_helpee_can_answer(press):
    seen = press("japan", user=6)
    assert seen.refused and seen.refused[0][1] is True
    assert (seen.notes, seen.step2, seen.view) == ([], 0, None)


def test_question_layout():
    async def view():
        return sa.RegionChangedView()

    built = asyncio.run(view())
    assert built.is_persistent()
    ids = {b.custom_id for b in built.children}
    assert {"region_changed_usa", "region_changed_europe", "region_changed_japan"} <= ids  # already posted ones
    assert [len(row["components"]) for row in built.to_components()] == [3, 3, 2]
    embed = sa.region_question_embed(read_serial("CB12345678"))
    assert "originally **USA**" in embed.description
    assert embed.title in sa.CLEAN_CHANNEL_TITLES
