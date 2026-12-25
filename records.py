"""What maid-cat records in the database: users, transfers, Soapers, restrictions and channels.

Every function here is safe to call from anywhere: when the database is off they do nothing, and when it
fails they print the error and carry on, so recording can never break a SOAP.
"""

import asyncio
import functools
import re
import traceback
from datetime import datetime, timedelta, timezone

import discord

import channel_state
import db
from constants import (
    SOAP_CHANNEL_SUFFIX,
    NNID_CHANNEL_SUFFIX,
    SOAP_CHANNEL_CATEGORY_ID,
    MANUAL_SOAP_CATEGORY_ID,
    NNID_CHANNEL_CATEGORY_ID,
    TEMP_ARCHIVE_CATEGORY_ID,
    SOAPER_ROLE_ID,
)

SERIAL_BASE_RE = re.compile(r"^([A-Z]{1,3})(\d{8})\d?$")


def serial_base(serial: str | None) -> str | None:
    """The serial without its check digit: the sticker has 9 digits, the console's own records 8."""
    if not serial:
        return None
    serial = serial.strip().upper()
    match = SERIAL_BASE_RE.match(serial)
    return match.group(1) + match.group(2) if match else serial
# Same format soap.py writes into archived channel topics
CHANNEL_CATEGORIES = (SOAP_CHANNEL_CATEGORY_ID, MANUAL_SOAP_CATEGORY_ID, NNID_CHANNEL_CATEGORY_ID, TEMP_ARCHIVE_CATEGORY_ID)


def quiet(func):
    """Skip when the database is off, and never let a database error escape."""

    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        if not db.enabled():
            return None
        try:
            await db.ensure_schema()
            return await func(*args, **kwargs)
        except Exception:
            print(f"Database error in {func.__name__}:")
            traceback.print_exc()
            return None

    return wrapper


def utc(dt: datetime | None) -> datetime | None:
    """A naive UTC datetime for the database."""
    if dt is None:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def role_names(member) -> str | None:
    roles = getattr(member, "roles", None)
    if roles is None:
        return None
    names = [r.name for r in sorted(roles, key=lambda r: r.position, reverse=True) if not r.is_default()]
    return ", ".join(names)[:1024]


def is_soaper(member) -> bool:
    if not isinstance(member, discord.Member):
        return False
    role = member.guild.get_role(SOAPER_ROLE_ID) if SOAPER_ROLE_ID else None
    if role is None:
        return False
    return role in member.roles or member.top_role.position > role.position


async def resolve(guild: discord.Guild | None, user_id: int, bot=None):
    """The member, or else the user, for an ID. None if Discord doesn't know them."""
    if guild:
        member = guild.get_member(user_id)
        if member:
            return member
    if bot:
        user = bot.get_user(user_id)
        if user:
            return user
        try:
            return await bot.fetch_user(user_id)
        except discord.HTTPException:
            return None
    return None


# ---------- users ----------

@quiet
async def save_user(user, in_server: bool | None = None):
    """Add or refresh someone's name, roles and whether they're in the server."""
    if user is None:
        return
    member = isinstance(user, discord.Member)
    in_server = member if in_server is None else in_server
    await db.execute(
        """INSERT INTO users (user_id, username, display_name, roles, in_server)
           VALUES (%s, %s, %s, %s, %s)
           ON DUPLICATE KEY UPDATE username = VALUES(username), display_name = VALUES(display_name),
               roles = COALESCE(VALUES(roles), roles), in_server = VALUES(in_server)""",
        (user.id, user.name, getattr(user, "display_name", None), role_names(user), int(in_server)),
    )


@quiet
async def save_placeholder_user(user_id: int):
    """A row for someone Discord no longer knows (e.g. a deleted account), so their history still counts."""
    await db.execute(
        "INSERT IGNORE INTO users (user_id, username, in_server) VALUES (%s, %s, 0)", (user_id, f"unknown-{user_id}")
    )


@quiet
async def update_tracked_member(member: discord.Member, in_server: bool = True):
    """Keep names and roles current, only for people already in the users or soapers table."""
    tracked = await db.fetchone(
        """SELECT (SELECT 1 FROM users WHERE user_id = %s) AS u, (SELECT 1 FROM soapers WHERE user_id = %s) AS s""",
        (member.id, member.id),
    )
    if tracked and tracked["u"]:
        await save_user(member, in_server=in_server)
    if tracked and tracked["s"]:
        await save_soaper(member, in_server=in_server)


@quiet
async def refresh_user_counts(user_id: int):
    await db.execute(
        """UPDATE users u SET
               soap_count = (SELECT COUNT(*) FROM transfers WHERE user_id = u.user_id AND kind = 'SOAP'),
               nnid_count = (SELECT COUNT(*) FROM transfers WHERE user_id = u.user_id AND kind = 'NNID'),
               first_transfer_at = (SELECT MIN(completed_at) FROM transfers WHERE user_id = u.user_id),
               last_transfer_at = (SELECT MAX(completed_at) FROM transfers WHERE user_id = u.user_id)
           WHERE user_id = %s""",
        (user_id,),
    )


# ---------- Soapers ----------

@quiet
async def save_soaper(user, in_server: bool = True):
    if user is None:
        return
    await db.execute(
        """INSERT INTO soapers (user_id, username, display_name, is_soaper)
           VALUES (%s, %s, %s, %s)
           ON DUPLICATE KEY UPDATE username = VALUES(username), display_name = VALUES(display_name),
               is_soaper = VALUES(is_soaper)""",
        (user.id, user.name, getattr(user, "display_name", None), int(in_server and is_soaper(user))),
    )


@quiet
async def refresh_soaper_counts(soaper_id: int):
    await db.execute(
        """UPDATE soapers s SET
               soap_count = (SELECT COUNT(*) FROM transfers WHERE soaper_id = s.user_id AND kind = 'SOAP'),
               nnid_count = (SELECT COUNT(*) FROM transfers WHERE soaper_id = s.user_id AND kind = 'NNID'),
               first_soap_at = (SELECT MIN(completed_at) FROM transfers WHERE soaper_id = s.user_id),
               last_soap_at = (SELECT MAX(completed_at) FROM transfers WHERE soaper_id = s.user_id)
           WHERE user_id = %s""",
        (soaper_id,),
    )


# ---------- transfers ----------

