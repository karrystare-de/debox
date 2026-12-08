from __future__ import annotations

import os
import threading
import time

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_lock = threading.Lock()
_last = 0  # last 128-bit value issued


def new_id() -> str:
    """26-char Crockford ULID: 48-bit ms time + 80 random bits, monotonic within a ms."""
    global _last
    with _lock:
        ms = time.time_ns() // 1_000_000
        if ms <= _last >> 80:  # same ms (or clock stepped back): stay monotonic
            _last += 1
        else:
            _last = (ms << 80) | int.from_bytes(os.urandom(10), "big")
        value = _last
    return "".join(_ALPHABET[(value >> s) & 31] for s in range(125, -1, -5))


def is_id(text: str) -> bool:
    """Whether `text` has the shape of an id `new_id` makes: 26 characters of its alphabet,
    upper case. A tag such as `trash-<id>` is debox's only when this holds after the dash."""
    return len(text) == 26 and all(c in _ALPHABET for c in text)
