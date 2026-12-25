"""The files for an NNID transfer, asked for one console at a time in the NNID channel.

Step 1 is the target console's essential.exefs, step 2 whatever they have from the source console. Both go through a
modal, so helpees don't rename anything. Once both are in, Maidy posts them together under the names NNIDers use
(TARGET_essential.exefs, SOURCE_essential.exefs, SOURCE_OTP.bin...) and lets the NNIDers know.
The target's file is kept on disk only until then.
"""

import asyncio
import io

import discord
from discord.ext import commands

import channel_state
import records
from console_check import read_console
from donor_upload import MAX_JSON_SIZE
from essential_store import delete_target, load_target, save_target
from exefs import (
    KNOWN_FILES, InvalidEssential, read_essential, rebuild_essential, region_from_secinfo, secinfo_signed, serial_from_secinfo,
)
from helpee import (
    add_case_note, complete_case_setup, helpee_id, looks_like_file_data, reset_case_setup, resolve_notes, safe_note_text,
)
from nnid_terms import BOTH_CONSOLES, SOURCE, TARGET
from serial import describe_serial, read_serial, serials_match, system_region
from soap_automation import record_console_of, reject_non_helpee
from text_commands import _nnider_role
from undo_soap import ConsoleError

STEP1_TITLE = "1️⃣ 📥 TARGET console: the one you're moving your NNID TO"
STEP2_TITLE = "2️⃣ 📤 SOURCE console: the one your NNID is on NOW"
FILES_TITLE = "✅ NNID transfer files received"  # the inactivity timer also matches on this

# What each source file is posted as, after SOURCE_
FILE_NAMES = {
    "essential": "essential.exefs",
    "otp": "OTP.bin",
    "secinfo": "SecureInfo_A",
    "movable": "movable.sed",
    "frndseed": "LocalFriendCodeSeed_B",
    "json": "console.json",
}
NOTE_PREFIX = "NNID files: "  # these notes are resolved once both consoles' files are in

_locks: dict[int, asyncio.Lock] = {}  # channel ID -> held while its files are being taken, so none are posted twice


def _lock(channel_id: int) -> asyncio.Lock:
    return _locks.setdefault(channel_id, asyncio.Lock())


def _note(channel: discord.TextChannel, text: str):
    add_case_note(channel, NOTE_PREFIX + text)


class BadFiles(Exception):
    """The files can't be used. The message is for the helpee."""


def identify(data: bytes, filename: str) -> tuple[str, bytes] | None:
    """Which console file this is, going by what's in it, and the copy to post. None if it isn't one."""
    if filename.lower().endswith(".json"):
        try:
            read_console(data, filename)
        except ConsoleError:
            return None
        return "json", data
    try:
        return "essential", rebuild_essential(read_essential(data))
    except InvalidEssential:
        pass
    if len(set(data)) < 2:
        return None  # blank
    if len(data) == KNOWN_FILES["otp"]:
        return "otp", data
    if len(data) == KNOWN_FILES["secinfo"]:
        return "secinfo", data
    if len(data) in (0x120, 0x140) and data.startswith(b"SEED"):
        return "movable", data
    if len(data) == KNOWN_FILES["frndseed"]:
        return "frndseed", data
    return None


def source_secinfo(found: dict[str, bytes]) -> bytes | None:
    if "essential" in found:
        return read_essential(found["essential"])["secinfo"]
    if "json" in found:
        return read_console(found["json"], "console.json")["secinfo"]
    return found.get("secinfo")


def source_serial(found: dict[str, bytes]) -> str | None:
    """The serial in the source's files, if one of them has it."""
    secinfo = source_secinfo(found)
    return (serial_from_secinfo(secinfo) or None) if secinfo else None


def sort_source_files(uploads: list[tuple[str, bytes]]) -> tuple[dict[str, bytes], list[str]]:
    """The source console's files by kind, and the names of any that weren't recognized."""
    found, unknown = {}, []
    for name, data in uploads:
        match = identify(data, name)
        if match is None:
            unknown.append(name)
        elif match[0] in found and found[match[0]] != match[1]:
            raise BadFiles(
                f"You uploaded two different `{FILE_NAMES[match[0]]}` files. "
                "Please only upload the one from your **source** console."
            )
        else:
            found[match[0]] = match[1]
    return found, unknown


