"""Tests for zephyr_entropy_to_code(), the entropy source every variant picks with."""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

import pytest

from esphome.components import zephyr
from esphome.components.zephyr import zephyr_data, zephyr_entropy_to_code
from esphome.components.zephyr.const import KEY_OVERLAY, KEY_PRJ_CONF, KEY_ZEPHYR
from esphome.core import CORE, EsphomeError
from tests.unit_tests.components.zephyr.zephyr_state import empty_zephyr_data

BOARD = "some_board"


@pytest.fixture
def rng(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """The board's RNG lookup; none found unless a test sets one."""
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    lookup = MagicMock(return_value=None)
    monkeypatch.setattr(zephyr, "get_rng_node_ref", lookup)
    return lookup


def _generators() -> set[str]:
    return {k for k in zephyr_data()[KEY_PRJ_CONF][""] if k.endswith("_GENERATOR")}


def _overlay() -> str:
    return zephyr_data()[KEY_OVERLAY].get("", "").strip()


@pytest.mark.parametrize("ref", ["rng", "{/soc/rng@420c0800}"])
def test_enables_the_socs_rng(rng: MagicMock, ref: str) -> None:
    rng.return_value = ref

    zephyr_entropy_to_code("st,stm32-rng")

    rng.assert_called_once_with(BOARD, "st,stm32-rng")
    assert _generators() == {"CONFIG_ENTROPY_GENERATOR"}
    assert _overlay() == (
        f'&{ref} {{ status = "okay"; }};\n/ {{ chosen {{ zephyr,entropy = &{ref}; }}; }};'
    )


@pytest.mark.parametrize("compat", ["st,stm32-rng", None])
def test_no_rng_is_an_error(rng: MagicMock, compat: str | None) -> None:
    with pytest.raises(EsphomeError, match="does not allow an insecure"):
        zephyr_entropy_to_code(compat)

    assert zephyr_data()[KEY_PRJ_CONF] == {}


def test_no_hardware_source_skips_the_lookup(rng: MagicMock) -> None:
    """A chip whose RNG is unusable (rp2350's hangs the boot) never reads it."""
    zephyr_entropy_to_code(None, allow_insecure=True)

    rng.assert_not_called()
    assert _generators() == {"CONFIG_TEST_RANDOM_GENERATOR"}


def test_allow_insecure_when_the_board_has_no_rng(rng: MagicMock) -> None:
    """In some variants only part of the chips have an RNG."""
    zephyr_entropy_to_code("st,stm32-rng", allow_insecure=True)

    rng.assert_called_once_with(BOARD, "st,stm32-rng")
    assert _generators() == {"CONFIG_TEST_RANDOM_GENERATOR"}
    assert _overlay() == ""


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
        zephyr_entropy_to_code(None, advice, allow_insecure=True)

    [message] = [r.getMessage() for r in caplog.records if r.name == zephyr.__name__]
    assert message.startswith(f"Board '{BOARD}' has no hardware random number")
    assert message.endswith(ending)
