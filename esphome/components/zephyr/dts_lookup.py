"""Read a board's devicetree with Zephyr's own devicetree step."""

from collections.abc import Callable, Hashable, Sequence
import contextlib
import hashlib
import importlib
import json
import logging
from pathlib import Path
import pickle
import re
import subprocess
import sys
from types import ModuleType
from typing import Any
import zipfile
import zlib

import yaml

from esphome.core import CORE, EsphomeError
from esphome.core.config import environment_variables
from esphome.helpers import write_file, write_file_if_changed

from .const import (
    KEY_APP_OVERLAY,
    KEY_BOARD_EDT_CACHE,
    KEY_BOARD_LOOKUP_CACHE,
    KEY_BOARD_ROOT,
    KEY_MODULE_OVERRIDES,
    KEY_SHIELDS,
    KEY_SNIPPETS,
    KEY_ZEPHYR,
)
from .framework import (
    build_workspace,
    get_build_env,
    get_build_paths,
    install_toolchain,
)

_LOGGER = logging.getLogger(__name__)

# Runs some of Zephyr's CMake modules without a full build
_PACKAGE_HELPER = Path("cmake") / "package_helper.cmake"
_DTS_STEP_TIMEOUT = 120
# Lines of stdout shown when a failing step wrote nothing to stderr
_STDOUT_TAIL_LINES = 10
# Zephyr's package helper writes this notice to stderr on every run
_LOADING_NOTICE = "Loading Zephyr module(s)"
# Zephyr's lists of the step's input files: the devicetree sources with every file
# they include, and the bindings used
_DTS_DEPS = "zephyr.dts.d"
_BINDINGS_USED = "dts_bindings_used.txt"
# A path's escapes in zephyr.dts.d: "\ ", "\#" and "$$"
_MAKE_ESCAPE = re.compile(r"\\([ #])|\$\$")
# Zephyr's record of the run, with the board's folders: their board.yml and the
# revision.cmake pick the revision, and so the board's overlay files
# TODO: the Silicon Labs SDK (2026.6.0) doesn't write it in this step, so the board's
# folder is unknown there, or an earlier run's
BUILD_INFO = "build_info.yml"
# CMake files of the board's main folder that Zephyr includes before its dts module
_BOARD_CMAKE = ("revision.cmake", "pre_dt_board.cmake")
# Writes edt.pickle; Zephyr's build reruns the step when it changes too
_GEN_EDT = Path("scripts") / "dts" / "gen_edt.py"
# The arguments of the last run that finished; written last, so its presence means
# edt.pickle is complete
_RUN_ARGS = "esphome_dts_args.json"
# Its list of the run's input files
_INPUTS = "inputs"
# The same file for an edt.pickle made from a stored devicetree
_STORED_ARGS = "esphome_stored_dts_args.json"
# framework: overlays: app:, written for the step
_USER_OVERLAY = "user_app.overlay"
# Where the step writes, in its build folder: the preprocessed devicetree
DTS_PRE = Path("zephyr") / "zephyr.dts.pre"

# The stored devicetrees, made by script/generate-zephyr-boards.py: the list of boards,
# and for each board a folder with what Zephyr's gen_edt.py read and the board's folders
STORED_FORMAT = 1
STORED_INDEX = "index.json"
STORED_DTS = "zephyr.dts.pre"
STORED_ARGS = "gen_edt.json"
STORED_FILES = (STORED_DTS, STORED_ARGS, BUILD_INFO)
# Stands for the workspace's folder in them
STORED_WORKSPACE = "@WORKSPACE@"


class DtsReadError(Exception):
    """Why a board's devicetree couldn't be read."""


def _load_edtlib(zephyr_base: Path) -> ModuleType:
    """Import the workspace's own edtlib, which edt.pickle's classes come from.
    Raises DtsReadError."""
    bundled = (zephyr_base / "scripts" / "dts" / "python-devicetree" / "src").resolve()
    if not bundled.is_dir():
        raise DtsReadError(f"the workspace has no devicetree library in {bundled}")
    # Another workspace's copy may be loaded already
    for key in [
        k for k in sys.modules if k == "devicetree" or k.startswith("devicetree.")
    ]:
        del sys.modules[key]
    sys.path.insert(0, str(bundled))
    importlib.invalidate_caches()
    try:
        return importlib.import_module("devicetree.edtlib")
    except ImportError as exc:
        raise DtsReadError(f"can't load edtlib from {bundled}: {exc}") from exc
    finally:
        # Only needed for the import; the modules stay loaded
        with contextlib.suppress(ValueError):
            sys.path.remove(str(bundled))


def devicetree_zip(platform: str, framework_type: str, version: str) -> Path:
    """The file with the stored devicetrees of `platform`'s boards."""
    return (
        Path(__file__).parent.parent
        / platform
        / "zephyr_variants"
        / f"{framework_type}_{version}_devicetree.zip"
    )


def _stock_zip() -> Path | None:
    """The stored devicetrees for this build's Zephyr version, or None. They hold
    for an unchanged board and Zephyr only, so not with board_source:, shields:,
    snippets:, an app overlay, framework: source: or framework: modules:; Zephyr also
    reads many settings from the environment."""
    # deferred: zephyr's __init__ imports this module
    from . import zephyr_data

    data = zephyr_data()
    if (
        environment_variables()
        or any(
            data[key] is not None
            for key in (KEY_BOARD_ROOT, KEY_APP_OVERLAY, "sdk_source")
        )
        or data[KEY_SHIELDS]
        or data[KEY_SNIPPETS]
        or data[KEY_MODULE_OVERRIDES]
    ):
        return None
    manifest, _ = build_workspace()
    path = devicetree_zip(
        CORE.target_platform, manifest.framework_type, str(CORE.framework_version)
    )
    return path if path.is_file() else None


def _read_stored(zip_path: Path, board: str, workspace: str) -> dict[str, str] | None:
    """`board`'s stored files for a Zephyr installed in `workspace`, None when the
    board isn't stored. Raises DtsReadError."""
    # Escaped the same way in JSON and in the devicetree's line markers
    workspace = json.dumps(workspace, ensure_ascii=False)[1:-1]
    try:
        with zipfile.ZipFile(zip_path) as stored:
            index = json.loads(stored.read(STORED_INDEX))
            wanted = (STORED_FORMAT, str(CORE.framework_version))
            if (found := (index["format"], index["version"])) != wanted:
                raise ValueError(f"format and version {found}, not {wanted}")
            if board not in index["boards"]:
                return None
            return {
                name: stored.read(f"{board}/{name}")
                .decode()
                .replace(STORED_WORKSPACE, workspace)
                for name in STORED_FILES
            }
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        zipfile.BadZipFile,
        zlib.error,
    ) as err:
        raise DtsReadError(f"can't read {zip_path}: {err!r}") from err


