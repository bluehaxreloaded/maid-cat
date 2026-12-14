"""#bluehax-status: a channel Maidy keeps up to date with how SOAPs and NNID transfers are going.

Maidy owns four messages there, oldest first: the 30 day chart and the wait times chart (plain images, so they
show full width), the Soaper leaderboard, and the live status at the bottom where it's seen first. They're edited
in place. If they aren't all there in the right order (one was deleted, or a restart cut a repost short), all of
Maidy's messages are removed and posted again, and anything else posted in the channel is removed.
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
LEADERBOARD_PERIOD = "month"
# The charts, top to bottom: (heading, stats chart, stats period)
CHARTS = [
    ("## 📈 SOAPs and NNIDs, Last 30 Days", "activity", "month"),
    ("## ⏱️ SOAP Wait Times", "waits", "month"),
]
LEADERBOARD_TITLE = "🏆 Top Soapers"
STATUS_TITLE = "🫧 Bluehax Status"
# How each of Maidy's messages is recognized, top to bottom
SLOTS = [heading for heading, _, _ in CHARTS] + [LEADERBOARD_TITLE, STATUS_TITLE]
GOOD, WARN, BAD = discord.Color.green(), discord.Color.orange(), discord.Color.red()
INFO = discord.Color.blurple()


def slot_of(message: discord.Message) -> str | None:
    """Which board message this is: its first embed's title, or the heading line for a chart."""
    if message.embeds and message.embeds[0].title:
        return message.embeds[0].title
    return (message.content or "").split("\n", 1)[0] or None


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


def status_embeds(*, soap_cat_age: float | None, db_ok: bool, queue: dict[str, int], today: dict[str, int],
                  donors: dict[str, int] | None, median_wait: float | None) -> list[discord.Embed]:
    """The live status message, one embed per topic. soap_cat_age is seconds since soap-cat's last heartbeat
    (None if it has none)."""
    soap_cat_up = soap_cat_age is not None and soap_cat_age <= SOAP_CAT_STALE_SECONDS
    services = [
        "🟢 **Maidy** is online",
        "🟢 **Soapy** is online" if soap_cat_up else "🔴 **Soapy** is down, so SOAPs can't run",
        "🟢 **Database** is online" if db_ok else "🔴 **Database** is down",
    ]
    if not db_ok:
        services[1] = "⚪ **Soapy** can't be checked while the database is down"
    no_donors = donors is not None and donors["ready"] == 0
    color = BAD if not (db_ok and soap_cat_up) else WARN if no_donors else GOOD
    if color == GOOD:
        headline = "✨ Everything is running. SOAPs and NNID transfers are open."
    elif color == WARN:
        headline = "⏳ Everything is running, but every donor is cooling down, so some SOAPs may have to wait."
    else:
        headline = "⚠️ Something is down, so SOAPs may be delayed."
    embeds = [discord.Embed(title=STATUS_TITLE, description=f"{headline}\n\n" + "\n".join(services), color=color)]

    channels = discord.Embed(title="📬 Open Channels", color=INFO)
    channels.add_field(name="🧼 SOAP", value=f"**{queue['soap']}**")
    channels.add_field(name="🛠️ Manual SOAP", value=f"**{queue['manual']}**")
    channels.add_field(name="🔄 NNID", value=f"**{queue['nnid']}**")
    embeds.append(channels)

    done = discord.Embed(title="✅ Done Today", color=INFO)
    done.add_field(name="🧼 SOAPs", value=f"**{today['soap']}**")
    done.add_field(name="🔄 NNIDs", value=f"**{today['nnid']}**")
    done.set_footer(text="Since midnight Pacific time")
    embeds.append(done)

    if donors is not None:
        pool = discord.Embed(title="🎁 Donor Consoles", color=WARN if no_donors else INFO)
        pool.add_field(name="✅ Ready", value=f"**{donors['ready']}**")
        pool.add_field(name="⏳ Cooling Down", value=f"**{donors['cooling']}**")
        if donors["busy"]:
            pool.add_field(name="🫧 In Use", value=f"**{donors['busy']}**")
        if donors["off"]:
            pool.add_field(name="⛔ Turned Off", value=f"**{donors['off']}**")
        pool.set_footer(text="Donors rest 7 days after each system transfer")
        embeds.append(pool)

    if median_wait is not None:
        wait = discord.Embed(
            title="⏱️ Typical Wait",
            description=f"**{stats.duration_text(median_wait)}** from opening a channel to a finished SOAP",
            color=INFO,
        )
        wait.set_footer(text="Median over the last 7 days")
        embeds.append(wait)

    last = embeds[-1]
    note = "Updates every minute"
    last.set_footer(text=f"{last.footer.text} · {note}" if last.footer and last.footer.text else note)
    last.timestamp = datetime.now(timezone.utc)
    return embeds


