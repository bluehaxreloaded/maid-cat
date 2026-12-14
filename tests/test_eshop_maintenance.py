from datetime import datetime, timezone

import eshop_maintenance as em


def entry(title, platform="nintendo 3DS", begin="Tuesday, December 15, 2026  1 :00 PM",
          end="Wednesday, December 16, 2026  3 :00 AM", status="0"):
    return {"software_title": title, "platform": [platform], "begin": begin, "end": end, "event_status": status}


def utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


def test_parse_time_is_pacific():
    assert em.parse_time("Tuesday, December 15, 2026  1 :00 PM") == utc(2026, 12, 15, 21, 0)
    assert em.parse_time("Sunday, December 13, 2026 10 :28 PM") == utc(2026, 12, 14, 6, 28)
    assert em.parse_time("") is None
    assert em.parse_time("soon") is None


def test_only_3ds_eshop_counts():
    during = utc(2026, 12, 16, 1, 0)
    assert em.current_maintenance({"temporary_maintenances": [entry("Online Play (Nintendo 3DS, Wii U)")]}, during) is None
    assert em.current_maintenance({"temporary_maintenances": [entry("Nintendo eShop", platform="Nintendo Switch")]}, during) is None
    found = em.current_maintenance({"temporary_maintenances": [entry("Nintendo eShop (Wii U, Nintendo 3DS)")]}, during)
    assert found["end"] == utc(2026, 12, 16, 11, 0)


def test_timing():
    feed = {"temporary_maintenances": [entry("Nintendo eShop")]}
    assert em.current_maintenance(feed, utc(2026, 12, 15, 20, 59)) is None  # not started
    assert em.current_maintenance(feed, utc(2026, 12, 16, 11, 5)) is not None  # just ended, still waiting a bit
    assert em.current_maintenance(feed, utc(2026, 12, 16, 11, 11)) is None
    done = {"temporary_maintenances": [entry("Nintendo eShop", status=em.DONE_STATUS)]}
    assert em.current_maintenance(done, utc(2026, 12, 16, 1, 0)) is None  # Nintendo says it ended early


def test_outage_with_no_end():
    feed = {"operational_statuses": [entry("Nintendo eShop", end="")]}
    found = em.current_maintenance(feed, utc(2026, 12, 20))
    assert found["end"] is None
    assert "hasn't said" in em.ends_text(found)
