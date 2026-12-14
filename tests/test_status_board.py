from status_board import BAD, DONOR_COOLDOWN_SECONDS, GOOD, WARN, donor_counts, status_embed

NOW = 2_000_000_000


def test_donor_counts():
    rows = [
        {"status": 0, "last_transferred": NOW - DONOR_COOLDOWN_SECONDS - 1},
        {"status": 0, "last_transferred": NOW - 60},
        {"status": 0, "last_transferred": None},
        {"status": 5, "last_transferred": 0},
        {"status": 1, "last_transferred": 0},
        {"status": 3, "last_transferred": 0},
    ]
    assert donor_counts(rows, NOW) == {"ready": 2, "cooling": 1, "busy": 1, "off": 2}


def _embed(**changes):
    args = dict(soap_cat_age=30, db_ok=True, queue={"soap": 3, "manual": 1, "nnid": 0},
                today={"soap": 12, "nnid": 1}, donors={"ready": 4, "cooling": 2, "busy": 0, "off": 0},
                median_wait=95)
    args.update(changes)
    return status_embed(**args)


def test_all_good_is_green():
    embed = _embed()
    assert embed.color == GOOD
    assert "Soapy** is up" in embed.fields[0].value
    assert [f.name for f in embed.fields] == ["Services", "Open channels", "Done today", "Donors", "Typical wait"]


def test_soapy_down_is_red():
    embed = _embed(soap_cat_age=600)
    assert embed.color == BAD
    assert "Soapy** is down" in embed.fields[0].value
    assert _embed(soap_cat_age=None).color == BAD


def test_no_ready_donors_is_orange():
    assert _embed(donors={"ready": 0, "cooling": 5, "busy": 0, "off": 1}).color == WARN


def test_database_down_leaves_out_what_it_cant_know():
    embed = _embed(db_ok=False, soap_cat_age=None, donors=None, median_wait=None)
    assert embed.color == BAD
    assert "can't be checked" in embed.fields[0].value
    assert [f.name for f in embed.fields] == ["Services", "Open channels", "Done today"]
