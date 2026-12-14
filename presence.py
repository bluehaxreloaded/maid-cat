"""Maidy's Discord status: a few lines about what she's been up to, rotated every ROTATE_SECONDS.

The SOAP and NNID totals come from tracker_counts.json, the same numbers as the counter channels.
The rest come from the database and are left out when it isn't set up or doesn't answer.
"""

import asyncio
import itertools
import time

import discord
from discord.ext import commands, tasks

import db
from constants import SOAP_CHANNEL_CATEGORY_ID, MANUAL_SOAP_CATEGORY_ID

ROTATE_SECONDS = 30  # Discord allows a few presence changes a minute, so this stays well under
REFRESH_SECONDS = 300  # how often the database numbers are read again


BOLD_DIGITS = str.maketrans("0123456789", "𝟎𝟏𝟐𝟑𝟒𝟓𝟔𝟕𝟖𝟗")


def bold(n: int) -> str:
    """A number in bold digits. Statuses don't support markdown, but these Unicode digits show up bold."""
    return str(n).translate(BOLD_DIGITS)


def status_lines(counts: dict) -> list[str]:
    """Every status line the numbers allow. A number that's missing or zero leaves its line out."""
    lines = []
    soaps, nnids = counts.get("soaps"), counts.get("nnids")
    if soaps:
        lines += [f"🫧 SOAPing {bold(soaps)} consoles...", f"🧼 Scrubbing {bold(soaps)} consoles..."]
    if nnids:
        lines.append(f"🔄 Transferring {bold(nnids)} NNIDs...")
    if counts.get("helpees"):
        lines.append(f"🧹 Assisting {bold(counts['helpees'])} helpees...")
    if counts.get("washing"):
        n = counts["washing"]
        lines.append(f"🛁 Washing {bold(n)} console{'s' if n != 1 else ''} now...")
    if counts.get("week"):
        n = counts["week"]
        lines.append(f"✨ {bold(n)} sparkling clean console{'s' if n != 1 else ''} this week")
    if counts.get("soapers"):
        lines.append(f"🐾 Keeping {bold(counts['soapers'])} Soapers company...")
    return lines or ["🧼 Ready to SOAP"]


class PresenceCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.counts: dict = {}
        self.refreshed = 0.0
        self.cycle = itertools.count()

    def cog_unload(self):
        self.rotate.cancel()

    @commands.Cog.listener()
    async def on_ready(self):
        if not self.rotate.is_running():
            self.rotate.start()

    async def refresh(self):
        tracker = self.bot.get_cog("TrackerCog")
        counts = {}
        if tracker:
            counts["soaps"], counts["nnids"] = tracker._read_counts()
        # SOAP channels open right now, waiting or being done by hand
        counts["washing"] = sum(
            1
            for guild in self.bot.guilds
            for channel in guild.text_channels
            if channel.category_id in (SOAP_CHANNEL_CATEGORY_ID, MANUAL_SOAP_CATEGORY_ID)
        )
        if db.enabled():
            try:
                row = await asyncio.wait_for(
                    db.fetchone(
                        """SELECT
                             (SELECT COUNT(*) FROM users WHERE soap_count > 0 OR nnid_count > 0) AS helpees,
                             (SELECT COUNT(*) FROM transfers
                              WHERE kind = 'SOAP' AND completed_at > UTC_TIMESTAMP() - INTERVAL 7 DAY) AS week,
                             (SELECT COUNT(*) FROM soapers
                              WHERE (soap_count > 0 OR nnid_count > 0) AND user_id <> %s) AS soapers""",
                        (self.bot.user.id if self.bot.user else 0,),
                    ),
                    10,
                )
                if row:
                    counts.update({k: int(v or 0) for k, v in row.items()})
            except Exception as e:
                print(f"Could not read status numbers: {e!r}")
        self.counts = counts
        self.refreshed = time.monotonic()

    @tasks.loop(seconds=ROTATE_SECONDS)
    async def rotate(self):
        if not self.counts or time.monotonic() - self.refreshed > REFRESH_SECONDS:
            await self.refresh()
        lines = status_lines(self.counts)
        text = lines[next(self.cycle) % len(lines)]
        try:
            await self.bot.change_presence(activity=discord.CustomActivity(name=text))
        except Exception as e:
            print(f"Could not set status: {e!r}")

    @rotate.before_loop
    async def before_rotate(self):
        await self.bot.wait_until_ready()


def setup(bot):
    bot.add_cog(PresenceCog(bot))
