"""NNID channels: each console's file is asked for in turn, checked, then posted together under the right names."""

import asyncio
import sys
from types import SimpleNamespace

import discord
import pytest

import channel_state
import essential_store
import inactivity
import nnid_files as nf
from exefs import read_essential, rebuild_essential

HELPEE = 1
TARGET_SERIAL, SOURCE_SERIAL = "CW42144832", "YW10000000"
OTP = bytes(range(256))
OTHER_OTP = OTP[::-1]


def secinfo(serial: str) -> bytes:
    data = bytearray(0x111)
    data[0x102 : 0x102 + len(serial)] = serial.encode()
    return bytes(data)


def essential(serial: str, otp: bytes) -> bytes:
    return rebuild_essential({"secinfo": secinfo(serial), "otp": otp, "movable": b"SEED" + bytes(0x13C)})


TARGET, SOURCE = essential(TARGET_SERIAL, OTP), essential(SOURCE_SERIAL, OTHER_OTP)


class Upload(SimpleNamespace):
    def __init__(self, filename, data, size=None):
        super().__init__(filename=filename, data=data, size=len(data) if size is None else size)

    async def read(self):
        return self.data


@pytest.fixture
def room(tmp_path, monkeypatch):
    monkeypatch.setattr(essential_store, "ESSENTIALS_DIR", tmp_path / "essentials")
    monkeypatch.setattr(channel_state, "_helpees", {})
    monkeypatch.setattr(channel_state, "_notes", {})
    monkeypatch.setattr(channel_state, "_setup_done", set())
    monkeypatch.setattr(nf, "_locks", {})
    room = SimpleNamespace(id=10, name="a-nnid", topic=None, category=None, posts=[], told=[], views=[], closed=[], saved={})
    room.guild = SimpleNamespace(roles=[], get_role=lambda _id: None)

    async def send(content=None, embed=None, embeds=None, view=None, files=(), allowed_mentions=None):
        embeds = embeds or ([embed] if embed else [])
        room.posts.append(SimpleNamespace(
            content=content, titles=[e.title for e in embeds], embeds=embeds,
            files={f.filename: f.fp.read() for f in files},
        ))

    async def close(channel, view_class):
        room.closed.append(view_class)

    async def update(channel, **fields):
        room.saved |= fields

    async def nothing(*a, **k):
        pass

    async def restricted(channel, user, which, serials):
        room.checked.append((which, serials))

    room.send, room.checked = send, []
    monkeypatch.setattr(nf.records, "log_restricted_nnid_serial", restricted)
    monkeypatch.setattr(nf, "close_prompt", close)
    monkeypatch.setattr(nf.records, "update_channel", update)
    monkeypatch.setattr(nf, "record_console_of", nothing)
    monkeypatch.setattr(nf, "resolve_notes", lambda *a: None)
    monkeypatch.setattr(nf, "add_case_note", lambda *a: None)
    monkeypatch.setattr(nf, "complete_case_setup", lambda c: channel_state._setup_done.add(c.id))
    channel_state._helpees[10] = HELPEE
    return room


def press(room, user=HELPEE):
    async def tell(text, ephemeral, view=None):
        assert ephemeral
        room.told.append(text)
        room.views.append(view)

    async def defer():
        pass

    async def edit(view):
        assert view is None

    return SimpleNamespace(
        channel=room, guild=room.guild, user=SimpleNamespace(id=user, mention=f"<@{user}>"),
        response=SimpleNamespace(defer=defer, send_message=tell, edit_message=edit, is_done=lambda: True),
        followup=SimpleNamespace(send=tell),
    )


def submit(room, modal_class, *uploads, serial="", user=HELPEE, anyway=False):
    async def run():
        modal = modal_class()
        modal.file_upload = SimpleNamespace(values=list(uploads))
        modal.serial_input = SimpleNamespace(value=serial)
        await modal.callback(press(room, user))
        if anyway:
            view = room.views[-1]
            await view.children[0].callback(press(room, user))

    asyncio.run(run())


def do_step1(room):
    submit(room, nf.TargetUploadModal, Upload("essential(1).exefs", TARGET), serial=TARGET_SERIAL)


def test_both_essentials_are_posted_renamed(room):
    do_step1(room)
    assert room.posts[0].titles == ["✅ Target console's file received", nf.STEP2_TITLE] and not room.posts[0].files
    assert room.saved["serial"] == TARGET_SERIAL
    submit(room, nf.SourceUploadModal, Upload("essential.exefs", SOURCE))
    post = room.posts[1]
    assert post.titles == [nf.FILES_TITLE]
    assert list(post.files) == ["TARGET_essential.exefs", "SOURCE_essential.exefs"]
    assert post.files["TARGET_essential.exefs"] == TARGET and post.files["SOURCE_essential.exefs"] == SOURCE
    assert room.told == [] and room.closed == [nf.TargetUploadView, nf.SourceUploadView]
    assert essential_store.load_target(10) is None  # nothing left on disk
    # Sending again doesn't post them twice
    submit(room, nf.SourceUploadModal, Upload("essential.exefs", SOURCE))
    assert len(room.posts) == 2 and "already have your files" in room.told[0]


