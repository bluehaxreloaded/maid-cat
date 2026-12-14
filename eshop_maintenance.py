"""SOAPs approved during 3DS eShop maintenance wait and start on their own once it's over.

Nintendo lists maintenance at https://www.nintendo.co.jp/netinfo/en_US/status.json, with times in Pacific time.
Requests keep coming in and Soapers can still approve them. Instead of going to soap-cat, an approved SOAP is
saved in held_soaps, and sent a few minutes after the maintenance ends.
"""

import asyncio
import re
import traceback
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord.ext import commands, tasks

import db
from constants import SOAP_LOG_ID, SOAP_CHANNEL_CATEGORY_ID

FEED_URL = "https://www.nintendo.co.jp/netinfo/en_US/status.json"
FEED_TIMEZONE = ZoneInfo("America/Los_Angeles")  # the en_US feed shows Pacific time
CHECK_MINUTES = 5
AFTER_END = timedelta(minutes=10)  # wait this long after it ends, in case it runs a little over
RELEASE_GAP_SECONDS = 5  # between held SOAPs sent to soap-cat
DONE_STATUS = "3"  # event_status when Nintendo marks it finished, which can be before the listed end
# Titles that mean the 3DS eShop is down. "Online Play" and other services don't affect SOAPs.
ESHOP_TITLE = re.compile(r"e-?shop|all (online|network) services", re.I)


def parse_time(text: str | None) -> datetime | None:
    """"Tuesday, December 15, 2026  1 :00 PM" (Pacific) to UTC, or None if it's blank or can't be read."""
    if not text:
        return None
    text = re.sub(r"\s*:\s*", ":", " ".join(text.split()))
    try:
        local = datetime.strptime(text, "%A, %B %d, %Y %I:%M %p")
    except ValueError:
        return None
    return local.replace(tzinfo=FEED_TIMEZONE).astimezone(timezone.utc)


def is_eshop_3ds(entry: dict) -> bool:
    platforms = " ".join(entry.get("platform") or [])
    return "3ds" in platforms.lower() and bool(ESHOP_TITLE.search(entry.get("software_title") or ""))


def current_maintenance(feed: dict, now: datetime) -> dict | None:
    """The 3DS eShop maintenance or outage going on now (until AFTER_END past its end), or None.
    Returns {"title", "begin", "end"}, with end None when Nintendo hasn't said."""
    found = None
    for entry in (feed.get("temporary_maintenances") or []) + (feed.get("operational_statuses") or []):
        if not is_eshop_3ds(entry) or entry.get("event_status") == DONE_STATUS:
            continue
        begin, end = parse_time(entry.get("begin")), parse_time(entry.get("end"))
        if begin is None or now < begin or (end is not None and now > end + AFTER_END):
            continue
        if found is None or (end or datetime.max.replace(tzinfo=timezone.utc)) > (found["end"] or datetime.max.replace(tzinfo=timezone.utc)):
            found = {"title": entry.get("software_title") or "Nintendo eShop", "begin": begin, "end": end}
    return found


_current: dict | None = None  # from the last check


def current() -> dict | None:
    """The maintenance going on now, from the last check, or None."""
    return _current


def ends_text(maintenance: dict) -> str:
    end = maintenance.get("end")
    return f"Nintendo expects it to end <t:{int(end.timestamp())}:R>." if end else "Nintendo hasn't said when it ends."


async def hold(channel: discord.TextChannel, soaper: discord.abc.User) -> bool:
    """Save an approved SOAP to send once maintenance ends. False if the database couldn't save it."""
    try:
        await db.execute(
            """INSERT INTO held_soaps (channel_id, soaper_id, held_at) VALUES (%s, %s, UTC_TIMESTAMP())
               ON DUPLICATE KEY UPDATE soaper_id = VALUES(soaper_id)""",
            (channel.id, soaper.id),
        )
    except Exception:
        traceback.print_exc()
        return False
    return True


class EshopMaintenanceCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.maintenance: dict | None = None  # same as _current, kept on the cog for tests

    def cog_unload(self):
        self.check.cancel()

    @commands.Cog.listener()
    async def on_ready(self):
        if not self.check.is_running():
            self.check.start()

    async def fetch_feed(self) -> dict | None:
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
                async with session.get(FEED_URL, headers={"User-Agent": "Mozilla/5.0"}) as response:
                    response.raise_for_status()
                    return await response.json(content_type=None)
        except Exception as e:
            print(f"Could not read Nintendo's maintenance status: {e!r}")
            return None

    @tasks.loop(minutes=CHECK_MINUTES)
    async def check(self):
        feed = await self.fetch_feed()
        if feed is None:
            return  # keep the last answer, so a feed hiccup neither starts nor ends a maintenance
        global _current
        before, self.maintenance = self.maintenance, current_maintenance(feed, datetime.now(timezone.utc))
        _current = self.maintenance
        if self.maintenance and not before:
            await self._log(
                "🛠️ eShop Maintenance",
                f"Nintendo lists **{self.maintenance['title']}** maintenance. Approved SOAPs will wait and start "
                f"on their own once it's over. {ends_text(self.maintenance)}",
                discord.Color.orange(),
            )
        if self.maintenance is None:
            await self.release()

    @check.before_loop
    async def _wait_until_ready(self):
        await self.bot.wait_until_ready()

    async def release(self):
        """Send every held SOAP to soap-cat, oldest first."""
        if not db.enabled():
            return
        try:
            held = await db.fetchall(
                """SELECT h.channel_id, h.soaper_id, COALESCE(c.completed_at > h.held_at, 0) AS done
                   FROM held_soaps h LEFT JOIN channels c ON c.channel_id = h.channel_id ORDER BY h.held_at"""
            )
        except Exception:
            return  # try again next check
        if not held:
            return
        from soap_automation import mark_soap_approved, send_soap_request

        started, problems = 0, []
        for row in held:
            channel = self.bot.get_channel(row["channel_id"])
            await db.execute("DELETE FROM held_soaps WHERE channel_id = %s", (row["channel_id"],))
            if not isinstance(channel, discord.TextChannel) or row["done"]:
                continue  # closed, or a Soaper did the SOAP by hand while it waited
            if channel.category_id != SOAP_CHANNEL_CATEGORY_ID:
                problems.append(f"{channel.mention}: it was moved out of the SOAP channels, so it wasn't started")
                continue
            soaper = channel.guild.get_member(row["soaper_id"]) or channel.guild.me
            error = await send_soap_request(channel, soaper)
            if error:
                problems.append(f"{channel.mention}: {error}")
                continue
            started += 1
            await mark_soap_approved(channel, "The eShop is back, so your SOAP is starting...")
            await asyncio.sleep(RELEASE_GAP_SECONDS)
        text = f"Maintenance is over, so {started} held SOAP{'' if started == 1 else 's'} started."
        if problems:
            text += "\n\nThese couldn't start and need a Soaper:\n" + "\n".join(f"- {p}" for p in problems)
        await self._log("✅ eShop Maintenance Over", text, discord.Color.green())

    async def _log(self, title: str, description: str, color: discord.Color):
        for guild in self.bot.guilds:
            channel = guild.get_channel(SOAP_LOG_ID) if SOAP_LOG_ID else None
            if channel is None:
                continue
            try:
                await channel.send(embed=discord.Embed(title=title, description=description, color=color))
            except discord.HTTPException as e:
                print(f"Could not log eShop maintenance: {e}")


def setup(bot):
    bot.add_cog(EshopMaintenanceCog(bot))
