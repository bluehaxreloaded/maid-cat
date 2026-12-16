from serial import check_digit, clean_serial, describe_serial, find_serial, read_serial, serials_match


def test_check_digit():
    assert check_digit("12345678") == 4
    assert check_digit("00000000") == 0


def test_read_serial_with_correct_check_digit():
    info = read_serial("YJM123456784")
    assert info.model == "New 3DS"
    assert info.region == "JPN"
    assert info.known_region_code
    assert info.check_digit_ok
    assert describe_serial(info) == "New 3DS · JPN"


def test_read_serial_with_wrong_check_digit():
    assert not read_serial("YJM123456785").check_digit_ok


def test_read_serial_without_check_digit_is_fine():
    info = read_serial("YJM12345678")
    assert info.check_digit is None
    assert info.check_digit_ok


def test_read_serial_rejects_other_text():
    assert read_serial("hello") is None
    assert read_serial("YJM1234") is None


def test_clean_serial_fixes_typos_and_spaces():
    assert clean_serial("yjm 1234567 8 4") == "YJM123456784"
    assert clean_serial("YJMO234567I4") == "YJM023456714"


def test_unusual_region_codes():
    assert read_serial("YUH12345678").unusual
    assert not read_serial("YJM12345678").unusual


def test_jg_region_code_is_known():
    info = read_serial("NJG10145412")
    assert info.known_region_code
    assert not info.unusual
    assert describe_serial(info) == "New 2DS XL · JPN"


def test_ke_region_code_is_known():
    info = read_serial("NKE100227758")
    assert info.known_region_code
    assert info.check_digit_ok
    assert describe_serial(info) == "New 2DS XL · KOR"


def test_find_serial():
    assert find_serial("my serial is YJM123456784 thanks") == "YJM123456784"
    assert find_serial("no serial here") is None
    assert find_serial(None) is None


def test_serials_match_allows_one_extra_check_digit():
    assert serials_match("YJM123456784", "YJM12345678")
    assert serials_match("YJM12345678", "YJM123456784")
    assert serials_match(" yjm12345678 ", "YJM12345678")
    assert not serials_match("YJM12345679", "YJM12345678")
    assert not serials_match("YJM1234567845", "YJM12345678")
    assert not serials_match("", "YJM12345678")


def test_typed_letter_o_after_prefix_is_a_zero():
    assert read_serial("CWO12345678").serial == "CW012345678"


def test_unknown_model_and_region_letters():
    for serial in ("HV412607576", "GW412607576", "AX412607576"):
        info = read_serial(serial)
        assert info.model is None or info.region is None


def test_other_region_secinfo():
    from serial import other_region_secinfo, other_region_note
    # Japanese Old 3DS XL whose SecureInfo came from a US one
    assert other_region_secinfo("SJH10230522", "SW41062719")
    assert other_region_secinfo("SJH102305225", "SW41062719")  # with the sticker's check digit
    assert not other_region_secinfo("SW41062719", "SW41062719")  # same region is a plain typo or match
    assert not other_region_secinfo("YJH10230522", "SW41062719")  # different model isn't this
    assert not other_region_secinfo("not a serial", "SW41062719")
    assert "didn't match their essential.exefs" in other_region_note("SJH10230522", "SW41062719")
