"""Data classification in core: the levels, the strictest of several, and the write check that
storage, the vault and dataset share."""

from __future__ import annotations

from typing import get_args

import pytest

from debox.core.classification import LEVELS, check_classification, strictest
from debox.core.config import Classification
from debox.core.errors import DeboxError, ErrorCategory


def test_levels_are_the_classification_literal_laxest_first():
    assert get_args(Classification) == LEVELS
    assert LEVELS[0] == "public" and LEVELS[-1] == "restricted"


def test_strictest_skips_none_and_defaults_to_internal():
    assert strictest("public", "confidential", "internal") == "confidential"
    assert strictest("restricted", None) == "restricted"
    assert strictest("public") == "public"
    assert strictest() == "internal" and strictest(None, None) == "internal"


def test_data_at_or_below_the_target_level_passes():
    assert check_classification("internal", "internal", None, scope="work") is None
    assert check_classification("public", "confidential", None, scope="work") is None


def test_stricter_data_is_blocked_with_a_hint_for_both_ways_out():
    with pytest.raises(DeboxError) as e:
        check_classification("confidential", "internal", None, scope="work/sales")
    err = e.value
    assert err.code == "CLASSIFICATION_BLOCKED" and err.category is ErrorCategory.PERMISSION
    assert err.message == "the data is confidential; work/sales holds data up to internal"
    assert "--allow-classification confidential" in err.hint
    assert "debox storage mark work/sales --classification confidential" in err.hint


def test_an_override_that_covers_the_data_is_recorded():
    got = check_classification("confidential", "internal", "restricted", scope="work")
    assert got == {"value": "confidential", "scope": "internal", "allowed": "restricted"}
    with pytest.raises(DeboxError) as e:  # an override below the data's level covers nothing
        check_classification("restricted", "internal", "confidential", scope="work")
    assert e.value.code == "CLASSIFICATION_BLOCKED"
