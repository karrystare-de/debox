from __future__ import annotations

from datetime import timedelta

import pytest

from debox.core.ages import parse_age
from debox.core.errors import DeboxError


@pytest.mark.parametrize(
    ("text", "age"),
    [
        ("7d", timedelta(days=7)),
        ("12h", timedelta(hours=12)),
        ("30m", timedelta(minutes=30)),
        ("90s", timedelta(seconds=90)),
    ],
)
def test_ages(text, age):
    assert parse_age(text, "since") == age


@pytest.mark.parametrize("text", ["", "7", "d", "7w", "-1d", "123456s", "1.5h", "1 d"])
def test_bad_age_is_refused_with_a_hint_that_lists_the_units(text):
    with pytest.raises(DeboxError) as exc:
        parse_age(text, "since")
    assert exc.value.code == "INVALID_PARAMS"
    assert "90s" in exc.value.hint and "since" in exc.value.message
