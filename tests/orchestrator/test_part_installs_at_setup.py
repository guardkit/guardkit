"""Each declared part's install runs at set-up, before the builder starts
(18 December 2026).

The builder used to start in a work folder where no part was installed, so its
own first run of the project's root check failed on a part's missing programs.
The build's set-up now runs each declared part's ``install`` in that part's
folder when it is due, with the after-turn check's own install and record, so
that check does not install again unless the part's own files changed. Every
problem is logged and skipped; none stops the build. The commands here are
made-up ones that only write down that they ran.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import List

import pytest
import yaml

from guardkit.orchestrator.autobuild import AutoBuildOrchestrator
from guardkit.orchestrator.environment_bootstrap import (
    NO_INSTALL_DECLARED,
    NOTHING_DECLARED,
    install_declared_parts,
)
from guardkit.orchestrator.feature_orchestrator import FeatureOrchestrator
from guardkit.orchestrator.quality_gates.coach_validator import CoachValidator
from guardkit.orchestrator.toolchain_declaration import load_toolchain_declaration
from guardkit.orchestrator.work_runner import install_declared


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()


def _writes(marker: Path, word: str, exit_code: int = 0, say: str = "") -> str:
    """A declared command (an argument list, no shell) that appends ``word``
    and the folder it ran in to ``marker``, prints ``say`` and exits."""
    script = (
        "import os, sys; "
        f"open({json.dumps(str(marker))}, 'a').write({json.dumps(word)} + ' ' + "
        "os.path.basename(os.getcwd()) + '\\n'); "
        f"print({json.dumps(say)}); sys.exit({exit_code})"
    )
    return f"{sys.executable} -c {json.dumps(script)}"


def _sleeps(seconds: int) -> str:
    return f"{sys.executable} -c {json.dumps(f'import time; time.sleep({seconds})')}"


def _repo(tmp_path: Path, toolchain: dict, folders=("apps/web", "apps/api")) -> Path:
    root = tmp_path / "wt"
    for folder in folders:
        (root / folder).mkdir(parents=True)
        (root / folder / "part.yaml").write_text(f"name: {folder}\n")
    (root / ".guardkit").mkdir(parents=True)
    (root / ".guardkit" / "config.yaml").write_text(
        yaml.safe_dump({"toolchain": toolchain}), encoding="utf-8"
    )
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@t.t")
    _git(root, "config", "user.name", "t")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "start")
    return root


def _ran(marker: Path) -> List[str]:
    return marker.read_text().splitlines() if marker.exists() else []


def _web_part(marker: Path, **extra) -> dict:
    """No root install; one pattern part per folder under ``apps``."""
    return {
        "test": "true",
        "parts": [
            {
                "under": "apps",
                "marker": "part.yaml",
                "install": _writes(marker, "install"),
                "test": _writes(marker, "test"),
                **extra,
            }
        ],
    }


def _feature_setup(root: Path):
    from unittest.mock import MagicMock

    orchestrator = FeatureOrchestrator(
        repo_root=root, skip_validation=True, worktree_manager=MagicMock()
    )
    return orchestrator._bootstrap_environment(SimpleNamespace(path=root))


def _standalone_setup(root: Path) -> None:
    # The method reads nothing from the orchestrator but its argument.
    AutoBuildOrchestrator._install_before_first_turn(SimpleNamespace(), root)


def _work_leg_setup(root: Path) -> None:
    install_declared(root)


SETUPS = {
    "feature build, resume and between waves": _feature_setup,
    "standalone task build": _standalone_setup,
    "work leg": _work_leg_setup,
}


# ---------------------------------------------------------------------------
# 1 and 2: every set-up path installs the parts, with no root install declared
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("setup", sorted(SETUPS))
def test_every_setup_path_installs_each_part_with_no_root_install(
    tmp_path: Path, setup: str
) -> None:
    marker = tmp_path / "ran.txt"
    root = _repo(tmp_path, _web_part(marker))

    SETUPS[setup](root)

    assert sorted(_ran(marker)) == ["install api", "install web"]


def test_no_root_install_is_said_of_the_root_only(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    marker = tmp_path / "ran.txt"
    root = _repo(tmp_path, _web_part(marker))

    with caplog.at_level(logging.INFO):
        result = _feature_setup(root)

    assert result is not None and result.declared is False
    said = [r.getMessage() for r in caplog.records if "Environment:" in r.getMessage()]
    assert said == [f"Environment: {NO_INSTALL_DECLARED}"]
    assert "root" in NO_INSTALL_DECLARED


@pytest.mark.parametrize("setup", sorted(SETUPS))
def test_a_project_declaring_nothing_is_told_nothing_was_installed(
    tmp_path: Path, setup: str, caplog: pytest.LogCaptureFixture
) -> None:
    root = _repo(tmp_path, {"test": "true"})

    with caplog.at_level(logging.INFO):
        if setup == "work leg":
            assert install_declared(root)["summary"] == NOTHING_DECLARED
        else:
            SETUPS[setup](root)
            said = [r.getMessage() for r in caplog.records if NOTHING_DECLARED in r.getMessage()]
            assert said == [f"Environment: {NOTHING_DECLARED}"]


def test_each_part_logs_its_start_and_its_result_with_seconds(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    marker = tmp_path / "ran.txt"
    root = _repo(tmp_path, _web_part(marker))

    with caplog.at_level(logging.INFO):
        _feature_setup(root)

    lines = [r.getMessage() for r in caplog.records]
    for part in ("apps/web", "apps/api"):
        assert any(
            line.startswith(f"Installing part {part} at set-up, before the builder starts")
            for line in lines
        ), lines
        assert any(
            line.startswith(f"Part {part}: install") and "succeeded in" in line
            and line.endswith("seconds")
            for line in lines
        ), lines


# ---------------------------------------------------------------------------
# 3: one rule, one record, shared with the after-turn check
# ---------------------------------------------------------------------------


def _check_after_turn(root: Path, changed: str) -> None:
    (root / changed).write_text("export const a = 1;\n")
    validator = CoachValidator(
        str(root),
        task_id="TASK-PSET-001",
        toolchain=load_toolchain_declaration(root),
        baseline_commit=_git(root, "rev-parse", "HEAD"),
    )
    result = validator.run_changed_parts()
    assert result.tests_passed is True, result.test_output_summary


def test_a_part_installed_at_setup_is_not_installed_again_by_the_check(
    tmp_path: Path,
) -> None:
    marker = tmp_path / "ran.txt"
    root = _repo(tmp_path, _web_part(marker))

    _feature_setup(root)
    assert "install web" in _ran(marker)  # installed at set-up, before any check
    _check_after_turn(root, "apps/web/a.ts")

    assert _ran(marker).count("install web") == 1
    assert _ran(marker)[-1] == "test web"


def test_the_check_installs_again_when_the_parts_own_files_changed(
    tmp_path: Path,
) -> None:
    marker = tmp_path / "ran.txt"
    root = _repo(tmp_path, _web_part(marker))

    _feature_setup(root)
    (root / "apps" / "web" / "part.yaml").write_text("name: web\nmore: 1\n")
    _check_after_turn(root, "apps/web/a.ts")

    assert _ran(marker).count("install web") == 2


def test_setup_again_between_waves_installs_only_what_changed(tmp_path: Path) -> None:
    marker = tmp_path / "ran.txt"
    root = _repo(tmp_path, _web_part(marker))

    _feature_setup(root)
    (root / "apps" / "api" / "part.yaml").write_text("name: api\nmore: 1\n")
    _feature_setup(root)

    assert sorted(_ran(marker)) == ["install api", "install api", "install web"]


# ---------------------------------------------------------------------------
# 4: which parts — every declared component and pattern part with an install
# ---------------------------------------------------------------------------


def test_components_and_pattern_parts_with_an_install_all_run(tmp_path: Path) -> None:
    marker = tmp_path / "ran.txt"
    toolchain = _web_part(marker)
    toolchain["components"] = {
        "lib": {"cwd": "libs/lib", "install": _writes(marker, "install"), "test": "true"},
        "docs": {"cwd": "libs/docs", "test": "true"},  # no install: none runs
    }
    root = _repo(tmp_path, toolchain, folders=("apps/web", "apps/api", "libs/lib", "libs/docs"))

    assert install_declared_parts(root) == 3

    assert sorted(_ran(marker)) == ["install api", "install lib", "install web"]


# ---------------------------------------------------------------------------
# 5: nothing stops the build; the next part is still tried
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_install, said",
    [
        ("FAIL", "failed (exit 3): the tail of what it printed"),
        ("SLOW", "ran out of its 1 seconds"),
        ("no-such-program-for-this-test --flag", "could not start"),
        ("unbalanced 'quote", "could not be split into arguments"),
    ],
)
def test_a_bad_part_install_is_logged_and_the_next_part_still_runs(
    tmp_path: Path, bad_install: str, said: str, caplog: pytest.LogCaptureFixture
) -> None:
    marker = tmp_path / "ran.txt"
    if bad_install == "FAIL":
        bad_install = _writes(marker, "bad", 3, "the tail of what it printed")
    elif bad_install == "SLOW":
        bad_install = _sleeps(30)
    toolchain = _web_part(marker)
    toolchain["components"] = {
        "aaa": {"cwd": "libs/aaa", "install": bad_install, "install_timeout": 1, "test": "true"},
    }
    root = _repo(tmp_path, toolchain, folders=("apps/web", "libs/aaa"))

    with caplog.at_level(logging.INFO):
        result = _feature_setup(root)

    assert result is not None
    assert "install web" in _ran(marker)
    warned = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(line.startswith("Part aaa: install") and said in line for line in warned), warned


def test_a_missing_or_refused_part_folder_is_logged_and_skipped(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    marker = tmp_path / "ran.txt"
    toolchain = _web_part(marker)
    toolchain["components"] = {
        "later": {"cwd": "libs/later", "install": _writes(marker, "install"), "test": "true"},
    }
    root = _repo(tmp_path, toolchain, folders=("apps/web",))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "part.yaml").write_text("name: outside\n")
    (root / "apps" / "escape").symlink_to(outside)

    with caplog.at_level(logging.INFO):
        result = _feature_setup(root)

    assert result is not None
    assert _ran(marker) == ["install web"]
    warned = " ".join(r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)
    assert "Part later: install" in warned and "does not exist yet" in warned
    assert "Part apps/escape: install" in warned and "refused" in warned
