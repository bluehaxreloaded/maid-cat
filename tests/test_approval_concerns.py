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


def test_serial_region_group():
    from serial import read_serial
    from soap_automation import serial_region_group

    assert serial_region_group(read_serial("CW12345678")) == "USA"
    assert serial_region_group(read_serial("YJM12345678")) == "Japan"
    assert serial_region_group(read_serial("SEF12345678")) == "Europe"
    assert serial_region_group(read_serial("SAF12345678")) == "Europe"
    assert serial_region_group(read_serial("SKF12345678")) is None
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
