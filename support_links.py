"""#3ds-support-info: one embed of places to get 3DS help that Bluehax doesn't give, kept up to date by Maidy.

The links are in the support_links table. Staff add and remove them with .addlink and .removelink, and the
embed is edited in place after each change. Set SUPPORT_INFO_CHANNEL_ID in constants.py to turn it on.
"""

import asyncio
import re

import discord
from discord.ext import commands
from discord.ext.bridge import BridgeOption

import constants
import db
from channel_cleanup import delete_quietly, keep_only
from perms import command_with_perms

CHANNEL_ID = getattr(constants, "SUPPORT_INFO_CHANNEL_ID", None)
TITLE = "🧭 General 3DS Help & Resources"
DESCRIPTION = (
    "Bluehax currently assists with SOAP and NNID transfers for Nintendo 3DS consoles. For homebrew, custom firmware, "
    "games, or general troubleshooting, the guides and communities below can help. If you need a SOAP or NNID "
    "transfer, you can request one right here on Bluehax."
)
FOOTER = "Bluehax • We do what the others won't"
DEFAULT_SECTION = "🔗 More links"
FIELD_LIMIT = 1024
URL = re.compile(r"^https?://\S+$")


def link_line(link: dict) -> str:
    return f"• [{link['label']}]({link['url']})"


def links_embed(links: list[dict], thumbnail: str | None = None, server: tuple[str, str | None] | None = None) -> discord.Embed:
    """The embed for the channel. links are rows in the order they were added; each section keeps the spot of
    its first link, so new sections go at the bottom."""
    embed = discord.Embed(title=TITLE, description=DESCRIPTION, color=discord.Color.blurple())
    sections: dict[str, list[str]] = {}
    for link in links:
        sections.setdefault(link["section"], []).append(link_line(link))
    for section, lines in sections.items():
        value, name = "", section
        for line in lines:
            if len(value) + len(line) + 1 > FIELD_LIMIT:
                embed.add_field(name=name, value=value, inline=False)
                value, name = "", "​"  # the rest of a long section, with no heading
            value = f"{value}\n{line}" if value else line
        embed.add_field(name=name, value=value, inline=False)
    if not links:
        embed.add_field(name="Coming soon", value="Check back soon for helpful links.", inline=False)
    if thumbnail:
        embed.set_thumbnail(url=thumbnail)
    if server:
        name, icon = server
        embed.set_author(name=name, icon_url=icon)
    embed.set_footer(text=FOOTER, icon_url=thumbnail)
    return embed


def parse_label(label: str, section: str | None) -> tuple[str, str | None]:
    """The prefix command can't take two text options, so ".addlink <url> Label | Section" splits on the bar."""
    if section is None and "|" in label:
        label, section = (part.strip() for part in label.split("|", 1))
    return label.strip(), (section or None)


async def all_links() -> list[dict]:
    return await db.fetchall("SELECT id, section, label, url FROM support_links ORDER BY id")


def find_link(links: list[dict], text: str) -> list[dict]:
    """Links matching what Staff typed: the URL, or the label ignoring case."""
    text = text.strip().strip("<>")
    exact = [l for l in links if l["url"] == text or l["label"].lower() == text.lower()]
    return exact or [l for l in links if text.lower() in l["label"].lower()]


class SupportLinksCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._lock = asyncio.Lock()

    @commands.Cog.listener()
    async def on_ready(self):
        await self.refresh()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        """Only the links embed belongs in the channel, so anything else posted there is removed."""
        if not CHANNEL_ID or message.channel.id != CHANNEL_ID:
            return
        ours = message.author.id == self.bot.user.id and message.embeds and message.embeds[0].title == TITLE
        if not ours:  # also Maidy's own replies, e.g. to an .addlink run in the channel
            await asyncio.sleep(10)  # so a Staff command there still gets its reply, and the reply can be read
            await delete_quietly(message)

    async def refresh(self) -> str | None:
        """Post or edit the embed. Returns why it couldn't, or None."""
        if not CHANNEL_ID or not db.enabled():
            return "the support links channel isn't set up"
        async with self._lock:
            channel = self.bot.get_channel(CHANNEL_ID)
            if not isinstance(channel, discord.TextChannel):
                return "couldn't find the support links channel"
            try:
                guild = channel.guild
                embed = links_embed(
                    await all_links(),
                    thumbnail=self.bot.user.display_avatar.url,
                    server=(guild.name, guild.icon.url if guild.icon else None),
                )
            except Exception as e:
                return f"couldn't read the links ({e})"
            try:
                mine = None
                async for message in channel.history(limit=50):
                    if message.author.id == self.bot.user.id and message.embeds and message.embeds[0].title == TITLE:
                        mine = message
                        break
                if mine is None:
                    mine = await channel.send(embed=embed)
                else:
                    await mine.edit(embed=embed)
                await keep_only(channel, {mine.id})  # the old hand-written links and anything else
            except discord.Forbidden:
                print(f"Maidy can't post in #{channel.name}. Give it Send Messages, Embed Links and Read Message History there.")
                return f"Maidy doesn't have permission to post in {channel.mention}"
            except discord.HTTPException as e:
                return f"Discord refused the update ({e})"
        return None

    async def _done(self, ctx, text: str):
        problem = await self.refresh()
        if problem:
            text += f"\n-# The channel wasn't updated: {problem}."
        elif CHANNEL_ID:
            text += f"\n-# Updated <#{CHANNEL_ID}>."
        await ctx.respond(text, allowed_mentions=discord.AllowedMentions.none())

    @command_with_perms(
        min_role="Staff",
        name="addlink",
        aliases=["addsupportlink"],
        help="Add a link to the support links channel. Prefix: .addlink <url> Label | Section",
    )
    async def addlink(
        self,
        ctx,
        url: BridgeOption(str, "The link, starting with https://"),
        *,
        label: BridgeOption(str, "What to call it"),
        section: BridgeOption(str, "Heading to put it under, e.g. 📖 Guides", required=False) = None,
    ):
        url = url.strip("<>")
        label, section = parse_label(label, section)
        if not URL.match(url):
            await ctx.respond("That doesn't look like a link. It should start with https://", ephemeral=True)
            return
        if not label:
            await ctx.respond("Give the link a name, e.g. `.addlink https://example.com Example | 📖 Guides`", ephemeral=True)
            return
        try:
            links = await all_links()
        except Exception:
            await ctx.respond("Couldn't reach the database. Please try again.", ephemeral=True)
            return
        if any(l["url"] == url for l in links):
            await ctx.respond("That link is already there.", ephemeral=True)
            return
        if section is None:
            section = DEFAULT_SECTION
        else:
            # Match an existing heading even if the emoji or case is left off
            for existing in dict.fromkeys(l["section"] for l in links):
                if existing.lower() == section.lower() or existing.lower().split(" ", 1)[-1] == section.lower():
                    section = existing
                    break
        await db.execute(
            "INSERT INTO support_links (section, label, url, added_by, added_at) VALUES (%s, %s, %s, %s, UTC_TIMESTAMP())",
            (section[:100], label[:100], url[:500], ctx.author.id),
        )
        await self._done(ctx, f"Added **{label}** under **{section}**.")

    @command_with_perms(
        min_role="Staff",
        name="removelink",
        aliases=["removesupportlink", "deletelink"],
        help="Remove a link from the support links channel, by its name or URL",
    )
    async def removelink(self, ctx, *, link: BridgeOption(str, "The link's name or URL")):
        try:
            links = await all_links()
        except Exception:
            await ctx.respond("Couldn't reach the database. Please try again.", ephemeral=True)
            return
        matches = find_link(links, link)
        if not matches:
            await ctx.respond("No link matches that. Use its name or URL as shown in the channel.", ephemeral=True)
            return
        if len(matches) > 1:
            names = "\n".join(f"- {l['label']}" for l in matches[:10])
            await ctx.respond(f"That matches more than one link. Use the full name or the URL:\n{names}", ephemeral=True)
            return
        match = matches[0]
        await db.execute("DELETE FROM support_links WHERE id = %s", (match["id"],))
        await self._done(ctx, f"Removed **{match['label']}**.")


def setup(bot):
    bot.add_cog(SupportLinksCog(bot))
