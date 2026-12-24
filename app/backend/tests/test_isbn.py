from app.services.isbn import is_serial_barcode, validate_isbn


def test_valid_ean13():
    r = validate_isbn("9787117363310")
    assert r.valid and r.isbn13 == "9787117363310"
    assert r.isbn10 == "7117363312"
    assert r.raw_isbn == "9787117363310"


def test_hyphen_and_space_cleaning_keeps_raw():
    r = validate_isbn("978-7-117-22162-7")
    assert r.valid
    assert r.isbn13 == "9787117221627"
    assert r.raw_isbn == "978-7-117-22162-7"


def test_isbn10_conversion():
    r = validate_isbn("0-306-40615-2")
    assert r.valid
    assert r.isbn13 == "9780306406157"
    assert r.isbn10 == "0306406152"


def test_isbn10_with_x():
    # 0-8044-2957-X -> 9780804429573
    r = validate_isbn("080442957X")
    assert r.valid
    assert r.isbn13 == "9780804429573"
    assert r.isbn10 == "080442957X"


def test_invalid_check_digit():
    r = validate_isbn("9787117363311")
    assert not r.valid
    assert r.error_code == "INVALID_ISBN"
    assert "校验位" in (r.error_message or "")


def test_non_book_ean13_rejected():
    r = validate_isbn("6901234567892")
    assert not r.valid
    assert r.error_code == "NOT_BOOK_BARCODE"


def test_977_periodical_barcode_accepted():
    # 977 + ISSN(7 位) + 期号(2 位) + EAN-13 校验位
    r = validate_isbn("9771000123457")
    assert r.valid and r.isbn13 == "9771000123457"
    assert r.isbn10 is None
    assert r.raw_isbn == "9771000123457"
    assert is_serial_barcode(r.isbn13) is True
    assert is_serial_barcode("9787117363310") is False


def test_977_periodical_bad_check_digit_rejected():
    r = validate_isbn("9771000123458")
    assert not r.valid
    assert r.error_code == "INVALID_ISBN"
    assert "校验位" in (r.error_message or "")


def test_short_or_empty():
    assert not validate_isbn("").valid
    assert not validate_isbn("   ").valid
    assert validate_isbn("978711736331").error_code == "INVALID_ISBN"
    assert not validate_isbn("abc").valid
