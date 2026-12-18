"""Tests for the generator of the Zephyr board files."""

from collections.abc import Callable
from importlib import import_module
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from types import ModuleType, SimpleNamespace
from typing import Any
import zipfile

import pytest

from esphome.components.zephyr import dts_lookup, generate_boards
from esphome.components.zephyr.generate_boards import Board, BoardFiles
from esphome.components.zephyr.variants import (
    NRF_CONNECT_SDK,
    ZEPHYR_MAINLINE,
    ZephyrManifest,
    ZephyrVariant,
)
import esphome.config_validation as cv
from esphome.const import KEY_CORE, KEY_TARGET_PLATFORM
from esphome.core import CORE, EsphomeError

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


def _board(name, full_name, *qualifiers, arch="arm"):
    folder = Path(__file__).parent / name
    folder.mkdir()
    (folder / f"{name}.yaml").write_text(f"identifier: {name}\\narch: {arch}\\n")
    return SimpleNamespace(
        name=name, full_name=full_name, qualifiers=list(qualifiers), dir=folder
    )


def board_v2_qualifiers(board):
    return board.qualifiers


def find_v2_boards(args):
    boards = [
        _board("nucleo_c5a3zg", "Nucleo C5A3ZG", "stm32c5a3xx"),
        _board("nrf5340dk", "nRF5340 DK", "nrf5340/cpuapp", "nrf5340/cpunet"),
        _board("nrf5340bsim", "nRF5340 simulated", "nrf5340/cpuapp", arch="posix"),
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

    # The nrf module's board is found through its own board and SoC roots; the
    # simulated one is left out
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
    "one": _info("One", {"stm32c5a3xx": "stm32c5x"}),
    "cluster": _info("Cluster", {"stm32c5a3xx/m33": "stm32c5x"}),
    "dual": _info(
        "Dual", {"stm32c5a3xx/m33": "stm32c5x", "stm32c5a3xx/m33/ns": "stm32c5x"}
    ),
    "mixed": _info("Mixed", {"stm32c562xx": "stm32c5x", "stm32f401xe": "stm32f4x"}),
    "other": _info("Other", {"stm32f401xe": "stm32f4x"}),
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


def _variant(
    name: str = "X",
    soc_series: str | None = "stm32c5x",
    soc: str | None = None,
    qualifier: str | None = None,
    alt_manifests: tuple[ZephyrManifest, ...] = (),
) -> ZephyrVariant:
    return ZephyrVariant(
        name=name,
        manifest=ZEPHYR_MAINLINE,
        alt_manifests=alt_manifests,
        toolchain="tc",
        rng_compat="r",
        soc=soc,
        qualifier=qualifier,
        soc_series=soc_series,
    )


def test_list_boards_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The folder has no Zephyr scripts."""
    monkeypatch.setattr(generate_boards, "build_workspace", lambda: ("m", "v4.5.0"))
    monkeypatch.setattr(
        generate_boards, "get_build_paths", lambda *_: (Path(sys.executable), tmp_path)
    )
    with pytest.raises(EsphomeError, match="Listing the boards of .*list_boards"):
        generate_boards._list_boards()


def test_variant_targets() -> None:
    """Only the variant's series; the bare board only where Zephyr accepts it."""
    targets = generate_boards._variant_targets(_variant(), _BOARDS)
    assert list(targets.items()) == [
        ("cluster/stm32c5a3xx/m33", "Cluster"),
        ("dual/stm32c5a3xx/m33", "Dual (stm32c5a3xx/m33)"),
        ("dual/stm32c5a3xx/m33/ns", "Dual (stm32c5a3xx/m33/ns)"),
        ("mixed/stm32c562xx", "Mixed (stm32c562xx)"),
        ("one", "One"),
    ]


@pytest.mark.parametrize(
    ("variant", "expected"),
    [
        # Named as qualify_board() names the board, even with one target
        (
            _variant(soc="nrf5340", qualifier="cpuapp"),
            {"nrf5340dk/nrf5340/cpuapp": "nRF5340 DK"},
        ),
        (
            _variant(soc="nrf54l15", qualifier="cpuapp"),
            {"nrf54l15dk/nrf54l15/cpuapp": "nRF54L15 DK"},
        ),
        (_variant(soc="esp32c3"), {"esp32c3_devkitm/esp32c3": "ESP32-C3 DevKitM"}),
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
def test_variant_targets_of_a_soc(
    variant: ZephyrVariant, expected: dict[str, str]
) -> None:
    assert generate_boards._variant_targets(variant, _BOARDS) == expected


def test_variant_targets_without_soc_or_series() -> None:
    with pytest.raises(EsphomeError, match="neither soc nor soc_series"):
        generate_boards._variant_targets(_variant(soc_series=None), _BOARDS)


_GEN_EDT_CALL = [
    "COMMAND",
    # One argument that is a CMake list, as dts.cmake passes it
    (
        "/py;/ws/zephyr/scripts/dts/gen_edt.py;--dts;/b/zephyr.dts.pre;--dtc-flags;"
        "'-Wno-simple_bus_reg';--bindings-dirs;/ws/a;/ws/b;--dts-out;/b/zephyr.dts.new;"
        "--edt-pickle-out;/b/edt.pickle.new;--edtlib-Werror"
    ),
    "WORKING_DIRECTORY",
    "/b",
]


def _write_trace(path: Path, *calls: tuple[str, list[str]]) -> None:
    lines = [json.dumps({"version": {"major": 1}})]
    lines += [json.dumps({"cmd": cmd, "args": args}) for cmd, args in calls]
    path.write_text("\n".join(lines), encoding="utf-8")


def test_gen_edt_args(tmp_path: Path) -> None:
    """The run's own files are left out; everything else stays as Zephyr passed it."""
    trace = tmp_path / "trace.json"
    _write_trace(
        trace,
        ("message", ["gen_edt.py"]),
        ("execute_process", ["COMMAND", "/py;/ws/gen_defines.py"]),
        ("execute_process", _GEN_EDT_CALL),
    )
    assert generate_boards._gen_edt_args(trace) == [
        "--dtc-flags",
        "'-Wno-simple_bus_reg'",
        "--bindings-dirs",
        "/ws/a",
        "/ws/b",
        "--edtlib-Werror",
    ]


def test_gen_edt_args_without_a_run(tmp_path: Path) -> None:
    trace = tmp_path / "trace.json"
    _write_trace(trace, ("message", ["gen_edt.py"]))
    with pytest.raises(EsphomeError, match="has no run of gen_edt.py"):
        generate_boards._gen_edt_args(trace)


def _node(*labels: str, **changes: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "path": f"/soc/{labels[0] if labels else 'node'}",
        "labels": list(labels),
        "aliases": [],
        "status": "okay",
        "compats": [],
        "matching_compat": None,
        "binding_path": None,
        "buses": [],
        "on_buses": [],
        "bus_node": None,
        "props": {},
        "regs": [],
        "ranges": [],
        "interrupts": [],
        "pinctrls": [],
        "dep_ordinal": 0,
    }
    return SimpleNamespace(**(values | changes))


def _edt(*nodes: SimpleNamespace, **changes: Any) -> SimpleNamespace:
    values = {"dts_path": "a", "dts_source": "/ { };", "chosen_nodes": {}}
    return SimpleNamespace(nodes=list(nodes), **(values | changes))


def _prop(val: Any, type_: str = "int") -> SimpleNamespace:
    return SimpleNamespace(val=val, type=type_)


def test_facts_ignore_where_the_devicetree_was() -> None:
    assert generate_boards._facts(_edt(_node("a"))) == generate_boards._facts(
        _edt(_node("a"), dts_path="b")
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"path": "/other"},
        {"labels": ["b"]},
        {"aliases": ["led0"]},
        {"status": "disabled"},
        {"compats": ["st,x"]},
        {"matching_compat": "st,x"},
        {"binding_path": "x.yaml"},
        {"buses": ["uart"]},
        {"on_buses": ["i2c"]},
        {"bus_node": "node"},
        {"props": {"speed": _prop(2)}},
        {"props": {"speed": _prop(1, "array")}},
        {"props": {}},
        {"regs": [1]},
        {"ranges": [1]},
        {"interrupts": [1]},
        {"pinctrls": [1]},
        {"dep_ordinal": 1},
    ],
    ids=lambda changes: next(iter(changes)),
)
def test_facts_tell_nodes_apart(changes: dict[str, Any]) -> None:
    same = {"props": {"speed": _prop(1)}}
    assert generate_boards._facts(_edt(_node("a", **same))) != generate_boards._facts(
        _edt(_node("a", **(same | changes)))
    )


@pytest.mark.parametrize(
    "changes", [{"dts_source": "/ { x; };"}, {"chosen_nodes": {"console": _node("a")}}]
)
def test_facts_tell_devicetrees_apart(changes: dict[str, Any]) -> None:
    assert generate_boards._facts(_edt()) != generate_boards._facts(_edt(**changes))


@pytest.fixture
def live_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Zephyr's dts step, which writes the files in the returned dict."""
    workspace = tmp_path / "ws"
    posix = workspace.as_posix()
    written: dict[str, Any] = {
        "pre": f'# 1 "{posix}/zephyr/boards/x.dts"\n/ {{ path = "/soc/uart@1"; }};\n',
        "args": f"/py;{posix}/gen_edt.py;--dts;/b/a;--dts-out;/b/b;--edt-pickle-out;/b/c;"
        f"--bindings-dirs;{posix}/zephyr/dts/bindings",
        "edt": _edt(_node("a")),
    }

    def _read(board: str, cmake_args: list[str]) -> SimpleNamespace:
        step_dir = CORE.relative_build_path(".zephyr_dts")
        (step_dir / "zephyr").mkdir(parents=True)
        (step_dir / "zephyr" / "zephyr.dts.pre").write_text(written["pre"])
        (step_dir / "build_info.yml").write_text(
            f"cmake:\n  application:\n    source-dir: '{step_dir.as_posix()}'\n"
            f"  board:\n    path:\n     - '{posix}/zephyr/boards/x'\n"
        )
        [trace] = [a for a in cmake_args if a.startswith("--trace-redirect=")]
        call = ["COMMAND", written["args"], "WORKING_DIRECTORY", "/b"]
        _write_trace(Path(trace.partition("=")[2]), ("execute_process", call))
        return written["edt"]

    monkeypatch.setattr(dts_lookup, "reuse_or_build_edt", _read)
    monkeypatch.setattr(generate_boards, "build_workspace", lambda: ("m", "v4.5.0"))
    monkeypatch.setattr(
        generate_boards, "get_build_paths", lambda *_: (Path("py"), workspace)
    )
    return written


def test_read_board(live_read: dict[str, Any], tmp_path: Path) -> None:
    """Workspace paths are stored without the workspace, and nothing else of this
    machine is."""
    read = generate_boards._read_board("x", tmp_path / "build")

    assert read.files["zephyr.dts.pre"] == (
        '# 1 "@WORKSPACE@/zephyr/boards/x.dts"\n/ { path = "/soc/uart@1"; };\n'
    )
    assert json.loads(read.files["gen_edt.json"]) == [
        "--bindings-dirs",
        "@WORKSPACE@/zephyr/dts/bindings",
    ]
    assert json.loads(read.files["build_info.yml"]) == {
        "cmake": {"board": {"path": ["@WORKSPACE@/zephyr/boards/x"]}}
    }
    assert set(read.files) == set(dts_lookup.STORED_FILES)
    assert read.facts == generate_boards._facts(live_read["edt"])


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("pre", '# 1 "/home/me/x.dts"\n'),
        ("pre", '# 1 "C:/Users/me/x.dts"\n'),
        (
            "args",
            "/gen_edt.py;--dts;a;--dts-out;b;--edt-pickle-out;c;--bindings-dirs;/home/me",
        ),
    ],
)
def test_read_board_rejects_a_path_of_this_machine(
    live_read: dict[str, Any], tmp_path: Path, name: str, text: str
) -> None:
    live_read[name] = text
    with pytest.raises(EsphomeError, match="which is not in the workspace"):
        generate_boards._read_board("x", tmp_path / "build")


