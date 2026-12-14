"""/uploaddonor: add a console to soap-cat's donor pool. This used to be soap-cat's /uploaddonortodb.

Maidy and soap-cat share the database, so the donor goes straight into soap-cat's donors table (see soap-cat's
schema.sql). Before it goes in, its eShop is moved to the other region (USA donors to JPN, everything else to USA),
the same as soap-cat did, so it's ready for its first system transfer.
"""

import asyncio
import json
import re
import time
import warnings

import discord
from discord.ext import commands

import db
from exefs import MAX_ESSENTIAL_SIZE, InvalidEssential, read_essential
from log import log_to_soaper_log
from perms import _has_role_or_higher

# cryptography warns on every use of sect233r1, the curve the 3DS uses. soap-cat hides it the same way.
warnings.filterwarnings("ignore", message=r"SECT\d+R\d+ will be removed")
try:
    from cleaninty.exception import CleanintyExceptionBase
    from cleaninty.ctr.ninja import NinjaException, NinjaManager
    from cleaninty.ctr.simpledevice import SimpleCtrDevice
    from cleaninty.ctr.soap import helpers, ias
    from cleaninty.ctr.soap.manager import CtrSoapManager
    from cleaninty.nintendowifi.soapenvelopebase import SoapCodeError
except ImportError:  # the bot still runs without it, just without /uploaddonor
    SimpleCtrDevice = None

    class SoapCodeError(Exception):
        soaperrorcode = None

    CleanintyExceptionBase = SoapCodeError


NAME_MAX = 24  # donors.name is VARCHAR(24)
NOTE_MAX = 128  # donors.note is VARCHAR(128)
MAX_JSON_SIZE = 0x10000
DONOR_COOLDOWN = 7 * 24 * 60 * 60  # a donor can only take a system transfer once a week
# donors.status, see soap-cat's schema.sql
STATUS_READY = 0
STATUS_BROKEN = 3
STATUS_IN_USE = 5
# The eShop refused the region change because of the account on the console. Moving the account to a donor first
# clears it, then the region change works.
REGION_CHANGE_NEEDS_TRANSFER = 602
# secinfo's region byte at 0x100, for the country cleaninty puts in the json (others are left for it to pick)
SECINFO_COUNTRIES = {1: "US", 2: "GB", 6: "TW"}

_upload_lock = asyncio.Lock()


class NoDonorReady(Exception):
    pass


def json_from_essential(data: bytes) -> str:
    """The cleaninty json for a console's essential.exefs. Raises InvalidEssential if the file isn't one."""
    files = read_essential(data)
    country = SECINFO_COUNTRIES.get(files["secinfo"][0x100])
    try:
        return SimpleCtrDevice.generate_new_json(
            otp_data=files["otp"], secureinfo_data=files["secinfo"], country=country
        )
    except CleanintyExceptionBase as e:  # an OTP or secinfo cleaninty can't read, like one that isn't decrypted
        raise InvalidEssential(str(e)) from e


def valid_donor(donor_json: str) -> bool:
    """Whether a json has what a donor needs: otp, movable.sed and a region."""
    try:
        donor = json.loads(donor_json)
        return len(donor["otp"]) == 344 and len(donor["msed"]) in (384, 428) and len(donor["region"]) == 3
    except (ValueError, TypeError, KeyError):
        return False


def name_prefix(username: str) -> str:
    """The start of an automatic donor name, from the uploader's username, like blue in blue_12."""
    return re.sub(r"[^a-z0-9]", "", username.lower()) or "donor"


def next_donor_name(prefix: str, taken: list[str]) -> str:
    """The uploader's next donor name: prefix_N, one past the highest N they already have."""
    numbers = [int(m.group(1)) for name in taken if (m := re.fullmatch(re.escape(prefix) + r"_(\d+)", name))]
    number = str(max(numbers, default=0) + 1)
    return f"{prefix[: NAME_MAX - len(number) - 1]}_{number}"


def other_region(region: str) -> tuple[str, str, str]:
    """The region, country and language a donor's eShop is moved to."""
    return ("JPN", "JP", "ja") if region == "USA" else ("USA", "US", "en")


def clean_json(donor_json: str) -> str:
    """The json without its titles list, which is too big for donors.json_data and isn't needed."""
    donor = json.loads(donor_json)
    donor.pop("titles", None)
    return json.dumps(donor)


# The cleaninty calls below talk to Nintendo's servers and block, so they run in a worker thread.
# They're the same steps as soap-cat's cleaninty_abstractor.py.


