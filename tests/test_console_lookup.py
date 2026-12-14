"""What .console searches for, and the one-line console summaries on .helpee and .serialhistory."""

from datetime import datetime

import records
from tracking import console_query


def test_user_and_channel_mentions():
    assert console_query("<@123456789012345678>") == {"user_ids": (123456789012345678,)}
    assert console_query("<@!123456789012345678>") == {"user_ids": (123456789012345678,)}
    assert console_query("<#123456789012345678>") == {"channel_ids": (123456789012345678,)}


def test_bare_id_could_be_a_user_or_a_channel():
    assert console_query("123456789012345678") == {
        "user_ids": (123456789012345678,),
        "channel_ids": (123456789012345678,),
    }


def test_serial_and_console_id():
    assert console_query("CW412345678") == {"serial": "CW412345678"}
    assert console_query("AB12CD34EF56") == {"prefix": "ab12cd34ef56"}
    # Looks like both a serial and the start of a console ID, so both are searched
    assert console_query("EA12345678") == {"serial": "EA12345678", "prefix": "ea12345678"}


def test_nonsense_finds_nothing():
    assert console_query("hello") == {}
    assert console_query("abc") == {}


def _sighting(user_id, serial, restricted=False):
    return {
        "user_id": user_id,
        "serial": serial,
        "serial_base": records.serial_base(serial),
        "restricted": restricted,
        "last_seen": datetime(2026, 12, 1),
    }


def test_summary_for_a_user():
    console = {"fingerprint": "ab12cd34ef56" + "0" * 52, "sightings": [_sighting(1, "CW412345678")]}
    assert records.console_summary(console, for_user=1) == "`ab12cd34ef56`"
    console["sightings"] += [_sighting(2, "EA11111111", restricted=True)]
    assert records.console_summary(console, for_user=1) == (
        "`ab12cd34ef56` · ⚠️ also uploaded by <@2> ⛔ · ⚠️ seen with `CW412345678`, `EA11111111`"
    )


def test_summary_for_a_serial():
    console = {"fingerprint": "ab12cd34ef56" + "0" * 52, "sightings": [_sighting(1, "CW412345678")]}
    assert records.console_summary(console, for_serial="CW41234567") == "`ab12cd34ef56` · uploaded by <@1>"
    console["sightings"] += [_sighting(2, "EA11111111")]
    assert records.console_summary(console, for_serial="CW41234567") == (
        "`ab12cd34ef56` · ⚠️ uploaded by <@1>, <@2> · ⚠️ also seen with `EA11111111`"
    )
