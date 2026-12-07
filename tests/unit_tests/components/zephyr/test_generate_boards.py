"""Tests for the generator of the Zephyr board tables."""

import dataclasses
from importlib import import_module
from pathlib import Path
import subprocess
import sys
from types import ModuleType
from typing import Any

import pytest

from esphome.components.stm32.zephyr_variants import stm32c5
from esphome.components.zephyr import (
    dts_lookup,
    generate_boards,
    zephyr_framework_schema,
    zephyr_framework_type,
    zephyr_variant_name,
)
from esphome.components.zephyr.generate_boards import BoardTable
from esphome.components.zephyr.variants import (
    NRF_CONNECT_SDK,
    ZEPHYR_MAINLINE,
    ZephyrManifest,
    ZephyrVariant,
)
import esphome.config_validation as cv
from esphome.const import (
    CONF_BOARD,
    CONF_FRAMEWORK,
    CONF_TYPE,
    KEY_CORE,
    KEY_TARGET_PLATFORM,
)
from esphome.core import CORE, EsphomeError
from tests.unit_tests.components.zephyr.zephyr_state import FakeEdt, FakeNode

# The fake board listings hold C5 boards only
_C5_ONLY = {stm32c5.VARIANT.name: stm32c5}

# Stand-ins for Zephyr's scripts and west; the "nrf" module adds a board and SoC of
# its own, as NCS does
_LIST_HARDWARE = """
from pathlib import Path
from types import SimpleNamespace

SERIES = {"stm32c5a3xx": "stm32c5x", "nrf5340": "nrf53"}


def find_v2_systems(args):
    series = dict(SERIES)
    if any(Path(root).name == "nrf" for root in args.soc_roots):
        series["nrf54lv10a"] = "nrf54l"
    return SimpleNamespace(get_soc=lambda name: SimpleNamespace(series=series[name]))
"""
_LIST_BOARDS = """
from pathlib import Path
from types import SimpleNamespace


def _board(name, full_name, *qualifiers):
    return SimpleNamespace(name=name, full_name=full_name, qualifiers=list(qualifiers))


def board_v2_qualifiers(board):
    return board.qualifiers


def find_v2_boards(args):
    boards = [
        _board("nucleo_c5a3zg", "Nucleo C5A3ZG", "stm32c5a3xx"),
        _board("nrf5340dk", "nRF5340 DK", "nrf5340/cpuapp", "nrf5340/cpunet"),
    ]
    if any(Path(root).name == "nrf" for root in args.board_roots):
        boards.append(_board("nrf54lv10dk", "nRF54LV10 DK", "nrf54lv10a/cpuapp"))
    return {b.name: b for b in boards}
"""
_ZEPHYR_MODULE = """
from types import SimpleNamespace


def parse_modules(zephyr_base, manifest):
    assert manifest.topdir == zephyr_base.parent
    settings = {"board_root": ".", "soc_root": "."}
    return [
        SimpleNamespace(
            project=str(manifest.topdir / "nrf"), meta={"build": {"settings": settings}}
        ),
        SimpleNamespace(project=str(manifest.topdir / "hal"), meta={}),
    ]
"""
_WEST_MANIFEST = """
from types import SimpleNamespace


class Manifest:
    @staticmethod
    def from_topdir(topdir):
        return SimpleNamespace(topdir=topdir)
"""


def test_list_boards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scripts = tmp_path / "zephyr" / "scripts"
    (scripts / "west").mkdir(parents=True)
    (scripts / "list_hardware.py").write_text(_LIST_HARDWARE)
    (scripts / "list_boards.py").write_text(_LIST_BOARDS)
    (scripts / "zephyr_module.py").write_text(_ZEPHYR_MODULE)
    (scripts / "west" / "__init__.py").write_text("")
    (scripts / "west" / "manifest.py").write_text(_WEST_MANIFEST)
    monkeypatch.setattr(generate_boards, "build_workspace", lambda: ("m", "v4.5.0"))
    monkeypatch.setattr(
        generate_boards, "get_build_paths", lambda *_: (Path(sys.executable), tmp_path)
    )

    # The nrf module's board is found through its own board and SoC roots
    assert generate_boards._list_boards() == {
        "nucleo_c5a3zg": {
            "full_name": "Nucleo C5A3ZG",
            "targets": {"stm32c5a3xx": "stm32c5x"},
        },
        "nrf5340dk": {
            "full_name": "nRF5340 DK",
            "targets": {"nrf5340/cpuapp": "nrf53", "nrf5340/cpunet": "nrf53"},
        },
        "nrf54lv10dk": {
            "full_name": "nRF54LV10 DK",
            "targets": {"nrf54lv10a/cpuapp": "nrf54l"},
        },
    }


