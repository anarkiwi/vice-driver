"""C64 key matrix table — mirrors ``src/monitor/mon_keymatrix.c`` in
asid-vice.

Only contains the canonical name for each (row, col); aliases (LSHIFT for
SHIFT, BACKSPACE for DEL, etc.) are looked up case-insensitively.

:func:`text_to_chords` converts a printable ASCII string into a sequence
of chords (single tap or shift+key) so a harness can type text into a
C64 program's input fields by submitting matrix-key state directly via
asid-vice's keymatrix opcodes — without going through the KERNAL
keyboard buffer.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import NamedTuple

# Custom-key sentinels (RESTORE / CAPS / 4080) use negative row values.
# Included for completeness; not part of the standard 8x8 matrix.
ROW_RESTORE_1 = -3
ROW_CAPSLOCK = -4
ROW_4080COLUMN = -5


class MatrixKey(NamedTuple):
    """Canonical key name followed by aliases and the two KERNAL PETSCII codes."""

    names: str
    plain: int | None
    shifted: int | None


# Row-major order, PA line first and PB line second.
MATRIX = (
    MatrixKey("INSTDEL DEL INST BACKSPACE BS", 20, 148),
    MatrixKey("RETURN ENTER RTN", 13, 141),
    MatrixKey("CRSRLR CR RIGHT", 29, 157),
    MatrixKey("F7", 136, 140),
    MatrixKey("F1", 133, 137),
    MatrixKey("F3", 134, 138),
    MatrixKey("F5", 135, 139),
    MatrixKey("CRSRUD CD DOWN", 17, 145),
    MatrixKey("3", 51, 35),
    MatrixKey("W", 87, 215),
    MatrixKey("A", 65, 193),
    MatrixKey("4", 52, 36),
    MatrixKey("Z", 90, 218),
    MatrixKey("S", 83, 211),
    MatrixKey("E", 69, 197),
    MatrixKey("LSHIFT SHIFT LEFTSHIFT", None, None),
    MatrixKey("5", 53, 37),
    MatrixKey("R", 82, 210),
    MatrixKey("D", 68, 196),
    MatrixKey("6", 54, 38),
    MatrixKey("C", 67, 195),
    MatrixKey("F", 70, 198),
    MatrixKey("T", 84, 212),
    MatrixKey("X", 88, 216),
    MatrixKey("7", 55, 39),
    MatrixKey("Y", 89, 217),
    MatrixKey("G", 71, 199),
    MatrixKey("8", 56, 40),
    MatrixKey("B", 66, 194),
    MatrixKey("H", 72, 200),
    MatrixKey("U", 85, 213),
    MatrixKey("V", 86, 214),
    MatrixKey("9", 57, 41),
    MatrixKey("I", 73, 201),
    MatrixKey("J", 74, 202),
    MatrixKey("0", 48, 48),
    MatrixKey("M", 77, 205),
    MatrixKey("K", 75, 203),
    MatrixKey("O", 79, 207),
    MatrixKey("N", 78, 206),
    MatrixKey("PLUS", 43, 219),
    MatrixKey("P", 80, 208),
    MatrixKey("L", 76, 204),
    MatrixKey("MINUS", 45, 221),
    MatrixKey("PERIOD DOT", 46, 62),
    MatrixKey("COLON", 58, 91),
    MatrixKey("AT", 64, 186),
    MatrixKey("COMMA", 44, 60),
    MatrixKey("POUND STERLING", 92, 169),
    MatrixKey("STAR TIMES ASTERISK", 42, 192),
    MatrixKey("SEMICOLON SEMI", 59, 93),
    MatrixKey("CLRHOME CLR HOME", 19, 147),
    MatrixKey("RSHIFT RIGHTSHIFT", None, None),
    MatrixKey("EQUALS EQ", 61, 61),
    MatrixKey("UPARROW UP EXPONENT", 94, 222),
    MatrixKey("SLASH", 47, 63),
    MatrixKey("1", 49, 33),
    MatrixKey("LEFTARROW LEFT", 95, 95),
    MatrixKey("CTRL", None, None),
    MatrixKey("2", 50, 34),
    MatrixKey("SPACE SP", 32, 160),
    MatrixKey("CBM COMMODORE", None, None),
    MatrixKey("Q", 81, 209),
    MatrixKey("RUNSTOP STOP RUN", 3, 131),
)

_NAME_TO_RC: dict[str, tuple[int, int]] = {}
_ALIASES: dict[str, str] = {}
_TYPE_TABLE: dict[str, tuple[str, ...]] = {}
for _index, _key in enumerate(MATRIX):
    _name, *_aliases = _key.names.split()
    for _alias in (_name, *_aliases):
        _NAME_TO_RC[_alias] = divmod(_index, 8)
        _ALIASES[_alias] = _name
    for _code, _chord in ((_key.plain, (_name,)), (_key.shifted, ("LSHIFT", _name))):
        if _code is not None and (32 <= _code <= 91 or _code == 93):
            _TYPE_TABLE.setdefault(chr(_code), _chord)
KEY = SimpleNamespace(**_NAME_TO_RC)


def lookup(name: str) -> tuple[int, int]:
    """Resolve a symbolic key name (case-insensitive) to (row, col)."""
    rc = _NAME_TO_RC.get(name.upper())
    if rc is None:
        raise KeyError(f"unknown key name: {name!r}")
    return rc


def canonical_name(name: str) -> str:
    """Resolve a key name (case-insensitive, alias-aware) to its canonical
    form. Raises KeyError if unknown."""
    up = name.upper()
    up = _ALIASES.get(up, up)
    if up not in _NAME_TO_RC:
        raise KeyError(f"unknown key name: {name!r}")
    return up


def chord_to_keys(*names: str) -> list[tuple[int, int]]:
    """Convert symbolic key names to a list of (row, col) ready for keymatrix_tap."""
    return [lookup(n) for n in names]


def text_to_chords(text: str) -> list[tuple[str, ...]]:
    """Convert text to a sequence of key-name chords for sequential tapping.

    Lowercase letters are upper-cased: on the C64 upper/graphics
    charset (the default at boot), an unshifted letter key already
    produces an uppercase glyph. Raises KeyError on a character with
    no matrix path.
    """
    out: list[tuple[str, ...]] = []
    for ch in text.upper():
        chord = _TYPE_TABLE.get(ch)
        if chord is None:
            raise KeyError(f"no matrix mapping for character {ch!r}")
        out.append(chord)
    return out
