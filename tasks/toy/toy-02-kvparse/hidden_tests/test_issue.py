from kvconf import parse


def test_value_with_equals_is_kept():
    assert parse("url = https://example.com/?a=1&b=2") == {
        "url": "https://example.com/?a=1&b=2"
    }


def test_base64_padding():
    assert parse("token=YWJjZA==") == {"token": "YWJjZA=="}


def test_empty_value_still_allowed():
    assert parse("empty =") == {"empty": ""}
