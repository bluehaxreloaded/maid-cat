from datetime import datetime

from undo_soap import transfer_lines


def _transfer(**changes):
    transfer = {"user_id": 1, "outcome": "transfer", "method": "manual", "soaper_id": None, "serial": None,
                "donor": None, "completed_at": datetime(2026, 12, 14, 8, 0)}
    transfer.update(changes)
    return transfer


def test_transfer_lines_leave_out_what_is_missing():
    lines = transfer_lines(_transfer())
    assert lines == ["**Helpee:** <@1>", "**Done:** <t:1797235200:f> (<t:1797235200:R>)", "**How:** Manual"]


def test_transfer_lines_show_everything_recorded():
    lines = transfer_lines(_transfer(outcome="lottery", soaper_id=2, serial="YJM12345678", donor="blue_3"))
    assert "**How:** Lottery" in lines
    assert "**Soaper:** <@2>" in lines
    assert "**Serial:** `YJM12345678`" in lines
    assert "**Donor:** `blue_3`" in lines


def test_json_serial_reads_the_secinfo():
    import base64
    import json

    from undo_soap import json_serial

    secinfo = bytes(0x102) + b"yjm12345678".ljust(0xF, b"\x00")
    assert json_serial(json.dumps({"secureinfo": base64.b64encode(secinfo).decode()})) == "YJM12345678"


def test_original_region_fills_in_country_and_language():
    import json

    from undo_soap import original_region

    assert original_region(json.dumps({"region": "JPN", "language": "ja"})) == ("JPN", "JP", "ja")
    assert original_region(json.dumps({"region": "EUR", "country": "DE", "language": "de"})) == ("EUR", "DE", "de")
