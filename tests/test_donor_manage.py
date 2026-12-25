"""/soapcheck and /donor read the donor pool the same way soap-cat picks from it."""

import asyncio

import donor_manage
from donor_manage import DONOR_COOLDOWN, DonorView, donor_embed, donor_state, name_problem, pool_pages

NOW = 2_000_000_000


def donor(name="blue_1", status=0, last=0, **extra):
    return {"name": name, "status": status, "last_transferred": last, "uploader": "5", "note": "None", **extra}


def test_states():
    assert donor_state(donor(), NOW) == "ready"
    assert donor_state(donor(last=None), NOW) == "ready"
    assert donor_state(donor(last=NOW - DONOR_COOLDOWN), NOW) == "cooling"  # soap-cat needs it to be past a week
    assert donor_state(donor(last=NOW - DONOR_COOLDOWN - 1), NOW) == "ready"
    assert [donor_state(donor(status=s), NOW) for s in (1, 3, 5, 4)] == ["disabled", "broken", "in_use", "unknown"]


def test_pool_pages_order_and_split():
    donors = [donor("off", 1), donor("late", last=NOW - 10), donor("soon", last=NOW - 1000), donor("go")]
    text = pool_pages(donors, NOW)[0].description
    assert text.index("`go`") < text.index("`soon`") < text.index("`late`") < text.index("`off`")
    pages = pool_pages([donor("n" * 20 + str(i), last=NOW - i) for i in range(45)], NOW)
    assert len(pages) == 3 and all(len(p.description) < 4096 for p in pages)
    assert "Page 3 of 3" in pages[2].footer.text
    assert "no donors" in pool_pages([], NOW)[0].description


def test_name_problem():
    assert name_problem("blue_1") is None
    assert name_problem("") and name_problem("a" * 25) and name_problem("a`b") and name_problem("a\nb")


def test_embed_with_missing_details():
    embed = donor_embed(donor(uploader=None, note=None, last=None), NOW)
    assert [f.value for f in embed.fields] == ["Unknown", "Never", "None"]


def test_buttons_for_each_status():
    async def buttons(status):
        view = DonorView(donor(status=status))
        return view.toggle.label, view.rename.disabled

    async def run():
        return [await buttons(s) for s in (0, 1, 3, 5)]

    assert asyncio.run(run()) == [("Disable", False), ("Enable", False), ("Enable", False), ("Disable Anyway", True)]


def test_donors_and_its_other_names():
    """/donors and /soapcheck are the pool; .donors in chat is still how to donate a console, now also /donate."""
    import discord
    from discord.ext import bridge

    async def load():
        bot = bridge.Bot(command_prefix=".", intents=discord.Intents.default())
        for name in ("donor_manage", "text_commands"):
            bot.load_extension(name)
        return bot

    bot = asyncio.run(load())
    slash = [c.name for c in bot.pending_application_commands]
    assert all(slash.count(name) == 1 for name in ("donors", "soapcheck", "donor", "donate"))
    assert bot.get_command("donors") is bot.get_command("donate")
