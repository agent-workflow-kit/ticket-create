"""The append-only JSON-lines writer and the bounded reader behind audit.jsonl and log.jsonl."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import sys
import threading
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from tests.records_support import AUDIT_ENTRY, FIXED_NOW, fixed_clock
from ticket_create import audit, gateway, log, records
from ticket_create.records import RecordFile, RecordInvalid, RecordWriteError, read_records
from ticket_create.state import ensure_state_dir


@pytest.fixture
def state(tmp_path: Path) -> Path:
    return ensure_state_dir(
        {"HOME": str(tmp_path / "h"), "XDG_STATE_HOME": str(tmp_path / "s")}
    ).root


def seqs(path: Path) -> list[int]:
    return [json.loads(line)["seq"] for line in path.read_text().splitlines() if line]


def accept_all(record: Mapping[str, Any]) -> None:
    if not isinstance(record.get("n"), int):
        raise RecordInvalid("n")


def plain(path: Path, **kw: Any) -> RecordFile:
    return RecordFile(path, name=path.name, validate=accept_all, fsync=False, **kw)


# --- sequence numbers ---------------------------------------------------------------------------


def test_seq_starts_at_one_and_counts_up_across_writer_objects(state: Path) -> None:
    for _ in range(2):
        writer = audit.open_audit(state, clock=fixed_clock())
        writer.append(AUDIT_ENTRY)
        writer.append(AUDIT_ENTRY)
    assert seqs(state / "audit.jsonl") == [1, 2, 3, 4]


def test_ts_is_utc_with_microseconds_and_comes_first(state: Path) -> None:
    writer = audit.open_audit(state, clock=fixed_clock())
    record = writer.append(AUDIT_ENTRY)
    assert record["ts"] == "2026-01-02T03:04:05.123456Z"
    assert list(record)[:2] == ["ts", "seq"]


def test_a_clock_without_a_time_zone_is_refused(state: Path) -> None:
    writer = audit.open_audit(state, clock=lambda: datetime(2026, 1, 2, 3, 4, 5))  # noqa: DTZ001
    with pytest.raises(ValueError, match="time zone"):
        writer.append(AUDIT_ENTRY)
    assert not (state / "audit.jsonl").exists()


def test_the_next_seq_is_found_behind_a_long_run_of_garbage(state: Path) -> None:
    path = state / "audit.jsonl"
    writer = audit.open_audit(state, clock=fixed_clock())
    for _ in range(5):
        writer.append(AUDIT_ENTRY)
    with path.open("ab") as f:
        f.write(b"x" * 200_000 + b"\n")
        f.write(b"not json\n" * 20_000)
    assert writer.append(AUDIT_ENTRY)["seq"] == 6


def test_an_unterminated_last_line_is_left_alone_and_the_next_record_starts_a_new_line(
    state: Path,
) -> None:
    path = state / "audit.jsonl"
    writer = audit.open_audit(state, clock=fixed_clock())
    writer.append(AUDIT_ENTRY)
    with path.open("ab") as f:
        f.write(b'{"ts": "half')
    assert writer.append(AUDIT_ENTRY)["seq"] == 2
    lines = path.read_bytes().split(b"\n")
    assert lines[1] == b'{"ts": "half'
    assert json.loads(lines[2])["seq"] == 2
    assert lines[3] == b""


def test_a_file_of_only_garbage_starts_at_one(state: Path) -> None:
    (state / "audit.jsonl").write_bytes(b"garbage\n{}\n[1]\n")
    assert audit.open_audit(state, clock=fixed_clock()).append(AUDIT_ENTRY)["seq"] == 1


def test_a_huge_seq_in_a_foreign_line_is_not_trusted(state: Path) -> None:
    (state / "audit.jsonl").write_bytes(b'{"seq": 99999999999999999999999}\n{"seq": true}\n')
    assert audit.open_audit(state, clock=fixed_clock()).append(AUDIT_ENTRY)["seq"] == 1


def test_a_tail_that_cannot_be_scanned_is_a_write_error(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(records, "TAIL_LIMIT", 4096)
    (state / "audit.jsonl").write_bytes(b"x" * 10_000)
    with pytest.raises(audit.AuditWriteError):
        audit.open_audit(state, clock=fixed_clock()).append(AUDIT_ENTRY)
    assert (state / "audit.jsonl").read_bytes() == b"x" * 10_000


def test_a_foreign_last_line_with_a_huge_seq_does_not_block_appends(state: Path) -> None:
    (state / "audit.jsonl").write_bytes(b'{"seq":9007199254740992}\n')
    assert audit.open_audit(state, clock=fixed_clock()).append(AUDIT_ENTRY)["seq"] == 1


def test_a_foreign_line_at_the_largest_seq_does_not_produce_an_exhausted_sequence(
    state: Path,
) -> None:
    (state / "audit.jsonl").write_bytes(b'{"seq":9007199254740991}\n')
    assert audit.open_audit(state, clock=fixed_clock()).append(AUDIT_ENTRY)["seq"] == 1


def test_the_last_valid_record_wins_over_a_later_foreign_line(state: Path) -> None:
    w = audit.open_audit(state, clock=fixed_clock())
    w.append(AUDIT_ENTRY)
    w.append(AUDIT_ENTRY)
    with (state / "audit.jsonl").open("ab") as f:
        f.write(b'{"seq":500,"title":"foreign"}\n')
    assert w.append(AUDIT_ENTRY)["seq"] == 3


# --- the record size cap, exactly -----------------------------------------------------------------


def _padded(total: int) -> dict[str, Any]:
    """A plain record whose rendered line (newline included) is exactly ``total`` bytes."""
    base = {"ts": records.format_ts(FIXED_NOW), "seq": 1, "n": 1, "pad": ""}
    fill = total - len(records.render_line(base))
    return {"n": 1, "pad": "y" * fill}


def test_the_writer_accepts_a_line_of_exactly_the_cap_and_refuses_one_byte_more(
    tmp_path: Path,
) -> None:
    path = tmp_path / "x.jsonl"
    file = plain(path, clock=fixed_clock())
    file.append(_padded(records.MAX_RECORD_BYTES))
    assert len(path.read_bytes()) == records.MAX_RECORD_BYTES
    with pytest.raises(RecordInvalid, match="too large"):
        file.append(_padded(records.MAX_RECORD_BYTES + 1))
    assert len(path.read_bytes()) == records.MAX_RECORD_BYTES


# --- atomic appends -----------------------------------------------------------------------------


def test_every_record_is_one_write_call_ending_in_a_newline(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[bytes] = []
    real = os.write

    def spy(fd: int, data: Any) -> int:
        calls.append(bytes(data))
        return real(fd, data)

    monkeypatch.setattr(records.os, "write", spy)
    audit.open_audit(state, clock=fixed_clock()).append(AUDIT_ENTRY)
    assert len(calls) == 1 and calls[0].endswith(b"\n") and calls[0].count(b"\n") == 1


def test_a_short_write_is_rolled_back_and_reported(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = state / "audit.jsonl"
    writer = audit.open_audit(state, clock=fixed_clock())
    writer.append(AUDIT_ENTRY)
    before = path.read_bytes()
    real = os.write

    def half(fd: int, data: Any) -> int:
        return real(fd, bytes(data)[: len(data) // 2])

    monkeypatch.setattr(records.os, "write", half)
    with pytest.raises(audit.AuditWriteError):
        writer.append(AUDIT_ENTRY)
    monkeypatch.undo()
    assert path.read_bytes() == before
    assert writer.append(AUDIT_ENTRY)["seq"] == 2


def test_a_failing_write_names_the_leaf_file_and_no_path(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(fd: int, data: Any) -> int:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(records.os, "write", full)
    with pytest.raises(audit.AuditWriteError) as info:
        audit.open_audit(state, clock=fixed_clock()).append(AUDIT_ENTRY)
    assert "audit.jsonl" in str(info.value)
    assert str(state) not in str(info.value)


def test_audit_is_synced_to_disk_for_every_record_and_log_is_not(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced: list[int] = []
    real = os.fsync
    monkeypatch.setattr(records.os, "fsync", lambda fd: (synced.append(fd), real(fd))[1])
    audit.open_audit(state, clock=fixed_clock()).append(AUDIT_ENTRY)
    assert len(synced) == 1
    log.open_log(state, clock=fixed_clock()).append("warning", level="warn", code="x")
    assert len(synced) == 1


def test_a_failed_fsync_is_rolled_back_and_reported(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = state / "audit.jsonl"
    writer = audit.open_audit(state, clock=fixed_clock())
    writer.append(AUDIT_ENTRY)
    before = path.read_bytes()

    def fail(fd: int) -> None:
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(records.os, "fsync", fail)
    with pytest.raises(audit.AuditWriteError):
        writer.append(AUDIT_ENTRY)
    monkeypatch.undo()
    assert path.read_bytes() == before  # a record that is not durable is not left behind
    assert writer.append(AUDIT_ENTRY)["seq"] == 2


def test_a_record_over_the_size_cap_is_refused_before_anything_is_written(tmp_path: Path) -> None:
    path = tmp_path / "x.jsonl"
    file = plain(path)
    with pytest.raises(RecordInvalid, match="too large"):
        file.append({"n": 1, "pad": "y" * records.MAX_RECORD_BYTES})
    assert not path.exists()


def test_an_invalid_record_does_not_create_the_file(state: Path) -> None:
    with pytest.raises(RecordInvalid):
        plain(state / "x.jsonl").append({"n": "no"})
    assert not (state / "x.jsonl").exists()


def test_a_non_finite_number_is_refused(tmp_path: Path) -> None:
    with pytest.raises(RecordInvalid):
        plain(tmp_path / "x.jsonl").append({"n": 1, "f": float("nan")})


def test_the_lock_wait_is_bounded(state: Path) -> None:
    path = state / "x.jsonl"
    path.touch()
    holder = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX)
        with pytest.raises(RecordWriteError, match="busy"):
            plain(path, lock_wait=0.05).append({"n": 1})
    finally:
        os.close(holder)
    assert plain(path).append({"n": 1})["seq"] == 1


# --- the file itself ----------------------------------------------------------------------------


def test_the_file_is_created_private(state: Path) -> None:
    audit.open_audit(state, clock=fixed_clock()).append(AUDIT_ENTRY)
    assert (state / "audit.jsonl").stat().st_mode & 0o777 == 0o600


def test_a_loose_mode_is_repaired(state: Path) -> None:
    path = state / "log.jsonl"
    path.touch(mode=0o666)
    path.chmod(0o666)
    log.open_log(state, clock=fixed_clock()).append("warning", level="warn", code="x")
    assert path.stat().st_mode & 0o777 == 0o600


def test_a_symlinked_file_is_refused_and_its_target_untouched(state: Path, tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    target.write_text("keep")
    (state / "audit.jsonl").symlink_to(target)
    with pytest.raises(audit.AuditWriteError) as info:
        audit.open_audit(state, clock=fixed_clock()).append(AUDIT_ENTRY)
    assert target.read_text() == "keep"
    assert str(tmp_path) not in str(info.value)


def test_a_hard_linked_file_is_refused(state: Path, tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.write_text("keep")
    os.link(other, state / "audit.jsonl")
    with pytest.raises(audit.AuditWriteError):
        audit.open_audit(state, clock=fixed_clock()).append(AUDIT_ENTRY)
    assert other.read_text() == "keep"


def test_a_missing_state_directory_is_a_write_error(tmp_path: Path) -> None:
    with pytest.raises(audit.AuditWriteError):
        audit.open_audit(tmp_path / "none", clock=fixed_clock()).append(AUDIT_ENTRY)


def test_the_two_error_types_are_distinct_but_share_a_base() -> None:
    assert issubclass(audit.AuditWriteError, RecordWriteError)
    assert issubclass(log.LogWriteError, RecordWriteError)
    assert not issubclass(audit.AuditWriteError, log.LogWriteError)
    assert not issubclass(log.LogWriteError, audit.AuditWriteError)


# --- concurrency --------------------------------------------------------------------------------


def test_threads_with_their_own_descriptors_never_interleave_or_repeat_a_seq(state: Path) -> None:
    errors: list[BaseException] = []
    barrier = threading.Barrier(8)

    def work() -> None:
        try:
            writer = audit.open_audit(state)
            barrier.wait(timeout=30)
            for _ in range(25):
                writer.append(AUDIT_ENTRY)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert errors == []
    assert seqs(state / "audit.jsonl") == list(range(1, 201))


CHILD = """
import sys
from pathlib import Path
from ticket_create import audit

