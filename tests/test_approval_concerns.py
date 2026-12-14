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
