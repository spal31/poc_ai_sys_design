"""UUIDv7 (RFC 9562) in pure Python, returning stdlib `uuid.UUID`, monotonic within a process."""

import secrets
import threading
import time
import uuid

_lock = threading.Lock()
_last_ms = -1
_last_rand = 0
_RAND_BITS = 74  # rand_a (12) + rand_b (62)


def uuid7(timestamp: int | None = None, nanos: int | None = None) -> uuid.UUID:
    """`timestamp` is Unix seconds and `nanos` the sub-second part; both default to the current time."""
    global _last_ms, _last_rand
    if timestamp is None:
        ms = time.time_ns() // 1_000_000
    else:
        ms = timestamp * 1000 + (nanos or 0) // 1_000_000
    with _lock:
        if ms > _last_ms:
            # Top bit cleared so the counter has room to increment within a millisecond.
            _last_ms, _last_rand = ms, secrets.randbits(_RAND_BITS - 1)
        else:
            ms = _last_ms
            _last_rand += 1
            if _last_rand >> (_RAND_BITS - 1):  # counter overflow: advance the timestamp
                _last_ms = ms = ms + 1
                _last_rand = secrets.randbits(_RAND_BITS - 1)
        rand = _last_rand
    rand_a = rand >> 62
    rand_b = rand & ((1 << 62) - 1)
    value = (ms & 0xFFFFFFFFFFFF) << 80 | 0x7 << 76 | rand_a << 64 | 0b10 << 62 | rand_b
    return uuid.UUID(int=value)
