"""/donors (or /soapcheck) and /donor: see soap-cat's donor pool, and rename a donor or turn it on and off.
These used to be soap-cat's /soapcheck, /donorinfo, /renamedonor, /disabledonor and /enabledonor.

Maidy and soap-cat share the database, so changes here apply to soap-cat's next SOAP. /uploaddonor is in donor_upload.py.
"""

import time

import discord
from discord.ext import commands

import db
from donor_upload import DONOR_COOLDOWN, NAME_MAX, STATUS_BROKEN, STATUS_IN_USE, STATUS_READY, _is_soaper
from log import log_to_soaper_log

STATUS_DISABLED = 1
OFF = (STATUS_DISABLED, STATUS_BROKEN)
PAGE_SIZE = 20
VIEW_SECONDS = 600
NOT_SOAPER = "You must be a Soaper or higher to use this."
NO_DATABASE = "The database isn't responding, so donors can't be checked right now. Please try again in a minute."

# What each state is called, in the order /donors lists them
STATES = {
    "ready": "✅ Ready",
    "cooling": "⏳ Cooling Down",
    "in_use": "🫧 In Use",
    "broken": "💥 Broken",
    "disabled": "⛔ Disabled",
    "unknown": "❔ Unknown",
}


def ready_at(donor: dict) -> int:
    """When a donor's week of cooldown is over, as a Unix time."""
    return int(donor["last_transferred"] or 0) + DONOR_COOLDOWN


def donor_state(donor: dict, now: float) -> str:
    """Which of STATES a donor is in. A ready one only counts once it's off cooldown, the same as soap-cat picks them."""
    if donor["status"] == STATUS_READY:
        return "ready" if ready_at(donor) < now else "cooling"
    return {STATUS_IN_USE: "in_use", STATUS_BROKEN: "broken", STATUS_DISABLED: "disabled"}.get(donor["status"], "unknown")


def pool_pages(donors: list[dict], now: float) -> list[discord.Embed]:
    """The whole pool for /donors: ready donors first, then cooling down ones by how soon they're ready."""
    order = list(STATES)
    rows = sorted(((donor_state(d, now), d) for d in donors), key=lambda r: (order.index(r[0]), ready_at(r[1]), r[1]["name"]))
    counts = {state: sum(1 for s, _ in rows if s == state) for state in STATES}
    summary = " · ".join(f"{STATES[s]}: **{n}**" for s, n in counts.items() if n or s == "ready")
    pages = []
    for start in range(0, max(len(rows), 1), PAGE_SIZE):
        lines, last = [], None
        for state, donor in rows[start : start + PAGE_SIZE]:
            if state != last:
                lines.append(f"\n**{STATES[state]}**")
                last = state
            when = f" <t:{ready_at(donor)}:R>" if state == "cooling" else ""
            lines.append(f"`{donor['name']}`{when}")
        embed = discord.Embed(
            title="🎁 Donor Consoles",
            description=summary + "\n" + ("\n".join(lines) or "\nThere are no donors."),
            color=discord.Color.green() if counts["ready"] else discord.Color.orange(),
        )
        pages.append(embed)
    for number, embed in enumerate(pages, 1):
        page = f"Page {number} of {len(pages)} · " if len(pages) > 1 else ""
        embed.set_footer(text=f"{page}{len(rows)} donors in total. Use /donor to see or change one.")
    return pages


def donor_embed(donor: dict, now: float) -> discord.Embed:
    state = donor_state(donor, now)
    explained = {
        "ready": "It can be used right away.",
        "cooling": f"It can be used <t:{ready_at(donor)}:R>.",
        "in_use": "A SOAP is using it. If no SOAP is running, one failed partway and left it like this: "
        "disable it, then enable it to use it again.",
        "broken": "It was turned off automatically after an error. It can be enabled to try it again.",
        "disabled": "A Soaper turned it off, so SOAPs won't use it.",
        "unknown": f"Its status is {donor['status']}, which isn't one Maidy knows.",
    }[state]
    color = {"ready": discord.Color.green(), "cooling": discord.Color.blue(), "in_use": discord.Color.blue()}
    embed = discord.Embed(
        title=f"🎁 {donor['name']}",
        description=f"**{STATES[state]}**\n{explained}",
        color=color.get(state, discord.Color.orange()),
    )
    uploader = str(donor["uploader"] or "")
    last = int(donor["last_transferred"] or 0)
    embed.add_field(name="Uploaded By", value=f"<@{uploader}>" if uploader.isdigit() else "Unknown", inline=True)
    embed.add_field(name="Last Transfer", value=f"<t:{last}:f>" if last else "Never", inline=True)
    embed.add_field(name="Note", value=donor["note"] or "None", inline=False)
    return embed