def _unregister(device, soap_device) -> None:
    try:
        ias.Unregister(soap_device, ias.GetChallenge(soap_device).challenge)
        soap_device.unregister_account()
        return
    except SoapCodeError as e:
        if e.soaperrorcode != 434:
            raise
    # A virtual account link: detach it by causing an error, then unregister
    device.reboot()
    helpers.CtrSoapUseSystemApps(soap_device, helpers.SysApps.SYSTRANSFER)
    helpers.CtrSoapSessionConnect(soap_device)
    try:
        NinjaManager(soap_device, False).open_without_nna()
    except NinjaException as e:
        if e.errorcode != 3136:
            raise
    device.reboot()
    helpers.CtrSoapUseSystemApps(soap_device, helpers.SysApps.ESHOP)
    helpers.CtrSoapCheckRegister(soap_device)
    if soap_device.account_status != "U":
        ias.Unregister(soap_device, ias.GetChallenge(soap_device).challenge)
        soap_device.unregister_account()


def _region_change(donor_json: str, region: str, country: str, language: str) -> str:
    device = SimpleCtrDevice(json_string=donor_json)
    soap_device = CtrSoapManager(device, False)
    helpers.CtrSoapCheckRegister(soap_device)
    if region == soap_device.region and soap_device.account_status != "U":
        return device.serialize_json()
    device.reboot()
    if soap_device.account_status != "U":
        helpers.CtrSoapUseSystemApps(soap_device, helpers.SysApps.ESHOP)
        helpers.CtrSoapSessionConnect(soap_device)
        _unregister(device, soap_device)
        device.reboot()
    soap_device.region_change(region, country, language)
    helpers.CtrSoapUseSystemApps(soap_device, helpers.SysApps.ESHOP)
    helpers.CtrSoapSessionConnect(soap_device)
    helpers.CtrSoapCheckRegister(soap_device)
    return device.serialize_json()


def _last_moved(donor_json: str) -> int:
    """When the console's account was last moved, as a Unix time (0 if never)."""
    device = SimpleCtrDevice(json_string=donor_json)
    soap_device = CtrSoapManager(device, False)
    helpers.CtrSoapCheckRegister(soap_device)
    for attribute in ias.GetAccountAttributesByProfile(soap_device, "MOVE_ACCT").accountattributes:
        if attribute.name == "MoveAccountLastMovedDate":
            return int(attribute.value) // 1000 if attribute.value else 0
    return 0


def _move_account(source_json: str, target_json: str) -> tuple[str, str]:
    """Move the source console's account to the target (a donor from the pool), switching the target's region to
    match first if it needs it. Returns both jsons afterwards."""
    target = SimpleCtrDevice(json_string=target_json)
    helpers.CtrSoapCheckRegister(CtrSoapManager(target, False))
    source_info = json.loads(source_json)
    if json.loads(target.serialize_json())["region"] != source_info["region"]:
        target_json = _region_change(
            target.serialize_json(), source_info["region"], source_info["country"], source_info["language"]
        )
        target = SimpleCtrDevice(json_string=target_json)

    source = SimpleCtrDevice(json_string=source_json)
    soap_source = CtrSoapManager(source, False)
    soap_target = CtrSoapManager(target, False)
    helpers.CtrSoapUseSystemApps(soap_source, helpers.SysApps.SYSTRANSFER)
    helpers.CtrSoapUseSystemApps(soap_target, helpers.SysApps.SYSTRANSFER)
    helpers.CtrSoapSessionConnect(soap_source)
    helpers.CtrSoapSessionConnect(soap_target)
    source_json, target_json = source.serialize_json(), target.serialize_json()
    for dry_run in (True, False):  # check the move is allowed, then do it
        ias.MoveAccount(soap_source, soap_target.device_id, soap_target.account_id, soap_target.st_token, dry_run)
    return source_json, target_json


async def _claim_ready_donor() -> tuple[str, str]:
    """Mark the donor that's been off cooldown longest as in use and return its name and json. Only one bot can
    claim a donor: the update only goes through while it's still ready."""
    off_cooldown = int(time.time()) - DONOR_COOLDOWN
    rows = await db.fetchall(
        "SELECT name, json_data FROM donors WHERE status = %s AND last_transferred < %s "
        "ORDER BY last_transferred LIMIT 5",
        (STATUS_READY, off_cooldown),
    )
    for row in rows:
        if await db.execute(
            "UPDATE donors SET status = %s WHERE name = %s AND status = %s", (STATUS_IN_USE, row["name"], STATUS_READY)
        ):
            return row["name"], row["json_data"]
    raise NoDonorReady


async def _move_account_to_pool(source_json: str) -> tuple[str, str]:
    """Move a console's account to a donor from the pool. Returns the console's json after and the donor used.
    If it fails partway, the donor is marked broken, since its saved json may no longer match the console."""
    name, donor_json = await _claim_ready_donor()
    try:
        source_json, donor_json = await asyncio.to_thread(_move_account, source_json, donor_json)
        last_moved = await asyncio.to_thread(_last_moved, donor_json)
    except Exception:
        await db.execute("UPDATE donors SET status = %s WHERE name = %s", (STATUS_BROKEN, name))
        raise
    await db.execute(
        "UPDATE donors SET json_data = %s, last_transferred = %s, status = %s WHERE name = %s",
        (clean_json(donor_json), last_moved, STATUS_READY, name),
    )
    return source_json, name


