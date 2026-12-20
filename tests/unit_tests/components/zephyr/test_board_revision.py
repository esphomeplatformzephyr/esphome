"""Unit tests for esphome.components.zephyr.board_revision."""

import pytest

from esphome.components.zephyr.board_revision import board_name


@pytest.mark.parametrize(
    "board",
    [
        "scobc_a1",
        "scobc_a1@1.0.0",
        "scobc_a1/soc/m33_0/w/mcuboot",
        "scobc_a1@A/soc/cpu",
    ],
)
def test_board_name(board: str) -> None:
    assert board_name(board) == "scobc_a1"
