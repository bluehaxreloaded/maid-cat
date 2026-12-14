""".undosoap: break a SOAP that shouldn't have happened, and take it off the records.

The console's eShop is locked again: the account on it now is deleted and a new one is made in the console's
original region, so a region changed console's eShop stops working. That's the same eShop delete and region change
a SOAP does, just back to the original region, so it needs no donor and no system transfer. A later SOAP undoes it
with a plain eShop delete.

Like soap-cat's /performsoap, the console can be given as an essential.exefs, a link to one or a .json, and with none
of those the essential.exefs Maidy saved for the channel is used. Without any, only the record is removed.
A system transfer that happened stays done (the helpee's old account stays on the donor), and the donor stays on
cooldown.
"""

import asyncio
import base64
import json
import re
import traceback
from datetime import timezone
from urllib.parse import urlparse

import aiohttp
import discord
from discord.ext import commands
from discord.ext.bridge import BridgeOption

import db
import records
from donor_upload import (
    MAX_JSON_SIZE, SimpleCtrDevice, SoapCodeError, _region_change, json_from_essential, valid_donor,
)
from essential_store import load_essential
from exefs import MAX_ESSENTIAL_SIZE, InvalidEssential
from helpee import helpee_id
from log import log_to_soaper_log
from perms import command_with_perms
from serial import entered_serial, serials_match

CONFIRM_SECONDS = 60
# Country and language for a region, when the console's json doesn't say
REGION_DEFAULTS = {"USA": ("US", "en"), "JPN": ("JP", "ja"), "EUR": ("GB", "en"), "AUS": ("AU", "en"),
                   "KOR": ("KR", "ko"), "TWN": ("TW", "zh"), "CHN": ("CN", "zh")}
MESSAGE_LINK_RE = re.compile(r"^https://(?:\w+\.)?discord(?:app)?\.com/channels/\d+/(\d+)/(\d+)$")
DISCORD_CDN_HOSTS = {"cdn.discordapp.com", "media.discordapp.net"}


class ConsoleError(Exception):
    """The console file given can't be used. The message says why, for the Staff member."""


def original_region(console: str) -> tuple[str, str, str]:
    """The region, country and language the console came with."""
    info = json.loads(console)
    country, language = REGION_DEFAULTS.get(info["region"], ("US", "en"))
    return info["region"], info.get("country") or country, info.get("language") or language


def json_serial(console: str) -> str:
    """The serial in a console's json, from its secinfo."""
    secinfo = base64.b64decode(json.loads(console)["secureinfo"])
    return secinfo[0x102:0x112].replace(b"\x00", b"").decode("ascii", "replace").upper()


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


def _essential_json(data: bytes) -> str:
    if len(data) > MAX_ESSENTIAL_SIZE:
        raise ConsoleError("That essential.exefs is too big.")
    try:
        return json_from_essential(data)
    except InvalidEssential as e:
        raise ConsoleError(f"That isn't a valid essential.exefs: {e}.")


async def _essential_from_link(bot, link: str) -> bytes:
    """An essential.exefs from a message link (its first .exefs attachment) or a Discord file link."""
    link = link.strip("<> ")
    if match := MESSAGE_LINK_RE.match(link):
        try:
            channel = bot.get_channel(int(match.group(1))) or await bot.fetch_channel(int(match.group(1)))
            message = await channel.fetch_message(int(match.group(2)))
        except discord.HTTPException:
            raise ConsoleError("Couldn't open that message.")
        for attachment in message.attachments:
            if attachment.filename.lower().endswith(".exefs"):
                return await attachment.read()
        raise ConsoleError("That message has no .exefs attached.")
    if urlparse(link).hostname in DISCORD_CDN_HOSTS:
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
                async with session.get(link) as response:
                    if response.status != 200:
                        raise ConsoleError(f"Couldn't download that file (HTTP {response.status}).")
                    return await response.content.read(MAX_ESSENTIAL_SIZE + 1)
        except aiohttp.ClientError:
            raise ConsoleError("Couldn't download that file.")
    raise ConsoleError("The link must be to a Discord message or a Discord file.")


async def given_console(bot, essential: discord.Attachment | None, link: str | None,
                        console_file: discord.Attachment | None) -> str | None:
    """The console's json from whichever of the three was given, in /performsoap's order. None if none was."""
    if essential is not None:
        if not essential.filename.lower().endswith(".exefs"):
            raise ConsoleError("essential_exefs must be a .exefs file.")
        if essential.size > MAX_ESSENTIAL_SIZE:
            raise ConsoleError("That essential.exefs is too big.")
        return _essential_json(await essential.read())
    if link:
        return _essential_json(await _essential_from_link(bot, link))
    if console_file is not None:
        if not console_file.filename.lower().endswith(".json") or console_file.size > MAX_JSON_SIZE:
            raise ConsoleError("console_json must be a .json file.")
        try:
            console = (await console_file.read()).decode("utf-8")
        except UnicodeDecodeError:
            raise ConsoleError("That .json couldn't be read.")
        if not valid_donor(console) or "secureinfo" not in json.loads(console):
            raise ConsoleError("That .json is missing the console's OTP, secinfo, movable.sed or region.")
        return console
    return None


def stored_console(channel_id: int, user_id: int | None) -> str | None:
    """The console's json from the essential.exefs Maidy saved for the channel."""
    data = load_essential(channel_id, user_id)
    if data is None:
        return None
    try:
        return json_from_essential(data)
    except InvalidEssential:
        return None