def _is_soaper(member) -> bool:
    soaper = discord.utils.get(member.guild.roles, name="Soaper") if getattr(member, "guild", None) else None
    return soaper is not None and isinstance(member, discord.Member) and _has_role_or_higher(member, soaper)


class DonorUploadCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @discord.slash_command(name="uploaddonor", description="Add a console to the donor pool")
    @discord.option(
        "file", discord.Attachment, description="The donor's essential.exefs, or a cleaninty .json"
    )
    @discord.option(
        "name", str, required=False, max_length=NAME_MAX,
        description="Leave blank to name it after you, like yourname_3",
    )
    @discord.option("note", str, required=False, max_length=NOTE_MAX, description="Anything to note about the donor")
    async def uploaddonor(self, ctx: discord.ApplicationContext, file: discord.Attachment, name: str = None,
                          note: str = None):
        if not _is_soaper(ctx.author):
            await ctx.respond("You must be a Soaper or higher to use this.", ephemeral=True)
            return
        if SimpleCtrDevice is None or not db.enabled():
            await ctx.respond("Donor uploads aren't set up on this bot. Ask a Developer.", ephemeral=True)
            return
        await ctx.defer(ephemeral=True)

        filename = file.filename.lower()
        try:
            if filename.endswith(".exefs"):
                if file.size > MAX_ESSENTIAL_SIZE:
                    raise InvalidEssential("file is too big")
                donor_json = json_from_essential(await file.read())
            elif filename.endswith(".json"):
                if file.size > MAX_JSON_SIZE:
                    raise ValueError
                donor_json = (await file.read()).decode("utf-8")
            else:
                await ctx.respond("Send an essential.exefs or a .json file.", ephemeral=True)
                return
        except InvalidEssential as e:
            await ctx.respond(f"That isn't a valid essential.exefs: {e}.", ephemeral=True)
            return
        except (ValueError, UnicodeDecodeError):
            await ctx.respond("That .json couldn't be read.", ephemeral=True)
            return
        if not valid_donor(donor_json):
            await ctx.respond(
                "That console can't be a donor: its file is missing the OTP, movable.sed or region.", ephemeral=True
            )
            return

        if _upload_lock.locked():
            await ctx.respond("Another donor is being uploaded. Yours will start when it's done.", ephemeral=True)
        async with _upload_lock:
            if name:
                name = name.strip()
                if await db.fetchone("SELECT 1 FROM donors WHERE name = %s", (name,)):
                    await ctx.respond(f"There's already a donor named `{name}`.", ephemeral=True)
                    return
            else:
                prefix = name_prefix(ctx.author.name)
                taken = await db.fetchall("SELECT name FROM donors WHERE name LIKE %s", (prefix[:NAME_MAX] + "\\_%",))
                name = next_donor_name(prefix, [r["name"] for r in taken])

            region = json.loads(donor_json)["region"]
            target = other_region(region)
            moved_to = None
            try:
                try:
                    donor_json = await asyncio.to_thread(_region_change, donor_json, *target)
                except SoapCodeError as e:
                    if e.soaperrorcode != REGION_CHANGE_NEEDS_TRANSFER:
                        raise
                    donor_json, moved_to = await _move_account_to_pool(donor_json)
                    donor_json = await asyncio.to_thread(_region_change, donor_json, *target)
                last_moved = await asyncio.to_thread(_last_moved, donor_json)
            except NoDonorReady:
                await ctx.respond(
                    "This console's eShop account has to be moved to another donor before it can join, "
                    "and every donor is on cooldown right now. Try again later.",
                    ephemeral=True,
                )
                return
            except SoapCodeError as e:
                await ctx.respond(f"Nintendo's servers refused it (error {e.soaperrorcode}). It wasn't added.",
                                  ephemeral=True)
                return

            await db.execute(
                "INSERT INTO donors (name, json_data, last_transferred, uploader, note, status) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (name, clean_json(donor_json), last_moved, str(ctx.author.id), note or "None", STATUS_READY),
            )

        ready_at = last_moved + DONOR_COOLDOWN
        lines = [f"`{name}` is in the donor pool, with its eShop set to {target[0]}."]
        if moved_to:
            lines.append(f"Its old eShop account was moved to `{moved_to}` first.")
        lines.append(
            f"It can be used from <t:{ready_at}:R>." if ready_at > time.time() else "It can be used right away."
        )
        await ctx.respond("\n".join(lines), ephemeral=True)
        await log_to_soaper_log(ctx, f"Uploaded donor {name}")


def setup(bot):
    bot.add_cog(DonorUploadCog(bot))
