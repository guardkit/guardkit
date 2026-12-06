"""The attempt record is kept out of a builder's own commits (decided 5 December 2026).

When the recorder creates a record folder it adds the line ``sdk_debug/`` to the
working copy's own git exclude file, so a builder that runs ``git add -A``
does not stage its own attempt record. A linked working copy uses the main
repository's shared exclude file. The tracked ``.gitignore`` is never edited,
a folder that is not a git working copy gets nothing written, and a failure to
write the exclude file never stops the recording.
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from guardkit.orchestrator import end_review, sdk_debug

TASK_ID = "TASK-EXC-001"
FEATURE_ID = "FEAT-EXC1"


@pytest.fixture(autouse=True)
def _switch_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(sdk_debug.ENV_VAR, "1")
    monkeypatch.setattr(sdk_debug, "_unrecognized_env_warned", False, raising=False)


def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-c", "user.email=test@example.invalid", "-c", "user.name=Test", *args],
        cwd=str(root), check=check, capture_output=True, text=True,
    )


def _repo(root: Path) -> Path:
    root.mkdir(parents=True)
    _git(root, "init", "-q", "--initial-branch=main")
    (root / "README.md").write_text("hello\n", encoding="utf-8")
    (root / ".gitignore").write_text(".guardkit/tmp/\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "start")
    return root


def _shared_exclude(main: Path) -> Path:
    return main / ".git" / "info" / "exclude"


def _staged(root: Path) -> list[str]:
    return _git(root, "diff", "--cached", "--name-only").stdout.splitlines()


def test_a_linked_working_copy_does_not_stage_the_record(tmp_path: Path) -> None:
    main = _repo(tmp_path / "main")
    worktree = tmp_path / "wt"
    _git(main, "worktree", "add", "-q", "-b", "feature", str(worktree))
    _shared_exclude(main).unlink(missing_ok=True)  # the file is created when missing

    debug_dir = sdk_debug.preserve_prompt(worktree, TASK_ID, 1, "player", "the prompt", None)

    assert debug_dir is not None and (debug_dir / "prompt.txt").is_file()
    assert _git(worktree, "check-ignore", "-q", str(debug_dir), check=False).returncode == 0
    (worktree / "new_file.py").write_text("x = 1\n", encoding="utf-8")
    _git(worktree, "add", "-A")
    staged = _staged(worktree)
    assert "new_file.py" in staged, "an ordinary new file is still staged"
    assert not [p for p in staged if "sdk_debug" in p]
    # The main repository's shared exclude file holds the line; the tracked .gitignore is unchanged.
    assert sdk_debug.GIT_EXCLUDE_LINE in _shared_exclude(main).read_text().splitlines()
    assert (worktree / ".gitignore").read_text() == ".guardkit/tmp/\n"
    assert (main / ".gitignore").read_text() == ".guardkit/tmp/\n"


def test_the_line_is_added_once_and_existing_lines_are_kept(tmp_path: Path) -> None:
    main = _repo(tmp_path / "main")
    exclude = _shared_exclude(main)
    exclude.write_text("# my own\n*.log", encoding="utf-8")  # no line break at the end

    for turn in (1, 2):
        assert sdk_debug.preserve_prompt(main, TASK_ID, turn, "player", "p", None) is not None
    sdk_debug.preserve_prompt(main, TASK_ID, 2, "coach", "p", None)

    assert exclude.read_text() == "# my own\n*.log\nsdk_debug/\n"


def test_a_failure_to_write_the_exclude_file_does_not_stop_recording(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    main = _repo(tmp_path / "main")
    exclude = _shared_exclude(main)
    exclude.unlink(missing_ok=True)
    exclude.mkdir(parents=True)  # a folder where the file should be: it cannot be read or written

    with caplog.at_level(logging.WARNING, logger=sdk_debug.logger.name):
        debug_dir = sdk_debug.preserve_prompt(main, TASK_ID, 1, "player", "the prompt", None)
        assert debug_dir is not None
        sdk_debug.preserve_event(debug_dir, {"said": "still recording"})

    assert (debug_dir / "prompt.txt").read_text() == "the prompt"
    assert "still recording" in (debug_dir / "messages.jsonl").read_text()
    assert any("git exclude file" in r.getMessage() for r in caplog.records)


def test_a_folder_that_is_not_a_git_working_copy_gets_nothing_written(tmp_path: Path) -> None:
    workspace = tmp_path / "plain"
    workspace.mkdir()
    if _git(workspace, "rev-parse", "--git-dir", check=False).returncode == 0:
        pytest.skip("the temporary folder is inside a git repository on this machine")

    debug_dir = sdk_debug.preserve_prompt(workspace, TASK_ID, 1, "player", "the prompt", None)

    assert debug_dir is not None and (debug_dir / "prompt.txt").is_file()
    assert not list(tmp_path.rglob("exclude"))
    assert not list(tmp_path.rglob(".git"))


def test_the_end_reviews_kept_record_is_skipped_by_git_in_the_build_folder(tmp_path: Path) -> None:
    repo_root = _repo(tmp_path / "build")
    copy = tmp_path / "copy"
    coach = copy / "code" / ".guardkit" / "autobuild" / FEATURE_ID / "sdk_debug" / "turn_1" / "coach"
    coach.mkdir(parents=True)
    (coach / "messages.jsonl").write_text('{"said": "looked"}\n', encoding="utf-8")

    end_review._keep_model_record(copy, SimpleNamespace(repo_root=repo_root), SimpleNamespace(id=FEATURE_ID), 1)

    kept = repo_root / ".guardkit" / "autobuild" / FEATURE_ID / "sdk_debug" / "turn_1" / "coach"
    assert (kept / "messages.jsonl").is_file()
    assert _git(repo_root, "check-ignore", "-q", str(kept), check=False).returncode == 0
    _git(repo_root, "add", "-A")
    assert not [p for p in _staged(repo_root) if "sdk_debug" in p]
