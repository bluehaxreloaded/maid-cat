import discord
import re
from dataclasses import dataclass
from perms import command_with_perms
from discord.ext import commands
from discord.ext.bridge import BridgeOption
import db
import records
from exefs import InvalidEssential, read_essential, serial_from_secinfo
from essential_store import load_essential
from helpee import helpee_id

# 3DS serial: model letter, 1-2 region letters, 8 digits, then an optional check digit
# (the 9th digit on the console's sticker, which isn't stored in secinfo)
SERIAL_RE = re.compile(r"^([A-Z])([A-Z]{1,2})(\d{8})(\d)?$")
# Same, but allowing letters that are easy to type instead of digits; no real prefix uses O, I or L
TYPO_SERIAL_RE = re.compile(r"^([A-HJKMNP-Z]{2,3})([0-9OIL]{8,9})$")
DIGIT_TYPOS = str.maketrans({"O": "0", "I": "1", "L": "1"})
SERIAL_IN_TEXT_RE = re.compile(r"\b([A-Z]{2,3}\d{8,9})\b")

SERIAL_RECEIVED_TITLE = "✅ Serial number received"  # the step 1 message the entered serial is read back from

MODELS = {
    "C": "Old 3DS",
    "S": "Old 3DS XL",
    "A": "Old 2DS",
    "Y": "New 3DS",
    "Q": "New 3DS XL",
    "N": "New 2DS XL",
}
REGION_CODES = [
    "JF", "JH", "JM", "JE", "JG", "W", "B", "S",
    "EE", "EF", "EH", "EM", "EG", "AF", "AH", "AG", "AM", "UF", "UH", "KF", "KH", "KE",
    "KM", "CF", "CH", "CM", "TF", "TH", "TM",
]
REGIONS = {
    "W": "USA",
    "J": "JPN",
    "E": "EUR",
    "K": "KOR",
    "T": "TWN",
    "C": "CHN",
    "A": "AUS",
    "U": "EUR (UK)",
    "S": "ASI",
}
UNUSUAL_REGION_CODES = ["UF", "UH", "CF", "CH", "CM"]


def clean_serial(text: str) -> str:
    """Serial as typed, uppercased with spaces removed (e.g. "YJM12345678 4"),
    and O/I/L typed in place of 0/1 in the digits corrected."""
    serial = re.sub(r"\s+", "", text).upper()
    match = TYPO_SERIAL_RE.match(serial)
    if match:
        serial = match.group(1) + match.group(2).translate(DIGIT_TYPOS)
    return serial


def check_digit(digits: str) -> int:
    """Check digit for the 8 digits of a serial (same calculation cleaninty uses)."""
    odd_sum = sum(int(d) for d in digits[::2])  # 1st, 3rd, 5th, 7th digits
    even_sum = sum(int(d) for d in digits[1::2])  # 2nd, 4th, 6th, 8th digits
    return (10 - (3 * even_sum + odd_sum) % 10) % 10


@dataclass
class SerialInfo:
    serial: str
    model: str | None
    region: str | None
    region_code: str
    known_region_code: bool
    unusual: bool
    check_digit: int | None  # entered check digit, if any
    expected_check_digit: int

    @property
    def check_digit_ok(self) -> bool:
        """No check digit entered counts as fine, since secinfo serials don't have one."""
        return self.check_digit is None or self.check_digit == self.expected_check_digit


def read_serial(text: str) -> SerialInfo | None:
    """Read a 3DS serial. Returns None if it isn't in the serial format."""
    serial = clean_serial(text)
    match = SERIAL_RE.match(serial)
    if not match:
        return None
    model, region_code, digits, entered = match.groups()
    return SerialInfo(
        serial=serial,
        model=MODELS.get(model),
        region=REGIONS.get(region_code[0]),
        region_code=region_code,
        known_region_code=region_code in REGION_CODES,
        unusual=region_code in UNUSUAL_REGION_CODES,
        check_digit=int(entered) if entered is not None else None,
        expected_check_digit=check_digit(digits),
    )