def test_both_serials_are_checked_for_restrictions(room):
    submit(room, nf.TargetUploadModal, Upload("essential.exefs", TARGET), serial="CJM12382538", anyway=True)
    submit(room, nf.SourceUploadModal, Upload("OTP.bin", OTHER_OTP), serial=SOURCE_SERIAL)
    assert room.checked == [("target", {TARGET_SERIAL, "CJM12382538"}), ("source", {SOURCE_SERIAL})]


def test_restricted_serial_only_goes_to_the_log(monkeypatch):
    import constants
    import records

    sent = []

    async def send(embed, allowed_mentions):
        sent.append(embed)

    async def restriction(serial):
        return {"reason": "Sold it", "moderator_id": 7} if serial.startswith(SOURCE_SERIAL) else None

    monkeypatch.setattr(constants, "BAN_LOG_ID", 50, raising=False)
    monkeypatch.setattr(records, "active_serial_restriction", restriction)
    guild = SimpleNamespace(get_channel=lambda i: SimpleNamespace(send=send) if i == 50 else None)
    channel = SimpleNamespace(guild=guild, name="a-nnid", mention="<#10>")  # it can't be posted in
    user = SimpleNamespace(mention="<@1>")

    async def run():
        await records.log_restricted_nnid_serial(channel, user, "target", {TARGET_SERIAL})
        await records.log_restricted_nnid_serial(channel, user, "source", {SOURCE_SERIAL, SOURCE_SERIAL + "7"})

    asyncio.run(run())
    assert len(sent) == 1  # once, with or without the check digit
    assert "**source**" in sent[0].description and "<#10>" in sent[0].description
    assert [f.value for f in sent[0].fields] == [f"`{SOURCE_SERIAL}`", "<@7>", "Sold it"]


@pytest.mark.parametrize("target, source, serial, same, text", [
    (1, 1, "YW10000000", True, "Both are USA"),
    (2, 3, "YW10000000", True, "Both are EUR"),  # Australian consoles are European
    (1, 0, "YW10000000", False, "The target is USA and the source is JPN."),  # the file wins over the serial
    (1, None, "YW10000000", True, "Both are USA (going by its serial number)"),
    (2, None, "YW10000000", False, "The target is EUR and the source is USA (going by its serial number)"),
    (9, 1, "YW10000000", False, "Couldn't tell"),
])
def test_region_check(target, source, serial, same, text):
    def info(region):
        return bytes(0x100) + bytes([region]) + bytes(0x10)

    ok, said = nf.region_check(info(target), None if source is None else info(source), serial)
    assert ok is same and text in said


def test_region_is_on_the_files_message(room):
    do_step1(room)
    submit(room, nf.SourceUploadModal, Upload("essential.exefs", SOURCE))
    assert room.posts[1].embeds[0].fields[2].value == "✅ Both are JPN"  # region byte 0 in the test files


def test_otp_with_serial_and_extras(room):
    do_step1(room)
    otp = Upload("whatever.mem", OTHER_OTP)
    submit(room, nf.SourceUploadModal, otp)
    assert len(room.posts) == 1 and "serial number" in room.told[-1]
    submit(room, nf.SourceUploadModal, otp, Upload("m.sed", b"SEED" + bytes(0x11C)), Upload("notes.txt", b"hello"), serial=SOURCE_SERIAL)
    assert list(room.posts[1].files) == ["TARGET_essential.exefs", "SOURCE_OTP.bin", "SOURCE_movable.sed"]
    assert SOURCE_SERIAL in room.posts[1].embeds[0].fields[1].value
    assert "notes.txt" in room.told[-1]


def test_otp_with_secureinfo_needs_no_serial(room):
    do_step1(room)
    submit(room, nf.SourceUploadModal, Upload("OTP.bin", OTHER_OTP), Upload("SecureInfo_A", secinfo(SOURCE_SERIAL)))
    assert list(room.posts[1].files)[1:] == ["SOURCE_OTP.bin", "SOURCE_SecureInfo_A"]


