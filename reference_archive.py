""".referencearchive and .staffarchive: save an HTML transcript of a channel, with notes, to an archive channel.
On an open SOAP/NNID channel they then archive it like .boom; any other channel (an archived one too) is left as it is. .importarchive does the same for every channel in a category, once,
to move the old archive categories over."""

import discord
from discord.ext import commands
from discord.ext.commands import BadArgument, TextChannelConverter
from discord.ext.bridge import BridgeOption

import channel_state
import constants
from perms import command_with_perms
from constants import (
    MANUAL_SOAP_CATEGORY_ID,
    NNID_CHANNEL_CATEGORY_ID,
    NNID_CHANNEL_SUFFIX,
    SOAP_CHANNEL_CATEGORY_ID,
    SOAP_CHANNEL_SUFFIX,
    TEMP_ARCHIVE_CATEGORY_ID,
)
from transcript import send_transcript

# Optional: leave these unset in constants.py and the matching command says it isn't set up
REFERENCE_ARCHIVE_CHANNEL_ID = getattr(constants, "REFERENCE_ARCHIVE_CHANNEL_ID", None)
STAFF_ARCHIVE_CHANNEL_ID = getattr(constants, "STAFF_ARCHIVE_CHANNEL_ID", None)
NOTES_MAX_LENGTH = 1000
PROGRESS_EVERY = 5  # the progress message is edited after this many channels


def _cant_read(channel: discord.TextChannel) -> str | None:
    """Why the bot can't read all of a channel, or None if it can."""
    perms = channel.permissions_for(channel.guild.me)
    missing = [name for name, ok in (("View Channel", perms.view_channel),
                                     ("Read Message History", perms.read_message_history)) if not ok]
    return f"missing {', '.join(missing)}" if missing else None


def _cant_post(channel: discord.TextChannel) -> str | None:
    """Why the bot can't post a transcript to a channel, or None if it can."""
    perms = channel.permissions_for(channel.guild.me)
    missing = [name for name, ok in (("View Channel", perms.view_channel), ("Send Messages", perms.send_messages),
                                     ("Embed Links", perms.embed_links), ("Attach Files", perms.attach_files)) if not ok]
    return f"missing {', '.join(missing)}" if missing else None


def _human_topic(topic: str | None) -> str | None:
    """The topic, unless it's one the bot wrote (the helpee line or the archive timer), which isn't a note."""
    topic = (topic or "").strip()
    if not topic or "Deletion scheduled:" in topic or "channel for <@" in topic:
        return None
    return topic[:NOTES_MAX_LENGTH]


def _open_kind(channel: discord.TextChannel) -> str | None:
    """"SOAP" or "NNID" for an open channel .boom would archive, else None. Same checks as .boom."""
    category = channel.category.id if channel.category else None
    if category is None or (TEMP_ARCHIVE_CATEGORY_ID and category == TEMP_ARCHIVE_CATEGORY_ID):
        return None
    if (category == SOAP_CHANNEL_CATEGORY_ID and channel.name.endswith(SOAP_CHANNEL_SUFFIX)) \
            or category == MANUAL_SOAP_CATEGORY_ID:
        return "SOAP"
    if category == NNID_CHANNEL_CATEGORY_ID and channel.name.endswith(NNID_CHANNEL_SUFFIX):
        return "NNID"
    return None


class ChannelOrText(commands.Converter):
    """A channel, or the word itself when it isn't one, so ".referencearchive some notes" works without a channel."""

    async def convert(self, ctx, argument):
        try:
            return await TextChannelConverter().convert(ctx, argument)
        except BadArgument:
            return argument


