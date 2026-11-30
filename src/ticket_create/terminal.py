"""Whether a human is present (interface: Prompt and terminal rules, Presence)."""

from __future__ import annotations

import os


def human_present() -> bool:
    """True exactly when ``/dev/tty`` opens for reading and writing.

    The state of stdin, stdout and stderr is never tested for this (interface: Presence).
    """
    try:
        fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    except OSError:
        return False
    os.close(fd)
    return True
