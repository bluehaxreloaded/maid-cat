import discord
import hashlib
import io
import time
import re
import asyncio
from datetime import datetime, timezone, timedelta
from discord.ext import commands, tasks
from discord.ext.bridge import BridgeOption
import channel_state
import constants
import db
import records
from status import database_down
import eshop_maintenance
from perms import _has_role_or_higher, can_use, command_with_perms, soap_channels_only
from log import log_to_soaper_log
from constants import (
    BOTS_ONLY_CHANNEL_ID,
    SOAP_CHANNEL_CATEGORY_ID,
    SOAP_CHANNEL_SUFFIX,
    MANUAL_SOAP_CATEGORY_ID,
    LOADING_EMOTE_ID,
    AWAITING_EMOTE_ID,
    SOAP_COMPLETION_AUTO_CLOSE_MINUTES,
    SOAPER_ROLE_ID,
    is_late_night_hours,
)
from soap_helper import SoapHelperView
from inactivity import AFTER_HOURS_TITLE
from exefs import (
    MAX_ESSENTIAL_SIZE,
    InvalidEssential,
    console_fingerprint,
    console_id,
    read_essential,
    rebuild_essential,
    secinfo_signed,
    serial_from_secinfo,
)
from eshop_check import start_eshop_check
from essential_store import (
    delete_essential, delete_pending, delete_target, load_essential, load_pending, save_essential, save_pending, stored_essentials,
    sweep_essentials,
)
from serial import (
    SERIAL_RECEIVED_TITLE,
    describe_serial,
    entered_serial,
    find_serial,
    find_serial_embed,
    read_serial,
    serials_match,
    system_region,
    uploaded_essential_serial,
)
from channel_state import RESOLVED
from helpee import (
    UNSIGNED_NOTE,
    add_case_note,
    case_notes,
    complete_case_setup,
    helpee_id,
    member_from_topic,
    reset_case_setup,
    resolve_notes,
    resolve_setup_notes,
    safe_note_text,
    looks_like_file_data,
)


WELCOME_TITLE = "🧼 Welcome to your SOAP Channel!"
STEP1_TITLE = "1️⃣ Please provide your serial number"
STEP2_TITLE = "2️⃣ Upload your essential.exefs file"
REGION_QUESTION_TITLE = "🌍 Which region did you change your console to?"
NOT_CHANGED_NOTE = "Said they haven't region changed their console"
UNSURE_REGION_NOTE = "Wasn't sure which region they changed their console to"
ESSENTIAL_RECEIVED_TITLE = "✅ essential.exefs received"

SOAP_REQUEST_COOLDOWN = 15  # seconds before the same essential.exefs can be sent to soap-cat again
_sent_to_soap_cat: dict[int, float] = {}  # channel ID -> when Maidy last asked soap-cat to soap it
_last_soap_requests: dict[str, tuple[float, discord.abc.User]] = {}  # essential.exefs hash -> when and by who it was last sent


def forget_essential(channel: discord.abc.GuildChannel):
    """Wipe a channel's essential.exefs once the channel is deleted (kept while it's archived as -cya)."""
    try:
        delete_pending(channel.id)
        delete_target(channel.id)
        delete_essential(channel.id)
    except OSError as e:
        print(f"Could not wipe essential.exefs for #{channel.name}: {e}")


async def record_console_of(channel_id: int, user_id: int, files: dict[str, bytes], at: datetime | None = None, only_new: bool = False):
    """Save which console this essential.exefs came from (a one-way hash of its OTP, never the file)."""
    await records.record_console(
        console_fingerprint(files["otp"]), user_id, channel_id, serial_from_secinfo(files["secinfo"]), at, only_new
    )


_stored_consoles_recorded = False


async def record_stored_consoles():
    """Record the consoles of essentials already on disk when the bot starts, such as ones uploaded before
    consoles were recorded. Runs once per start; sightings already on record are left alone."""
    global _stored_consoles_recorded
    if _stored_consoles_recorded or not db.enabled():
        return
    _stored_consoles_recorded = True
    try:
        stored = await asyncio.to_thread(stored_essentials)
    except OSError as e:
        print(f"Could not read stored essentials to record their consoles: {e}")
        return
    for channel_id, user_id, saved_at, data in stored:
        try:
            files = read_essential(data)
        except InvalidEssential:
            continue
        at = datetime.fromtimestamp(saved_at, timezone.utc).replace(tzinfo=None)
        await record_console_of(channel_id, user_id, files, at, only_new=True)


def store_essential(channel_id: int, user_id: int, data: bytes):
    """Save a helpee's fully checked essential.exefs to disk for their channel."""
    save_essential(channel_id, user_id, data)
    delete_pending(channel_id)


async def reject_non_helpee(interaction: discord.Interaction) -> bool:
    """Only the channel's helpee can upload their essential.exefs.
    Tells anyone else so and returns True. In a channel with no helpee (e.g. testing with .reset), anyone can."""
    helpee = helpee_id(interaction.channel)
    if helpee is None or interaction.user.id == helpee:
        return False
    await interaction.response.send_message(
        "Only the person this channel was opened for can upload their `essential.exefs`.", ephemeral=True
    )
    return True


AWAITING_APPROVAL_TITLE = "Your SOAP is awaiting approval"  # the inactivity timer also matches on this


WAIT_SAMPLE_DAYS = 14  # how far back soap-queue is read for the wait estimate
WAIT_HOUR_WINDOW = 2  # requests within this many hours of the current time of day count as "this time of day"
WAIT_MIN_SAMPLES = 5  # fewer approvals than this and no estimate is shown
WAIT_CACHE_SECONDS = 600
_wait_cache: tuple[float, list[tuple[datetime, float]]] | None = None


async def _recent_waits(guild: discord.Guild) -> list[tuple[datetime, float]]:
    """(requested at, seconds until approved) for Soaper-approved requests in soap-queue.
    A request is posted when the helpee finishes steps 1 and 2, and Start SOAP sets the footer
    "Approved for SOAP by ..." and the embed timestamp to when it was pressed. Auto-approved and
    held requests are left out. Cached, since it reads a few pages of channel history."""
    global _wait_cache
    if _wait_cache and time.monotonic() - _wait_cache[0] < WAIT_CACHE_SECONDS:
        return _wait_cache[1]
    queue_id = getattr(constants, "SOAP_QUEUE_CHANNEL_ID", None)
    queue = guild.get_channel(queue_id) if queue_id else None
    if queue is None:
        return []
    waits = []
    since = datetime.now(timezone.utc) - timedelta(days=WAIT_SAMPLE_DAYS)
    async for message in queue.history(limit=300):  # newest first
        if message.created_at < since:
            break
        if message.author.id != guild.me.id or not message.embeds:
            continue
        embed = message.embeds[0]
        footer = (embed.footer and embed.footer.text) or ""
        if not footer.startswith("Approved for SOAP by") or embed.timestamp is None:
            continue
        seconds = (embed.timestamp - message.created_at).total_seconds()
        if seconds >= 0:
            waits.append((message.created_at, seconds))
    _wait_cache = (time.monotonic(), waits)
    return waits


def _typical_wait(waits: list[tuple[datetime, float]], now: datetime) -> float | None:
    """Median wait for requests made around this time of day, or None with too few of them."""
    def hours_apart(when: datetime) -> float:
        diff = abs((when.hour + when.minute / 60) - (now.hour + now.minute / 60))
        return min(diff, 24 - diff)

    nearby = sorted(seconds for when, seconds in waits if hours_apart(when) <= WAIT_HOUR_WINDOW)
    if len(nearby) < WAIT_MIN_SAMPLES:
        return None
    middle = len(nearby) // 2
    return nearby[middle] if len(nearby) % 2 else (nearby[middle - 1] + nearby[middle]) / 2


def _wait_words(seconds: float) -> str:
    minutes = seconds / 60
    if minutes < 5:
        return "a few minutes"
    if minutes < 55:
        return f"about {max(5, round(minutes / 5) * 5)} minutes"
    hours = round(minutes / 60)
    return f"about {hours} hour{'' if hours == 1 else 's'}"


async def wait_estimate(guild: discord.Guild | None) -> str | None:
    """"Requests at this time of day are usually approved in about 20 minutes.", or None."""
    if guild is None:
        return None
    try:
        waits = await asyncio.wait_for(_recent_waits(guild), 5)
    except (asyncio.TimeoutError, discord.HTTPException):
        return None
    typical = _typical_wait(waits, datetime.now(timezone.utc))
    if typical is None:
        return None
    return f"Requests at this time of day are usually approved in {_wait_words(typical)}."


def awaiting_approval_embed(
    guild: discord.Guild | None, queue_message: discord.Message | None = None, wait: str | None = None
) -> discord.Embed:
    """Sent once steps 1 and 2 are done and the request is in soap-queue."""
    awaiting_emoji = discord.utils.get(guild.emojis, id=AWAITING_EMOTE_ID) if guild else None
    description = (
        "Please wait for a Soaper to approve your request. Once it's approved, your SOAP will start "
        "automatically and you'll be pinged when it's done."
    )
    if wait:
        description += f"\n\n{wait}"
    if queue_message is not None:
        description += f"\n\nBluehax Team: [Click here]({queue_message.jump_url}) to jump to the request."
    embed = discord.Embed(
        title=f"{awaiting_emoji} {AWAITING_APPROVAL_TITLE}" if awaiting_emoji else AWAITING_APPROVAL_TITLE,
        description=description,
        color=discord.Color.yellow(),
    )
    embed.set_footer(text="Please don't use your 3DS until your SOAP is complete.")
    return embed


def after_hours_embed() -> discord.Embed:
    """Sent after the awaiting approval message when it's late night for most of the staff."""
    embed = discord.Embed(
        title=AFTER_HOURS_TITLE,
        description=(
            "Most of our staff are offline right now, so it may take longer than usual to approve your SOAP "
            "or answer questions.\n\n"
            "You don't need to do anything else for now. We'll get to your request as soon as we can."
        ),
        color=discord.Color(0xD50032),
    )
    embed.set_footer(text="Thanks for waiting!")
    return embed


async def send_awaiting_approval(guild: discord.Guild, send, queue_message: discord.Message | None = None):
    """The awaiting approval message. The after hours notice comes from auto_approve_later, and only if the
    request wasn't approved without a Soaper."""
    await send(embed=awaiting_approval_embed(guild, queue_message, await wait_estimate(guild)))


async def send_after_hours_notice(channel: discord.TextChannel):
    """Tell a helpee who has to wait for a Soaper that most of the staff are offline, if it's late night."""
    if not is_late_night_hours():
        return
    try:
        await channel.send(embed=after_hours_embed())
    except discord.HTTPException as e:
        print(f"Could not send the after hours notice in #{channel.name}: {e}")


APPROVED_TITLE = "✅ Your SOAP is approved"  # the inactivity timer also matches on this
MAINTENANCE_TITLE = "⏳ SOAP Approved, Waiting on Maintenance"  # the inactivity timer also matches on this


async def _find_awaiting_message(channel: discord.TextChannel) -> discord.Message | None:
    """The awaiting approval message in a SOAP channel, whether or not it's been marked approved yet."""
    async for message in channel.history(limit=50):
        if message.author.id != channel.guild.me.id or not message.embeds:
            continue
        title = message.embeds[0].title or ""
        if title.endswith(AWAITING_APPROVAL_TITLE) or title in (APPROVED_TITLE, MAINTENANCE_TITLE):
            return message
    return None


async def mark_soap_approved(channel: discord.TextChannel, description: str = "Your SOAP is starting..."):
    """Change the awaiting approval message to say the SOAP is approved (on Start SOAP or when the transfer starts).
    description: what happens next, e.g. that it waits for eShop maintenance."""
    message = await _find_awaiting_message(channel)
    if message is None:
        return
    shown = message.embeds[0]
    if shown.title == APPROVED_TITLE and shown.description == description:
        return  # already approved (Start SOAP and the transfer starting both call this)
    embed = discord.Embed(
        title=APPROVED_TITLE,
        description=description,
        color=discord.Color.green(),
    )
    try:
        await message.edit(embed=embed)
    except discord.HTTPException:
        pass


async def delete_awaiting_message(channel: discord.TextChannel):
    """Remove the awaiting/approved message (when the transfer finishes or the request goes manual)."""
    message = await _find_awaiting_message(channel)
    if message is not None:
        try:
            await message.delete()
        except discord.HTTPException:
            pass


def serial_mismatch_embed() -> discord.Embed:
    """Sent when the serial the helpee entered doesn't match the one in their essential.exefs."""
    embed = discord.Embed(
        title="⚠️ Serial Number Mismatch",
        description=(
            "The serial number you provided does not match the serial number in your `essential.exefs` file. Please ensure you have entered the serial number correctly. If you're still having trouble, follow these instructions to find your console's serial number.\n"
            "To find your console's serial number:\n"
            "- Hold START while powering on your console. This will boot you into GodMode9.\n"
            "- Go to `[2:] SYSNAND TWLN` → `sys` → `log` → `inspect.log`\n"
            "- Select `Open in Textviewer` or `Open in Text Editor`.\n\n"
            "The correct serial number (two or three-letter prefix followed by eight numbers) should be in the file. "
            "You may also send us a picture if you're unsure."
        ),
        color=discord.Color.yellow(),
    )
    embed.set_footer(
        text="Once you've found your serial number, press the button below to enter it."
    )
    return embed


RESET_STEPS = ("everything", "serial", "essential", "eshop")  # .reset's step option


class SerialMismatchView(discord.ui.View):
    """Button on the serial mismatch message to enter the serial number again"""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Enter serial number",
        style=discord.ButtonStyle.success,
        emoji="🔢",
        custom_id="serial_mismatch_enter",
    )
    async def serial_mismatch_enter_button(
        self, button: discord.ui.Button, interaction: discord.Interaction
    ):
        modal = SerialNumberModal(
            prompt_message_id=interaction.message.id,
            prompt_view_class=SerialMismatchView,
            correction=True,
        )
        await interaction.response.send_modal(modal)


async def mark_soap_waiting(channel: discord.TextChannel, maintenance: dict):
    """Tell the helpee their SOAP is approved but waits for eShop maintenance, in place of the awaiting
    approval message (or as a new message if that's gone)."""
    embed = discord.Embed(
        title=MAINTENANCE_TITLE,
        description=(
            "Your SOAP has been **approved**!\n\n"
            "Nintendo's eShop servers are under maintenance right now, so we can't start it just yet. "
            f"{eshop_maintenance.ends_text(maintenance)}\n\n"
            "We'll start your SOAP automatically once maintenance is over. You don't need to do anything, "
            "just stay in this channel.\n\n"
            "Sorry for the inconvenience! If you have any questions, just send a message here and let us know."
        ),
        color=discord.Color.yellow(),
    )
    embed.set_footer(text="Thanks for your patience!")
    message = await _find_awaiting_message(channel)
    try:
        if message is None:
            await channel.send(embed=embed)
        else:
            await message.edit(embed=embed)
    except discord.HTTPException:
        pass


