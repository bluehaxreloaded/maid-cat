import discord
import asyncio
from datetime import datetime, timezone, timedelta
from discord.ext import commands
import re
from discord.ext.bridge import BridgeOption
from perms import command_with_perms
import db
import records
from channel_state import helpee_id
from helpee import HELPEE_LEFT_TITLE
from serial import read_serial
from constants import (
    JOIN_LEAVE_LOG_ID,
    SPAM_BOT_CHANNEL_ID,
    BAN_LOG_ID,
    MESSAGE_LOG_ID,
    RESTRICTED_ROLE_ID,
    SOAP_CHANNEL_SUFFIX,
    NNID_CHANNEL_SUFFIX,
    SOAP_CHANNEL_CATEGORY_ID,
    MANUAL_SOAP_CATEGORY_ID,
    NNID_CHANNEL_CATEGORY_ID,
)


def _format_account_age(created_at: datetime) -> str:
    """Return a rough human-readable age like '6 years, 8 months, 23 days'."""
    now = datetime.now(timezone.utc)
    delta = now - created_at

    # Approximate months/years
    days = delta.days
    years, days = divmod(days, 365)
    months, days = divmod(days, 30)

    parts = []
    if years:
        parts.append(f"{years} year{'s' if years != 1 else ''}")
    if months:
        parts.append(f"{months} month{'s' if months != 1 else ''}")
    if days or not parts:
        parts.append(f"{days} day{'s' if days != 1 else ''}")

    return ", ".join(parts)



def _format_timeout_duration(until: datetime) -> str:
    """Return a human-readable timeout length like '10 minutes' or '1 hour, 5 minutes'."""
    now = datetime.now(timezone.utc)
    # If already expired or invalid, just say expired
    if until <= now:
        return "expired"

    delta = until - now
    # Add 59 seconds so we effectively round UP to the next minute
    total_seconds = max(0, int(delta.total_seconds() + 59))
    days, rem = divmod(total_seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)

    parts: list[str] = []
    if days:
        parts.append(f"{days} day{'s' if days != 1 else ''}")
    if hours:
        parts.append(f"{hours} hour{'s' if hours != 1 else ''}")
    if minutes or not parts:
        parts.append(f"{minutes} minute{'s' if minutes != 1 else ''}")

    return ", ".join(parts)


DURATION_UNITS = {
    "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
    "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
    "d": 86400, "day": 86400, "days": 86400,
    "w": 604800, "wk": 604800, "wks": 604800, "week": 604800, "weeks": 604800,
    "mo": 2592000, "month": 2592000, "months": 2592000,
    "y": 31536000, "yr": 31536000, "year": 31536000, "years": 31536000,
}
DURATION_PART_RE = re.compile(r"(\d+)\s*([a-z]+)")
PERMANENT_WORDS = {"perm", "permanent", "permanently", "forever", "indefinite"}


def parse_duration(text: str | None):
    """A restriction length like 30m, 12h, 7d, 2w, 1mo or 1d12h.
    Returns a timedelta, None for permanent (nothing given, or "perm"), or False if it isn't a length."""
    if not text:
        return None
    text = text.strip().lower()
    if text in PERMANENT_WORDS:
        return None
    pos, seconds = 0, 0
    for match in DURATION_PART_RE.finditer(text):
        if text[pos:match.start()].strip() or match.group(2) not in DURATION_UNITS:
            return False
        seconds += int(match.group(1)) * DURATION_UNITS[match.group(2)]
        pos = match.end()
    if pos == 0 or text[pos:].strip() or seconds <= 0:
        return False
    return timedelta(seconds=min(seconds, 10 * 31536000))


def _restriction_length(expires_at: datetime | None) -> str:
    if expires_at is None:
        return "Permanent"
    return f"{_format_timeout_duration(expires_at)}, ends <t:{int(expires_at.timestamp())}:f> (<t:{int(expires_at.timestamp())}:R>)"