def stored_edt(zip_path: Path, board: str) -> Any | None:
    """Run Zephyr's gen_edt.py on `board`'s stored devicetree and load the edt.pickle
    it writes, or the last run's when it read the same; None when the board isn't
    stored. Raises DtsReadError."""
    # deferred: zephyr's __init__ imports this module
    from . import zephyr_variant

    python, framework_path = get_build_paths(*build_workspace())
    files = _read_stored(zip_path, board, framework_path.as_posix())
    if files is None:
        return None
    try:
        gen_edt_args = json.loads(files[STORED_ARGS])
    except ValueError as err:
        raise DtsReadError(f"can't read {STORED_ARGS} in {zip_path}: {err}") from err
    build_dir = CORE.relative_build_path(".zephyr_dts").absolute()
    edt_pickle = build_dir / "zephyr" / "edt.pickle"
    args_file = build_dir / _STORED_ARGS
    digest = hashlib.sha256(json.dumps(files).encode()).hexdigest()
    run_args = json.dumps({"python": str(python), "stored": digest})
    # Before unpickling: edt.pickle's classes come from the workspace's edtlib
    _load_edtlib(framework_path / "zephyr")
    with contextlib.suppress(OSError, ValueError, DtsReadError):
        if args_file.read_text(encoding="utf-8") == run_args:
            return _read_edt(edt_pickle)

    _LOGGER.debug("Using the stored devicetree of board %s", board)
    try:
        _forget_last_run(build_dir)
        dts = build_dir / DTS_PRE
        dts.parent.mkdir(parents=True, exist_ok=True)
        dts.write_text(files[STORED_DTS], encoding="utf-8")
        # Where the live step leaves it, for what reads the board's folders
        (build_dir / BUILD_INFO).write_text(files[BUILD_INFO], encoding="utf-8")
    except OSError as exc:
        raise DtsReadError(f"can't prepare the run: {exc}") from exc
    cmd = [
        str(python),
        str(framework_path / "zephyr" / _GEN_EDT),
        "--dts",
        str(dts),
        "--dts-out",
        str(dts.with_name("zephyr.dts")),
        "--edt-pickle-out",
        str(edt_pickle),
        *gen_edt_args,
    ]
    sdk_path = install_toolchain(framework_path, zephyr_variant().toolchain)
    _run_dts_step(
        cmd, get_build_env(python, framework_path, sdk_path, None), framework_path
    )
    edt = _read_edt(edt_pickle)
    _save_run(args_file, run_args)
    return edt


def _save_run(args_file: Path, run_args: str) -> None:
    """Let the next build reuse this run's edt.pickle."""
    try:
        write_file(args_file, run_args)
    except EsphomeError as err:
        # Only costs the next build a rerun
        _LOGGER.warning(
            "%s (%s); the next build reads the devicetree again", err, err.__cause__
        )


def _forget_last_run(build_dir: Path) -> None:
    """A run that doesn't finish must leave nothing to reuse or read. Raises OSError."""
    for path in (
        _RUN_ARGS,
        _STORED_ARGS,
        Path("zephyr") / "edt.pickle",
        # Zephyr before 4.5 doesn't write it, so a list from another SDK's run would stay
        Path("zephyr") / _BINDINGS_USED,
    ):
        (build_dir / path).unlink(missing_ok=True)


def _stored_or_live_edt(board: str) -> Any:
    """`board`'s devicetree, from the stored ones when the build uses the board and
    Zephyr unchanged, else from Zephyr's dts step. Raises DtsReadError."""
    if (zip_path := _stock_zip()) is not None:
        try:
            if (edt := stored_edt(zip_path, board)) is not None:
                return edt
        except DtsReadError as err:
            _LOGGER.warning(
                "Can't use the stored devicetree of board %s, so ESPHome reads it "
                "from Zephyr: %s",
                board,
                err,
            )
    return reuse_or_build_edt(board)


def reuse_or_build_edt(board: str, cmake_args: Sequence[str] = ()) -> Any:
    """Run Zephyr's dts CMake module for `board` as its build does, with the SDK's
    compiler, and load the edt.pickle it writes; the last run's when none of its
    inputs changed. `cmake_args` are extra ones. Raises DtsReadError."""
    # deferred: zephyr's __init__ imports this module
    from . import zephyr_board_cmake_args, zephyr_data, zephyr_variant

    # build_workspace raises without a variant
    python, framework_path = get_build_paths(*build_workspace())
    zephyr_base = framework_path / "zephyr"
    # Code generation installs the workspace and toolchain before any lookup;
    # this finds the SDK's folder
    sdk_path = install_toolchain(framework_path, zephyr_variant().toolchain)

    # CMake runs in the workspace, so a relative path would point there
    build_dir = CORE.relative_build_path(".zephyr_dts").absolute()
    # The app folder Zephyr takes an app.overlay from; the components' one is
    # written later, from what this devicetree says
    app_dir = build_dir / "app"
    cmd = [
        str(python.with_name(f"cmake{python.suffix}")),
        f"-DBOARD={board}",
        f"-DWEST_PYTHON={python}",
        *cmake_args,
        "-S",
        str(app_dir),
        "-B",
        str(build_dir),
        "-DMODULES=dts",
        *zephyr_board_cmake_args(),
    ]
    if snippets := zephyr_data()[KEY_SNIPPETS]:
        cmd.append(f"-DSNIPPET={';'.join(snippets)}")
    if (app_overlay := zephyr_data()[KEY_APP_OVERLAY]) is not None:
        # Outside app_dir, where a newly added app.overlay would not rerun the
        # step; rewritten only when changed, so its time tells an edit apart
        overlay_file = build_dir / _USER_OVERLAY
        write_file_if_changed(overlay_file, app_overlay)
        cmd.append(f"-DEXTRA_DTC_OVERLAY_FILE={overlay_file}")
    # -D arguments must come before -P
    cmd += ["-P", str(zephyr_base / _PACKAGE_HELPER)]
    env = get_build_env(python, framework_path, sdk_path, None)
    # Zephyr reads many of its settings from the environment; a hash, since it
    # may hold secrets
    env_hash = hashlib.sha256(json.dumps(sorted(env.items())).encode()).hexdigest()
    run_args = {"cmd": cmd, "env": env_hash}
    out_dir = build_dir / "zephyr"
    edt_pickle = out_dir / "edt.pickle"
    args_file = build_dir / _RUN_ARGS
    # Before unpickling: edt.pickle's classes come from the workspace's edtlib
    _load_edtlib(zephyr_base)

    watched = [
        framework_path / "zephyr" / _GEN_EDT,
        # The project filter: an added project can add a devicetree root
        framework_path / ".west" / "config",
    ]
    if aliases := env.get("ZEPHYR_BOARD_ALIASES"):
        # Zephyr's boards.cmake includes it; CMake runs in the workspace
        watched.append(framework_path / aliases)
    if (
        reason := _rerun_reason(out_dir, app_dir, args_file, run_args, watched)
    ) is None:
        try:
            return _read_edt(edt_pickle)
        except DtsReadError as err:
            reason = str(err)
    # Seconds on a slow machine, so the user sees why
    _LOGGER.info("Reading the devicetree of board %s: %s", board, reason)
    try:
        _forget_last_run(build_dir)
        app_dir.mkdir(parents=True, exist_ok=True)
        # Zephyr's configuration_files.cmake stops without one
        (app_dir / "prj.conf").touch()
    except OSError as exc:
        raise DtsReadError(f"can't prepare the run: {exc}") from exc
    _run_dts_step(cmd, env, framework_path)
    edt = _read_edt(edt_pickle)
    try:
        inputs = [str(path) for path in _input_files(out_dir, app_dir)]
    except (OSError, ValueError) as err:
        # Only costs the next build a rerun
        _LOGGER.warning(
            "Can't list the devicetree step's input files (%s); the next build "
            "reads the devicetree again",
            err,
        )
        return edt
    # The input list too: a file that is gone has no time to compare
    _save_run(args_file, json.dumps({**run_args, _INPUTS: inputs}))
    return edt