async def send_soap_request(channel: discord.TextChannel, soaper: discord.abc.User) -> str | None:
    """Ask soap-cat to soap this channel's helpee using their stored essential.exefs.
    Returns why it couldn't be sent, or None if it was."""
    member = await member_from_topic(channel)
    if member is None:
        return "Could not find the helpee for this channel."
    serial = await entered_serial(channel)
    if not serial:
        return "No serial number was entered in this channel."
    data = load_essential(channel.id, member.id)
    if data is None:
        return "There's no essential.exefs saved for this helpee."
    bots_only = channel.guild.get_channel(BOTS_ONLY_CHANNEL_ID)
    if bots_only is None:
        return "Could not find the bots only channel."
    # Cancel duplicates, e.g. two Soapers pressing Start SOAP at the same time
    file_hash = hashlib.sha256(data).hexdigest()
    now = time.monotonic()
    sent_at, sent_by = _last_soap_requests.get(file_hash, (0, None))
    if now - sent_at < SOAP_REQUEST_COOLDOWN:
        seconds = int(now - sent_at)
        return (
            f"This SOAP is on cooldown, {sent_by.mention} already approved this SOAP "
            f"{seconds} second{'' if seconds == 1 else 's'} ago."
        )
    _last_soap_requests[file_hash] = (now, soaper)
    # soap-cat reads the file straight from the essentials folder, so it never goes through Discord
    # The channel ID tells soap-cat which channel this is, so it doesn't have to find it by topic,
    # and the Soaper's ID lets it log who started the SOAP
    _sent_to_soap_cat[channel.id] = now
    await bots_only.send(f"SOAP_REQUEST {member.id} {serial} STORED {channel.id} {soaper.id}")
    await records.update_channel(channel, soaper_id=soaper.id, serial=serial)
    add_case_note(channel, "SOAP approved and sent to soap-cat")
    return None


SERIAL_RESTRICTED_FIELD = "⛔ Serial Restricted"


async def _restricted_serial_text(embed: discord.Embed | None) -> str | None:
    """Why a soap-queue request can't be started because its serial is restricted, or None. Checked live, so a
    restriction added or lifted after the request was posted counts."""
    fields = {f.name: f.value or "" for f in embed.fields} if embed else {}
    restriction = await records.active_serial_restriction(fields.get("Serial Number", "").strip("`") or None)
    if not restriction:
        return None
    reason = restriction["reason"] or "no reason given"
    return f"⛔ This serial is restricted ({reason}). Staff can lift it with `.unrestrictserial {restriction['serial']}`."


def approval_concerns(embed: discord.Embed | None) -> list[str]:
    """What's unusual about a soap-queue request, read from its embed, so Start SOAP asks "are you sure?" first.
    Small case notes (help buttons, typos) aren't concerns; warnings, an unsigned essential.exefs, an odd region
    code and a serial that didn't match the essential.exefs are, unless that was resolved."""
    if embed is None:
        return []
    fields = {f.name: f.value or "" for f in embed.fields}
    concerns = []
    if fields.get("Account Created", "").startswith("⚠️"):
        concerns.append("Their Discord account is less than 7 days old")
    for line in fields.get("Previous Transfers", "").splitlines():
        if line.startswith("⚠️"):
            concerns.append(line.removeprefix("⚠️").strip())
    serial_history = fields.get("Serial History", "")
    if "⚠️ Also SOAPed" in serial_history:
        concerns.append("This serial was also SOAPed for someone else")
    if "⚠️ Also requested" in serial_history:
        concerns.append("Someone else also requested a SOAP with this serial")
    restrictions = fields.get("Restrictions", "")
    if "⛔" in restrictions:
        concerns.append("They're restricted right now")
    elif restrictions:
        concerns.append("They've been restricted before")
    if fields.get("Signed by Nintendo", "").startswith("❌"):
        concerns.append("Their essential.exefs isn't signed by Nintendo")
    info = read_serial(fields.get("Serial Number", "").strip("`"))
    if info and info.unusual:
        concerns.append(f"Unusual region code `{info.region_code}`")
    elif info and not info.known_region_code:
        concerns.append(f"Region code `{info.region_code}` isn't one we know")
    if any(
        "didn't match their essential.exefs" in note and not note.endswith(RESOLVED)
        for note in fields.get("Case Notes", "").splitlines()
    ):
        concerns.append("Their serial didn't match their essential.exefs")
    for text, concern in (
        ("the same region as their serial", "They said they changed to the region their serial is already from"),
        (NOT_CHANGED_NOTE, "They said they haven't region changed their console"),
        (UNSURE_REGION_NOTE, "They aren't sure which region they changed to"),
    ):
        if any(text in note and not note.endswith(RESOLVED) for note in fields.get("Case Notes", "").splitlines()):
            concerns.append(concern)
    if POSSIBLE_ALT_FIELD in fields:
        concerns.append("They could be an alt of a restricted user")
    console = fields.get(CONSOLE_FIELD, "")
    for start, concern in (
        (CONSOLE_RESTRICTED_USER, "Their console was uploaded by a restricted user"),
        (CONSOLE_RESTRICTED_SERIAL, "Their console was seen with a restricted serial"),
        (CONSOLE_OTHER_USER, "Their console was uploaded by someone else"),
        (CONSOLE_OTHER_SERIAL, "Their console was seen with a different serial"),
    ):
        if any(line.startswith(start) for line in console.splitlines()):
            concerns.append(concern)
    if HELPEE_LEFT_FIELD in fields:
        concerns.append("They left the server")
    return concerns


DATABASE_DOWN_TEXT = (
    "⏸️ SOAPs are paused because the database isn't responding. Start SOAP works again once it's back. "
    "Staff can start one anyway."
)


class ConfirmStartView(discord.ui.View):
    """Are you sure? for Start SOAP on a request with concerns. Shown only to the Soaper who pressed it."""

    def __init__(
        self,
        queue_view: "SoapQueueView",
        queue_message: discord.Message,
        channel: discord.TextChannel,
        override_restriction: bool = False,
        override_database: bool = False,
    ):
        super().__init__(timeout=300)
        self.queue_view = queue_view
        self.queue_message = queue_message
        self.channel = channel
        self.override_restriction = override_restriction  # Staff starting a request with a restricted serial
        self.override_database = override_database  # Staff starting a request while the database is down

    async def _finish(self, interaction: discord.Interaction, text: str):
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(content=text, embed=None, view=self)

    @discord.ui.button(label="Yes, start it", style=discord.ButtonStyle.success, emoji="🧼")
    async def yes_button(self, button: discord.ui.Button, interaction: discord.Interaction):
        await self._finish(interaction, "Starting...")
        await self.queue_view.start_soap(
            interaction,
            self.queue_message,
            self.channel,
            override_restriction=self.override_restriction,
            override_database=self.override_database,
        )

    @discord.ui.button(label="No", style=discord.ButtonStyle.secondary)
    async def no_button(self, button: discord.ui.Button, interaction: discord.Interaction):
        await self._finish(interaction, "Not started.")


class SoapQueueView(discord.ui.View):
    """Start SOAP / Hold for Review buttons on a soap-queue request. Pressing either disables both,
    turns the request green or yellow, and says who did it in the footer.
    Start SOAP sends the request to soap-cat in the bots only channel; Hold for Review moves the channel
    to manual (same as .manual)."""

    def __init__(self):
        super().__init__(timeout=None)

    @staticmethod
    async def _is_soaper(interaction: discord.Interaction) -> bool:
        """Start SOAP and Hold for Review are Soaper or higher only."""
        soaper = discord.utils.get(interaction.guild.roles, name="Soaper")
        if soaper is None or not _has_role_or_higher(interaction.user, soaper):
            await interaction.response.send_message("You must be a Soaper or higher to use this.", ephemeral=True)
            return False
        return True

    @staticmethod
    def _request_channel(interaction: discord.Interaction) -> discord.TextChannel | None:
        """The SOAP channel this request is for; the request's embed says "<helpee> in <#channel>"."""
        embed = interaction.message.embeds[0] if interaction.message.embeds else None
        match = re.search(r"<#(\d+)>", embed.description or "") if embed else None
        return interaction.guild.get_channel(int(match.group(1))) if match else None

    async def _close_request(
        self, interaction: discord.Interaction, action: str, color: discord.Color, message: discord.Message | None = None
    ):
        """Disable both buttons and mark the request with what was done and by who.
        Footers can't show mentions, so it's the Soaper's name and avatar, and the embed's timestamp
        (shown after the footer in each viewer's own timezone) becomes when it happened."""
        message = message or interaction.message
        for item in self.children:
            item.disabled = True
        embed = message.embeds[0].copy() if message.embeds else None
        if embed is not None:
            embed.color = color
            embed.set_footer(
                text=f"{action} by {interaction.user.display_name}",
                icon_url=interaction.user.display_avatar.url,
            )
            embed.timestamp = datetime.now(timezone.utc)
        await message.edit(embed=embed, view=self)

    async def start_soap(
        self,
        interaction: discord.Interaction,
        queue_message: discord.Message,
        channel: discord.TextChannel,
        override_restriction: bool = False,
        override_database: bool = False,
    ):
        """Send the request to soap-cat and mark it approved. The interaction must already be responded to.
        override_restriction: Staff confirmed starting it even though the serial is restricted.
        override_database: Staff confirmed starting it even though the database is down."""
        try:
            queue_message = await queue_message.channel.fetch_message(queue_message.id)
        except discord.HTTPException:
            await interaction.followup.send("That request is gone.", ephemeral=True)
            return
        embed = queue_message.embeds[0] if queue_message.embeds else None
        if embed and embed.footer and embed.footer.text:
            await interaction.followup.send(f"Already handled: {embed.footer.text}.", ephemeral=True)
            return
        if database_down(interaction.client) and not (override_database and can_use(interaction.user, "Staff")):
            await interaction.followup.send(DATABASE_DOWN_TEXT, ephemeral=True)
            return
        restricted = await _restricted_serial_text(embed)
        if restricted and not (override_restriction and can_use(interaction.user, "Staff")):
            await interaction.followup.send(restricted, ephemeral=True)
            return
        if maintenance := eshop_maintenance.current():
            if not await eshop_maintenance.hold(channel, interaction.user):
                await interaction.followup.send("Couldn't save it to start after eShop maintenance. Please try again.", ephemeral=True)
                return
            await self._close_request(interaction, "Approved to start after eShop maintenance", discord.Color.green(), queue_message)
            await interaction.followup.send(
                f"Approved. The eShop is down for maintenance, so it'll start on its own once it's over. "
                f"{eshop_maintenance.ends_text(maintenance)}",
                ephemeral=True,
            )
            await mark_soap_waiting(channel, maintenance)
            add_case_note(channel, "SOAP approved, waiting for eShop maintenance to end")
            return
        error = await send_soap_request(channel, interaction.user)
        if error:
            # Buttons stay enabled so it can be tried again or held for review
            await interaction.followup.send(error, ephemeral=True)
            return

        await self._close_request(interaction, "Approved for SOAP", discord.Color.green(), queue_message)
        await interaction.followup.send(f"Started SOAP in {channel.mention}.", ephemeral=True)
        await mark_soap_approved(channel)

    @discord.ui.button(
        label="Start SOAP",
        style=discord.ButtonStyle.success,
        emoji="🧼",
        custom_id="soap_queue_approve",
    )
    async def approve_button(self, button: discord.ui.Button, interaction: discord.Interaction):
        if not await self._is_soaper(interaction):
            return
        channel = self._request_channel(interaction)
        if channel is None:
            await interaction.response.send_message("That SOAP channel doesn't exist anymore.", ephemeral=True)
            await gray_out_request(interaction.message, "Channel deleted before it was started")
            return

        if database_down(interaction.client):
            if not can_use(interaction.user, "Staff"):
                await interaction.response.send_message(DATABASE_DOWN_TEXT, ephemeral=True)
                return
            confirm = discord.Embed(
                title="⏸️ Start it anyway?",
                description=(
                    "The database isn't responding, so this SOAP won't be recorded and restriction, limit and "
                    "history checks can't run.\n\nYou're Staff, so you can start it anyway."
                ),
                color=discord.Color.red(),
            )
            await interaction.response.send_message(
                embed=confirm,
                view=ConfirmStartView(self, interaction.message, channel, override_database=True),
                ephemeral=True,
            )
            return
        request = interaction.message.embeds[0] if interaction.message.embeds else None
        if restricted := await _restricted_serial_text(request):
            if not can_use(interaction.user, "Staff"):
                await interaction.response.send_message(restricted, ephemeral=True)
                return
            confirm = discord.Embed(
                title="⛔ Start it anyway?",
                description=f"{restricted}\n\nYou're Staff, so you can start it anyway.",
                color=discord.Color.red(),
            )
            await interaction.response.send_message(
                embed=confirm,
                view=ConfirmStartView(self, interaction.message, channel, override_restriction=True),
                ephemeral=True,
            )
            return
        concerns = approval_concerns(request)
        helpee = helpee_id(channel)
        if helpee and channel.guild.get_member(helpee) is None and "They left the server" not in concerns:
            concerns.append("They left the server")  # left while the bot was offline, so the request isn't marked
        if concerns:
            confirm = discord.Embed(
                title="⚠️ Are you sure?",
                description="This request isn't a typical one:\n" + "\n".join(f"- {c}" for c in concerns),
                color=discord.Color.orange(),
            )
            await interaction.response.send_message(
                embed=confirm, view=ConfirmStartView(self, interaction.message, channel), ephemeral=True
            )
            return

        await interaction.response.defer()
        await self.start_soap(interaction, interaction.message, channel)

    @discord.ui.button(
        label="Hold for Review",
        style=discord.ButtonStyle.secondary,
        emoji="🛠️",
        custom_id="soap_queue_manual",
    )
    async def manual_button(self, button: discord.ui.Button, interaction: discord.Interaction):
        if not await self._is_soaper(interaction):
            return
        channel = self._request_channel(interaction)
        if channel is None:
            await interaction.response.send_message("That SOAP channel doesn't exist anymore.", ephemeral=True)
            await gray_out_request(interaction.message, "Channel deleted before it was started")
            return
        embed = interaction.message.embeds[0] if interaction.message.embeds else None
        if embed and embed.footer and embed.footer.text:
            await interaction.response.send_message(f"Already handled: {embed.footer.text}.", ephemeral=True)
            return

        # Same as .manual, which replies to the Soaper with how it went
        soap_cog = interaction.client.get_cog("SoapCog")
        if not await soap_cog._move_soap_category(
            interaction,
            None,
            channel,
            MANUAL_SOAP_CATEGORY_ID,
            "manual",
            moved_message="Holding for review, moved {channel} to Manual SOAPs.",
        ):
            return

        manual_embed = discord.Embed(
            title="⚠️ Moving to Manual",
            description="A Soaper will do your SOAP manually.",
            color=discord.Color.orange(),
        )
        manual_embed.set_footer(text="Please wait here and be ready to answer any questions.")
        await delete_awaiting_message(channel)
        await channel.send(embed=manual_embed)
        await self._close_request(interaction, "Held for review", discord.Color.yellow())


