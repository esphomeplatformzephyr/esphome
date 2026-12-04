"""Split `board@revision/qualifiers` strings the way Zephyr's
`parse_board_components()` does."""

from dataclasses import dataclass
import re

_BOARD_RE = re.compile(r"^(?P<name>[^@/]+)(@(?P<revision>[^/]+))?(?P<qualifiers>/.*)?$")


@dataclass(frozen=True)
class BoardParts:
    name: str
    revision: str | None
    qualifiers: str | None  # Includes the leading "/", or None.


def parse_board_string(board: str) -> BoardParts:
    """Split a `<board>[@<revision>][/<qualifiers>]` string into its parts."""
    m = _BOARD_RE.match(board)
    if m is None:
        # Empty, or starting with "@" or "/"
        return BoardParts(board, None, None)
    return BoardParts(m.group("name"), m.group("revision"), m.group("qualifiers"))
