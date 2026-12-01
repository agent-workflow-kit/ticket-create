"""The ``--result-file`` writer (interface: Global flags).

The file holds the same document ``--json`` prints, written atomically with mode 0600
and replacing an existing file. The caller writes it for every exit except a signal exit
(129, 130, 143), which writes nothing. A failure is a warning on
stderr and never changes the exit code, so ``write_result_file`` never raises.
"""

from __future__ import annotations

import json
import os
import secrets
import sys
from collections.abc import Mapping
from typing import Any

from .sanitize import sanitize


def render(document: Mapping[str, Any]) -> str:
    """One JSON document and a newline (the text ``--json`` prints and the file holds).

    ASCII only and no NaN or infinity; a document that cannot be rendered raises ``ValueError``
    (or ``TypeError``), which the caller reports as ``internal``.
    """
    return json.dumps(document, ensure_ascii=True, allow_nan=False, sort_keys=False) + "\n"


def write_result_file(path: str, document: Mapping[str, Any]) -> bool:
    """Write ``document`` to ``path`` atomically (temp file in the same directory, then rename).

    Returns True on success. On any failure prints one warning that names the error
    class, never the path's contents, and returns False.
    """
    directory = os.path.dirname(path) or "."
    temp = os.path.join(directory, f".tc-{secrets.token_hex(8)}.tmp")  # short: no ENAMETOOLONG
    created = False
    try:
        data = render(document).encode("utf-8")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        created = True
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        return True
    except (OSError, ValueError, TypeError, UnicodeError) as exc:
        reason = exc.strerror if isinstance(exc, OSError) and exc.strerror else type(exc).__name__
        print(
            f"ticket-create: warning: cannot write the result file: {sanitize(reason)}",
            file=sys.stderr,
        )
        if created:
            _remove_quietly(temp)
        return False


def _remove_quietly(temp: str) -> None:
    try:
        os.unlink(temp)
    except OSError:
        pass
