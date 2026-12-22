"""Install the Zephyr framework for Zephyr toolchain builds."""

from dataclasses import replace
import hashlib
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import TYPE_CHECKING

import yaml

from esphome.build_helpers.tools_cache import ZEPHYR_TOOLS_CACHE, tools_cache_path
import esphome.config_validation as cv
from esphome.const import (
    CONF_ENVIRONMENT_VARIABLES,
    CONF_ESPHOME,
    CONF_PATH,
    CONF_REF,
    CONF_TYPE,
    CONF_URL,
    TYPE_LOCAL,
)
from esphome.core import CORE, EsphomeError
from esphome.core.config import environment_variables
from esphome.framework_helpers import (
    get_python_env_executable_path,
    install_lock,
    rmdir,
    run_command_ok,
)
from esphome.types import ConfigType

from .build_zephyr import add_ccache_env
from .const import COMMIT_SHA_RE, KEY_SDK_SOURCE_RESOLVED_REF
from .framework_helpers import (
    ensure_espressif_requirements,
    ensure_venv,
    ensure_zephyr_requirements,
    fetch_missing_west_projects,
    install_framework,
    install_local_framework,
    patch_gen_defines_dts_path,
    patch_west_build_source_dir_relpath,
    refresh_framework,
    workspace_installed,
)
from .sdk_install import ensure_sdk

if TYPE_CHECKING:
    from .variants import ZephyrManifest, ZephyrModule

_LOGGER = logging.getLogger(__name__)

_REQUIREMENTS: Path = Path(__file__).parent / "requirements.txt"
# The SDK versions in use are unknown; a partial download untouched this long has no owner,
# so a download interrupted more than a day ago starts over
_STALE_DOWNLOAD_AGE: int = 24 * 60 * 60
# The build's tools keep their own settings there; Python takes the home folder from
# USERPROFILE on Windows
_HOME_VAR: str = "USERPROFILE" if os.name == "nt" else "HOME"
# The shell's variables the build keeps. On Windows, Python and sockets need
# SYSTEMROOT and the compiler writes its temporary files to TEMP or TMP
_SHELL_VARS: tuple[str, ...] = (
    (_HOME_VAR, "SYSTEMROOT", "TEMP", "TMP") if os.name == "nt" else (_HOME_VAR,)
)
_REPLACING_VARS: frozenset[str] = frozenset(
    {"APPLICATION_CONFIG_DIR", "CONF_FILE", "DTC_OVERLAY_FILE"}
)


def validate_environment_variables(config: ConfigType) -> None:
    """Final validation: each of these makes Zephyr skip the prj.conf or app.overlay
    ESPHome writes."""
    env_vars = environment_variables()
    # Windows matches variable names in any case
    if banned := sorted(name for name in env_vars if name.upper() in _REPLACING_VARS):
        raise cv.Invalid(
            f"esphome: environment_variables: must not set {', '.join(banned)}"
        )


def get_zephyr_tools_path() -> Path:
    # Machine-global (OS user cache dir) so all projects share one install;
    # see espidf.framework.get_idf_tools_path for the location rationale.
    return tools_cache_path(*ZEPHYR_TOOLS_CACHE)


def _get_python_env_path(framework_path: Path) -> Path:
    # One venv per workspace, so one workspace's pip install can't change another's
    return get_zephyr_tools_path() / "penvs" / framework_path.name


def _get_toolchain_path(sdk_version: str, toolchain: str) -> Path:
    return (
        get_zephyr_tools_path() / "toolchains" / f"zephyr-sdk-{sdk_version}-{toolchain}"
    )


def _sdk_source() -> ConfigType | None:
    """This build's `framework: source:`, None for the official one."""
    # deferred: zephyr's __init__ may import this module
    from . import zephyr_data

    return zephyr_data()["sdk_source"]


def _get_framework_path(manifest: "ZephyrManifest", version: str) -> Path:
    """The workspace's folder in the cache; a local checkout's keys its venv and lock."""
    return (
        get_zephyr_tools_path()
        / "frameworks"
        / _source_cache_key(manifest, version, _sdk_source())
    )


def build_workspace() -> "tuple[ZephyrManifest, str]":
    """This build's manifest and workspace version; EsphomeError without a variant."""
    # deferred: zephyr's __init__ may import this module
    from . import zephyr_manifest

    if (manifest := zephyr_manifest()) is None:
        raise EsphomeError("This build has no Zephyr variant, so no Zephyr workspace")
    return manifest, f"v{CORE.framework_version}"