def _info(full_name: str, targets: dict[str, str]) -> dict[str, Any]:
    return {"full_name": full_name, "targets": targets}


_BOARDS = {
    "nucleo_c5a3zg": _info("Nucleo C5A3ZG", {"stm32c5a3xx": "stm32c5x"}),
    "nucleo_f401re": _info("Nucleo F401RE", {"stm32f401xe": "stm32f4x"}),
    "dual": _info(
        "Dual", {"stm32c5a3xx/m33": "stm32c5x", "stm32c5a3xx/m33/ns": "stm32c5x"}
    ),
    "mixed": _info("Mixed", {"stm32c562xx": "stm32c5x", "stm32f401xe": "stm32f4x"}),
    "nrf5340dk": _info(
        "nRF5340 DK", {"nrf5340/cpuapp": "nrf53", "nrf5340/cpunet": "nrf53"}
    ),
    "nrf54l15dk": _info(
        "nRF54L15 DK", {"nrf54l15/cpuapp": "nrf54l", "nrf54l10/cpuapp": "nrf54l"}
    ),
    "esp32c3_devkitm": _info("ESP32-C3 DevKitM", {"esp32c3": "esp32c3"}),
    "rpi_pico": _info(
        "Raspberry Pi Pico",
        {
            "rp2040": "rp2040",
            "rp2040/w": "rp2040",
            "rp2040/w/mcuboot": "rp2040",
            "rp2040/mcuboot": "rp2040",
        },
    ),
}


def _variant(**kw: str) -> ZephyrVariant:
    return ZephyrVariant(
        name="X", manifest=ZEPHYR_MAINLINE, toolchain="tc", rng_compat="r", **kw
    )


@pytest.mark.parametrize(
    ("variant", "expected"),
    [
        # A series: the bare board for its only target, else each target
        (
            _variant(soc_series="stm32c5x"),
            {
                "nucleo_c5a3zg": "Nucleo C5A3ZG",
                "dual/stm32c5a3xx/m33": "Dual (stm32c5a3xx/m33)",
                "dual/stm32c5a3xx/m33/ns": "Dual (stm32c5a3xx/m33/ns)",
                "mixed/stm32c562xx": "Mixed (stm32c562xx)",
            },
        ),
        # A SoC: named as qualify_board() names the board, even with one target
        (
            _variant(soc="nrf5340", qualifier="cpuapp"),
            {"nrf5340dk/nrf5340/cpuapp": "nRF5340 DK"},
        ),
        (
            _variant(soc="nrf54l15", qualifier="cpuapp"),
            {"nrf54l15dk/nrf54l15/cpuapp": "nRF54L15 DK"},
        ),
        (
            _variant(soc="esp32c3"),
            {"esp32c3_devkitm/esp32c3": "ESP32-C3 DevKitM"},
        ),
        # A board's variants under the SoC target, each a target of its own
        (
            _variant(soc="rp2040"),
            {
                "rpi_pico/rp2040": "Raspberry Pi Pico",
                "rpi_pico/rp2040/w": "Raspberry Pi Pico (rp2040/w)",
                "rpi_pico/rp2040/w/mcuboot": "Raspberry Pi Pico (rp2040/w/mcuboot)",
                "rpi_pico/rp2040/mcuboot": "Raspberry Pi Pico (rp2040/mcuboot)",
            },
        ),
    ],
)
def test_variant_targets(variant: ZephyrVariant, expected: dict[str, str]) -> None:
    assert generate_boards._variant_targets(variant, _BOARDS) == expected


def test_variant_targets_without_soc_or_series() -> None:
    with pytest.raises(EsphomeError, match="neither soc nor soc_series"):
        generate_boards._variant_targets(_variant(), _BOARDS)


_NCS = ZephyrManifest(
    framework_type="ncs",
    source=NRF_CONNECT_SDK,
    workspace_prefix="ncs",
    default_version="3.4.0",
    min_version=cv.Version(3, 4, 0),
)


