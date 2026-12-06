"""Tests for the STM32 Zephyr variants."""

from collections.abc import Callable
import logging

import pytest

from esphome.components import zephyr
from esphome.components.stm32 import zephyr_boards
from esphome.components.stm32.zephyr_variants import (
    VARIANT_MODULES,
    stm32_family,
    stm32c5,
)
from esphome.components.zephyr import (
    dts_lookup,
    zephyr_additional_framework_projects,
    zephyr_data,
    zephyr_framework_type,
    zephyr_variant,
    zephyr_variant_family_name,
    zephyr_variant_name,
)
from esphome.components.zephyr.const import KEY_BOOTLOADER, KEY_OVERLAY, KEY_PRJ_CONF
import esphome.config_validation as cv
from esphome.const import (
    CONF_BOARD,
    CONF_FRAMEWORK,
    KEY_CORE,
    KEY_FRAMEWORK_VERSION,
    KEY_TARGET_PLATFORM,
)
from esphome.core import CORE


@pytest.fixture(autouse=True)
def core_data() -> None:
    CORE.data[KEY_CORE] = {}


def _prj_conf() -> dict[str, bool]:
    return {
        name.removeprefix("CONFIG_"): value
        for name, (value, _) in zephyr_data()[KEY_PRJ_CONF][""].items()
    }


def test_config_schema_defaults_to_the_largest_nucleo() -> None:
    config = stm32c5.config_schema({CONF_FRAMEWORK: {}})

    assert config[CONF_BOARD] == "nucleo_c5a3zg"
    assert zephyr_data()[CONF_BOARD] == "nucleo_c5a3zg"
    assert zephyr_data()[KEY_BOOTLOADER] == ""
    assert zephyr_variant_name() == "STM32C5"
    assert zephyr_variant_family_name() == "stm32"
    assert zephyr_framework_type() == "zephyr"
    assert CORE.data[KEY_CORE][KEY_FRAMEWORK_VERSION] == cv.Version(4, 5, 0)


def test_stm32c5_builds_with_the_stm32_hal_and_arm_toolchain() -> None:
    stm32c5.config_schema({CONF_FRAMEWORK: {}})

    assert zephyr_additional_framework_projects() == {"hal_stm32"}
    assert zephyr_variant().toolchain == "arm-zephyr-eabi"


def test_config_schema_keeps_the_board() -> None:
    config = stm32c5.config_schema({CONF_BOARD: "xiao_stm32c5", CONF_FRAMEWORK: {}})

    assert config[CONF_BOARD] == "xiao_stm32c5"
    assert zephyr_data()[CONF_BOARD] == "xiao_stm32c5"


@pytest.mark.parametrize("board", sorted(zephyr_boards.BOARDS))
def test_lookups_use_the_committed_board_table(
    board: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_devicetree(board: str) -> None:
        raise AssertionError(f"read the devicetree of {board}")

    row = zephyr_boards.BOARDS[board]
    module = VARIANT_MODULES[row["variant"]]
    CORE.data[KEY_CORE][KEY_TARGET_PLATFORM] = "stm32"
    module.config_schema({CONF_BOARD: board, CONF_FRAMEWORK: {}})
    monkeypatch.setattr(dts_lookup, "_get_edt", no_devicetree)
    lookups = row["lookups"]

    assert CORE.framework_version == cv.Version.parse(zephyr_boards.VERSION)
    if (rng_compat := module.VARIANT.rng_compat) is not None:
        assert (
            dts_lookup.get_rng_node_label(board, rng_compat)
            == lookups[("rng", rng_compat)]
        )
    assert dts_lookup.get_watchdog_node_label(board) == lookups["watchdog"]
    assert {
        uart: dts_lookup.resolve_uart_node_label(board, uart)
        for uart in lookups["uart_map"]
    } == lookups["uart_map"]
    assert dts_lookup.get_spi_controller_labels(board) == lookups[("bus", "spi")]
    assert dts_lookup.get_i2c_controller_labels(board) == lookups[("bus", "i2c")]
    assert dts_lookup.get_can_controller_labels(board) == lookups[("class", "can")]


@pytest.fixture
def rng_label(monkeypatch: pytest.MonkeyPatch) -> Callable[[str | None], None]:
    """Give the board the st,stm32-rng node label passed in, or none."""

    def _set(label: str | None) -> None:
        monkeypatch.setattr(
            zephyr,
            "get_rng_node_label",
            lambda board, compat: label if compat == "st,stm32-rng" else None,
        )

    return _set


def test_to_code(rng_label: Callable[[str | None], None]) -> None:
    rng_label("rng")
    stm32c5.config_schema({CONF_FRAMEWORK: {}})

    stm32c5.to_code({CONF_BOARD: "nucleo_c5a3zg"})

    defines = {define.name: str(define.value) for define in CORE.defines}
    assert defines["ESPHOME_BOARD"] == '"nucleo_c5a3zg"'
    assert defines["ESPHOME_VARIANT"] == '"STM32C5"'
    assert "ESPHOME_THREAD_MULTI_ATOMICS" in defines
    assert _prj_conf()["REBOOT"] is True
    assert _prj_conf()["SETTINGS"] is True


_NO_RNG_WARNING = (
    "Board 'nucleo_c5a3zg' has no hardware random number source ESPHome can use, "
    "so an insecure software one is used (CONFIG_TEST_RANDOM_GENERATOR). WPA2 and "
    "TLS keys are not secure."
)


@pytest.mark.parametrize(
    ("label", "prj_conf", "overlay", "warnings"),
    [
        ("rng", "ENTROPY_GENERATOR", '&rng { status = "okay"; };', []),
        (
            None,
            "TEST_RANDOM_GENERATOR",
            "",
            [_NO_RNG_WARNING],
        ),
    ],
)
def test_to_code_picks_the_entropy_source(
    rng_label: Callable[[str | None], None],
    caplog: pytest.LogCaptureFixture,
    label: str | None,
    prj_conf: str,
    overlay: str,
    warnings: list[str],
) -> None:
    """The SoC's RNG when the devicetree has one, else the test generator with a warning."""
    rng_label(label)
    stm32c5.config_schema({CONF_FRAMEWORK: {}})

    with caplog.at_level(logging.WARNING, logger=zephyr.__name__):
        stm32c5.to_code({CONF_BOARD: "nucleo_c5a3zg"})

    other = ({"ENTROPY_GENERATOR", "TEST_RANDOM_GENERATOR"} - {prj_conf}).pop()
    assert _prj_conf()[prj_conf] is True
    assert other not in _prj_conf()
    assert zephyr_data()[KEY_OVERLAY].get("", "").strip() == overlay
    assert [r.getMessage() for r in caplog.records if r.name == zephyr.__name__] == (
        warnings
    )


def test_family_to_code() -> None:
    stm32c5.config_schema({CONF_FRAMEWORK: {}})

    stm32_family.to_code({CONF_FRAMEWORK: {"log_level": "ERROR"}})

    assert _prj_conf()["CPP"] is True
    assert _prj_conf()["REQUIRES_FULL_LIBCPP"] is True
    assert _prj_conf()["FPU"] is True


def test_every_family_names_its_vendor_hals() -> None:
    for module in VARIANT_MODULES.values():
        hals = module.VARIANT.family_module.ADDITIONAL_FRAMEWORK_PROJECTS
        assert hals
        assert all(h.startswith("hal_") for h in hals)