def get_zephyr_base() -> Path:
    """This build's workspace's zephyr/ folder, Zephyr's ZEPHYR_BASE."""
    source = _sdk_source()
    if source is not None and source[CONF_TYPE] == TYPE_LOCAL:
        return source[CONF_PATH]
    return _get_framework_path(*build_workspace()) / "zephyr"


def get_build_paths(manifest: "ZephyrManifest", version: str) -> tuple[Path, Path]:
    """The venv's python and the workspace a build runs west in."""
    framework_path = _get_framework_path(manifest, version)
    python_executable = get_python_env_executable_path(
        _get_python_env_path(framework_path), "python"
    )
    source = _sdk_source()
    if source is not None and source[CONF_TYPE] == TYPE_LOCAL:
        # A local checkout's parent folder is its workspace (install_local_framework)
        return python_executable, Path(source[CONF_PATH]).parent
    return python_executable, framework_path


def get_build_env(
    python_executable: Path, framework_path: Path, sdk_path: Path, ccache: str | None
) -> dict[str, str]:
    """The environment west builds in: the home folder (on Windows also the system
    and temporary folders), esphome.environment_variables and ESPHome's own
    variables. Nothing else from the shell, so no shell variable changes the
    devicetree or the build without ESPHome seeing it. ZEPHYR_BASE is this build's
    zephyr/ folder, which a local checkout need not name zephyr."""
    env = {name: value for name in _SHELL_VARS if (value := os.environ.get(name))}
    env.update(CORE.config[CONF_ESPHOME][CONF_ENVIRONMENT_VARIABLES])
    env["PATH"] = os.pathsep.join(
        filter(None, (str(python_executable.parent), env.get("PATH")))
    )
    if build_workspace()[0].framework_type != "zephyr":
        # Their Zephyr's CMake ignores <PACKAGE>_ROOT, and west needs git to read their manifests
        env["PATH"] = os.pathsep.join(
            filter(None, (env["PATH"], os.environ.get("PATH")))
        )
    # Zephyr's find_package calls search <PACKAGE>_ROOT, which PATH no longer covers
    search_path = os.pathsep.join(filter(None, (env["PATH"], os.environ.get("PATH"))))
    for package, program in (("DTC", "dtc"), ("GIT", "git")):
        if (
            f"{package}_ROOT" not in env
            and (found := shutil.which(program, path=search_path)) is not None
        ):
            env[f"{package}_ROOT"] = str(Path(found).parent)
    if ccache is not None:
        env["CCACHE_ROOT"] = str(Path(ccache).parent)
    env["ZEPHYR_BASE"] = str(get_zephyr_base())
    # The SDK sits in the esphome cache, off CMake's search path
    env["ZEPHYR_SDK_INSTALL_DIR"] = str(sdk_path)
    env["ZEPHYR_TOOLCHAIN_VARIANT"] = "zephyr"
    # Files that don't exist: west reads only the workspace's own settings, so the
    # user's ~/.westconfig and the system's can't change the build unseen
    for scope in ("GLOBAL", "SYSTEM"):
        env[f"WEST_CONFIG_{scope}"] = str(
            framework_path / ".west" / f"no-{scope.lower()}-config"
        )
    add_ccache_env(env, ccache, ZEPHYR_TOOLS_CACHE)
    return env


def add_shell_env(env: dict[str, str]) -> dict[str, str]:
    """``env`` with the shell's variables behind it, for flashing and downloads: the flash
    tools are on the shell's PATH, and the network settings are its variables."""
    path = os.pathsep.join(filter(None, (env["PATH"], os.environ.get("PATH"))))
    return {**os.environ, **env, "PATH": path}


def _source_cache_key(
    manifest: "ZephyrManifest",
    ver_tag: str,
    source: ConfigType | None,
) -> str:
    """Distinguish a custom framework: source: from the official ver_tag-keyed cache dir,
    and from other framework: source: configs sharing the same version: value.

    manifest.workspace_prefix prefixes the key so ZEPHYR_MAINLINE/NCS/SILABS -- which now share one
    machine-global cache root -- can't collide on a matching version: string (e.g. NCS's
    bundled Zephyr fork tracks close to mainline's own numbering)."""
    if source is None:
        key = f"{manifest.workspace_prefix}-{ver_tag}"
    elif source[CONF_TYPE] == TYPE_LOCAL:
        path_hash = hashlib.sha1(str(source[CONF_PATH]).encode()).hexdigest()[:8]
        key = f"{manifest.workspace_prefix}-{ver_tag}-local-{path_hash}"
    else:
        # TYPE_GIT
        ref = source.get(CONF_REF) or "HEAD"
        safe_ref = re.sub(r"[^A-Za-z0-9_.-]", "_", ref)
        url_hash = hashlib.sha1(source[CONF_URL].encode()).hexdigest()[:8]
        key = f"{manifest.workspace_prefix}-{ver_tag}-{safe_ref}-{url_hash}"
    return key