@pytest.mark.parametrize("uploads, serial, told", [
    ([Upload("essential.exefs", TARGET)], "", "from your **target** console"),
    ([Upload("OTP.bin", OTP)], SOURCE_SERIAL, "from your **target** console"),
    ([Upload("OTP.bin", OTHER_OTP)], TARGET_SERIAL, "from your **target** console"),
    ([Upload("movable.sed", b"SEED" + bytes(0x13C))], SOURCE_SERIAL, "aren't enough"),
    ([Upload("photo.png", b"\x89PNG")], "", "couldn't tell what `photo.png` is"),
    ([Upload("OTP.bin", bytes(256))], SOURCE_SERIAL, "couldn't tell"),
    ([Upload("nand.bin", b"", size=10_000_000)], "", "too big"),
    ([Upload("a.exefs", SOURCE), Upload("b.exefs", TARGET)], "", "two different"),
    ([Upload("OTP.bin", OTHER_OTP)], "hello", "isn't how a serial number looks"),
])
def test_wrong_source_files(room, uploads, serial, told):
    do_step1(room)
    submit(room, nf.SourceUploadModal, *uploads, serial=serial)
    assert len(room.posts) == 1 and told in room.told[-1]
    assert essential_store.load_target(10) == TARGET  # step 2 can be tried again


def test_target_must_be_an_essential(room):
    submit(room, nf.TargetUploadModal, Upload("OTP.bin", OTP), serial=TARGET_SERIAL)
    assert room.posts == [] and "isn't a valid `essential.exefs`" in room.told[0]


def test_target_serial_mismatch_can_be_confirmed(room):
    submit(room, nf.TargetUploadModal, Upload("essential.exefs", TARGET), serial=SOURCE_SERIAL)
    assert room.posts == [] and SOURCE_SERIAL in room.told[0] and TARGET_SERIAL in room.told[0]
    submit(room, nf.TargetUploadModal, Upload("essential.exefs", TARGET), serial=SOURCE_SERIAL, anyway=True)
    assert nf.STEP2_TITLE in room.posts[0].titles and room.saved["serial"] == TARGET_SERIAL


def test_target_wiped_before_step_2(room):
    submit(room, nf.SourceUploadModal, Upload("essential.exefs", SOURCE))
    assert room.posts[0].titles == [nf.STEP1_TITLE] and not room.posts[0].files


def test_only_the_helpee_can_upload(room):
    submit(room, nf.TargetUploadModal, Upload("essential.exefs", TARGET), serial=TARGET_SERIAL, user=99)
    assert room.posts == [] and "Only the person" in room.told[0]


def test_transporter_sends_target_then_source(room, monkeypatch):
    import soap_automation as sa

    async def member(channel):
        return SimpleNamespace(id=HELPEE, mention="<@1>")

    monkeypatch.setitem(sys.modules, "nnid_files", nf)  # the cog loading test leaves its own copy there
    monkeypatch.setattr(sa, "member_from_topic", member)
    monkeypatch.setattr(sa.records, "channel_kind", lambda channel: "NNID")
    for data in (TARGET, TARGET, SOURCE, SOURCE):
        asyncio.run(sa.receive_from_transporter(room, data))
    assert [nf.FILES_TITLE in p.titles for p in room.posts] == [False, False, True, False]
    assert "from your **target** console" in room.posts[1].content
    assert "already have your files" in room.posts[3].content


def test_target_is_swept_with_its_channel(room):
    essential_store.save_target(10, HELPEE, TARGET)
    assert essential_store.sweep_essentials({10}) == 0
    assert essential_store.sweep_essentials(set()) == 1


def test_messages_fit_and_hand_over_to_nniders():
    assert nf.FILES_TITLE.endswith(inactivity.STAFF_TURN_TITLES)

    async def build():
        for modal in (nf.TargetUploadModal(), nf.SourceUploadModal()):
            assert len(modal.title) <= 45
            for label in modal.children:
                assert len(label.label) <= 45 and len(label.description) <= 100
        for view in (nf.TargetUploadView(), nf.SourceUploadView(), nf.StillNeedHelpView()):
            assert view.is_persistent()

    asyncio.run(build())
    for embed in (nf.step1_embed(), nf.step2_embed(), nf.nand_help_embed(), nf.source_help_embed(), nf.target_help_embed()):
        assert len(embed) < 4096 and "—" not in embed.description


def test_target_and_source_are_always_explained():
    from nnid_request import NNIDRequestCog

    async def build():  # views need a running loop
        return NNIDRequestCog(None)._create_nnid_request_embed_and_view()[0]

    request = asyncio.run(build())
    for embed in (nf.welcome_embed(), request):
        assert nf.BOTH_CONSOLES in embed.description
    assert "MOVE TO" in nf.step1_embed().description and "NOW" in nf.step2_embed().description


def test_buttons_and_channels_share_one_copy():
    """nnid.py has to use the loaded cog's module, or their locks are separate and files could be posted twice."""
    from discord.ext import bridge
    from test_cogs_load import _extensions

    async def load():
        bot = bridge.Bot(command_prefix=".", intents=discord.Intents.default())
        for name in _extensions():
            bot.load_extension(name)
        return bot

    bot = asyncio.run(load())
    assert bot.extensions["nnid"].nnid_files is bot.extensions["nnid_files"] is sys.modules["nnid_files"]


def test_essential_survives_identify():
    kind, clean = nf.identify(SOURCE, "renamed.bin")
    assert kind == "essential" and read_essential(clean)["otp"] == OTHER_OTP