def check_source(found: dict[str, bytes], unknown: list[str], entered: str | None, target: bytes) -> str | None:
    """Make sure the source's files are enough for a transfer. Returns the source's serial."""
    if not {"essential", "json", "otp"} & set(found):
        if found:
            raise BadFiles(
                "Those files aren't enough for a transfer on their own. "
                "Please also upload your source console's `essential.exefs` or `OTP.bin`."
            )
        names = ", ".join(f"`{safe_note_text(n, 40)}`" for n in unknown[:5])
        raise BadFiles(
            f"We couldn't tell what {names or 'that file'} is. We need an `essential.exefs` or `OTP.bin` from your source "
            "console. If you're sure it's the right file, press **I need help** and let us know."
        )

    target_files = read_essential(target)
    otp = read_essential(found["essential"])["otp"] if "essential" in found else found.get("otp")
    in_file = source_serial(found)
    serial = in_file or entered
    if serial is None:
        raise BadFiles(
            "An `OTP.bin` doesn't have the serial number in it. Please upload it again and also enter your "
            "**source** console's serial number."
        )
    if otp == target_files["otp"] or (
        "essential" not in found and serials_match(serial, serial_from_secinfo(target_files["secinfo"]))
    ):
        raise BadFiles(
            "That's from your **target** console, which we already have. This step needs the file or serial number from "
            "your **source** console, the one your NNID is on **NOW**."
        )
    return serial


def serial_problem(text: str) -> str | None:
    """What's wrong with a typed serial, for the helpee, or None if it's fine."""
    if looks_like_file_data(text.strip().upper()):
        return "That looks like an image, not a serial number. Please type it into the box instead."
    info = read_serial(text)
    if info is None:
        return (
            "That isn't how a serial number looks. They have 2-3 letters followed by 8 or 9 digits "
            "(e.g. YJM123456784 or QW12345678)."
        )
    if info.model is None or info.region is None or not info.check_digit_ok:
        return "That serial number doesn't look right. Please check each character against the sticker on your console."
    return None


def _console_line(serial: str) -> str:
    info = read_serial(serial)
    label = describe_serial(info) if info else None
    return f"`{serial}`" + (f" · {label}" if label else "")


# Messages


def welcome_embed() -> discord.Embed:
    return discord.Embed(
        title="🔄 Welcome to your NNID Channel!",
        description=(
            "This is where we'll move your NNID from one console to the other:\n\n"
            f"{BOTH_CONSOLES}\n\n"
            "We need a file from each one. We'll ask for the **target** first, then the **source**. "
            "You don't need to rename any files."
        ),
        color=discord.Color.orange(),
    )


def step1_embed() -> discord.Embed:
    embed = discord.Embed(
        title=STEP1_TITLE,
        description=(
            "Use the console you want your NNID to **MOVE TO**, not the one it's on now.\n\n"
            "1. Ensure your SD card is in your **target** console\n"
            "2. Hold **START** while powering on. This will boot you into GodMode9\n"
            "3. Navigate to `[S:] SYSNAND VIRTUAL`\n"
            "4. Select `essential.exefs`, then `Copy to 0:/gm9/out` (select `Overwrite file(s)` if prompted)\n"
            "5. Power off your console\n"
            "6. Insert your SD card into your PC or connect to your console via "
            "[FTPD](<https://wiki.hacks.guide/wiki/3DS:FTP>). If you don't have a PC, let us know\n"
            "7. Press **Upload target file** below and choose `essential.exefs` from `/gm9/out/`"
        ),
        color=discord.Color.blue(),
    )
    embed.set_footer(text="You'll also need the serial number of the console you're moving your NNID to.")
    return embed


def target_received_embed(serial: str) -> discord.Embed:
    return discord.Embed(
        title="✅ Target console's file received",
        description=f"{_console_line(serial)}\nThis is the console your NNID will **MOVE TO**.",
        color=discord.Color.green()
    )


