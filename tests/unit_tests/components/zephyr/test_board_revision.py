"""Unit tests for esphome.components.zephyr.board_revision."""

from __future__ import annotations

import pytest

from esphome.components.zephyr.board_revision import BoardParts, parse_board_string

# ---------------------------------------------------------------------------
# parse_board_string
# ---------------------------------------------------------------------------


def test_parse_board_string_bare_name() -> None:
    assert parse_board_string("nrf52840dk") == BoardParts("nrf52840dk", None, None)


def test_parse_board_string_with_qualifiers_only() -> None:
    assert parse_board_string("esp32h2_devkitm/esp32h2") == BoardParts(
        "esp32h2_devkitm", None, "/esp32h2"
    )


def test_parse_board_string_letter_revision() -> None:
    assert parse_board_string("some_board@A").revision == "A"


# Real-world qualifier depths seen across supported variants' board strings, 1
# through 5 total segments (0 through 4 "/"-qualifiers after the bare name):
#   1: bare board names (0 qualifiers)
#   2: esp32h2_devkitm/esp32h2 (1 qualifier)
#   3: esp32c6_devkitc/esp32c6/hpcore (2 qualifiers)
#   4: adafruit_feather_nrf52840/nrf52840/sense/uf2 (3 qualifiers)
#   5: rpi_pico2/rp2350a/m33_0/w/mcuboot (4 qualifiers, the deepest real case)
# Revision always sits directly after the bare name, before any qualifiers --
# matches Zephyr's own <board>@<revision>/<qualifiers> ordering, and must hold at
# every depth, not just the shallow ones.
@pytest.mark.parametrize(
    ("qualifiers", "expected_qualifiers"),
    [
        pytest.param([], None, id="1_segment_no_qualifiers"),
        pytest.param(["soc"], "/soc", id="2_segments_1_qualifier"),
        pytest.param(["soc", "cpu"], "/soc/cpu", id="3_segments_2_qualifiers"),
        pytest.param(
            ["soc", "sense", "uf2"], "/soc/sense/uf2", id="4_segments_3_qualifiers"
        ),
        pytest.param(
            ["soc", "m33_0", "w", "mcuboot"],
            "/soc/m33_0/w/mcuboot",
            id="5_segments_4_qualifiers",
        ),
    ],
)
def test_parse_board_string_with_revision_at_each_depth(
    qualifiers: list[str], expected_qualifiers: str | None
) -> None:
    board = "scobc_a1@1.0.0" + "".join(f"/{q}" for q in qualifiers)
    assert parse_board_string(board) == BoardParts(
        "scobc_a1", "1.0.0", expected_qualifiers
    )


@pytest.mark.parametrize("board", ["", "@1.0.0"])
def test_parse_board_string_without_a_name(board: str) -> None:
    assert parse_board_string(board) == BoardParts(board, None, None)
