""".undosoap: break a SOAP that shouldn't have happened, and take it off the records.

While the helpee's essential.exefs is still saved, the console's eShop is locked again: the account on it now is
deleted and a new one is made in the console's original region, so a region changed console's eShop stops working.
That's the same eShop delete and region change a SOAP does, just back to the original region, so it needs no donor
and no system transfer. A later SOAP undoes it with a plain eShop delete.

A system transfer that happened stays done (the helpee's old account stays on the donor), and the donor stays on
cooldown. Without the essential.exefs only the record is removed.
"""

import asyncio
import json
import traceback
from datetime import timezone

import discord
from discord.ext import commands
from discord.ext.bridge import BridgeOption

import db
import records
from donor_upload import SimpleCtrDevice, SoapCodeError, _region_change, json_from_essential
from essential_store import load_essential
from exefs import InvalidEssential
from log import log_to_soaper_log
from perms import command_with_perms

CONFIRM_SECONDS = 60
# Country and language for a region, when the console's json doesn't say
REGION_DEFAULTS = {"USA": ("US", "en"), "JPN": ("JP", "ja"), "EUR": ("GB", "en"), "AUS": ("AU", "en"),
                   "KOR": ("KR", "ko"), "TWN": ("TW", "zh"), "CHN": ("CN", "zh")}


def console_json(channel_id: int, user_id: int) -> str | None:
    """The cleaninty json of the helpee's console, from the essential.exefs saved for the channel."""
    if SimpleCtrDevice is None:
        return None
    data = load_essential(channel_id, user_id)
    if data is None:
        return None
    try:
        return json_from_essential(data)
    except InvalidEssential:
        return None


def original_region(console: str) -> tuple[str, str, str]:
    """The region, country and language the console came with."""
    info = json.loads(console)
    country, language = REGION_DEFAULTS.get(info["region"], ("US", "en"))
    return info["region"], info.get("country") or country, info.get("language") or language


def transfer_lines(transfer: dict) -> list[str]:
    """What a Soaper needs to recognise the SOAP before removing it."""
    at = int(transfer["completed_at"].replace(tzinfo=timezone.utc).timestamp())
    how = "Lottery" if transfer["outcome"] == "lottery" else transfer["method"].capitalize()
    lines = [f"**Helpee:** <@{transfer['user_id']}>", f"**Done:** <t:{at}:f> (<t:{at}:R>)", f"**How:** {how}"]
    if transfer["soaper_id"]:
        lines.append(f"**Soaper:** <@{transfer['soaper_id']}>")
    if transfer["serial"]:
        lines.append(f"**Serial:** `{transfer['serial']}`")
    if transfer["donor"]:
        lines.append(f"**Donor:** `{transfer['donor']}`")
    return lines


class UndoSoapView(discord.ui.View):
    def __init__(self, cog, ctx, channel: discord.abc.GuildChannel, transfer: dict, console: str | None):
        super().__init__(timeout=CONFIRM_SECONDS, disable_on_timeout=True)
        self.cog, self.ctx, self.channel, self.transfer, self.console = cog, ctx, channel, transfer, console

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message("Only the person who ran this can use these buttons.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Undo it", style=discord.ButtonStyle.danger)
    async def confirm(self, button: discord.ui.Button, interaction: discord.Interaction):
        self.stop()
        locked = None
        if self.console:
            region = original_region(self.console)
            await interaction.response.edit_message(
                embed=discord.Embed(title=f"Locking the eShop to {region[0]}...", color=discord.Color.orange()),
                view=None,
            )
            try:
                await asyncio.to_thread(_region_change, self.console, *region)
                locked = region[0]
            except Exception as e:
                if not isinstance(e, SoapCodeError):
                    traceback.print_exc()
                code = getattr(e, "soaperrorcode", None)
                await interaction.edit_original_response(
                    content=None,
                    embed=discord.Embed(
                        title="Couldn't lock the eShop",
                        description=(f"Nintendo's servers refused it (error {code})." if code else f"{e}")
                        + "\nThe SOAP is still recorded. Try again, or ask a Developer.",
                        color=discord.Color.red(),
                    ),
                )
                return
        else:
            await interaction.response.defer()
        if not await records.remove_transfer(self.transfer, self.channel.id):
            await interaction.edit_original_response(
                content="That SOAP was already removed, or the database couldn't be reached."
                + (f" The eShop was still locked to {locked}." if locked else ""),
                embed=None, view=None,
            )
            return
        tracker = self.cog.bot.get_cog("TrackerCog")
        if tracker:
            tracker.decrement_soap_count()
        embed = discord.Embed(
            title=f"SOAP undone, eShop locked to {locked}" if locked else "SOAP record removed",
            description="\n".join(transfer_lines(self.transfer)),
            color=discord.Color.green(),
        )
        embed.set_footer(
            text="Their eShop works again after another SOAP." if locked
            else "Only the record was removed. The essential.exefs is gone, so the eShop wasn't touched."
        )
        await interaction.edit_original_response(content=None, embed=embed, view=None)
        if tracker and interaction.guild:
            await tracker.update_trackers(interaction.guild)
        await log_to_soaper_log(
            self.ctx, f"Undid the SOAP in #{self.channel.name}" + (f", eShop locked to {locked}" if locked else "")
        )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, button: discord.ui.Button, interaction: discord.Interaction):
        self.stop()
        await interaction.response.edit_message(content="Nothing was removed.", embed=None, view=None)


class UndoSoapCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @command_with_perms(
        min_role="Staff",
        name="undosoap",
        aliases=["unsoap"],
        help="Breaks a channel's last SOAP: locks the eShop to the console's region and removes the record",
    )
    async def undosoap(
        self,
        ctx,
        channel: BridgeOption(
            discord.TextChannel, "The SOAP channel, if not this one", required=False
        ) = None,
    ):
        channel = channel or ctx.channel
        if not db.enabled():
            await ctx.respond("Undoing a SOAP needs the database, which isn't set up.", ephemeral=True)
            return
        transfer = await records.latest_soap(channel.id)
        if not transfer:
            await ctx.respond(f"There's no SOAP recorded for {channel.mention}.", ephemeral=True)
            return
        console = await asyncio.to_thread(console_json, channel.id, transfer["user_id"])
        lines = transfer_lines(transfer)
        if console:
            region = original_region(console)[0]
            lines += [
                "",
                f"Their eShop will be locked to the console's original region, **{region}**. The eShop account on "
                "the console now is deleted and a new one is made, so a region changed console's eShop stops "
                "working until it's SOAPed again.",
            ]
        else:
            lines += ["", "Their essential.exefs isn't saved anymore, so only the record can be removed. "
                          "The eShop won't be touched."]
        embed = discord.Embed(
            title="Undo this SOAP?" if console else "Remove this SOAP record?",
            description="\n".join(lines),
            color=discord.Color.orange(),
        )
        embed.set_footer(text="It also comes off the counters and stats. A system transfer that happened stays done.")
        await ctx.respond(embed=embed, view=UndoSoapView(self, ctx, channel, transfer, console), ephemeral=True)


def setup(bot):
    bot.add_cog(UndoSoapCog(bot))
