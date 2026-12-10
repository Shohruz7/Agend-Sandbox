import pytest

from appconfig import ConfigError, load_config


def test_syntax_error_raises_with_line(tmp_path):
    p = tmp_path / "app.json"
    p.write_text('{\n  "workers": 8,\n  "debug": tru\n}\n')
    with pytest.raises(ConfigError, match="line 3"):
        load_config(p)


def test_empty_file_is_an_error(tmp_path):
    p = tmp_path / "app.json"
    p.write_text("")
    with pytest.raises(ConfigError):
        load_config(p)


def test_missing_file_still_defaults(tmp_path):
    assert load_config(tmp_path / "missing.json")["workers"] == 4
