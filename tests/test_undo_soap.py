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