def leaderboard_for_board(embed: discord.Embed) -> discord.Embed:
    """Retitle .leaderboard's embed for the board, keeping its period as a subtitle."""
    period = embed.title.split("·", 1)[-1].strip()
    embed.title = LEADERBOARD_TITLE
    embed.description = f"-# {period}\n{embed.description}"
    note = "Updates every 30 minutes"
    embed.set_footer(text=f"{embed.footer.text} · {note}" if embed.footer and embed.footer.text else note)
    return embed


class StatusBoardCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.messages: list[discord.Message] = []  # in SLOTS order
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
        """Pick up the board posted before a restart. If any of it is missing or out of order, post it all again."""
        mine = [m async for m in channel.history(limit=100) if m.author.id == self.bot.user.id]
        mine.reverse()  # oldest first
        if [slot_of(m) for m in mine] == SLOTS:
            self.messages = mine
            return
        for message in mine:
            await delete_quietly(message)
        posted = []
        for heading, _, _ in CHARTS:
            posted.append(await channel.send(f"{heading}\nLoading..."))
        posted.append(await channel.send(embed=discord.Embed(title=LEADERBOARD_TITLE, description="Loading...")))
        posted.append(await channel.send(embed=discord.Embed(title=STATUS_TITLE, description="Loading...")))
        self.messages = posted
        self.charts_at = 0.0

    @tasks.loop(seconds=STATUS_SECONDS)
    async def refresh(self):
        async with self._lock:
            channel = await self._channel()
            if channel is None:
                return
            try:
                if len(self.messages) != len(SLOTS):
                    await self._find_messages(channel)
                if time.time() - self.charts_at >= CHART_SECONDS:
                    await self._update_charts(channel.guild)
                    await self._update_leaderboard(channel.guild)
                    self.charts_at = time.time()
                await self.messages[-1].edit(content=None, embeds=await self._status(channel.guild))
                await keep_only(channel, {m.id for m in self.messages})
                self.forbidden = False
            except discord.Forbidden as e:
                # Keep trying every minute, but only say so once until it works
                if not self.forbidden:
                    print(f"Maidy can't post in #bluehax-status: {e}. Give it Send Messages, Embed Links, "
                          "Attach Files, Read Message History and Manage Messages there.")
                self.forbidden = True
                self.messages = []
            except discord.NotFound:
                self.messages = []  # someone deleted one, so check the board and repost next time
            except Exception:
                # e.g. a network error partway through: check the board again next time instead of trusting it
                print("Could not update #bluehax-status:")
                traceback.print_exc()
                self.messages = []

    @refresh.before_loop
    async def _wait_until_ready(self):
        await self.bot.wait_until_ready()

    async def _update_charts(self, guild: discord.Guild):
        for message, (heading, chart, period) in zip(self.messages, CHARTS):
            try:
                result = await stats.build_chart(chart, period, self.bot, guild)
            except ValueError as e:  # nothing to chart
                await message.edit(content=f"{heading}\n{e}", attachments=[])
                continue
            lines = [heading, result.summary]
            lines += [f"**{name}:** {value}" for name, value in result.fields]
            lines.append(f"-# Updates every 30 minutes · last updated <t:{int(time.time())}:R>")
            await message.edit(
                content="\n".join(lines)[:2000],
                file=discord.File(io.BytesIO(result.png), filename=f"{chart}.png"),
                attachments=[],
            )

    async def _update_leaderboard(self, guild: discord.Guild):
        from tracking import leaderboard_embed

        try:
            embed = await leaderboard_embed(self.bot, guild, LEADERBOARD_PERIOD)
        except Exception:
            traceback.print_exc()
            return
        await self.messages[len(CHARTS)].edit(embed=leaderboard_for_board(embed))

    async def _status(self, guild: discord.Guild) -> list[discord.Embed]:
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
        return status_embeds(soap_cat_age=soap_cat_age, db_ok=db_ok, queue=queue, today=today, donors=donors,
                             median_wait=median_wait)


def setup(bot):
    bot.add_cog(StatusBoardCog(bot))
