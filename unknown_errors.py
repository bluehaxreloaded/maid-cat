""".unknownerrors: the error codes helpees reported that Maidy has no steps for, so they can be added to
error_codes.json. Codes added since they were reported are left out."""

from datetime import timezone

import discord
from discord.ext import commands
from discord.ext.bridge import BridgeOption

import db
import records
import stats
from perms import command_with_perms

MAX_CODES = 20


def is_known(code: str) -> bool:
    """Whether Maidy has steps for this code now."""
    from soap_helper import AFTER_SOAP_ERRORS, _load_error_info

    return bool(_load_error_info(code)) or code in AFTER_SOAP_ERRORS


def group_reports(rows: list[dict], known=is_known) -> list[dict]:
    """The unknown codes, most reported first: how often, by how many people, and the latest report."""
    codes: dict[str, dict] = {}
    for r in rows:
        if known(r["code"]):
            continue
        entry = codes.setdefault(r["code"], {"code": r["code"], "count": 0, "people": set(), "last": None})
        entry["count"] += 1
        entry["people"].add(r["user_id"])
        if entry["last"] is None or r["reported_at"] > entry["last"]["reported_at"]:
            entry["last"] = r
    return sorted(codes.values(), key=lambda e: (-e["count"], -e["last"]["reported_at"].timestamp()))


def code_line(entry: dict) -> str:
    last = entry["last"]
    at = int(last["reported_at"].replace(tzinfo=timezone.utc).timestamp())
    people = len(entry["people"])
    where = f" in <#{last['channel_id']}>" if last["channel_id"] else ""
    return (f"`{entry['code']}` reported **{entry['count']}** time{'s' if entry['count'] != 1 else ''} "
            f"by {people} {'person' if people == 1 else 'people'}, last <t:{at}:R>{where}")


class UnknownErrorsCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @command_with_perms(
        min_role="Soaper",
        name="unknownerrors",
        aliases=["newerrors", "missingerrors"],
        help="Error codes helpees reported that error_codes.json has no steps for",
    )
    async def unknownerrors(
        self, ctx, period: BridgeOption(str, "week, month, year or all", required=False) = "all"
    ):
        period = (period or "all").lower()
        if period not in stats.PERIODS:
            await ctx.respond(f"Periods: {', '.join(f'`{p}`' for p in stats.PERIODS)}", ephemeral=True)
            return
        if not db.enabled():
            await ctx.respond("This needs the database, which isn't set up.", ephemeral=True)
            return
        since = stats._since(period, stats.to_local(records.now()).date())
        query = "SELECT code, user_id, channel_id, reported_at FROM error_reports WHERE known = 0"
        try:
            if since is None:
                rows = await db.fetchall(query)
            else:
                rows = await db.fetchall(query + " AND reported_at >= %s", (stats.to_utc(since),))
        except Exception:
            await ctx.respond("Couldn't read the database. Please try again.", ephemeral=True)
            return

        entries = group_reports(rows)
        label = stats.PERIODS[period][0]
        if not entries:
            await ctx.respond(f"No unknown error codes reported ({label}).")
            return
        lines = [code_line(e) for e in entries[:MAX_CODES]]
        if len(entries) > MAX_CODES:
            lines.append(f"...and {len(entries) - MAX_CODES} more")
        embed = discord.Embed(
            title="🆘 Unknown error codes",
            description="\n".join(lines)[:4096],
            color=discord.Color.orange(),
        )
        embed.set_footer(text=f"{label.capitalize()} · add them to error_codes.json to give helpees steps")
        await ctx.respond(embed=embed, allowed_mentions=discord.AllowedMentions.none())


def setup(bot):
    bot.add_cog(UnknownErrorsCog(bot))