def find_serial_embed():
    """How to read the console's serial from GodMode9 (.findserial, and the serial box's "It's correct")."""
    embed = discord.Embed(
        title="📂 Finding Your Serial Number",
        description=(
            "Follow these instructions to find your console's serial number.\n\n"
            "**To find your console's serial number:**\n"
            "- Hold START while powering on your console. This will boot you into GodMode9.\n"
            "- Go to `[2:] SYSNAND TWLN` → `sys` → `log` → `inspect.log`\n"
            "- Select `Open in Textviewer` or `Open in Text Editor`.\n\n"
            "The correct serial number (two or three-letter prefix followed by eight numbers) should be in the file. "
        ),
        color=discord.Color.blue(),
    )
    embed.set_footer(text="You may also send us a picture if you're unsure.")
    return embed


def describe_serial(info: SerialInfo) -> str | None:
    """Short label like "New 3DS · JPN" for a serial, or None if neither is known."""
    parts = [p for p in (info.model, info.region) if p]
    return " · ".join(parts) or None


def find_serial(text: str) -> str | None:
    """First serial number in a piece of text."""
    match = SERIAL_IN_TEXT_RE.search(text or "")
    return match.group(1) if match else None


def serials_match(entered: str, from_file: str) -> bool:
    """Whether the serial the helpee entered matches the one in their file.
    The file has 8 digits, while the sticker adds a 9th check digit, so one extra digit on either side still matches."""
    entered = entered.strip().upper()
    if not entered or not from_file:
        return False
    if entered == from_file:
        return True
    longer, shorter = (entered, from_file) if len(entered) > len(from_file) else (from_file, entered)
    return len(longer) == len(shorter) + 1 and longer.startswith(shorter)


def other_region_secinfo(entered: str, from_file: str) -> bool:
    """Whether the file's serial is the same kind of console from another region. That's what an old region change
    leaves behind: it copied another console's SecureInfo, which is where the essential.exefs serial comes from,
    while the sticker and inspect.log keep the console's own serial. Nintendo goes by the file's serial."""
    a, b = read_serial(entered or ""), read_serial(from_file or "")
    return bool(a and b and a.serial[0] == b.serial[0] and a.region_code != b.region_code)


def other_region_note(entered: str, from_file: str) -> str:
    """Case note for other_region_secinfo. Keeps "didn't match their essential.exefs" so it's flagged for review."""
    return (
        f"Serial number didn't match their essential.exefs: entered `{entered}`, the file has `{from_file}` from "
        "another region, likely from an old region change. Using the file's serial"
    )


async def entered_serial(channel: discord.TextChannel) -> str | None:
    """The serial the helpee entered in step 1, read back from the "Serial number received" message."""
    async for message in channel.history(limit=100):
        if message.embeds and message.embeds[0].title == SERIAL_RECEIVED_TITLE:
            return find_serial(message.embeds[0].description or "")
    return None


async def uploaded_essential_serial(channel: discord.TextChannel) -> str | None:
    """Serial inside the channel's stored essential.exefs, or else the most recent valid one posted in the channel."""
    stored = load_essential(channel.id, helpee_id(channel))
    if stored:
        return serial_from_secinfo(read_essential(stored)["secinfo"])
    async for message in channel.history(limit=100):
        for attachment in message.attachments:
            if not attachment.filename.lower().endswith(".exefs"):
                continue
            try:
                essential = read_essential(await attachment.read())
            except (discord.HTTPException, InvalidEssential):
                continue
            return serial_from_secinfo(essential["secinfo"])
    return None


class SerialCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @command_with_perms(
        min_role="Soaper",
        name="validateserial",
        aliases=["checkserial", "serialvalidate"],
        help="Checks a 3DS serial number, or this channel's serial if none is given",
    )
    async def validateserial(self, ctx, *, serial: str = None):
        file_serial = None
        if not serial:
            # No serial given, so check this channel's: the one entered in step 1 and the one in its essential.exefs
            file_serial = await uploaded_essential_serial(ctx.channel)
            serial = await entered_serial(ctx.channel) or file_serial
            if not serial:
                await ctx.respond(
                    "No serial number found in this channel. Use `.validateserial <serial>` to check one.",
                    ephemeral=True,
                )
                return

        info = read_serial(serial)
        if info is None:
            embed = discord.Embed(
                title="🔢 Serial Number Check",
                description=(
                    f"`{discord.utils.escape_markdown(serial)[:40]}` isn't a valid serial number format. "
                    "Serial numbers have 2-3 letters followed by 8 or 9 digits."
                ),
                color=discord.Color.red(),
            )
            await ctx.respond(embed=embed)
            return

        if info.check_digit is None:
            check = "➖ Not entered"
        elif info.check_digit_ok:
            check = "✅ Correct"
        else:
            check = f"❌ Wrong (should be {info.expected_check_digit})"

        file_matches = file_serial is None or serials_match(info.serial, file_serial)
        if not info.check_digit_ok or not file_matches:
            color = discord.Color.red()
        elif info.model is None or not info.known_region_code or info.unusual:
            color = discord.Color.orange()
        else:
            color = discord.Color.green()

        embed = discord.Embed(
            title="🔢 Serial Number Check",
            description=f"`{info.serial}`",
            color=color,
        )
        embed.add_field(name="Model", value=info.model or "⚠️ Unknown", inline=True)
        embed.add_field(name="Region", value=info.region or "⚠️ Unknown", inline=True)
        embed.add_field(name="Check Digit", value=check, inline=True)
        embed.add_field(
            name="Region Code",
            value=f"✅ {info.region_code}" if info.known_region_code else f"⚠️ {info.region_code} isn't a region code we know",
            inline=True,
        )
        if info.unusual:
            embed.add_field(name="Unusual", value="⚠️ This region code is unusual", inline=True)
        if file_serial and file_serial != info.serial:
            embed.add_field(
                name="essential.exefs",
                value=f"✅ `{file_serial}` matches" if file_matches else f"❌ `{file_serial}` doesn't match",
                inline=False,
            )
        await ctx.respond(embed=embed)

    @command_with_perms(
        min_role="Soaper",
        name="serialhistory",
        aliases=["serialinfo", "serials", "lookupserial"],
        help="Show every SOAP, NNID transfer and request on a serial, who it was for, and its restrictions",
    )
    async def serialhistory(self, ctx, serial: BridgeOption(str, "Serial number to look up")):
        await self.show_serial_history(ctx, serial)

    async def show_serial_history(self, ctx, serial: str):
        if not db.enabled():
            await ctx.respond("Serial history needs the database, which isn't set up.", ephemeral=True)
            return
        info = read_serial(serial)
        if info is None:
            await ctx.respond(
                f"`{discord.utils.escape_markdown(serial)[:40]}` isn't a valid serial number format.", ephemeral=True
            )
            return
        report = await records.serial_report(info.serial)
        if report is None:
            await ctx.respond("Couldn't read the database. Please try again.", ephemeral=True)
            return

        def ts(dt) -> str:
            return f"<t:{int(records.utc(dt).timestamp())}:f>"

        transfers, restrictions = report["transfers"], report["restrictions"]
        active = next((r for r in restrictions if r["ended_at"] is None), None)
        people = {t["user_id"] for t in transfers}
        embed = discord.Embed(
            title="🔢 Serial History",
            description=f"`{info.serial}`" + (f" · {describe_serial(info)}" if describe_serial(info) else ""),
            color=discord.Color.red() if active else (discord.Color.orange() if len(people) > 1 else discord.Color.blue()),
        )
        if transfers:
            soaps = sum(t["kind"] == "SOAP" for t in transfers)
            nnids = len(transfers) - soaps
            summary = f"**{soaps}** SOAP{'s' if soaps != 1 else ''}, **{nnids}** NNID transfer{'s' if nnids != 1 else ''}"
            summary += f" for **{len(people)}** {'person' if len(people) == 1 else '⚠️ different people'}"
            lines = []
            for t in transfers[:15]:
                how = "lottery" if t["outcome"] == "lottery" else t["method"]
                by = f" by <@{t['soaper_id']}>" if t["soaper_id"] else ""
                lines.append(f"{ts(t['completed_at'])} {t['kind']} for <@{t['user_id']}>, {how}{by}")
            if len(transfers) > 15:
                lines.append(f"...and {len(transfers) - 15} older")
            embed.add_field(name="Transfers", value=(summary + "\n" + "\n".join(lines))[:1024], inline=False)
        else:
            embed.add_field(name="Transfers", value="None on record.", inline=False)

        requests = report.get("requests") or []
        if requests:
            requesters = {r["user_id"] for r in requests}
            summary = (f"**{len(requests)}** channel{'s' if len(requests) != 1 else ''} opened by **{len(requesters)}** "
                       f"{'person' if len(requesters) == 1 else '⚠️ different people'}")
            lines = []
            for r in requests[:10]:
                state = "done" if r["completed_at"] else {"open": "open", "manual": "open, manual"}.get(r["status"], "not done")
                lines.append(f"{ts(r['created_at'])} {r['kind']} by <@{r['user_id']}>, {state}")
            if len(requests) > 10:
                lines.append(f"...and {len(requests) - 10} older")
            if len(requesters) > 1 and embed.color == discord.Color.blue():
                embed.color = discord.Color.orange()
            embed.add_field(name="Requests", value=(summary + "\n" + "\n".join(lines))[:1024], inline=False)

        consoles = await records.console_lookup(serial=info.serial) or []
        if consoles:
            lines = [records.console_summary(c, for_serial=info.serial) for c in consoles[:5]]
            if any("⚠️" in line for line in lines) and embed.color == discord.Color.blue():
                embed.color = discord.Color.orange()
            embed.add_field(name="Consoles", value="\n".join(lines)[:1024], inline=False)

        if restrictions:
            lines = []
            for r in restrictions:
                state = "⛔ Active" if r["ended_at"] is None else f"Lifted {ts(r['ended_at'])}"
                by = f" by <@{r['moderator_id']}>" if r["moderator_id"] else ""
                lines.append(f"{state}: {r['reason'] or 'no reason given'} (restricted {ts(r['created_at'])}{by})")
            embed.add_field(name="Restrictions", value="\n".join(lines)[:1024], inline=False)
        await ctx.respond(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @staticmethod
    async def _serial_for_restriction(ctx, serial: str) -> str | None:
        """The cleaned serial to restrict or unrestrict, or None after telling Staff what's wrong."""
        if not db.enabled():
            await ctx.respond("Serial restrictions need the database, which isn't set up.", ephemeral=True)
            return None
        info = read_serial(serial)
        if info is None:
            await ctx.respond(
                f"`{discord.utils.escape_markdown(serial)[:40]}` isn't a valid serial number format.", ephemeral=True
            )
            return None
        return info.serial

    @command_with_perms(
        min_role="Staff",
        name="restrictserial",
        aliases=["blacklistserial"],
        help="Stop a serial from being SOAPed: its requests go to manual review, and only Staff can start them",
    )
    async def restrictserial(
        self,
        ctx,
        serial: BridgeOption(str, "Serial number to restrict"),
        *,
        reason: BridgeOption(str, "Why it's being restricted", required=False) = None,
    ):
        serial = await self._serial_for_restriction(ctx, serial)
        if serial is None:
            return
        added = await records.add_serial_restriction(serial, moderator_id=ctx.author.id, reason=reason)
        if added is None:
            await ctx.respond("Couldn't save that to the database. Please try again.", ephemeral=True)
            return
        if not added:
            await ctx.respond(f"`{serial}` is already restricted.", ephemeral=True)
            return
        embed = discord.Embed(
            title="⛔ Serial Restricted",
            description=(
                f"New requests for `{serial}` go to Manual SOAPs on their own, and only Staff can start them. "
                f"Lift it with `.unrestrictserial {serial}`."
            ),
            color=discord.Color.red(),
        )
        embed.add_field(name="Reason", value=reason or "No reason given", inline=False)
        await ctx.respond(embed=embed)

    @command_with_perms(
        min_role="Staff",
        name="unrestrictserial",
        aliases=["unblacklistserial"],
        help="Lift a serial's restriction so it can be SOAPed again",
    )
    async def unrestrictserial(self, ctx, serial: BridgeOption(str, "Serial number to unrestrict")):
        serial = await self._serial_for_restriction(ctx, serial)
        if serial is None:
            return
        ended = await records.end_serial_restriction(serial, ended_by=ctx.author.id)
        if ended is None:
            await ctx.respond("Couldn't save that to the database. Please try again.", ephemeral=True)
            return
        if not ended:
            await ctx.respond(f"`{serial}` isn't restricted.", ephemeral=True)
            return
        embed = discord.Embed(
            title="✅ Serial Unrestricted",
            description=f"`{serial}` can be SOAPed again. Requests already in soap-queue can be started now.",
            color=discord.Color.green(),
        )
        await ctx.respond(embed=embed)


def setup(bot):
    return bot.add_cog(SerialCog(bot))
