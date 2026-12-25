from eshop_check import eshop_text


def result(**changes):
    return {"has_account": True, "region": "USA", "country": "US", "expired": False, "console_region": "JPN", **changes}


def test_console_region_is_not_repeated():
    assert eshop_text(result(), "NJG10145412") == "Account in USA (US)"
    assert eshop_text(result(console_region="USA"), "CS12345678") == "Account in USA (US)"
    assert eshop_text(result(console_region="EUR"), "SAF12345678") == "Account in USA (US)"
    assert eshop_text(result(console_region="AUS"), "SAF12345678") == "Account in USA (US)"


def test_console_region_is_shown_when_the_serial_says_otherwise():
    note = "\n-# essential.exefs says the console is JPN"
    assert eshop_text(result(), "CW42144832") == "Account in USA (US)" + note
    assert eshop_text(result(), None) == "Account in USA (US)" + note


def test_expired_registration():
    text = eshop_text(result(region="EUR", country=None, expired=True, console_region=None))
    assert text == "Account in EUR, registration expired"


def test_no_account():
    assert eshop_text(result(has_account=False), "NJG10145412") == "No eShop account"
