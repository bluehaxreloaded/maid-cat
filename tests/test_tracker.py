"""The names the counter voice channels get."""

from tracker import nnid_tracker_name, soap_tracker_name


def test_soap_tracker_name_puts_the_count_in_the_middle():
    assert soap_tracker_name(5524) == "🧼 5524 SOAPs"
    assert soap_tracker_name(0) == "🧼 0 SOAPs"


def test_nnid_tracker_name_puts_the_count_in_the_middle():
    assert nnid_tracker_name(70) == "🔄 70 NNIDs"