def name_problem(name: str) -> str | None:
    """Why a donor can't be called this, or None if it can."""
    if not name:
        return "A donor needs a name."
    if len(name) > NAME_MAX:
        return f"Donor names can be up to {NAME_MAX} characters."
    if "`" in name or not name.isprintable():
        return "Donor names can't have backticks or special characters in them."
    return None


async def get_donor(name: str) -> dict | None:
    return await db.fetchone(
        "SELECT name, last_transferred, uploader, note, status FROM donors WHERE name = %s", (name.strip(),)
    )


async def set_status(name: str, old: int, new: int) -> bool:
    """Change a donor's status, only if it's still what the Soaper was shown (a SOAP could have just claimed it)."""
    return bool(await db.execute("UPDATE donors SET status = %s WHERE name = %s AND status = %s", (new, name, old)))


async def rename_donor(old: str, new: str) -> str | None:
    """Rename a donor. Returns why it couldn't be, or None if it was. Not while it's in use: soap-cat saves the
    donor by name when the SOAP finishes, so a rename partway would lose what the SOAP changed."""
    if problem := name_problem(new):
        return problem
    if new == old:
        return "That's already its name."
    taken = await db.fetchone("SELECT name FROM donors WHERE name = %s", (new,))
    if taken and taken["name"] != old:  # finds itself when only the capitals change
        return f"There's already a donor named `{taken['name']}`."
    if await db.execute(
        "UPDATE donors SET name = %s WHERE name = %s AND status <> %s", (new, old, STATUS_IN_USE)
    ):
        return None
    return "It's in use or was just changed by someone else, so it wasn't renamed."


async def donor_names(ctx: discord.AutocompleteContext) -> list[str]:
    """Donor names containing what's been typed so far, ones that start with it first."""
    if not _is_soaper(ctx.interaction.user) or not db.enabled():
        return []
    typed = (ctx.value or "").strip().lower()
    try:
        names = [r["name"] for r in await db.fetchall("SELECT name FROM donors ORDER BY name")]
    except Exception:
        return []
    return sorted((n for n in names if typed in n.lower()), key=lambda n: not n.lower().startswith(typed))[:25]


async def _log(ctx, title: str):
    try:
        await log_to_soaper_log(ctx, title)
    except Exception as e:  # the change is already made, so don't make it look like it failed
        print(f"Could not log \"{title}\": {e!r}")


class _SoaperView(discord.ui.View):
    """Buttons on a message only the Soaper who asked can see. Turned off once Discord stops letting it be edited."""

    def __init__(self):
        super().__init__(timeout=VIEW_SECONDS)
        self.ctx = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if _is_soaper(interaction.user):
            return True
        await interaction.response.send_message(NOT_SOAPER, ephemeral=True)
        return False

    async def on_error(self, error: Exception, item, interaction: discord.Interaction):
        print(f"Donor button failed: {error!r}")
        send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
        await send("Something went wrong, so check the donor before trying again.", ephemeral=True)

    async def on_timeout(self):
        self.disable_all_items()
        try:
            await self.ctx.edit(view=self)
        except (AttributeError, discord.HTTPException):
            pass  # the message was dismissed


class PoolView(_SoaperView):
    def __init__(self, pages: list[discord.Embed]):
        super().__init__()
        self.pages = pages
        self.index = 0
        self._update()

    def _update(self):
        self.previous_page.disabled = self.index == 0
        self.next_page.disabled = self.index == len(self.pages) - 1

    async def _show(self, interaction: discord.Interaction, index: int):
        self.index = max(0, min(index, len(self.pages) - 1))
        self._update()
        await interaction.response.edit_message(embed=self.pages[self.index], view=self)

    @discord.ui.button(emoji="⬅️", style=discord.ButtonStyle.secondary)
    async def previous_page(self, button: discord.ui.Button, interaction: discord.Interaction):
        await self._show(interaction, self.index - 1)

    @discord.ui.button(emoji="➡️", style=discord.ButtonStyle.secondary)
    async def next_page(self, button: discord.ui.Button, interaction: discord.Interaction):
        await self._show(interaction, self.index + 1)


class RenameModal(discord.ui.Modal):
    def __init__(self, view: "DonorView"):
        super().__init__(title="Rename Donor")
        self.donor_view = view
        self.add_item(discord.ui.InputText(label="New name", value=view.donor["name"], max_length=NAME_MAX))

    async def callback(self, interaction: discord.Interaction):
        old, new = self.donor_view.donor["name"], (self.children[0].value or "").strip()
        problem = await rename_donor(old, new)
        if problem:
            await interaction.response.send_message(problem, ephemeral=True)
            return
        await self.donor_view.refresh(interaction, new)
        await _log(interaction, f"Renamed donor {old} to {new}")

    async def on_error(self, error: Exception, interaction: discord.Interaction):
        await self.donor_view.on_error(error, None, interaction)


