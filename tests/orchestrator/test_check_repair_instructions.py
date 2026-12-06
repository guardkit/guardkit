"""Each final check's repair keeps the instructions it was sent (5 December 2026).

The end review already keeps the instructions for each of its repairs
(``repair-N-feedback.txt``). The two final checks' repairs now do too, beside
the end review's folder in the main checkout and outside the build's worktree
(where the builder works), so that a later reader can see why each repair
after the last review was made. What is proved here, on the same
real git repositories and real shell checks as ``test_end_root_check``, with
``_execute_wave`` standing in for the builder (no model is called):

1. the text saved for a root-check repair is the text the builder was sent,
   and the repair's entry in ``root_check.json`` names the file;
2. the same for a whole-feature-check repair, named in the failed attempt's
   entry in ``feature_check.json``;
3. two repairs of the same check leave two files, a file left from before a
   resume is never overwritten, and a new build removes an older build's;
4. a save that fails is logged in plain words and the repair goes on;
5. the existing masking applies to the saved copy: a made-up credential in the
   failing check's output reaches the builder as before, and is masked in the
   saved copy, whose record says so.

Every credential-shaped value here is made up and assembled from pieces.
"""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import patch

import pytest

from guardkit.lib.secret_scrub import scrub_secrets
from guardkit.orchestrator.check_repair_instructions import (
    FEATURE_CHECK,
    ROOT_CHECK,
    clear_earlier_build,
    repairs_folder,
    save_sent_instructions,
)
from tests.orchestrator.test_end_root_check import (
    _Builder,
    _api_only_change,
    _build,
    _contract_fix,
    _feature,
    _feature_check_record,
    _git,
    _project,
    _root_record,
    _write,
)

#: Made up, in the shapes the existing masking recognises.
FAKE_TOKEN = "ghp_" + "Zz9Yy8Xx7Ww6Vv5Uu4Tt3"
FAKE_KEY = "sk-" + "madeup0madeup0madeup0"
FAKE_DSN = "postgresql://svc:" + "not-a-real-pw-77" + "@db.internal.test:5432/app"

ROOT_LOG = "guardkit.orchestrator.check_repair_instructions"


FEATURE_ID = "FEAT-D5BC"  # the id test_end_root_check's feature carries

ROOT_FILE = ".guardkit/autobuild/FEAT-D5BC/root_check/repair-{}-feedback.txt"
FEATURE_FILE = ".guardkit/autobuild/FEAT-D5BC/feature_check/repair-{}-feedback.txt"


def _folder(repo_root: Path, check: str) -> Path:
    return repairs_folder(repo_root, FEATURE_ID, check)


def _saved(repo_root: Path, check: str, number: int) -> str:
    """The saved file's characters exactly as written."""
    return (_folder(repo_root, check) / f"repair-{number}-feedback.txt").read_bytes().decode("utf-8")


def _nothing_saved_in(worktree: Path) -> None:
    """Out of the builder's reach: nothing of this change is in the worktree."""
    assert not list(worktree.rglob("repair-*-feedback.txt"))


def _feature_fixed(worktree: Path) -> None:
    _write(worktree, "apps/api/THE_FEATURE_IS_FIXED", "yes\n")


