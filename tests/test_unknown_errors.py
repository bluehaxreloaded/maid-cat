from datetime import datetime

from unknown_errors import code_line, group_reports


def _row(code, user, day, channel=None):
    return {"code": code, "user_id": user, "channel_id": channel, "reported_at": datetime(2026, 12, day)}


def test_group_reports_counts_and_leaves_out_known_codes():
    rows = [_row("001-0112", 1, 1), _row("001-0112", 2, 3, channel=9), _row("001-0112", 1, 2),
            _row("123-4567", 3, 5), _row("022-2511", 4, 6)]
    entries = group_reports(rows, known=lambda code: code == "022-2511")
    assert [e["code"] for e in entries] == ["001-0112", "123-4567"]
    assert entries[0]["count"] == 3
    assert entries[0]["people"] == {1, 2}
    assert entries[0]["last"]["channel_id"] == 9


def test_code_line():
    entry = {"code": "123-4567", "count": 1, "people": {3}, "last": _row("123-4567", 3, 5)}
    line = code_line(entry)
    assert line.startswith("`123-4567` reported **1** time by 1 person, last <t:")
    assert " in <#" not in line
