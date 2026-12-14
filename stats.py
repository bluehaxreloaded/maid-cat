""".stats: charts of SOAPs, NNID transfers and reported errors over the last week, month, year or all time.

Charts are drawn with matplotlib (no window, straight to a PNG) on a background thread, so the bot never
stalls while one renders. Colours are a colourblind-checked palette on Discord's dark background.
"""

import asyncio
import io
import math
import re
import statistics
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import discord
from discord.ext import commands
from discord.ext.bridge import BridgeOption

import db
import records
from perms import command_with_perms
from serial import read_serial

# Discord's dark theme, so the chart sits in the message without a visible box
SURFACE = "#2b2d31"
TEXT = "#efefef"
TEXT_SOFT = "#9c9c9c"
GRID = "#3f4147"
# Categorical colours in a fixed order, checked for colourblind separation and contrast on SURFACE
SERIES = ["#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#9887ef"]
OTHER = "#6d6f78"  # "Other" and anything that isn't a category of its own
MAX_SLICES = 6  # a pie folds everything past this many into "Other"
TOP_BARS = 10

PERIODS = {
    "week": ("last 7 days", 7),
    "month": ("last 30 days", 30),
    "year": ("last 12 months", 365),
    "all": ("all time", None),
}
CHARTS = {
    "summary": "Summary",
    "activity": "SOAPs and NNIDs",
    "regions": "SOAPs by Region",
    "models": "SOAPs by Model",
    "methods": "SOAP Methods",
    "errors": "Top Error Codes",
    "hours": "Busiest Hours (Pacific Time)",
    "soapers": "Top Soapers",
    "waits": "SOAP Wait Times",
    "donors": "Transfers by Donor Pool",
    "returning": "New vs. Returning Helpees",
}


@dataclass
class Chart:
    png: bytes | None  # None for the summary, which is only text
    summary: str
    fields: list[tuple[str, str]] = ()


def _since(period: str, today: date) -> datetime | None:
    """Midnight Pacific time at the start of the period's first bucket, so the totals match what the chart plots."""
    if PERIODS[period][1] is None:
        return None
    first = _buckets(period, today, today)[0]
    return datetime(first.year, first.month, first.day)


# ---------- grouping ----------