def _run_dts_step(cmd: list[str], env: dict[str, str], cwd: Path) -> None:
    """Run Zephyr's dts CMake module or its gen_edt.py. Raises DtsReadError."""
    try:
        result = subprocess.run(  # noqa: S603
            cmd,
            capture_output=True,
            text=True,
            errors="replace",
            env=env,
            cwd=cwd,
            check=False,
            timeout=_DTS_STEP_TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        raise DtsReadError("Zephyr's devicetree step timed out") from exc
    except OSError as exc:
        raise DtsReadError(f"can't run {cmd[0]}: {exc}") from exc
    stderr = "\n".join(
        line
        for line in result.stderr.splitlines()
        if not line.startswith(_LOADING_NOTICE)
    ).strip()
    if result.returncode != 0:
        # CMake's errors go to stderr, its STATUS messages to stdout
        detail = stderr or "\n".join(
            result.stdout.strip().splitlines()[-_STDOUT_TAIL_LINES:]
        )
        raise DtsReadError(detail or f"exit code {result.returncode}")
    if stderr:
        # The devicetree's warnings; the firmware build prints them again
        _LOGGER.debug("Zephyr's devicetree step: %s", stderr)


def _read_edt(edt_pickle: Path) -> Any:
    """Unpickle the EDT that Zephyr's gen_edt.py wrote. Raises DtsReadError."""
    try:
        with edt_pickle.open("rb") as f:
            # Written by Zephyr's own gen_edt.py
            return pickle.load(f)  # noqa: S301
    except Exception as exc:  # noqa: BLE001
        # Any failure means the file can't be used; pickle raises many types
        raise DtsReadError(f"can't read {edt_pickle}: {exc}") from exc


def _input_files(out_dir: Path, app_dir: Path) -> list[Path]:
    """The step's input files, from the lists Zephyr wrote; a relative source is
    relative to `app_dir`, where the preprocessor runs. Raises OSError or
    ValueError."""
    # Make syntax: "target: dep dep \<newline> dep"; in a path a space is "\ ", "#" is
    # "\#" and "$" is "$$"
    deps = (out_dir / _DTS_DEPS).read_text(encoding="utf-8")
    target, *sources = re.split(r"(?<!\\)\s+", deps.replace("\\\n", " ").strip())
    if not target.endswith(":") or not sources:
        raise ValueError(f"{_DTS_DEPS} lists no sources")
    try:
        bindings = (out_dir / _BINDINGS_USED).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        # Zephyr before 4.5 (NCS 3.4, silabs) doesn't list them; they change only
        # with the SDK, which is part of the run's arguments
        bindings = []
    board_dirs = read_board_dirs(out_dir.parent / BUILD_INFO)
    # Zephyr only reads the main folder's, and only when they exist
    board_cmake = [
        path for name in _BOARD_CMAKE if (path := board_dirs[0] / name).is_file()
    ]
    return [
        *(app_dir / _MAKE_ESCAPE.sub(lambda m: m[1] or "$", s) for s in sources),
        *(Path(b) for b in bindings if b),
        *(d / "board.yml" for d in board_dirs),
        *board_cmake,
    ]


def read_board_dirs(build_info: Path) -> list[Path]:
    """The board's folders, main one first, from Zephyr's build_info.yml. Raises
    OSError or ValueError."""
    try:
        dirs = yaml.safe_load(build_info.read_text(encoding="utf-8"))["cmake"]["board"][
            "path"
        ]
    except (yaml.YAMLError, TypeError, KeyError) as err:
        raise ValueError(f"{BUILD_INFO} lists no board folder: {err!r}") from err
    if (
        not isinstance(dirs, list)
        or not dirs
        or not all(isinstance(d, str) for d in dirs)
    ):
        raise ValueError(f"{BUILD_INFO} lists no board folder")
    return [Path(d) for d in dirs]


def _rerun_reason(
    out_dir: Path,
    app_dir: Path,
    args_file: Path,
    run_args: dict[str, Any],
    watched: list[Path],
) -> str | None:
    """Why the last run's edt.pickle can't be reused: other arguments or
    environment, an input file added or gone, or one of them or `watched` newer
    than it. None when it can."""
    try:
        saved = json.loads(args_file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "no finished earlier run"
    except (OSError, ValueError) as err:
        return f"can't read {args_file}: {err}"
    if (
        not isinstance(saved, dict)
        or saved.keys() != {*run_args, _INPUTS}
        or not isinstance(saved[_INPUTS], list)
        or not all(isinstance(path, str) for path in saved[_INPUTS])
    ):
        return f"{args_file} has unexpected contents"
    if saved["cmd"] != run_args["cmd"]:
        return "the board or CMake arguments changed"
    if saved["env"] != run_args["env"]:
        return "the environment changed"
    try:
        built = (out_dir / "edt.pickle").stat().st_mtime_ns
        inputs = _input_files(out_dir, app_dir)
    except (OSError, ValueError) as err:
        return f"the last run's output is incomplete: {err}"
    # Such as a revision.cmake added or deleted
    if changed := {str(path) for path in inputs}.symmetric_difference(saved[_INPUTS]):
        return f"input files added or gone: {', '.join(sorted(changed))}"
    for path in (*inputs, *watched):
        try:
            # Equal counts as changed: a coarse clock can't order them
            if path.stat().st_mtime_ns >= built:
                return f"{path} changed"
        except OSError as err:
            return f"can't check {path}: {err}"
    return None


def _get_edt(board: str) -> Any:
    """The parsed devicetree of `board`, read once per board and build. Raises
    EsphomeError when it can't be read."""
    # Set with the variant; nrf52 has none
    if (cache := CORE.data[KEY_ZEPHYR].get(KEY_BOARD_EDT_CACHE)) is None:
        raise EsphomeError("This build has no Zephyr variant, so no devicetree to read")
    if board not in cache:
        try:
            cache[board] = _stored_or_live_edt(board)
        except DtsReadError as err:
            raise EsphomeError(
                f"Can't read the devicetree of board {board!r}: {err}"
            ) from err
    return cache[board]


def _cached_for_board[T](board: str, name: Hashable, build: Callable[[], T]) -> T:
    """`build()`'s result for `board`, worked out once per board and build; nothing
    is kept when it raises. `name` tells the lookups apart, with their arguments."""
    cache = CORE.data[KEY_ZEPHYR].setdefault(KEY_BOARD_LOOKUP_CACHE, {})
    if (key := (board, name)) not in cache:
        cache[key] = build()
    return cache[key]


def _natural_key(label: str) -> tuple[list[str | int], str]:
    """Numbers compare as numbers, so usart2 comes before usart10."""
    parts = [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", label)]
    return parts, label


def _bus_node_labels(board: str, bus: str, *, by_class: bool = False) -> list[str]:
    """Labels of the nodes whose binding says ``bus: <bus>`` (``class: <bus>`` with
    ``by_class``), enabled ones first; vendors name these nodes too differently for a
    label pattern. Read once per board, with one warning for the nodes ESPHome can't
    name."""
    return _cached_for_board(
        board,
        ("class" if by_class else "bus", bus),
        lambda: _scan_bus_node_labels(board, bus, by_class),
    )


def _scan_bus_node_labels(board: str, bus: str, by_class: bool) -> list[str]:
    edt = _get_edt(board)
    enabled: list[str] = []
    disabled: list[str] = []
    unlabeled: list[str] = []
    for node in edt.nodes:
        # NCS 3.4's edtlib has no Node.classes; its nRF chips have no CAN controller
        if bus not in (getattr(node, "classes", ()) if by_class else node.buses):
            continue
        if not node.labels:
            unlabeled.append(node.path)
            continue
        (enabled if node.status == "okay" else disabled).append(node.labels[0])
    if unlabeled:
        # Such as a zephyr,console set by path; Zephyr's own boards use labels
        chosen: dict[str, list[str]] = {}
        for name, node in edt.chosen_nodes.items():
            chosen.setdefault(node.path, []).append(name)
        _LOGGER.warning(
            "Board '%s': ESPHome can't use these %s nodes, which have no label: %s",
            board,
            bus,
            ", ".join(
                f"{path} ({', '.join(chosen[path])})" if path in chosen else path
                for path in unlabeled
            ),
        )

    result = sorted(set(enabled), key=_natural_key) + sorted(
        set(disabled) - set(enabled), key=_natural_key
    )
    _LOGGER.debug("Nodes with bus '%s' on board '%s': %s", bus, board, result)
    return result


def _find_node_label_by_compat(
    board: str, compat: str, *, enabled_only: bool = False
) -> str | None:
    """The label of the first node whose ``compatible`` has ``compat``, enabled or
    not (only enabled ones with ``enabled_only``), or None if the board has no
    labelled one. Read once per board."""

    def build() -> str | None:
        for node in _get_edt(board).nodes:
            if (
                compat in node.compats
                and node.labels
                and (not enabled_only or node.status == "okay")
            ):
                return node.labels[0]
        return None

    name = ("label", compat, "okay") if enabled_only else ("label", compat)
    return _cached_for_board(board, name, build)


def _find_node_ref_by_compat(board: str, compat: str) -> str | None:
    """The first ``compat`` node as ``&`` takes it, enabled or not: a labelled one's
    label, else the first one's ``{path}``, or None if the board has no such node. Read
    once per board."""

    def build() -> str | None:
        path = None
        for node in _get_edt(board).nodes:
            if compat not in node.compats:
                continue
            if node.labels:
                return node.labels[0]
            path = path or f"{{{node.path}}}"
        return path

    return _cached_for_board(board, ("compat", compat), build)


def get_rng_node_ref(board: str, compat: str) -> str | None:
    """The board's RNG as ``&`` takes it: the ``zephyr,entropy`` node, else the first
    ``compat`` node, labelled ones first, which SoC files may ship disabled. An
    unlabelled node comes as ``{path}``."""

    def build() -> str | None:
        node = _get_edt(board).chosen_node("zephyr,entropy")
        if node is not None:
            return node.labels[0] if node.labels else f"{{{node.path}}}"
        return _find_node_ref_by_compat(board, compat)

    return _cached_for_board(board, ("rng", compat), build)


def get_watchdog_node_label(board: str) -> tuple[str | None, bool]:
    """``(label, already_working)`` for the board's watchdog, read once per board.

    The watchdog0 alias wins, even disabled, unless the variant's compatible_watchdogs
    leaves it out: some boards alias a window watchdog too short for hal.cpp. Otherwise
    the first listed one, enabled first. With already_working True the label may be
    None, as nothing needs it; with it False, None means no usable watchdog, which a
    caller enabling one must report."""
    return _cached_for_board(board, "watchdog", lambda: _find_watchdog(board))


def _compatible_watchdogs(board: str) -> list[Any]:
    """The labeled nodes the variant's compatible_watchdogs lists, enabled first."""
    # deferred: zephyr's __init__ imports this module
    from . import zephyr_variant

    compatible = zephyr_variant().compatible_watchdogs
    # sorted() keeps devicetree order otherwise
    return sorted(
        (
            node
            for node in _get_edt(board).nodes
            if node.labels and node.matching_compat in compatible
        ),
        key=lambda node: node.status != "okay",
    )


def get_watchdog_labels(board: str) -> list[str]:
    """The board's watchdogs that ESPHome can use, enabled ones first."""
    return [node.labels[0] for node in _compatible_watchdogs(board)]


def _find_watchdog(board: str) -> tuple[str | None, bool]:
    # deferred: zephyr's __init__ imports this module
    from . import zephyr_variant

    edt = _get_edt(board)
    compatible = zephyr_variant().compatible_watchdogs
    aliased = None
    unlisted = None
    for node in edt.nodes:
        if "watchdog0" not in node.aliases:
            continue
        # An alias to a watchdog the variant doesn't list counts as no alias
        if node.matching_compat not in compatible:
            unlisted = node
        elif node.status == "okay":
            return (node.labels[0] if node.labels else None), True
        else:
            aliased = node
    # The board's own choice, though disabled, before any guess
    if aliased is not None and aliased.labels:
        return aliased.labels[0], False
    watchdogs = _compatible_watchdogs(board)
    label = watchdogs[0].labels[0] if watchdogs else None
    replaced = aliased if aliased is not None else unlisted
    if replaced is not None:
        _LOGGER.warning(
            "Board '%s': its watchdog0 alias names %s, which %s; using %s instead",
            board,
            replaced.path,
            "is disabled and has no label to enable it by"
            if aliased is not None
            else f"is {replaced.matching_compat}, not in the variant's "
            "compatible_watchdogs",
            label or "no watchdog",
        )
    return label, False


def get_console_uart_label(board: str) -> str | None:
    """The label of the board's ``zephyr,console`` UART, or None."""
    node = _get_edt(board).chosen_node("zephyr,console")
    if node is None or not node.labels:
        return None
    return node.labels[0]


_USB_UART_COMPATS = {"zephyr,cdc-acm-uart", "espressif,esp32-usb-serial"}


def get_uart_controller_labels(board: str) -> list[str]:
    """The board's UART labels, enabled ones first."""
    return _bus_node_labels(board, "uart")


def _discover_uart_node_labels(board: str) -> dict[str, str]:
    """The board's UART labels by ESPHome name, the label in upper case. USB_CDC is
    also the first CDC ACM UART, enabled ones first, so it is the one name that can
    move when an overlay enables another CDC ACM UART."""

    def build() -> dict[str, str]:
        labels = get_uart_controller_labels(board)
        cdc_acm = {
            node.labels[0]
            for node in _get_edt(board).compat2nodes.get("zephyr,cdc-acm-uart", [])
            if node.labels
        }
        mapping = {label.upper(): label for label in labels}
        if (usb_cdc := next((x for x in labels if x in cdc_acm), None)) is not None:
            mapping = {"USB_CDC": usb_cdc, **mapping}
        return mapping

    return _cached_for_board(board, "uart_map", build)


def resolve_uart_node_label(board: str, hw_uart: str) -> str:
    """The devicetree label of ``hw_uart`` ("USART2", "LPUART1", ...) on ``board``.
    Runs during code generation, so it raises EsphomeError."""
    mapping = _discover_uart_node_labels(board)
    if (label := mapping.get(hw_uart.upper())) is None:
        raise EsphomeError(
            f"Board '{board}' has no '{hw_uart}': its devicetree has "
            f"{len(set(mapping.values()))} UART(s): {', '.join(mapping) or 'none'}"
        )
    _LOGGER.debug("%s on board '%s' is %s", hw_uart, board, label)
    return label


def is_usb_uart(board: str, label: str) -> bool:
    """True if UART ``label`` is a USB port, which has no pins."""
    return not _USB_UART_COMPATS.isdisjoint(_labeled_node(board, label).compats)


def uart_has_pins(board: str, label: str) -> bool:
    """True if the board's devicetree enables UART ``label`` or gives it pins."""
    return _labeled_node(board, label).status == "okay" or has_pinctrl_configured(
        board, label
    )


def get_uart_port_name(board: str, label: str) -> str:
    """The ESPHome name of the UART with devicetree label ``label``: USB_CDC for that
    port, else the label in upper case."""
    mapping = _discover_uart_node_labels(board)
    return next((n for n, node in mapping.items() if node == label), label.upper())


def get_console_uart_name(board: str) -> str:
    """The ESPHome name of the board's ``zephyr,console`` UART. Raises EsphomeError
    when the board has none."""
    if (label := get_console_uart_label(board)) is None:
        raise EsphomeError(
            f"Board '{board}' has no console UART; set the logger's hardware_uart: to "
            f"one of {', '.join(_discover_uart_node_labels(board)) or 'none'}"
        )
    return get_uart_port_name(board, label)


def get_can_controller_labels(board: str) -> list[str]:
    """Return CAN controller node labels (enabled first, then disabled). CAN bindings
    have no ``bus:``; can-controller.yaml gives them ``class: can``."""
    return _bus_node_labels(board, "can", by_class=True)


def get_i2c_controller_labels(board: str) -> list[str]:
    """Return I2C controller node labels (enabled first, then disabled)."""
    return _bus_node_labels(board, "i2c")


def get_spi_controller_labels(board: str) -> list[str]:
    """Return SPI controller node labels (enabled first, then disabled)."""
    return _bus_node_labels(board, "spi")


def resolve_zephyr_bus(
    platform: str, board: str, override_key: str, override: str | None = None
) -> str:
    """Resolve board's bus label, trying explicit override, then DTS
    auto-detection, in that priority order.
    override_key (required, no default) is the platform's own override YAML key
    -- a wrong guess here would point the error message at a key that doesn't
    exist."""
    if override is not None:
        validate_dts_label_exists(platform, board, override)
        _LOGGER.info(
            "[zephyr] %s bus for '%s': %s (explicit override)",
            platform.upper(),
            board,
            override,
        )
        return override

    buses = _BUS_LOOKUP[platform](board)
    if buses:
        if len(buses) > 1:
            _LOGGER.info(
                "[zephyr] Multiple %s buses on '%s': %s; using '%s'",
                platform.upper(),
                board,
                buses,
                buses[0],
            )
        else:
            _LOGGER.info(
                "%s bus on board '%s' is %s",
                platform.upper(),
                board,
                buses[0],
            )
        return buses[0]

    detail = (
        f"Board '{board}' has no enabled {platform.upper()} buses in its DTS. "
        "Verify the board name or check the board's DTS file."
    )
    override_hint = f"    {override_key}: {platform}0  # replace with your board's Zephyr {platform.upper()} bus label"
    raise EsphomeError(
        f"Cannot determine {platform.upper()} bus label for board '{board}'. "
        f"{detail}\n"
        f"To explicitly set the bus label, configure it directly on your {platform}: entry:\n"
        f"  {platform}:\n"
        f"{override_hint}"
    )


def validate_dts_label_exists(platform: str, board: str, label: str) -> bool:
    """Warn, don't raise, if label isn't among board's known DTS nodes -- it may be
    declared in the user's own `framework: overlays:`, invisible to this scan. Returns
    False then, so a caller can skip a forward-referencing `&label { ... }` override."""
    lookup_fn = _BUS_LOOKUP.get(platform)
    labels = lookup_fn(board) if lookup_fn is not None else None
    if labels is not None and label not in labels:
        _LOGGER.warning(
            "'%s' is not among the %s devicetree nodes ESPHome found on board '%s' "
            "(%s) -- assuming it's declared in your own `framework: overlays:`. If not, "
            "this will fail at devicetree-compile time.",
            label,
            platform.upper(),
            board,
            ", ".join(labels) or "none found",
        )
        return False
    return True


def normalize_dts_label(value: str) -> str:
    """Strip a leading '&' (added internally at overlay-generation time) and
    lowercase (Zephyr devicetree labels are always lowercase)."""
    value = value.removeprefix("&")
    return value.lower()


def _labeled_node(board: str, label: str) -> Any:
    """The node that carries devicetree label ``label``, or None."""
    return _get_edt(board).label2node.get(label)


def _pinctrl_node(board: str, label: str) -> Any:
    """The node labeled ``label``, or its nearest ancestor, that has pinctrl-<N>
    properties; None if neither has. Some vendors (e.g. Renesas RA's sci<N>/uart<N>
    split) put pinctrl on a parent node."""
    node = _labeled_node(board, label)
    while node is not None and not node.pinctrls:
        node = node.parent
    return node


def node_status(board: str, label: str) -> str | None:
    """The status of the node labeled `label`; None when the board has no such node."""

    def build() -> str | None:
        node = _labeled_node(board, label)
        return None if node is None else node.status

    return _cached_for_board(board, ("status", label), build)


def rtt_node_exists(board: str, label: str) -> bool:
    """True if the board's devicetree has an RTT node labeled `label`, which a
    second node with that label would clash with."""
    return _cached_for_board(
        board,
        ("rtt", label),
        lambda: _labeled_node(board, label) is not None,
    )


def has_pinctrl_configured(board: str, label: str) -> bool:
    """Return True if the node with devicetree label `label`, or an ancestor, has a
    pinctrl-<N> property. Checks ancestors because some vendors (e.g. Renesas RA's
    sci<N>/uart<N> split) put pinctrl on a parent node, not the node a port label
    resolves to -- no Zephyr binding guarantees a `<label>_default` name exists."""
    return _cached_for_board(
        board,
        ("has_pinctrl", label),
        lambda: _pinctrl_node(board, label) is not None,
    )


def get_gpio_port_size(board: str, label: str) -> int:
    """Return how many pins the GPIO controller `label` has (0 if the board has no
    such node)."""

    def build() -> int:
        node = _labeled_node(board, label)
        if node is None:
            return 0
        ngpios = node.props.get("ngpios")
        # 32 is the gpio-controller binding's documented default.
        return ngpios.val if ngpios is not None else 32

    return _cached_for_board(
        board,
        ("gpio", label),
        build,
    )


def board_has_pm_states(board: str) -> bool:
    """Return True if board's DTS declares a "zephyr,power-state" node -- the real
    per-board signal for whether CONFIG_PM does anything here, tracking each SoC's
    own `select HAS_PM` (confirmed: present for esp32/silabs, absent for
    nrf52/rp2040). Boards without it still run arch_cpu_idle() unconditionally, but
    how much power that actually saves is SoC-specific and not verified here."""
    return _cached_for_board(
        board,
        "pm_states",
        lambda: any(
            "zephyr,power-state" in node.compats for node in _get_edt(board).nodes
        ),
    )


def board_has_cpu_freq_pstates(board: str) -> bool:
    """Return True if board's DTS declares a "performance-states" container node.
    Unlike power-states, cpu_freq P-state bindings are per-SoC (e.g.
    "nxp,mcxn-pstate" never appears as "zephyr,pstate" too), so the container
    node's name, not a shared compatible, is the only thing to match on."""
    return _cached_for_board(
        board,
        "cpu_freq_pstates",
        lambda: any(
            node.name == "performance-states" for node in _get_edt(board).nodes
        ),
    )


def _pinctrl_states_for_node(node) -> list[tuple[str, list[str]]] | None:
    """Return [(real_label, child_group_names), ...] built from `node`'s own
    pinctrl-<N> properties, or None if a referenced conf node lacks a label."""
    states: list[tuple[str, list[str]]] = []
    for pinctrl in node.pinctrls:
        conf_nodes = pinctrl.conf_nodes
        if not conf_nodes or not conf_nodes[0].labels:
            return None
        conf_node = conf_nodes[0]
        states.append((conf_node.labels[0], list(conf_node.children)))
    return states


def get_pinctrl_states(board: str, label: str) -> list[tuple[str, list[str]]] | None:
    """Return [(real_label, child_group_names), ...] for every pinctrl-<N> state
    on the node `label` (or an ancestor) -- e.g. both "default" and "sleep" --
    or None if the node has none, or a state's node has no label. Reads the real pinctrl-<N> = <&...> phandles via
    edtlib's Node.pinctrls[*].conf_nodes instead of guessing a
    `<label>_default`-style name, which no Zephyr binding guarantees (e.g.
    esp32 labels it `spim<N>_default` for `&spi<N>`, not `spi<N>_default`)."""

    def build() -> list[tuple[str, list[str]]] | None:
        node = _pinctrl_node(board, label)
        return None if node is None else _pinctrl_states_for_node(node)

    return _cached_for_board(board, ("pinctrl_states", label), build)


def get_pinctrl_state_names(board: str, label: str) -> list[str] | None:
    """Return the real pinctrl-names strings (e.g. ["default", "sleep"]), in
    pinctrl-<N> order, for the node `label` (or an ancestor) -- or None if
    the node has none, or a state is unnamed. Needed because overriding pinctrl-0 must restate every state
    with a matching pinctrl-names count, or it's a DTS compile error."""

    def build() -> list[str] | None:
        if (node := _pinctrl_node(board, label)) is None:
            return None
        names = [p.name for p in node.pinctrls]
        return names if all(name is not None for name in names) else None

    return _cached_for_board(board, ("pinctrl_state_names", label), build)


def get_pinctrl_group_property(
    board: str, pinctrl_label: str, group_name: str, property_name: str
) -> list[int] | None:
    """Return the resolved integer values of `property_name` (e.g. "pinmux")
    on the child node `group_name` of the devicetree node labeled
    `pinctrl_label`, or None if the group or property isn't there. `pinctrl_label` is expected to be
    a real label already resolved via get_pinctrl_states() -- this lets a
    caller decode a family's own bit-encoding (e.g. ESP32's ESP32_PINMUX
    sig_i/sig_o fields) to determine which group carries which signal from
    real, already-parsed data, instead of assuming group order."""

    def build() -> list[int] | None:
        node = _labeled_node(board, pinctrl_label)
        group_node = None if node is None else node.children.get(group_name)
        if group_node is None:
            return None
        prop = group_node.props.get(property_name)
        if prop is None or not isinstance(prop.val, list):
            return None
        return prop.val

    return _cached_for_board(
        board,
        ("pinctrl_group", pinctrl_label, group_name, property_name),
        build,
    )


def get_silabs_adc0_analog_buses(board: str) -> list[int]:
    """The `silabs,analog-bus` values of adc0's pinctrl groups, in every state."""

    def build() -> list[int]:
        return [
            value
            for state, groups in get_pinctrl_states(board, "adc0") or []
            for group in groups
            for value in get_pinctrl_group_property(
                board, state, group, "silabs,analog-bus"
            )
            or []
        ]

    return _cached_for_board(
        board,
        "adc0_analog_bus",
        build,
    )


def get_existing_cdc_acm_uart_label(board: str) -> str | None:
    """Return an already-enabled `zephyr,cdc-acm-uart` node's label, or None.
    Matched by `compatible`, not label name -- board-provided CDC-ACM nodes don't
    follow any consistent label naming convention (e.g. the generic
    cdc_acm_serial.dtsi snippet labels its node `board_cdc_acm_uart`)."""
    return _find_node_label_by_compat(board, "zephyr,cdc-acm-uart", enabled_only=True)


def get_nfct_pins_node_label(board: str) -> str | None:
    """Label of the node that takes `nfct-pins-as-gpios`: the NFCT node itself on
    nRF54 (nordic,nrf-nfct-v2), the UICR on nRF52/nRF5340, or None without NFCT."""
    if label := _find_node_label_by_compat(board, "nordic,nrf-nfct-v2"):
        return label
    if _find_node_label_by_compat(board, "nordic,nrf-nfct"):
        return _find_node_label_by_compat(board, "nordic,nrf-uicr")
    return None


# Maps feature name → list of DTS compatible strings that indicate its presence.
# A feature is reported when any of its compatibles appears in an enabled node.
_FEATURE_COMPATIBLES: dict[str, list[str]] = {
    "BLE": ["nordic,nrf-radio"],
    "IEEE802154": ["nordic,nrf-ieee802154", "espressif,esp32-ieee802154"],
    "NFC": ["nordic,nrf-nfct"],
    "USB": [
        "nordic,nrf-usbd",
        "nordic,nrf-udc",
        "nordic,nrf-usbhs",
        "zephyr,usb-device",
    ],
    "WiFi": [
        "espressif,esp32-wifi",
        "espressif,esp32s2-wifi",
        "espressif,esp32s3-wifi",
        "infineon,cat1-wifi",
        "nordic,wlan",
    ],
    "CAN": [
        "bosch,m_can",
        "microchip,mcp2515",
        "nordic,nrf-can",
        "nxp,flexcan",
        "st,stm32-can",
        "st,stm32-fdcan",
    ],
}


def get_board_features(board: str) -> list[str]:
    """Return sorted hardware feature names detected via DTS `compatible`
    matches. Disabled nodes count -- the SoC has
    the hardware either way, an application overlay just hasn't turned it on."""
    return _cached_for_board(
        board,
        "features",
        lambda: _scan_board_features(board),
    )


def _scan_board_features(board: str) -> list[str]:
    present_compats: set[str] = set()
    for node in _get_edt(board).nodes:
        present_compats.update(node.compats)
    return sorted(
        name
        for name, compats in _FEATURE_COMPATIBLES.items()
        if any(c in present_compats for c in compats)
    )


def get_board_yaml_supported(board: str) -> list[str]:
    """Return the board's own `supported:` list from its Twister YAML; empty when
    it has none. Read once per board."""
    return _cached_for_board(
        board,
        "yaml_supported",
        lambda: _lookup_board_yaml_supported(board),
    )


def _lookup_board_yaml_supported(board: str) -> list[str]:
    # The devicetree step writes the board's folders to build_info.yml
    _get_edt(board)
    try:
        board_dir = read_board_dirs(
            CORE.relative_build_path(".zephyr_dts") / BUILD_INFO
        )[0]
    except (OSError, ValueError) as exc:
        _LOGGER.debug("[zephyr] No board folder for '%s': %s", board, exc)
        return []

    yaml_file = _find_board_yaml(board_dir, board)
    if yaml_file is None:
        _LOGGER.debug("[zephyr] No board metadata YAML found for '%s'", board)
        return []

    try:
        doc = yaml.safe_load(yaml_file.read_text())
    except (OSError, yaml.YAMLError) as exc:
        _LOGGER.debug("[zephyr] Failed to parse board YAML for '%s': %s", board, exc)
        return []

    if not isinstance(doc, dict):
        return []
    return sorted(str(s) for s in doc.get("supported") or [])


def _find_qualified_file(board_dir: Path, board: str, suffix: str) -> Path | None:
    """Find board's suffix file, trying progressively less-qualified name
    variants -- HWMv2 board strings can be arbitrarily deep, but the on-disk
    filename doesn't always include every segment."""
    # HWMv2 board strings are "<board>[/<soc>[/<variant>[/...]]]" (arbitrarily deep,
    # e.g. rpi_pico2's rp2350a/m33_0/w/mcuboot). The on-disk filename joins every
    # remaining segment with "_", except <soc> is dropped when it's already part of
    # the board dirname (esp32c6_devkitc/esp32c6/hpcore -> _hpcore.dts, not
    # _esp32c6_hpcore.dts) -- hence trying fully-qualified, then soc-dropped, then bare.
    #
    # A "@<revision>" suffix never appears in base .dts/.yaml filenames -- only
    # revision *overlay* filenames include it (built by _find_revision_overlay()
    # instead) -- so it's always stripped here.
    parts = board.split("/")
    board_dirname = parts[0].split("@", 1)[0]
    rest = parts[1:]

    if rest:
        qualified = board_dir / f"{board_dirname}_{'_'.join(rest)}{suffix}"
        if qualified.exists():
            return qualified

    if len(rest) > 1:
        qualified = board_dir / f"{board_dirname}_{'_'.join(rest[1:])}{suffix}"
        if qualified.exists():
            return qualified

    exact = board_dir / f"{board_dirname}{suffix}"
    if exact.exists():
        return exact

    return None


def _find_board_yaml(board_dir: Path, board: str) -> Path | None:
    """Find board's Twister board-metadata YAML -- carries the author's own
    declared `supported:` capability list, independent of the DTS."""
    found = _find_qualified_file(board_dir, board, ".yaml")
    if found is not None:
        return found

    candidates = list(board_dir.glob("*.yaml"))
    return candidates[0] if candidates else None


# A partition node either lives under a parent with one of these compatibles
# (mainline convention), or sets one of these on itself directly (this project's
# custom boards, which use "zephyr,mapped-partition" per-child instead).
_PARTITION_PARENT_COMPATS = {"fixed-partitions"}


_PARTITION_NODE_COMPATS = {"zephyr,mapped-partition", "fixed-subpartitions"}


def get_board_partitions(board: str) -> list[tuple[str, int, int]]:
    """Return (label, offset, size) flash partitions defined by the board's DTS,
    sorted by offset."""
    return _cached_for_board(
        board,
        "partitions",
        lambda: _scan_board_partitions(board),
    )


def _scan_board_partitions(board: str) -> list[tuple[str, int, int]]:
    partitions: list[tuple[str, int, int]] = []
    for node in _get_edt(board).nodes:
        if node.label is None or not node.regs:
            continue
        own_compats = set(node.compats)
        parent_compats = set(node.parent.compats) if node.parent else set()
        if (
            own_compats & _PARTITION_NODE_COMPATS
            or parent_compats & _PARTITION_PARENT_COMPATS
        ):
            partitions.append((node.label, node.regs[0].addr, node.regs[0].size))

    partitions.sort(key=lambda p: p[1])
    return partitions


def _format_size(num_bytes: int) -> str:
    if num_bytes % 1024 == 0:
        return f"{num_bytes // 1024}K"
    return f"{num_bytes}B"


def log_board_capabilities(
    board: str,
    variant_name: str,
    variant,
    framework_ver: str,
    board_root: Path | None,
    shields: list[str] | None = None,
    watchdog_timeout_ms: int = 0,
) -> None:
    """Log one INFO block of what Zephyr thinks board can do -- purely
    informational (never restricts/warns), with every line always present so a
    user doesn't have to dig through the board definition folder themselves."""
    source = (
        f"custom board, from board_source: {Path(board_root).resolve()}"
        if board_root is not None
        else "stock Zephyr board"
    )
    lines = [
        (
            f"[zephyr] Board '{board}' ({source}), variant {variant_name}, "
            f"Zephyr {framework_ver}"
        ),
    ]
    if shields:
        lines.append(f"[zephyr] Shields: {', '.join(shields)}")
    lines.append(
        "[zephyr] hardware available to ESPHome, from the board and any shields:, "
        "snippets: and overlays:"
    )

    yaml_supported = get_board_yaml_supported(board)
    lines.append(
        "[zephyr]   Declared in board definition: "
        + (", ".join(yaml_supported) if yaml_supported else "(unavailable)")
    )

    dts_features = get_board_features(board)
    lines.append(
        "[zephyr]   Transports available on this hardware (may be disabled): "
        + (", ".join(dts_features) if dts_features else "(none)")
    )

    lines.append(
        "[zephyr]   (e) = enabled, (d) = disabled; ESPHome enables a disabled bus "
        "if your YAML uses it"
    )
    for name, labels in (
        ("CAN buses", get_can_controller_labels(board)),
        ("I2C buses", get_i2c_controller_labels(board)),
        ("SPI buses", get_spi_controller_labels(board)),
        ("UART buses", get_uart_controller_labels(board)),
        ("Watchdogs", get_watchdog_labels(board)),
    ):
        lines.append(
            f"[zephyr]   {name} present: "
            + (
                ", ".join(
                    f"{label}({'e' if _labeled_node(board, label).status == 'okay' else 'd'})"
                    for label in labels
                )
                or "(none)"
            )
        )

    if watchdog_timeout_ms > 0:
        label, working = get_watchdog_node_label(board)
        # An enabled watchdog0 needs no label
        chosen = label or ("watchdog0" if working else "(none usable)")
        lines.append(
            f"[zephyr]   Watchdog chosen: {chosen}, timeout {watchdog_timeout_ms} ms"
        )

    if uart_names := _discover_uart_node_labels(board):
        lines.append("[zephyr]   hardware_uart label mapping:")
        name_width = max(len(name) for name in uart_names)
        for name, label in uart_names.items():
            lines.append(f"[zephyr]     {name:<{name_width}}  {label}")
    else:
        lines.append("[zephyr]   hardware_uart label mapping: (none)")

    lines.append(
        "[zephyr]   MCUboot swap methods this variant's port supports: "
        + (
            ", ".join(sorted(variant.swap_methods))
            if variant.swap_methods
            else "(none)"
        )
    )

    # Only shown when this variant has real MCUboot/OTA involvement.
    if variant.swap_methods:
        partitions = get_board_partitions(board)
        if partitions:
            lines.append("[zephyr]   Flash partitions:")
            label_width = max(len(label) for label, _, _ in partitions)
            for label, addr, size in partitions:
                lines.append(
                    f"[zephyr]     {label:<{label_width}}  0x{addr:06x} - {_format_size(size):>6}"
                )
        else:
            lines.append("[zephyr]   Flash partitions: (none)")

    _LOGGER.info("\n".join(lines))


_BUS_LOOKUP: dict[str, Callable[[str], list[str] | None]] = {
    "can": get_can_controller_labels,
    "i2c": get_i2c_controller_labels,
    "spi": get_spi_controller_labels,
    "uart": get_uart_controller_labels,
}