def step2_embed() -> discord.Embed:
    return discord.Embed(
        title=STEP2_TITLE,
        description=(
            "Now we need a file from the **other** console, the one your NNID is on **NOW**. Any one of these works:\n"
            "- `essential.exefs`\n"
            "- `OTP.bin` and your source console's serial number\n"
            "- A cleaninty `.json` of the console\n\n"
            "If you also have its `SecureInfo_A`, `movable.sed` or `LocalFriendCodeSeed_B`, you can upload those too.\n\n"
            "Press **Upload source file** below. If all you have is a NAND backup, press **I have a NAND backup**."
        ),
        color=discord.Color.orange(),
    )


def region_check(target_secinfo: bytes, source_info: bytes | None, serial: str) -> tuple[bool, str]:
    """Whether both consoles have the same region, which an NNID transfer needs, and what to say about it.
    An OTP.bin has no region, so that goes by the serial."""
    target = region_from_secinfo(target_secinfo)
    source = region_from_secinfo(source_info) if source_info else system_region(read_serial(serial))
    guess = "" if source_info or not source else " (going by its serial number)"
    if target and target == source:
        return True, f"✅ Both are {target}{guess}"
    problem = "They don't match" if target and source else "Couldn't tell if they match"
    return False, (
        f"⚠️ {problem}. The target is {target or 'unknown'} and the source is {source or 'unknown'}{guess}. "
        "An NNIDer has to check this before the transfer."
    )


