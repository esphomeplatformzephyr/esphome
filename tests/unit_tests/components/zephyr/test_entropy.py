"""Tests for zephyr_entropy_to_code(), the entropy source every variant picks with."""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

import pytest

from esphome.components import zephyr
from esphome.components.zephyr import zephyr_data, zephyr_entropy_to_code
from esphome.components.zephyr.const import KEY_OVERLAY, KEY_PRJ_CONF, KEY_ZEPHYR
from esphome.core import CORE
from tests.unit_tests.components.zephyr.zephyr_state import empty_zephyr_data

BOARD = "some_board"


@pytest.fixture
def rng(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """The board's RNG lookup; none found unless a test sets one."""
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    lookup = MagicMock(return_value=None)
    monkeypatch.setattr(zephyr, "get_rng_node_label", lookup)
    return lookup


def _generators() -> set[str]:
    return {k for k in zephyr_data()[KEY_PRJ_CONF][""] if k.endswith("_GENERATOR")}


def _overlay() -> str:
    return zephyr_data()[KEY_OVERLAY].get("", "").strip()


def test_enables_the_socs_rng(rng: MagicMock) -> None:
    rng.return_value = "rng"

    zephyr_entropy_to_code("st,stm32-rng")

    rng.assert_called_once_with(BOARD, "st,stm32-rng")
    assert _generators() == {"CONFIG_ENTROPY_GENERATOR"}
    assert _overlay() == (
        '&rng { status = "okay"; };\n/ { chosen { zephyr,entropy = &rng; }; };'
    )


@pytest.mark.parametrize("compat", ["st,stm32-rng", None])
def test_falls_back_to_the_test_generator(rng: MagicMock, compat: str | None) -> None:
    zephyr_entropy_to_code(compat)

    assert _generators() == {"CONFIG_TEST_RANDOM_GENERATOR"}
    assert _overlay() == ""


def test_no_hardware_source_skips_the_lookup(rng: MagicMock) -> None:
    """A chip whose RNG is unusable (rp2350's hangs the boot) never reads it."""
    zephyr_entropy_to_code(None)

    rng.assert_not_called()


@pytest.mark.parametrize(
    ("advice", "ending"),
    [
        ("", "TLS keys are not secure."),
        ("Use NCS.", "TLS keys are not secure. Use NCS."),
    ],
)
def test_warns_about_the_test_generator(
    rng: MagicMock, caplog: pytest.LogCaptureFixture, advice: str, ending: str
) -> None:
    with caplog.at_level(logging.WARNING, logger=zephyr.__name__):
        zephyr_entropy_to_code(None, advice)

    [message] = [r.getMessage() for r in caplog.records if r.name == zephyr.__name__]
    assert message.startswith(f"Board '{BOARD}' has no hardware random number")
    assert message.endswith(ending)