HELPEE_LEFT_FIELD = "Helpee Left"


async def open_queue_request(guild: discord.Guild, channel_id: int) -> discord.Message | None:
    """A channel's soap-queue request that nobody acted on yet, from the last 100 requests. None if the newest
    request for the channel was already handled (it has a footer) or there isn't one."""
    queue_id = getattr(constants, "SOAP_QUEUE_CHANNEL_ID", None)
    queue = guild.get_channel(queue_id) if queue_id else None
    if queue is None:
        return None
    async for message in queue.history(limit=100):
        if message.author.id != guild.me.id or not message.embeds:
            continue
        embed = message.embeds[0]
        if f"<#{channel_id}>" not in (embed.description or ""):
            continue
        return None if embed.footer and embed.footer.text else message
    return None


async def close_queue_request(guild: discord.Guild, channel_id: int, action: str):
    """Gray out a channel's soap-queue request that nobody acted on, because the channel closed or moved
    before it was started, so it doesn't sit there with working buttons."""
    try:
        if message := await open_queue_request(guild, channel_id):
            await gray_out_request(message, action)
    except discord.HTTPException as e:
        print(f"Could not close the soap-queue request for channel {channel_id}: {e}")


def started_by_performsoap(channel_id: int) -> bool:
    """Whether a SOAP that just started came from /performsoap: Maidy didn't ask soap-cat for it moments ago."""
    sent_at = _sent_to_soap_cat.pop(channel_id, None)
    return sent_at is None or time.monotonic() - sent_at > 60


async def mark_helpee_left(guild: discord.Guild, channel_id: int):
    """The helpee left the server before their request was started: turn it orange with a field saying so.
    The buttons still work, but Start SOAP asks "are you sure?" first."""
    try:
        message = await open_queue_request(guild, channel_id)
        if message is None:
            return
        embed = message.embeds[0].copy()
        if any(f.name == HELPEE_LEFT_FIELD for f in embed.fields):
            return
        embed.color = discord.Color.orange()
        left_at = int(datetime.now(timezone.utc).timestamp())
        embed.add_field(name=HELPEE_LEFT_FIELD, value=f"⚠️ They left the server <t:{left_at}:R>", inline=False)
        await message.edit(embed=embed)
    except discord.HTTPException as e:
        print(f"Could not mark the soap-queue request for channel {channel_id}: {e}")


async def gray_out_request(message: discord.Message, action: str):
    """Turn a soap-queue request gray with its buttons disabled, saying why in the footer."""
    embed = message.embeds[0].copy()
    embed.color = discord.Color.dark_grey()
    embed.set_footer(text=action)
    embed.timestamp = datetime.now(timezone.utc)
    view = SoapQueueView()
    for item in view.children:
        item.disabled = True
    await message.edit(embed=embed, view=view)


def essential_signed(channel_id: int, user_id: int | None) -> bool | None:
    """Whether the stored essential.exefs is signed by Nintendo, or None if it can't be checked."""
    data = load_essential(channel_id, user_id)
    if data is None:
        return None
    try:
        return secinfo_signed(read_essential(data)["secinfo"])
    except InvalidEssential:
        return None


MONTH_SOAP_LIMIT = 3  # more SOAPs than this in 30 days is a warning, and Start SOAP asks "are you sure?"
WEEK_SOAP_LIMIT = 2  # more than this in 7 days is a smaller flag: no "are you sure?", but no auto-approve


def _ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def soap_count_flag(history: dict | None) -> str | None:
    """A line for soap-queue when this request makes a lot of SOAPs for the helpee in a short time.
    Starts with ⚠️ for a warning (too many in 30 days) or 🔸 for a smaller flag (too many in 7 days)."""
    if not history:
        return None
    month = history.get("soaps_month", 0) + 1  # counting this request
    week = history.get("soaps_week", 0) + 1
    if month > MONTH_SOAP_LIMIT:
        return f"⚠️ This would be their {_ordinal(month)} SOAP in the last 30 days"
    if week > WEEK_SOAP_LIMIT:
        return f"🔸 This would be their {_ordinal(week)} SOAP in the last 7 days"
    return None


POSSIBLE_ALT_FIELD = "Possible Alt"
CONSOLE_FIELD = "Console"
# How each console_lines line starts, so approval_concerns can tell them apart
CONSOLE_RESTRICTED_USER = "⛔ Also uploaded by"
CONSOLE_RESTRICTED_SERIAL = "⛔ Also seen with the restricted serial"
CONSOLE_OTHER_USER = "⚠️ Also uploaded by"
CONSOLE_OTHER_SERIAL = "⚠️ Also seen with the serial"


def console_lines(console: dict) -> list[str]:
    """The warnings about this request's console: someone else uploaded it, or it had another serial."""
    lines = []
    for other in console.get("others", [])[:5]:
        at = int(other["last_seen"].replace(tzinfo=timezone.utc).timestamp())
        if other["restricted"]:
            lines.append(f"{CONSOLE_RESTRICTED_USER} <@{other['user_id']}>, who is restricted (<t:{at}:f>)")
        else:
            serial = f" with `{other['serial']}`" if other["serial"] else ""
            lines.append(f"{CONSOLE_OTHER_USER} <@{other['user_id']}>{serial} (<t:{at}:f>)")
    for other in console.get("other_serials", [])[:5]:
        start = CONSOLE_RESTRICTED_SERIAL if other["restricted"] else CONSOLE_OTHER_SERIAL
        lines.append(f"{start} `{other['serial']}`")
    return lines


possible_alt_text = records.possible_alt_text


def soap_queue_embed(
    member: discord.abc.User,
    channel: discord.TextChannel | None,
    serial: str | None,
    notes: list[str],
    signed: bool | None = None,
    history: dict | None = None,
    serial_restriction: dict | None = None,
    possible_alt: dict | None = None,
    console: dict | None = None,
) -> discord.Embed:
    """The soap-queue request for a helpee who finished steps 1 and 2.
    history is records.helpee_history, shown when the database is set up. serial_restriction is
    records.active_serial_restriction: it turns the request red, and Start SOAP refuses it. console is
    console_for_request: the console's ID, and records.console_history when the database is set up."""
    info = read_serial(serial) if serial else None
    requested_at = datetime.now(timezone.utc)
    embed = discord.Embed(
        title="🧼 SOAP Request",
        description=f"{member.mention} in {channel.mention}" if channel else member.mention,
        color=discord.Color.blue(),
        timestamp=requested_at,
    )
    embed.add_field(name="Username", value=member.name, inline=True)
    embed.add_field(name="Serial Number", value=f"`{serial}`" if serial else "Not found", inline=True)
    region = info.region if info and info.region else "Unknown"
    embed.add_field(name="Console Region", value=f"{region} ({info.model})" if info and info.model else region, inline=True)
    embed.add_field(
        name="Signed by Nintendo",
        value={True: "✅ Yes", False: "❌ No"}.get(signed, "➖ Not checked"),
        inline=True,
    )
    ts = int(requested_at.timestamp())
    embed.add_field(name="Requested", value=f"<t:{ts}:f> (<t:{ts}:R>)", inline=True)
    warn = False

    def stamp(dt: datetime) -> str:
        t = int(dt.replace(tzinfo=timezone.utc).timestamp()) if dt.tzinfo is None else int(dt.timestamp())
        return f"<t:{t}:f> (<t:{t}:R>)"

    created = getattr(member, "created_at", None)
    if created:
        new_account = requested_at - created < timedelta(days=7)
        warn |= new_account
        embed.add_field(name="Account Created", value=("⚠️ " if new_account else "") + stamp(created), inline=True)
    joined = getattr(member, "joined_at", None)
    if joined:
        embed.add_field(name="Joined Server", value=stamp(joined), inline=True)

    if history is not None:
        soaps, nnids, last = history["soaps"], history["nnids"], history["last"]
        if soaps or nnids:
            lines = [f"**{soaps}** SOAP{'s' if soaps != 1 else ''}, **{nnids}** NNID transfer{'s' if nnids != 1 else ''}"]
            if last:
                how = "lottery" if last["outcome"] == "lottery" else last["method"]
                by = f" by <@{last['soaper_id']}>" if last["soaper_id"] else ""
                lines.append(
                    f"Last SOAP {stamp(last['completed_at'])}"
                    + (f" with `{last['serial']}`" if last["serial"] else "")
                    + f", {how}{by}"
                )
            flag = soap_count_flag(history)
            if flag:
                warn |= flag.startswith("⚠️")
                lines.append(flag)
        else:
            lines = ["None, this is their first"]
        embed.add_field(name="Previous Transfers", value="\n".join(lines)[:1024], inline=False)

        serial_lines = []
        if history["serial_mine"]:
            n = len(history["serial_mine"])
            serial_lines.append(
                f"SOAPed for them {n} time{'s' if n != 1 else ''} before, last {stamp(history['serial_mine'][0]['completed_at'])}"
            )
        others = {}
        for r in history["serial_others"]:
            others.setdefault(r["user_id"], r["completed_at"])
        if others:
            warn = True
            serial_lines += [f"⚠️ Also SOAPed for <@{uid}> {stamp(at)}" for uid, at in list(others.items())[:5]]
        requested = history.get("serial_requested_others") or []
        if requested:
            warn = True
            serial_lines += [f"⚠️ Also requested by <@{r['user_id']}> {stamp(r['created_at'])}" for r in requested[:5]]
        if serial_lines:
            embed.add_field(name="Serial History", value="\n".join(serial_lines)[:1024], inline=False)

        if history["restrictions"]:
            warn = True
            n = history["restrictions"]
            text = f"Restricted {n} time{'s' if n != 1 else ''} in total, last {stamp(history['last_restricted'])}"
            if history["restricted_now"]:
                text = "⛔ Restricted right now\n" + text
            embed.add_field(name="Restrictions", value=text, inline=False)

    if possible_alt:
        warn = True
        embed.add_field(name=POSSIBLE_ALT_FIELD, value=possible_alt_text(possible_alt), inline=False)

    if console:
        lines = console_lines(console)
        warn |= bool(lines)
        embed.add_field(
            name=CONSOLE_FIELD, value="\n".join([f"`{console['id']}`", *lines])[:1024], inline=not lines
        )

    if warn:
        embed.color = discord.Color.orange()
    if serial_restriction:
        embed.color = discord.Color.red()
        by = f" by <@{serial_restriction['moderator_id']}>" if serial_restriction["moderator_id"] else ""
        embed.add_field(
            name=SERIAL_RESTRICTED_FIELD,
            value=f"{serial_restriction['reason'] or 'No reason given'}\n"
            f"Restricted {stamp(serial_restriction['created_at'])}{by}\n"
            "It goes to Manual SOAPs on its own, and only Staff can start it. Lift it with `.unrestrictserial`.",
            inline=False,
        )
    notes_text = "\n".join(f"- {n}" for n in notes) or "None"
    if len(notes_text) > 1024:
        notes_text = notes_text[:1021] + "..."
    embed.add_field(name="Case Notes", value=notes_text, inline=False)
    return embed


async def console_for_request(channel_id: int, user_id: int) -> dict | None:
    """The console of the channel's stored essential.exefs for soap-queue: {id, others, other_serials}."""
    data = load_essential(channel_id, user_id)
    if not data:
        return None
    try:
        files = read_essential(data)
    except InvalidEssential:
        return None
    fingerprint = console_fingerprint(files["otp"])
    history = await records.console_history(fingerprint, user_id, serial_from_secinfo(files["secinfo"]))
    return {"id": console_id(fingerprint), **(history or {})}


async def post_to_soap_queue(
    channel: discord.TextChannel, member: discord.abc.User
) -> discord.Message | None:
    """Post a helpee's request to soap-queue once steps 1 and 2 are done. Returns the queue message."""
    queue_id = getattr(constants, "SOAP_QUEUE_CHANNEL_ID", None)  # not every server has one set yet
    queue = channel.guild.get_channel(queue_id) if queue_id else None
    if queue is None:
        return None
    serial = await entered_serial(channel)
    embed = soap_queue_embed(
        member,
        channel,
        serial,
        case_notes(channel),
        essential_signed(channel.id, member.id),
        await records.helpee_history(member.id, serial),
        await records.active_serial_restriction(serial),
        await records.possible_alt_of(member),
        await console_for_request(channel.id, member.id),
    )
    view = SoapQueueView()
    try:
        if await _request_blocker(channel, member, embed) is None:
            # It's going to be auto-approved, so nobody needs to press anything. If it turns out it can't be,
            # auto_approve_later turns the buttons back on.
            for item in view.children:
                item.disabled = True
    except Exception as e:
        print(f"Could not check #{channel.name} for auto-approve before posting: {e!r}")
    try:
        return await queue.send(embed=embed, view=view)
    except discord.HTTPException as e:
        print(f"Could not post to soap-queue for #{channel.name}: {e}")
        return None


async def enable_queue_buttons(queue_message: discord.Message):
    """Turn a request's buttons back on when it was posted ready to auto-approve but can't be after all.
    Left alone if someone already handled it."""
    try:
        queue_message = await queue_message.channel.fetch_message(queue_message.id)
        embed = queue_message.embeds[0] if queue_message.embeds else None
        if embed is None or (embed.footer and embed.footer.text):
            return
        await queue_message.edit(view=SoapQueueView())
    except discord.HTTPException as e:
        print(f"Could not turn the soap-queue buttons back on: {e}")


AUTO_APPROVE_SECONDS = 8
AUTO_APPROVE_MAX_SOAPS = 3  # a helpee's first this many SOAPs can be auto-approved; after that a Soaper reviews them
# Every bot message in a SOAP channel where nothing went wrong. Any other one (help instructions, a serial
# mismatch, a reopened channel) means a Soaper should look at it first.
CLEAN_CHANNEL_TITLES = {
    WELCOME_TITLE,
    STEP1_TITLE,
    SERIAL_RECEIVED_TITLE,
    REGION_QUESTION_TITLE,
    STEP2_TITLE,
    ESSENTIAL_RECEIVED_TITLE,
    AFTER_HOURS_TITLE,
}


async def _auto_approve_blocker(
    channel: discord.TextChannel, member: discord.abc.User, queue_message: discord.Message
) -> str | None:
    """Why this request still needs a Soaper, or None if it can be approved without one:
    one of their first few SOAPs, not many SOAPs lately, no case notes or warnings, nobody has acted on it,
    and only the bot has spoken."""
    channel = channel.guild.get_channel(channel.id)
    if channel is None or channel.category_id != SOAP_CHANNEL_CATEGORY_ID:
        return "channel is gone or not waiting anymore"
    try:
        queue_message = await queue_message.channel.fetch_message(queue_message.id)
    except discord.HTTPException:
        return "soap-queue request is gone"
    embed = queue_message.embeds[0] if queue_message.embeds else None
    if embed is None or (embed.footer and embed.footer.text):
        return "a Soaper already acted on it"
    return await _request_blocker(channel, member, embed)