def files_embed(target_serial: str, source: str, names: list[str], regions: tuple[bool, str]) -> discord.Embed:
    same_region, region_text = regions
    embed = discord.Embed(
        title=FILES_TITLE,
        description="We have the files from both consoles. Please wait for an NNIDer to help you.",
        color=discord.Color.green() if same_region else discord.Color.orange(),
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(name=f"{TARGET} (moving TO)", value=f"{_console_line(target_serial)}\n📎 `{names[0]}`", inline=False)
    embed.add_field(
        name=f"{SOURCE} (moving FROM)",
        value="\n".join([_console_line(source), *(f"📎 `{n}`" for n in names[1:])]),
        inline=False,
    )
    embed.add_field(name="🌍 Regions", value=region_text, inline=False)
    return embed


def target_help_embed() -> discord.Embed:
    return discord.Embed(
        title="📂 Finding Your essential.exefs",
        description=(
            "- If you reach the Luma3DS chainloader when holding START, select GodMode9 to continue (the red text is the selected option).\n"
            "- If you reach the HOME Menu or GodMode9 is not listed in the chainloader, GodMode9 is not installed. Please redo [Finalizing Setup](<https://3ds.hacks.guide/finalizing-setup>).\n"
            "- The file is copied to the `gm9/out` folder on the root of your SD card.\n"
            "- If there is more than one `essential.exefs` in `gm9/out`, delete all of them and copy it again.\n"
            "- The serial number is on the sticker on your console: 2-3 letters followed by 8 or 9 digits. If you can't read "
            "it, boot into GodMode9 and open `[2:] SYSNAND TWLN` → `sys` → `log` → `inspect.log` with "
            "`Open in Textviewer`. The serial number is in there."
        ),
        color=discord.Color.blue(),
    )


def source_help_embed() -> discord.Embed:
    return discord.Embed(
        title="📂 Finding Your Source Console's Files",
        description=(
            "Your source console is the one your NNID is on **NOW**.\n\n"
            "- Check your source console's SD card, and anywhere you saved files when you modded it. "
            "`essential.exefs` is usually in `gm9/out` or next to your NAND backup.\n"
            "- If your source console still turns on and is modded, you can copy `essential.exefs` the same way as in step 1.\n"
            "- If you only have a NAND backup (a file around 1 to 2 GB ending in `.bin`), press **I have a NAND backup** above.\n"
            "- If you can't find any of these, we can't do the NNID transfer. Let us know if you need help looking."
        ),
        color=discord.Color.blue(),
    )


def nand_help_embed() -> discord.Embed:
    return discord.Embed(
        title="📂 Getting essential.exefs From a NAND Backup",
        description=(
            "NAND backups are too big to upload here, but `essential.exefs` is usually inside. You can get your **source** "
            "console's file out of it using your **target** console:\n"
            "1. Copy the NAND backup (`.bin`) to the `gm9` folder on your target console's SD card\n"
            "2. Hold **START** while powering on your target console to boot into GodMode9\n"
            "3. Go to `[0:] SDCARD` → `gm9` and select the NAND backup\n"
            "4. Select `NAND image options...` → `Mount image to drive`. **Don't select any restore option**, "
            "it can brick your console\n"
            "5. If it asks to enter the path, press B, then keep pressing B until you're back at the list of drives\n"
            "6. Go to `[I:] IMGNAND VIRTUAL`, select `essential.exefs`, then `Copy to 0:/gm9/out` "
            "(select `Overwrite file(s)` if prompted)\n"
            "7. Power off your console and get `essential.exefs` from `/gm9/out/` on your SD card\n"
            "8. Press **Upload source file** above and choose that file\n\n"
            "If there's no `essential.exefs` in `[I:] IMGNAND VIRTUAL`, press **I still need help**."
        ),
        color=discord.Color.blue(),
    )


# Taking the files. These are used by the modals and by Bluehax Transporter


async def close_prompt(channel: discord.TextChannel, view_class):
    """Turn off the buttons of a step once it's done."""
    custom_ids = {item.custom_id for item in view_class().children}
    try:
        async for message in channel.history(limit=50):
            if message.author.id != channel.guild.me.id:
                continue
            buttons = [c for row in message.components for c in getattr(row, "children", [])]
            if not any(getattr(b, "custom_id", None) in custom_ids and not b.disabled for b in buttons):
                continue
            view = view_class()
            view.disable_all_items()
            await message.edit(view=view)
    except discord.HTTPException:
        pass


async def take_target(channel: discord.TextChannel, user: discord.abc.User, clean: bytes, entered: str | None):
    """Keep the target console's checked essential.exefs, then ask for the source console's. Call with the lock held."""
    files = read_essential(clean)
    in_file = serial_from_secinfo(files["secinfo"])
    save_target(channel.id, user.id, clean)
    if secinfo_signed(files["secinfo"]) is False:
        add_case_note(channel, "Target console's essential.exefs isn't signed by Nintendo")
    await record_console_of(channel.id, user.id, files)
    await records.update_channel(
        channel,
        serial=entered if entered and serials_match(entered, in_file) else in_file,
        exefs_serial=in_file,
        essential_filename="TARGET_essential.exefs",
        essential_uploaded_at=records.now(),
    )
    try:
        await channel.send(
            content=user.mention, embeds=[target_received_embed(in_file), step2_embed()], view=SourceUploadView()
        )
    except discord.HTTPException:
        delete_target(channel.id)  # they never saw step 2, so let them upload it again
        raise
    await close_prompt(channel, TargetUploadView)
    await records.log_restricted_nnid_serial(channel, user, "target", {in_file, entered or in_file})


async def take_source(
    channel: discord.TextChannel, user: discord.abc.User, found: dict[str, bytes], serial: str, target: bytes,
    entered: str | None = None,
):
    """Both consoles' files are in, so post them and let the NNIDers know. Call with the lock held."""
    target_secinfo = read_essential(target)["secinfo"]
    target_serial = serial_from_secinfo(target_secinfo)
    files = {"TARGET_essential.exefs": target}
    files |= {f"SOURCE_{name}": found[kind] for kind, name in FILE_NAMES.items() if kind in found}
    role = _nnider_role(channel.guild)
    await channel.send(
        content=role.mention if role else None,
        embed=files_embed(target_serial, serial, list(files), region_check(target_secinfo, source_secinfo(found), serial)),
        files=[discord.File(io.BytesIO(data), filename=name) for name, data in files.items()],
        allowed_mentions=discord.AllowedMentions(roles=True, users=False),
    )
    resolve_notes(channel, lambda note: note.startswith(NOTE_PREFIX))
    complete_case_setup(channel)  # from here on their files count as received
    try:
        delete_target(channel.id)
    except OSError as e:
        print(f"Could not wipe the target console's file for #{channel.name}: {e}")  # the hourly sweep gets it later
    if "essential" in found:
        essential = read_essential(found["essential"])
        await record_console_of(channel.id, user.id, essential)
        if secinfo_signed(essential["secinfo"]) is False:
            add_case_note(channel, "Source console's essential.exefs isn't signed by Nintendo")
    await close_prompt(channel, SourceUploadView)
    await records.log_restricted_nnid_serial(channel, user, "source", {serial, entered or serial})


async def receive_from_transporter(channel: discord.TextChannel, user: discord.abc.User, data: bytes):
    """An essential.exefs sent with Bluehax Transporter: the target's if step 1 isn't done yet, otherwise the source's."""
    async with _lock(channel.id):
        if channel_state.setup_complete(channel.id):
            await channel.send(
                f"{user.mention} We already have your files, so the one just sent with Bluehax Transporter wasn't used. "
                "If you need to replace one, let us know."
            )
            return
        try:
            clean = rebuild_essential(read_essential(data))
        except InvalidEssential as e:
            _note(channel, f"Sent an invalid essential.exefs with Transporter ({e})")
            await channel.send(
                f"{user.mention} The file we got from Bluehax Transporter isn't a valid `essential.exefs`. "
                "Please let us know so we can help you send it again."
            )
            return
        target = load_target(channel.id)
        if target is None:
            await take_target(channel, user, clean, None)
            return
        found = {"essential": clean}
        try:
            serial = check_source(found, [], None, target)
        except BadFiles as e:
            await channel.send(f"{user.mention} {e}")
            return
        await take_source(channel, user, found, serial, target)


async def start(channel: discord.TextChannel, user: discord.abc.User):
    """The welcome message and step 1."""
    await channel.send(content=user.mention, embeds=[welcome_embed(), step1_embed()], view=TargetUploadView())


async def restart(channel: discord.TextChannel, user: discord.abc.User):
    """Ask for both consoles' files again (.reset)."""
    async with _lock(channel.id):
        delete_target(channel.id)
        reset_case_setup(channel)
        await close_prompt(channel, TargetUploadView)
        await close_prompt(channel, SourceUploadView)
        await start(channel, user)


# Modals and buttons


async def _files_done(interaction: discord.Interaction) -> bool:
    """Tell the helpee if both consoles' files are already in."""
    if not channel_state.setup_complete(interaction.channel.id):
        return False
    text = "We already have your files. If you need to replace one, let us know."
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True)
    else:
        await interaction.response.send_message(text, ephemeral=True)
    return True


