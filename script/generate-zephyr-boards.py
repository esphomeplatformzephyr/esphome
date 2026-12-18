#!/usr/bin/env python3
"""Generate <framework_type>_boards.py and <framework_type>_<version>_devicetree.zip in
esphome/components/<platform>/zephyr_variants/ for each platform with Zephyr variants
and each manifest they accept, from Zephyr's boards.

Installs each variant's Zephyr workspace and toolchain into the ESPHome tools cache,
as a build does, and reads every board's devicetree.
"""

import argparse
import importlib
import logging
from pathlib import Path
import sys
import tempfile

from esphome.components.zephyr.dts_lookup import devicetree_zip
from esphome.components.zephyr.generate_boards import (
    platform_boards,
    render_boards,
    render_zip,
    zip_up_to_date,
)
from esphome.helpers import write_file, write_file_if_changed

components = Path(__file__).parent.parent / "esphome" / "components"


def main(check: bool) -> None:
    outdated = []
    for package in sorted(components.glob("*/zephyr_variants/__init__.py")):
        platform = package.parent.parent.name
        variants = importlib.import_module(
            f"esphome.components.{platform}.zephyr_variants"
        )
        # The devicetree step's files; the workspace stays in the tools cache
        with tempfile.TemporaryDirectory() as build_dir:
            boards = platform_boards(
                platform, variants.VARIANT_MODULES, Path(build_dir)
            )
        for framework_type, files in sorted(boards.items()):
            content = render_boards(framework_type, files)
            boards_file = package.parent / f"{framework_type}_boards.py"
            if check:
                if (
                    not boards_file.is_file()
                    or boards_file.read_text(encoding="utf-8") != content
                ):
                    outdated.append(boards_file)
            elif write_file_if_changed(boards_file, content):
                print(f"{boards_file.name} of {platform} updated successfully.")
            path = devicetree_zip(platform, framework_type, files.version)
            if zip_up_to_date(path, files):
                continue
            if check:
                outdated.append(path)
            else:
                write_file(path, render_zip(files))
                print(f"{path.name} of {platform} updated successfully.")

    if outdated:
        for path in outdated:
            print(f"{path.relative_to(components.parent.parent)} is not up to date.")
        print("Please run `script/generate-zephyr-boards.py`")
        sys.exit(1)
    if check:
        print("The Zephyr board files are up to date")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--check",
        help="Check if the board files are up to date.",
        action="store_true",
    )
    main(parser.parse_args().check)