def _effective_requirements(overrides: dict[str, str | None]) -> str:
    """Return zephyr/requirements.txt's content, substituting the version on any pinned
    `pkg==...` line whose package name has a non-None override (e.g. {"west": "1.4.0"},
    from CONF_WEST_VERSION/CONF_NINJA_VERSION)."""
    text = _REQUIREMENTS.read_text(encoding="utf-8")
    if not any(overrides.values()):
        return text
    lines = []
    for line in text.splitlines():
        pkg = line.split("==", 1)[0]
        override = overrides.get(pkg)
        lines.append(f"{pkg}=={override}" if override else line)
    return "\n".join(lines) + "\n"


def _is_commit_sha(rev: str | None) -> bool:
    return rev is not None and COMMIT_SHA_RE.fullmatch(rev) is not None


def _extra_projects(path: Path, sdk_url: str) -> list[str]:
    """The projects a module's own west.yml lists, other than the SDK itself."""
    west_yml = path / "west.yml"
    if not west_yml.is_file():
        return []
    loaded = yaml.safe_load(west_yml.read_text(encoding="utf-8")) or {}
    manifest = loaded.get("manifest") or {}
    url_bases = {r.get("name"): r.get("url-base") for r in manifest.get("remotes", [])}
    default_remote = (manifest.get("defaults") or {}).get("remote")

    def normalized(url: str) -> str:
        return url.rstrip("/").removesuffix(".git")

    extra = []
    for project in manifest.get("projects", []):
        name = project.get("name")
        url = project.get("url") or (
            f"{url_bases.get(project.get('remote', default_remote))}/"
            f"{project.get('repo-path', name)}"
        )
        if normalized(url) != normalized(sdk_url):
            extra.append(name)
    return extra


def _git_output(cmd: list[str], cwd: Path | None = None) -> str | None:
    result = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False)
    return result.stdout if result.returncode == 0 else None


def _remote_commit(url: str, rev: str) -> str | None:
    """The commit a branch or tag names on the remote; None for a commit SHA, or when
    the remote can't be reached."""
    if (out := _git_output(["git", "ls-remote", "--", url, rev])) is None:
        return None
    commits = dict(reversed(line.split("\t", 1)) for line in out.splitlines())
    # An annotated tag's commit is on its peeled ^{} line
    for ref in (f"refs/heads/{rev}", f"refs/tags/{rev}^{{}}", f"refs/tags/{rev}"):
        if ref in commits:
            return commits[ref]
    return None


def _module_is_current(sentinel: Path, refresh: float | None) -> bool:
    return sentinel.exists() and (
        refresh is None or time.time() - sentinel.stat().st_mtime < refresh
    )


