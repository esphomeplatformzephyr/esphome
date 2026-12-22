"""Tests for the Zephyr toolchain code generation, zephyr_toolchain_to_code()."""

import asyncio
from collections.abc import Iterator
import os
from unittest.mock import MagicMock, patch

import pytest

from esphome.components import stm32
from esphome.components.stm32.zephyr_variants import stm32c5
from esphome.components.zephyr import dts_lookup, zephyr_data, zephyr_toolchain_to_code
from esphome.components.zephyr.const import KEY_PRJ_CONF
from esphome.const import CONF_ENVIRONMENT_VARIABLES, CONF_ESPHOME, KEY_CORE
from esphome.core import CORE
from esphome.types import ConfigType
from tests.unit_tests.components.zephyr.zephyr_state import use_empty_devicetree


@pytest.fixture
def config() -> ConfigType:
    """A validated STM32C5 platform config."""
    CORE.data[KEY_CORE] = {}
    CORE.config = {CONF_ESPHOME: {CONF_ENVIRONMENT_VARIABLES: {}}}
    return stm32.CONFIG_SCHEMA({"variant": "STM32C5", "board": "nucleo_c5a3zg"})


@pytest.fixture
def install() -> Iterator[MagicMock]:
    # The jobs code generation schedules are not run here, so none are scheduled
    with (
        patch.dict(os.environ),
        patch(
            "esphome.components.zephyr.framework.install_workspace_and_toolchain"
        ) as mock,
        patch.object(CORE, "add_job"),
    ):
        yield mock


@pytest.fixture
def board(monkeypatch: pytest.MonkeyPatch) -> None:
    """A board with an empty devicetree; the entropy source is not looked up."""
    use_empty_devicetree(monkeypatch)
    monkeypatch.setattr(dts_lookup, "log_board_capabilities", MagicMock())
    monkeypatch.setattr(stm32c5, "zephyr_entropy_to_code", lambda compat: None)


def _prj_conf() -> dict[str, object]:
    return {
        name.removeprefix("CONFIG_"): value
        for name, (value, _) in zephyr_data()[KEY_PRJ_CONF][""].items()
    }


@pytest.mark.usefixtures("board")
def test_installs_then_runs_base_family_and_variant(
    config: ConfigType, install: MagicMock
) -> None:
    asyncio.run(zephyr_toolchain_to_code(config, stm32c5))

    install.assert_called_once_with()
    prj_conf = _prj_conf()
    assert prj_conf["STD_CPP20"] is True  # base
    assert prj_conf["MAIN_STACK_SIZE"] == 4096  # not the base's 2048
    assert prj_conf["FPU"] is True  # family
    assert prj_conf["REQUIRES_FULL_LIBCPP"] is True  # family
    assert prj_conf["REBOOT"] is True  # variant
    assert "-DUSE_ZEPHYR" in CORE.build_flags


@pytest.mark.usefixtures("board")
def test_installs_with_the_configured_environment(
    config: ConfigType, install: MagicMock
) -> None:
    CORE.config[CONF_ESPHOME][CONF_ENVIRONMENT_VARIABLES] = {"HTTPS_PROXY": "proxy"}
    seen: list[str | None] = []
    install.side_effect = lambda: seen.append(os.environ.get("HTTPS_PROXY"))

    asyncio.run(zephyr_toolchain_to_code(config, stm32c5))

    assert seen == ["proxy"]


@pytest.mark.usefixtures("board", "install")
def test_runs_without_a_family(config: ConfigType) -> None:
    with patch(
        "esphome.components.zephyr.zephyr_variant_family_module", return_value=None
    ):
        asyncio.run(zephyr_toolchain_to_code(config, stm32c5))

    assert "FPU" not in _prj_conf()
    assert _prj_conf()["REBOOT"] is True
