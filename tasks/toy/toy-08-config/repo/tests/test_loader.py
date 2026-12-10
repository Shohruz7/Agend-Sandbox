import json

import pytest

from appconfig import ConfigError, load_config


def test_missing_file_gives_defaults(tmp_path):
    assert load_config(tmp_path / "nope.json") == {"name": "app", "workers": 4, "debug": False}


def test_values_override_defaults(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"workers": 8}))
    assert load_config(p)["workers"] == 8


def test_wrong_type(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"debug": "yes"}))
    with pytest.raises(ConfigError, match="debug"):
        load_config(p)


def test_unknown_key(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"colour": "red"}))
    with pytest.raises(ConfigError, match="colour"):
        load_config(p)