def test_board_tables(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []

    def install() -> None:
        # The variant and manifest are set before the workspace is installed
        calls.append(
            (
                zephyr_variant_name(),
                zephyr_framework_type(),
                str(CORE.framework_version),
            )
        )

    def list_boards() -> dict[str, Any]:
        boards = {
            "xiao_stm32c5": _info("XIAO STM32C5", {"stm32c5a3xx": "stm32c5x"}),
            "nucleo_c5a3zg": _info("Nucleo C5A3ZG", {"stm32c5a3xx": "stm32c5x"}),
            "nucleo_f401re": _info("Nucleo F401RE", {"stm32f401xe": "stm32f4x"}),
        }
        if zephyr_framework_type() == "ncs":
            boards["ncs_only"] = _info("NCS Only", {"stm32c5a3xx": "stm32c5x"})
        return boards

    console = FakeNode(["lpuart1"], ["uart"])
    edt = FakeEdt(
        [
            FakeNode(["usart1"], ["uart"]),
            console,
            FakeNode(["iwdg"], aliases=["watchdog0"]),
            FakeNode(["rng"], status="disabled", compats=["st,stm32-rng"]),
            FakeNode(["spi1"], ["spi"]),
            FakeNode(["i2c1"], ["i2c"]),
            FakeNode(["fdcan1"], classes=["can"]),
        ],
        {"zephyr,console": console},
    )
    # The zephyr table being regenerated, whose row must not answer; the ncs table
    # doesn't exist yet
    zephyr_table = ModuleType("esphome.components.stm32.zephyr_boards")
    zephyr_table.BOARDS = {
        "xiao_stm32c5": {
            "variant": "STM32C5",
            "watchdog": [{"name": "wwdg", "enabled": True, "watchdog0": True}],
        }
    }
    monkeypatch.setitem(sys.modules, zephyr_table.__name__, zephyr_table)
    monkeypatch.setattr(
        stm32c5, "VARIANT", dataclasses.replace(stm32c5.VARIANT, alt_manifests=(_NCS,))
    )
    monkeypatch.setattr(generate_boards, "install_workspace_and_toolchain", install)
    monkeypatch.setattr(generate_boards, "_list_boards", list_boards)
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: edt)

    tables = generate_boards.board_tables("stm32", _C5_ONLY, tmp_path)

    # Each manifest at its default version
    assert calls == [("STM32C5", "zephyr", "4.5.0"), ("STM32C5", "ncs", "3.4.0")]
    assert sys.modules[zephyr_table.__name__] is zephyr_table
    assert "esphome.components.stm32.ncs_boards" not in sys.modules
    assert tables["zephyr"].version == "4.5.0"
    assert tables["ncs"].version == "3.4.0"
    # Sorted by board
    assert list(tables["zephyr"].boards) == ["nucleo_c5a3zg", "xiao_stm32c5"]
    assert list(tables["ncs"].boards) == ["ncs_only", "nucleo_c5a3zg", "xiao_stm32c5"]
    assert tables["zephyr"].boards["xiao_stm32c5"] == {
        "name": "XIAO STM32C5",
        "variant": "STM32C5",
        "console": "lpuart1",
        "uart": [
            {"name": "lpuart1", "enabled": True},
            {"name": "usart1", "enabled": True},
        ],
        "spi": [{"name": "spi1", "enabled": True}],
        "i2c": [{"name": "i2c1", "enabled": True}],
        "can": [{"name": "fdcan1", "enabled": True}],
        "watchdog": [{"name": "iwdg", "enabled": True, "watchdog0": True}],
        "rng": [{"name": "rng", "enabled": False}],
    }


_HEADER = '''"""Generated by script/generate-zephyr-boards.py; do not edit.

The devicetree facts ESPHome's lookups use for each board at VERSION, for
`framework: type: zephyr`.
"""
'''


_RENDER_ROW: dict[str, Any] = {
    "name": "XIAO STM32C5",
    "variant": "STM32C5",
    "console": "usart2",
    # Too long for one line: one item per line, each on one line if it fits
    "uart": [
        {"name": "usart2", "enabled": True},
        {"name": "usart10", "enabled": False, "parent": "sci10"},
    ],
    "pinctrl_states": {
        "uart0": [
            {
                "name": "default",
                "node": "uart0_default",
                "groups": {"group1": [1, 2], "group2": []},
            }
        ]
    },
    "pm_states": True,
    "partitions": [("mcuboot", 0x0, 0x10000), ("storage", 0xF8000, 0x8000)],
}