async def _request_blocker(channel: discord.TextChannel, member: discord.abc.User, embed: discord.Embed) -> str | None:
    """The part of _auto_approve_blocker that only needs the request itself, so it can also run before the
    request is posted (to post it with its buttons already off)."""
    if embed.color is None or embed.color.value != discord.Color.blue().value:
        return "the request has warnings"  # new account, shared serial, restrictions and so on
    if case_notes(channel):
        return "it has case notes"
    if await _restricted_serial_text(embed):
        return "the serial is restricted"
    if essential_signed(channel.id, member.id) is not True:
        return "essential.exefs isn't signed by Nintendo"
    history = await records.helpee_history(member.id, await entered_serial(channel))
    if history is None:
        return "the database couldn't check their past SOAPs"
    if soap_count_flag(history):
        return "they've had a lot of SOAPs lately"
    if history["soaps"] >= AUTO_APPROVE_MAX_SOAPS:
        return f"they've had {AUTO_APPROVE_MAX_SOAPS} or more SOAPs"
    if history["serial_others"]:
        return "the serial was SOAPed for someone else"
    if history.get("serial_requested_others"):
        return "someone else requested a SOAP with the serial"
    if history["restrictions"]:
        return "they've been restricted before"
    async for message in channel.history(limit=50):
        if not message.author.bot:
            return "someone has spoken in the channel"
        if message.author.id != channel.guild.me.id or not message.embeds:
            return "there's an unexpected message"
        title = message.embeds[0].title or ""
        if title not in CLEAN_CHANNEL_TITLES and not title.endswith(AWAITING_APPROVAL_TITLE):
            return "they needed help"
    return None


AUTO_HOLD_SECONDS = 40  # extra wait before a restricted serial is held, so it looks like a normal Soaper hold


async def auto_hold_later(channel: discord.TextChannel, queue_message: discord.Message):
    """A request with a restricted serial goes to Manual SOAPs on its own, after a short wait. The helpee sees the
    same "Moving to Manual" message as any held request, so nothing about the restriction shows."""
    await asyncio.sleep(AUTO_HOLD_SECONDS)
    channel = channel.guild.get_channel(channel.id)
    if channel is None or channel.category_id != SOAP_CHANNEL_CATEGORY_ID:
        return
    try:
        queue_message = await queue_message.channel.fetch_message(queue_message.id)
    except discord.HTTPException:
        return
    embed = queue_message.embeds[0] if queue_message.embeds else None
    if embed is None or (embed.footer and embed.footer.text):
        return  # a Soaper or Staff already acted on it
    if not await _restricted_serial_text(embed):
        return  # lifted while it waited
    manual = channel.guild.get_channel(MANUAL_SOAP_CATEGORY_ID)
    if manual is None:
        return
    from soap import _edit_channel_with_retry

    await _edit_channel_with_retry(channel, category=manual)
    manual_embed = discord.Embed(
        title="⚠️ Moving to Manual",
        description="A Soaper will do your SOAP manually.",
        color=discord.Color.orange(),
    )
    manual_embed.set_footer(text="Please wait here and be ready to answer any questions.")
    await delete_awaiting_message(channel)
    await channel.send(embed=manual_embed)
    view = SoapQueueView()
    for item in view.children:
        item.disabled = True
    embed = embed.copy()
    embed.color = discord.Color.yellow()
    me = channel.guild.me
    embed.set_footer(text="Held for review automatically, the serial is restricted", icon_url=me.display_avatar.url)
    embed.timestamp = datetime.now(timezone.utc)
    await queue_message.edit(embed=embed, view=view)


async def auto_approve_later(
    channel: discord.TextChannel, member: discord.abc.User, queue_message: discord.Message | None
):
    """Start the SOAP without a Soaper if it's still waiting after a few seconds and nothing about it needs a look.
    If it needs a Soaper, send the after hours notice instead (when it's late night)."""
    if queue_message is None:
        await send_after_hours_notice(channel)
        return
    await asyncio.sleep(AUTO_APPROVE_SECONDS)
    try:
        if await _restricted_serial_text(queue_message.embeds[0] if queue_message.embeds else None):
            await auto_hold_later(channel, queue_message)
            return
        blocker = await _auto_approve_blocker(channel, member, queue_message)
        if blocker:
            if blocker not in ("channel is gone or not waiting anymore", "a Soaper already acted on it"):
                await enable_queue_buttons(queue_message)
                await send_after_hours_notice(channel)
            return
        me = channel.guild.me
        maintenance = eshop_maintenance.current()
        if maintenance and not await eshop_maintenance.hold(channel, me):
            await enable_queue_buttons(queue_message)
            return
        if not maintenance and await send_soap_request(channel, me):
            await enable_queue_buttons(queue_message)
            await send_after_hours_notice(channel)
            return  # a Soaper started it at the same moment, or something's missing; they'll handle it
        queue_message = await queue_message.channel.fetch_message(queue_message.id)
        view = SoapQueueView()
        for item in view.children:
            item.disabled = True
        embed = queue_message.embeds[0].copy()
        embed.color = discord.Color.green()
        footer = "Auto-approved, no issues found" + (", waiting for eShop maintenance" if maintenance else "")
        embed.set_footer(text=footer, icon_url=me.display_avatar.url)
        embed.timestamp = datetime.now(timezone.utc)
        await queue_message.edit(embed=embed, view=view)
        if maintenance:
            await mark_soap_waiting(channel, maintenance)
        else:
            await mark_soap_approved(channel)
    except Exception as e:
        print(f"Auto-approve failed for #{channel.name}: {e!r}")
        await enable_queue_buttons(queue_message)


async def reenable_stuck_requests(guild: discord.Guild):
    """Requests posted ready to auto-approve have their buttons off. If the bot restarted before it approved one,
    nothing would turn them back on, so after a restart turn them on for any that are still waiting."""
    queue_id = getattr(constants, "SOAP_QUEUE_CHANNEL_ID", None)
    queue = guild.get_channel(queue_id) if queue_id else None
    if queue is None:
        return
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=AUTO_APPROVE_SECONDS * 4)
    try:
        async for message in queue.history(limit=50):
            if message.author.id != guild.me.id or not message.embeds or message.created_at > cutoff:
                continue
            embed = message.embeds[0]
            if embed.footer and embed.footer.text:
                continue
            buttons = [c for row in message.components for c in getattr(row, "children", [])]
            if buttons and all(getattr(b, "disabled", False) for b in buttons):
                await message.edit(view=SoapQueueView())
    except discord.HTTPException as e:
        print(f"Could not check soap-queue for stuck requests: {e}")


_auto_approve_tasks: set[asyncio.Task] = set()  # kept so the tasks aren't garbage collected while they wait


def start_auto_approve(channel, member, queue_message):
    task = asyncio.create_task(auto_approve_later(channel, member, queue_message))
    _auto_approve_tasks.add(task)
    task.add_done_callback(_auto_approve_tasks.discard)


class CompletionFollowUpView(discord.ui.View):
    """View for the follow-up questions after eShop verification"""

    def __init__(self, channel_id=None, show_close_button=True, bot=None, guild=None):
        super().__init__(timeout=None)
        self.channel_id = channel_id
        self.auto_close_task = None

        # Remove I'm good if manual SOAP
        if not show_close_button:
            for item in list(self.children):
                if (
                    isinstance(item, discord.ui.Button)
                    and item.custom_id == "completion_no_thanks"
                ):
                    self.remove_item(item)

        # Start auto-close timer if we have the necessary references
        if show_close_button and bot and guild and channel_id:
            self._start_auto_close(bot, guild, channel_id)

    def _start_auto_close(self, bot, guild, channel_id):
        """Start the auto-close timer for this channel."""

        async def auto_close():
            try:
                await asyncio.sleep(SOAP_COMPLETION_AUTO_CLOSE_MINUTES * 60)
                channel = guild.get_channel(channel_id)
                if not channel:
                    return
                if (
                    not channel.category
                    or channel.category.id == MANUAL_SOAP_CATEGORY_ID
                ):
                    return

                user_id = helpee_id(channel)  # for logging

                soap_cog = bot.get_cog("SoapCog")
                if soap_cog:
                    await soap_cog.deletesoap(channel, None)

                    if user_id:
                        try:
                            user = guild.get_member(user_id)
                            if user:
                                ctx = type(
                                    "Context",
                                    (),
                                    {
                                        "guild": guild,
                                        "message": type(
                                            "Message",
                                            (),
                                            {
                                                "author": user,
                                                "content": "Completion timeout",
                                            },
                                        )(),
                                    },
                                )()
                                await log_to_soaper_log(ctx, "Removed SOAP Channel")
                        except Exception:
                            pass
            except asyncio.CancelledError:
                pass
            except Exception:
                pass

        self.auto_close_task = asyncio.create_task(auto_close())

    @discord.ui.button(
        label="I'm good, thanks!",
        style=discord.ButtonStyle.primary,
        emoji="👋",
        custom_id="completion_no_thanks",
    )
    async def no_thanks_button(
        self, button: discord.ui.Button, interaction: discord.Interaction
    ):
        """Trigger boom command to delete the channel"""
        # Cancel auto-close task if it exists
        if self.auto_close_task and not self.auto_close_task.done():
            self.auto_close_task.cancel()

        # Disable all buttons in this view
        for item in self.children:
            item.disabled = True

        # Disable buttons before responding
        await interaction.response.edit_message(view=self)

        # Get channel from stored ID or from interaction
        channel = None
        if self.channel_id:
            channel = interaction.guild.get_channel(self.channel_id)
        if not channel:
            # Fallback to interaction channel
            channel = interaction.channel

        if not channel:
            await interaction.followup.send("Channel not found.", ephemeral=True)
            return

        # Use the deletesoap helper from SoapCog
        soap_cog = interaction.client.get_cog("SoapCog")
        if soap_cog:
            try:
                await soap_cog.deletesoap(channel, interaction)
            except Exception:
                pass
        else:
            await interaction.followup.send("Couldn't close this channel. Please let a Soaper know.", ephemeral=True)

    @discord.ui.button(
        label="I have more questions",
        style=discord.ButtonStyle.danger,
        emoji="❔",
        custom_id="completion_more_questions",
    )
    async def more_questions_button(
        self, button: discord.ui.Button, interaction: discord.Interaction
    ):
        """Send assistance requested embed to channel"""
        # Cancel auto-close task if it exists
        if self.auto_close_task and not self.auto_close_task.done():
            self.auto_close_task.cancel()

        # Disable all buttons in this view
        for item in self.children:
            item.disabled = True

        # Disable buttons before responding
        await interaction.response.edit_message(view=self)

        # Get channel from stored ID or from interaction
        channel = None
        if self.channel_id:
            channel = interaction.guild.get_channel(self.channel_id)
        # If we can't get channel from stored ID, try to find it from user's SOAP channels
        if not channel:
            user_id = interaction.user.id
            for ch in interaction.guild.text_channels:
                if ch.category and ch.category.id in [
                    SOAP_CHANNEL_CATEGORY_ID,
                    MANUAL_SOAP_CATEGORY_ID,
                ]:
                    if helpee_id(ch) == user_id:
                        channel = ch
                        break

        if channel:
            # Show SOAP helper with context for follow-up questions
            embed = discord.Embed(
                title="🔍 SOAP Helper",
                description=(
                    "Select the issue you're having from the dropdown below.\n\n"
                    "If you can't find what you're looking for, select **My option is not listed here** "
                    "to request assistance from a Soaper."
                ),
                color=discord.Color.red(),
            )
            embed.set_footer(text="Select an option from the dropdown menu below")
            view = SoapHelperView(context="other_questions")
            await channel.send(content=interaction.user.mention, embed=embed, view=view)


class CopySerialView(discord.ui.View):
    """View with a copy button that sends the serial as an ephemeral message."""

    def __init__(self, serial: str = None):
        super().__init__(timeout=None)
        self.serial = serial

    @discord.ui.button(
        label="",
        style=discord.ButtonStyle.secondary,
        emoji="📋",
        custom_id="copy_serial",
    )
    async def copy_button(
        self, button: discord.ui.Button, interaction: discord.Interaction
    ):
        serial = None
        if interaction.message and interaction.message.embeds:
            # Always derive from the clicked message to avoid stale serials
            # from persistent view instances.
            serial = find_serial(interaction.message.embeds[0].description or "")

        # Backward-compatible fallback for older message formats.
        if not serial and self.serial:
            serial = self.serial
        if serial:
            await interaction.response.send_message(serial, ephemeral=True)
        else:
            await interaction.response.send_message(
                "Could not find serial number.", ephemeral=True
            )


class SerialTypedCorrectlyView(discord.ui.View):
    """Under "That serial number doesn't look right": a helpee sure they typed the sticker correctly gets the
    GodMode9 steps to read the serial off the console itself (the sticker can be wrong or worn)."""

    def __init__(self, serial: str):
        super().__init__(timeout=600)
        self.serial = serial

    @discord.ui.button(label="It's correct", style=discord.ButtonStyle.secondary, emoji="🔍")
    async def typed_correctly(self, button: discord.ui.Button, interaction: discord.Interaction):
        button.disabled = True
        await interaction.response.edit_message(view=self)
        add_case_note(interaction.channel, f"Said the rejected serial `{self.serial}` was typed correctly")
        await interaction.followup.send(content=interaction.user.mention, embed=find_serial_embed())


