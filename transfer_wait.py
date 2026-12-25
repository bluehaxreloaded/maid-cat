""".cooldown: how long until a console can system transfer. Nintendo allows one every 7 days, and a SOAP that wasn't a
lottery uses it up. Helpees can only check their own consoles, Soapers can check anyone's. The answer is often posted
in a public channel, so serials are partly hidden unless one was typed."""

import re

import discord
from discord.ext import commands
from discord.ext.bridge import BridgeOption

import db
import records
from perms import command_with_perms
from serial import describe_serial, read_serial

USER_RE = re.compile(r"^(?:<@!?)?(\d{15,20})>?$")
CONSOLES_SHOWN = 10


def hidden_serial(serial: str | None) -> str:
    """A serial with only its letters and last 3 digits, enough to tell your own consoles apart."""
    if not serial:
        return "No serial on record"
    letters = re.match(r"[A-Za-z]*", serial).group()
    digits = serial[len(letters):]
    return letters + "•" * max(len(digits) - 3, 0) + digits[-3:]


def wait_embed(waits: list[dict], who: str, serial: str | None = None) -> discord.Embed:
    """The answer for a user's consoles, or for one serial (which can be shown, since they typed it)."""
    waiting = [w for w in waits if records.still_waiting(w)]
    embed = discord.Embed(
        title="⏳ When Can I System Transfer?",
        description=who,
        color=discord.Color.orange() if waiting else discord.Color.green(),
    )
    # The ones still waiting first, soonest at the top
    ready = [w for w in waits if not records.still_waiting(w)]
    ordered = sorted(waiting, key=lambda w: w["last_transfer"]) + ready
    for wait in ordered[:CONSOLES_SHOWN]:
        info = read_serial(wait["serial"] or "")
        name = f"`{wait['serial']}`" if serial else hidden_serial(wait["serial"])
        if info and describe_serial(info):
            name = f"{describe_serial(info)} · {name}"
        embed.add_field(name=name, value=records.wait_text(wait), inline=False)
    footer = "Only counts SOAPs done here. Any other system transfer you did also starts a 7 day wait."
    if len(ordered) > CONSOLES_SHOWN:
        footer = f"Showing {CONSOLES_SHOWN} of {len(ordered)} consoles. " + footer
    embed.set_footer(text=footer)
    return embed


class TransferWaitCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @command_with_perms(
        name="cooldown",
        aliases=["systemtransfer", "transferwait", "transfercooldown"],
        help="See when your consoles can system transfer after a SOAP",
    )
    async def cooldown(
        self, ctx, *, search: BridgeOption(str, "A serial number (leave empty for all your consoles)") = None
    ):
        async def reply(text=None, **kwargs):
            await ctx.respond(text, allowed_mentions=discord.AllowedMentions.none(), **kwargs)

        if not db.enabled():
            return await reply("The database isn't set up.")
        text = (search or "").strip()
        serial = user_id = None
        if not text:
            user_id = ctx.author.id
        elif match := USER_RE.match(text):
            user_id = int(match.group(1))
        elif info := read_serial(text):
            serial = info.serial
            if not info.check_digit_ok:
                return await reply(f"`{serial}` isn't a real serial number. Please check it for typos.")
        elif ctx.guild and (member := ctx.guild.get_member_named(text.lstrip("@"))):
            user_id = member.id
        else:
            shown = discord.utils.escape_markdown(text.replace("`", ""))[:40]
            return await reply(f"Couldn't find a user or serial number for `{shown}`.")

        soaper = records.is_soaper(ctx.author)
        if not soaper and user_id not in (None, ctx.author.id):
            return await reply("You can only check your own consoles. Use `.cooldown` by itself to see them.")
        if serial and not soaper:
            # Only a serial from their own SOAPs, and the same answer whether or not it's on record for someone else
            waits = await records.transfer_waits(user_id=ctx.author.id)
            if waits is not None:
                waits = [w for w in waits if w["serial_base"] == records.serial_base(serial)]
                if not waits:
                    return await reply(
                        f"`{serial}` isn't a console you've had SOAPed here. Use `.cooldown` by itself to see yours."
                    )
        else:
            waits = await records.transfer_waits(user_id=user_id, serials=(serial,) if serial else ())
        if waits is None:
            return await reply("Couldn't read the database. Please try again.")
        who = f"`{serial}`" if serial else f"<@{user_id}>"
        if not waits:
            return await reply(
                f"There are no SOAPs on record for {who}, so there's no wait from us. "
                "If you did a system transfer yourself, wait 7 days after it."
            )
        await reply(embed=wait_embed(waits, who, serial))


def setup(bot):
    bot.add_cog(TransferWaitCog(bot))
