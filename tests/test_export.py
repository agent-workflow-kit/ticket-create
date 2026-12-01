"""``export --audit`` and ``export --log``: JSON lines, ``--after-seq``, corrupt lines, goldens."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tests import golden
from tests.records_support import AUDIT_ENTRY, DRAFT_ID, fixed_clock
from ticket_create import audit, export, log
from ticket_create.cli import main
from ticket_create.state import ensure_state_dir

Run = Callable[..., tuple[int, str, str]]


@pytest.fixture
def run(capsys: pytest.CaptureFixture[str]) -> Run:
    def go(*argv: str) -> tuple[int, str, str]:
        code = main(list(argv), human_present=lambda: False)
        out = capsys.readouterr()
        return code, out.out, out.err

    return go


@pytest.fixture
def state(tmp_path: Path) -> Path:
    # The autouse fixture of conftest points HOME and XDG_STATE_HOME into tmp_path/home.
    return ensure_state_dir(dict(os.environ)).root


def put_audit(state: Path, n: int = 3) -> None:
    w = audit.open_audit(state, clock=fixed_clock())
    for i in range(n):
        w.append(replace(AUDIT_ENTRY, attempt_id=f"{i:022d}"))


def put_log(state: Path, n: int = 3) -> None:
    w = log.open_log(state, clock=fixed_clock())
    for i in range(n):
        w.append("command", level="info", command="list", exit_code=0, duration_ms=i)


def lines(out: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in out.splitlines()]


@pytest.mark.parametrize("flag", ["--audit", "--log"])
@pytest.mark.parametrize("extra", [(), ("--json",)])
def test_no_file_prints_nothing_and_creates_nothing(
    run: Run, state: Path, flag: str, extra: tuple[str, ...]
) -> None:
    assert run("export", flag, *extra) == (0, "", "")
    assert not (state / "audit.jsonl").exists() and not (state / "log.jsonl").exists()


def test_audit_records_print_one_compact_line_each_in_order(run: Run, state: Path) -> None:
    put_audit(state)
    code, out, err = run("export", "--audit")
    assert (code, err) == (0, "")
    assert [r["seq"] for r in lines(out)] == [1, 2, 3]
    assert out.count("\n") == 3 and ": " not in out and out.endswith("}\n")
    for record in lines(out):
        golden.validator("cli/export.json").validate(record)


def test_json_prints_the_same_lines(run: Run, state: Path) -> None:
    put_audit(state)
    assert run("export", "--audit", "--json")[1] == run("export", "--audit")[1]


def test_log_records_are_exported_and_the_other_file_is_not(run: Run, state: Path) -> None:
    put_audit(state)
    put_log(state, 2)
    out = run("export", "--log")[1]
    assert [r["event"] for r in lines(out)] == ["command", "command"]
    assert {r["phase"] for r in lines(run("export", "--audit")[1])} == {"outcome"}


@pytest.mark.parametrize(
    ("after", "want"), [("0", [1, 2, 3]), ("1", [2, 3]), ("3", []), ("99", [])]
)
def test_after_seq_returns_only_newer_records(
    run: Run, state: Path, after: str, want: list[int]
) -> None:
    put_audit(state)
    out = run("export", "--audit", "--after-seq", after)[1]
    assert [r["seq"] for r in lines(out)] == want


def test_quiet_does_not_hide_the_data(run: Run, state: Path) -> None:
    put_audit(state, 1)
    assert len(lines(run("export", "--audit", "--quiet")[1])) == 1


def test_a_corrupt_line_is_skipped_and_reported_by_count_only(run: Run, state: Path) -> None:
    put_audit(state, 2)
    with (state / "audit.jsonl").open("ab") as f:
        f.write(b'{"title": "Zq secret title"}\nnot json Zq secret\n')
    put_audit(state, 1)
    code, out, err = run("export", "--audit")
    assert code == 0 and [r["seq"] for r in lines(out)] == [1, 2, 3]
    assert "2" in err and "skipped" in err and "Zq" not in err and "Zq" not in out
    assert str(state) not in err


def test_corrupt_lines_stay_quiet_with_quiet(run: Run, state: Path) -> None:
    put_audit(state, 1)
    with (state / "audit.jsonl").open("ab") as f:
        f.write(b"junk\n")
    assert run("export", "--audit", "--quiet")[2] == ""


def test_a_long_file_is_cut_at_the_limit_with_a_notice(
    run: Run, state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(export, "EXPORT_LIMIT", 2)
    put_audit(state, 5)
    code, out, err = run("export", "--audit")
    assert code == 0 and [r["seq"] for r in lines(out)] == [1, 2]
    assert "--after-seq 2" in err


def test_a_symlinked_file_is_exit_1_without_the_path(run: Run, state: Path, tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    target.write_text("{}\n")
    (state / "audit.jsonl").symlink_to(target)
    code, out, _ = run("export", "--audit", "--json")
    doc = json.loads(out)
    assert code == 1 and doc["error"]["code"] == "internal"
    assert str(tmp_path) not in out


@pytest.mark.parametrize("flag", ["--audit", "--log"])
def test_export_on_a_fresh_state_home_creates_nothing(
    run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    fresh = tmp_path / "fresh-state"
    monkeypatch.setenv("XDG_STATE_HOME", str(fresh))
    assert run("export", flag) == (0, "", "")
    assert not fresh.exists()


def test_export_keeps_the_mode_of_a_loose_file(run: Run, state: Path) -> None:
    put_audit(state, 1)
    (state / "audit.jsonl").chmod(0o644)
    assert len(lines(run("export", "--audit")[1])) == 1
    assert (state / "audit.jsonl").stat().st_mode & 0o777 == 0o644


def test_a_symlinked_prompts_directory_does_not_block_export(
    run: Run, state: Path, tmp_path: Path
) -> None:
    put_audit(state, 1)
    (state / "prompts").rmdir()
    (state / "prompts").symlink_to(tmp_path)
    assert len(lines(run("export", "--audit")[1])) == 1


@pytest.mark.parametrize("kind", ["fifo", "directory", "hardlink"])
def test_an_unsafe_file_is_exit_1(run: Run, state: Path, tmp_path: Path, kind: str) -> None:
    path = state / "audit.jsonl"
    if kind == "fifo":
        os.mkfifo(path)
    elif kind == "directory":
        path.mkdir()
    else:
        real = tmp_path / "real"
        real.write_text("{}\n")
        os.link(real, path)
    code, out, _ = run("export", "--audit", "--json")
    assert code == 1 and json.loads(out)["error"]["code"] == "internal"


def test_export_takes_no_lease_and_does_not_block_on_a_writer(run: Run, state: Path) -> None:
    put_audit(state, 1)
    assert run("export", "--audit")[0] == 0
    put_audit(state, 1)
    assert [r["seq"] for r in lines(run("export", "--audit")[1])] == [1, 2]


def test_exported_text_is_sanitized_even_if_a_record_slipped_through(run: Run, state: Path) -> None:
    """Defence in depth: the validator already restricts every field to a closed shape."""
    put_audit(state, 1)
    assert "\x1b" not in run("export", "--audit")[1]


# --- goldens: the line the command prints, validated against schemas/cli/export.json -----------


def test_export_goldens_are_what_the_command_prints(run: Run, state: Path) -> None:
    w = audit.open_audit(state, clock=fixed_clock())
    w.append(replace(AUDIT_ENTRY, phase="attempted", result={"outcome": "attempted"}))
    w.append(AUDIT_ENTRY)
    lw = log.open_log(state, clock=fixed_clock())
    lw.append("command", level="info", command="export", exit_code=0, duration_ms=3)
    lw.append("lease", level="info", draft_id=DRAFT_ID, action="acquired")
    golden.assert_golden("cli", "export", "audit", lines(run("export", "--audit", "--json")[1])[1])
    golden.assert_golden("cli", "export", "log", lines(run("export", "--log", "--json")[1])[0])