class SerialNumberModal(discord.ui.Modal):
    """Modal for submitting serial number (2–3 letters + 8-9 digits)."""

    def __init__(self, prompt_message_id: int = None, prompt_view_class=None, correction: bool = False):
        super().__init__(title="🔢 Serial Number", timeout=None)
        self.prompt_message_id = prompt_message_id
        self.prompt_view_class = prompt_view_class or SerialNumberCheckView
        # correction: re-entering the serial after a mismatch, so check it against the file instead of asking for it
        self.correction = correction
        self.serial_input = discord.ui.InputText(
            label="Please enter your console's serial number.",
            placeholder="e.g. YJM123456784 or QW12345678",
            required=True,
            max_length=14,  # room for a space, e.g. YJM12345678 4
        )
        self.add_item(self.serial_input)

    async def callback(self, interaction: discord.Interaction):
        serial_raw = self.serial_input.value.strip().upper()
        info = read_serial(serial_raw)
        if info is None and looks_like_file_data(serial_raw):
            add_case_note(interaction.channel, "Pasted an image or file into the serial number box instead of typing it")
            await interaction.response.send_message(
                "That looks like an image, not text. Please type your serial number into the box and try again.",
                ephemeral=True,
            )
            return
        if info is None:
            add_case_note(
                interaction.channel,
                f"Entered a serial number in the wrong format: `{safe_note_text(serial_raw, 20)}`",
            )
            await interaction.response.send_message(
                "Invalid format. Serial numbers have 2-3 letters followed by 8 or 9 digits (e.g. YJM123456784 or QW12345678). Please try again.",
                ephemeral=True,
            )
            return
        # The first letter is the model and the second the region, and the check digit doesn't cover letters,
        # so a misread letter (e.g. G or W for C, or AX) is only caught here
        if info.model is None or info.region is None:
            add_case_note(
                interaction.channel,
                f"Entered a serial number with an unknown model or region letter: `{info.serial}`",
            )
            await interaction.response.send_message(
                f"That serial number doesn't look right: **{info.serial[:2]}** isn't how a 3DS serial number starts. "
                "Please check the letters against the sticker on your console and try again.",
                view=SerialTypedCorrectlyView(info.serial),
                ephemeral=True,
            )
            return
        # The 9th digit on the sticker is a check digit, so a wrong one means the serial was mistyped
        if not info.check_digit_ok:
            add_case_note(
                interaction.channel,
                f"Entered a serial number with the wrong check digit: `{info.serial}`",
            )
            await interaction.response.send_message(
                "That serial number doesn't look right. Please check each character against the sticker on your console and try again.",
                view=SerialTypedCorrectlyView(info.serial),
                ephemeral=True,
            )
            return
        serial = info.serial
        if info.unusual:
            add_case_note(interaction.channel, f"Serial number has an unusual region code: `{info.region_code}`")
        elif not info.known_region_code:
            add_case_note(interaction.channel, f"Serial number has a region code we don't know: `{info.region_code}`")

        await interaction.response.defer()
        # The file from the mismatched upload; if it's gone (e.g. after a restart) they'll be asked for it again
        pending = load_pending(interaction.channel.id) if interaction.channel else None
        if pending and not self.correction:
            # Sent with Transporter before step 1, so there was no serial to check it against until now
            file_serial = serial_from_secinfo(read_essential(pending[1])["secinfo"])
            if not serials_match(serial, file_serial):
                add_case_note(
                    interaction.channel,
                    f"Serial number didn't match their essential.exefs: entered `{serial}`, "
                    f"the file has `{safe_note_text(file_serial, 20)}`",
                )
                await interaction.followup.send(
                    content=interaction.user.mention, embed=serial_mismatch_embed(), view=SerialMismatchView()
                )
                return
        if self.correction and interaction.channel:
            if pending:
                file_serial = serial_from_secinfo(read_essential(pending[1])["secinfo"])
            else:
                file_serial = await uploaded_essential_serial(interaction.channel)
            if file_serial and not serials_match(serial, file_serial):
                add_case_note(
                    interaction.channel,
                    f"Re-entered serial number still didn't match their essential.exefs: `{serial}`",
                )
                await interaction.followup.send(
                    "That serial number still doesn't match the one in your `essential.exefs`. "
                    "Please check it again, or send us a picture if you're unsure.",
                    ephemeral=True,
                )
                return
            if pending:
                try:
                    store_essential(interaction.channel.id, *pending)
                except OSError as e:
                    print(f"Could not store essential.exefs for #{interaction.channel.name}: {e}")
                    pending = None  # ask for the file again below

        serial_embed = discord.Embed(
            title=SERIAL_RECEIVED_TITLE,
            description=serial,  # keep this just the serial; the file check and soap-cat read it back
            color=discord.Color.green(),
        )
        label = describe_serial(info)
        if label:
            serial_embed.set_footer(text=label)
        await interaction.followup.send(embed=serial_embed)
        await records.update_channel(interaction.channel, serial=serial)

        # Disable buttons on the serial prompt message
        if self.prompt_message_id and interaction.channel:
            try:
                prompt_msg = await interaction.channel.fetch_message(
                    self.prompt_message_id
                )
                view = self.prompt_view_class()
                for item in view.children:
                    item.disabled = True
                await prompt_msg.edit(view=view)
            except Exception:
                pass

        if self.correction and (pending or load_essential(interaction.channel.id, helpee_id(interaction.channel))):
            # The file is already in, so there's no step 2 this time
            wait_embed = discord.Embed(
                title="✅ Serial number updated",
                color=discord.Color.green(),
            )
            await interaction.followup.send(embed=wait_embed)
            if file_serial:
                resolve_setup_notes(
                    interaction.channel, essential_signed(interaction.channel.id, helpee_id(interaction.channel))
                )
            # A Soaper can enter the corrected serial for the helpee, so the request is always about the helpee
            member = await member_from_topic(interaction.channel) or interaction.user
            await finish_setup(interaction.channel, member, interaction.followup.send)
            return

        if serial_region_group(info) in ASKED_SERIAL_REGIONS and not self.correction:
            await interaction.followup.send(embed=region_question_embed(info), view=RegionChangedView())
            return
        await ask_for_essential(interaction)


async def ask_for_essential(interaction: discord.Interaction):
    """Step 2, skipped if the file already came in through Transporter. Its serial was checked when step 1 was
    answered."""
    channel = interaction.channel
    if channel_state.setup_complete(channel.id) and load_essential(channel.id, helpee_id(channel)) is not None:
        return  # came in while they were answering, so their request is already posted
    pending = load_pending(channel.id)
    entered = await entered_serial(channel) if pending else None
    if entered and serials_match(entered, serial_from_secinfo(read_essential(pending[1])["secinfo"])):
        try:
            store_essential(channel.id, *pending)
        except OSError as e:
            print(f"Could not store essential.exefs for #{channel.name}: {e}")  # ask for the file again below
        else:
            resolve_setup_notes(channel, essential_signed(channel.id, pending[0]))
            member = await member_from_topic(channel) or interaction.user
            await finish_setup(channel, member, interaction.followup.send)
            return
    await interaction.followup.send(embed=step2_embed(), view=EssentialUploadView())


def step2_embed() -> discord.Embed:
    return discord.Embed(
        title=STEP2_TITLE,
        description=(
            "**To get your essential.exefs file:**\n"
            "1. Ensure your SD card is in your console\n"
            "2. Hold **START** while powering on → this will boot you into GodMode9\n"
            "3. Navigate to `[S:] SYSNAND VIRTUAL`\n"
            "4. Select `essential.exefs`\n"
            "5. Select `Copy to 0:/gm9/out` (select Overwrite if prompted)\n"
            "6. Power off your console\n"
            "7. Insert your SD card into your PC or connect to your console via [FTPD](<https://wiki.hacks.guide/wiki/3DS:FTP>). If you don't have a PC, let us know\n"
            "8. Navigate to `/gm9/out/` on your SD, where `essential.exefs` should be located\n\n"
            "Were you able to get your essential.exefs file?"
        ),
        color=discord.Color.blue(),
    )


# Every region a console can be changed to: its system region, the letter its version number ends in, and its flag.
# The first three are the usual ones.
CHANGED_REGIONS = {
    "USA": ("USA", "U", "🇺🇸"),
    "Europe": ("EUR", "E", "🇪🇺"),
    "Japan": ("JPN", "J", "🇯🇵"),
    "Korea": ("KOR", "K", "🇰🇷"),
    "Taiwan": ("TWN", "T", "🇹🇼"),
    "China": ("CHN", "C", "🇨🇳"),
}
USUAL_REGIONS = ("USA", "Europe", "Japan")
# Only US and European consoles are asked; those are the ones people mistakenly think need a SOAP
ASKED_SERIAL_REGIONS = ("USA", "Europe")


def serial_region_group(info) -> str | None:
    """The CHANGED_REGIONS name of the region a serial is from, or None if the serial doesn't say."""
    region = system_region(info)
    return next((name for name, (code, _, _) in CHANGED_REGIONS.items() if code == region), None)


def region_question_embed(info) -> discord.Embed:
    embed = discord.Embed(
        title=REGION_QUESTION_TITLE,
        description=(
            f"Your serial number says your console was originally **{serial_region_group(info)}**. "
            "Pick the region it's set to **now**, after the region change."
        ),
        color=discord.Color.blue(),
    )
    embed.add_field(
        name="How to check",
        value=(
            "Open System Settings and look at the version number on the top screen, like `11.17.0-50U`. "
            "The last letter is your region now:\n"
            + "\n".join(f"{flag} `{letter}` {name}" for name, (_, letter, flag) in CHANGED_REGIONS.items())
        ),
        inline=False,
    )
    return embed


def not_changed_embed() -> discord.Embed:
    return discord.Embed(
        title="🔒 Your console needs to be region changed first",
        description=(
            "A SOAP is only for consoles that have been region changed. To change yours, follow "
            "https://3ds.hacks.guide/region-changing.html\n\n"
            "Once that's done, pick your new region above to continue. "
            "If you don't want to change your region, you don't need a SOAP. Let us know here if you have questions."
        ),
        color=discord.Color.orange(),
    )


class RegionChangedView(discord.ui.View):
    """Asked after the serial. An answer that needs a Soaper's look adds a case note, which also stops auto-approve.
    Every answer goes on to step 2 except "I haven't changed it", which leaves the question open for afterwards."""

    def __init__(self):
        super().__init__(timeout=None)
        for name, (_, _, flag) in CHANGED_REGIONS.items():
            usual = name in USUAL_REGIONS
            style = discord.ButtonStyle.primary if usual else discord.ButtonStyle.secondary
            self._add_answer(name, name.lower(), flag, style, 0 if usual else 1, self._region_picked)
        grey = discord.ButtonStyle.secondary
        self._add_answer("I haven't changed it", "no", "❌", grey, 2, self._not_changed)
        self._add_answer("I'm not sure", "unsure", "❓", grey, 2, self._not_sure)

    def _add_answer(self, label: str, key: str, emoji: str, style: discord.ButtonStyle, row: int, answered):
        button = discord.ui.Button(
            label=label, emoji=emoji, style=style, custom_id=f"region_changed_{key}", row=row
        )

        async def callback(interaction: discord.Interaction):
            helpee = helpee_id(interaction.channel)
            if helpee is not None and interaction.user.id != helpee:
                await interaction.response.send_message(
                    "Only the person this channel was opened for can answer this.", ephemeral=True
                )
                return
            await answered(interaction, label, button.custom_id)

        button.callback = callback
        self.add_item(button)

    @staticmethod
    async def _close(interaction: discord.Interaction, picked: str):
        """Gray out the question, with their answer in green."""
        view = RegionChangedView()
        for item in view.children:
            item.disabled = True
            if item.custom_id == picked:
                item.style = discord.ButtonStyle.success
        await interaction.response.edit_message(view=view)

    async def _region_picked(self, interaction: discord.Interaction, region: str, picked: str):
        await self._close(interaction, picked)
        resolve_notes(interaction.channel, lambda note: note == NOT_CHANGED_NOTE)
        info = read_serial(await entered_serial(interaction.channel) or "")
        if serial_region_group(info) == region:
            add_case_note(
                interaction.channel,
                f"Said they changed their console to {region}, the same region as their serial",
            )
        elif region not in USUAL_REGIONS:
            add_case_note(interaction.channel, f"Said they changed their console to {region}")
        await ask_for_essential(interaction)

    async def _not_sure(self, interaction: discord.Interaction, _label: str, picked: str):
        await self._close(interaction, picked)
        add_case_note(interaction.channel, UNSURE_REGION_NOTE)
        await ask_for_essential(interaction)

    async def _not_changed(self, interaction: discord.Interaction, _label: str, picked: str):
        view = RegionChangedView()
        for item in view.children:
            if item.custom_id == picked:
                item.disabled = True  # the rest stay open for once they've changed it
        await interaction.response.edit_message(view=view)
        add_case_note(interaction.channel, NOT_CHANGED_NOTE)
        await interaction.followup.send(embed=not_changed_embed())


class SerialNumberCheckView(discord.ui.View):
    """View for serial number prompt buttons in new SOAP channels"""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Yes, I have my serial number",
        style=discord.ButtonStyle.success,
        emoji="🔢",
        custom_id="serial_yes",
    )
    async def serial_yes_button(
        self, button: discord.ui.Button, interaction: discord.Interaction
    ):
        modal = SerialNumberModal(prompt_message_id=interaction.message.id)
        await interaction.response.send_modal(modal)

    @discord.ui.button(
        label="I need help",
        style=discord.ButtonStyle.red,
        emoji="❔",
        custom_id="serial_help",
    )
    async def serial_help_button(
        self, button: discord.ui.Button, interaction: discord.Interaction
    ):
        add_case_note(interaction.channel, "Needed help finding their serial number (step 1)")
        # Disable the original buttons
        for item in self.children:
            item.disabled = True
        try:
            await interaction.response.edit_message(view=self)
        except Exception:
            await interaction.response.defer()

        # Send findserial instructions
        instructions_embed = discord.Embed(
            title="📂 Finding Your Serial Number",
            description=(
                "Follow these instructions to find your console's serial number.\n\n"
                "**To find your console's serial number:**\n"
                "- Hold START while powering on your console. This will boot you into GodMode9.\n"
                "- Go to `[2:] SYSNAND TWLN` → `sys` → `log` → `inspect.log`\n"
                "- Select `Open in Textviewer` or `Open in Text Editor`.\n\n"
                "The correct serial number (two or three-letter prefix followed by eight numbers) should be in the file."
            ),
            color=discord.Color.blue(),
        )
        instructions_embed.set_footer(
            text="You may also send us a picture if you're unsure."
        )
        await interaction.followup.send(embed=instructions_embed)

        # Send follow-up with Yes / No, I need further assistance
        followup_embed = discord.Embed(
            title="Were you able to find your serial number?",
            description="**After following the instructions above,** please select an option below.",
            color=discord.Color.blue(),
        )
        await interaction.followup.send(
            embed=followup_embed,
            view=SerialNumberFollowUpView(),
        )


class SerialNumberFollowUpView(discord.ui.View):
    """View for follow-up after serial number instructions"""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Yes, I have my serial number",
        style=discord.ButtonStyle.success,
        emoji="🔢",
        custom_id="serial_followup_yes",
    )
    async def serial_followup_yes_button(
        self, button: discord.ui.Button, interaction: discord.Interaction
    ):
        modal = SerialNumberModal(
            prompt_message_id=interaction.message.id,
            prompt_view_class=SerialNumberFollowUpView,
        )
        await interaction.response.send_modal(modal)

    @discord.ui.button(
        label="No, I need more help",
        style=discord.ButtonStyle.danger,
        emoji="❔",
        custom_id="serial_followup_assistance",
    )
    async def serial_followup_assistance_button(
        self, button: discord.ui.Button, interaction: discord.Interaction
    ):
        add_case_note(interaction.channel, "Still couldn't find their serial number after the instructions (step 1)")
        for item in self.children:
            item.disabled = True
        try:
            await interaction.response.edit_message(view=self)
        except Exception:
            await interaction.response.defer()

        soaper_ping = f"<@&{SOAPER_ROLE_ID}>"
        embed = discord.Embed(
            title="🆘 Assistance Requested",
            description=(
                f"{interaction.user.mention} has requested additional help. "
                "Please wait for a Soaper to assist you."
            ),
            color=discord.Color.yellow(),
        )
        embed.set_footer(
            text="Describe in detail what's happening and please include error codes if possible."
        )

        if interaction.response.is_done():
            await interaction.followup.send(
                content=soaper_ping,
                embed=embed,
                allowed_mentions=discord.AllowedMentions(roles=True),
            )
        else:
            await interaction.response.send_message(
                content=soaper_ping,
                embed=embed,
                allowed_mentions=discord.AllowedMentions(roles=True),
            )