def test_render() -> None:
    table = BoardTable(
        "4.5.0", {"xiao": _RENDER_ROW, "nucleo": {"name": "N", "variant": "STM32C5"}}
    )
    assert generate_boards.render("zephyr", table) == (
        _HEADER
        + """
from .const import VARIANT_STM32C5

VERSION = "4.5.0"

BOARDS = {
    "nucleo": {"name": "N", "variant": VARIANT_STM32C5},
    "xiao": {
        "name": "XIAO STM32C5",
        "variant": VARIANT_STM32C5,
        "console": "usart2",
        "uart": [
            {"name": "usart2", "enabled": True},
            {"name": "usart10", "enabled": False, "parent": "sci10"},
        ],
        "pinctrl_states": {
            "uart0": [
                {
                    "name": "default",
                    "node": "uart0_default",
                    "groups": {"group1": [1, 2], "group2": []},
                },
            ],
        },
        "pm_states": True,
        "partitions": [("mcuboot", 0x0, 0x10000), ("storage", 0xF8000, 0x8000)],
    },
}
"""
    )


def test_render_without_boards() -> None:
    assert generate_boards.render("zephyr", BoardTable("4.5.0", {})) == (
        _HEADER + '\nVERSION = "4.5.0"\n\nBOARDS = {}\n'
    )


def test_list_boards_failure_names_the_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scripts = tmp_path / "zephyr" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "list_boards.py").write_text("raise RuntimeError('broken board.yml')")
    monkeypatch.setattr(generate_boards, "build_workspace", lambda: ("m", "v4.5.0"))
    monkeypatch.setattr(
        generate_boards, "get_build_paths", lambda *_: (Path(sys.executable), tmp_path)
    )

    with pytest.raises(EsphomeError, match="broken board.yml"):
        generate_boards._list_boards()


@pytest.fixture
def listed_boards(monkeypatch: pytest.MonkeyPatch) -> None:
    """board_tables() over _BOARDS, without installing a workspace or reading a
    devicetree."""
    monkeypatch.setattr(
        generate_boards, "install_workspace_and_toolchain", lambda: None
    )
    monkeypatch.setattr(generate_boards, "_list_boards", lambda: _BOARDS)
    monkeypatch.setattr(generate_boards, "board_row", lambda *_: {})
    monkeypatch.setattr(generate_boards, "_check_row", lambda *_: None)


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({}, None),
        # A lookup answers from the row, but not as the devicetree does
        ({"console": "usart1"}, "answers differently for console: 'usart1', not"),
    ],
)
def test_check_row(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, Any],
    error: str | None,
) -> None:
    board = "xiao_stm32c5"
    CORE.build_path = tmp_path
    console = FakeNode(["lpuart1"], ["uart"])
    edt = FakeEdt(
        [FakeNode(["usart1"], ["uart"]), console], {"zephyr,console": console}
    )
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: edt)
    CORE.data[KEY_CORE] = {KEY_TARGET_PLATFORM: "stm32"}
    stm32c5.config_schema(
        {CONF_BOARD: board, CONF_FRAMEWORK: zephyr_framework_schema()({})}
    )
    table = ModuleType("esphome.components.stm32.zephyr_boards")
    table.BOARDS = {}
    monkeypatch.setitem(sys.modules, table.__name__, table)
    row = {"name": "XIAO", "variant": "STM32C5"}
    row |= dts_lookup.board_row(board, stm32c5.VARIANT) | change

    if error is None:
        generate_boards._check_row("stm32", "zephyr", board, row)
    else:
        with pytest.raises(EsphomeError, match=error):
            generate_boards._check_row("stm32", "zephyr", board, row)
    # The table is empty again for the next board
    assert table.BOARDS == {}


@pytest.mark.usefixtures("listed_boards")
def test_board_tables_reject_a_variant_without_boards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A series that matches no board, such as a typo
    monkeypatch.setattr(
        stm32c5, "VARIANT", dataclasses.replace(stm32c5.VARIANT, soc_series="stm32c5")
    )

    with pytest.raises(EsphomeError, match="STM32C5 has no boards for framework type"):
        generate_boards.board_tables("stm32", _C5_ONLY, tmp_path)


_COMPONENTS = Path(generate_boards.__file__).parent.parent


@pytest.mark.parametrize(
    "platform",
    sorted(
        p.parent.parent.name for p in _COMPONENTS.glob("*/zephyr_variants/__init__.py")
    ),
)
def test_every_framework_type_has_its_board_table(platform: str) -> None:
    """The gate imports <platform>/<framework_type>_boards.py in every build."""
    variants = import_module(f"esphome.components.{platform}.zephyr_variants")
    framework_types = {
        manifest.framework_type
        for module in variants.VARIANT_MODULES.values()
        for manifest in module.VARIANT.manifests
    }
    for framework_type in framework_types:
        table = import_module(f"esphome.components.{platform}.{framework_type}_boards")
        assert isinstance(table.BOARDS, dict)