@pytest.fixture(autouse=True)
def _no_ambient_flags(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("GUARDKIT_FEATURE_CHECK_MAX_RETRIES", raising=False)
    monkeypatch.delenv("GUARDKIT_QA_ENFORCE_TWIN_COVERAGE", raising=False)


# ---------------------------------------------------------------------------
# 1 and 2. The text saved is the text sent
# ---------------------------------------------------------------------------


def test_a_root_check_repair_saves_the_text_it_was_sent(tmp_path: Path) -> None:
    repo_root, worktree = _project(tmp_path)
    feature = _feature(worktree)
    builder = _Builder(worktree, {1: _api_only_change, 2: _contract_fix})

    result = _build(repo_root, worktree, feature, builder, end_review=True)

    repairs = builder.repairs()
    assert len(repairs) == 1
    sent = repairs[0]["feedback"]
    assert "The project's full check failed on the finished feature" in sent
    assert _saved(repo_root, ROOT_CHECK, 1) == sent
    runs = _root_record(worktree)["runs"]
    assert runs[0]["repair"]["feedback_file"] == ROOT_FILE.format(1)
    # Beside the end review's own folder, in the main checkout, not the worktree.
    assert (repo_root / ROOT_FILE.format(1)).parent.parent == (
        repo_root / ".guardkit" / "autobuild" / FEATURE_ID)
    _nothing_saved_in(worktree)
    assert "feedback_masked" not in runs[0]["repair"]
    assert "repair" not in runs[1]
    # Nothing else changed: the build ends as it did before.
    assert result.status == "completed", result.error
    assert not _folder(repo_root, FEATURE_CHECK).exists()


def test_a_whole_feature_check_repair_saves_the_text_it_was_sent(tmp_path: Path) -> None:
    repo_root, worktree = _project(tmp_path, feature_works=False)
    feature = _feature(worktree)
    builder = _Builder(worktree, {2: _feature_fixed})

    result = _build(repo_root, worktree, feature, builder, end_review=True)

    repairs = builder.repairs()
    assert len(repairs) == 1
    sent = repairs[0]["feedback"]
    assert sent.startswith("THE WHOLE-FEATURE CHECK FAILED.")
    assert _saved(repo_root, FEATURE_CHECK, 1) == sent
    attempts = _feature_check_record(worktree)["attempts"]
    assert [a["passed"] for a in attempts] == [False, True]
    assert attempts[0]["repair_feedback_file"] == FEATURE_FILE.format(1)
    _nothing_saved_in(worktree)
    assert "repair_feedback_masked" not in attempts[0]
    assert "repair_feedback_file" not in attempts[1], "no repair followed the pass"
    assert result.status == "completed", result.error
    assert not _folder(repo_root, ROOT_CHECK).exists()


# ---------------------------------------------------------------------------
# 3. Two repairs, two files; a resumed build never overwrites one
# ---------------------------------------------------------------------------


def test_two_root_check_repairs_leave_two_files(tmp_path: Path) -> None:
    repo_root, worktree = _project(tmp_path)
    feature = _feature(worktree)
    builder = _Builder(worktree, {1: _api_only_change})  # neither repair fixes it

    _build(repo_root, worktree, feature, builder, end_review=True)

    sent = [r["feedback"] for r in builder.repairs()]
    assert len(sent) == 2
    assert [_saved(repo_root, ROOT_CHECK, n) for n in (1, 2)] == sent
    runs = _root_record(worktree)["runs"]
    assert [r.get("repair", {}).get("feedback_file") for r in runs] == [
        ROOT_FILE.format(1),
        ROOT_FILE.format(2),
        None,
    ]
    assert sorted(p.name for p in _folder(repo_root, ROOT_CHECK).iterdir()) == [
        "repair-1-feedback.txt", "repair-2-feedback.txt",
    ]


def test_two_whole_feature_check_repairs_leave_two_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Its own budget allows two repairs here; the shared cap is two.
    monkeypatch.setenv("GUARDKIT_FEATURE_CHECK_MAX_RETRIES", "2")
    repo_root, worktree = _project(tmp_path, feature_works=False)
    feature = _feature(worktree)
    builder = _Builder(worktree, {})  # neither repair fixes it

    _build(repo_root, worktree, feature, builder, end_review=True)

    sent = [r["feedback"] for r in builder.repairs()]
    assert len(sent) == 2
    assert [_saved(repo_root, FEATURE_CHECK, n) for n in (1, 2)] == sent
    attempts = _feature_check_record(worktree)["attempts"]
    assert [a.get("repair_feedback_file") for a in attempts] == [
        FEATURE_FILE.format(1),
        FEATURE_FILE.format(2),
        None,
    ]


def test_a_resumed_build_never_overwrites_an_earlier_repairs_text(tmp_path: Path) -> None:
    """A resumed build keeps its worktree (no new worktree, so nothing is
    removed), and the root check's record starts again from its first run.
    The text saved before the build stopped stays as it was, and the new
    repair takes the next number."""
    repo_root, worktree = _project(tmp_path)
    earlier = "The instructions an earlier run of this build sent.\n"
    _write(repo_root, ROOT_FILE.format(1), earlier)
    feature = _feature(worktree)
    builder = _Builder(worktree, {1: _api_only_change, 2: _contract_fix})

    _build(repo_root, worktree, feature, builder, end_review=True)

    assert _saved(repo_root, ROOT_CHECK, 1) == earlier
    assert _saved(repo_root, ROOT_CHECK, 2) == builder.repairs()[0]["feedback"]
    runs = _root_record(worktree)["runs"]
    assert runs[0]["repair"]["feedback_file"].endswith("root_check/repair-2-feedback.txt")


def test_each_save_takes_the_next_free_number_and_never_overwrites(tmp_path: Path) -> None:
    folder = _folder(tmp_path, ROOT_CHECK)
    folder.mkdir(parents=True)
    (folder / "repair-3-feedback.txt").write_text("kept", encoding="utf-8")
    (folder / "notes.txt").write_text("not a repair", encoding="utf-8")

    first = save_sent_instructions(tmp_path, FEATURE_ID, ROOT_CHECK, "one\r\nwith a CRLF")
    second = save_sent_instructions(tmp_path, FEATURE_ID, ROOT_CHECK, "two")

    assert first == {"feedback_file": ROOT_FILE.format(4)}
    assert second == {"feedback_file": ROOT_FILE.format(5)}
    assert _saved(tmp_path, ROOT_CHECK, 3) == "kept"
    assert _saved(tmp_path, ROOT_CHECK, 4) == "one\r\nwith a CRLF"
    assert _saved(tmp_path, ROOT_CHECK, 5) == "two"


def test_a_new_build_removes_an_older_builds_saved_instructions(tmp_path: Path) -> None:
    for check in (ROOT_CHECK, FEATURE_CHECK):
        _write(tmp_path, str(_folder(tmp_path, check).relative_to(tmp_path) / "repair-1-feedback.txt"),
               "an older build's\n")
    _write(tmp_path, ".guardkit/autobuild/FEAT-D5BC/root_check/notes.txt", "not a repair\n")
    _write(tmp_path, ".guardkit/autobuild/FEAT-OTHER/root_check/repair-1-feedback.txt", "another feature's\n")

    clear_earlier_build(tmp_path, FEATURE_ID)

    assert not list(_folder(tmp_path, ROOT_CHECK).glob("repair-*"))
    assert not list(_folder(tmp_path, FEATURE_CHECK).glob("repair-*"))
    assert (_folder(tmp_path, ROOT_CHECK) / "notes.txt").exists()
    assert (tmp_path / ".guardkit/autobuild/FEAT-OTHER/root_check/repair-1-feedback.txt").exists()
    clear_earlier_build(tmp_path / "nothing-here", FEATURE_ID)  # nothing to remove: no error


def test_the_feature_orchestrator_clears_them_when_it_makes_a_new_worktree(tmp_path: Path) -> None:
    import contextlib
    from unittest.mock import MagicMock

    from guardkit.orchestrator.feature_orchestrator import FeatureOrchestrator
    from guardkit.worktrees import Worktree

    stale = tmp_path / ROOT_FILE.format(1)
    _write(tmp_path, ROOT_FILE.format(1), "an older build's\n")
    orchestrator = MagicMock()
    orchestrator.repo_root = tmp_path
    orchestrator._worktree_manager.create.return_value = Worktree(
        task_id=FEATURE_ID, branch_name=f"autobuild/{FEATURE_ID}",
        path=tmp_path / ".guardkit" / "worktrees" / FEATURE_ID, base_branch="main",
    )
    # Only the worktree creation matters here; what follows it needs a real
    # feature and is not under test.
    with contextlib.suppress(Exception):
        FeatureOrchestrator._create_new_worktree(orchestrator, MagicMock(), FEATURE_ID, "main")

    orchestrator._worktree_manager.create.assert_called_once()
    assert not stale.exists()


# ---------------------------------------------------------------------------
# 4. A failed save is logged and the repair goes on
# ---------------------------------------------------------------------------


def test_a_root_check_repair_goes_on_when_its_text_cannot_be_saved(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    repo_root, worktree = _project(tmp_path)
    # A file where the folder should be: the save cannot make its folder.
    _write(repo_root, str(_folder(repo_root, ROOT_CHECK).relative_to(repo_root)), "in the way\n")
    feature = _feature(worktree)
    builder = _Builder(worktree, {1: _api_only_change, 2: _contract_fix})

    with caplog.at_level(logging.INFO, logger=ROOT_LOG):
        result = _build(repo_root, worktree, feature, builder, end_review=True)

    assert len(builder.repairs()) == 1, "the repair was still sent"
    assert result.status == "completed", result.error
    runs = _root_record(worktree)["runs"]
    assert runs[0]["repair"]["succeeded"] is True
    assert "feedback_file" not in runs[0]["repair"]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(
        m.startswith("The instructions sent to the root check's repair could not be saved, "
                     "so this repair goes on without a saved copy of them: FileExistsError")
        for m in warnings
    ), warnings


def test_a_whole_feature_check_repair_goes_on_when_saving_raises(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    repo_root, worktree = _project(tmp_path, feature_works=False)
    feature = _feature(worktree)
    builder = _Builder(worktree, {2: _feature_fixed})

    with caplog.at_level(logging.INFO, logger=ROOT_LOG), patch(
        "guardkit.orchestrator.check_repair_instructions._next_number",
        side_effect=RuntimeError("an unexpected fault while saving"),
    ):
        result = _build(repo_root, worktree, feature, builder, end_review=True)

    assert len(builder.repairs()) == 1, "the repair was still sent"
    assert result.status == "completed", result.error
    attempts = _feature_check_record(worktree)["attempts"]
    assert "repair_feedback_file" not in attempts[0]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert (
        "The instructions sent to the whole-feature check's repair could not be saved, so this "
        "repair goes on without a saved copy of them: RuntimeError"
    ) in warnings
    assert not list(_folder(repo_root, FEATURE_CHECK).glob("repair-*")), "no part-written copy"


def test_a_failed_write_leaves_no_part_written_copy(tmp_path: Path) -> None:
    real_open = Path.open

    def opens_then_cannot_write(self, *args, **kwargs):
        handle = real_open(self, *args, **kwargs)

        class _Full:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                handle.close()
                return False

            def write(self, text):
                raise OSError(28, "No space left on device")

        return _Full()

    with patch.object(Path, "open", opens_then_cannot_write):
        saved = save_sent_instructions(tmp_path, FEATURE_ID, ROOT_CHECK, "the instructions")

    assert saved is None
    assert list(_folder(tmp_path, ROOT_CHECK).iterdir()) == []


# ---------------------------------------------------------------------------
# 5. The existing masking, shown on made-up values
# ---------------------------------------------------------------------------


ROOT_CHECK_THAT_PRINTS_A_CREDENTIAL = f"""#!/bin/sh
echo "root: connecting with {FAKE_DSN}"
echo "FAILED tests/test_contract.py::test_login - the token {FAKE_TOKEN} was refused"
exit 1
"""


def test_a_credential_in_the_failing_output_is_masked_in_the_saved_copy_only(tmp_path: Path) -> None:
    repo_root, worktree = _project(tmp_path)
    _write(worktree, "checks/root.sh", ROOT_CHECK_THAT_PRINTS_A_CREDENTIAL)
    _git(worktree, "commit", "-qam", "a root check that prints made-up credentials")
    feature = _feature(worktree)
    builder = _Builder(worktree, {})

    _build(repo_root, worktree, feature, builder, end_review=True)

    sent = builder.repairs()[0]["feedback"]
    # The builder is sent the check's output as before, unmasked.
    assert FAKE_TOKEN in sent and "not-a-real-pw-77" in sent
    saved = _saved(repo_root, ROOT_CHECK, 1)
    assert saved == scrub_secrets(sent)
    assert FAKE_TOKEN not in saved and "not-a-real-pw-77" not in saved
    assert "ghp_***" in saved
    assert "postgresql://svc:***@db.internal.test" in saved
    # Everything else is the text as sent.
    assert saved.replace("ghp_***", FAKE_TOKEN).replace(
        "svc:***@", "svc:not-a-real-pw-77@") == sent
    repair = _root_record(worktree)["runs"][0]["repair"]
    assert repair["feedback_masked"] is True


def test_the_masking_on_a_made_up_value_for_the_whole_feature_check(tmp_path: Path) -> None:
    sent = f"THE WHOLE-FEATURE CHECK FAILED.\n\nstderr (last 50 lines):\ncalled with {FAKE_KEY}\n"

    saved = save_sent_instructions(tmp_path, FEATURE_ID, FEATURE_CHECK, sent)

    assert saved == {"feedback_file": FEATURE_FILE.format(1), "feedback_masked": True}
    text = _saved(tmp_path, FEATURE_CHECK, 1)
    assert FAKE_KEY not in text
    assert text == sent.replace(FAKE_KEY, "sk-***")
