from eshop_check import eshop_text


def test_account_in_a_region():
    text = eshop_text({"has_account": True, "region": "USA", "country": "US", "expired": False, "console_region": "JPN"})
    assert text == "Account in USA (US)\n-# Console from JPN"


def test_expired_registration():
    text = eshop_text({"has_account": True, "region": "EUR", "country": None, "expired": True, "console_region": None})
    assert text == "Account in EUR, registration expired"


def test_no_account():
    text = eshop_text({"has_account": False, "region": "USA", "country": "US", "expired": False, "console_region": "USA"})
    assert text == "No eShop account\n-# Console from USA"