async def _read_uploads(attachments: list[discord.Attachment]) -> list[tuple[str, bytes]]:
    """The uploaded files. Ones too big to be a console file aren't downloaded."""
    for a in attachments:
        if a.size > MAX_JSON_SIZE:
            raise BadFiles(
                f"`{safe_note_text(a.filename, 40)}` is too big to be one of the files we need. "
                "If it's a NAND backup, `essential.exefs` has to be taken out of it first."
            )
    try:
        return [(a.filename, await a.read()) for a in attachments]
    except discord.HTTPException:
        raise BadFiles("Could not read your file. Please try uploading it again.")


class UseAnywayView(discord.ui.View):
    """Under a serial that doesn't match the file, for when the file really is the right one."""

    def __init__(self, use):
        super().__init__(timeout=600)
        self.use = use

    @discord.ui.button(label="It's the right file, use it", style=discord.ButtonStyle.secondary, emoji="✅")
    async def use_anyway(self, button: discord.ui.Button, interaction: discord.Interaction):
        self.stop()
        await interaction.response.edit_message(view=None)
        await self.use(interaction)


class _UploadModal(discord.ui.DesignerModal):
    """A console's files and its serial number."""

    which = ""  # target or source
    meaning = ""

    def __init__(self, title: str, file_label: str, file_help: str, serial_help: str, max_files: int, serial_required: bool):
        self.file_upload = discord.ui.FileUpload(custom_id="nnid_files", max_values=max_files, required=True)
        self.serial_input = discord.ui.InputText(
            placeholder="e.g. YJM123456784 or QW12345678", required=serial_required, max_length=14
        )
        super().__init__(
            discord.ui.Label(file_label, self.file_upload, description=file_help),
            discord.ui.Label(f"{self.which.capitalize()} console's serial number", self.serial_input, description=serial_help),
            title=title,
            timeout=None,
        )

    async def callback(self, interaction: discord.Interaction):
        if await reject_non_helpee(interaction):
            return
        await interaction.response.defer()
        channel = interaction.channel
        typed = (self.serial_input.value or "").strip()
        try:
            if typed and (problem := serial_problem(typed)):
                raise BadFiles(problem + " Then upload the file again.")
            entered = read_serial(typed).serial if typed else None
            uploads = await _read_uploads(self.file_upload.values or [])
            await self.check(interaction, uploads, entered)
        except BadFiles as e:
            _note(channel, f"{self.which} step: {safe_note_text(str(e).replace('*', ''), 120)}")
            await interaction.followup.send(str(e), ephemeral=True)

    async def check(self, interaction: discord.Interaction, uploads: list[tuple[str, bytes]], entered: str | None):
        raise NotImplementedError

    async def finish(self, interaction: discord.Interaction, entered: str | None, in_file: str | None, take):
        """Take the files, asking first if the serial typed isn't the one in them."""

        async def locked(interaction: discord.Interaction):
            async with _lock(interaction.channel.id):
                if await _files_done(interaction):
                    return
                try:
                    await take()
                except BadFiles as e:
                    await interaction.followup.send(str(e), ephemeral=True)
                except (OSError, discord.HTTPException) as e:
                    print(f"Could not take the {self.which} files for #{interaction.channel.name}: {e!r}")
                    await interaction.followup.send("Could not save your file. Please try uploading it again.", ephemeral=True)

        if entered and in_file and not serials_match(entered, in_file):
            _note(interaction.channel, f"{self.which} serial didn't match the file: entered `{entered}`, the file has `{in_file}`")
            await interaction.followup.send(
                f"The serial number you entered is `{entered}`, but the one in the file is `{in_file}`.\n\n"
                f"Please make sure the file is from your **{self.which}** console ({self.meaning}). If it isn't, or the serial number has a "
                "typo, press the upload button again.",
                view=UseAnywayView(locked),
                ephemeral=True,
            )
            return
        await locked(interaction)


