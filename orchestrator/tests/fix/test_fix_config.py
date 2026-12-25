import pytest

from agentsandbox.fix import FixError
from agentsandbox.fix.config import Config, parse_config

GOOD = b'python = "3.12"\ninstall = "pip install -e ."\ntest = "python -m pytest"\n'


def test_a_valid_config() -> None:
    assert parse_config(GOOD) == Config("3.12", "pip install -e .", "python -m pytest")


@pytest.mark.parametrize(
    ("data", "why"),
    [
        (b"python = ", "not valid TOML"),
        (b"\xff", "not valid TOML"),
        (GOOD + b'image = "evil"\n', "unknown keys: image"),
        (GOOD.replace(b'"3.12"', b'"2.7"'), "python must be one of"),
        (GOOD.replace(b'"3.12"', b"3.12"), "needs `python`"),
        (GOOD.replace(b'"pip install -e ."', b'"  "'), "needs `install`"),
        (GOOD.replace(b'"python -m pytest"', b'["pytest"]'), "needs `test`"),
        (b'python = "3.12"\ninstall = "x"\n', "needs `test`"),
    ],
)
def test_a_bad_config_gives_the_reason(data: bytes, why: str) -> None:
    with pytest.raises(FixError, match=why):
        parse_config(data)
