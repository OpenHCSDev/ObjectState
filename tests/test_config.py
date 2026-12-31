"""Tests for config module."""
import pytest
from dataclasses import dataclass

from objectstate import set_base_config_type, get_base_config_type, has_base_config_type
import objectstate.config as config_module


def test_set_and_get_base_config_type():
    """Test setting and getting base config type."""
    @dataclass
    class MyConfig:
        value: str = "test"

    set_base_config_type(MyConfig)
    assert get_base_config_type() == MyConfig


def test_get_base_config_type_not_set():
    """Test getting base config type when not set raises RuntimeError."""
    # Temporarily clear the base config type
    original = config_module._base_config_type
    config_module._base_config_type = None

    try:
        with pytest.raises(RuntimeError, match="Base config type not set"):
            get_base_config_type()
    finally:
        # Restore
        config_module._base_config_type = original


def test_set_base_config_type_override():
    """Test that setting base config type can override previous value."""
    @dataclass
    class Config1:
        value: str = "test1"

    @dataclass
    class Config2:
        value: str = "test2"

    set_base_config_type(Config1)
    assert get_base_config_type() == Config1

    set_base_config_type(Config2)
    assert get_base_config_type() == Config2


def test_has_base_config_type_tracks_registration():
    import objectstate.config as config_mod
    previous = config_mod._base_config_type
    try:
        config_mod._base_config_type = None
        assert has_base_config_type() is False
        class SampleConfig:
            pass
        set_base_config_type(SampleConfig)
        assert has_base_config_type() is True
    finally:
        config_mod._base_config_type = previous