SYSTEM_TRANSFER_DAYS = 7  # a console can only system transfer once in this many days


@quiet
async def record_transfer(
    guild: discord.Guild | None,
    *,
    user_id: int,
    kind: str,
    method: str,
    completed_at: datetime,
    outcome: str = "transfer",
    serial: str | None = None,
    soaper_id: int | None = None,
    channel_id: int | None = None,
    donor: str | None = None,
    message_id: int | None = None,
    source: str = "live",
    bot=None,
    refresh: bool = True,
) -> bool:
    """Record a finished SOAP or NNID transfer. Returns True if it's new (the same message is only counted once)."""
    # Fill in what the channel already knows: the serial, the Soaper and, from soap-cat, the donor.
    # "SKIP" means the helpee skipped entering a serial, so the one read from their essential.exefs is used instead
    def real(value):
        return None if value and value.upper() == "SKIP" else value

    serial = real(serial)
    if channel_id:
        row = await db.fetchone("SELECT serial, exefs_serial, soaper_id, donor FROM channels WHERE channel_id = %s", (channel_id,))
        if row:
            serial = serial or real(row["serial"]) or real(row["exefs_serial"])
            soaper_id = soaper_id or row["soaper_id"]
            donor = donor or (row["donor"] if outcome == "transfer" and kind == "SOAP" else None)

    helpee = await resolve(guild, user_id, bot)
    if helpee:
        await save_user(helpee)
    else:
        await save_placeholder_user(user_id)
    soaper = await resolve(guild, soaper_id, bot) if soaper_id else None
    # A SOAP maid-cat approved by itself keeps its ID on the transfer, but the bot isn't a Soaper
    by_bot = bool(soaper and soaper.bot)
    if soaper and not by_bot:
        await save_soaper(soaper, in_server=isinstance(soaper, discord.Member))
    elif soaper_id and not by_bot:
        await db.execute(
            "INSERT IGNORE INTO soapers (user_id, username) VALUES (%s, %s)", (soaper_id, f"unknown-{soaper_id}")
        )

    added = await db.execute(
        """INSERT IGNORE INTO transfers
               (user_id, kind, outcome, method, serial, serial_base, donor, soaper_id, channel_id, completed_at, source, message_id)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
        (user_id, kind, outcome, method, serial, serial_base(serial), donor, soaper_id, channel_id,
         utc(completed_at), source, message_id),
    )
    if channel_id and source == "live":
        await db.execute(
            "UPDATE channels SET completed_at = %s, soaper_id = COALESCE(%s, soaper_id) WHERE channel_id = %s",
            (utc(completed_at), soaper_id, channel_id),
        )
    if refresh:
        await refresh_user_counts(user_id)
        if soaper_id and not by_bot:
            await refresh_soaper_counts(soaper_id)
    return bool(added)


@quiet
async def latest_soap(channel_id: int) -> dict | None:
    """The most recent SOAP recorded for a channel, for .undosoap."""
    return await db.fetchone(
        """SELECT id, user_id, outcome, method, serial, donor, soaper_id, completed_at FROM transfers
           WHERE channel_id = %s AND kind = 'SOAP' ORDER BY completed_at DESC, id DESC LIMIT 1""",
        (channel_id,),
    )


@quiet
async def remove_transfer(transfer: dict, channel_id: int) -> bool:
    """Take back a transfer recorded by mistake, and put the channel's, helpee's and Soaper's counts and dates
    back to how they were without it. Returns True if it was removed."""
    removed = await db.execute("DELETE FROM transfers WHERE id = %s", (transfer["id"],))
    if not removed:
        return False
    await db.execute(
        """UPDATE channels SET completed_at = (SELECT MAX(completed_at) FROM transfers WHERE channel_id = %s)
           WHERE channel_id = %s""",
        (channel_id, channel_id),
    )
    await refresh_user_counts(transfer["user_id"])
    if transfer["soaper_id"]:
        await refresh_soaper_counts(transfer["soaper_id"])
    return True


@quiet
async def record_eshop_answer(channel_id: int, works: bool, answered_by: int) -> bool:
    """Save the answer to "Does the eShop launch successfully?" on the channel's latest SOAP.
    A SOAP answered no doesn't count toward the SOAP limit."""
    changed = await db.execute(
        """UPDATE transfers SET eshop_works = %s, eshop_answered_by = %s, eshop_answered_at = UTC_TIMESTAMP()
           WHERE channel_id = %s AND kind = 'SOAP' ORDER BY completed_at DESC LIMIT 1""",
        (int(works), answered_by, channel_id),
    )
    return bool(changed)


@quiet
async def recently_recorded(channel_id: int, kind: str, minutes: int = 10) -> bool:
    """Whether this channel already had a transfer recorded in the last few minutes (e.g. .soapnormal right after soap-cat)."""
    row = await db.fetchone(
        """SELECT 1 FROM transfers WHERE channel_id = %s AND kind = %s
           AND completed_at > UTC_TIMESTAMP() - INTERVAL %s MINUTE LIMIT 1""",
        (channel_id, kind, minutes),
    )
    return row is not None


@quiet
async def recent_system_transfer(serial: str | None, days: int = SYSTEM_TRANSFER_DAYS) -> datetime | None:
    """When this serial last had a SOAP with a system transfer, if it was in the last few days. A SOAP run again
    soon after one comes back as a lottery, but the console is still on the system transfer cooldown."""
    base = serial_base(serial)
    if not base:
        return None
    row = await db.fetchone(
        """SELECT MAX(completed_at) AS at FROM transfers WHERE kind = 'SOAP' AND outcome = 'transfer'
           AND serial_base = %s AND completed_at > UTC_TIMESTAMP() - INTERVAL %s DAY""",
        (base, days),
    )
    return utc(row["at"]) if row and row["at"] else None


@quiet
async def transfer_waits(*, user_id: int | None = None, serials: tuple[str, ...] = ()) -> list[dict] | None:
    """The SOAPed consoles of a user, or the ones with these serials: [{serial, serial_base, last_soap,
    last_transfer}], most recent SOAP first. last_transfer is None if every SOAP was a lottery. A user's console
    counts SOAPs it had for other people too, since the wait is on the console."""
    if user_id is not None:
        where = """(user_id = %s OR serial_base IN
                       (SELECT serial_base FROM transfers WHERE user_id = %s AND kind = 'SOAP'))"""
        # SOAPs without a serial can't be told apart, so only the user's own count
        params = (user_id, user_id)
    else:
        params = tuple({base for s in serials if (base := serial_base(s))})
        if not params:
            return []
        where = f"serial_base IN ({', '.join(['%s'] * len(params))})"
    return await db.fetchall(
        f"""SELECT serial_base, MAX(serial) AS serial, MAX(completed_at) AS last_soap,
                   MAX(CASE WHEN outcome = 'transfer' THEN completed_at END) AS last_transfer
            FROM transfers WHERE kind = 'SOAP' AND {where}
            GROUP BY serial_base ORDER BY last_soap DESC""",
        params,
    ) or []


def _transfer_ready(wait: dict) -> datetime | None:
    return wait["last_transfer"] + timedelta(days=SYSTEM_TRANSFER_DAYS) if wait["last_transfer"] else None


def still_waiting(wait: dict) -> bool:
    """Whether a console from transfer_waits can't system transfer yet."""
    ready = _transfer_ready(wait)
    return ready is not None and ready > now()


def wait_text(wait: dict) -> str:
    """When a console from transfer_waits can system transfer, in the reader's own time zone."""
    if not still_waiting(wait):
        return "✅ Can system transfer now"
    at = int(_transfer_ready(wait).replace(tzinfo=timezone.utc).timestamp())
    return f"⏳ Can system transfer <t:{at}:R>, on <t:{at}:f>"


# ---------- serial restrictions ----------

@quiet
async def active_serial_restriction(serial: str | None) -> dict | None:
    """The restriction on this serial, if it has one that hasn't been lifted."""
    base = serial_base(serial)
    if not base:
        return None
    return await db.fetchone(
        """SELECT * FROM serial_restrictions WHERE serial_base = %s AND ended_at IS NULL
           ORDER BY created_at DESC LIMIT 1""",
        (base,),
    )


async def serial_requests(serial: str) -> list[dict]:
    """Every channel opened with this serial, entered by the helpee or read from their essential.exefs, newest
    first, whether or not it was ever SOAPed."""
    base = serial_base(serial)
    if not base:
        return []
    rows = await db.fetchall(
        """SELECT channel_id, user_id, kind, status, serial, exefs_serial, created_at, completed_at FROM channels
           WHERE user_id IS NOT NULL AND (serial LIKE %s OR exefs_serial LIKE %s) ORDER BY created_at DESC""",
        (base + "%", base + "%"),
    ) or []
    # LIKE also finds longer serials that start the same way, so keep only real matches
    return [r for r in rows if base in (serial_base(r["serial"]), serial_base(r["exefs_serial"]))]


@quiet
async def serial_report(serial: str) -> dict | None:
    """Everything recorded about a serial, for .lookup: its transfers (newest first), restrictions and the
    channels opened with it."""
    base = serial_base(serial)
    transfers = await db.fetchall(
        """SELECT kind, outcome, method, user_id, soaper_id, completed_at FROM transfers
           WHERE serial_base = %s ORDER BY completed_at DESC""",
        (base,),
    )
    restrictions = await db.fetchall(
        "SELECT * FROM serial_restrictions WHERE serial_base = %s ORDER BY created_at DESC LIMIT 10", (base,)
    )
    return {"transfers": transfers, "restrictions": restrictions, "requests": await serial_requests(serial)}


@quiet
async def set_serial_restriction_reason(serial: str, reason: str) -> dict | bool:
    """Set the reason on a serial's active restriction. The restriction as it was before, or False if it has none."""
    row = await db.fetchone(
        "SELECT * FROM serial_restrictions WHERE serial_base = %s AND ended_at IS NULL ORDER BY created_at DESC LIMIT 1",
        (serial_base(serial),),
    )
    if not row:
        return False
    await db.execute("UPDATE serial_restrictions SET reason = %s WHERE id = %s", (reason[:512], row["id"]))
    return row


@quiet
async def add_serial_restriction(serial: str, *, moderator_id: int, reason: str | None) -> bool:
    """Restrict a serial. False if it's already restricted."""
    if await active_serial_restriction(serial):
        return False
    await db.insert(
        """INSERT INTO serial_restrictions (serial_base, serial, moderator_id, reason, created_at)
           VALUES (%s, %s, %s, %s, %s)""",
        (serial_base(serial), serial, moderator_id, (reason or None) and reason[:512], now()),
    )
    return True


@quiet
async def end_serial_restriction(serial: str, *, ended_by: int) -> bool:
    """Lift a serial's restriction. False if it wasn't restricted."""
    changed = await db.execute(
        "UPDATE serial_restrictions SET ended_at = %s, ended_by = %s WHERE serial_base = %s AND ended_at IS NULL",
        (now(), ended_by, serial_base(serial)),
    )
    return bool(changed)


# ---------- restrictions ----------

def has_expired(restriction: dict | None) -> bool:
    """A restriction past its end time that the expiry loop (once a minute) hasn't ended yet."""
    expires = restriction.get("expires_at") if restriction else None
    return expires is not None and expires <= now()


@quiet
async def active_restriction(user_id: int) -> dict | None:
    return await db.fetchone(
        "SELECT * FROM restrictions WHERE user_id = %s AND ended_at IS NULL ORDER BY created_at DESC LIMIT 1",
        (user_id,),
    )


@quiet
async def sync_user_restriction(user_id: int):
    """Copy the user's current restriction onto their users row."""
    active = await active_restriction(user_id)
    if active is None:
        kind, until = "none", None
    else:
        kind, until = ("temporary", active["expires_at"]) if active["expires_at"] else ("permanent", None)
    await db.execute(
        "UPDATE users SET restriction = %s, restricted_until = %s WHERE user_id = %s", (kind, until, user_id)
    )


@quiet
async def set_restriction_reason(user_id: int, reason: str) -> dict | bool:
    """Set the reason on a user's active restriction. The restriction as it was before, or False if they have none."""
    row = await db.fetchone(
        "SELECT * FROM restrictions WHERE user_id = %s AND ended_at IS NULL ORDER BY created_at DESC LIMIT 1",
        (user_id,),
    )
    if not row:
        return False
    await db.execute("UPDATE restrictions SET reason = %s WHERE id = %s", (reason[:512], row["id"]))
    return row


@quiet
async def add_restriction(
    user,
    *,
    moderator_id: int | None,
    reason: str | None,
    expires_at: datetime | None,
    created_at: datetime | None = None,
    source: str = "live",
    message_id: int | None = None,
    end_reason_for_old: str = "replaced",
) -> int | None:
    """Start a restriction (ending any current one). expires_at None means permanent."""
    if isinstance(user, int):
        await save_placeholder_user(user)
        user_id = user
    else:
        await save_user(user)
        user_id = user.id
    created_at = utc(created_at) or now()
    await db.execute(
        """UPDATE restrictions SET ended_at = %s, ended_by = %s, end_reason = %s
           WHERE user_id = %s AND ended_at IS NULL""",
        (created_at, moderator_id, end_reason_for_old, user_id),
    )
    new_id = await db.insert(
        """INSERT IGNORE INTO restrictions (user_id, moderator_id, reason, created_at, expires_at, source, message_id)
           VALUES (%s, %s, %s, %s, %s, %s, %s)""",
        (user_id, moderator_id, (reason or None) and reason[:512], created_at, utc(expires_at), source, message_id),
    )
    await sync_user_restriction(user_id)
    return new_id


# Called with (restriction row, ended_by, end_reason) when a restriction really ends, see TrackingCog
restriction_end_listeners: list = []
LISTENED_END_REASONS = ("expired", "unrestricted", "role removed")  # not "replaced" or "role could not be added"


@quiet
async def end_restriction(user_id: int, *, ended_by: int | None, end_reason: str, ended_at: datetime | None = None) -> bool:
    active = await active_restriction(user_id)
    changed = await db.execute(
        """UPDATE restrictions SET ended_at = %s, ended_by = %s, end_reason = %s
           WHERE user_id = %s AND ended_at IS NULL""",
        (utc(ended_at) or now(), ended_by, end_reason, user_id),
    )
    await sync_user_restriction(user_id)
    if changed and active and end_reason in LISTENED_END_REASONS:
        for listener in restriction_end_listeners:
            asyncio.create_task(listener(active, ended_by, end_reason))
    return bool(changed)


@quiet
async def count_restricted_attempt(user_id: int, kind: str):
    """Add one blocked SOAP or NNID attempt to the user's active restriction."""
    column = "soap_attempts" if kind == "SOAP" else "nnid_attempts"
    await db.execute(
        f"UPDATE restrictions SET {column} = {column} + 1 WHERE user_id = %s AND ended_at IS NULL", (user_id,)
    )
    await db.execute(
        "INSERT INTO blocked_attempts (user_id, kind, attempted_at) VALUES (%s, %s, %s)", (user_id, kind, now())
    )


ALT_WINDOW_BEFORE = timedelta(minutes=30)  # an alt made just before the main account tried still counts
ALT_WINDOW_AFTER = timedelta(hours=6)


@quiet
async def possible_alt_of(member, recent_only: bool = True) -> dict | None:
    """A restricted user blocked from opening a channel shortly before this member's Discord account was made or
    they joined the server, so this could be their alt. The closest one: {user_id, attempted_at, what, gap}.
    recent_only looks at the last 7 days of blocked attempts, for soap-queue. Without it, the attempts around
    whenever the account was made or joined are checked, however long ago, for .helpee."""
    times = [
        (what, at)
        for what, at in (("created", getattr(member, "created_at", None)), ("joined", getattr(member, "joined_at", None)))
        if at is not None
    ]
    if recent_only:
        where, params = "attempted_at > UTC_TIMESTAMP() - INTERVAL 7 DAY", []
    elif times:
        where = "(" + " OR ".join(["attempted_at BETWEEN %s AND %s"] * len(times)) + ")"
        params = [d for _, at in times for d in (utc(at - ALT_WINDOW_AFTER), utc(at + ALT_WINDOW_BEFORE))]
    else:
        return None
    rows = await db.fetchall(
        f"SELECT user_id, attempted_at FROM blocked_attempts WHERE {where} AND user_id != %s",
        (*params, member.id),
    ) or []
    best = None
    for what, at in times:
        for row in rows:
            attempted = row["attempted_at"].replace(tzinfo=timezone.utc)
            gap = at - attempted
            if -ALT_WINDOW_BEFORE <= gap <= ALT_WINDOW_AFTER and (best is None or abs(gap) < abs(best["gap"])):
                best = {"user_id": row["user_id"], "attempted_at": attempted, "what": what, "gap": gap}
    return best


def _gap_text(gap: timedelta) -> str:
    minutes = round(abs(gap).total_seconds() / 60)
    if minutes < 60:
        amount = f"{minutes} minute{'s' if minutes != 1 else ''}"
    else:
        hours = round(minutes / 60)
        amount = f"{hours} hour{'s' if hours != 1 else ''}"
    return f"{amount} {'after' if gap >= timedelta(0) else 'before'}"


def possible_alt_text(alt: dict) -> str:
    """possible_alt_of as one line, for soap-queue and .helpee."""
    what = "Their Discord account was made" if alt["what"] == "created" else "They joined the server"
    at = int(alt["attempted_at"].timestamp())
    return (
        f"⚠️ {what} {_gap_text(alt['gap'])} <@{alt['user_id']}> was blocked from opening a channel "
        f"because they're restricted (<t:{at}:f>)"
    )


@quiet
async def expired_restrictions() -> list[dict]:
    return await db.fetchall(
        """SELECT * FROM restrictions
           WHERE ended_at IS NULL AND expires_at IS NOT NULL AND expires_at <= UTC_TIMESTAMP()"""
    ) or []


# ---------- channels ----------

def channel_kind(channel: discord.abc.GuildChannel) -> str | None:
    name = re.sub(r"-cya$", "", channel.name)
    category_id = channel.category.id if channel.category else None
    if name.endswith(NNID_CHANNEL_SUFFIX) or category_id == NNID_CHANNEL_CATEGORY_ID:
        return "NNID"
    if name.endswith(SOAP_CHANNEL_SUFFIX) or category_id in (SOAP_CHANNEL_CATEGORY_ID, MANUAL_SOAP_CATEGORY_ID):
        return "SOAP"
    return None


_background: set[asyncio.Task] = set()  # keeps background writes alive until they finish


def in_background(coro):
    """Run a write without waiting for it, keeping it alive until it finishes."""
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


def is_tracked_channel(channel) -> bool:
    """A helpee's SOAP/NNID channel: in one of the SOAP/NNID/archive categories, with a known helpee."""
    return (
        isinstance(channel, discord.TextChannel)
        and channel.category is not None
        and channel.category.id in CHANNEL_CATEGORIES
        and channel_state.helpee_id(channel) is not None
        and channel_kind(channel) is not None
    )


async def set_channel_helpee(channel: discord.TextChannel, user_id: int):
    """Save who a new SOAP/NNID channel is for, so it never has to be read back from the topic.
    It's known straight away, and written to the database in the background so opening the channel never waits."""
    channel_state.remember(channel.id, user_id)
    in_background(sync_channel(channel))


@quiet
async def sync_channel(channel: discord.TextChannel):
    """Save a SOAP/NNID channel's current state: who it's for, open/manual/archived, and archive times."""
    if not is_tracked_channel(channel):
        return
    category_id = channel.category.id
    status = {TEMP_ARCHIVE_CATEGORY_ID: "archived", MANUAL_SOAP_CATEGORY_ID: "manual"}.get(category_id, "open")
    await channel_state.ensure_loaded()
    delete_at = archived_at = None
    if status == "archived":
        deletion = channel_state.deletion_time(channel)
        channel_state.adopt_deletion_time(channel.id, deletion)  # a timer only in the topic, from before the database had it
        delete_at, archived_at = utc(deletion), utc(channel_state.archived_at(channel))
    else:
        channel_state.cancel_deletion_timer(channel.id)  # moved out of the archive
    user_id = channel_state.helpee_id(channel)
    from helpee import case_notes

    notes = case_notes(channel)
    channel_state.adopt_case_notes(channel.id, notes)  # notes only in the topic, from before the database had them
    await db.execute(
        """INSERT INTO channels (channel_id, user_id, kind, name, status, case_notes, case_setup_complete,
               keep_open, created_at, archived_at, delete_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
           ON DUPLICATE KEY UPDATE user_id = COALESCE(user_id, VALUES(user_id)), kind = VALUES(kind), name = VALUES(name),
               status = VALUES(status), case_notes = COALESCE(VALUES(case_notes), case_notes),
               case_setup_complete = VALUES(case_setup_complete), keep_open = keep_open OR VALUES(keep_open),
               archived_at = CASE WHEN VALUES(status) = 'archived'
                   THEN COALESCE(VALUES(archived_at), archived_at, UTC_TIMESTAMP()) ELSE NULL END,
               delete_at = CASE WHEN VALUES(status) = 'archived' THEN COALESCE(VALUES(delete_at), delete_at) ELSE NULL END,
               deleted_at = NULL""",
        (channel.id, user_id, channel_kind(channel), channel.name[:100], status, "\n".join(notes) or None,
         channel_state.setup_complete(channel.id), status == "manual", utc(channel.created_at), archived_at, delete_at),
    )
    if not channel_state.known(channel.id):
        channel_state.remember(channel.id, user_id)  # a channel from before the database knew it


async def kept_open_channels() -> set[int]:
    """Channels that were ever in the manual category, so the inactivity timer leaves them alone.
    Raises if the database can't be read, so nothing gets closed on a guess."""
    if not db.enabled():
        return set()
    rows = await db.fetchall("SELECT channel_id FROM channels WHERE keep_open = 1 AND status != 'deleted'")
    return {row["channel_id"] for row in rows}


@quiet
async def update_channel(channel: discord.TextChannel, **fields):
    """Set fields on a channel's row (saving the channel first if it isn't there yet)."""
    if not is_tracked_channel(channel) or not fields:
        return
    await sync_channel(channel)
    columns = ", ".join(f"{k} = %s" for k in fields)
    await db.execute(
        f"UPDATE channels SET {columns} WHERE channel_id = %s",
        tuple(utc(v) if isinstance(v, datetime) else v for v in fields.values()) + (channel.id,),
    )


@quiet
async def channel_deleted(channel_id: int):
    channel_state.forget(channel_id)
    await db.execute(
        "UPDATE channels SET status = 'deleted', deleted_at = UTC_TIMESTAMP() WHERE channel_id = %s AND status <> 'deleted'",
        (channel_id,),
    )


@quiet
async def sync_all_channels(guilds: list[discord.Guild]):
    """Bring the channels table in line with Discord: save every SOAP/NNID channel and mark missing ones deleted.
    Takes every server the bot is in, so one server's channels aren't marked deleted while syncing another."""
    await channel_state.load()
    from helpee import import_old_notes_file

    import_old_notes_file()
    existing = set()
    for guild in guilds:
        for channel in guild.text_channels:
            existing.add(channel.id)
            if is_tracked_channel(channel):
                await sync_channel(channel)
    rows = await db.fetchall("SELECT channel_id FROM channels WHERE status <> 'deleted'") or []
    for row in rows:
        if row["channel_id"] not in existing:
            await channel_deleted(row["channel_id"])


async def unused_pair_code() -> str:
    """A 4 digit Bluehax Transporter pair code that no open channel, and nothing in the last week, is using.
    Two channels sharing one would send one helpee's essential.exefs to the other."""
    import random

    taken = set()
    if db.enabled():
        try:
            rows = await asyncio.wait_for(
                db.fetchall(
                    """SELECT pair_code FROM channels WHERE pair_code IS NOT NULL
                       AND (status IN ('open', 'manual') OR pair_code_at > UTC_TIMESTAMP() - INTERVAL 7 DAY)"""
                ),
                timeout=3,
            )
            taken = {r["pair_code"] for r in rows}
        except Exception as e:
            print(f"Could not check pair codes in use: {e!r}")
    free = [f"{n:04d}" for n in range(10000) if f"{n:04d}" not in taken]
    return random.choice(free or [f"{random.randint(0, 9999):04d}"])


async def channel_pair_code(channel_id: int) -> str | None:
    """The pair code an open channel already has, so running .nocomputer again doesn't break one in use.
    None if it's been given to another channel since, which can happen when an old channel is reopened."""
    if not db.enabled():
        return None
    try:
        row = await asyncio.wait_for(
            db.fetchone(
                """SELECT pair_code FROM channels c WHERE channel_id = %s AND NOT EXISTS (
                       SELECT 1 FROM channels o WHERE o.pair_code = c.pair_code AND o.channel_id <> c.channel_id
                       AND o.pair_code_at >= c.pair_code_at)""",
                (channel_id,),
            ),
            timeout=3,
        )
    except Exception as e:
        print(f"Could not check the channel's pair code: {e!r}")
        return None
    return row["pair_code"] if row else None


# ---------- soap-queue ----------

@quiet
async def helpee_history(user_id: int, serial: str | None) -> dict | None:
    """What soap-queue shows about a helpee: past transfers, serial reuse and restrictions."""
    counts = await db.fetchone(
        """SELECT SUM(kind = 'SOAP') AS soaps, SUM(kind = 'NNID') AS nnids,
                  SUM(kind = 'SOAP' AND completed_at > UTC_TIMESTAMP() - INTERVAL 7 DAY) AS soaps_week,
                  SUM(kind = 'SOAP' AND completed_at > UTC_TIMESTAMP() - INTERVAL 30 DAY) AS soaps_month
           FROM transfers WHERE user_id = %s""",
        (user_id,),
    )
    last = await db.fetchone(
        """SELECT completed_at, serial, outcome, method, soaper_id FROM transfers
           WHERE user_id = %s AND kind = 'SOAP' ORDER BY completed_at DESC LIMIT 1""",
        (user_id,),
    )
    serial_rows = []
    if serial:
        serial_rows = await db.fetchall(
            """SELECT user_id, completed_at FROM transfers
               WHERE kind = 'SOAP' AND serial_base = %s ORDER BY completed_at DESC""",
            (serial_base(serial),),
        ) or []
    # Other people who opened a channel with this serial but never got it SOAPed (the ones who did are above)
    soaped_for = {r["user_id"] for r in serial_rows}
    requested = {}
    for r in (await serial_requests(serial) if serial else []):
        if r["user_id"] != user_id and r["user_id"] not in soaped_for:
            requested.setdefault(r["user_id"], r)
    restrictions = await db.fetchone(
        """SELECT COUNT(*) AS n, SUM(ended_at IS NULL) AS active, MAX(created_at) AS last FROM restrictions WHERE user_id = %s""",
        (user_id,),
    )
    return {
        "soaps": int(counts["soaps"] or 0) if counts else 0,
        "nnids": int(counts["nnids"] or 0) if counts else 0,
        "soaps_week": int(counts["soaps_week"] or 0) if counts else 0,
        "soaps_month": int(counts["soaps_month"] or 0) if counts else 0,
        "last": last,
        "serial_mine": [r for r in serial_rows if r["user_id"] == user_id],
        "serial_others": [r for r in serial_rows if r["user_id"] != user_id],
        "serial_requested_others": list(requested.values()),
        "restrictions": int(restrictions["n"] or 0) if restrictions else 0,
        "restricted_now": bool(restrictions and restrictions["active"]),
        "last_restricted": restrictions["last"] if restrictions else None,
    }


# ---------- consoles ----------

@quiet
async def record_console(
    fingerprint: str, user_id: int, channel_id: int, serial: str | None, at: datetime | None = None, only_new: bool = False
):
    """Note that this helpee uploaded an essential.exefs from this console (exefs.console_fingerprint) in this channel.
    only_new leaves a sighting that's already recorded as it is, for filling in files uploaded before this existed."""
    serial = (serial or "").strip().upper()[:16]
    at = at or now()
    await db.execute(
        """INSERT INTO consoles (fingerprint, user_id, channel_id, serial_base, serial, first_seen, last_seen)
           VALUES (%s, %s, %s, %s, %s, %s, %s) """
        + ("ON DUPLICATE KEY UPDATE fingerprint = fingerprint" if only_new
           else "ON DUPLICATE KEY UPDATE serial = VALUES(serial), last_seen = VALUES(last_seen)"),
        (fingerprint, user_id, channel_id, serial_base(serial) or "", serial, at, at),
    )



@quiet
async def console_history(fingerprint: str, user_id: int, serial: str | None) -> dict | None:
    """Who else this console was uploaded by, and which other serials it was seen with, for soap-queue.
    others: [{user_id, serial, last_seen, restricted}] newest first, one per person.
    other_serials: [{serial, restricted}] for every serial on this console other than this one."""
    rows = await db.fetchall(
        """SELECT cs.user_id, cs.serial, cs.serial_base, cs.last_seen, u.restriction
           FROM consoles cs LEFT JOIN users u ON u.user_id = cs.user_id
           WHERE cs.fingerprint = %s ORDER BY cs.last_seen DESC""",
        (fingerprint,),
    )
    base = serial_base(serial) or ""
    others, serials = {}, {}
    for r in rows:
        if r["user_id"] != user_id and r["user_id"] not in others:
            others[r["user_id"]] = {
                "user_id": r["user_id"],
                "serial": r["serial"],
                "last_seen": r["last_seen"],
                "restricted": (r["restriction"] or "none") != "none",
            }
        if r["serial_base"] and r["serial_base"] != base:
            serials.setdefault(r["serial_base"], r["serial"])
    restricted = set()
    if serials:
        marks = ", ".join(["%s"] * len(serials))
        restricted = {
            r["serial_base"]
            for r in await db.fetchall(
                f"SELECT serial_base FROM serial_restrictions WHERE ended_at IS NULL AND serial_base IN ({marks})",
                tuple(serials),
            )
        }
    return {
        "others": list(others.values()),
        "other_serials": [{"serial": serials[b], "restricted": b in restricted} for b in serials],
    }


CONSOLE_LOOKUP_LIMIT = 10  # consoles one lookup returns at most


@quiet
async def console_lookup(
    *, user_ids: tuple[int, ...] = (), serial: str | None = None, prefix: str | None = None, channel_ids: tuple[int, ...] = ()
) -> list[dict] | None:
    """Every console matching any of: uploaded by one of these users, seen with this serial, a fingerprint
    starting with this prefix, or uploaded in one of these channels. Each one comes with all its sightings,
    so other people who used it show up too: [{fingerprint, sightings: [...]}], most recently seen first."""
    where, params = [], []
    if user_ids:
        where.append(f"user_id IN ({', '.join(['%s'] * len(user_ids))})")
        params += user_ids
    if channel_ids:
        where.append(f"channel_id IN ({', '.join(['%s'] * len(channel_ids))})")
        params += channel_ids
    if serial_base(serial):
        where.append("serial_base = %s")
        params.append(serial_base(serial))
    if prefix:
        where.append("fingerprint LIKE %s")
        params.append(prefix.lower() + "%")
    if not where:
        return []
    found = await db.fetchall(
        f"""SELECT fingerprint, MAX(last_seen) AS seen FROM consoles WHERE {' OR '.join(where)}
            GROUP BY fingerprint ORDER BY seen DESC LIMIT {CONSOLE_LOOKUP_LIMIT}""",
        tuple(params),
    )
    if not found:
        return []
    fingerprints = [r["fingerprint"] for r in found]
    rows = await db.fetchall(
        f"""SELECT cs.*, u.username, u.restriction FROM consoles cs
            LEFT JOIN users u ON u.user_id = cs.user_id
            WHERE cs.fingerprint IN ({', '.join(['%s'] * len(fingerprints))}) ORDER BY cs.last_seen DESC""",
        tuple(fingerprints),
    )
    consoles = {fp: {"fingerprint": fp, "sightings": []} for fp in fingerprints}
    for r in rows:
        r["restricted"] = (r["restriction"] or "none") != "none"
        consoles[r["fingerprint"]]["sightings"].append(r)
    return list(consoles.values())


def console_summary(console: dict, *, for_user: int | None = None, for_serial: str | None = None) -> str:
    """One line about a console from console_lookup for .helpee and .lookup: its ID, then who else
    used it and which other serials it had, leaving out the user or serial being looked up."""
    from exefs import console_id

    people = []
    for r in console["sightings"]:
        if r["user_id"] != for_user and r["user_id"] not in people:
            people.append(r["user_id"])
    serials = []
    for r in console["sightings"]:
        if r["serial_base"] and r["serial_base"] != serial_base(for_serial) and r["serial"] not in serials:
            serials.append(r["serial"])
    restricted = {r["user_id"] for r in console["sightings"] if r["restricted"]}
    bits = [f"`{console_id(console['fingerprint'])}`"]
    if people:
        names = ", ".join(f"<@{u}>" + (" ⛔" if u in restricted else "") for u in people[:5])
        warn = for_user is not None or len(people) > 1
        bits.append(("⚠️ " if warn else "") + ("also uploaded by " if for_user else "uploaded by ") + names)
    if serials and for_serial:
        bits.append("⚠️ also seen with " + ", ".join(f"`{s}`" for s in serials[:3]))
    elif len(serials) > 1:
        bits.append("⚠️ seen with " + ", ".join(f"`{s}`" for s in serials[:3]))
    return " · ".join(bits)

# ---------- error reports ----------

@quiet
async def record_error_report(code: str, known: bool, user_id: int, channel):
    """Note an error code a helpee reported, for .stats and for spotting codes that need an entry."""
    await db.execute(
        """INSERT INTO error_reports (code, known, user_id, channel_id, kind, reported_at)
           VALUES (%s, %s, %s, %s, %s, %s)""",
        (code[:8], int(known), user_id, getattr(channel, "id", None), channel_kind(channel) if channel else None, now()),
    )


# ---------- refusing restricted users ----------

BLOCKED_FOOTER = "Think this is a mistake? Ask in #soap-help."

async def restriction_for(user) -> dict | None:
    """The user's restriction if they're restricted (by the role, or an active one in the database), else None."""
    import constants

    try:
        # A button has 3 seconds to answer, so don't wait long on the database; the role still counts
        active = await asyncio.wait_for(active_restriction(user.id), timeout=2)
    except asyncio.TimeoutError:
        active = None
    if has_expired(active):
        return None  # it's over; the expiry loop takes the role off within a minute
    if active:
        return active
    role_id = getattr(constants, "RESTRICTED_ROLE_ID", None)
    role = user.guild.get_role(role_id) if role_id and isinstance(user, discord.Member) else None
    if role is not None and role in user.roles:
        return {"expires_at": None, "reason": None, "moderator_id": None, "created_at": None}
    return None


def restricted_text(kind: str, restriction: dict) -> str:
    """What the helpee is told when they're restricted. kind is SOAP or NNID."""
    if restriction.get("expires_at"):
        ends = int(restriction["expires_at"].replace(tzinfo=timezone.utc).timestamp())
        length = f"This restriction ends <t:{ends}:f> (<t:{ends}:R>)."
    else:
        length = "This restriction has no end date."
    return (
        f"You can't request a new {kind} transfer. {length}\n\n"
        f"You can still get help with past {kind} transfers in #soap-help."
    )


def restricted_embed(kind: str, restriction: dict) -> discord.Embed:
    embed = discord.Embed(
        title="⛔ You Can't Request Transfers Right Now",
        description=restricted_text(kind, restriction),
        color=discord.Color.red(),
    )
    embed.set_footer(text=BLOCKED_FOOTER)
    return embed


async def log_restricted_attempt(guild: discord.Guild, user, kind: str, how: str, restriction: dict, by=None):
    """Tell Staff a restricted user tried to get a SOAP/NNID channel opened."""
    import constants

    if by is None or by.id == user.id:
        await count_restricted_attempt(user.id, kind)  # Staff trying .createsoap for them doesn't count

    log_id = getattr(constants, "BAN_LOG_ID", None) or getattr(constants, "SOAP_LOG_ID", None)
    log = guild.get_channel(log_id) if log_id else None
    if log is None:
        return
    embed = discord.Embed(
        title=f"⛔ Restricted User Tried to Open a {kind} Channel",
        description=f"{user.mention} {user.name}",
        color=discord.Color.red(),
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_thumbnail(url=user.display_avatar.url)
    embed.add_field(name="How", value=how, inline=False)
    if by is not None and by.id != user.id:
        embed.add_field(name="Tried by", value=f"{by.mention} {by.name}", inline=False)
    if restriction.get("expires_at"):
        ends = int(restriction["expires_at"].replace(tzinfo=timezone.utc).timestamp())
        embed.add_field(name="Restriction", value=f"Temporary, ends <t:{ends}:f> (<t:{ends}:R>)", inline=False)
    else:
        embed.add_field(name="Restriction", value="Permanent", inline=False)
    if restriction.get("moderator_id"):
        embed.add_field(name="Restricted by", value=f"<@{restriction['moderator_id']}>", inline=True)
    if restriction.get("created_at"):
        since = int(restriction["created_at"].replace(tzinfo=timezone.utc).timestamp())
        embed.add_field(name="Restricted", value=f"<t:{since}:f>", inline=True)
    if restriction.get("reason"):
        embed.add_field(name="Reason", value=restriction["reason"][:1024], inline=False)
    embed.set_footer(text=f"ID: {user.id}")
    try:
        await log.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException as e:
        print(f"Could not log a restricted user's channel attempt: {e}")


async def log_restricted_nnid_serial(channel: discord.TextChannel, user, which: str, serials: set[str]):
    """Tell Staff a console in an NNID transfer has a restricted serial. Nothing is shown in the channel, where the
    helpee would see it. which is target or source."""
    import constants

    log_id = getattr(constants, "BAN_LOG_ID", None) or getattr(constants, "SOAP_LOG_ID", None)
    log = channel.guild.get_channel(log_id) if log_id else None
    seen = set()
    for serial in sorted(serials):
        restriction = await active_serial_restriction(serial)
        if not restriction or log is None or serial_base(serial) in seen:
            continue
        seen.add(serial_base(serial))
        embed = discord.Embed(
            title="⛔ Restricted Serial in an NNID Channel",
            description=f"{user.mention} uploaded their **{which}** console's file in {channel.mention}.",
            color=discord.Color.red(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(name="Serial Number", value=f"`{serial}`", inline=True)
        if restriction.get("moderator_id"):
            embed.add_field(name="Restricted by", value=f"<@{restriction['moderator_id']}>", inline=True)
        embed.add_field(name="Reason", value=(restriction.get("reason") or "No reason given")[:1024], inline=False)
        embed.set_footer(text="The helpee hasn't been told")
        try:
            await log.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as e:
            print(f"Could not log a restricted serial in #{channel.name}: {e}")


# ---------- SOAP limits ----------

# Each limit is a rolling window, e.g. week is any 7 days in a row
LIMIT_PERIODS = {"day": 1, "week": 7, "month": 30, "year": 365}


@quiet
async def soap_limits() -> dict[str, int]:
    """The limits Staff have set, as period -> most SOAPs allowed in it."""
    rows = await db.fetchall("SELECT period, max_soaps FROM soap_limits")
    return {r["period"]: int(r["max_soaps"]) for r in rows}


@quiet
async def set_soap_limit(period: str, max_soaps: int | None, by_id: int | None) -> bool:
    """Set a limit, or remove it when max_soaps is None. period None with max_soaps None removes them all."""
    if max_soaps is None:
        if period is None:
            await db.execute("DELETE FROM soap_limits")
        else:
            await db.execute("DELETE FROM soap_limits WHERE period = %s", (period,))
    else:
        await db.execute(
            """INSERT INTO soap_limits (period, max_soaps, set_by) VALUES (%s, %s, %s)
               ON DUPLICATE KEY UPDATE max_soaps = VALUES(max_soaps), set_by = VALUES(set_by)""",
            (period, max_soaps, by_id),
        )
    return True


@quiet
async def _soap_limit_hit(user_id: int) -> dict | None:
    limits = await soap_limits()
    if not limits:
        return None
    current = now()
    longest = max(LIMIT_PERIODS[p] for p in limits)
    rows = await db.fetchall(
        """SELECT completed_at FROM transfers
           WHERE user_id = %s AND kind = 'SOAP' AND completed_at >= %s
             AND COALESCE(eshop_works, 1) = 1
           ORDER BY completed_at DESC""",
        (user_id, current - timedelta(days=longest)),
    )
    times = [r["completed_at"] for r in rows]  # newest first
    hit = None
    for period, most in limits.items():
        window = timedelta(days=LIMIT_PERIODS[period])
        inside = [t for t in times if t >= current - window]
        if len(inside) >= most:
            # Another is allowed once the oldest of the newest `most` SOAPs leaves the window
            until = inside[most - 1] + window
            if hit is None or until > hit["until"]:
                hit = {"period": period, "max": most, "count": len(inside), "until": until}
    return hit


async def soap_limit_for(user) -> dict | None:
    """The limit the user has hit, or None. Like restriction_for, it gives up after 2 seconds and lets them through."""
    try:
        return await asyncio.wait_for(_soap_limit_hit(user.id), timeout=2)
    except asyncio.TimeoutError:
        return None


def limit_text(limit: dict) -> str:
    most, period = limit["max"], limit["period"]
    until = int(limit["until"].replace(tzinfo=timezone.utc).timestamp())
    per = "30 days" if period == "month" else period
    return (
        f"You can only receive {most} SOAP transfer{'s' if most != 1 else ''} per {per}. "
        f"You can request another one <t:{until}:f> (<t:{until}:R>)."
    )


def limit_embed(limit: dict) -> discord.Embed:
    embed = discord.Embed(
        title="⏳ SOAP Limit Reached",
        description=limit_text(limit),
        color=discord.Color.orange(),
    )
    embed.set_footer(text=BLOCKED_FOOTER)
    return embed


async def log_limit_hit(guild: discord.Guild, user, how: str, limit: dict):
    """Tell Staff someone hit the SOAP limit."""
    import constants

    log_id = getattr(constants, "SOAP_LOG_ID", None)
    log = guild.get_channel(log_id) if log_id else None
    if log is None:
        return
    until = int(limit["until"].replace(tzinfo=timezone.utc).timestamp())
    per = "30 days" if limit["period"] == "month" else limit["period"]
    embed = discord.Embed(
        title="⏳ SOAP Limit Reached",
        description=f"{user.mention} {user.name}",
        color=discord.Color.orange(),
        timestamp=datetime.now(timezone.utc),
    )
    embed.add_field(name="How", value=how, inline=False)
    embed.add_field(name="Limit", value=f"{limit['max']} per {per}", inline=True)
    embed.add_field(name="SOAPs in That Time", value=str(limit["count"]), inline=True)
    embed.add_field(name="Can Request Again", value=f"<t:{until}:f> (<t:{until}:R>)", inline=False)
    embed.set_footer(text=f"ID: {user.id}")
    try:
        await log.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException as e:
        print(f"Could not log a SOAP limit hit: {e}")
