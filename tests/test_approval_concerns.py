"""Start SOAP asks "are you sure?" only for requests with real warnings, not small case notes."""

import discord

from soap_automation import approval_concerns


def _request(**fields) -> discord.Embed:
    embed = discord.Embed(title="🧼 SOAP Request")
    defaults = {
        "Serial Number": "`YJM12345678`",
        "Signed by Nintendo": "✅ Yes",
        "Account Created": "<t:0:f> (<t:0:R>)",
        "Case Notes": "None",
    }
    for name, value in {**defaults, **fields}.items():
        embed.add_field(name=name, value=value)
    return embed


def test_clean_request_has_no_concerns():
    assert approval_concerns(_request()) == []
    assert approval_concerns(None) == []


def test_small_case_notes_are_not_concerns():
    notes = "- Needed help finding their serial number (step 1)\n- Entered a serial number in the wrong format: `YJM1`"
    assert approval_concerns(_request(**{"Case Notes": notes})) == []


def test_warnings_are_concerns():
    concerns = approval_concerns(_request(**{
        "Account Created": "⚠️ <t:0:f> (<t:0:R>)",
        "Signed by Nintendo": "❌ No",
        "Serial Number": "`SUF103430247`",
        "Serial History": "⚠️ Also SOAPed for <@1> <t:0:f> (<t:0:R>)",
        "Restrictions": "⛔ Restricted right now\nRestricted 1 time in total",
        "Case Notes": "- Serial number didn't match their essential.exefs: entered `YJM101041032`",
    }))
    assert concerns == [
        "Their Discord account is less than 7 days old",
        "This serial was also SOAPed for someone else",
        "They're restricted right now",
        "Their essential.exefs isn't signed by Nintendo",
        "Unusual region code `UF`",
        "Their serial didn't match their essential.exefs",
    ]


def test_helpee_left_is_a_concern():
    concerns = approval_concerns(_request(**{"Helpee Left": "⚠️ They left the server <t:0:R>"}))
    assert concerns == ["They left the server"]


def test_same_region_change_is_a_concern():
    notes = "- Said they changed their console to USA, the same region as their serial"
    assert approval_concerns(_request(**{"Case Notes": notes})) == [
        "They said they changed to the region their serial is already from"
    ]


def test_region_answers_that_are_concerns():
    from soap_automation import NOT_CHANGED_NOTE, UNSURE_REGION_NOTE

    def concerns(note):
        return approval_concerns(_request(**{"Case Notes": f"- {note}"}))

    assert concerns(NOT_CHANGED_NOTE) == ["They said they haven't region changed their console"]
    assert concerns(f"{NOT_CHANGED_NOTE} [Resolved]") == []
    assert concerns(UNSURE_REGION_NOTE) == ["They aren't sure which region they changed to"]
    assert concerns("Said they changed their console to Korea") == []


def test_serial_region_group():
    from serial import read_serial
    from soap_automation import serial_region_group

    assert serial_region_group(read_serial("CW12345678")) == "USA"
    assert serial_region_group(read_serial("YJM12345678")) == "Japan"
    assert serial_region_group(read_serial("SEF12345678")) == "Europe"
    assert serial_region_group(read_serial("SAF12345678")) == "Europe"
    assert serial_region_group(read_serial("SKF12345678")) == "Korea"
    assert serial_region_group(read_serial("CB12345678")) == "USA"
    assert serial_region_group(read_serial("CS12345678")) == "USA"


def test_soap_count_flag():
    from soap_automation import soap_count_flag

    assert soap_count_flag({"soaps_week": 1, "soaps_month": 1}) is None
    assert soap_count_flag({"soaps_week": 2, "soaps_month": 2}) == "🔸 This would be their 3rd SOAP in the last 7 days"
    assert soap_count_flag({"soaps_week": 1, "soaps_month": 3}) == "⚠️ This would be their 4th SOAP in the last 30 days"
    assert soap_count_flag({"soaps_week": 3, "soaps_month": 3}).startswith("⚠️")


def test_soap_count_warning_is_a_concern():
    transfers = "**4** SOAPs, **0** NNID transfers\n⚠️ This would be their 5th SOAP in the last 30 days"
    assert approval_concerns(_request(**{"Previous Transfers": transfers})) == [
        "This would be their 5th SOAP in the last 30 days"
    ]
    small = "**2** SOAPs, **0** NNID transfers\n🔸 This would be their 3rd SOAP in the last 7 days"
    assert approval_concerns(_request(**{"Previous Transfers": small})) == []


def test_possible_alt():
    from datetime import datetime, timedelta, timezone
    from soap_automation import possible_alt_text

    at = datetime(2026, 12, 13, 7, 17, tzinfo=timezone.utc)
    text = possible_alt_text({"user_id": 5, "attempted_at": at, "what": "created", "gap": timedelta(minutes=3)})
    assert text.startswith("⚠️ Their Discord account was made 3 minutes after <@5> was blocked")
    assert approval_concerns(_request(**{"Possible Alt": text})) == ["They could be an alt of a restricted user"]


def _queue_embed(console):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from soap_automation import soap_queue_embed

    old = datetime.now(timezone.utc) - timedelta(days=400)
    member = SimpleNamespace(mention="<@1>", name="helpee", created_at=old, joined_at=old)
    return soap_queue_embed(member, None, "YJM12345678", [], True, console=console)


def test_new_console_is_just_its_id():
    embed = _queue_embed({"id": "ab12cd34ef56", "others": [], "other_serials": []})
    field = next(f for f in embed.fields if f.name == "Console")
    assert field.value == "`ab12cd34ef56`" and field.inline
    assert embed.color == discord.Color.blue()
    assert approval_concerns(embed) == []


def test_console_seen_before_is_flagged():
    from datetime import datetime

    seen = datetime(2026, 12, 1)
    embed = _queue_embed({
        "id": "ab12cd34ef56",
        "others": [
            {"user_id": 7, "serial": "CW412345678", "last_seen": seen, "restricted": True},
            {"user_id": 8, "serial": "CW412345678", "last_seen": seen, "restricted": False},
        ],
        "other_serials": [{"serial": "CW412345678", "restricted": True}, {"serial": "EA11111111", "restricted": False}],
    })
    field = next(f for f in embed.fields if f.name == "Console")
    assert not field.inline
    assert field.value.splitlines()[1] == "⛔ Also uploaded by <@7>, who is restricted (<t:1796083200:f>)"
    assert embed.color == discord.Color.orange()
    assert approval_concerns(embed) == [
        "Their console was uploaded by a restricted user",
        "Their console was seen with a restricted serial",
        "Their console was uploaded by someone else",
        "Their console was seen with a different serial",
    ]


def test_resolved_mismatch_is_not_a_concern():
    first = "- Serial number didn't match their essential.exefs: entered `YJM101041032`"
    again = "- Re-entered serial number still didn't match their essential.exefs: `YJM101041033`"
    resolved = " [Resolved]"
    assert approval_concerns(_request(**{"Case Notes": f"{first}{resolved}\n{again}{resolved}"})) == []
    assert approval_concerns(_request(**{"Case Notes": f"{first}{resolved}\n{again}"})) == [
        "Their serial didn't match their essential.exefs"
    ]
