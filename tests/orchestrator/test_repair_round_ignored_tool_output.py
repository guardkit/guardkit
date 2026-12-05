"""Files the project's own tests and type checks write are not protected
merely for starting with a dot when git ignores them (5 December 2026).

FEAT-5C77 (career-assistant-python): the reviewer approved three repair turns
and the factory refused each one because ``packages/career_agent/.coverage``
(rewritten by every ``pytest`` run, including the factory's own) and mypy's
``.mypy_cache/*/.gitignore`` had changed. Both are ignored by the project's
``.gitignore`` and never tracked. A named reason still protects an ignored file
(an ignored ``.env`` is still seen), tracked dotfiles stay protected, and a
``.gitignore`` outside a wholly ignored folder stays protected so a repair
cannot hide its own files behind a new one.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

from guardkit.orchestrator.repair_round import protected_files


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _write(repo: Path, rel: str, text: str = "x\n") -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _project(tmp_path: Path) -> Path:
    repo = tmp_path / "project"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "factory@example.invalid")
    _git(repo, "config", "user.name", "Factory Test")
    _git(repo, "config", "commit.gpgsign", "false")
    _write(repo, ".gitignore", ".env\n.coverage\n.mypy_cache/\nbuild/\n.npmrc\n")
    _write(repo, "packages/agent/src/agent.py", "VALUE = 1\n")
    _write(repo, ".editorconfig", "root = true\n")  # tracked dotfile
    _write(repo, ".npmrc", "registry=https://registry.example.invalid/\n")
    _git(repo, "add", "-A")
    _git(repo, "add", "-f", ".npmrc")  # tracked, although an ignore rule matches it
    _git(repo, "commit", "-qm", "base")
    return repo


def _keys(repo: Path) -> set:
    return set(protected_files(repo))


class TestIgnoredToolOutput:
    def test_the_tests_coverage_file_and_mypys_cache_are_not_protected(
        self, tmp_path: Path
    ) -> None:
        repo = _project(tmp_path)
        _write(repo, "packages/agent/.coverage", "coverage data\n")
        _write(repo, ".coverage", "coverage data\n")
        _write(repo, ".mypy_cache/agent/.gitignore", "*\n")
        _write(repo, ".mypy_cache/3.12/.hidden.json", "{}\n")
        keys = _keys(repo)
        assert "packages/agent/.coverage" not in keys
        assert ".coverage" not in keys
        assert ".mypy_cache/agent/.gitignore" not in keys
        assert ".mypy_cache/3.12/.hidden.json" not in keys

    def test_an_ignored_env_is_still_protected(self, tmp_path: Path) -> None:
        repo = _project(tmp_path)
        _write(repo, ".env", "A=1\n")
        _write(repo, "build/.env.local", "A=1\n")  # in an ignored folder, named
        keys = _keys(repo)
        assert ".env" in keys
        assert "build/.env.local" in keys

    def test_tracked_dotfiles_stay_protected_even_when_an_ignore_rule_matches(
        self, tmp_path: Path
    ) -> None:
        repo = _project(tmp_path)
        keys = _keys(repo)
        assert ".npmrc" in keys
        assert ".editorconfig" in keys
        assert ".gitignore" in keys

    def test_a_new_dotfile_git_would_commit_is_still_protected(self, tmp_path: Path) -> None:
        repo = _project(tmp_path)
        _write(repo, "packages/agent/.toolrc", "strict = false\n")
        assert "packages/agent/.toolrc" in _keys(repo)

    def test_a_new_self_ignoring_gitignore_is_still_protected(self, tmp_path: Path) -> None:
        repo = _project(tmp_path)
        _write(repo, "packages/agent/.gitignore", ".gitignore\n.pytest.ini\n")
        _write(repo, "packages/agent/.pytest.ini", "[pytest]\naddopts = -k nothing\n")
        keys = _keys(repo)
        # The repair's new ignore file is still seen, so its turn is refused;
        # the config it hides is plain-dot-only and ignored.
        assert "packages/agent/.gitignore" in keys
        assert "packages/agent/.pytest.ini" not in keys

    def test_if_git_cannot_answer_every_dotfile_stays_protected(self, tmp_path: Path) -> None:
        repo = _project(tmp_path)
        _write(repo, "packages/agent/.coverage", "coverage data\n")
        failed = subprocess.CompletedProcess(args=[], returncode=128, stdout="", stderr="")
        with patch("guardkit.orchestrator.repair_round.run_git", return_value=failed):
            assert "packages/agent/.coverage" in _keys(repo)
