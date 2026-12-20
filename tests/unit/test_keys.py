"""Unit tests for vice_driver.keys — name → (row, col) resolution and
text → chord conversion. No emulator required."""

from __future__ import annotations

import pytest

from vice_driver import keys
from vice_driver.keys import (
    canonical_name,
    chord_to_keys,
    lookup,
    text_to_chords,
)


def test_lookup_canonical_keys() -> None:
    """RETURN and SPACE occupy the documented positions."""
    # Row 0 col 1 is RETURN on every C64 keymap reference.
    assert lookup("RETURN") == (0, 1)
    # SPACE is row 7 col 4.
    assert lookup("SPACE") == (7, 4)


def test_lookup_is_case_insensitive() -> None:
    """Names ignore case."""
    assert lookup("return") == lookup("RETURN")
    assert lookup("Space") == (7, 4)


def test_lookup_aliases() -> None:
    """Aliases land on their physical keys."""
    # Aliases must resolve to the same (row, col) as their canonical name.
    assert lookup("LSHIFT") == lookup("SHIFT")
    assert lookup("BACKSPACE") == lookup("DEL")
    assert lookup("DEL") == lookup("INSTDEL")


def test_lookup_unknown_raises() -> None:
    """Unknown names raise KeyError."""
    with pytest.raises(KeyError):
        lookup("DEFINITELY_NOT_A_KEY")


def test_canonical_name_returns_canonical_for_aliases() -> None:
    """Aliases round-trip through canonical names."""
    # Aliases collapse to the canonical name.
    assert canonical_name("SHIFT") == "LSHIFT"
    assert canonical_name("BACKSPACE") == "INSTDEL"
    assert canonical_name("home") == "CLRHOME"
    # Canonical names round-trip.
    assert canonical_name("RETURN") == "RETURN"


def test_canonical_name_unknown_raises() -> None:
    """Unknown aliases raise KeyError."""
    with pytest.raises(KeyError):
        canonical_name("NOT_A_REAL_KEY")


def test_chord_to_keys_round_trips() -> None:
    """A chord preserves the requested order."""
    chord = chord_to_keys("LSHIFT", "X")
    assert chord == [lookup("LSHIFT"), lookup("X")]
    assert len(chord) == 2


def test_text_to_chords_letters_and_digits() -> None:
    """Alphanumeric text types without SHIFT."""
    chords = text_to_chords("ABC123")
    assert chords == [("A",), ("B",), ("C",), ("1",), ("2",), ("3",)]


def test_text_to_chords_lowercase_folded_to_upper() -> None:
    """Lowercase text uses the same keys."""
    # Lowercase typing is folded so the C64 upper/graphics charset
    # renders glyphs correctly.
    assert text_to_chords("hi") == text_to_chords("HI")


def test_text_to_chords_shifted_punctuation() -> None:
    """Punctuation can require SHIFT."""
    # '!' is SHIFT+1, '?' is SHIFT+SLASH.
    assert text_to_chords("!?") == [("LSHIFT", "1"), ("LSHIFT", "SLASH")]


def test_text_to_chords_unmappable_raises() -> None:
    """Unsupported characters raise KeyError."""
    with pytest.raises(KeyError):
        # Backtick has no matrix path on the C64 layout.
        text_to_chords("`")


def test_key_class_has_attributes() -> None:
    """The public namespace exposes named keys."""
    # KEY.X and KEY.LSHIFT should be set as attributes by package import.
    assert hasattr(keys.KEY, "X")
    assert hasattr(keys.KEY, "LSHIFT")
    assert hasattr(keys.KEY, "RETURN")
    # Each attribute is a (row, col) tuple.
    assert keys.KEY.RETURN == (0, 1)


def test_petscii_and_matrix():
    """Check control codes and unshifted preference."""
    assert len(keys.MATRIX) == 64
    assert keys.MATRIX[0].plain == 0x14
    assert keys.MATRIX[7].shifted == 0x91
    assert keys.MATRIX[15].plain is None
    assert text_to_chords("0=[]") == [
        ("0",),
        ("EQUALS",),
        ("LSHIFT", "COLON"),
        ("LSHIFT", "SEMICOLON"),
    ]
    for name in vars(keys.KEY):
        assert lookup(name) == lookup(canonical_name(name))
