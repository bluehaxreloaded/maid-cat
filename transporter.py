"""Picks up essential.exefs files sent with Bluehax Transporter and hands them to the SOAP channel they're for.

Transporter's server saves each upload as essential_<pair code>.exefs, and .nocomputer gives every channel its own
pair code. Set TRANSPORTER_DIR in constants.py to the folder it saves them in to turn this on.
Files are only ever read here, so Transporter's admin page keeps working the same.
"""

import asyncio
import os
import re
import stat
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

import discord
from discord.ext import commands, tasks

import constants
import db
import records
from exefs import MAX_ESSENTIAL_SIZE
from soap_automation import receive_from_transporter

CHECK_SECONDS = 5
SETTLE_SECONDS = 3  # a file changed more recently than this could still be being written
UPLOAD_RE = re.compile(r"essential_(\d{4})\.exefs")


def folder() -> Path | None:
    path = getattr(constants, "TRANSPORTER_DIR", None)
    return Path(path).expanduser() if path else None


def enabled() -> bool:
    return folder() is not None and db.enabled()


def finished_uploads(path: Path, now: float) -> dict[str, int]:
    """Pair code -> when its file was uploaded (unix time), for every upload that's done being written."""
    uploads = {}
    for entry in os.scandir(path):
        match = UPLOAD_RE.fullmatch(entry.name)
        if not match or not entry.is_file(follow_symlinks=False):
            continue
        try:
            changed = entry.stat(follow_symlinks=False).st_mtime
        except FileNotFoundError:
            continue  # deleted from the admin page just now
        if now - changed >= SETTLE_SECONDS:
            uploads[match.group(1)] = int(changed)
    return uploads


def read_upload(path: Path, code: str) -> bytes:
    """The upload for a pair code. One byte past the limit is read, so a file that's too big is still rejected."""
    fd = os.open(path / f"essential_{code}.exefs", os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("not a regular file")
        return f.read(MAX_ESSENTIAL_SIZE + 1)


def is_new(row: dict, uploaded: int) -> bool:
    """Whether an upload is for the channel that has its pair code now, and hasn't been picked up before.
    Codes are used again later, so a file from before the channel got its code belongs to someone else."""
    at = datetime.fromtimestamp(uploaded, timezone.utc).replace(tzinfo=None)
    if row["pair_code_at"] is None or at < row["pair_code_at"]:
        return False
    return row["transporter_at"] is None or at > row["transporter_at"]


class TransporterCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._seen: dict[str, int] = {}  # pair code -> upload time already dealt with, so the database isn't asked again
        self._failing = False

    def cog_unload(self):
        self.check.cancel()

    @commands.Cog.listener()
    async def on_ready(self):
        if enabled() and not self.check.is_running():
            self.check.start()

    @tasks.loop(seconds=CHECK_SECONDS)
    async def check(self):
        path = folder()
        try:
            uploads = await asyncio.to_thread(finished_uploads, path, time.time())
        except OSError as e:
            if not self._failing:  # once, not every few seconds
                print(f"Could not read Transporter's uploads: {e}")
            self._failing = True
            return
        self._failing = False
        for code, uploaded in uploads.items():
            if self._seen.get(code) == uploaded:
                continue
            try:
                await self._pick_up(path, code, uploaded)
            except Exception:
                print(f"Could not pick up Transporter upload {code}:")
                traceback.print_exc()
                if db.recently_down():
                    return  # try again once it's back
            self._seen[code] = uploaded
        self._seen = {code: at for code, at in self._seen.items() if code in uploads}

    async def _pick_up(self, path: Path, code: str, uploaded: int):
        await db.ensure_schema()
        row = await db.fetchone(
            """SELECT channel_id, pair_code_at, transporter_at FROM channels
               WHERE pair_code = %s AND status IN ('open', 'manual') ORDER BY pair_code_at DESC LIMIT 1""",
            (code,),
        )
        if row is None or not is_new(row, uploaded):
            return
        channel = self.bot.get_channel(row["channel_id"])
        if not isinstance(channel, discord.TextChannel):
            return
        data = await asyncio.to_thread(read_upload, path, code)
        # Saved first, so a restart partway through can't post it twice
        await db.execute(
            "UPDATE channels SET transporter_at = %s WHERE channel_id = %s",
            (datetime.fromtimestamp(uploaded, timezone.utc).replace(tzinfo=None), channel.id),
        )
        await receive_from_transporter(channel, data)


def setup(bot):
    bot.add_cog(TransporterCog(bot))