class ReferenceArchive(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def _archive(self, ctx, channel, notes: str | None, target_id: int | None, where: str):
        if isinstance(channel, str):  # no channel given, the first word was the start of the notes
            notes = f"{channel} {notes or ''}"
            channel = None
        channel = channel or ctx.channel
        if not target_id:
            return await ctx.respond(f"The {where} channel isn't set up.", ephemeral=True)
        notes = (notes or "").strip() or None
        if notes and len(notes) > NOTES_MAX_LENGTH:
            return await ctx.respond(f"Notes can be up to {NOTES_MAX_LENGTH} characters.", ephemeral=True)
        if channel.id == target_id:
            return await ctx.respond(f"That's the {where} channel itself.", ephemeral=True)
        target = ctx.guild.get_channel(target_id)
        if target is None:
            return await ctx.respond(f"I can't find the {where} channel.", ephemeral=True)
        if problem := _cant_read(channel):
            return await ctx.respond(f"I can't save {channel.mention}, I'm {problem} there.", ephemeral=True)
        if problem := _cant_post(target):
            return await ctx.respond(f"I can't post in the {where} channel, I'm {problem} there.", ephemeral=True)
        kind = _open_kind(channel)
        soap_cog = self.bot.get_cog("SoapCog") if kind else None
        if kind and not soap_cog:
            return await ctx.respond(f"I can't archive {kind} channels right now.", ephemeral=True)
        await ctx.defer()
        sent = await send_transcript(
            self.bot, channel, f"saved to the {where}", channel_state.archived_at(channel),
            target_id=target_id, notes=notes, saved_by=ctx.author, deleting=False,
        )
        if not sent:
            extra = " It wasn't archived." if kind else ""
            return await ctx.respond(f"Couldn't save {channel.mention}. The error is in the error log.{extra}")
        if not kind:
            return await ctx.respond(f"📦 Saved {channel.mention} to <#{target_id}>.")
        await ctx.respond(f"📦 Saved {channel.mention} to <#{target_id}>. Archiving it now.")
        await soap_cog.archive_channel(channel, ctx, is_soap=kind == "SOAP")

    @command_with_perms(
        min_role="Soaper",
        name="referencearchive",
        aliases=["refarchive"],
        help="Save a channel to the reference archive, archiving it if open: .referencearchive [#channel] notes",
    )
    async def referencearchive(
        self,
        ctx,
        channel: BridgeOption(
            discord.TextChannel, "Channel to save (defaults to this one)", required=False, converter=ChannelOrText
        ) = None,
        *,
        notes: BridgeOption(str, "Notes about it", required=False) = None,
    ):
        await self._archive(ctx, channel, notes, REFERENCE_ARCHIVE_CHANNEL_ID, "reference archive")

    @command_with_perms(
        min_role="Staff",
        name="staffarchive",
        help="Save a channel to the staff archive (and archive it if open): .staffarchive [#channel] notes",
    )
    async def staffarchive(
        self,
        ctx,
        channel: BridgeOption(
            discord.TextChannel, "Channel to save (defaults to this one)", required=False, converter=ChannelOrText
        ) = None,
        *,
        notes: BridgeOption(str, "Notes about it", required=False) = None,
    ):
        await self._archive(ctx, channel, notes, STAFF_ARCHIVE_CHANNEL_ID, "staff archive")

    @command_with_perms(
        allowed_roles=["Developer"],
        name="importarchive",
        help="Save every channel in a category to an archive: .importarchive reference|staff <category>",
    )
    async def importarchive(
        self,
        ctx,
        archive: BridgeOption(str, "Which archive", choices=["reference", "staff"]),
        category: BridgeOption(discord.CategoryChannel, "Category whose channels get saved"),
    ):
        targets = {"reference": REFERENCE_ARCHIVE_CHANNEL_ID, "staff": STAFF_ARCHIVE_CHANNEL_ID}
        archive = (archive or "").lower()
        if archive not in targets:
            return await ctx.respond("Use `reference` or `staff`.", ephemeral=True)
        target_id = targets[archive]
        if not target_id:
            return await ctx.respond(f"The {archive} archive channel isn't set up.", ephemeral=True)
        target = ctx.guild.get_channel(target_id)
        if target is None:
            return await ctx.respond(f"I can't find the {archive} archive channel.", ephemeral=True)
        # Oldest first, so the archive reads in the order the channels were made
        channels = sorted((c for c in category.text_channels if c.id != target_id), key=lambda c: c.created_at)
        if not channels:
            return await ctx.respond(f"**{category.name}** has no text channels.", ephemeral=True)

        await ctx.defer()
        await ctx.respond(f"🔎 Checking I can read all {len(channels)} channels in **{category.name}** first...")
        progress = await ctx.channel.send(f"Read 0 of {len(channels)} channels.")

        # Read every channel all the way through before saving anything, so nothing gets half imported
        problems = []
        if _cant_post(target):
            problems.append(f"{target.mention} (where they go): {_cant_post(target)}")
        total = 0
        for n, channel in enumerate(channels, 1):
            reason = _cant_read(channel)
            if not reason:
                try:
                    total += sum([1 async for _ in channel.history(limit=None)])
                except discord.HTTPException as e:
                    reason = f"couldn't read its messages ({e.status} {e.text or e})"
            if reason:
                problems.append(f"{channel.mention}: {reason}")
            if n % PROGRESS_EVERY == 0 or n == len(channels):
                await progress.edit(content=f"Read {n} of {len(channels)} channels.")
        if problems:
            text = "❌ Nothing was saved. Fix these, then run it again:\n" + "\n".join(f"• {p}" for p in problems)
            return await ctx.channel.send(text[:2000])

        await progress.edit(content=f"✅ I can read all {len(channels)} channels ({total:,} messages). "
                                    f"Saving them to {target.mention}: 0 of {len(channels)} done.")
        failed = []
        for n, channel in enumerate(channels, 1):
            sent = await send_transcript(
                self.bot, channel, f"imported from the {category.name} category", channel_state.archived_at(channel),
                target_id=target_id, notes=_human_topic(channel.topic), deleting=False,
            )
            if not sent:
                failed.append(channel)
            if n % PROGRESS_EVERY == 0 or n == len(channels):
                await progress.edit(content=f"✅ I can read all {len(channels)} channels ({total:,} messages). "
                                            f"Saving them to {target.mention}: {n} of {len(channels)} done.")
        done = len(channels) - len(failed)
        text = f"✅ Saved {done} of {len(channels)} channels from **{category.name}** to {target.mention}."
        if failed:
            text += " These failed, the errors are in the error log: " + ", ".join(c.mention for c in failed)
        await ctx.channel.send(text[:2000])

def setup(bot):
    bot.add_cog(ReferenceArchive(bot))