_FILES = {
    "zephyr.dts.pre": "/ { };\n",
    "gen_edt.json": "[]",
    "build_info.yml": "{}",
}


def _board_files(**changes: Any) -> BoardFiles:
    values: dict[str, Any] = {
        "version": "4.5.0",
        "boards": {
            "b": Board("Board B", "STM32C5", _FILES),
            "a/soc": Board('Board 1.4" (soc)', "STM32C5", _FILES),
        },
    }
    return BoardFiles(**(values | changes))


def _variant_module(name: str) -> Any:
    def _config_schema(config: dict[str, Any]) -> None:
        assert list(config) == ["framework"]
        assert config["framework"]["type"] == "zephyr"
        assert CORE.data[KEY_CORE] == {KEY_TARGET_PLATFORM: "stm32"}

    return SimpleNamespace(VARIANT=_variant(name), config_schema=_config_schema)


@pytest.fixture
def generator(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """platform_boards() with boards from the returned dict, whose stored devicetrees
    say what its "stored" has for them, else what the live read says."""
    state: dict[str, Any] = {"boards": {"one": _BOARDS["one"]}, "stored": {}}

    def _read_board(board: str, build_path: Path) -> Any:
        return generate_boards._Read(_FILES, generate_boards._facts(_edt(_node(board))))

    def stored_edt(zip_path: Path, board: str) -> Any:
        with zipfile.ZipFile(zip_path) as stored:
            assert f"{board}/zephyr.dts.pre" in stored.namelist()
        return state["stored"].get(board, _edt(_node(board)))

    monkeypatch.setattr(
        generate_boards, "install_workspace_and_toolchain", lambda: None
    )
    monkeypatch.setattr(generate_boards, "_list_boards", lambda: state["boards"])
    monkeypatch.setattr(generate_boards, "_read_board", _read_board)
    monkeypatch.setattr(dts_lookup, "stored_edt", stored_edt)
    return state


def test_platform_boards(generator: dict[str, Any], tmp_path: Path) -> None:
    generator["boards"] = _BOARDS
    result = generate_boards.platform_boards(
        "stm32", {"C5": _variant_module("C5")}, tmp_path
    )
    boards = list(generate_boards._variant_targets(_variant(), _BOARDS))
    assert list(result) == ["zephyr"]
    files = result["zephyr"]
    assert files.version == ZEPHYR_MAINLINE.default_version
    assert list(files.boards) == boards
    assert files.boards["mixed/stm32c562xx"] == Board(
        "Mixed (stm32c562xx)", "C5", _FILES
    )


def test_platform_boards_of_two_framework_types(
    generator: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each at its own default version, listing Zephyr's boards once, whatever the
    number of variants."""
    ncs = ZephyrManifest(
        framework_type="ncs",
        source=NRF_CONNECT_SDK,
        workspace_prefix="ncs",
        default_version="3.4.0",
        min_version=cv.Version(3, 4, 0),
    )
    configs: list[str] = []
    listings: list[str] = []

    def _module(name: str, soc_series: str) -> Any:
        return SimpleNamespace(
            VARIANT=_variant(name, soc_series, alt_manifests=(ncs,)),
            config_schema=lambda config: configs.append(config["framework"]["type"]),
        )

    def _list_boards() -> dict[str, Any]:
        listings.append(configs[-1])
        return _BOARDS

    monkeypatch.setattr(generate_boards, "_list_boards", _list_boards)
    result = generate_boards.platform_boards(
        "stm32",
        {"C5": _module("C5", "stm32c5x"), "F4": _module("F4", "stm32f4x")},
        tmp_path,
    )
    assert listings == ["zephyr", "ncs"]
    assert result["zephyr"].version == ZEPHYR_MAINLINE.default_version
    assert result["ncs"].version == "3.4.0"
    for files in result.values():
        assert files.boards["one"].variant == "C5"
        assert files.boards["other"].variant == "F4"


def test_platform_boards_without_a_board(
    generator: dict[str, Any], tmp_path: Path
) -> None:
    generator["boards"] = {"other": _BOARDS["other"]}
    with pytest.raises(EsphomeError, match="Variant C5 has no boards"):
        generate_boards.platform_boards(
            "stm32", {"C5": _variant_module("C5")}, tmp_path
        )


def test_platform_boards_with_a_board_of_two_variants(
    generator: dict[str, Any], tmp_path: Path
) -> None:
    modules = {name: _variant_module(name) for name in ("C5", "C6")}
    with pytest.raises(EsphomeError, match="Board one .* matches variants C5 and C6"):
        generate_boards.platform_boards("stm32", modules, tmp_path)


@pytest.mark.parametrize("stored", [None, _edt(_node("one", status="disabled"))])
def test_platform_boards_checks_each_stored_devicetree(
    generator: dict[str, Any], tmp_path: Path, stored: Any
) -> None:
    """One that is missing, or that says something else than Zephyr's own read."""
    generator["stored"]["one"] = stored
    with pytest.raises(EsphomeError, match="Board one: the stored devicetree differs"):
        generate_boards.platform_boards(
            "stm32", {"C5": _variant_module("C5")}, tmp_path
        )


@pytest.mark.parametrize(
    ("module", "function", "message"),
    [
        (generate_boards, "_read_board", "Can't read the devicetree of board one: x"),
        (dts_lookup, "stored_edt", "Can't read the stored devicetree of board one: x"),
    ],
)
def test_platform_boards_names_the_board_it_cant_read(
    generator: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    module: ModuleType,
    function: str,
    message: str,
) -> None:
    def _fail(*_: Any) -> None:
        raise dts_lookup.DtsReadError("x")

    monkeypatch.setattr(module, function, _fail)
    with pytest.raises(EsphomeError, match=message):
        generate_boards.platform_boards(
            "stm32", {"C5": _variant_module("C5")}, tmp_path
        )


def test_render_zip_is_what_the_reader_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = _board_files(
        boards={"a/soc": Board("A", "X", _FILES | {"zephyr.dts.pre": "@WORKSPACE@/x"})}
    )
    path = tmp_path / "x.zip"
    path.write_bytes(generate_boards.render_zip(files))
    monkeypatch.setattr(
        dts_lookup, "CORE", SimpleNamespace(framework_version=files.version)
    )
    assert dts_lookup._read_stored(path, "a/soc", "/ws") == _FILES | {
        "zephyr.dts.pre": "/ws/x"
    }
    assert dts_lookup._read_stored(path, "b", "/ws") is None
    # The same boards make the same file, whenever it is made
    with zipfile.ZipFile(path) as stored:
        assert {info.date_time for info in stored.infolist()} == {(1980, 1, 1, 0, 0, 0)}


def test_zip_up_to_date(tmp_path: Path) -> None:
    files = _board_files()
    path = tmp_path / "x.zip"
    assert not generate_boards.zip_up_to_date(path, files)
    path.write_bytes(generate_boards.render_zip(files))
    assert generate_boards.zip_up_to_date(path, files)
    assert not generate_boards.zip_up_to_date(path, files._replace(version="4.6.0"))
    changed = Board("Board B", "STM32C5", _FILES | {"gen_edt.json": '["x"]'})
    assert not generate_boards.zip_up_to_date(
        path, files._replace(boards=files.boards | {"b": changed})
    )


def test_render_boards() -> None:
    assert generate_boards.render_boards("zephyr", _board_files()) == (
        '''"""Generated by script/generate-zephyr-boards.py; do not edit.

The boards of `framework: type: zephyr` at VERSION, by their `board:` name.
"""

from ..const import VARIANT_STM32C5

VERSION = "4.5.0"

BOARDS: dict[str, dict[str, str]] = {
    "a/soc": {
        "name": 'Board 1.4" (soc)',
        "variant": VARIANT_STM32C5,
    },
    "b": {
        "name": "Board B",
        "variant": VARIANT_STM32C5,
    },
}
'''
    )


def test_render_boards_with_several_variants() -> None:
    files = _board_files(
        boards={"b": Board("B", "STM32F10", {}), "a/soc": Board("A", "STM32F4", {})}
    )
    assert (
        "\nfrom ..const import VARIANT_STM32F4, VARIANT_STM32F10\n"
    ) in generate_boards.render_boards("zephyr", files)


_COMPONENTS: Path = Path(generate_boards.__file__).parent.parent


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
def test_render_boards_passes_ruff(tmp_path: Path, variants: list[str]) -> None:
    # Board names with quotes, such as "ESP32-C6 LCD 1.47\""
    names = ["B", 'LCD 1.47"', "Board's", "Board's 1.47\""]
    boards = {
        f"board{i}": Board(names[i % len(names)], variant, {})
        for i, variant in enumerate(variants)
    }
    path = tmp_path / "zephyr_boards.py"
    path.write_text(
        generate_boards.render_boards("zephyr", _board_files(boards=boards))
    )
    config = str(_COMPONENTS.parent.parent / "pyproject.toml")
    for command in (("format", "--check"), ("check",)):
        result = subprocess.run(
            [sys.executable, "-m", "ruff", *command, str(path), "--config", config],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr


def _framework_types() -> list[tuple[str, ZephyrManifest]]:
    """(platform, manifest) for every framework type of every Zephyr platform."""
    result = {}
    for init in sorted(_COMPONENTS.glob("*/zephyr_variants/__init__.py")):
        platform = init.parent.parent.name
        # TODO: no board files yet; the generator fails for the Silicon Labs SDK
        if platform == "silabs":
            continue
        variants = import_module(f"esphome.components.{platform}.zephyr_variants")
        for module in variants.VARIANT_MODULES.values():
            for manifest in module.VARIANT.manifests:
                result[platform, manifest.framework_type] = manifest
    return [(platform, manifest) for (platform, _), manifest in result.items()]


@pytest.mark.parametrize(
    ("platform", "manifest"),
    _framework_types(),
    ids=lambda v: v if isinstance(v, str) else v.framework_type,
)
def test_committed_board_files(platform: str, manifest: ZephyrManifest) -> None:
    """Both are of the default version and hold the same boards. Without them every
    build reads the devicetree from Zephyr, and nothing says so."""
    package = f"esphome.components.{platform}.zephyr_variants"
    variants = import_module(package)
    listed = import_module(f"{package}.{manifest.framework_type}_boards")
    version = manifest.default_version
    assert version == listed.VERSION
    path = dts_lookup.devicetree_zip(platform, manifest.framework_type, version)
    with zipfile.ZipFile(path) as stored:
        index = json.loads(stored.read(dts_lookup.STORED_INDEX))
    assert (index["version"], index["format"]) == (version, dts_lookup.STORED_FORMAT)
    assert index["boards"] == list(listed.BOARDS)
    assert {row["variant"] for row in listed.BOARDS.values()} == {
        name
        for name, module in variants.VARIANT_MODULES.items()
        if manifest in module.VARIANT.manifests
    }


@pytest.fixture
def script(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The script, for a components folder with one Zephyr platform."""
    path = Path(__file__).parents[4] / "script" / "generate-zephyr-boards.py"
    spec = importlib.util.spec_from_file_location("generate_zephyr_boards", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    components = tmp_path / "esphome" / "components"
    package = components / "stm32" / "zephyr_variants"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    monkeypatch.setattr(module, "components", components)
    monkeypatch.setattr(
        module, "platform_boards", lambda *_: {"zephyr": _board_files()}
    )
    monkeypatch.setattr(
        module,
        "devicetree_zip",
        lambda platform, framework_type, version: (
            package / f"{framework_type}_{version}_devicetree.zip"
        ),
    )
    return module


def test_script_writes_then_accepts_its_files(
    script: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    script.main(check=False)
    assert capsys.readouterr().out.splitlines() == [
        "zephyr_boards.py of stm32 updated successfully.",
        "zephyr_4.5.0_devicetree.zip of stm32 updated successfully.",
    ]
    script.main(check=False)
    assert capsys.readouterr().out == ""
    script.main(check=True)
    assert "up to date" in capsys.readouterr().out


def _remove(path: Path) -> None:
    path.unlink()


def _edit_boards(path: Path) -> None:
    path.write_text("BOARDS = {}\n", encoding="utf-8")


def _edit_zip(path: Path) -> None:
    path.write_bytes(generate_boards.render_zip(_board_files(version="4.4.0")))


@pytest.mark.parametrize(
    ("name", "change"),
    [
        ("zephyr_boards.py", _remove),
        ("zephyr_boards.py", _edit_boards),
        ("zephyr_4.5.0_devicetree.zip", _remove),
        ("zephyr_4.5.0_devicetree.zip", _edit_zip),
    ],
)
def test_script_check_fails_on_an_outdated_file(
    script: ModuleType,
    capsys: pytest.CaptureFixture[str],
    name: str,
    change: Callable[[Path], None],
) -> None:
    """It names the file and leaves it alone."""
    script.main(check=False)
    path = script.components / "stm32" / "zephyr_variants" / name
    change(path)
    before = path.read_bytes() if path.is_file() else None
    capsys.readouterr()
    with pytest.raises(SystemExit) as err:
        script.main(check=True)
    assert err.value.code == 1
    out = capsys.readouterr().out
    assert (
        f"{path.relative_to(script.components.parent.parent)} is not up to date" in out
    )
    assert out.count("is not up to date") == 1
    assert (path.read_bytes() if path.is_file() else None) == before
