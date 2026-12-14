import json

from donor_upload import NAME_MAX, clean_json, name_prefix, next_donor_name, other_region, valid_donor


def test_name_prefix_keeps_letters_and_numbers():
    assert name_prefix("Ruegore") == "ruegore"
    assert name_prefix("a.b_c-9") == "abc9"


def test_name_prefix_falls_back_when_nothing_is_left():
    assert name_prefix("..__") == "donor"


def test_next_donor_name_counts_past_the_highest():
    assert next_donor_name("blue", ["blue_1", "blue_11", "blueness_40", "blue_x"]) == "blue_12"


def test_next_donor_name_starts_at_one():
    assert next_donor_name("aidenkt", []) == "aidenkt_1"


def test_next_donor_name_fits_the_column():
    name = next_donor_name("a" * 40, ["a" * 21 + "_99"])
    assert len(name) <= NAME_MAX
    assert name.endswith("_1")


def test_other_region():
    assert other_region("USA") == ("JPN", "JP", "ja")
    assert other_region("EUR") == ("USA", "US", "en")
    assert other_region("JPN") == ("USA", "US", "en")


def _donor(**changes):
    donor = {"otp": "a" * 344, "msed": "b" * 384, "region": "USA", "titles": [1, 2]}
    donor.update(changes)
    return json.dumps(donor)


def test_valid_donor():
    assert valid_donor(_donor())
    assert valid_donor(_donor(msed="b" * 428))
    assert not valid_donor(_donor(msed="b" * 10))
    assert not valid_donor(_donor(region="US"))
    assert not valid_donor(json.dumps({"otp": "a" * 344}))
    assert not valid_donor("not json")


def test_clean_json_drops_titles():
    assert "titles" not in json.loads(clean_json(_donor()))
    assert json.loads(clean_json(json.dumps({"region": "USA"}))) == {"region": "USA"}