def _buckets(period: str, first: date, today: date) -> list[date]:
    """The start of every bucket the activity chart plots: days for a week or month, weeks for a year,
    months for all time."""
    if period in ("week", "month"):
        return [today - timedelta(days=n) for n in range(PERIODS[period][1] - 1, -1, -1)]
    if period == "year":
        start = today - timedelta(days=364)
        start -= timedelta(days=start.weekday())  # weeks start on Monday
        return [start + timedelta(weeks=n) for n in range((today - start).days // 7 + 1)]
    months, d = [], date(first.year, first.month, 1)
    while d <= today:
        months.append(d)
        d = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
    return months


def _bucket_of(period: str, day: date) -> date:
    if period in ("week", "month"):
        return day
    if period == "year":
        return day - timedelta(days=day.weekday())
    return date(day.year, day.month, 1)


def activity_series(rows: list[dict], period: str, today: date) -> tuple[list[date], dict[str, list[int]]]:
    """Per-bucket counts of SOAPs and NNID transfers, every bucket present even when it's zero."""
    first = min((r["completed_at"].date() for r in rows), default=today)
    buckets = _buckets(period, first, today)
    index = {b: i for i, b in enumerate(buckets)}
    counts = {"SOAP": [0] * len(buckets), "NNID": [0] * len(buckets)}
    for r in rows:
        i = index.get(_bucket_of(period, r["completed_at"].date()))
        if i is not None:
            counts[r["kind"]][i] += 1
    return buckets, counts


MAX_WAIT = timedelta(days=14)  # longer than this is a channel that was reopened or left, not a wait
WAIT_PARTS = (
    ("total", "Total time"),
    ("helpee", "Helpee steps"),
    ("soaper", "Soaper wait"),
)


def _wait_parts(row: dict) -> dict[str, float]:
    """How many minutes each part of one SOAP took. The split needs essential_uploaded_at, which older
    channels don't have, so those only have a total."""
    opened, uploaded, done = row["created_at"], row["essential_uploaded_at"], row["completed_at"]
    parts = {}
    if opened and done and timedelta(0) <= done - opened <= MAX_WAIT:
        parts["total"] = (done - opened).total_seconds() / 60
        if uploaded and opened <= uploaded <= done:
            parts["helpee"] = (uploaded - opened).total_seconds() / 60
            parts["soaper"] = (done - uploaded).total_seconds() / 60
    return parts


def wait_series(rows: list[dict], period: str, today: date) -> tuple[list[date], dict[str, list[float]]]:
    """The median minutes of each part of a SOAP per bucket, NaN where a bucket has none."""
    first = min((r["completed_at"].date() for r in rows), default=today)
    buckets = _buckets(period, first, today)
    index = {b: i for i, b in enumerate(buckets)}
    samples = {key: [[] for _ in buckets] for key, _ in WAIT_PARTS}
    for r in rows:
        i = index.get(_bucket_of(period, r["completed_at"].date()))
        if i is None:
            continue
        for key, minutes in _wait_parts(r).items():
            samples[key][i].append(minutes)
    medians = {key: [statistics.median(v) if v else math.nan for v in lists] for key, lists in samples.items()}
    return buckets, medians


def duration_text(minutes: float) -> str:
    if minutes < 60:
        return f"{round(minutes)}m"
    hours = minutes / 60
    return f"{hours:.1f}h" if hours < 48 else f"{hours / 24:.1f}d"


RETURN_GROUPS = ("1st SOAP", "2nd or 3rd", "4th+")


def returning_counts(history: list[dict], since: datetime | None) -> Counter:
    """How many SOAPs in the period were each helpee's first, 2nd or 3rd, or 4th or later, counting every
    SOAP they've ever had. history is every SOAP's user_id and completed_at."""
    seen = Counter()
    counts = Counter()
    for r in sorted(history, key=lambda r: r["completed_at"]):
        seen[r["user_id"]] += 1
        if since is None or r["completed_at"] >= since:
            n = seen[r["user_id"]]
            counts[RETURN_GROUPS[0] if n == 1 else RETURN_GROUPS[1] if n <= 3 else RETURN_GROUPS[2]] += 1
    return counts


def donor_pool(donor: str) -> str:
    """The pool a donor belongs to: its name without the number, so blue_11 and blue_7 are both "blue"."""
    return re.sub(r"[_\- ]*\d+$", "", donor.strip()) or donor.strip()


def fold(counter: Counter, keep: int = MAX_SLICES) -> list[tuple[str, int]]:
    """The largest keep-1 entries, plus everything else as "Other" when there's more than keep."""
    items = counter.most_common()
    if len(items) <= keep:
        return items
    return items[: keep - 1] + [("Other", sum(n for _, n in items[keep - 1 :]))]


def serial_groups(rows: list[dict], what: str) -> tuple[Counter, int]:
    """SOAPs counted by the region or model of their serial, and how many had no serial to read."""
    counts, unknown = Counter(), 0
    for r in rows:
        if r["kind"] != "SOAP":
            continue
        info = read_serial(r["serial"]) if r["serial"] else None
        value = getattr(info, what) if info else None
        if value:
            counts[value] += 1
        else:
            unknown += 1
    return counts, unknown


def method_counts(rows: list[dict]) -> Counter:
    counts = Counter()
    for r in rows:
        if r["kind"] == "SOAP":
            counts["Lottery" if r["outcome"] == "lottery" else r["method"].capitalize()] += 1
    return counts


# ---------- drawing ----------

def _figure(title: str, subtitle: str):
    from matplotlib.figure import Figure

    fig = Figure(figsize=(10, 5.6), dpi=150, facecolor=SURFACE)
    fig.text(0.04, 0.94, title, color=TEXT, fontsize=16, fontweight="bold", ha="left", va="top")
    fig.text(0.04, 0.885, subtitle, color=TEXT_SOFT, fontsize=10.5, ha="left", va="top")
    return fig


def _axes(fig, rect=(0.07, 0.11, 0.86, 0.68)):
    ax = fig.add_axes(rect, facecolor=SURFACE)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(GRID)
    ax.tick_params(colors=TEXT_SOFT, labelsize=9, length=0)
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    return ax


def _png(fig) -> bytes:
    from matplotlib.backends.backend_agg import FigureCanvasAgg

    FigureCanvasAgg(fig)
    out = io.BytesIO()
    fig.savefig(out, format="png", facecolor=SURFACE)
    return out.getvalue()


def _plot_line(ax, x: list, values: list, color: str):
    """A 2px line whose last point, the period that isn't over yet, is drawn dashed with a hollow dot,
    so a dip there reads as "so far" rather than as a drop."""
    dots = "o" if len(values) <= 31 else None
    if len(values) < 2:
        ax.plot(x, values, color=color, linewidth=2, marker="o", markersize=4)
        return
    ax.plot(x[:-1], values[:-1], color=color, linewidth=2, marker=dots, markersize=4, solid_capstyle="round")
    ax.plot(x[-2:], values[-2:], color=color, linewidth=2, linestyle=(0, (2, 2)))
    ax.plot(x[-1:], values[-1:], color=color, marker="o", markersize=6, markerfacecolor=SURFACE,
            markeredgewidth=2, linestyle="none")


def _date_axis(ax):
    import matplotlib.dates as mdates

    locator = mdates.AutoDateLocator(minticks=4, maxticks=8)
    ax.xaxis.set_major_locator(locator)
    ax.xaxis.set_major_formatter(mdates.ConciseDateFormatter(locator))


UNITS = {"week": "day", "month": "day", "year": "week", "all": "month"}


def _end_labels(ax, labels: list[tuple], top: float):
    """Name each line just right of its last point, as (x, y, text, y before that), so colour is never the
    only way to tell lines apart. Labels closer than a set share of the height are spread upwards so none
    overlap; lines ending level are ordered by where they were just before, so each label stays by its line."""
    from matplotlib.transforms import ScaledTranslation

    right = ax.transData + ScaledTranslation(8 / 72, 0, ax.figure.dpi_scale_trans)
    gap = top * 0.07
    placed = None
    for x, y, text, _ in sorted(labels, key=lambda label: (label[1], label[3])):
        placed = y if placed is None else max(y, placed + gap)
        ax.text(x, placed, text, transform=right, color=TEXT, fontsize=10, va="center", clip_on=False)


def draw_activity(buckets: list[date], counts: dict[str, list[int]], period: str, label: str) -> bytes:
    total_soap, total_nnid = sum(counts["SOAP"]), sum(counts["NNID"])
    unit = UNITS[period]
    fig = _figure(CHARTS["activity"], f"Per {unit}, {label} (dashed = so far)")
    ax = _axes(fig, (0.07, 0.11, 0.78, 0.68))
    ax.yaxis.get_major_locator().set_params(integer=True)
    top = max(max(counts["SOAP"]), max(counts["NNID"]), 1) * 1.15
    # A kind with nothing in the period isn't drawn; the summary above the chart still says 0
    labels = []
    for i, (kind, name, total) in enumerate((("SOAP", "SOAPs", total_soap), ("NNID", "NNIDs", total_nnid))):
        if total:
            _plot_line(ax, buckets, counts[kind], SERIES[i])
            values = counts[kind]
            labels.append((buckets[-1], values[-1], f"{name} ({total})", values[-2] if len(values) > 1 else 0))
    _end_labels(ax, labels, top)
    ax.set_xlim(buckets[0], buckets[-1])
    ax.set_ylim(bottom=0, top=top)
    _date_axis(ax)
    return _png(fig)


def draw_waits(buckets: list[date], medians: dict[str, list[float]], period: str, label: str) -> bytes:
    unit = UNITS[period]
    fig = _figure(CHARTS["waits"], f"Median per {unit}, {label} (dashed = so far)")
    ax = _axes(fig, (0.07, 0.11, 0.70, 0.68))
    shown = [(i, key, name) for i, (key, name) in enumerate(WAIT_PARTS) if any(not math.isnan(v) for v in medians[key])]
    peak = max((v for _, key, _ in shown for v in medians[key] if not math.isnan(v)), default=1)
    hours = peak >= 120  # minutes until the numbers get big, then hours
    scale = 60 if hours else 1
    labels = []
    for i, key, name in shown:
        values = [v / scale for v in medians[key]]
        _plot_line(ax, buckets, values, SERIES[i])
        # Named at its last real point, which isn't the period's end when recent buckets are empty
        real = [j for j in range(len(values)) if not math.isnan(values[j])]
        before = values[real[-2]] if len(real) > 1 else 0
        labels.append((buckets[real[-1]], values[real[-1]], name, before))
    _end_labels(ax, labels, peak / scale * 1.15)
    ax.set_xlim(buckets[0], buckets[-1])
    ax.set_ylabel("hours" if hours else "minutes", color=TEXT_SOFT, fontsize=9.5)
    ax.set_ylim(bottom=0, top=peak / scale * 1.15)
    _date_axis(ax)
    return _png(fig)


def draw_pie(parts: list[tuple[str, int]], title: str, subtitle: str) -> bytes:
    """A ring with the total in the middle, and every slice listed beside it with its count and share,
    so small slices are as easy to read as big ones."""
    from matplotlib.patches import Rectangle

    fig = _figure(title, subtitle)
    ax = fig.add_axes((0.05, 0.05, 0.45, 0.76))
    total = sum(n for _, n in parts) or 1
    colors = [OTHER if name == "Other" else SERIES[i % len(SERIES)] for i, (name, _) in enumerate(parts)]
    ax.pie([n for _, n in parts], colors=colors, startangle=90, counterclock=False,
           wedgeprops={"edgecolor": SURFACE, "linewidth": 2, "width": 0.38})
    ax.text(0, 0, f"{total}", ha="center", va="center", color=TEXT, fontsize=22, fontweight="bold")
    ax.set_aspect("equal")

    row = 0.075
    y = 0.43 + row * (len(parts) - 1) / 2  # the list is centred on the ring
    for color, (name, n) in zip(colors, parts):
        fig.patches.append(Rectangle((0.54, y - 0.018), 0.018, 0.036, color=color, transform=fig.transFigure))
        fig.text(0.575, y, name, color=TEXT, fontsize=12, va="center")
        fig.text(0.93, y, f"{n}  ({n / total:.0%})" if n / total >= 0.01 else f"{n}  (<1%)",
                 color=TEXT_SOFT, fontsize=12, va="center", ha="right")
        y -= row
    return _png(fig)


def draw_ranked(parts: list[tuple[str, int]], title: str, subtitle: str) -> bytes:
    """Horizontal bars, largest at the top, each with its number at the end."""
    fig = _figure(title, subtitle)
    ax = _axes(fig, (0.36, 0.06, 0.58, 0.76))
    ax.grid(axis="x", color=GRID, linewidth=0.8)
    ax.grid(axis="y", visible=False)
    ax.spines["bottom"].set_visible(False)
    names = [name for name, _ in parts][::-1]
    values = [n for _, n in parts][::-1]
    bars = ax.barh(names, values, color=SERIES[0], height=0.62)
    for bar, n in zip(bars, values):
        ax.annotate(str(n), (bar.get_width(), bar.get_y() + bar.get_height() / 2), xytext=(5, 0),
                    textcoords="offset points", color=TEXT, fontsize=9.5, va="center")
    ax.tick_params(axis="y", labelsize=10, colors=TEXT)
    ax.set_xlim(0, max(values or [1]) * 1.12)
    ax.xaxis.get_major_locator().set_params(integer=True)
    return _png(fig)


def hour_text(hour: int) -> str:
    """An hour of the day as 12 AM, 3 PM and so on."""
    return f"{hour % 12 or 12} {'AM' if hour < 12 else 'PM'}"


def draw_hours(hours: list[int], subtitle: str) -> bytes:
    fig = _figure(CHARTS["hours"], subtitle)
    ax = _axes(fig)
    ax.bar(range(24), hours, color=SERIES[0], width=0.78)
    ax.set_xticks(range(0, 24, 3), [hour_text(h) for h in range(0, 24, 3)])
    ax.set_xlim(-0.6, 23.6)
    ax.yaxis.get_major_locator().set_params(integer=True)
    return _png(fig)


# ---------- reading the database ----------

TRANSFER_COLUMNS = """t.kind, t.outcome, t.method, t.soaper_id, t.user_id, t.donor, t.completed_at,
    COALESCE(NULLIF(t.serial, ''), NULLIF(c.serial, 'SKIP'), c.exefs_serial) AS serial"""


# The database keeps times in UTC. Stats count days and hours in Pacific time, where the team is.
TIMEZONE = ZoneInfo("America/Los_Angeles")


def to_local(moment: datetime) -> datetime:
    """A UTC time from the database, in Pacific time (both without a timezone attached, like the database's)."""
    return moment.replace(tzinfo=timezone.utc).astimezone(TIMEZONE).replace(tzinfo=None)


def to_utc(moment: datetime) -> datetime:
    return moment.replace(tzinfo=TIMEZONE).astimezone(timezone.utc).replace(tzinfo=None)


async def _fetchall(sql: str, params=()) -> list[dict]:
    """db.fetchall, with times in Pacific time: the times passed in are changed to UTC for the query, and the
    times in the rows that come back are changed to Pacific time."""
    params = tuple(to_utc(p) if isinstance(p, datetime) else p for p in params)
    rows = await db.fetchall(sql, params)
    return [{k: to_local(v) if isinstance(v, datetime) else v for k, v in row.items()} for row in rows]


async def _transfers(since: datetime | None, until: datetime | None = None) -> list[dict]:
    """Transfers in the period. A transfer with no serial of its own (older imported ones) takes the one
    recorded for its channel, when there is one."""
    where, params = [], []
    if since is not None:
        where.append("t.completed_at >= %s")
        params.append(since)
    if until is not None:
        where.append("t.completed_at < %s")
        params.append(until)
    return await _fetchall(
        f"""SELECT {TRANSFER_COLUMNS} FROM transfers t LEFT JOIN channels c ON c.channel_id = t.channel_id
            {"WHERE " + " AND ".join(where) if where else ""}""",
        tuple(params),
    )


def _error_title(code: str) -> str | None:
    from soap_helper import AFTER_SOAP_ERRORS, _load_error_info

    info = _load_error_info(code)
    if info:
        return info.get("title")
    if code in AFTER_SOAP_ERRORS:
        return AFTER_SOAP_ERRORS[code][0].format(code=code).split(" ", 1)[-1]
    return None


async def build_chart(chart: str, period: str, bot, guild) -> Chart:
    """Read the numbers and draw one chart. Raises ValueError with a message when there's nothing to draw."""
    label = PERIODS[period][0]
    today = to_local(records.now()).date()
    since = _since(period, today)

    if chart == "errors":
        if since is None:
            rows = await _fetchall("SELECT code, known FROM error_reports")
        else:
            rows = await _fetchall("SELECT code, known FROM error_reports WHERE reported_at >= %s", (since,))
        if not rows:
            raise ValueError(f"No errors reported ({label}).")
        counts = Counter(r["code"] for r in rows)
        unknown = {r["code"] for r in rows if not r["known"]}
        parts = []
        for code, n in counts.most_common(TOP_BARS):
            title = _error_title(code)
            name = f"{code}  {title}" if title else f"{code}  (not listed)" if code in unknown else code
            parts.append((name[:44], n))
        png = await asyncio.to_thread(draw_ranked, parts, CHARTS["errors"], f"Top {len(parts)}, {label}")
        new = len([c for c in counts if c in unknown])
        summary = f"**{len(rows)}** error reports, **{len(counts)}** codes"
        if new:
            summary += f", **{new}** not in `error_codes.json`"
        return Chart(png, summary)

    if chart == "waits":
        query = """SELECT created_at, essential_uploaded_at, completed_at FROM channels
                   WHERE kind = 'SOAP' AND completed_at IS NOT NULL"""
        rows = await (_fetchall(query) if since is None else _fetchall(query + " AND completed_at >= %s", (since,)))
        rows = [r for r in rows if _wait_parts(r)]
        if not rows:
            raise ValueError(f"No finished SOAP channels to time ({label}).")
        buckets, medians = wait_series(rows, period, today)
        png = await asyncio.to_thread(draw_waits, buckets, medians, period, label)
        overall = {key: statistics.median(v) for key, _ in WAIT_PARTS
                   if (v := [p[key] for p in map(_wait_parts, rows) if key in p])}
        summary = f"Median **{duration_text(overall['total'])}** open to done ({len(rows)} SOAPs)"
        if "soaper" in overall:
            summary += (f"\n**{duration_text(overall['helpee'])}** helpee steps, "
                        f"**{duration_text(overall['soaper'])}** waiting on a Soaper")
        else:
            summary += "\nHelpee/Soaper split only tracks newer channels"
        return Chart(png, summary)

    if chart == "summary":
        return await build_summary(period, label, since, today, bot, guild)

    rows = await _transfers(since)
    soaps = [r for r in rows if r["kind"] == "SOAP"]
    nnids = len(rows) - len(soaps)
    summary = f"**{len(soaps)}** SOAPs, **{nnids}** NNIDs ({label})"
    if not rows:
        raise ValueError(f"No SOAPs or NNIDs ({label}).")

    if chart == "activity":
        buckets, counts = activity_series(rows, period, today)
        png = await asyncio.to_thread(draw_activity, buckets, counts, period, label)
    elif chart in ("regions", "models"):
        what = "region" if chart == "regions" else "model"
        counts, unknown = serial_groups(rows, what)
        if not counts:
            raise ValueError(f"No SOAPs with a serial to check {what} ({label}).")
        sub = label.capitalize() + (f" ({unknown} without a serial left out)" if unknown else "")
        png = await asyncio.to_thread(draw_pie, fold(counts), CHARTS[chart], sub)
    elif chart == "methods":
        counts = method_counts(rows)
        if not counts:
            raise ValueError(f"No SOAPs ({label}).")
        png = await asyncio.to_thread(draw_pie, fold(counts), CHARTS[chart], label.capitalize())
    elif chart == "hours":
        hours = [0] * 24
        for r in soaps:
            hours[r["completed_at"].hour] += 1
        png = await asyncio.to_thread(draw_hours, hours, f"SOAPs per hour, {label}")
    elif chart == "soapers":
        counts = Counter(r["soaper_id"] for r in rows if r["soaper_id"])
        if not counts:
            raise ValueError(f"No transfers with a Soaper recorded ({label}).")
        names = {}
        found = await _fetchall(
            f"SELECT user_id, username, display_name FROM soapers WHERE user_id IN ({', '.join(['%s'] * len(counts))})",
            tuple(counts),
        )
        for r in found:
            names[r["user_id"]] = r["display_name"] or r["username"]
        parts = []
        for uid, n in counts.most_common(TOP_BARS):
            if bot.user and uid == bot.user.id:
                name = "Auto-approved"
            else:
                member = guild.get_member(uid) if guild else None
                name = member.display_name if member else names.get(uid, str(uid))
            parts.append((name[:30], n))
        png = await asyncio.to_thread(draw_ranked, parts, CHARTS["soapers"], f"SOAPs and NNIDs, {label}")
    elif chart == "donors":
        donors = [r["donor"] for r in rows if r["donor"]]
        if not donors:
            raise ValueError(f"No transfers with a donor recorded ({label}).")
        pools = Counter(donor_pool(d) for d in donors)
        parts = [(name[:30], n) for name, n in pools.most_common(TOP_BARS)]
        png = await asyncio.to_thread(draw_ranked, parts, CHARTS[chart], f"Grouped by name, {label}")
        summary += (f"\n**{len(donors)}** transfers used **{len(set(donors))}** donors "
                    f"across **{len(pools)}** pools")
    elif chart == "returning":
        history = await _fetchall("SELECT user_id, completed_at FROM transfers WHERE kind = 'SOAP'")
        counts = returning_counts(history, since)
        if not counts:
            raise ValueError(f"No SOAPs ({label}).")
        parts = [(g, counts[g]) for g in RETURN_GROUPS if counts[g]]
        png = await asyncio.to_thread(draw_pie, parts, CHARTS[chart], f"1st vs repeat SOAPs, {label}")
        people = len({r["user_id"] for r in soaps})
        summary += f"\n**{people}** helpees (**{counts[RETURN_GROUPS[0]]}** new)"
    else:
        raise ValueError(f"Unknown chart `{chart}`.")
    return Chart(png, summary)


def change_text(now: int, before: int) -> str:
    """How a count moved against the period before, like "up 12%"."""
    if not before:
        return "none before" if now else ""
    change = (now - before) / before
    if abs(change) < 0.005:
        return "same as before"
    return f"{'up' if change > 0 else 'down'} {abs(change):.0%} vs before"


async def build_summary(period: str, label: str, since: datetime | None, today: date, bot, guild) -> Chart:
    """The numbers at a glance, as embed fields instead of a chart."""
    rows = await _transfers(since)
    if not rows:
        raise ValueError(f"No SOAPs or NNIDs ({label}).")
    soaps = [r for r in rows if r["kind"] == "SOAP"]
    nnids = len(rows) - len(soaps)
    fields = []

    soap_line, nnid_line = f"**{len(soaps)}**", f"**{nnids}**"
    if since is not None:
        before = await _transfers(since - (datetime(today.year, today.month, today.day) + timedelta(days=1) - since), since)
        soap_before = sum(r["kind"] == "SOAP" for r in before)
        for kind, now, then in (("soap", len(soaps), soap_before), ("nnid", nnids, len(before) - soap_before)):
            if text := change_text(now, then):
                if kind == "soap":
                    soap_line += f"\n-# {text}"
                else:
                    nnid_line += f"\n-# {text}"
    fields += [("SOAPs", soap_line), ("NNIDs", nnid_line)]

    history = await _fetchall("SELECT user_id, completed_at FROM transfers WHERE kind = 'SOAP'")
    new = returning_counts(history, since)[RETURN_GROUPS[0]]
    fields.append(("Helpees", f"**{len({r['user_id'] for r in soaps})}**\n-# {new} new"))

    query = "SELECT created_at, essential_uploaded_at, completed_at FROM channels WHERE kind = 'SOAP' AND completed_at IS NOT NULL"
    channels = await (_fetchall(query) if since is None else _fetchall(query + " AND completed_at >= %s", (since,)))
    totals = [p["total"] for p in map(_wait_parts, channels) if "total" in p]
    if totals:
        fields.append(("Median wait", f"**{duration_text(statistics.median(totals))}**\n-# open to done"))

    if soaps:
        day, n = Counter(r["completed_at"].date() for r in soaps).most_common(1)[0]
        fields.append(("Busiest day", f"**{n}** SOAPs\n-# {day:%a %b} {day.day}" + (f", {day.year}" if day.year != today.year else "")))
        regions, _ = serial_groups(rows, "region")
        if regions:
            region, n = regions.most_common(1)[0]
            fields.append(("Top region", f"**{region}**\n-# {n / sum(regions.values()):.0%} of SOAPs"))
        models, _ = serial_groups(rows, "model")
        if models:
            model, n = models.most_common(1)[0]
            fields.append(("Top model", f"**{model}**\n-# {n / sum(models.values()):.0%} of SOAPs"))

    soapers = Counter(r["soaper_id"] for r in rows if r["soaper_id"] and not (bot.user and r["soaper_id"] == bot.user.id))
    if soapers:
        uid, n = soapers.most_common(1)[0]
        fields.append(("Top Soaper", f"<@{uid}>\n-# {n} transfers"))
    auto = sum(1 for r in rows if bot.user and r["soaper_id"] == bot.user.id)
    if auto:
        fields.append(("Auto-approved", f"**{auto}**\n-# {auto / max(len(soaps), 1):.0%} of SOAPs"))

    errors = await (_fetchall("SELECT code FROM error_reports") if since is None
                    else _fetchall("SELECT code FROM error_reports WHERE reported_at >= %s", (since,)))
    if errors:
        code, n = Counter(r["code"] for r in errors).most_common(1)[0]
        fields.append(("Errors", f"**{len(errors)}**\n-# top: `{code}` ({n})"))
    return Chart(None, label.capitalize(), fields)


def pick_chart_and_period(*words: str | None) -> tuple[str | None, str | None]:
    """The chart and period from the command's words, in either order, so `.stats year` and
    `.stats year regions` work too. (None, None) when a word is neither."""
    words = [w.lower() for w in words if w]
    if any(w not in CHARTS and w not in PERIODS for w in words):
        return None, None
    chart = next((w for w in words if w in CHARTS), "activity")
    period = next((w for w in words if w in PERIODS), "month")
    return chart, period


class StatsCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @command_with_perms(
        min_role="Soaper",
        name="stats",
        aliases=["chart", "graph"],
        help="SOAP, NNID, and error stats over a week, month, year, or all time",
    )
    async def stats(
        self,
        ctx,
        chart: BridgeOption(str, "What to show", choices=list(CHARTS), required=False) = None,
        period: BridgeOption(str, "How far back", choices=list(PERIODS), required=False) = None,
    ):
        if not db.enabled():
            return await ctx.respond("No database set up for stats.", ephemeral=True)
        chart, period = pick_chart_and_period(chart, period)
        if chart is None:
            return await ctx.respond(
                f"Charts: {', '.join(f'`{c}`' for c in CHARTS)}\n"
                f"Periods: {', '.join(f'`{p}`' for p in PERIODS)}\n"
                "Example: `.stats regions year`",
                ephemeral=True,
            )
        if hasattr(ctx, "defer"):
            await ctx.defer()
        try:
            result = await build_chart(chart, period, self.bot, getattr(ctx, "guild", None))
        except ValueError as e:
            return await ctx.respond(str(e))
        except Exception as e:
            print(f"Could not draw the {chart} chart: {e!r}")
            return await ctx.respond("Couldn't make that chart. Please try again.")
        embed = discord.Embed(title=f"📊 {CHARTS[chart]}", description=result.summary, color=discord.Color.blue())
        for name, value in result.fields:
            embed.add_field(name=name, value=value, inline=True)
        embed.set_footer(text=f"{PERIODS[period][0].capitalize()} · .stats <chart> <week|month|year|all>")
        if result.png is None:
            return await ctx.respond(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        file = discord.File(io.BytesIO(result.png), filename=f"{chart}-{period}.png")
        embed.set_image(url=f"attachment://{chart}-{period}.png")
        await ctx.respond(embed=embed, file=file)


def setup(bot):
    bot.add_cog(StatsCog(bot))
