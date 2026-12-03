""".referencearchive and .staffarchive: save an HTML transcript of a channel, with notes, to an archive channel.
The channel itself is left as it is. .importarchive does the same for every channel in a category, once,
to move the old archive categories over."""

import discord
from discord.ext import commands
from discord.ext.bridge import BridgeOption

import constants
from perms import command_with_perms
from transcript import send_transcript

# Optional: leave these unset in constants.py and the matching command says it isn't set up
REFERENCE_ARCHIVE_CHANNEL_ID = getattr(constants, "REFERENCE_ARCHIVE_CHANNEL_ID", None)
STAFF_ARCHIVE_CHANNEL_ID = getattr(constants, "STAFF_ARCHIVE_CHANNEL_ID", None)
NOTES_MAX_LENGTH = 1000


class ReferenceArchive(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def _archive(self, ctx, channel: discord.TextChannel, notes: str | None, target_id: int | None, where: str):
        if not target_id:
            return await ctx.respond(f"The {where} channel isn't set up.", ephemeral=True)
        notes = (notes or "").strip() or None
        if notes and len(notes) > NOTES_MAX_LENGTH:
            return await ctx.respond(f"Notes can be up to {NOTES_MAX_LENGTH} characters.", ephemeral=True)
        if channel.id == target_id:
            return await ctx.respond(f"That's the {where} channel itself.", ephemeral=True)
        await ctx.defer()
        sent = await send_transcript(
            self.bot, channel, f"saved to the {where}",
            target_id=target_id, notes=notes, saved_by=ctx.author, deleting=False,
        )
        if sent:
            await ctx.respond(f"📦 Saved {channel.mention} to <#{target_id}>.")
        else:
            await ctx.respond(f"Couldn't save {channel.mention}. The error is in the error log.")

    @command_with_perms(
        min_role="Soaper",
        name="referencearchive",
        aliases=["refarchive"],
        help="Save a transcript of a channel to the reference archive: .referencearchive #channel notes",
    )
    async def referencearchive(
        self,
        ctx,
        channel: BridgeOption(discord.TextChannel, "Channel to save"),
        *,
        notes: BridgeOption(str, "Notes about it", required=False) = None,
    ):
        await self._archive(ctx, channel, notes, REFERENCE_ARCHIVE_CHANNEL_ID, "reference archive")

    @command_with_perms(
        min_role="Staff",
        name="staffarchive",
        help="Save a transcript of a channel to the staff archive: .staffarchive #channel notes",
    )
    async def staffarchive(
        self,
        ctx,
        channel: BridgeOption(discord.TextChannel, "Channel to save"),
        *,
        notes: BridgeOption(str, "Notes about it", required=False) = None,
    ):
        await self._archive(ctx, channel, notes, STAFF_ARCHIVE_CHANNEL_ID, "staff archive")

    @command_with_perms(
        allowed_roles=["Developer"],
        name="importarchive",
        help="One-time import: save every channel in a category to an archive. .importarchive reference|staff <category ID>",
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
        channels = [c for c in category.text_channels if c.id != target_id]
        if not channels:
            return await ctx.respond(f"**{category.name}** has no text channels.", ephemeral=True)

        await ctx.defer()
        await ctx.respond(f"📦 Saving {len(channels)} channels from **{category.name}** to <#{target_id}>...")
        failed = []
        # Oldest first, so the archive reads in the order the channels were made
        for channel in sorted(channels, key=lambda c: c.created_at):
            sent = await send_transcript(
                self.bot, channel, f"imported from the {category.name} category",
                target_id=target_id, notes=channel.topic, deleting=False,
            )
            if not sent:
                failed.append(channel)
        done = len(channels) - len(failed)
        text = f"✅ Saved {done} of {len(channels)} channels from **{category.name}** to <#{target_id}>."
        if failed:
            text += " These failed, the errors are in the error log: " + ", ".join(c.mention for c in failed)
        await ctx.channel.send(text[:2000])


def setup(bot):
    bot.add_cog(ReferenceArchive(bot))
