"""/checkconsole (or /checkserial and /checkreg): what's in a console's file, and its eShop account on Nintendo's
servers. The last two used to be soap-cat's.

Takes an essential.exefs, a cleaninty .json, a SecureInfo file or a link to an essential.exefs, and with none of those
uses the one Maidy saved for the channel. A serial number goes to .validateserial. It only reads: nothing on the console
or its account changes.
"""

import asyncio
import base64
import json
import traceback

import discord
from discord.ext import commands
from discord.ext.bridge import BridgeOption

from donor_upload import MAX_JSON_SIZE, SimpleCtrDevice, _is_soaper, json_from_essential
from eshop_check import check_eshop
from essential_store import load_essential
from exefs import (
    KNOWN_FILES, InvalidEssential, console_fingerprint, console_id, read_essential, secinfo_signed, serial_from_secinfo,
)
from helpee import helpee_id
from perms import command_with_perms
from serial import describe_serial, read_serial
from undo_soap import ConsoleError, _essential_from_link

ACCOUNT_STATUS = {
    "R": "✅ Registered",
    "T": "✅ Registered, from a system transfer",
    "P": "⏳ Waiting to finish a system transfer",
    "U": "➖ No account",
}
NOTHING_GIVEN = (
    "There's no console saved for this channel. Attach its essential.exefs, .json or SecureInfo file, "
    "or give a link or a serial number."
)


def read_console(data: bytes, filename: str) -> dict:
    """What a console file has: its secinfo, and if it has enough to ask Nintendo about it, its cleaninty json.
    Raises ConsoleError if it isn't one."""
    if filename.lower().endswith(".json"):
        try:
            console = data.decode("utf-8")
            secinfo = base64.b64decode(json.loads(console)["secureinfo"])
        except (ValueError, TypeError, KeyError):
            raise ConsoleError("That .json isn't a console's.")
        if len(secinfo) != KNOWN_FILES["secinfo"]:
            raise ConsoleError("That .json has the wrong size secinfo.")
        return {"secinfo": secinfo, "json": console, "id": None}
    if len(data) == KNOWN_FILES["secinfo"]:  # SecureInfo_A or secinfo.bin, which has nothing else to check it by
        return {"secinfo": data, "json": None, "id": None}
    try:
        files = read_essential(data)
    except InvalidEssential as e:
        raise ConsoleError(f"That isn't a valid essential.exefs: {e}.")
    console = None
    if SimpleCtrDevice is not None:
        try:
            console = json_from_essential(data)
        except InvalidEssential:
            pass  # the serial can still be read, for example when the OTP isn't decrypted right
    return {"secinfo": files["secinfo"], "json": console, "id": console_id(console_fingerprint(files["otp"]))}


def console_embed(console: dict, eshop: dict | None, problem: str | None) -> discord.Embed:
    serial = serial_from_secinfo(console["secinfo"])
    label = describe_serial(info) if (info := read_serial(serial)) else None
    signed = secinfo_signed(console["secinfo"])
    if signed is False:
        color = discord.Color.red()
    elif problem or (eshop and eshop["expired"]):
        color = discord.Color.orange()
    else:
        color = discord.Color.green()
    embed = discord.Embed(
        title="🖥️ Console Check", description=f"`{serial or 'No serial'}`" + (f" · {label}" if label else ""), color=color
    )
    if signed is not None:
        embed.add_field(name="Signed by Nintendo", value="✅ Yes" if signed else "❌ No", inline=True)
    if eshop:
        embed.add_field(name="Console Region", value=eshop["console_region"] or "Unknown", inline=True)
        status = eshop["status"]
        embed.add_field(
            name="eShop Account", value=f"{ACCOUNT_STATUS.get(status, '⚠️ Unknown')} (`{status}`)", inline=True
        )
        if eshop["has_account"]:
            embed.add_field(name="Registration", value="⚠️ Expired" if eshop["expired"] else "✅ Valid", inline=True)
        where = [str(eshop[key]) for key in ("region", "country", "language") if eshop[key]]
        embed.add_field(name="eShop Region", value=" · ".join(where) or "None", inline=True)
    if problem:
        embed.add_field(name="eShop Account", value=problem, inline=False)
    if console["id"]:
        embed.set_footer(text=f"Console ID {console['id']}")
    return embed


class ConsoleCheckCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @command_with_perms(
        min_role="Soaper",
        name="checkconsole",
        aliases=["checkserial", "checkreg"],
        help="Check a console's serial, region and eShop account from its file",
    )
    async def checkconsole(
        self,
        ctx,
        *,
        search: BridgeOption(str, "A serial number, or a link to an essential.exefs", required=False) = None,
        file: BridgeOption(
            discord.Attachment, "essential.exefs, .json or SecureInfo, uses this channel's if blank", required=False
        ) = None,
    ):
        message = getattr(ctx, "message", None)
        if message is not None and message.attachments:  # typed commands take the file from the message
            file = message.attachments[0]
        await self._check(ctx, search, file)

    # Slash commands can't have aliases, so soap-cat's old names are their own commands
    @discord.slash_command(name="checkserial", description="Check a console from its file (same as /checkconsole)")
    @discord.option("infile", discord.Attachment, required=False, description="essential.exefs, .json or SecureInfo")
    async def checkserial_slash(self, ctx: discord.ApplicationContext, infile: discord.Attachment = None):
        await self._check_slash(ctx, infile)

    @discord.slash_command(name="checkreg", description="Check a console from its file (same as /checkconsole)")
    @discord.option("jsonfile", discord.Attachment, required=False, description="essential.exefs, .json or SecureInfo")
    async def checkreg_slash(self, ctx: discord.ApplicationContext, jsonfile: discord.Attachment = None):
        await self._check_slash(ctx, jsonfile)

    async def _check_slash(self, ctx: discord.ApplicationContext, file: discord.Attachment | None):
        if not _is_soaper(ctx.author):
            await ctx.respond("You must be a Soaper or higher to use this.", ephemeral=True)
            return
        await self._check(ctx, None, file)

    async def _check(self, ctx, search: str | None, file: discord.Attachment | None):
        if hasattr(ctx, "defer"):
            await ctx.defer(ephemeral=True)
        search = (search or "").strip()
        try:
            if file is not None:
                if file.size > MAX_JSON_SIZE:
                    raise ConsoleError("That file is too big to be a console's.")
                console = read_console(await file.read(), file.filename)
            elif search and read_serial(search):
                return await self.bot.get_cog("SerialCog").check_serial(ctx, search)
            elif search:
                console = read_console(await _essential_from_link(self.bot, search), "essential.exefs")
            else:
                saved = load_essential(ctx.channel.id, helpee_id(ctx.channel))
                if saved is None:  # no file yet, but step 1 may be done
                    return await self.bot.get_cog("SerialCog").check_serial(ctx, None, missing=NOTHING_GIVEN)
                console = read_console(saved, "essential.exefs")
        except ConsoleError as e:
            await ctx.respond(str(e), ephemeral=True)
            return

        eshop = problem = None
        if console["json"] is None:
            problem = "Not checked, this file only has the serial and region"
            if console["id"]:
                problem = "Not checked, the OTP couldn't be read"
        elif SimpleCtrDevice is None:
            problem = "Not checked, cleaninty isn't set up on this bot"
        else:
            try:
                eshop = await asyncio.to_thread(check_eshop, console["json"])
            except Exception as e:
                traceback.print_exc()
                problem = f"Couldn't check: {str(e)[:300] or type(e).__name__}"
        await ctx.respond(embed=console_embed(console, eshop, problem), ephemeral=True)


def setup(bot):
    bot.add_cog(ConsoleCheckCog(bot))
