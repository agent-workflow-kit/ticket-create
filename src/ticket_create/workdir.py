"""The work directory of ``create`` (interface: Create order, step 3).

``Workdir.create`` makes a directory under the state directory's ``tmp/`` (mode 0700, random
name) and writes the title, the body and every field value into it, one file each, mode 0600,
created ``O_EXCL`` and never through a link; the sha256 of each file is remembered. The file
names are fixed words and an index (never text from the draft). ``ticketctl`` reads these files
by path, so ``verify`` (the write calls it right before ``create --yes``, issue #37) checks that
the directory and every file are still what was written.

The directory holds the title and body in clear: ``delete`` is called on every exit (the previous
directory is deleted when a new round builds another).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import tempfile
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from . import slot
from .drafts import Draft
from .errors import CliError

DIR_MODE = 0o700
FILE_MODE = 0o600
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NOCTTY | os.O_NONBLOCK


def field_text(value: Any) -> str:
    """A field value as its file holds it: text verbatim, a number as its canonical decimal,
    an array as a JSON array of strings."""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        raise CliError("internal", "a stored field value is not valid")
    if isinstance(value, int):
        return slot.canonical_number(value)
    if isinstance(value, float):
        return slot.canonical_number(Decimal(repr(value)))
    if isinstance(value, Decimal):
        return slot.canonical_number(value)
    if isinstance(value, (list, tuple)):
        return json.dumps(list(value), ensure_ascii=False)  # pyright: ignore[reportUnknownArgumentType]
    raise CliError("internal", "a stored field value is not valid")


def _input_changed() -> CliError:
    return CliError(
        "internal", "an input file changed after the plan was made", reason="input_changed"
    )


def _write(path: Path, text: str) -> str:
    """Create ``path`` (``O_EXCL``, no links, mode 0600) and return the sha256 of what it holds."""
    data = text.encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, FILE_MODE)
    try:
        os.fchmod(fd, FILE_MODE)  # the umask only ever removes bits: a strict one must not
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
    finally:
        os.close(fd)
    return hashlib.sha256(data).hexdigest()


def _digest(path: Path) -> str:
    """The sha256 of a regular file read without following a link; ``input_changed`` otherwise."""
    try:
        fd = os.open(path, _READ_FLAGS)
    except OSError:
        raise _input_changed() from None
    try:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_nlink != 1
            or stat.S_IMODE(st.st_mode) != FILE_MODE
        ):
            raise _input_changed()
        if st.st_uid != os.geteuid():
            raise _input_changed()
        sha = hashlib.sha256()
        while chunk := os.read(fd, 65536):
            sha.update(chunk)
    except OSError:
        raise _input_changed() from None
    finally:
        os.close(fd)
    return sha.hexdigest()


@dataclass(frozen=True)
class Workdir:
    path: Path
    title_file: Path
    body_file: Path
    field_files: tuple[tuple[str, Path], ...]
    digests: tuple[tuple[Path, str], ...]

    @classmethod
    def create(cls, root: Path, draft: Draft) -> Workdir:
        """The files of ``draft`` in a new private directory under ``root``."""
        if draft.title is None or draft.body_md is None:
            raise CliError("internal", "the draft has no title or body to send")
        texts = [field_text(v) for v in draft.fields.values()]  # before anything is made
        path = Path(tempfile.mkdtemp(prefix="create-", dir=root))  # mode 0700, random name
        try:
            os.chmod(path, DIR_MODE)
            title, body = path / "title.txt", path / "body.md"
            digests = [(title, _write(title, draft.title)), (body, _write(body, draft.body_md))]
            fields: list[tuple[str, Path]] = []
            for index, (name, text) in enumerate(zip(draft.fields, texts, strict=True), 1):
                file = path / f"field-{index:02d}"
                digests.append((file, _write(file, text)))
                fields.append((name, file))
        except BaseException:
            shutil.rmtree(path, ignore_errors=True)
            raise
        return cls(path, title, body, tuple(fields), tuple(digests))

    def verify(self) -> None:
        """Every file and the directory are still what was written, else ``input_changed``."""
        try:
            st = os.lstat(self.path)
            names = sorted(os.listdir(self.path))
        except OSError:
            raise _input_changed() from None
        if not stat.S_ISDIR(st.st_mode) or stat.S_IMODE(st.st_mode) != DIR_MODE:
            raise _input_changed()
        if st.st_uid != os.geteuid() or names != sorted(p.name for p, _ in self.digests):
            raise _input_changed()
        for path, want in self.digests:
            if _digest(path) != want:
                raise _input_changed()

    def delete(self) -> None:
        """Remove the directory and its files; never follows a link; safe to call twice."""
        shutil.rmtree(self.path, ignore_errors=True)
