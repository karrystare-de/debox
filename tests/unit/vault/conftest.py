from __future__ import annotations

import pytest

from debox.vault import portable


@pytest.fixture
def fast_kdf(monkeypatch):
    """Exports made with scrypt's smallest accepted cost (log2 N 14, about 0.2 s), not the
    default 17 (over a second on a slow machine): the format is the same, and
    `test_portable.py` checks the default once."""
    monkeypatch.setattr(portable, "LOG2_N", min(portable.LOG2_N_ACCEPTED))