class DonorView(_SoaperView):
    """Rename and Enable/Disable under /donor."""

    def __init__(self, donor: dict):
        super().__init__()
        self._set(donor)

    def _set(self, donor: dict):
        self.donor = donor
        in_use, off = donor["status"] == STATUS_IN_USE, donor["status"] in OFF
        self.rename.disabled = in_use
        self.toggle.label = "Enable" if off else "Disable Anyway" if in_use else "Disable"
        self.toggle.style = discord.ButtonStyle.success if off else discord.ButtonStyle.danger

    async def refresh(self, interaction: discord.Interaction, name: str):
        """Show the donor as it is now."""
        donor = await get_donor(name)
        if donor is None:
            self.disable_all_items()
            await interaction.response.edit_message(
                content=f"`{name}` isn't in the pool anymore. It may have been renamed.", embed=None, view=self
            )
            return
        self._set(donor)
        await interaction.response.edit_message(embed=donor_embed(donor, time.time()), view=self)

    @discord.ui.button(label="Rename", emoji="✏️", style=discord.ButtonStyle.secondary)
    async def rename(self, button: discord.ui.Button, interaction: discord.Interaction):
        await interaction.response.send_modal(RenameModal(self))

    @discord.ui.button(label="Disable", style=discord.ButtonStyle.danger)
    async def toggle(self, button: discord.ui.Button, interaction: discord.Interaction):
        name, status = self.donor["name"], self.donor["status"]
        turning_on = status in OFF
        changed = await set_status(name, status, STATUS_READY if turning_on else STATUS_DISABLED)
        await self.refresh(interaction, name)
        if changed:
            was = " (it was marked in use)" if status == STATUS_IN_USE else ""
            await _log(interaction, f"{'Enabled' if turning_on else 'Disabled'} donor {name}{was}")
        else:
            await interaction.followup.send(
                "It changed since you opened this, so nothing was done. This is how it is now.", ephemeral=True
            )


class DonorManageCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def _ready(self, ctx: discord.ApplicationContext) -> bool:
        """Check who's asking and defer. False if they've been told why they can't use it."""
        if not _is_soaper(ctx.author):
            await ctx.respond(NOT_SOAPER, ephemeral=True)
            return False
        if not db.enabled():
            await ctx.respond("The donor pool isn't set up on this bot. Ask a Developer.", ephemeral=True)
            return False
        await ctx.defer(ephemeral=True)
        return True

    @discord.slash_command(name="donors", description="See which donors are ready for a SOAP")
    async def donors(self, ctx: discord.ApplicationContext):
        await self._show_pool(ctx)

    # Slash commands can't have aliases, so soap-cat's old name for it is its own command
    @discord.slash_command(name="soapcheck", description="See which donors are ready for a SOAP (same as /donors)")
    async def soapcheck(self, ctx: discord.ApplicationContext):
        await self._show_pool(ctx)

    async def _show_pool(self, ctx: discord.ApplicationContext):
        if not await self._ready(ctx):
            return
        try:
            donors = await db.fetchall("SELECT name, last_transferred, status FROM donors")
        except Exception as e:
            print(f"/donors could not read the donors: {e!r}")
            await ctx.respond(NO_DATABASE, ephemeral=True)
            return
        pages = pool_pages(donors, time.time())
        if len(pages) == 1:
            await ctx.respond(embed=pages[0], ephemeral=True)
            return
        view = PoolView(pages)
        view.ctx = ctx
        await ctx.respond(embed=pages[0], view=view, ephemeral=True)

    @discord.slash_command(name="donor", description="See a donor, rename it, or turn it on or off")
    @discord.option("name", str, description="The donor's name", autocomplete=donor_names)
    async def donor(self, ctx: discord.ApplicationContext, name: str):
        if not await self._ready(ctx):
            return
        try:
            donor = await get_donor(name)
        except Exception as e:
            print(f"/donor could not read the donor: {e!r}")
            await ctx.respond(NO_DATABASE, ephemeral=True)
            return
        if donor is None:
            await ctx.respond("There's no donor with that name. Use `/donors` to see them all.", ephemeral=True)
            return
        view = DonorView(donor)
        view.ctx = ctx
        await ctx.respond(embed=donor_embed(donor, time.time()), view=view, ephemeral=True)


def setup(bot):
    bot.add_cog(DonorManageCog(bot))
