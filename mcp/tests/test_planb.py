"""Plan B's switches (RT-6.39 step 5): every piece is on in every channel (ADR-032 point 1)."""

import pytest

from choirbus import planb


@pytest.mark.parametrize("piece", [p for p in range(1, 16) if p != 14])
def test_every_piece_is_on_in_every_channel(piece: int) -> None:
    """RT-6.39 step 5: plan B is the only plan, every piece is on in every named channel."""
    assert planb.on(piece, "home") and planb.on(piece, "other")


@pytest.mark.parametrize("piece", [0, 14, 16, -1, True, "1"])
def test_a_bad_piece_is_off(piece: object) -> None:
    """RT-6.39 step 5: only integers 1 to 15 are switches (14 has none, 15 the file list)."""
    assert not planb.on(piece, "home")  # type: ignore[arg-type]