def install_git_modules(modules: "list[ZephyrModule]", sdk_url: str) -> list[Path]:
    """Fetch each git module into its own folder and return the folders, for
    EXTRA_ZEPHYR_MODULES. A fetched module's revision is checked again once its
    refresh time has passed. sdk_url is the SDK the build uses, the one project a
    module's own west.yml may list."""
    paths = []
    for module in modules:
        if module.manifest_url is None:
            continue
        safe_rev = re.sub(r"[^A-Za-z0-9_.-]", "_", module.revision)
        url_hash = hashlib.sha1(module.manifest_url.encode()).hexdigest()[:8]
        key = f"{module.name}-{safe_rev}-{url_hash}"
        path = get_zephyr_tools_path() / "modules" / key
        paths.append(path)
        sentinel = path / ".git" / "esphome-ready"
        if _module_is_current(sentinel, module.refresh):
            continue
        with install_lock(get_zephyr_tools_path(), key):
            # another build fetched or checked it while this one waited
            if _module_is_current(sentinel, module.refresh):
                continue
            url, rev = str(module.manifest_url), str(module.revision)
            if sentinel.exists():
                commit = _remote_commit(url, rev)
                head = _git_output(["git", "rev-parse", "HEAD"], cwd=path)
                # Unchanged, a commit SHA, or offline: keep the folder until next time
                if commit is None or head is None or commit == head.strip():
                    sentinel.touch()
                    continue
                # In place, so a build using it at this moment can see files change,
                # as with board_source: (git.clone_or_update)
                _LOGGER.info("Updating Zephyr module %s %s ...", module.name, rev)
                cmds = []
            else:
                _LOGGER.info("Fetching Zephyr module %s %s ...", module.name, rev)
                rmdir(path, msg=f"Clean up Zephyr module {key}")
                path.mkdir(parents=True)
                cmds = [["git", "init", "-q"]]
            # fetch, not clone --branch: the revision can also be a commit SHA
            cmds += [
                ["git", "fetch", "--depth=1", "--", url, rev],
                ["git", "checkout", "-q", "FETCH_HEAD"],
            ]
            for cmd in cmds:
                if not run_command_ok(cmd, cwd=str(path)):
                    raise EsphomeError(f"Can't fetch Zephyr module {module.name} {rev}")
                if cmd[1] == "fetch":
                    # From here a failure leaves a checkout the checks below never saw
                    sentinel.unlink(missing_ok=True)
            # `west blobs fetch` only reaches modules inside the workspace
            for name in ("module.yml", "module.yaml"):
                module_yml = path / "zephyr" / name
                if module_yml.is_file() and (
                    yaml.safe_load(module_yml.read_text(encoding="utf-8")) or {}
                ).get("blobs"):
                    raise EsphomeError(
                        f"Zephyr module {module.name} needs binary blobs, which "
                        "add-on modules can't fetch yet"
                    )
            # The workspace is the SDK alone, so nothing else in west.yml is fetched
            if extra := _extra_projects(path, sdk_url):
                raise EsphomeError(
                    f"Zephyr module {module.name} needs other projects "
                    f"({', '.join(extra)}), which add-on modules can't fetch yet"
                )
            sentinel.touch()
    return paths


def install_workspace_and_toolchain() -> tuple[Path, Path, Path]:
    """Install the workspace, then the toolchain its ``zephyr/SDK_VERSION`` picks.
    Returns the venv's python, the workspace and the SDK."""
    # deferred: zephyr's __init__ may import this module
    from . import zephyr_additional_framework_projects, zephyr_variant

    manifest, version = build_workspace()
    check_and_install(manifest, version, zephyr_additional_framework_projects())
    python_executable, framework_path = get_build_paths(manifest, version)
    return (
        python_executable,
        framework_path,
        install_toolchain(framework_path, zephyr_variant().toolchain),
    )


def check_and_install(
    manifest: "ZephyrManifest", version: str, projects: frozenset[str]
) -> None:
    """Install the workspace with the ``projects`` the build needs beyond the
    manifest's required ones; a workspace only gains projects, since the builds of
    one version share it. Serialized against other builds installing the same
    workspace (see install_lock)."""
    # deferred: zephyr's __init__ may import this module
    from . import zephyr_data

    ver_tag = f"v{version}" if not version.startswith("v") else version
    # Named after the workspace folder, so other workspaces of this version don't wait
    with install_lock(
        get_zephyr_tools_path(), _get_framework_path(manifest, ver_tag).name
    ):
        _check_and_install(
            manifest,
            version,
            zephyr_data()["west_version"],
            zephyr_data()["ninja_version"],
            _sdk_source(),
            projects,
        )