async def finish_setup(channel: discord.TextChannel, member: discord.abc.User, send):
    """Steps 1 and 2 are done: post the request to soap-queue and tell the helpee it's awaiting approval."""
    complete_case_setup(channel)
    # Post to soap-queue first so the awaiting approval message can link to it
    queue_message = await post_to_soap_queue(channel, member)
    start_eshop_check(queue_message, channel.id, member.id)
    await send_awaiting_approval(channel.guild, send, queue_message)
    start_auto_approve(channel, member, queue_message)


async def accept_essential(
    channel: discord.TextChannel, user: discord.abc.User, data: bytes, filename: str, send, tell_helpee,
    from_transporter: bool = False,
) -> bool:
    """Check a helpee's essential.exefs, however it was sent, then save it and post their request.
    send posts in the channel, and tell_helpee(text) tells only the helpee when it can.
    False if the file couldn't be used, so they need to send it again."""
    # Make sure it's a real essential.exefs and not just a file with that name
    try:
        essential = read_essential(data)
    except InvalidEssential as e:
        add_case_note(channel, f"Uploaded an invalid essential.exefs ({e})")
        await tell_helpee(
            "The file we got from Bluehax Transporter isn't a valid `essential.exefs`. "
            "Please let us know so we can help you send it again."
            if from_transporter
            else "That file isn't a valid `essential.exefs`. It may be damaged or incomplete. "
            "Please copy `essential.exefs` from your console again and upload the new file."
        )
        return False

    # Which console it's from, so soap-queue can tell when the same console comes back for someone else
    await record_console_of(channel.id, user.id, essential)

    # Not required, but Soapers should know if the file wasn't signed by Nintendo
    if secinfo_signed(essential["secinfo"]) is False:
        add_case_note(channel, UNSIGNED_NOTE)

    # Only the known files are kept, so nothing else that was in the upload gets stored
    clean = rebuild_essential(essential)
    file_serial = serial_from_secinfo(essential["secinfo"])
    await records.update_channel(
        channel,
        essential_filename=filename[:255],
        essential_uploaded_at=records.now(),
        exefs_serial=file_serial,
    )
    entered = await entered_serial(channel)
    if entered and not serials_match(entered, file_serial):
        add_case_note(
            channel,
            f"Serial number didn't match their essential.exefs: entered `{safe_note_text(entered, 20)}`, "
            f"the file has `{safe_note_text(file_serial, 20)}`",
        )
        # Not stored yet: it's held apart until the serial is corrected.
        # It still replaces any earlier upload, so the old file isn't used by mistake.
        try:
            save_pending(channel.id, user.id, clean)
            delete_essential(channel.id)
        except OSError as e:
            print(f"Could not hold essential.exefs for #{channel.name}: {e}")
        await send(content=user.mention, embed=serial_mismatch_embed(), view=SerialMismatchView())
        return True

    # Transporter can be used before step 1, so hold the file until there's a serial to check it against
    needs_serial = from_transporter and not entered
    try:
        (save_pending if needs_serial else store_essential)(channel.id, user.id, clean)
    except OSError as e:
        print(f"Could not store essential.exefs for #{channel.name}: {e}")
        await tell_helpee(
            "Could not save your file. Please let us know so we can help you send it again."
            if from_transporter
            else "Could not save your file. Please try uploading it again."
        )
        return False
    name = filename.replace("`", "'")
    source = "Sent with Bluehax Transporter" if from_transporter else f"`{name}`"
    received_embed = discord.Embed(
        title=ESSENTIAL_RECEIVED_TITLE,
        description=f"📎 {source} | {len(clean) / 1024:.1f} KB",
        color=discord.Color.green(),
    )
    if needs_serial:
        received_embed.description += "\n\nWe still need your serial number. Please enter it in step 1 above."
    if from_transporter:
        await send(content=user.mention, embed=received_embed)
    else:
        await send(embed=received_embed)
    if needs_serial:
        return True
    if entered:
        resolve_setup_notes(channel, essential_signed(channel.id, user.id))
    await finish_setup(channel, user, send)
    return True


async def disable_upload_prompts(channel: discord.TextChannel):
    """Turn off the upload buttons after the file came in through Transporter instead."""
    async for message in channel.history(limit=50):
        if message.author.id != channel.guild.me.id:
            continue
        ids = {getattr(c, "custom_id", None) for row in message.components for c in getattr(row, "children", [])}
        for view_class, custom_id in ((EssentialUploadView, "essential_upload"), (EssentialFollowUpView, "essential_followup_upload")):
            if custom_id in ids:
                view = view_class()
                for item in view.children:
                    item.disabled = True
                try:
                    await message.edit(view=view)
                except discord.HTTPException:
                    pass


async def receive_from_transporter(channel: discord.TextChannel, data: bytes):
    """An essential.exefs sent with Bluehax Transporter using this channel's pair code. It goes through the same
    checks as one uploaded here, so /essential, soap-queue and /performsoap all use it the same way."""
    member = await member_from_topic(channel)
    if member is None:
        print(f"Got an essential.exefs from Transporter for #{channel.name}, but its helpee isn't in the server")
        return
    if records.channel_kind(channel) == "NNID":
        from nnid_files import receive_from_transporter as receive_nnid_file  # it uses this module

        await receive_nnid_file(channel, member, data)
        return
    # After .reset the setup isn't complete anymore, so a new file is wanted even with the old one still saved
    if channel_state.setup_complete(channel.id) and load_essential(channel.id, member.id) is not None:
        # A pair code is only 4 digits, so it can't replace a file that's already been accepted
        await channel.send(
            f"{member.mention} We already have your `essential.exefs`, so the one just sent with Bluehax Transporter "
            "wasn't used. If you need to replace it, let us know."
        )
        return
    accepted = await accept_essential(
        channel,
        member,
        data,
        "essential.exefs",
        channel.send,
        lambda text: channel.send(f"{member.mention} {text}"),
        from_transporter=True,
    )
    if accepted:
        await disable_upload_prompts(channel)


class EssentialUploadModal(discord.ui.DesignerModal):
    """Modal for uploading essential.exefs."""

    def __init__(self, prompt_message_id: int = None, prompt_view_class=None):
        self.prompt_message_id = prompt_message_id
        self.prompt_view_class = prompt_view_class or EssentialUploadView
        self.file_upload = discord.ui.FileUpload(
            custom_id="essential_file",
            max_values=1,
            required=True,
        )
        super().__init__(
            discord.ui.Label(
                "essential.exefs",
                self.file_upload,
                description="The essential.exefs file from /gm9/out/ on your SD card.",
            ),
            title="📁 Upload essential.exefs",
            timeout=None,
        )

    async def callback(self, interaction: discord.Interaction):
        if await reject_non_helpee(interaction):
            return
        files = self.file_upload.values or []
        if not files or not files[0].filename.lower().endswith(".exefs"):
            name = safe_note_text(files[0].filename) if files else "no file"
            add_case_note(interaction.channel, f"Uploaded a file that isn't an .exefs: `{name}`")
            await interaction.response.send_message(
                "That isn't an `.exefs` file. Please upload the `essential.exefs` file from `/gm9/out/` on your SD card.",
                ephemeral=True,
            )
            return
        attachment = files[0]

        # Files uploaded through a modal aren't posted anywhere; once it passes every check it's stored on disk
        # (Soapers get it with /essential)
        await interaction.response.defer()
        try:
            # Too big to be an essential.exefs, so don't download it at all
            if attachment.size > MAX_ESSENTIAL_SIZE:
                raise InvalidEssential("file is too big")
            data = await attachment.read()
        except discord.HTTPException:
            await interaction.followup.send(
                "Could not read your file. Please try uploading it again.", ephemeral=True
            )
            return
        except InvalidEssential:
            data = b""  # reported below like any other invalid file

        accepted = await accept_essential(
            interaction.channel,
            interaction.user,
            data,
            attachment.filename,
            interaction.followup.send,
            lambda text: interaction.followup.send(text, ephemeral=True),
        )
        if not accepted:
            return

        # Disable buttons on the upload prompt message
        if self.prompt_message_id and interaction.channel:
            try:
                prompt_msg = await interaction.channel.fetch_message(
                    self.prompt_message_id
                )
                view = self.prompt_view_class()
                for item in view.children:
                    item.disabled = True
                await prompt_msg.edit(view=view)
            except Exception:
                pass


class EssentialUploadView(discord.ui.View):
    """View for essential.exefs upload prompt buttons"""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Yes, upload my essential.exefs",
        style=discord.ButtonStyle.success,
        emoji="📁",
        custom_id="essential_upload",
    )
    async def essential_upload_button(
        self, button: discord.ui.Button, interaction: discord.Interaction
    ):
        if await reject_non_helpee(interaction):
            return
        modal = EssentialUploadModal(prompt_message_id=interaction.message.id)
        await interaction.response.send_modal(modal)

    @discord.ui.button(
        label="I need help",
        style=discord.ButtonStyle.red,
        emoji="❔",
        custom_id="essential_help",
    )
    async def essential_help_button(
        self, button: discord.ui.Button, interaction: discord.Interaction
    ):
        add_case_note(interaction.channel, "Needed help getting their essential.exefs (step 2)")
        # Disable the original buttons
        for item in self.children:
            item.disabled = True
        try:
            await interaction.response.edit_message(view=self)
        except Exception:
            await interaction.response.defer()

        # Send essential.exefs troubleshooting
        instructions_embed = discord.Embed(
            title="📂 Finding Your essential.exefs",
            description=(
                "If you're having trouble getting your `essential.exefs` file, check the following.\n\n"
                "- If you reach the Luma3DS chainloader when holding START, select GodMode9 to continue (the red text is the selected option).\n"
                "- If you reach the HOME Menu or GodMode9 is not listed in the chainloader, GodMode9 is not installed. Please redo [Finalizing Setup](<https://3ds.hacks.guide/finalizing-setup>).\n"
                "- The file is copied to the `gm9/out` folder on the root of your SD card.\n"
                "- If there is more than one `essential.exefs` in `gm9/out`, delete all of them and copy it again."
            ),
            color=discord.Color.blue(),
        )
        instructions_embed.set_footer(
            text="You may also send us a picture if you're unsure."
        )
        await interaction.followup.send(embed=instructions_embed)

        # Send follow-up with Yes / No, I need further assistance
        followup_embed = discord.Embed(
            title="Were you able to get your essential.exefs file?",
            description="**After following the instructions above,** please select an option below.",
            color=discord.Color.blue(),
        )
        await interaction.followup.send(
            embed=followup_embed,
            view=EssentialFollowUpView(),
        )


class EssentialFollowUpView(discord.ui.View):
    """View for follow-up after essential.exefs troubleshooting"""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Yes, upload my essential.exefs",
        style=discord.ButtonStyle.success,
        emoji="📁",
        custom_id="essential_followup_upload",
    )
    async def essential_followup_upload_button(
        self, button: discord.ui.Button, interaction: discord.Interaction
    ):
        if await reject_non_helpee(interaction):
            return
        modal = EssentialUploadModal(
            prompt_message_id=interaction.message.id,
            prompt_view_class=EssentialFollowUpView,
        )
        await interaction.response.send_modal(modal)

    @discord.ui.button(
        label="No, I need more help",
        style=discord.ButtonStyle.danger,
        emoji="❔",
        custom_id="essential_followup_assistance",
    )
    async def essential_followup_assistance_button(
        self, button: discord.ui.Button, interaction: discord.Interaction
    ):
        add_case_note(interaction.channel, "Still couldn't get their essential.exefs after the instructions (step 2)")
        for item in self.children:
            item.disabled = True
        try:
            await interaction.response.edit_message(view=self)
        except Exception:
            await interaction.response.defer()

        soaper_ping = f"<@&{SOAPER_ROLE_ID}>"
        embed = discord.Embed(
            title="🆘 Assistance Requested",
            description=(
                f"{interaction.user.mention} has requested additional help. "
                "Please wait for a Soaper to assist you."
            ),
            color=discord.Color.yellow(),
        )
        embed.set_footer(
            text="Describe in detail what's happening and please include error codes if possible."
        )
        await interaction.followup.send(
            content=soaper_ping,
            embed=embed,
            allowed_mentions=discord.AllowedMentions(roles=True),
        )


class EshopVerificationView(discord.ui.View):
    """View for eShop verification buttons"""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Yes, the eShop works",
        style=discord.ButtonStyle.success,
        emoji="✅",
        custom_id="eshop_success",
    )
    async def eshop_success_button(
        self, button: discord.ui.Button, interaction: discord.Interaction
    ):
        """Send completion ephemeral with follow-up questions"""
        # Disable all buttons
        for item in self.children:
            item.disabled = True

        try:
            await interaction.response.edit_message(view=self)
        except Exception:
            await interaction.response.defer()
        asyncio.create_task(records.record_eshop_answer(interaction.channel_id, True, interaction.user.id))

        channel_id = interaction.channel_id
        channel = interaction.channel

        # Check if channel is in manual SOAP category
        is_manual_soap = (
            channel
            and channel.category
            and channel.category.id == MANUAL_SOAP_CATEGORY_ID
        )

        if is_manual_soap:
            completion_embed = discord.Embed(
                title="✅ You're all set!",
                description="Services such as Pokémon Bank, Nintendo Network IDs, System Transfers, and the Nintendo eShop should now be working. You'll also be able to create a new Nintendo Network ID for your new region.\n\nSince this channel was created manually, **please let a Soaper know to close this channel** if you don't have any further questions.",
                color=discord.Color.blurple(),
            )
            view = None  # Don't show any buttons for manual SOAP channels
        else:
            completion_embed = discord.Embed(
                title="❔ Do you have any further questions?",
                description="Services such as Pokémon Bank, Nintendo Network IDs, System Transfers, and the Nintendo eShop should now be working. You'll also be able to create a new Nintendo Network ID for your new region. \n\n**Please click one of the buttons below.**",
                color=discord.Color.blurple(),
            )
            completion_embed.set_footer(
                text=(
                    f"Otherwise, this channel will automatically close in "
                    f"{SOAP_COMPLETION_AUTO_CLOSE_MINUTES} minutes."
                )
            )

            view = CompletionFollowUpView(
                channel_id=channel_id,
                show_close_button=True,
                bot=interaction.client,
                guild=interaction.guild,
            )

        # Send followup
        if interaction.response.is_done():
            if view is not None:
                await interaction.followup.send(embed=completion_embed, view=view)
            else:
                await interaction.followup.send(embed=completion_embed)
        else:
            if view is not None:
                await interaction.response.send_message(
                    embed=completion_embed, view=view
                )
            else:
                await interaction.response.send_message(embed=completion_embed)

    @discord.ui.button(
        label="No, I need help",
        style=discord.ButtonStyle.danger,
        emoji="❕",
        custom_id="eshop_error",
    )
    async def eshop_error_button(
        self, button: discord.ui.Button, interaction: discord.Interaction
    ):
        """Send assistance requested embed"""
        # Disable buttons
        for item in self.children:
            item.disabled = True

        try:
            await interaction.response.edit_message(view=self)
        except Exception:
            await interaction.response.defer()
        # this SOAP stops counting toward the helpee's SOAP limit
        asyncio.create_task(records.record_eshop_answer(interaction.channel_id, False, interaction.user.id))

        # Show SOAP helper with context for eShop issues
        embed = discord.Embed(
            title="🔍 SOAP Helper",
            description=(
                "Select the issue you're having from the dropdown below.\n\n"
                "If you can't find what you're looking for, select **My option is not listed here** "
                "to request assistance from a Soaper."
            ),
            color=discord.Color.red(),
        )
        embed.set_footer(text="Select an option from the dropdown menu below")
        view = SoapHelperView(context="eshop_issue")

        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, view=view)
        else:
            await interaction.response.send_message(embed=embed, view=view)


class SOAPAutomationCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._status_locks: dict[int, asyncio.Lock] = {}  # SOAP channel ID -> lock for its status updates
        self._progress_messages: dict[int, discord.Message] = {}  # SOAP channel ID -> its progress bar

    def cog_unload(self):
        self.essential_sweeper.cancel()

    def _generate_progress_bar(self, percentage: int) -> str:
        """Generate an ASCII progress bar based on percentage (wider version)"""
        # The percentage is padded to 3 digits so the bar is the same length at every percentage,
        # and short enough that the loading emoji stays on the same line on mobile
        bar_width = 23
        filled = (percentage * bar_width) // 100
        empty = bar_width - filled
        return f"`[{'#' * filled}{' ' * empty}] {percentage:>3}%` <a:loading:{LOADING_EMOTE_ID}>"

    async def _update_progress_message(
        self, target_channel: discord.TextChannel, percentage: int, footer: str = None
    ) -> bool:
        """Update or create a progress message. Returns True if message was found and updated."""
        progress_bar = self._generate_progress_bar(percentage)
        embed = discord.Embed(title=f"{progress_bar}", color=discord.Color.blue())
        embed.set_author(name="🧼 SOAP Transfer - In Progress")
        if footer:
            embed.set_footer(text=footer)

        # Try to find and edit the existing progress message
        progress_message = await self._find_progress_message(target_channel)
        if progress_message:
            try:
                await progress_message.edit(embed=embed)
                return True
            except discord.HTTPException:
                pass  # it's gone, so post a new one
        # No progress message yet, so post one and remember it for the next update
        self._progress_messages[target_channel.id] = await target_channel.send(embed=embed)
        return False

    def _is_progress_message(self, msg: discord.Message) -> bool:
        return (
            msg.author == self.bot.user
            and bool(msg.embeds)
            and msg.embeds[0].author is not None
            and msg.embeds[0].author.name == "🧼 SOAP Transfer - In Progress"
        )

    async def _find_progress_message(self, target_channel: discord.TextChannel):
        """Find the progress message in the channel. Returns the message or None."""
        remembered = self._progress_messages.get(target_channel.id)
        if remembered is not None:
            return remembered
        # Not remembered (e.g. after a restart), so look for it
        async for msg in target_channel.history(limit=50):
            if self._is_progress_message(msg):
                self._progress_messages[target_channel.id] = msg
                return msg
        return None

    async def _delete_progress_message(self, target_channel: discord.TextChannel):
        """Delete the progress message from the channel asynchronously."""
        self._progress_messages.pop(target_channel.id, None)

        async def delete_progress():
            # Remove every progress bar, including any duplicates
            async for msg in target_channel.history(limit=50):
                if self._is_progress_message(msg):
                    try:
                        await msg.delete()
                    except discord.HTTPException:
                        pass

        # Run deletion in background without blocking
        asyncio.create_task(delete_progress())

    async def create_soap_interface(self, channel, user):
        """Create the welcome embed for new SOAP channels"""
        # Welcome embed
        welcome_embed = discord.Embed(
            title=WELCOME_TITLE,
            description="Follow the steps below to get started.",
            color=discord.Color.blue(),
        )
        await channel.send(content=user.mention, embed=welcome_embed)

        # Step-by-step instructions in a separate embed
        steps_embed = discord.Embed(
            title=STEP1_TITLE,
            description=(
                "To find your console's serial number, refer to the sticker on the back of your console. On a New 3DS, the sticker is on the front of the console underneath the faceplate. The serial number has a two or three-letter prefix followed by nine numbers.\n\n"
                "Were you able to find your serial number?"
            ),
            color=discord.Color.blue(),
        )
        await channel.send(embed=steps_embed, view=SerialNumberCheckView())

        # steps_embed = discord.Embed(
        #     title="📁 Step-by-Step Instructions",
        #     description=(
        #         "1. Ensure your SD card is in your console\n"
        #         "2. Hold **START** while powering on → this will boot you into GodMode9\n"
        #         "3. Navigate to `SysNAND Virtual`\n"
        #         "4. Select `essential.exefs`\n"
        #         "5. Select `Copy to 0:/gm9/out` (select Overwrite field(s) if prompted)\n"
        #         "6. Power off your console\n"
        #         "7. Insert your SD card into your PC or connect to your console via FTPD\n"
        #         "8. Navigate to `/gm9/out/`, where essential.exefs should be located\n"
        #         "9. Upload the `essential.exefs` file and provide your serial number below\n"
        #         "10. Please wait for a Soaper to assist you"
        #     ),
        #     color=discord.Color.blue(),
        # )
        # await channel.send(embed=steps_embed)
        # The after hours notice is sent once steps 1 and 2 are done, see auto_approve_later

    @command_with_perms(
        min_role="Developer",
        name="testqueue",
        aliases=["queuetest", "queuepreview"],
        help="Shows what this channel's soap-queue request looks like (Developer only)",
    )
    async def testqueue(self, ctx):
        """Post the soap-queue embed here, using this channel's data if it's a helpee channel."""
        member = await member_from_topic(ctx.channel) if helpee_id(ctx.channel) else None
        if member is not None:
            serial = await entered_serial(ctx.channel)
            embed = soap_queue_embed(
                member,
                ctx.channel,
                serial,
                case_notes(ctx.channel),
                essential_signed(ctx.channel.id, member.id),
                await records.helpee_history(member.id, serial),
            )
        else:
            # Not a helpee channel, so show sample data
            author = ctx.author if hasattr(ctx, "author") else ctx.user
            embed = soap_queue_embed(
                author,
                ctx.channel,
                "YJM123456784",
                ["Entered a serial number in the wrong format: `YJM1234`", "Uploaded a file that isn't an .exefs: `photo.jpg`"],
                True,
                {  # sample history so every field shows
                    "soaps": 2,
                    "nnids": 1,
                    "last": {
                        "completed_at": datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=3),
                        "serial": "YJM12345678",
                        "outcome": "transfer",
                        "method": "automatic",
                        "soaper_id": author.id,
                    },
                    "serial_mine": [{"user_id": author.id, "completed_at": datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=3)}],
                    "serial_others": [{"user_id": ctx.bot.user.id, "completed_at": datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=40)}],
                    "restrictions": 1,
                    "restricted_now": False,
                    "last_restricted": datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=90),
                },
            )
        await ctx.respond(embed=embed, view=SoapQueueView())

    @command_with_perms(
        min_role="Soaper",
        name="reset",
        aliases=["resetchannel", "testsoap", "soaptest", "testsoapflow"],
        help="Restart the channel setup, or in SOAP channels just one step: serial, essential or eshop",
    )
    async def reset(
        self,
        ctx,
        step: BridgeOption(
            str,
            "Which step to ask again (everything if left out)",
            choices=["everything", "serial", "essential", "eshop"],
            required=False,
        ) = "everything",
    ):
        """Run create_soap_interface in the current channel for its helpee, or ask one step again."""
        if records.channel_kind(ctx.channel) == "NNID" and helpee_id(ctx.channel):
            # An NNID channel's steps are its two consoles' files, asked for from the start
            from nnid_files import restart

            member = await member_from_topic(ctx.channel)
            if member is None:
                await ctx.respond("This channel's helpee isn't in the server.", ephemeral=True)
                return
            await ctx.respond("Asking for both consoles' files again...", ephemeral=True)
            await restart(ctx.channel, member)
            return
        step = (step or "everything").lower()
        if step not in RESET_STEPS:
            await ctx.respond(f"`{step}` isn't a step. Use one of: {', '.join(f'`{s}`' for s in RESET_STEPS)}.", ephemeral=True)
            return
        if step != "everything":
            if helpee_id(ctx.channel) is None:
                await ctx.respond("This channel doesn't have a helpee.", ephemeral=True)
                return
            if step == "serial":
                await self._ask_serial_again(ctx)
            elif step == "essential":
                await self._ask_reupload(ctx, None)
            else:
                await self._ask_eshop_again(ctx)
            return
        member = await member_from_topic(ctx.channel) if helpee_id(ctx.channel) else None
        if member is None:
            # Not a helpee channel (e.g. testing), so run it for whoever used the command
            member = ctx.author if hasattr(ctx, "author") else getattr(ctx, "user", None)
        if not isinstance(member, discord.Member):
            await ctx.respond("Could not get user.", ephemeral=True)
            return
        await ctx.respond("Restarting the channel setup here...", ephemeral=True)
        reset_case_setup(ctx.channel)
        await self.create_soap_interface(ctx.channel, member)

    @command_with_perms(
        min_role="Soaper",
        name="reupload",
        aliases=["newessential", "reessential", "askessential"],
        help="Ask the helpee for a new essential.exefs, without restarting the channel",
    )
    @soap_channels_only()
    async def reupload(
        self,
        ctx,
        *,
        reason: BridgeOption(str, "Why, shown to the helpee (e.g. it's from the wrong console)", required=False) = None,
    ):
        if helpee_id(ctx.channel) is None:
            await ctx.respond("This channel doesn't have a helpee.", ephemeral=True)
            return
        await self._ask_reupload(ctx, reason)

    async def _withdraw_request(self, channel: discord.TextChannel, why: str):
        """A step is being asked again, so the waiting soap-queue request (and a SOAP held for eShop maintenance)
        can't be started from the old answers. Answering again posts a new request."""
        await close_queue_request(channel.guild, channel.id, why)
        await delete_awaiting_message(channel)
        try:
            await db.execute("DELETE FROM held_soaps WHERE channel_id = %s", (channel.id,))
        except Exception:
            pass  # only there during eShop maintenance

    async def _ask_reupload(self, ctx, reason: str | None, instructions: discord.Embed | None = None):
        """Post a new upload button. The old file is wiped and any waiting soap-queue request is closed, so the old
        upload can't be started by mistake. The new upload goes through the usual checks and posts a new request.
        instructions replaces the usual step 2 steps, e.g. .updateessential's."""
        channel = ctx.channel
        uid = helpee_id(channel)
        forget_essential(channel)
        await self._withdraw_request(channel, f"New essential.exefs asked for by {ctx.author.display_name}")
        add_case_note(channel, f"{ctx.author.display_name} asked for a new essential.exefs" + (f": {safe_note_text(reason)}" if reason else ""))

        embed = discord.Embed(
            title="📁 Please Upload Your essential.exefs Again",
            description=(
                "We need a new copy of your `essential.exefs`."
                + (f"\n\n**Why:** {reason}" if reason else "")
                + "\n\nFollow the steps below, then press **Yes, upload my essential.exefs**."
            ),
            color=discord.Color.orange(),
        )
        if hasattr(ctx, "defer"):
            await ctx.respond("Asked for a new essential.exefs.", ephemeral=True)
        await channel.send(content=f"<@{uid}>", embeds=[embed, instructions or step2_embed()], view=EssentialUploadView())

    async def _ask_serial_again(self, ctx):
        """Ask for the serial number again. With an essential.exefs already saved, it's checked against the file and
        a new request is posted without asking for the file again; otherwise step 1 starts over."""
        channel = ctx.channel
        uid = helpee_id(channel)
        await self._withdraw_request(channel, f"Serial number asked for again by {ctx.author.display_name}")
        add_case_note(channel, f"{ctx.author.display_name} asked for the serial number again")
        if hasattr(ctx, "defer"):
            await ctx.respond("Asked for the serial number again.", ephemeral=True)
        if load_essential(channel.id, uid) is not None or load_pending(channel.id) is not None:
            embed = discord.Embed(
                title="🔢 Please Enter Your Serial Number Again",
                description="We need your console's serial number again. Press the button below to enter it.",
                color=discord.Color.orange(),
            )
            await channel.send(content=f"<@{uid}>", embed=embed, view=SerialMismatchView())
            return
        reset_case_setup(channel)
        embed = discord.Embed(
            title=STEP1_TITLE,
            description=(
                "To find your console's serial number, refer to the sticker on the back of your console. On a New 3DS, the sticker is on the front of the console underneath the faceplate. The serial number has a two or three-letter prefix followed by nine numbers.\n\n"
                "Were you able to find your serial number?"
            ),
            color=discord.Color.blue(),
        )
        await channel.send(content=f"<@{uid}>", embed=embed, view=SerialNumberCheckView())

    async def _ask_eshop_again(self, ctx):
        """Ask again whether the eShop opens, e.g. when the helpee pressed the wrong button after their SOAP."""
        channel = ctx.channel
        uid = helpee_id(channel)
        add_case_note(channel, f"{ctx.author.display_name} asked again whether the eShop opens")
        if hasattr(ctx, "defer"):
            await ctx.respond("Asked about the eShop again.", ephemeral=True)
        embed = discord.Embed(
            title="🛍️ Does the eShop Open?",
            description=(
                "Before opening the eShop, go to **System Settings** → **Other Settings** → **Profile** → "
                "**Region Settings** and make sure the right country is selected.\n\n"
                "Then try opening the eShop. Does it launch successfully?"
            ),
            color=discord.Color.blue(),
        )
        await channel.send(content=f"<@{uid}>", embed=embed, view=EshopVerificationView())

    @commands.Cog.listener()
    async def on_ready(self):
        """Register persistent views on bot startup"""
        self.bot.add_view(EshopVerificationView())
        self.bot.add_view(SerialNumberCheckView())
        self.bot.add_view(SerialNumberFollowUpView())
        self.bot.add_view(CopySerialView())  # new serial messages don't have it, but older ones still do
        self.bot.add_view(EssentialUploadView())
        self.bot.add_view(EssentialFollowUpView())
        self.bot.add_view(SerialMismatchView())
        self.bot.add_view(RegionChangedView())
        self.bot.add_view(SoapQueueView())
        for guild in self.bot.guilds:
            await reenable_stuck_requests(guild)
        if not self.essential_sweeper.is_running():
            self.essential_sweeper.start()
        await record_stored_consoles()

    @tasks.loop(hours=1)
    async def essential_sweeper(self):
        """Wipe stored essentials whose channel is gone (e.g. deleted while the bot was offline) or that are too old."""
        # A server that hasn't loaded would look like it has no channels, so wait for the next run
        if not self.bot.guilds or any(guild.unavailable for guild in self.bot.guilds):
            return
        open_ids = {channel.id for guild in self.bot.guilds for channel in guild.text_channels}
        try:
            wiped = sweep_essentials(open_ids)
        except OSError as e:
            print(f"Could not sweep stored essentials: {e}")
            return
        if wiped:
            print(f"Wiped {wiped} stored essential.exefs file(s)")

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel):
        """A deleted channel's essential.exefs isn't needed anymore, and its soap-queue request can't be started."""
        forget_essential(channel)
        if getattr(channel, "category_id", None) == SOAP_CHANNEL_CATEGORY_ID:
            await close_queue_request(channel.guild, channel.id, "Channel deleted before it was started")

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        """Mark the soap-queue request of a helpee who left before it was started."""
        for channel in member.guild.text_channels:
            if channel.category_id == SOAP_CHANNEL_CATEGORY_ID and helpee_id(channel) == member.id:
                await mark_helpee_left(member.guild, channel.id)

    @commands.Cog.listener()
    async def on_guild_channel_update(self, before: discord.abc.GuildChannel, after: discord.abc.GuildChannel):
        """A SOAP channel archived before its request was started can't be started from soap-queue anymore, so gray
        out its request. Moves to Manual SOAPs are left out: Hold for Review labels the request itself."""
        if before.category_id != SOAP_CHANNEL_CATEGORY_ID or after.category_id in (SOAP_CHANNEL_CATEGORY_ID, MANUAL_SOAP_CATEGORY_ID):
            return
        await close_queue_request(after.guild, after.id, "Channel closed before it was started")

    @discord.slash_command(
        name="essential",
        description="Sends you this channel's essential.exefs (only you can see it)",
    )
    async def essential(self, ctx: discord.ApplicationContext):
        """The helpee's essential.exefs isn't posted in the channel, so Soapers get it from here.
        Slash only, since only a slash command can reply with a message just the sender can see."""
        soaper = discord.utils.get(ctx.guild.roles, name="Soaper") if ctx.guild else None
        if soaper is None or not _has_role_or_higher(ctx.author, soaper):
            await ctx.respond("You must be a Soaper or higher to use this.", ephemeral=True)
            return
        uid = helpee_id(ctx.channel)
        data = load_essential(ctx.channel.id, uid)
        note = None
        pending = load_pending(ctx.channel.id)
        if data is None and pending and (uid is None or pending[0] == uid):
            # Held back because its serial didn't match the one entered; not saved until that's fixed
            data = pending[1]
            note = (
                f"This file's serial is `{serial_from_secinfo(read_essential(data)['secinfo'])}`, which doesn't match "
                "the one entered, so it isn't saved yet. It's saved once the serial is entered again with "
                "**Enter serial number**, which you can also do for the helpee."
            )
        if data is None:
            await ctx.respond(
                "There's no essential.exefs saved for this channel's helpee.",
                ephemeral=True,
            )
            return
        await ctx.respond(note, file=discord.File(io.BytesIO(data), filename="essential.exefs"), ephemeral=True)
        try:
            await log_to_soaper_log(ctx, f"Got essential.exefs from #{ctx.channel.name}")
        except Exception as e:
            print(f"Could not log /essential by {ctx.author} in #{ctx.channel.name}: {e!r}")

    @commands.Cog.listener("on_message")
    async def block_chat_essential(self, message: discord.Message):
        """Helpees must upload essential.exefs with the button, so remove any sent in the chat."""
        channel = message.channel
        if (
            message.author.bot
            or not isinstance(channel, discord.TextChannel)
            or not channel.category
            or channel.category.id != SOAP_CHANNEL_CATEGORY_ID
            or not channel.name.endswith(SOAP_CHANNEL_SUFFIX)
        ):
            return
        if not any(a.filename.lower().endswith(".exefs") for a in message.attachments):
            return
        # Only the helpee; Soapers can still share files
        if helpee_id(channel) != message.author.id:
            return

        try:
            await message.delete()
        except discord.HTTPException:
            return
        add_case_note(channel, "Sent essential.exefs in the chat instead of using the upload button")

        # Only offer the button once step 2 has been reached
        step2_reached = False
        async for msg in channel.history(limit=100):
            if msg.author.id == self.bot.user.id and msg.embeds and msg.embeds[0].title == STEP2_TITLE:
                step2_reached = True
                break

        embed = discord.Embed(
            title="📁 Please use the upload button",
            color=discord.Color.orange(),
        )
        if step2_reached:
            embed.description = (
                "Please don't send your `essential.exefs` file in the chat. "
                "Use the button above to upload it instead."
            )
            await channel.send(content=message.author.mention, embed=embed)
        else:
            embed.description = (
                "Please don't send your `essential.exefs` file in the chat. "
                "Enter your serial number above first, and you'll be able to upload it after."
            )
            await channel.send(content=message.author.mention, embed=embed)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        """soap-cat's status updates arrive seconds apart and would otherwise be handled at the same time,
        so a later update could miss the progress bar an earlier one was still posting and post a second one.
        Updates for each SOAP channel are handled one at a time, in the order they arrive."""
        if not message.guild or message.channel.id != BOTS_ONLY_CHANNEL_ID or message.author.id == self.bot.user.id:
            return
        match = re.match(r"^SOAP_STATUS\s+(\d{15,25})\b", (message.content or "").strip(), re.IGNORECASE)
        lock = self._status_locks.setdefault(int(match.group(1)), asyncio.Lock()) if match else asyncio.Lock()
        # Nothing is awaited before taking the lock, so updates can't swap order on the way in
        async with lock:
            await self._handle_status_message(message)

    async def _handle_status_message(self, message: discord.Message):
        """Respond in the user's SOAP channel to a status update from soap-cat."""
        # Bots only channel only
        if not message.guild or message.channel.id != BOTS_ONLY_CHANNEL_ID:
            return

        # Ignore self messages
        if message.author.id == self.bot.user.id:
            return

        content = (message.content or "").strip()
        match = re.match(
            r"^SOAP_STATUS\s+(\d{15,25})\s+([A-Z_]+)(?:\s+([A-Z0-9_]+))?\s*$",
            content,
            re.IGNORECASE,
        )
        if not match:
            print(f"No match found for {content}")
            return

        channel_id = int(match.group(1))
        status_text = match.group(2).upper()
        status_detail = match.group(3).upper() if match.group(3) else None

        serial_number = status_detail if status_text in ["SUCCESS", "LOTTERY"] else None

        # Get the SOAP channel by ID
        target_channel = message.guild.get_channel(channel_id)

        try:
            # Just in case channel is missing, send warning
            if target_channel is None:
                await message.channel.send(
                    f"RESPONSE_ACK {channel_id} {status_text} [WARN: CHANNEL NOT FOUND]"
                )
            else:
                await message.channel.send(f"RESPONSE_ACK {channel_id} {status_text}")
        except Exception:
            pass

        # If we don't have a channel, we can't route anything further.
        if target_channel is None:
            return

        # Progress status mapping
        progress_percentages = {
            "START": 0,
            "SERIAL_CHECK_ATTEMPT": 5,
            "QUEUED": 10,
            "CLEANINTY_INIT": 10,
            "CLEANINTY_SERIAL_CHECK": 15,
            "ESHOP_REGION_CHANGE_ATTEMPT": 25,
            "ESHOP_REGION_CHANGE_SUCCESS": 60,
            "SYSTEM_TRANSFER_ATTEMPT": 65,
            "ESHOP_DELETE_SUCCESS": 90,
            "SYSTEM_TRANSFER_SUCCESS": 90,
            "SUCCESS": 100,
        }

        # Footer messages for each progress status
        progress_footers = {
            "START": "Initializing SOAP transfer...",
            "QUEUED": "Your request is in the queue, please wait...",
            "CLEANINTY_INIT": "Connecting to Nintendo...",
            "CLEANINTY_INIT_SUCCESS": "Connected to Nintendo...",
            "SERIAL_CHECK_ATTEMPT": "Verifying serial number...",
            "ESHOP_REGION_CHANGE_ATTEMPT": "Checking if a system transfer is needed...",
            "SYSTEM_TRANSFER_ATTEMPT": "A system transfer is needed, doing it now...",
            "ESHOP_REGION_CHANGE_SUCCESS": "No system transfer needed (SOAP lottery), removing the old eShop account...",
            "ESHOP_DELETE_SUCCESS": "eShop account deleted successfully...",
            "SYSTEM_TRANSFER_SUCCESS": "System transfer completed successfully...",
            "SUCCESS": "SOAP transfer completed successfully!",
        }

        if status_text == "PROGRESS" and target_channel:
            if status_detail == "START":
                # The transfer started, so it's approved even if nobody pressed Start SOAP
                await mark_soap_approved(target_channel)
                if started_by_performsoap(target_channel.id):
                    # Start SOAP and auto-approve mark the request themselves
                    await close_queue_request(target_channel.guild, target_channel.id, "Started with /performsoap")
                # Send initial progress message (or reset the existing one, e.g. if the transfer is retried)
                await self._update_progress_message(target_channel, 0, progress_footers.get("START", ""))
            elif status_detail and status_detail in progress_percentages:
                # Update existing progress message
                footer = progress_footers.get(status_detail, "")
                await self._update_progress_message(
                    target_channel, progress_percentages[status_detail], footer
                )

        if status_text in ("SUCCESS", "LOTTERY") and target_channel:
            helpee = helpee_id(target_channel)
            added = None
            if helpee:
                added = await records.record_transfer(
                    message.guild,
                    user_id=helpee,
                    kind="SOAP",
                    method="automatic",
                    outcome="lottery" if status_text == "LOTTERY" else "transfer",
                    serial=serial_number,
                    channel_id=target_channel.id,
                    completed_at=message.created_at,
                    message_id=message.id,  # the SOAP_STATUS message, the same one .importhistory reads
                    bot=self.bot,
                )
            # The voice channel counter goes up with every SOAP the database records (lotteries too), so the two
            # stay in step. False means it was already recorded; None means no database, so count it anyway.
            if added is not False:
                tracker_cog = self.bot.get_cog("TrackerCog")
                if tracker_cog:
                    tracker_cog.increment_soap_count()

        if status_text == "SUCCESS" and target_channel:
            # Send SUCCESS message immediately
            user_id = helpee_id(target_channel)  # to mention them

            boot_instruction = (
                f"Boot the console with the serial {serial_number} normally (with the SD inserted into the console)"
                if serial_number not in (None, "SKIP")
                else "Boot the console normally (with the SD inserted into the console)"
            )
            embed = discord.Embed(
                title="🎉 SOAP Transfer Complete",
                description="Please follow these steps to check that everything is working:\n\n"
                f"**1.** {boot_instruction}\n"
                "**2.** Then go to: **System Settings** → **Other Settings** → **Profile** → **Region Settings**\n"
                "and make sure the desired country is selected **before** opening the eShop.\n"
                "**3.** If using Pretendo, switch to Nintendo Network with Nimbus.\n"
                "**4.** Then try opening the eShop.\n"
                "**5.** Does the eShop launch successfully?",
                color=discord.Color.green(),
            )
            embed.set_footer(
                text="⚠️ If you want to system transfer to/from another 3DS, you must wait 7 days.\nOtherwise, you're free to use your console as normal."
            )
            view = EshopVerificationView()
            user_mention = f"<@{user_id}>" if user_id else None
            await target_channel.send(content=user_mention, embed=embed, view=view)

            # Delete progress message asynchronously after sending success message
            await self._delete_progress_message(target_channel)
            await delete_awaiting_message(target_channel)

        if status_text == "LOTTERY" and target_channel:
            # Send LOTTERY message immediately
            user_id = helpee_id(target_channel)  # to mention them

            boot_instruction = (
                f"Boot the console with the serial {serial_number} normally (with the SD inserted into the console)"
                if serial_number not in (None, "SKIP")
                else "Boot the console normally (with the SD inserted into the console)"
            )
            steps = (
                "Please follow these steps to check that everything is working:\n\n"
                f"**1.** {boot_instruction}\n"
                "**2.** Then go to: **System Settings** → **Other Settings** → **Profile** → **Region Settings**\n"
                "and make sure the desired country is selected **before** opening the eShop.\n"
                "**3.** If using Pretendo, switch to Nintendo Network with Nimbus.\n"
                "**4.** Then try opening the eShop.\n"
                "**5.** Does the eShop launch successfully?"
            )
            # A SOAP run again soon after one always comes back as a lottery, but the console is still on the
            # 7 day system transfer cooldown from the first one, so don't tell them they can transfer right away
            last_transfer = (
                await records.recent_system_transfer(serial_number) if serial_number not in (None, "SKIP") else None
            )
            if last_transfer:
                ready = int((last_transfer.replace(tzinfo=timezone.utc) + timedelta(days=7)).timestamp())
                add_case_note(
                    target_channel,
                    f"Came back as a lottery, but this serial had a system transfer on {last_transfer:%Y-%m-%d}, "
                    "so the 7 day wait still applies",
                )
                embed = discord.Embed(
                    title="🎉 SOAP Transfer Complete",
                    description=f"{steps}\n\n⚠️ Your console had a system transfer recently, so you can't system "
                    f"transfer to or from another 3DS until <t:{ready}:f>.",
                    color=discord.Color.green(),
                )
                embed.set_footer(text="Otherwise, you're free to use your console as normal.")
            else:
                embed = discord.Embed(
                    title="🎉 SOAP Transfer Complete",
                    description=f"You won the SOAP lottery! {steps}",
                    color=discord.Color.yellow(),
                )
                embed.set_footer(
                    text="No system transfer was needed - you can transfer to/from another 3DS right away if you want!"
                )
            view = EshopVerificationView()
            user_mention = f"<@{user_id}>" if user_id else None
            await target_channel.send(content=user_mention, embed=embed, view=view)

            # Update progress to 100% and delete asynchronously after sending lottery message
            async def update_and_delete_progress():
                # Update to 100% with LOTTERY footer
                footer = progress_footers.get(
                    "SUCCESS", "SOAP transfer completed successfully!"
                )
                await self._update_progress_message(target_channel, 100, footer)
                # Wait a moment then delete
                await asyncio.sleep(1)
                await self._delete_progress_message(target_channel)

            # Run update and deletion in background without blocking
            asyncio.create_task(update_and_delete_progress())
            await delete_awaiting_message(target_channel)

        if status_text == "ERROR" and target_channel:
            # Delete progress message when error occurs
            await self._delete_progress_message(target_channel)
            await delete_awaiting_message(target_channel)

            # Check if it's a serial mismatch error
            is_serial_error = (
                status_detail and "SERIAL_MISMATCH" in status_detail.upper()
            )

            if is_serial_error:
                user_id = helpee_id(target_channel)  # to mention them

                add_case_note(
                    target_channel, "Serial number didn't match their essential.exefs (found during the SOAP)"
                )
                # Send findserial instructions
                user_mention = f"<@{user_id}>" if user_id else None
                await target_channel.send(
                    content=user_mention, embed=serial_mismatch_embed(), view=SerialMismatchView()
                )

            else:
                # Error - requires Soaper intervention
                embed = discord.Embed(
                    title="🛑 Something went wrong...",
                    description="Soapers, please check the error log for more information.",
                    color=discord.Color.red(),
                )
                if status_detail:
                    embed.set_footer(text=f"Error code: {status_detail}")
                await target_channel.send(embed=embed)


def setup(bot):
    return bot.add_cog(SOAPAutomationCog(bot))
