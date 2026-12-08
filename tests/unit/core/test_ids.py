"""debox.core.ids: the ids debox makes, and telling one from other text."""

from __future__ import annotations

from debox.core.ids import is_id, new_id


def test_is_id_knows_the_ids_debox_makes():
    assert all(is_id(new_id()) for _ in range(100))
    assert is_id("01ARZ3NDEKTSV4RRFFQ69G5FAV")
    for other in ("", "later", "x", "01ARZ3NDEKTSV4RRFFQ69G5FA", "01ARZ3NDEKTSV4RRFFQ69G5FAVX"):
        assert not is_id(other)  # too short or too long
    assert not is_id("01arz3ndektsv4rrffq69g5fav")  # debox writes them upper case
    assert not is_id("01ARZ3NDEKTSV4RRFFQ69G5FAU")  # U is not in the alphabet
    assert not is_id("01ARZ3NDEKTSV4RRFFQ69G5FA\n")