class HelpeeLeftView(discord.ui.View):
    """View with a button to close the channel when the helpee has left."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Close Channel",
        style=discord.ButtonStyle.danger,
        emoji="🧹",
        custom_id="helpee_left_close_channel",
    )
    async def close_channel_button(
        self, button: discord.ui.Button, interaction: discord.Interaction
    ):
        for item in self.children:
            item.disabled = True
        try:
            await interaction.response.edit_message(view=self)
        except Exception:
            pass

        channel = interaction.channel
        if not channel or not channel.category:
            return

        is_soap = (
            channel.category.id == SOAP_CHANNEL_CATEGORY_ID
            and channel.name.endswith(SOAP_CHANNEL_SUFFIX)
        ) or channel.category.id == MANUAL_SOAP_CATEGORY_ID
        is_nnid = (
            channel.category.id == NNID_CHANNEL_CATEGORY_ID
            and channel.name.endswith(NNID_CHANNEL_SUFFIX)
        )

        if is_soap:
            soap_cog = interaction.client.get_cog("SoapCog")
            if soap_cog:
                await soap_cog.deletesoap(channel, interaction)
        elif is_nnid:
            nnid_cog = interaction.client.get_cog("NNIDCog")
            if nnid_cog:
                await nnid_cog.deletennid(channel, interaction)


class ModerationCog(commands.Cog):
    """Basic moderation/utility events like join/leave logging and spam-bot handling."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # User IDs currently being banned by the honeypot. on_member_ban fires
        # before the audit log entry is readable, so the reason check alone
        # can't reliably tell a honeypot ban apart from a manual one.
        self._honeypot_ban_ids: set[int] = set()

    async def _send_member_log(self, member: discord.Member, joined: bool):
        """Send a join/leave embed to the JOIN_LEAVE_LOG_ID channel."""
        guild = member.guild
        channel = guild.get_channel(JOIN_LEAVE_LOG_ID)
        if channel is None:
            return

        action = "Member Joined" if joined else "Member Left"
        color = discord.Color.green() if joined else discord.Color.red()

        embed = discord.Embed(color=color)
        embed.set_author(name=action, icon_url=member.display_avatar.url)

        # Mention + username
        embed.add_field(
            name="",
            value=f"{member.mention} {member}",
            inline=False,
        )

        # Account age
        age_str = _format_account_age(member.created_at)
        embed.add_field(name="Account Age", value=age_str, inline=False)

        embed.timestamp = datetime.now(timezone.utc)
        embed.set_footer(text=f"ID: {member.id}")

        await channel.send(embed=embed)

    async def _log_mod_action(
        self,
        *,
        guild: discord.Guild,
        user: discord.Member | discord.User,
        action: str,
        moderator: discord.Member | discord.User | None = None,
        reason: str | None = None,
        source: str | None = None,
        timeout_until: datetime | None = None,
        restrict_until: datetime | None = None,
        restrict_permanent: bool = False,
    ):
        """Log moderation actions (ban, kick, timeout, restrict, etc.) to the ban log channel."""
        if not BAN_LOG_ID:
            return

        log_channel = guild.get_channel(BAN_LOG_ID)
        if log_channel is None:
            return

        if action.lower() == "ban":
            title = "🔨 Member Banned"
            color = discord.Color.red()
        elif action.lower() == "unban":
            title = "✅ Member Unbanned"
            color = discord.Color.green()
        elif action.lower() == "timeout":
            title = "⏰ Member Timed Out"
            color = discord.Color.yellow()
        elif action.lower() == "untimeout":
            title = "✅ Timeout Removed"
            color = discord.Color.green()
        elif action.lower() == "restrict":
            title = "⛔ Member Restricted"
            color = discord.Color.red()
        elif action.lower() == "unrestrict":
            title = "✅ Restriction Removed"
            color = discord.Color.green()
        else:  # kick
            title = "🔨 Member Kicked"
            color = discord.Color.orange()

        embed = discord.Embed(
            title=title,
            color=color,
        )
        # Show who performed the action (or source, e.g., Honeypot)
        if source:
            author_name = source
            # For honeypot, use bot's avatar
            author_icon = self.bot.user.display_avatar.url if self.bot.user else None
        elif moderator:
            author_name = str(moderator)
            author_icon = moderator.display_avatar.url
        else:
            author_name = "Unknown"
            author_icon = self.bot.user.display_avatar.url if self.bot.user else None

        embed.set_author(name=author_name, icon_url=author_icon)
        embed.set_thumbnail(url=user.display_avatar.url)

        # User mention and username
        embed.add_field(
            name="",
            value=f"{user.mention} {user}",
            inline=False,
        )

        # Timeout length, if applicable
        if action.lower() == "timeout" and timeout_until is not None:
            length_str = _format_timeout_duration(timeout_until)
            embed.add_field(
                name="Timeout Length",
                value=length_str,
                inline=False,
            )

        if action.lower() == "restrict" and (restrict_until is not None or restrict_permanent):
            embed.add_field(
                name="Restriction Length",
                value=_restriction_length(restrict_until),
                inline=False,
            )

        embed.timestamp = datetime.now(timezone.utc)
        embed.set_footer(text=f"ID: {user.id}")

        # Reason, if available
        if reason:
            embed.add_field(
                name="Reason",
                value=reason,
                inline=False,
            )

        try:
            await log_channel.send(embed=embed)
        except Exception:
            pass

    async def _ensure_spam_bot_info_message(self, guild: discord.Guild):
        """Ensure the spam bot channel has the info embed present."""
        if not SPAM_BOT_CHANNEL_ID:
            return

        channel = guild.get_channel(SPAM_BOT_CHANNEL_ID)
        if channel is None or not isinstance(channel, discord.TextChannel):
            return

        info_title = "🍯 Honeypot"

        # Look for an existing info message from the bot
        message_exists = False
        try:
            async for msg in channel.history(limit=25):
                if (
                    msg.author == self.bot.user
                    and msg.embeds
                    and msg.embeds[0].title == info_title
                ):
                    message_exists = True
                    break
        except Exception:
            pass

        # If message doesn't exist, clear channel and send new one
        if not message_exists:
            # Clear the channel first
            try:
                await channel.purge()
            except Exception:
                # If purge fails, continue anyway to try sending the message
                pass

            # Send the info embed
            embed = discord.Embed(
                title=info_title,
                description=(
                    "This channel catches spam bots that flood the server with messages.\n\n"
                    "**Do not send messages here.** Anyone who does is banned from the server. "
                    "If you're human, ignore this channel or hide it from your channel list."
                ),
                color=discord.Color.yellow(),
            )

            try:
                await channel.send(embed=embed)
            except Exception:
                pass

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        await self._send_member_log(member, joined=True)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        await self._send_member_log(member, joined=False)
        # Also check if this was a kick and log it
        await self._maybe_log_kick(member)
        # If the member had a SOAP/NNID channel, alert in that channel with a close button
        await self._maybe_alert_helpee_left(member)

    @commands.Cog.listener()
    async def on_ready(self):
        """On startup, ensure the spam bot info message exists in each guild."""
        self.bot.add_view(HelpeeLeftView())
        for guild in self.bot.guilds:
            await self._ensure_spam_bot_info_message(guild)

    @commands.Cog.listener()
    async def on_member_ban(self, guild: discord.Guild, user: discord.User):
        """Log all ban actions (except honeypot, which is already logged explicitly)."""
        if not BAN_LOG_ID:
            return

        # Skip honeypot bans (already logged explicitly)
        if user.id in self._honeypot_ban_ids:
            return

        moderator = None
        reason = None

        try:
            async for entry in guild.audit_logs(
                action=discord.AuditLogAction.ban, limit=5
            ):
                if entry.target.id == user.id:
                    moderator = entry.user
                    reason = entry.reason
                    break
        except Exception:
            pass

        # Skip if this was the honeypot ban (already logged)
        if reason == "Spam bot auto-ban/unban":
            return

        await self._log_mod_action(
            guild=guild,
            user=user,
            action="ban",
            moderator=moderator,
            reason=reason,
            source=None,
        )

    @commands.Cog.listener()
    async def on_member_unban(self, guild: discord.Guild, user: discord.User):
        """Log all unban actions."""
        if not BAN_LOG_ID:
            return

        moderator = None
        reason = None

        try:
            async for entry in guild.audit_logs(
                action=discord.AuditLogAction.unban, limit=5
            ):
                if entry.target.id == user.id:
                    moderator = entry.user
                    reason = entry.reason
                    break
        except Exception:
            pass

        await self._log_mod_action(
            guild=guild,
            user=user,
            action="unban",
            moderator=moderator,
            reason=reason,
            source=None,
        )

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        """Log timeout actions when a member's timeout status changes."""
        if not BAN_LOG_ID:
            return

        # Check if timeout status changed (Pycord uses communication_disabled_until for timeouts)
        before_timeout = getattr(before, "communication_disabled_until", None)
        after_timeout = getattr(after, "communication_disabled_until", None)

        # Timeout was applied
        if before_timeout is None and after_timeout is not None:
            moderator = None
            reason = None

            try:
                async for entry in after.guild.audit_logs(
                    action=discord.AuditLogAction.member_update, limit=10
                ):
                    if (
                        entry.target.id == after.id
                        and getattr(entry.after, "communication_disabled_until", None)
                        is not None
                        and getattr(entry.before, "communication_disabled_until", None)
                        is None
                    ):
                        moderator = entry.user
                        reason = entry.reason
                        break
            except Exception:
                pass

            await self._log_mod_action(
                guild=after.guild,
                user=after,
                action="timeout",
                moderator=moderator,
                reason=reason,
                source=None,
                timeout_until=after_timeout,
            )
        # Timeout was removed
        elif before_timeout is not None and after_timeout is None:
            moderator = None
            reason = None

            try:
                async for entry in after.guild.audit_logs(
                    action=discord.AuditLogAction.member_update, limit=10
                ):
                    if (
                        entry.target.id == after.id
                        and getattr(entry.after, "communication_disabled_until", None)
                        is None
                        and getattr(entry.before, "communication_disabled_until", None)
                    ):
                        moderator = entry.user
                        reason = entry.reason
                        break
            except Exception:
                pass

            # Log as "untimeout"
            await self._log_mod_action(
                guild=after.guild,
                user=after,
                action="untimeout",
                moderator=moderator,
                reason=reason,
                source=None,
            )

    # Message edit/delete logs

    def _get_message_log_channel(
        self, guild: discord.Guild
    ) -> discord.TextChannel | None:
        """Return the message log channel, if configured."""
        if not MESSAGE_LOG_ID:
            return None
        channel = guild.get_channel(MESSAGE_LOG_ID)
        if isinstance(channel, discord.TextChannel):
            return channel
        return None

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message):
        """Log message edits in the message log channel (Dyno-style)."""
        # Ignore DMs and bots
        if not after.guild or after.author.bot:
            return

        # No channel configured
        log_channel = self._get_message_log_channel(after.guild)
        if log_channel is None:
            return

        # Skip if content didn't actually change or we don't have old content
        if before.content == after.content:
            return

        # Build embed
        embed = discord.Embed(color=discord.Color.blurple())
        # Author is the user who edited the message
        embed.set_author(
            name=str(after.author),
            icon_url=after.author.display_avatar.url,
        )

        # One-line description with channel and jump link
        desc = f"Message edited in {after.channel.mention}"
        try:
            desc += f" • [Jump to Message]({after.jump_url})"
        except Exception:
            pass
        embed.description = desc

        before_text = before.content or "*no content*"
        after_text = after.content or "*no content*"

        # Truncate to avoid hitting field limits
        if len(before_text) > 1024:
            before_text = before_text[:1021] + "..."
        if len(after_text) > 1024:
            after_text = after_text[:1021] + "..."

        embed.add_field(name="Before", value=before_text, inline=False)
        embed.add_field(name="After", value=after_text, inline=False)

        embed.timestamp = datetime.now(timezone.utc)
        embed.set_footer(text=f"User ID: {after.author.id}")

        try:
            await log_channel.send(embed=embed)
        except Exception:
            pass

    @commands.Cog.listener()
    async def on_message_delete(self, message: discord.Message):
        """Log message deletions in the message log channel (Dyno-style)."""
        # Ignore DMs and bots
        if not message.guild or message.author.bot:
            return

        log_channel = self._get_message_log_channel(message.guild)
        if log_channel is None:
            return

        embed = discord.Embed(color=discord.Color.red())
        embed.set_author(
            name=str(message.author),
            icon_url=message.author.display_avatar.url,
        )

        content = message.content or "*no content*"
        if len(content) > 1024:
            content = content[:1021] + "..."

        first_line = f"**Message sent by {message.author.mention} • Deleted in {message.channel.mention}**"
        embed.description = f"{first_line}\n{content}"

        embed.timestamp = datetime.now(timezone.utc)
        embed.set_footer(
            text=f"Author: {message.author.id} | Message ID: {message.id}"
        )

        try:
            await log_channel.send(embed=embed)
        except Exception:
            pass

    @command_with_perms(
        min_role="Developer",
        name="resethoneypot",
        help="Wipe the honeypot channel and resend the info embed. Developers only.",
    )
    async def reset_spam_bot_channel(self, ctx):
        """
        Wipe the honeypot channel and resend the info embed.
        Requires Developer role.
        """
        if not SPAM_BOT_CHANNEL_ID:
            return await ctx.respond(
                "SPAM_BOT_CHANNEL_ID is not configured in constants.py.", ephemeral=True
            )

        channel = ctx.guild.get_channel(SPAM_BOT_CHANNEL_ID)
        if channel is None or not isinstance(channel, discord.TextChannel):
            return await ctx.respond(
                "Spam bot channel not found or is not a text channel.", ephemeral=True
            )

        # Purge all messages in the spam bot channel
        try:
            await channel.purge()
        except Exception:
            return await ctx.respond(
                "Failed to clear the spam bot channel. Check my permissions.",
                ephemeral=True,
            )

        # Ensure info message is resent
        await self._ensure_spam_bot_info_message(ctx.guild)
        await ctx.respond(
            f"Spam bot channel {channel.mention} has been reset and the info embed was resent.",
            ephemeral=True,
        )

    async def _guild_member(
        self, guild: discord.Guild, user: discord.User
    ) -> discord.Member | None:
        """The user as a member of the guild, or None if they aren't in it."""
        member = guild.get_member(user.id)
        if member is None:
            try:
                member = await guild.fetch_member(user.id)
            except discord.NotFound:
                return None
        return member

    async def _restriction_setup(self, ctx):
        """The restricted role, or None after telling the moderator what's wrong."""
        if not RESTRICTED_ROLE_ID:
            embed = discord.Embed(
                title="❌ Configuration Error",
                description="RESTRICTED_ROLE_ID is not configured in constants.py.",
                color=discord.Color.red(),
            )
            await ctx.respond(embed=embed, ephemeral=True)
            return None
        restricted_role = ctx.guild.get_role(RESTRICTED_ROLE_ID)
        if restricted_role is None:
            embed = discord.Embed(
                title="❌ Configuration Error",
                description="Restricted role not found. Check RESTRICTED_ROLE_ID in constants.py.",
                color=discord.Color.red(),
            )
            await ctx.respond(embed=embed, ephemeral=True)
            return None
        return restricted_role

    def _mark_own_role_change(self, user_id: int):
        """Tell the tracking cog this role change is the bot's own, so it isn't recorded twice."""
        tracking = self.bot.get_cog("TrackingCog")
        if tracking:
            tracking.own_role_changes.add(user_id)

    @command_with_perms(
        min_role="Staff",
        name="restrict",
        aliases=["blacklist"],
        help="Stop a user requesting SOAP/NNID transfers, permanently or for a time (e.g. 7d)",
    )
    async def restrict_user(
        self,
        ctx,
        user: BridgeOption(discord.User, "User to restrict"),
        duration: BridgeOption(str, "How long, e.g. 30m, 12h, 7d, 2w, 1mo. Leave empty for permanent", required=False) = None,
        *,
        reason: BridgeOption(str, "Why they're being restricted", required=False) = None,
    ):
        """
        Restrict a user from requesting SOAP/NNID transfers.
        Requires Staff role or higher.
        """
        length = parse_duration(duration)
        if length is False and duration and duration[0].isdigit() and reason:
            # .restrict @user 2 weeks reason: the unit is the next word
            unit, _, rest = reason.partition(" ")
            combined = parse_duration(f"{duration} {unit}")
            if combined is not False:
                length, reason = combined, rest.strip() or None
        if length is False:
            # Anything starting with a number was meant as a length, so a typo there shouldn't become permanent
            if getattr(ctx, "is_app", False) or (duration and duration[0].isdigit()):
                embed = discord.Embed(
                    title="❌ Invalid Length",
                    description=f"`{duration}` isn't a length. Use something like `30m`, `12h`, `7d`, `2w` or `1mo`, or leave it empty for permanent.",
                    color=discord.Color.red(),
                )
                return await ctx.respond(embed=embed, ephemeral=True)
            # .restrict @user some reason: the first word was part of the reason, not a length
            reason = f"{duration} {reason}" if reason else duration
            length = None
        expires_at = datetime.now(timezone.utc) + length if length else None
        if expires_at and not db.enabled():
            embed = discord.Embed(
                title="❌ Database Not Set Up",
                description="Temporary restrictions need the database. Leave out the length to restrict permanently.",
                color=discord.Color.red(),
            )
            return await ctx.respond(embed=embed, ephemeral=True)

        restricted_role = await self._restriction_setup(ctx)
        if restricted_role is None:
            return

        member = await self._guild_member(ctx.guild, user)
        if member is None:
            # Roles can only be given to members, but with the database it's applied if they rejoin
            if not db.enabled():
                embed = discord.Embed(
                    title="❌ Not in Server",
                    description=f"{user.mention} isn't in the server, so they can't be given the restricted role.",
                    color=discord.Color.red(),
                )
                return await ctx.respond(embed=embed, ephemeral=True)
            await records.add_restriction(user, moderator_id=ctx.author.id, reason=reason, expires_at=expires_at)
            await self._log_mod_action(
                guild=ctx.guild, user=user, action="restrict", moderator=ctx.author, reason=reason,
                source=None, restrict_until=expires_at, restrict_permanent=expires_at is None,
            )
            embed = discord.Embed(
                title="✅ User Restricted",
                description=f"{user.mention} isn't in the server. They'll get the restricted role if they rejoin.",
                color=discord.Color.red(),
            )
            embed.add_field(name="Length", value=_restriction_length(expires_at), inline=True)
            embed.set_footer(text=f"User ID: {user.id}")
            return await ctx.respond(embed=embed, ephemeral=True)
        user = member

        # Check role hierarchy - can't restrict users with equal or higher roles
        if (
            ctx.author.top_role.position <= user.top_role.position
            and ctx.author != ctx.guild.owner
        ):
            embed = discord.Embed(
                title="❌ Permission Denied",
                description=f"You cannot restrict {user.mention} because they have an equal or higher role than you.",
                color=discord.Color.red(),
            )
            return await ctx.respond(embed=embed, ephemeral=True)

        already = restricted_role in user.roles
        if already and not db.enabled():
            embed = discord.Embed(
                title="⚠️ Already Restricted",
                description=f"{user.mention} is already restricted from requesting SOAP/NNID transfers.",
                color=discord.Color.orange(),
            )
            return await ctx.respond(embed=embed, ephemeral=True)

        # Record it first, so the role change below is already known when Discord reports it
        await records.add_restriction(user, moderator_id=ctx.author.id, reason=reason, expires_at=expires_at)

        if not already:
            self._mark_own_role_change(user.id)
            try:
                await user.add_roles(
                    restricted_role, reason=reason or f"Restricted by {ctx.author}"
                )
            except discord.Forbidden:
                await records.end_restriction(user.id, ended_by=None, end_reason="role could not be added")
                embed = discord.Embed(
                    title="❌ Permission Error",
                    description="I don't have permission to add roles. Check my permissions.",
                    color=discord.Color.red(),
                )
                return await ctx.respond(embed=embed, ephemeral=True)
            except discord.HTTPException as e:
                await records.end_restriction(user.id, ended_by=None, end_reason="role could not be added")
                embed = discord.Embed(
                    title="❌ Error",
                    description=f"Failed to restrict user: {e}",
                    color=discord.Color.red(),
                )
                return await ctx.respond(embed=embed, ephemeral=True)

        # Log the action
        await self._log_mod_action(
            guild=ctx.guild,
            user=user,
            action="restrict",
            moderator=ctx.author,
            reason=reason,
            source=None,
            restrict_until=expires_at,
            restrict_permanent=expires_at is None,
        )

        embed = discord.Embed(
            title="✅ Restriction Updated" if already else "✅ User Restricted",
            description=(
                f"{user.mention}'s restriction has been changed."
                if already
                else f"{user.mention} has been restricted from requesting SOAP/NNID transfers."
            ),
            color=discord.Color.red(),
        )
        embed.set_thumbnail(url=user.display_avatar.url)
        embed.add_field(
            name="Moderator",
            value=ctx.author.mention,
            inline=True,
        )
        embed.add_field(name="Length", value=_restriction_length(expires_at), inline=True)
        if reason:
            embed.add_field(
                name="Reason",
                value=reason,
                inline=False,
            )
        # Restricting leaves a channel they already have open (on purpose), so just mention it
        from helpee import find_open_channel

        open_channels = [
            c for c in (
                find_open_channel(ctx.guild, user, [SOAP_CHANNEL_CATEGORY_ID, MANUAL_SOAP_CATEGORY_ID], SOAP_CHANNEL_SUFFIX),
                find_open_channel(ctx.guild, user, [NNID_CHANNEL_CATEGORY_ID], NNID_CHANNEL_SUFFIX),
            ) if c
        ]
        if open_channels:
            embed.add_field(
                name="Still Open",
                value=" ".join(c.mention for c in open_channels),
                inline=False,
            )
        embed.set_footer(text=f"User ID: {user.id}")

        await ctx.respond(embed=embed, ephemeral=True)

    @command_with_perms(
        min_role="Staff",
        name="restrictreason",
        aliases=["setreason", "editreason"],
        help="Add or change the reason on a user's or serial's restriction: .restrictreason @user|serial reason",
    )
    async def restrict_reason(
        self,
        ctx,
        target: BridgeOption(str, "The restricted user (mention or ID) or serial"),
        *,
        reason: BridgeOption(str, "Why they're restricted"),
    ):
        if not db.enabled():
            return await ctx.respond("Restriction reasons need the database, which isn't set up.", ephemeral=True)
        target, reason = target.strip(), reason.strip()
        shown = discord.utils.escape_markdown(target)[:40]
        if m := re.match(r"^(?:<@!?(\d{15,20})>|(\d{15,20}))$", target):
            user_id = int(m.group(1) or m.group(2))
            what, lift = f"<@{user_id}>", f"`.unrestrict {user_id}`"
            old = await records.set_restriction_reason(user_id, reason)
        elif info := read_serial(target):
            what, lift = f"`{info.serial}`", f"`.unrestrictserial {info.serial}`"
            old = await records.set_serial_restriction_reason(info.serial, reason)
        else:
            return await ctx.respond(f"`{shown}` isn't a user or a serial number.", ephemeral=True)
        if old is None:
            return await ctx.respond("Couldn't save that to the database. Please try again.", ephemeral=True)
        if not old:
            return await ctx.respond(f"{what} isn't restricted.", ephemeral=True,
                                     allowed_mentions=discord.AllowedMentions.none())
        embed = discord.Embed(
            title="📝 Restriction Reason Updated",
            description=f"{what}'s restriction now has this reason. Lift it with {lift}.",
            color=discord.Color.blue(),
        )
        embed.add_field(name="Reason", value=reason[:1024], inline=False)
        if old.get("reason"):
            embed.add_field(name="Was", value=old["reason"][:1024], inline=False)
        await ctx.respond(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @command_with_perms(
        min_role="Staff",
        name="unrestrict",
        aliases=["unblacklist"],
        help="Remove restriction from a user by removing the restricted role.",
    )
    async def unrestrict_user(self, ctx, user: discord.User, *, reason: str = None):
        """
        Remove restriction from a user.
        Requires Staff role or higher.
        """
        restricted_role = await self._restriction_setup(ctx)
        if restricted_role is None:
            return

        member = await self._guild_member(ctx.guild, user)
        if member is None:
            # Not in the server, but their restriction can still be ended so it isn't applied if they rejoin
            if await records.end_restriction(user.id, ended_by=ctx.author.id, end_reason="unrestricted"):
                await self._log_mod_action(
                    guild=ctx.guild, user=user, action="unrestrict", moderator=ctx.author, reason=reason, source=None
                )
                embed = discord.Embed(
                    title="✅ Restriction Removed",
                    description=f"{user.mention} isn't in the server, but their restriction has been removed.",
                    color=discord.Color.green(),
                )
                return await ctx.respond(embed=embed, ephemeral=True)
            embed = discord.Embed(
                title="❌ Not in Server",
                description=f"{user.mention} isn't in the server, so they don't have the restricted role.",
                color=discord.Color.red(),
            )
            return await ctx.respond(embed=embed, ephemeral=True)
        user = member

        # Check role hierarchy - can't unrestrict users with equal or higher roles (unless they're already restricted)
        # But we still check hierarchy to prevent abuse
        if (
            ctx.author.top_role.position <= user.top_role.position
            and ctx.author != ctx.guild.owner
        ):
            embed = discord.Embed(
                title="❌ Permission Denied",
                description=f"You cannot modify restrictions for {user.mention} because they have an equal or higher role than you.",
                color=discord.Color.red(),
            )
            return await ctx.respond(embed=embed, ephemeral=True)

        # Check if user has the role
        if restricted_role not in user.roles:
            await records.end_restriction(user.id, ended_by=ctx.author.id, end_reason="unrestricted")
            embed = discord.Embed(
                title="⚠️ Not Restricted",
                description=f"{user.mention} is not currently restricted.",
                color=discord.Color.orange(),
            )
            return await ctx.respond(embed=embed, ephemeral=True)

        # Remove the role
        self._mark_own_role_change(user.id)
        try:
            await user.remove_roles(
                restricted_role, reason=reason or f"Unrestricted by {ctx.author}"
            )
        except discord.Forbidden:
            embed = discord.Embed(
                title="❌ Permission Error",
                description="I don't have permission to remove roles. Check my permissions.",
                color=discord.Color.red(),
            )
            return await ctx.respond(embed=embed, ephemeral=True)
        except discord.HTTPException as e:
            embed = discord.Embed(
                title="❌ Error",
                description=f"Failed to unrestrict user: {e}",
                color=discord.Color.red(),
            )
            return await ctx.respond(embed=embed, ephemeral=True)
        await records.end_restriction(user.id, ended_by=ctx.author.id, end_reason="unrestricted")

        # Log the action
        await self._log_mod_action(
            guild=ctx.guild,
            user=user,
            action="unrestrict",
            moderator=ctx.author,
            reason=reason,
            source=None,
        )

        embed = discord.Embed(
            title="✅ Restriction Removed",
            description=f"Restriction has been removed from {user.mention}.\n\nThey can now request SOAP/NNID transfers again.",
            color=discord.Color.green(),
        )
        embed.set_thumbnail(url=user.display_avatar.url)
        embed.add_field(
            name="Moderator",
            value=ctx.author.mention,
            inline=True,
        )
        if reason:
            embed.add_field(
                name="Reason",
                value=reason,
                inline=False,
            )
        embed.set_footer(text=f"User ID: {user.id}")

        await ctx.respond(embed=embed, ephemeral=True)

    async def _maybe_log_kick(self, member: discord.Member):
        """Check recent audit logs to see if the member was kicked and log it."""
        if not BAN_LOG_ID:
            return

        guild = member.guild
        try:
            async for entry in guild.audit_logs(
                action=discord.AuditLogAction.kick, limit=5
            ):
                if entry.target.id == member.id:
                    # Only log if the kick is recent (within ~10 seconds)
                    if (
                        datetime.now(timezone.utc) - entry.created_at
                    ).total_seconds() <= 10:
                        await self._log_mod_action(
                            guild=guild,
                            user=member,
                            action="kick",
                            moderator=entry.user,
                            reason=entry.reason,
                            source=None,
                        )
                    break
        except Exception:
            pass

    async def _maybe_alert_helpee_left(self, member: discord.Member):
        """If the member had a SOAP or NNID channel, send an alert with a close button."""
        guild = member.guild

        for ch in guild.text_channels:
            if not ch.category or not isinstance(ch, discord.TextChannel):
                continue
            if helpee_id(ch) != member.id:
                continue
            # Channel belongs to this member - check if it's SOAP or NNID
            is_soap = (
                ch.category.id == SOAP_CHANNEL_CATEGORY_ID
                and ch.name.endswith(SOAP_CHANNEL_SUFFIX)
            ) or ch.category.id == MANUAL_SOAP_CATEGORY_ID
            is_nnid = ch.category.id == NNID_CHANNEL_CATEGORY_ID and ch.name.endswith(
                NNID_CHANNEL_SUFFIX
            )
            if not (is_soap or is_nnid):
                continue

            embed = discord.Embed(
                title=HELPEE_LEFT_TITLE,
                description=f"{member} (ID: {member.id}) has left the server.",
                color=discord.Color.orange(),
            )
            embed.set_footer(text="Click the button below to close this channel.")
            try:
                await ch.send(embed=embed, view=HelpeeLeftView())
            except Exception:
                pass

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        """Handle spam bot channel - auto ban/unban users without sending DMs"""
        # Only process messages in the spam bot channel
        if not message.guild or message.channel.id != SPAM_BOT_CHANNEL_ID:
            return

        # Ignore bot messages
        if message.author.bot:
            return

        # Delete the message
        try:
            await message.delete()
        except Exception:
            pass

        channel_id = message.channel.id
        guild = message.guild
        user = message.author

        # Schedule a retry purge 30s later in case the delete failed (e.g. rate limit)
        async def retry_honeypot_purge():
            await asyncio.sleep(30)
            ch = guild.get_channel(channel_id)
            if ch is None or not isinstance(ch, discord.TextChannel):
                return
            try:

                def keep_info_embed(m: discord.Message) -> bool:
                    if m.author != self.bot.user or not m.embeds:
                        return False
                    return m.embeds[0].title == "🍯 Honeypot"

                await ch.purge(limit=50, check=lambda m: not keep_info_embed(m))
            except Exception:
                pass
            await self._ensure_spam_bot_info_message(guild)

        asyncio.create_task(retry_honeypot_purge())

        # Ban the user (clearing messages from the last hour)
        reason = "Spam bot auto-ban/unban"
        self._honeypot_ban_ids.add(user.id)

        async def forget_honeypot_ban():
            # Keep the ID long enough for the gateway ban event to arrive
            await asyncio.sleep(30)
            self._honeypot_ban_ids.discard(user.id)

        asyncio.create_task(forget_honeypot_ban())

        try:
            await guild.ban(user, delete_message_seconds=3600, reason=reason)
        except discord.Forbidden:
            # Bot doesn't have ban permissions
            print(f"Failed to ban {user} - missing ban permissions")
            return
        except discord.HTTPException as e:
            # Log HTTP errors for debugging
            print(f"Failed to ban {user} - HTTP error: {e}")
            return
        except Exception as e:
            # Log other errors
            print(f"Failed to ban {user} - error: {e}")
            return

        # Log the honeypot ban as a moderated ban
        await self._log_mod_action(
            guild=guild,
            user=user,
            action="ban",
            moderator=guild.me,
            reason=reason,
            source="Honeypot",
        )

        # Small delay to ensure ban is processed
        await asyncio.sleep(0.5)

        # Unban the user immediately
        try:
            await guild.unban(user, reason="Spam bot auto-unban")
        except discord.NotFound:
            # User wasn't banned (shouldn't happen, but handle gracefully)
            pass
        except discord.HTTPException as e:
            # Log HTTP errors for debugging
            print(f"Failed to unban {user} - HTTP error: {e}")
        except Exception as e:
            # Log other errors
            print(f"Failed to unban {user} - error: {e}")


def setup(bot: commands.Bot):
    bot.add_cog(ModerationCog(bot))