state, ready, go, count = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]
import time
writer = audit.open_audit(state)
ready.touch()
deadline = time.monotonic() + 60
while not go.exists() and time.monotonic() < deadline:
    time.sleep(0.005)
entry = audit.AuditEntry(
    phase="outcome", attempt_id=None, actor="human:tester", decision_ids=(),
    action="draft", target="0123456789abcdef0123456789abcdef", inputs={}, result=None,
)
for _ in range(int(count)):
    writer.append(entry)
"""


def test_two_real_processes_append_without_interleaving_or_a_repeated_seq(
    state: Path, tmp_path: Path
) -> None:
    src = str(Path(__file__).parent.parent / "src")
    sync = tmp_path / "sync"
    sync.mkdir()
    results: list[gateway.GatewayResult] = []

    def start(name: str) -> threading.Thread:
        argv = [
            sys.executable,
            "-c",
            CHILD,
            str(state),
            str(sync / f"ready-{name}"),
            str(sync / "go"),
            "60",
        ]
        t = threading.Thread(
            target=lambda: results.append(
                gateway.run(argv, env={"PATH": "", "PYTHONPATH": src}, timeout=120)
            )
        )
        t.start()
        return t

    threads = [start("a"), start("b")]
    try:
        import time

        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and not all((sync / f"ready-{n}").exists() for n in "ab"):
            time.sleep(0.01)
        (sync / "go").touch()
    finally:
        (sync / "go").touch()
        for t in threads:
            t.join(timeout=120)
    assert [r.returncode for r in results] == [0, 0], [r.stderr for r in results]
    assert seqs(state / "audit.jsonl") == list(range(1, 121))


# --- the bounded reader -------------------------------------------------------------------------


def write_lines(path: Path, *lines: bytes) -> None:
    path.write_bytes(b"".join(line + b"\n" for line in lines))


def good(seq: int) -> bytes:
    return json.dumps({"n": 1, "seq": seq}).encode()


def test_a_missing_file_reads_as_empty(tmp_path: Path) -> None:
    result = read_records(tmp_path / "none.jsonl", accept_all)
    assert (result.records, result.skipped, result.truncated) == ([], 0, False)


def test_after_seq_keeps_only_newer_records_in_file_order(tmp_path: Path) -> None:
    path = tmp_path / "x.jsonl"
    write_lines(path, *(good(i) for i in range(1, 6)))
    assert [r["seq"] for r in read_records(path, accept_all).records] == [1, 2, 3, 4, 5]
    assert [r["seq"] for r in read_records(path, accept_all, after_seq=3).records] == [4, 5]
    assert read_records(path, accept_all, after_seq=5).records == []
    assert read_records(path, accept_all, after_seq=10**18).records == []


@pytest.mark.parametrize(
    "bad",
    [
        b"not json",
        b"[1, 2]",
        b'"text"',
        b"null",
        b'{"n": 1}',  # no seq
        b'{"n": 1, "seq": "2"}',
        b'{"n": 1, "seq": true}',
        b'{"n": 1, "seq": 0}',
        b'{"n": "x", "seq": 2}',  # fails the validator
        b'{"n": 1, "seq": 2, "seq": 3}',  # duplicate key
        b'{"n": NaN, "seq": 2}',
        b'{"n": 1, "seq": 2}\xff',
        b"[" * 5000,
    ],
)
def test_a_corrupt_line_is_skipped_and_counted(tmp_path: Path, bad: bytes) -> None:
    path = tmp_path / "x.jsonl"
    write_lines(path, good(1), bad, good(2))
    result = read_records(path, accept_all)
    assert [r["seq"] for r in result.records] == [1, 2]
    assert result.skipped == 1


def test_an_overlong_line_is_skipped_without_reading_it_whole(tmp_path: Path) -> None:
    path = tmp_path / "x.jsonl"
    write_lines(path, good(1), b'{"n": 1, "seq": 2, "pad": "' + b"a" * 300_000 + b'"}', good(3))
    result = read_records(path, accept_all)
    assert [r["seq"] for r in result.records] == [1, 3]
    assert result.skipped == 1


def test_blank_lines_and_an_unterminated_last_line_are_not_corrupt(tmp_path: Path) -> None:
    path = tmp_path / "x.jsonl"
    path.write_bytes(good(1) + b"\n\n" + good(2) + b"\n" + b'{"n": 1, "se')
    result = read_records(path, accept_all)
    assert [r["seq"] for r in result.records] == [1, 2]
    assert result.skipped == 0


def test_the_record_limit_truncates_and_says_so(tmp_path: Path) -> None:
    path = tmp_path / "x.jsonl"
    write_lines(path, *(good(i) for i in range(1, 8)))
    result = read_records(path, accept_all, limit=3)
    assert [r["seq"] for r in result.records] == [1, 2, 3]
    assert result.truncated is True
    exact = read_records(path, accept_all, limit=7)
    assert len(exact.records) == 7 and exact.truncated is False


def test_the_reader_refuses_a_symlink(tmp_path: Path) -> None:
    real = tmp_path / "real"
    write_lines(real, good(1))
    link = tmp_path / "x.jsonl"
    link.symlink_to(real)
    with pytest.raises(RecordWriteError):
        read_records(link, accept_all)


def test_a_file_the_reader_reads_is_not_created_or_changed(tmp_path: Path) -> None:
    assert read_records(tmp_path / "none.jsonl", accept_all).records == []
    assert not (tmp_path / "none.jsonl").exists()


def _line_of(length: int, seq: int) -> bytes:
    """A valid record line of exactly ``length`` bytes (newline not counted)."""
    base = json.dumps({"n": 1, "seq": seq, "pad": ""}, separators=(",", ":")).encode()
    return json.dumps(
        {"n": 1, "seq": seq, "pad": "y" * (length - len(base))}, separators=(",", ":")
    ).encode()


def test_the_reader_accepts_a_line_of_exactly_the_cap_and_skips_one_byte_more(
    tmp_path: Path,
) -> None:
    path = tmp_path / "x.jsonl"
    cap = records.MAX_RECORD_BYTES
    write_lines(path, _line_of(cap, 1), _line_of(cap + 1, 2), good(3))
    result = read_records(path, accept_all)
    assert [r["seq"] for r in result.records] == [1, 3]
    assert result.skipped == 1


def test_the_reader_leaves_a_loose_mode_alone(tmp_path: Path) -> None:
    path = tmp_path / "x.jsonl"
    write_lines(path, good(1))
    path.chmod(0o644)
    assert len(read_records(path, accept_all).records) == 1
    assert path.stat().st_mode & 0o777 == 0o644


def test_the_reader_refuses_a_fifo_a_directory_and_a_hard_link(tmp_path: Path) -> None:
    fifo = tmp_path / "fifo.jsonl"
    os.mkfifo(fifo)
    directory = tmp_path / "dir.jsonl"
    directory.mkdir()
    real = tmp_path / "real"
    write_lines(real, good(1))
    linked = tmp_path / "linked.jsonl"
    os.link(real, linked)
    for path in (fifo, directory, linked):
        with pytest.raises(RecordWriteError):
            read_records(path, accept_all)


def test_a_reader_does_not_block_a_writer(state: Path) -> None:
    writer = audit.open_audit(state, clock=fixed_clock())
    writer.append(AUDIT_ENTRY)
    assert len(audit.read(state).records) == 1
    assert writer.append(AUDIT_ENTRY)["seq"] == 2


# --- bounded last-seq scan and failed rollback --------------------------------------------------


def test_a_foreign_tail_longer_than_the_byte_limit_fails_closed_and_leaves_the_file(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = state / "audit.jsonl"
    writer = audit.open_audit(state, clock=fixed_clock())
    writer.append(AUDIT_ENTRY)
    with path.open("ab") as f:
        f.write(b"x" * 10_000 + b"\n")
    before = path.read_bytes()
    monkeypatch.setattr(records, "TAIL_LIMIT", 4096)
    with pytest.raises(audit.AuditWriteError, match="last sequence number"):
        writer.append(AUDIT_ENTRY)
    assert path.read_bytes() == before


def test_the_scan_stops_at_the_line_cap(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = state / "audit.jsonl"
    writer = audit.open_audit(state, clock=fixed_clock())
    writer.append(AUDIT_ENTRY)
    with path.open("ab") as f:
        f.write(b'{"seq":1,"x":1}\n' * 50)
    before = path.read_bytes()
    monkeypatch.setattr(records, "MAX_TAIL_LINES", 10)
    with pytest.raises(audit.AuditWriteError, match="last sequence number"):
        writer.append(AUDIT_ENTRY)
    assert path.read_bytes() == before


def test_a_valid_record_within_the_line_cap_is_found(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = state / "audit.jsonl"
    writer = audit.open_audit(state, clock=fixed_clock())
    writer.append(AUDIT_ENTRY)
    with path.open("ab") as f:
        f.write(b'{"seq":7,"x":1}\n' * 5)
    monkeypatch.setattr(records, "MAX_TAIL_LINES", 10)
    assert writer.append(AUDIT_ENTRY)["seq"] == 2


def test_a_failed_rollback_says_the_record_may_remain(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = audit.open_audit(state, clock=fixed_clock())

    def io_error(*_a: Any) -> None:
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(records.os, "fsync", io_error)
    monkeypatch.setattr(records.os, "ftruncate", io_error)
    with pytest.raises(audit.AuditWriteError, match="may remain"):
        writer.append(AUDIT_ENTRY)
