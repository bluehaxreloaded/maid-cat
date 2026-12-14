"""The numbers behind .stats charts (drawing itself is checked by eye)."""

from collections import Counter
from datetime import date, datetime, timedelta

from stats import activity_series, fold, method_counts, pick_chart_and_period, serial_groups


def _row(kind="SOAP", at=datetime(2026, 12, 10, 12), serial=None, outcome="transfer", method="automatic"):
    return {"kind": kind, "completed_at": at, "serial": serial, "outcome": outcome, "method": method}


def test_week_has_a_point_for_every_day_even_empty_ones():
    rows = [_row(at=datetime(2026, 12, 14, 3)), _row(kind="NNID", at=datetime(2026, 12, 9))]
    buckets, counts = activity_series(rows, "week", date(2026, 12, 14))
    assert buckets[0] == date(2026, 12, 8) and buckets[-1] == date(2026, 12, 14) and len(buckets) == 7
    assert counts["SOAP"] == [0, 0, 0, 0, 0, 0, 1]
    assert counts["NNID"] == [0, 1, 0, 0, 0, 0, 0]


def test_year_is_weekly_and_all_time_is_monthly():
    buckets, _ = activity_series([], "year", date(2026, 12, 14))
    assert all(b.weekday() == 0 for b in buckets) and buckets[-1] == date(2026, 12, 14)
    buckets, counts = activity_series([_row(at=datetime(2026, 10, 3))], "all", date(2026, 12, 14))
    assert buckets == [date(2026, 10, 1), date(2026, 11, 1), date(2026, 12, 1)]
    assert counts["SOAP"] == [1, 0, 0]


def test_fold_keeps_the_biggest_and_adds_up_the_rest():
    counts = Counter({"a": 10, "b": 8, "c": 6, "d": 4, "e": 3, "f": 2, "g": 1})
    assert fold(counts) == [("a", 10), ("b", 8), ("c", 6), ("d", 4), ("e", 3), ("Other", 3)]
    assert fold(Counter({"a": 1})) == [("a", 1)]


def test_serial_groups_and_methods():
    rows = [
        _row(serial="CW412345678"),
        _row(serial="EA12345678", outcome="lottery"),
        _row(serial=None, method="manual"),
        _row(kind="NNID", serial="CW412345678"),
    ]
    regions, unknown = serial_groups(rows, "region")
    assert sum(regions.values()) == 2 and unknown == 1
    assert method_counts(rows) == Counter({"Automatic": 1, "Lottery": 1, "Manual": 1})


def test_chart_and_period_in_either_order():
    assert pick_chart_and_period(None, None) == ("activity", "month")
    assert pick_chart_and_period("regions", None) == ("regions", "month")
    assert pick_chart_and_period("year", None) == ("activity", "year")
    assert pick_chart_and_period("year", "Regions") == ("regions", "year")
    assert pick_chart_and_period("pies", None) == (None, None)


def test_wait_parts():
    from stats import _wait_parts

    opened = datetime(2026, 12, 10, 12, 0)
    assert _wait_parts({"created_at": opened, "essential_uploaded_at": datetime(2026, 12, 10, 12, 10),
                        "completed_at": datetime(2026, 12, 10, 12, 25)}) == {"total": 25, "helpee": 10, "soaper": 15}
    # Older channels have no upload time, so only the total
    assert _wait_parts({"created_at": opened, "essential_uploaded_at": None,
                        "completed_at": datetime(2026, 12, 10, 12, 30)}) == {"total": 30}
    # A channel reopened weeks later isn't a wait
    assert _wait_parts({"created_at": opened, "essential_uploaded_at": None,
                        "completed_at": datetime(2027, 1, 30)}) == {}


def test_wait_series_takes_the_median_and_leaves_gaps():
    import math
    from stats import wait_series

    def row(day, minutes):
        opened = datetime(2026, 12, day, 12)
        return {"created_at": opened, "essential_uploaded_at": None,
                "completed_at": opened + timedelta(minutes=minutes)}

    buckets, medians = wait_series([row(14, 10), row(14, 30), row(14, 200), row(12, 5)], "week", date(2026, 12, 14))
    assert medians["total"][-1] == 30 and medians["total"][-3] == 5
    assert math.isnan(medians["total"][0]) and all(math.isnan(v) for v in medians["helpee"])


def test_duration_text():
    from stats import duration_text

    assert duration_text(17.4) == "17m"
    assert duration_text(150) == "2.5h"
    assert duration_text(60 * 72) == "3.0d"


def test_donor_pool():
    from stats import donor_pool

    assert donor_pool("blue_11") == "blue"
    assert donor_pool("blueness_2") == "blueness"
    assert donor_pool("ruegore-24") == "ruegore"
    assert donor_pool("spare") == "spare"
    assert donor_pool("42") == "42"


def test_returning_counts_use_all_history():
    from stats import returning_counts

    def soap(user, day):
        return {"user_id": user, "completed_at": datetime(2026, 12, day)}

    history = [soap(1, 1), soap(1, 2), soap(1, 3), soap(1, 10), soap(2, 11), soap(3, 2), soap(3, 12)]
    counts = returning_counts(history, datetime(2026, 12, 10))
    assert counts == Counter({"4th+": 1, "1st SOAP": 1, "2nd or 3rd": 1})
    assert sum(returning_counts(history, None).values()) == 7


def test_change_text():
    from stats import change_text

    assert change_text(12, 10) == "up 20% vs before"
    assert change_text(5, 10) == "down 50% vs before"
    assert change_text(10, 10) == "same as before"
    assert change_text(3, 0) == "none before"
    assert change_text(0, 0) == ""


def test_times_are_shown_in_pacific_time():
    from stats import to_local, to_utc

    # Winter is 8 hours behind UTC, summer 7
    assert to_local(datetime(2026, 12, 14, 7, 30)) == datetime(2026, 12, 13, 23, 30)
    assert to_local(datetime(2026, 7, 1, 7, 30)) == datetime(2026, 7, 1, 0, 30)
    assert to_utc(datetime(2026, 12, 14, 0, 0)) == datetime(2026, 12, 14, 8, 0)


def test_hour_text_uses_am_and_pm():
    from stats import hour_text

    assert [hour_text(h) for h in (0, 3, 11, 12, 15, 23)] == ["12 AM", "3 AM", "11 AM", "12 PM", "3 PM", "11 PM"]
