from status_board import BAD, DONOR_COOLDOWN_SECONDS, GOOD, WARN, donor_counts, status_embeds, slot_of, SLOTS, leaderboard_for_board, LEADERBOARD_TITLE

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


def _embeds(**changes):
    args = dict(soap_cat_age=30, db_ok=True, queue={"soap": 3, "manual": 1, "nnid": 0},
                today={"soap": 12, "nnid": 1}, donors={"ready": 4, "cooling": 2, "busy": 0, "off": 0},
                median_wait=95)
    args.update(changes)
    return status_embeds(**args)


def test_all_good_is_green():
    embeds = _embeds()
    assert embeds[0].color == GOOD
    assert "Soapy** is online" in embeds[0].description
    assert [e.title for e in embeds] == ["🫧 Bluehax Status", "📬 Open Channels", "✅ Done Today", "🎁 Donor Consoles", "⏱️ Typical Wait"]
    assert "Updates every minute" in embeds[-1].footer.text and embeds[-1].timestamp


def test_soapy_down_is_red():
    assert _embeds(soap_cat_age=600)[0].color == BAD
    assert "Soapy** is down" in _embeds(soap_cat_age=600)[0].description
    assert _embeds(soap_cat_age=None)[0].color == BAD


def test_no_ready_donors_is_orange():
    assert _embeds(donors={"ready": 0, "cooling": 5, "busy": 0, "off": 1})[0].color == WARN


def test_database_down_leaves_out_what_it_cant_know():
    embeds = _embeds(db_ok=False, soap_cat_age=None, donors=None, median_wait=None)
    assert embeds[0].color == BAD
    assert "can't be checked" in embeds[0].description
    assert [e.title for e in embeds] == ["🫧 Bluehax Status", "📬 Open Channels", "✅ Done Today"]


class _Msg:
    def __init__(self, content="", title=None):
        import discord
        self.content = content
        self.embeds = [discord.Embed(title=title)] if title else []


def test_board_messages_are_recognized_in_order():
    messages = [_Msg("## 📈 SOAPs and NNIDs, Last 30 Days\nLoading..."), _Msg("## ⏱️ SOAP Wait Times\n..."),
                _Msg(title="🏆 Top Soapers"), _Msg(title="🫧 Bluehax Status")]
    assert [slot_of(m) for m in messages] == SLOTS
    assert [slot_of(m) for m in messages[::-1]] != SLOTS


def test_leaderboard_retitled():
    import discord
    embed = discord.Embed(title="🏅 Soaper Leaderboard · Past 30 Days", description="🥇 **a**")
    embed.set_footer(text="10 SOAPs")
    out = leaderboard_for_board(embed)
    assert out.title == LEADERBOARD_TITLE
    assert out.description.startswith("-# Past 30 Days\n")
    assert out.footer.text == "10 SOAPs · Updates every 30 minutes"
