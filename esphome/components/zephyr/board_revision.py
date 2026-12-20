"""The name in a Zephyr `board@revision/qualifiers` string."""

import re


def board_name(board: str) -> str:
    """`board` without its @revision and /qualifiers."""
    return re.split("[@/]", board, maxsplit=1)[0]