class UndoSoapView(discord.ui.View):
    def __init__(self, cog, ctx, channel, transfer: dict | None, console: str | None):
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
                        + ("\nThe SOAP is still recorded." if self.transfer else "")
                        + " Try again, or ask a Developer.",
                        color=discord.Color.red(),
                    ),
                )
                return
        else:
            await interaction.response.defer()

        removed = False
        if self.transfer:
            removed = await records.remove_transfer(self.transfer, self.channel.id)
            if not removed:
                await interaction.edit_original_response(
                    content="That SOAP was already removed, or the database couldn't be reached."
                    + (f" The eShop was still locked to {locked}." if locked else ""),
                    embed=None, view=None,
                )
                return
        tracker = self.cog.bot.get_cog("TrackerCog")
        if removed and tracker:
            tracker.decrement_soap_count()

        if locked and removed:
            title = f"SOAP undone, eShop locked to {locked}"
        elif locked:
            title = f"eShop locked to {locked}"
        else:
            title = "SOAP record removed"
        embed = discord.Embed(
            title=title,
            description="\n".join(transfer_lines(self.transfer)) if self.transfer else None,
            color=discord.Color.green(),
        )
        embed.set_footer(
            text="Their eShop works again after another SOAP." if locked
            else "Only the record was removed. No console was given or saved, so the eShop wasn't touched."
        )
        await interaction.edit_original_response(content=None, embed=embed, view=None)
        if removed and tracker and interaction.guild:
            await tracker.update_trackers(interaction.guild)
        await log_to_soaper_log(
            self.ctx,
            (f"Undid the SOAP in #{self.channel.name}" if removed else f"Locked the eShop for #{self.channel.name}")
            + (f", eShop locked to {locked}" if locked and removed else ""),
        )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, button: discord.ui.Button, interaction: discord.Interaction):
        self.stop()
        await interaction.response.edit_message(content="Nothing was changed.", embed=None, view=None)


class UndoSoapCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @command_with_perms(
        min_role="Staff",
        name="undosoap",
        aliases=["unsoap"],
        help="Breaks a SOAP: locks the eShop to the console's region and removes the record",
    )
    async def undosoap(
        self,
        ctx,
        serial: BridgeOption(
            str, "The serial on the sticker, uses the helpee's if blank, 'skip' to skip the check", required=False
        ) = None,
        essential_exefs_link: BridgeOption(str, "A link to the console's essential.exefs", required=False) = None,
        channel: BridgeOption(discord.TextChannel, "The SOAP channel, if not this one", required=False) = None,
        essential_exefs: BridgeOption(
            discord.Attachment, "The console's essential.exefs, uses the one Maidy saved if blank", required=False
        ) = None,
        console_json: BridgeOption(discord.Attachment, "The console's .json", required=False) = None,
    ):
        channel = channel or ctx.channel
        # Typed commands take their files from the message: an .exefs or a .json
        message = getattr(ctx, "message", None)
        if message is not None:
            for attachment in message.attachments:
                name = attachment.filename.lower()
                if name.endswith(".exefs") and essential_exefs is None:
                    essential_exefs = attachment
                elif name.endswith(".json") and console_json is None:
                    console_json = attachment
        if hasattr(ctx, "defer"):
            await ctx.defer(ephemeral=True)

        transfer = await records.latest_soap(channel.id) if db.enabled() else None
        user_id = transfer["user_id"] if transfer else helpee_id(channel)
        if SimpleCtrDevice is None:
            console, given = None, False
        else:
            try:
                console = await given_console(self.bot, essential_exefs, essential_exefs_link, console_json)
            except ConsoleError as e:
                await ctx.respond(str(e), ephemeral=True)
                return
            given = console is not None
            if not given:
                console = await asyncio.to_thread(stored_console, channel.id, user_id)

        # A file given by hand has to be the right console, the same check as /performsoap
        if given and (serial or "").strip().lower() != "skip":
            expected = serial or (transfer["serial"] if transfer else None) or await entered_serial(channel)
            if not expected:
                await ctx.respond(
                    "There's no serial for this channel to check the file against. Give the serial, or `skip`.",
                    ephemeral=True,
                )
                return
            in_file = json_serial(console)
            if not serials_match(expected, in_file):
                await ctx.respond(
                    f"The serials don't match, so nothing was done.\nFile: `{in_file}`\nExpected: `{expected.upper()}`",
                    ephemeral=True,
                )
                return

        if not transfer and not console:
            await ctx.respond(
                f"There's no SOAP recorded for {channel.mention} and no console to lock. "
                "Give its essential.exefs, a link to it, or its .json.",
                ephemeral=True,
            )
            return

        lines = transfer_lines(transfer) if transfer else [f"No SOAP is recorded for {channel.mention}."]
        if console:
            region = original_region(console)[0]
            lines += [
                "",
                f"The eShop of console `{json_serial(console)}` will be locked to its original region, **{region}**. "
                "The eShop account on it now is deleted and a new one is made, so a region changed console's eShop "
                "stops working until it's SOAPed again.",
            ]
        else:
            lines += ["", "No console was given and none is saved for this channel, so only the record can be "
                          "removed. The eShop won't be touched."]
        if console and transfer:
            title = "Undo this SOAP?"
        elif console:
            title = "Lock this console's eShop?"
        else:
            title = "Remove this SOAP record?"
        embed = discord.Embed(title=title, description="\n".join(lines), color=discord.Color.orange())
        if transfer:
            embed.set_footer(text="It also comes off the counters and stats. A system transfer that happened stays done.")
        await ctx.respond(embed=embed, view=UndoSoapView(self, ctx, channel, transfer, console), ephemeral=True)


def setup(bot):
    bot.add_cog(UndoSoapCog(bot))