def _check_and_install(
    manifest: "ZephyrManifest",
    version: str,
    west_version: str | None,
    ninja_version: str | None,
    source: ConfigType | None,
    projects: frozenset[str],
) -> None:
    """Install west and the Zephyr SDK.

    west_version/ninja_version override zephyr/requirements.txt's pinned versions
    (CONF_WEST_VERSION/CONF_NINJA_VERSION). source, if given (framework: source:),
    overrides which Zephyr gets fetched: a git fork/branch/ref, cloned into ESPHome's
    cache like the official source and pinned to the commit
    source_version.resolve_sdk_source_version() resolved (KEY_SDK_SOURCE_RESOLVED_REF), or a
    `local:` checkout used where it is (its parent folder becomes the workspace).

    projects: the projects this build needs beyond the SDK's required ones (a
    family's vendor HALs, the projects NCS components ask for). A workspace only
    gains projects, since the builds of one version share it.
    """
    ver_tag = f"v{version}" if not version.startswith("v") else version
    python_env = _get_python_env_path(_get_framework_path(manifest, ver_tag))
    python_bin = get_python_env_executable_path(python_env, "python")

    overrides = {"west": west_version, "ninja": ninja_version}
    # Beside the venv, not in it: a rebuild removes the venv folder
    requirements = python_env.with_name(f"{python_env.name}.requirements.txt")
    requirements.parent.mkdir(parents=True, exist_ok=True)
    requirements.write_text(_effective_requirements(overrides))
    install_venv = ensure_venv(python_env, requirements, ver_tag)

    if source is not None and source[CONF_TYPE] == TYPE_LOCAL:
        zephyr_dir = source[CONF_PATH]  # already a resolved Path
        if not (zephyr_dir / "west.yml").is_file():
            raise EsphomeError(
                f"'{zephyr_dir}' does not look like a Zephyr manifest repo (no west.yml) -- "
                "sdk_source: local: expects a path to a Zephyr checkout, e.g. a fork you're "
                "developing on."
            )
        framework = install_local_framework(
            python_bin, zephyr_dir, manifest.source.name
        )
    else:
        framework = _get_framework_path(manifest, ver_tag)
        zephyr_dir = framework / "zephyr"
        _install_workspace(python_bin, framework, manifest, ver_tag, source, projects)

    ensure_zephyr_requirements(
        python_env,
        framework,
        install_venv,
        ver_tag,
        zephyr_dir=zephyr_dir,
    )
    if "hal_espressif" in projects:
        ensure_espressif_requirements(python_env, framework, install_venv, ver_tag)


def _install_workspace(
    python_bin: Path,
    framework: Path,
    manifest: "ZephyrManifest",
    ver_tag: str,
    source: ConfigType | None,
    projects: frozenset[str],
) -> None:
    """The official source, or a git source pinned to its resolved commit."""
    framework_source = manifest.source
    label = ver_tag
    pin: str | None = None
    if source is not None:
        framework_source = replace(manifest.source, url=source[CONF_URL])
        rev = source.get(KEY_SDK_SOURCE_RESOLVED_REF, source.get(CONF_REF))
        label = source.get(CONF_REF) or "default branch"
        if _is_commit_sha(rev):
            pin = rev
        elif rev is not None:
            label = rev
    wanted = set(projects | framework_source.required)
    sentinel = framework / ".ready"
    resolved_marker = framework / ".resolved_ref"
    if not workspace_installed(framework):
        install_framework(
            python_bin, framework, framework_source, label, wanted, pin=pin
        )
    elif pin is not None and (
        not resolved_marker.is_file() or resolved_marker.read_text() != pin
    ):
        refresh_framework(python_bin, framework, framework_source, label, wanted, pin)
    else:
        fetch_missing_west_projects(
            python_bin, framework, framework_source, label, wanted
        )
    if not sentinel.exists():
        if pin is not None:
            resolved_marker.write_text(pin)
        sentinel.touch()
    # Every run: existing installs need these too, and they are no-ops once applied
    patch_gen_defines_dts_path(framework)
    patch_west_build_source_dir_relpath(framework)


def _read_sdk_version(framework_path: Path) -> str:
    sdk_version_file = framework_path / "zephyr" / "SDK_VERSION"
    try:
        sdk_version = sdk_version_file.read_text(encoding="utf-8").strip()
    except OSError as err:
        raise EsphomeError(
            f"Can't read the Zephyr SDK version from {sdk_version_file}: {err}"
        ) from err
    if not sdk_version:
        raise EsphomeError(f"{sdk_version_file} names no Zephyr SDK version")
    return sdk_version


def install_toolchain(framework_path: Path, toolchain: str) -> Path:
    """Install the SDK named by the workspace's ``zephyr/SDK_VERSION``; returns its folder."""
    sdk_version = _read_sdk_version(framework_path)
    sdk_path = _get_toolchain_path(sdk_version, toolchain)
    cutoff = time.time() - _STALE_DOWNLOAD_AGE

    def _keep_leftover(leftover: Path) -> bool:
        part = leftover.with_name(leftover.name.removesuffix(".meta"))
        for candidate in (part, part.with_name(f"{part.name}.meta")):
            try:
                if candidate.stat().st_mtime >= cutoff:
                    return True
            except FileNotFoundError:
                continue
        return False

    ensure_sdk(
        sdk_path,
        sdk_version,
        toolchain,
        keep_leftover=_keep_leftover,
        lock_root=get_zephyr_tools_path(),
    )
    return sdk_path