def _committed_boards() -> list[tuple[str, str, str]]:
    """(platform, framework type, board) for every row of every committed table."""
    rows = []
    for init in sorted(_COMPONENTS.glob("*/zephyr_variants/__init__.py")):
        platform = init.parent.parent.name
        variants = import_module(f"esphome.components.{platform}.zephyr_variants")
        for framework_type in sorted(
            {
                manifest.framework_type
                for module in variants.VARIANT_MODULES.values()
                for manifest in module.VARIANT.manifests
            }
        ):
            table = import_module(
                f"esphome.components.{platform}.{framework_type}_boards"
            )
            rows += [(platform, framework_type, board) for board in table.BOARDS]
    return rows


@pytest.mark.parametrize(("platform", "framework_type", "board"), _committed_boards())
def test_lookups_use_the_committed_board_table(
    platform: str, framework_type: str, board: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    table = import_module(f"esphome.components.{platform}.{framework_type}_boards")
    variants = import_module(f"esphome.components.{platform}.zephyr_variants")
    module = variants.VARIANT_MODULES[table.BOARDS[board]["variant"]]
    CORE.data[KEY_CORE] = {KEY_TARGET_PLATFORM: platform}
    module.config_schema(
        {
            CONF_BOARD: board,
            CONF_FRAMEWORK: zephyr_framework_schema()({CONF_TYPE: framework_type}),
        }
    )

    def no_devicetree(board: str) -> None:
        raise AssertionError(f"read the devicetree of {board}")

    monkeypatch.setattr(dts_lookup, "get_edt", no_devicetree)
    assert CORE.framework_version == cv.Version.parse(table.VERSION)
    generate_boards._lookup_answers(board, module.VARIANT)


@pytest.mark.usefixtures("listed_boards")
def test_board_tables_reject_a_board_of_two_variants(tmp_path: Path) -> None:
    # A second variant whose series overlaps STM32C5's
    other = ModuleType("stm32c5_copy")
    other.VARIANT = dataclasses.replace(stm32c5.VARIANT, name="STM32C5COPY")
    other.config_schema = stm32c5.config_schema

    with pytest.raises(
        EsphomeError,
        match="dual/stm32c5a3xx/m33 of framework type zephyr matches variants "
        "STM32C5 and STM32C5COPY",
    ):
        generate_boards.board_tables(
            "stm32", {"STM32C5": stm32c5, "STM32C5COPY": other}, tmp_path
        )


@pytest.mark.parametrize(
    "variants",
    [
        ["STM32C5"],
        # Too long for one line
        ["STM32C5", "STM32F1", "STM32F4", "STM32L4", "STM32U5", "STM32WB55"],
        # Sorted with numbers as numbers: NRF54L15 before NRF5340
        ["NRF52", "NRF5340", "NRF54L15", "NRF54LM20A"],
    ],
)
def test_render_passes_ruff(tmp_path: Path, variants: list[str]) -> None:
    # Board names with quotes, such as "ESP32-C6 LCD 1.47\""
    names = ["B", 'LCD 1.47"', "Board's", "Board's 1.47\""]
    rows = {
        f"board{i}": {**_RENDER_ROW, "name": names[i % len(names)], "variant": v}
        for i, v in enumerate(variants)
    }
    table = tmp_path / "zephyr_boards.py"
    table.write_text(generate_boards.render("zephyr", BoardTable("4.5.0", rows)))

    config = str(_COMPONENTS.parent.parent / "pyproject.toml")
    for command in (("format", "--check"), ("check",)):
        result = subprocess.run(
            [sys.executable, "-m", "ruff", *command, str(table), "--config", config],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.usefixtures("listed_boards")
def test_board_tables_list_the_boards_once_per_framework_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listings: list[str | None] = []

    def list_boards() -> dict[str, Any]:
        listings.append(zephyr_framework_type())
        return _BOARDS

    # A second variant of another series, on the same manifest
    other = ModuleType("stm32f4")
    other.VARIANT = dataclasses.replace(
        stm32c5.VARIANT, name="STM32F4", soc_series="stm32f4x"
    )
    other.config_schema = stm32c5.config_schema
    monkeypatch.setattr(generate_boards, "_list_boards", list_boards)

    tables = generate_boards.board_tables(
        "stm32", {"STM32C5": stm32c5, "STM32F4": other}, tmp_path
    )

    assert listings == ["zephyr"]
    assert tables["zephyr"].boards["nucleo_f401re"]["variant"] == "STM32F4"
