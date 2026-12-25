"""/checkconsole: which files it reads, where each kind of input goes, and what it shows."""

import asyncio
import base64
import json
from types import SimpleNamespace

import pytest

import console_check as cc
from exefs import rebuild_essential
from undo_soap import ConsoleError

SECINFO = bytes(0x100) + b"\x01\x00" + b"CW41234567".ljust(0xF, b"\x00")
ESSENTIAL = rebuild_essential({"secinfo": SECINFO, "otp": bytes(range(256))})
CONSOLE_JSON = json.dumps({"secureinfo": base64.b64encode(SECINFO).decode(), "region": "USA"}).encode()
ESHOP = {"has_account": True, "status": "R", "region": "JPN", "country": "JP", "language": "ja", "expired": False,
         "console_region": "USA"}


def test_reads_every_kind_of_file(monkeypatch):
    monkeypatch.setattr(cc, "SimpleCtrDevice", object())
    monkeypatch.setattr(cc, "json_from_essential", lambda data: "{}")
    essential = cc.read_console(ESSENTIAL, "essential.exefs")
    assert (essential["secinfo"], essential["json"], len(essential["id"])) == (SECINFO, "{}", 12)
    assert cc.read_console(SECINFO, "SecureInfo_A") == {"secinfo": SECINFO, "json": None, "id": None}
    assert cc.read_console(CONSOLE_JSON, "soap.JSON")["json"] == CONSOLE_JSON.decode()


@pytest.mark.parametrize("data, name", [
    (b"nope", "essential.exefs"), (b"nope", "a.json"), (b"[]", "a.json"), (b'{"secureinfo": "aaaa"}', "a.json"),
    (b"\xff\xfe", "a.json"), (b"", "SecureInfo_A"),
])
def test_other_files_are_refused(data, name):
    with pytest.raises(ConsoleError):
        cc.read_console(data, name)


def _fields(embed):
    return {f.name: f.value for f in embed.fields}


def test_embed():
    console = {"secinfo": SECINFO, "json": "{}", "id": "abc"}
    fields = _fields(cc.console_embed(console, ESHOP, None))
    assert fields["eShop Account"] == "✅ Registered (`R`)"
    assert fields["eShop Region"] == "JPN · JP · ja"
    fields = _fields(cc.console_embed(console, {**ESHOP, "has_account": False, "status": "U"}, None))
    assert "Registration" not in fields and "No account" in fields["eShop Account"]
    embed = cc.console_embed(console, None, "Couldn't check: x")
    assert "CW41234567" in embed.description and _fields(embed)["eShop Account"] == "Couldn't check: x"


@pytest.fixture
def run(monkeypatch):
    monkeypatch.setattr(cc, "SimpleCtrDevice", object())
    monkeypatch.setattr(cc, "json_from_essential", lambda data: "{}")
    monkeypatch.setattr(cc, "check_eshop", lambda console: ESHOP)
    monkeypatch.setattr(cc, "helpee_id", lambda channel: 5)

    def _run(search=None, name=None, data=b"", saved=None, soaper=None):
        said, serials = [], []

        async def respond(text=None, embed=None, ephemeral=False):
            assert ephemeral
            said.append(embed or text)

        async def check_serial(ctx, serial, missing=None):
            serials.append((serial, missing))

        async def read():
            return data

        async def defer(ephemeral):
            pass

        monkeypatch.setattr(cc, "load_essential", lambda channel, user: saved)
        cog = cc.ConsoleCheckCog(SimpleNamespace(get_cog=lambda name: SimpleNamespace(check_serial=check_serial)))
        file = SimpleNamespace(filename=name, size=len(data), read=read) if name else None
        ctx = SimpleNamespace(channel=SimpleNamespace(id=1), author=None, respond=respond, defer=defer)
        if soaper is None:
            asyncio.run(cog._check(ctx, search, file))
        else:
            monkeypatch.setattr(cc, "_is_soaper", lambda member: soaper)
            asyncio.run(cog._check_slash(ctx, file))
        return said, serials

    return _run


def test_file_then_serial_then_the_channels_own(run):
    assert run(name="essential.exefs", data=ESSENTIAL)[0][0].title == "🖥️ Console Check"
    assert run(search="CW412345678") == ([], [("CW412345678", None)])  # .checkserial with a serial still works
    assert run(saved=ESSENTIAL)[0][0].title == "🖥️ Console Check"
    assert run() == ([], [(None, cc.NOTHING_GIVEN)])
    assert "link must be" in run(search="https://example.com/x")[0][0]


def test_nintendo_error_still_shows_the_serial(run, monkeypatch):
    def fail(console):
        raise RuntimeError("no answer")

    monkeypatch.setattr(cc, "check_eshop", fail)
    embed = run(name="a.json", data=CONSOLE_JSON)[0][0]
    assert "CW41234567" in embed.description and "no answer" in _fields(embed)["eShop Account"]


def test_old_names_are_for_soapers_only(run):
    assert run(name="SecureInfo_A", data=SECINFO, soaper=False)[0] == ["You must be a Soaper or higher to use this."]
    assert "Not checked" in _fields(run(name="SecureInfo_A", data=SECINFO, soaper=True)[0][0])["eShop Account"]