class TargetUploadModal(_UploadModal):
    which = "target"
    meaning = "the one you want your NNID to **MOVE TO**"

    def __init__(self):
        super().__init__(
            title="📥 TARGET: moving your NNID TO this one",
            file_label="essential.exefs",
            file_help="From /gm9/out/ on the SD card of the console you want your NNID to MOVE TO.",
            serial_help="On the sticker on the console: 2-3 letters, then 8 or 9 digits.",
            max_files=1,
            serial_required=True,
        )

    async def check(self, interaction, uploads, entered):
        name, data = uploads[0]
        match = identify(data, name)
        if match is None or match[0] != "essential":
            raise BadFiles(
                "That isn't a valid `essential.exefs`. Please copy `essential.exefs` from your **target** console (the one you want your NNID to **MOVE TO**) again "
                "and upload the one from `/gm9/out/`."
            )
        clean = match[1]
        channel, user = interaction.channel, interaction.user

        async def take():
            if load_target(channel.id) is not None:
                raise BadFiles("We already have your target console's file. Please continue with step 2 below.")
            await take_target(channel, user, clean, entered)

        await self.finish(interaction, entered, serial_from_secinfo(read_essential(clean)["secinfo"]), take)


class SourceUploadModal(_UploadModal):
    which = "source"
    meaning = "the one your NNID is on **NOW**"

    def __init__(self):
        super().__init__(
            title="📤 SOURCE: your NNID is on this one NOW",
            file_label="essential.exefs, OTP.bin or .json",
            file_help="From the console your NNID is on NOW. You can add its other files too.",
            serial_help="Recommended if you can find it. Needed if you're uploading an OTP.bin.",
            max_files=10,
            serial_required=False,
        )

    async def check(self, interaction, uploads, entered):
        channel, user = interaction.channel, interaction.user
        found, unknown = sort_source_files(uploads)

        async def take():
            target = load_target(channel.id)
            if target is None:
                await _ask_target_again(channel, user)
                return
            serial = check_source(found, unknown, entered, target)
            await take_source(channel, user, found, serial, target, entered)
            if unknown:
                names = ", ".join(f"`{safe_note_text(n, 40)}`" for n in unknown)
                await interaction.followup.send(f"We didn't recognize {names}, so it was left out.", ephemeral=True)

        # Checked before asking about the serial too, so a file from the wrong console gets the clearer message
        target = load_target(channel.id)
        if target is not None:
            check_source(found, unknown, entered, target)
        await self.finish(interaction, entered, source_serial(found), take)


