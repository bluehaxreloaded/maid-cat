"""#bluehax-status: a channel Maidy keeps up to date with how SOAPs and NNID transfers are going.

Maidy owns three messages there, oldest first: a chart of the last 30 days, a chart of wait times, and the live
status at the bottom where it's seen first. They're edited in place, never reposted, so the channel stays clean.
Set STATUS_BOARD_CHANNEL_ID in constants.py to turn it on.
"""

import asyncio
import io
import statistics
import time
import traceback
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands, tasks

import constants
import db
import stats
from channel_cleanup import delete_quietly, keep_only

CHANNEL_ID = getattr(constants, "STATUS_BOARD_CHANNEL_ID", None)
STATUS_SECONDS = 60
CHART_SECONDS = 30 * 60
SOAP_CAT_STALE_SECONDS = 180  # same as status.py
DONOR_COOLDOWN_SECONDS = 7 * 24 * 60 * 60
# The charts, top to bottom: (title, stats chart, stats period)
CHARTS = [
    ("📈 Last 30 days", "activity", "month"),
    ("⏱️ Wait times", "waits", "month"),
]
STATUS_TITLE = "🫧 Bluehax status"
GOOD, WARN, BAD = discord.Color.green(), discord.Color.orange(), discord.Color.red()


def plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def donor_counts(rows: list[dict], now: float) -> dict[str, int]:
    """How many donors can take a SOAP now, are cooling down after one, are mid-SOAP, or are turned off.
    rows are donors' status and last_transferred, see soap-cat's schema.sql for the statuses."""
    counts = {"ready": 0, "cooling": 0, "busy": 0, "off": 0}
    for r in rows:
        if r["status"] == 0:
            counts["ready" if (r["last_transferred"] or 0) < now - DONOR_COOLDOWN_SECONDS else "cooling"] += 1
        elif r["status"] == 5:
            counts["busy"] += 1
        else:
            counts["off"] += 1
    return counts


def status_embed(*, soap_cat_age: float | None, db_ok: bool, queue: dict[str, int], today: dict[str, int],
                 donors: dict[str, int] | None, median_wait: float | None) -> discord.Embed:
    """The live status message. soap_cat_age is seconds since soap-cat's last heartbeat (None if it has none)."""
    soap_cat_up = soap_cat_age is not None and soap_cat_age <= SOAP_CAT_STALE_SECONDS
    services = [
        "✅ **Maidy** is up",
        "✅ **Soapy** is up" if soap_cat_up else "❌ **Soapy** is down, SOAPs can't run",
        "✅ **Database** is up" if db_ok else "❌ **Database** is down",
    ]
    if not db_ok:
        services[1] = "❔ **Soapy** can't be checked without the database"
    no_donors = donors is not None and donors["ready"] == 0
    color = BAD if not (db_ok and soap_cat_up) else WARN if no_donors else GOOD

    embed = discord.Embed(title=STATUS_TITLE, color=color, timestamp=datetime.now(timezone.utc))
    embed.add_field(name="Services", value="\n".join(services), inline=False)
    embed.add_field(
        name="Open channels",
        value=f"**{queue['soap']}** SOAP\n**{queue['manual']}** manual SOAP\n**{queue['nnid']}** NNID",
    )
    embed.add_field(name="Done today", value=f"**{today['soap']}** SOAPs\n**{today['nnid']}** NNIDs\n-# since midnight Pacific")
    if donors is not None:
        lines = [f"**{donors['ready']}** ready", f"**{donors['cooling']}** cooling down"]
        if donors["busy"]:
            lines.append(f"**{donors['busy']}** in use")
        if donors["off"]:
            lines.append(f"**{donors['off']}** turned off")
        embed.add_field(name="Donors", value="\n".join(lines))
    if median_wait is not None:
        embed.add_field(name="Typical wait", value=f"**{stats.duration_text(median_wait)}**\n-# open to done, last 7 days")
    embed.set_footer(text="Updates every minute")
    return embed


class StatusBoardCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.messages: list[discord.Message] = []  # the chart messages, then the status message
        self.charts_at = 0.0
        self.forbidden = False
        self._lock = asyncio.Lock()

    def cog_unload(self):
        self.refresh.cancel()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        """Only Maidy's board belongs in the channel, so anything else posted there is removed."""
        if CHANNEL_ID and message.channel.id == CHANNEL_ID and message.author.id != self.bot.user.id:
            await delete_quietly(message)

    @commands.Cog.listener()
    async def on_ready(self):
        if CHANNEL_ID and not self.refresh.is_running():
            self.refresh.start()

    async def _channel(self) -> discord.TextChannel | None:
        channel = self.bot.get_channel(CHANNEL_ID)
        return channel if isinstance(channel, discord.TextChannel) else None

    async def _find_messages(self, channel: discord.TextChannel):
        """Pick up the messages posted before a restart. If they aren't all there, start over with new ones."""
        mine = [m async for m in channel.history(limit=50, oldest_first=True) if m.author.id == self.bot.user.id]
        if len(mine) == len(CHARTS) + 1:
            self.messages = mine
            return
        for message in mine:
            try:
                await message.delete()
            except discord.HTTPException:
                pass
        self.messages = []
        for title, _, _ in CHARTS:
            self.messages.append(await channel.send(embed=discord.Embed(title=title, description="Loading...")))
        self.messages.append(await channel.send(embed=discord.Embed(title=STATUS_TITLE, description="Loading...")))
        self.charts_at = 0.0

    @tasks.loop(seconds=STATUS_SECONDS)
    async def refresh(self):
        async with self._lock:
            channel = await self._channel()
            if channel is None:
                return
            try:
                if not self.messages:
                    await self._find_messages(channel)
                if time.time() - self.charts_at >= CHART_SECONDS:
                    self.charts_at = time.time()
                    await self._update_charts(channel.guild)
                await self.messages[-1].edit(embed=await self._status(channel.guild))
                await keep_only(channel, {m.id for m in self.messages})
                self.forbidden = False
            except discord.NotFound:
                self.messages = []  # someone deleted one, so post them again next time
            except discord.Forbidden as e:
                # Keep trying every minute, but only say so once until it works
                if not self.forbidden:
                    print(f"Maidy can't post in #bluehax-status: {e}. Give it Send Messages, Embed Links, "
                          "Attach Files and Read Message History there.")
                self.forbidden = True
                self.messages = []
                return
            except Exception:
                print("Could not update #bluehax-status:")
                traceback.print_exc()

    @refresh.before_loop
    async def _wait_until_ready(self):
        await self.bot.wait_until_ready()

    async def _update_charts(self, guild: discord.Guild):
        for message, (title, chart, period) in zip(self.messages, CHARTS):
            embed = discord.Embed(title=title, color=discord.Color.blurple())
            try:
                result = await stats.build_chart(chart, period, self.bot, guild)
            except ValueError as e:  # nothing to chart
                embed.description = str(e)
                await message.edit(embed=embed, attachments=[])
                continue
            embed.description = result.summary
            for name, value in result.fields:
                embed.add_field(name=name, value=value)
            embed.set_footer(text="Updates every 30 minutes")
            embed.timestamp = datetime.now(timezone.utc)
            filename = f"{chart}.png"
            embed.set_image(url=f"attachment://{filename}")
            await message.edit(embed=embed, file=discord.File(io.BytesIO(result.png), filename=filename), attachments=[])

    async def _status(self, guild: discord.Guild) -> discord.Embed:
        def count(category_id):
            category = guild.get_channel(category_id) if category_id else None
            return len(category.text_channels) if isinstance(category, discord.CategoryChannel) else 0

        queue = {
            "soap": count(getattr(constants, "SOAP_CHANNEL_CATEGORY_ID", None)),
            "manual": count(getattr(constants, "MANUAL_SOAP_CATEGORY_ID", None)),
            "nnid": count(getattr(constants, "NNID_CHANNEL_CATEGORY_ID", None)),
        }
        today = {"soap": 0, "nnid": 0}
        soap_cat_age, donors, median_wait, db_ok = None, None, None, False
        if db.enabled():
            try:
                beat = await db.fetchone(
                    "SELECT TIMESTAMPDIFF(SECOND, beat_at, UTC_TIMESTAMP()) AS age FROM bot_heartbeats WHERE bot = 'soap-cat'"
                )
                db_ok = True
                soap_cat_age = beat["age"] if beat else None

                local_now = stats.to_local(datetime.now(timezone.utc).replace(tzinfo=None))
                midnight = stats.to_utc(datetime(local_now.year, local_now.month, local_now.day))
                for r in await db.fetchall(
                    "SELECT kind, COUNT(*) AS n FROM transfers WHERE completed_at >= %s GROUP BY kind", (midnight,)
                ):
                    today[r["kind"].lower()] = r["n"]

                try:
                    donors = donor_counts(await db.fetchall("SELECT status, last_transferred FROM donors"), time.time())
                except Exception:
                    donors = None  # soap-cat's table, which a test database may not have

                week_ago = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=7)
                rows = await db.fetchall(
                    """SELECT created_at, essential_uploaded_at, completed_at FROM channels
                       WHERE kind = 'SOAP' AND completed_at >= %s""",
                    (week_ago,),
                )
                totals = [p["total"] for p in map(stats._wait_parts, rows) if "total" in p]
                median_wait = statistics.median(totals) if totals else None
            except Exception:
                traceback.print_exc()
        return status_embed(soap_cat_age=soap_cat_age, db_ok=db_ok, queue=queue, today=today, donors=donors,
                            median_wait=median_wait)


def setup(bot):
    bot.add_cog(StatusBoardCog(bot))
