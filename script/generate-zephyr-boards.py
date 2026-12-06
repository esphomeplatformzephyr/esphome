#!/usr/bin/env python3
"""Generate esphome/components/<platform>/<framework_type>_boards.py for each
platform with Zephyr variants and each manifest they accept, from Zephyr's boards.

Installs each variant's Zephyr workspace and toolchain into the ESPHome tools cache,
as a build does, and reads every board's devicetree.
"""

import argparse
import importlib
import logging
from pathlib import Path
import sys
import tempfile

from esphome.components.zephyr.generate_boards import board_tables, render
from esphome.helpers import write_file_if_changed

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
            tables = board_tables(platform, variants.VARIANT_MODULES, Path(build_dir))
        for framework_type, table in sorted(tables.items()):
            content = render(framework_type, table)
            boards_file = components / platform / f"{framework_type}_boards.py"
            if check:
                if (
                    not boards_file.is_file()
                    or boards_file.read_text(encoding="utf-8") != content
                ):
                    outdated.append(boards_file)
            elif write_file_if_changed(boards_file, content):
                print(f"{boards_file.name} of {platform} updated successfully.")

    if outdated:
        for boards_file in outdated:
            print(
                f"{boards_file.relative_to(components.parent.parent)} is not up to date."
            )
        print("Please run `script/generate-zephyr-boards.py`")
        sys.exit(1)
    if check:
        print("The Zephyr board tables are up to date")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--check",
        help="Check if the board tables are up to date.",
        action="store_true",
    )
    main(parser.parse_args().check)