async def _ask_target_again(channel: discord.TextChannel, user: discord.abc.User):
    """Stored files are wiped after a week, so step 1 has to be done again if step 2 took longer."""
    await close_prompt(channel, SourceUploadView)
    await channel.send(
        content=f"{user.mention} We don't have your target console's file anymore, so please upload it again first.",
        embed=step1_embed(),
        view=TargetUploadView(),
    )


class TargetUploadView(discord.ui.View):
    """Buttons under step 1."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Upload target file", style=discord.ButtonStyle.success, emoji="📥", custom_id="nnid_target_upload"
    )
    async def upload(self, button: discord.ui.Button, interaction: discord.Interaction):
        if await reject_non_helpee(interaction) or await _files_done(interaction):
            return
        await interaction.response.send_modal(TargetUploadModal())

    @discord.ui.button(label="I need help", style=discord.ButtonStyle.danger, emoji="❔", custom_id="nnid_target_help")
    async def help(self, button: discord.ui.Button, interaction: discord.Interaction):
        _note(interaction.channel, "Needed help with their target console's file")
        await interaction.response.send_message(embed=target_help_embed(), view=StillNeedHelpView(), ephemeral=True)


class SourceUploadView(discord.ui.View):
    """Buttons under step 2."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Upload source file", style=discord.ButtonStyle.success, emoji="📤", custom_id="nnid_source_upload"
    )
    async def upload(self, button: discord.ui.Button, interaction: discord.Interaction):
        if await reject_non_helpee(interaction) or await _files_done(interaction):
            return
        await interaction.response.send_modal(SourceUploadModal())

    @discord.ui.button(
        label="I have a NAND backup", style=discord.ButtonStyle.primary, emoji="💾", custom_id="nnid_source_nand"
    )
    async def nand(self, button: discord.ui.Button, interaction: discord.Interaction):
        _note(interaction.channel, "Only has a NAND backup of their source console")
        await interaction.response.send_message(embed=nand_help_embed(), view=StillNeedHelpView(), ephemeral=True)

    @discord.ui.button(label="I need help", style=discord.ButtonStyle.danger, emoji="❔", custom_id="nnid_source_help")
    async def help(self, button: discord.ui.Button, interaction: discord.Interaction):
        _note(interaction.channel, "Needed help with their source console's files")
        await interaction.response.send_message(embed=source_help_embed(), view=StillNeedHelpView(), ephemeral=True)


class StillNeedHelpView(discord.ui.View):
    """Under the help only the helpee sees, to ask for a person."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="I still need help", style=discord.ButtonStyle.danger, emoji="🆘", custom_id="nnid_still_need_help"
    )
    async def ask(self, button: discord.ui.Button, interaction: discord.Interaction):
        await interaction.response.edit_message(view=None)  # once per help message
        _note(interaction.channel, "Still needed help after the instructions")
        embed = discord.Embed(
            title="🆘 Assistance Requested",
            description=f"{interaction.user.mention} has requested additional help. Please wait for an NNIDer to assist you.",
            color=discord.Color.yellow(),
        )
        embed.set_footer(text="Describe in detail what's happening, and send a picture if you can.")
        role = _nnider_role(interaction.guild)
        await interaction.channel.send(
            content=role.mention if role else None,
            embed=embed,
            allowed_mentions=discord.AllowedMentions(roles=True, users=False),
        )


class NNIDFilesCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.Cog.listener()
    async def on_ready(self):
        """Keeps the buttons on older messages working after a restart."""
        for view in (TargetUploadView(), SourceUploadView(), StillNeedHelpView()):
            self.bot.add_view(view)


def setup(bot):
    bot.add_cog(NNIDFilesCog(bot))
