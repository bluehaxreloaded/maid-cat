import discord
import records
import asyncio
import nnid_files
from perms import command_with_perms
from helpee import (
    channel_name_for,
    find_open_channel,
    restore_helpee_access,
    member_from_topic,
    sync_helpee_role,
)
from exceptions import CategoryNotFound
from log import log_to_soaper_log
from discord.ext import commands
from discord.ext.bridge import BridgeOption
from constants import (
    NNID_CHANNEL_SUFFIX,
    BOOM_EMOTE_ID,
    NNID_CHANNEL_CATEGORY_ID,
    HELPEE_ROLE_ID,
    is_late_night_hours,
)


class NNIDCog(commands.Cog):  # NNID commands
    def __init__(self, bot):
        self.bot = bot

    async def create_nnid_interface(self, channel, user):
        """The welcome message for new NNID channels, which asks for the first file"""
        await nnid_files.start(channel, user)

        # Send late night delay warning if applicable
        if is_late_night_hours():
            late_night_embed = discord.Embed(
                title="🌕 After Hours Notice",
                description="Most of our staff are offline right now, so it may take longer than usual to start your NNID transfer or answer questions.\n\nIn the meantime, please follow the instructions above. We'll get to you as soon as we can.",
                color=discord.Color(0xD50032),
            )
            (late_night_embed.set_footer(text="Thanks for waiting!"),)
            await channel.send(embed=late_night_embed)

    async def create_nnid_channel_for_user(
        self,
        guild: discord.Guild,
        user: discord.Member,
        requester: discord.Member = None,
        ctx: commands.Context | discord.Interaction = None,
    ):
        """
        Helper function to create a NNID channel.
        Returns tuple: (success: bool, channel: discord.TextChannel | None, message: str)
        """
        # Restricted users can't get a channel, even if they were restricted partway through the request
        restriction = await records.restriction_for(user)
        if restriction:
            how = "Finished the request form" if requester is None or requester.id == user.id else f"Requested by {requester.name}"
            await records.log_restricted_attempt(guild, user, "NNID", how, restriction, by=requester)
            return False, None, records.restricted_text("NNID", restriction)
        channel_name = channel_name_for(user, NNID_CHANNEL_SUFFIX)

        # Only check channels in the NNID category (exclude archived)
        existing_channel = find_open_channel(
            guild, user, [NNID_CHANNEL_CATEGORY_ID], NNID_CHANNEL_SUFFIX
        )

        if existing_channel:
            # they may have lost access by leaving and rejoining the server
            await restore_helpee_access(existing_channel, user)
            return (
                False,
                existing_channel,
                f"NNID channel already made for `{user.name}`",
            )

        category = discord.utils.get(guild.categories, id=NNID_CHANNEL_CATEGORY_ID)
        if not category:
            return False, None, "NNID category not found"

        try:
            new_channel = await guild.create_text_channel(
                name=channel_name,
                category=category,
                topic=f"This is the NNID channel for <@{user.id}>, please follow all provided instructions.",
            )
            await records.set_channel_helpee(new_channel, user.id)

            await new_channel.set_permissions(user, read_messages=True)

            await self.create_nnid_interface(new_channel, user)

            if ctx:
                try:
                    await log_to_soaper_log(ctx, "Created NNID Channel")
                except Exception:
                    pass

            if HELPEE_ROLE_ID:
                try:
                    role = guild.get_role(HELPEE_ROLE_ID)
                    if role and role not in user.roles:
                        await user.add_roles(role)
                except Exception:
                    pass

            return True, new_channel, "Channel created successfully"

        except Exception as e:
            return False, None, f"Error creating channel: {str(e)}"

    async def deletennid(
        self,
        channel: discord.TextChannel,
        ctx: commands.Context | discord.Interaction = None,
    ):
        """Helper method to archive a NNID channel (revoke access, move to temp archive for deletion)."""
        soap_cog = self.bot.get_cog("SoapCog")
        if soap_cog:
            await soap_cog.archive_channel(channel, ctx, is_soap=False)
        else:
            # Fallback: delete immediately if SoapCog not available
            # Revoke helpee role, unless they still have another open SOAP/NNID channel
            member = await member_from_topic(channel)
            if member:
                await sync_helpee_role(member, moved={channel.id: None})
            await channel.send("Self-destruct sequence initiated!")
            await channel.send(f"<a:boomparrot:{BOOM_EMOTE_ID}>")
            await asyncio.sleep(2.75)
            await channel.delete()
            if ctx:
                try:
                    await log_to_soaper_log(ctx, "Removed NNID Channel")
                except Exception:
                    pass

    @command_with_perms(
        min_role="Developer",
        name="creatennid",
        aliases=["nnid", "setupnnid", "createnn"],
        help="Sets up NNID channel",
    )
    async def creatennid(
        self,
        ctx,
        user: BridgeOption(discord.Member, "User to create an NNID channel for"),
    ):
        restriction = await records.restriction_for(user)
        if restriction:
            await ctx.respond(
                f"`{user.name}` is restricted from NNID transfers, so a channel can't be opened for them. "
                "Use `.unrestrict` first if this should go ahead."
            )
            await records.log_restricted_attempt(ctx.guild, user, "NNID", "`.creatennid`", restriction, by=ctx.author)
            return
        channel_name = channel_name_for(user, NNID_CHANNEL_SUFFIX)
        # Only open NNID channels count as existing (archived ones don't)
        channel = find_open_channel(
            ctx.guild, user, [NNID_CHANNEL_CATEGORY_ID], NNID_CHANNEL_SUFFIX
        )

        if channel:
            await ctx.respond(
                f"NNID channel already made for `{user.name}` at {channel.jump_url}"
            )
            # they may have lost access by leaving and rejoining the server
            await restore_helpee_access(channel, user)
        else:
            category = discord.utils.get(
                ctx.guild.categories, id=NNID_CHANNEL_CATEGORY_ID
            )
            if category:
                new = await ctx.guild.create_text_channel(
                    name=channel_name,
                    category=category,
                    topic=f"This is the NNID channel for <@{user.id}>, please follow all provided instructions.",
                )
                await records.set_channel_helpee(new, user.id)
            else:
                raise CategoryNotFound(NNID_CHANNEL_CATEGORY_ID)

            await new.set_permissions(user, read_messages=True)
            await self.create_nnid_interface(new, user)
            await ctx.respond(new.jump_url)
            await log_to_soaper_log(ctx, "Created NNID Channel")
            if HELPEE_ROLE_ID:
                try:
                    role = ctx.guild.get_role(HELPEE_ROLE_ID)
                    if role and role not in user.roles:
                        await user.add_roles(role)
                except Exception:
                    pass


def setup(bot):
    return bot.add_cog(NNIDCog(bot))
