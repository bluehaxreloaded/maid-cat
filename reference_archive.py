""".referencearchive and .staffarchive: save an HTML transcript of a channel, with notes, to an archive channel.
The channel itself is left as it is."""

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


def setup(bot):
    bot.add_cog(ReferenceArchive(bot))
