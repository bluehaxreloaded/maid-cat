import support_links as sl


def links(*rows):
    return [{"id": i, "section": s, "label": l, "url": u} for i, (s, l, u) in enumerate(rows, 1)]


def test_sections_keep_their_order():
    embed = sl.links_embed(links(
        ("📖 Guides", "Guide", "https://a"),
        ("💬 Reddit", "r/3DS", "https://b"),
        ("📖 Guides", "Wiki", "https://c"),
    ))
    assert [f.name for f in embed.fields] == ["📖 Guides", "💬 Reddit"]
    assert embed.fields[0].value == "• [Guide](https://a)\n• [Wiki](https://c)"


def test_long_sections_split_under_the_field_limit():
    rows = [("📖 Guides", f"Link {i}", f"https://example.com/{'x' * 80}/{i}") for i in range(30)]
    embed = sl.links_embed(links(*rows))
    assert len(embed.fields) > 1
    assert all(len(f.value) <= sl.FIELD_LIMIT for f in embed.fields)
    assert sum(f.value.count("\n") + 1 for f in embed.fields) == 30


def test_empty():
    assert sl.links_embed([]).fields[0].name == "Coming soon"
    assert "addlink" not in str(sl.links_embed([]).to_dict())


def test_parse_label():
    assert sl.parse_label("Pretendo | 🎮 Discord servers", None) == ("Pretendo", "🎮 Discord servers")
    assert sl.parse_label("Pretendo", None) == ("Pretendo", None)
    assert sl.parse_label("A | B", "Given") == ("A | B", "Given")


def test_find_link():
    rows = links(("x", "r/3dspiracy", "https://b"), ("x", "r/3dspiracy wiki", "https://c"))
    assert [l["id"] for l in sl.find_link(rows, "R/3DSPIRACY")] == [1]  # exact name wins
    assert [l["id"] for l in sl.find_link(rows, "<https://c>")] == [2]
    assert len(sl.find_link(rows, "3dspiracy")) == 2
    assert sl.find_link(rows, "nothing") == []
