"""SDK debug preservation for diagnostic post-mortem analysis.

TASK-OBS-396E: Default-on via repo allowlist with size-capped rotation.

Preservation defaults ON in named non-client repos (guardkit, study-tutor, forge,
fleet-*) per D-OBS-2, with structural flip-gating — the default-on path activates
ONLY when rotation caps resolve to positive values AND the keep-out-of-git check
passes. Client/FinProxy repos stay opt-in per run.

When enabled, this module preserves the rendered Player/Coach prompt, the SDK
options, and the full SDK message stream to disk under
``<worktree>/.guardkit/autobuild/<task_id>/sdk_debug/turn_<n>/[coach/[test_run/]]``.

Closes the wire-level opacity gap identified in TASK-REV-F4A1 / Diagram 2 so
later analyses can verify Hops D-F (SDK stdin, HTTPS payload, LLM tool-use
decision) with quoted artefacts rather than inferred behaviour.

Size caps: per-turn cap on messages.jsonl (default 20MB), per-task total cap on
sdk_debug/ dir (default 200MB). Rotation never makes capture silently absent —
truncation writes explicit marker, pruning leaves PRUNED.marker.

The helper must NEVER raise into the AutoBuild hot path. All preservation
failures are logged as warnings and swallowed.
"""

from __future__ import annotations

import dataclasses
import hashlib
import math
import re
import json
import logging
import os
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any, Optional, Union

from guardkit.orchestrator.instrumentation.redaction import SecretRedactor
from guardkit.lib.project_git import run_git

logger = logging.getLogger(__name__)

ENV_VAR = "GUARDKIT_AUTOBUILD_PRESERVE_DEBUG"

_TRUTHY = frozenset({"1", "true", "yes", "y", "on"})
_FALSY = frozenset({"0", "false", "no", "n", "off"})

# Warn-once latch for an explicit-but-unrecognized ENV_VAR value (TASK-OBS-396E,
# unrecognized-env decision 2026-07-10 — Option B, fail-safe OFF + warn once).
# Reset by tests via the _clear_env fixture.
_unrecognized_env_warned = False

# Marker written when redaction fails — fail-closed for content, fail-open for control flow
_REDACTION_FAILED_MARKER = "[REDACTION-FAILED]\n"

# Module-level SecretRedactor instance (cached singleton for performance)
_redactor: Optional[SecretRedactor] = None

# Repo allowlist for default-on behavior (D-OBS-2)
# DATA constant, greppable, per TASK-OBS-396E Change 1
DEFAULT_ON_REPOS = frozenset({
    "guardkit",
    "study-tutor",
    "forge",
})

# fleet-* pattern matches fleet-gateway, fleet-common, etc.
def _is_fleet_repo(repo_name: str) -> bool:
    """Check if repo name matches fleet-* pattern."""
    return repo_name.startswith("fleet-")

# Size caps (TASK-OBS-396E Change 2)
# Defaults: 20MB/turn, 200MB/task (operator policy, env-tunable)
def _get_per_turn_cap() -> int:
    """Get per-turn cap from env, with fallback to default."""
    try:
        return int(os.environ.get("GUARDKIT_SDK_DEBUG_PER_TURN_CAP", 20 * 1024 * 1024))
    except (ValueError, TypeError):
        return 20 * 1024 * 1024

def _get_per_task_cap() -> int:
    """Get per-task cap from env, with fallback to default."""
    try:
        return int(os.environ.get("GUARDKIT_SDK_DEBUG_PER_TASK_CAP", 200 * 1024 * 1024))
    except (ValueError, TypeError):
        return 200 * 1024 * 1024

# Module-level constants (for backward compat with tests that patch them)
PER_TURN_CAP_BYTES = _get_per_turn_cap()
PER_TASK_CAP_BYTES = _get_per_task_cap()

_TRUNCATION_MARKER_TEMPLATE = "\n[TRUNCATED at {size} bytes]\n"


def _get_redactor() -> SecretRedactor:
    """Lazy-initialize and return the module-level SecretRedactor instance."""
    global _redactor
    if _redactor is None:
        _redactor = SecretRedactor()
    return _redactor

_ROLE_SUBPATH = {
    "player": (),
    "coach": ("coach",),
    "coach_test": ("coach", "test_run"),
}


def _resolve_repo_root(path: Path) -> Path:
    """Map a path that may be a git WORKTREE onto its main repository root.

    AutoBuild does its work inside linked worktrees such as
    ``<repo>/.guardkit/worktrees/FEAT-1234``. The allowlist in
    :data:`DEFAULT_ON_REPOS` names REPOSITORIES ("guardkit", "forge", ...), not
    worktree directories, so reading the leaf directory name of a worktree
    would see "FEAT-1234" and miss the allowlist entirely.

    ``git rev-parse --git-common-dir`` returns the MAIN checkout's ``.git``
    directory even when it is run from inside a linked worktree, so its parent
    is the repository root.

    Defensive on every axis: returns ``path`` unchanged whenever git is
    missing, the path is not inside a repository, or the answer does not look
    like a real ``.git`` directory on disk.
    """
    try:
        result = run_git(
            ["rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=path,
            timeout=5,
            check=False,
        )
        if result.returncode != 0:
            return path

        answer = (result.stdout or "").strip()
        if not answer:
            return path

        common_dir = Path(answer)
        # Only trust an answer that really is an absolute path to an existing
        # directory named ".git". Anything else (a bare repo, a submodule's
        # .git/modules/... path, or a stubbed subprocess in a test) leaves the
        # caller's path untouched rather than guessing.
        if common_dir.is_absolute() and common_dir.name == ".git" and common_dir.is_dir():
            return common_dir.parent
        return path
    except Exception as exc:  # noqa: BLE001
        logger.warning("sdk_debug: could not resolve repo root for %s: %s", path, exc)
        return path


def _get_repo_name(repo_root: Union[str, Path]) -> Optional[str]:
    """Derive repo name from directory name with git remote cross-check.

    Returns the repo root directory name if git remote confirms it, else None.
    Defensive: swallows git subprocess failures and returns None.

    This reports the name of the directory it is GIVEN. Mapping a linked
    worktree back to the repository it belongs to is done by the caller, via
    :func:`_resolve_repo_root`, and only when it is needed.
    """
    try:
        repo_path = Path(repo_root)
        if not repo_path.exists():
            return None

        # Try git remote to confirm repo identity
        result = run_git(
            ["remote", "-v"],
            cwd=repo_path,
            timeout=5,
            check=False,
        )
        if result.returncode != 0:
            # Not a git repo or git failed — fall back to directory name only
            return repo_path.name

        # Extract repo name from remote (origin line)
        # Example: "origin  git@github.com:org/guardkit.git"
        for line in result.stdout.splitlines():
            if line.startswith("origin"):
                # Remote confirmed — use directory name
                return repo_path.name

        # No origin remote found — use directory name
        return repo_path.name

    except Exception as exc:  # noqa: BLE001
        logger.warning("sdk_debug: failed to get repo name from %s: %s", repo_root, exc)
        return None


def _check_gitignore_coverage(repo_root: Union[str, Path], sdk_debug_path: Path) -> bool:
    """Check that sdk_debug path is properly ignored by git.

    Returns True if git check-ignore confirms the path is ignored, False otherwise.
    Defensive: swallows subprocess failures and returns False.
    """
    try:
        result = run_git(
            ["check-ignore", str(sdk_debug_path)],
            cwd=repo_root,
            timeout=5,
            check=False, text=False,
        )
        # git check-ignore returns 0 if path is ignored, 1 if not
        return result.returncode == 0
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "sdk_debug: gitignore check failed for %s: %s",
            sdk_debug_path,
            exc,
        )
        return False


def _validate_rotation_caps() -> bool:
    """Check that rotation caps are configured to positive values.

    Returns True if both caps are valid (positive integers), False otherwise.
    """
    # Check env vars directly to catch invalid values at runtime
    per_turn_raw = os.environ.get("GUARDKIT_SDK_DEBUG_PER_TURN_CAP", "")
    per_task_raw = os.environ.get("GUARDKIT_SDK_DEBUG_PER_TASK_CAP", "")

    # If env vars are set but not parseable, fail validation
    if per_turn_raw:
        try:
            per_turn = int(per_turn_raw)
            if per_turn <= 0:
                logger.warning(
                    "sdk_debug: invalid GUARDKIT_SDK_DEBUG_PER_TURN_CAP=%r (must be > 0)",
                    per_turn_raw,
                )
                return False
        except (ValueError, TypeError):
            logger.warning(
                "sdk_debug: invalid GUARDKIT_SDK_DEBUG_PER_TURN_CAP=%r (not an integer)",
                per_turn_raw,
            )
            return False

    if per_task_raw:
        try:
            per_task = int(per_task_raw)
            if per_task <= 0:
                logger.warning(
                    "sdk_debug: invalid GUARDKIT_SDK_DEBUG_PER_TASK_CAP=%r (must be > 0)",
                    per_task_raw,
                )
                return False
        except (ValueError, TypeError):
            logger.warning(
                "sdk_debug: invalid GUARDKIT_SDK_DEBUG_PER_TASK_CAP=%r (not an integer)",
                per_task_raw,
            )
            return False

    return True


def _explicit_env_verdict() -> Optional[bool]:
    """Classify the ENV_VAR value into an explicit on/off verdict, or defer.

    TASK-OBS-396E unrecognized-env decision (2026-07-10, Option B — fail-safe):

    - Explicitly truthy (``1``/``true``/``yes``/``y``/``on``) → ``True``.
    - Explicitly falsy  (``0``/``false``/``no``/``n``/``off``) → ``False``.
    - Explicit but **unrecognized** (a typo like ``enabled``/``tru``) → ``False``
      (fail-safe OFF) with a one-time warning. An uninterpretable *explicit*
      signal is NOT the same as an *absent* one; it must not silently ride the
      default-on allowlist path.
    - Unset or empty (``""``) → ``None`` (an absent signal — the caller defers to
      the repo allowlist / default-off logic).

    Returning ``None`` means "no explicit signal; decide by allowlist".
    """
    global _unrecognized_env_warned
    raw = os.environ.get(ENV_VAR)
    if raw is None:
        return None
    env_value = raw.strip().lower()
    if env_value == "":
        # Exported-but-empty is conventionally equivalent to unset.
        return None
    if env_value in _TRUTHY:
        return True
    if env_value in _FALSY:
        return False
    # Explicit but unrecognized — fail-safe OFF, warn once (Option B).
    if not _unrecognized_env_warned:
        logger.warning(
            "sdk_debug: unrecognized %s=%r — treating as OFF (fail-safe). "
            "Recognized truthy=%s, falsy=%s; unset defers to the repo allowlist.",
            ENV_VAR,
            raw,
            sorted(_TRUTHY),
            sorted(_FALSY),
        )
        _unrecognized_env_warned = True
    return False


def preservation_enabled_for_repo(
    repo_root: Union[str, Path],
    sdk_debug_dir: Optional[Path] = None,
) -> bool:
    """Check if SDK debug preservation should be enabled for this repo.

    TASK-OBS-396E: Repo allowlist with structural flip-gating.

    Returns True if:
    - ENV_VAR is explicitly truthy (=1), OR
    - ENV_VAR is unset/empty AND repo is allowlisted AND guards pass

    Returns False if:
    - ENV_VAR is explicitly falsy (=0), OR
    - ENV_VAR is explicitly set but unrecognized (fail-safe OFF + warn once), OR
    - ENV_VAR unset/empty AND repo is not allowlisted, OR
    - ENV_VAR unset/empty AND repo is allowlisted BUT guards fail

    Guards (both must pass for default-on):
    1. Rotation caps resolve to positive values
    2. Keep-out-of-git check passes (sdk_debug path is in .gitignore)

    Args:
        repo_root: Repository root directory
        sdk_debug_dir: Optional sdk_debug path to check against .gitignore.
                      If None, constructs a representative path for checking.
    """
    # Explicit ENV_VAR value (truthy/falsy/unrecognized) wins over the allowlist.
    verdict = _explicit_env_verdict()
    if verdict is not None:
        return verdict

    # ENV_VAR unset or empty — check allowlist and guards
    repo_name = _get_repo_name(repo_root)
    if repo_name is None:
        # Could not determine repo — default OFF
        return False

    # Check if repo is allowlisted
    is_allowlisted = (
        repo_name in DEFAULT_ON_REPOS
        or _is_fleet_repo(repo_name)
    )

    if not is_allowlisted:
        # The directory name missed the allowlist, but it may be a linked git
        # WORKTREE, which is named after the piece of work rather than after
        # the project — AutoBuild runs in folders like
        # ".guardkit/worktrees/FEAT-1234". Ask git which repository this
        # belongs to before concluding it is not an allowlisted project.
        #
        # Deliberately done only after the direct name misses, so the ordinary
        # case costs no extra git call.
        main_root = _resolve_repo_root(Path(repo_root))
        if main_root != Path(repo_root):
            resolved_name = _get_repo_name(main_root)
            if resolved_name:
                repo_name = resolved_name
                is_allowlisted = (
                    repo_name in DEFAULT_ON_REPOS
                    or _is_fleet_repo(repo_name)
                )

    if not is_allowlisted:
        # Not allowlisted — default OFF
        return False

    # Repo is allowlisted — apply structural flip-gating (Change 3a)
    # Guard 1: rotation caps valid
    if not _validate_rotation_caps():
        logger.warning(
            "sdk_debug: allowlisted repo %s but rotation caps invalid — "
            "capture disabled (failed prerequisite: rotation caps)",
            repo_name,
        )
        return False

    # Guard 2: keep-out-of-git check
    if sdk_debug_dir is None:
        # Construct representative path for checking
        sdk_debug_dir = Path(repo_root) / ".guardkit" / "autobuild" / "TASK-TEST" / "sdk_debug"

    if not _check_gitignore_coverage(repo_root, sdk_debug_dir):
        logger.warning(
            "sdk_debug: allowlisted repo %s but keep-out-of-git check failed — "
            "capture disabled (failed prerequisite: gitignore coverage)",
            repo_name,
        )
        return False

    # Both guards passed — default ON for allowlisted repo
    return True


def preservation_enabled() -> bool:
    """Return True if SDK debug preservation is enabled.

    Legacy function for backward compatibility. Uses current working directory
    as repo root. For explicit repo control, use preservation_enabled_for_repo().
    """
    # Explicit ENV_VAR value (truthy/falsy/unrecognized) always wins.
    verdict = _explicit_env_verdict()
    if verdict is not None:
        return verdict

    # Fallback: try to detect repo from cwd
    try:
        cwd = Path.cwd()
        return preservation_enabled_for_repo(cwd)
    except Exception as exc:  # noqa: BLE001
        logger.warning("sdk_debug: failed to check repo allowlist from cwd: %s", exc)
        return False


def _role_segments(role: str) -> tuple[str, ...]:
    if role not in _ROLE_SUBPATH:
        logger.warning(
            "sdk_debug: unknown role %r, falling back to 'player'", role
        )
        role = "player"
    return _ROLE_SUBPATH[role]


def compute_debug_dir(
    workspace_root: Union[str, Path],
    task_id: str,
    turn: int,
    role: str,
) -> Path:
    """Compute the per-turn debug directory path.

    Path layout::

        <workspace_root>/.guardkit/autobuild/<task_id>/sdk_debug/turn_<n>/
        <workspace_root>/.guardkit/autobuild/<task_id>/sdk_debug/turn_<n>/coach/
        <workspace_root>/.guardkit/autobuild/<task_id>/sdk_debug/turn_<n>/coach/test_run/
    """
    base = (
        Path(workspace_root)
        / ".guardkit"
        / "autobuild"
        / task_id
        / "sdk_debug"
        / f"turn_{turn}"
    )
    for seg in _role_segments(role):
        base = base / seg
    return base


def _options_to_jsonable(options: Any) -> Any:
    """Best-effort conversion of ClaudeAgentOptions to a JSON-serialisable view.

    Tries dataclass.asdict, then pydantic model_dump, then __dict__,
    then repr() for non-serialisable fields. Plain ``dict`` / ``list``
    inputs are routed straight through ``_coerce_jsonable`` so callers
    that synthesise an options-shaped record (e.g. the post-HMIG-006.5
    Coach test path) get a JSON object rather than a stringified
    ``repr(dict)`` — dict instances do not carry ``__dict__`` and would
    otherwise fall through to the ``repr`` fallback.
    """
    if options is None:
        return None
    # Plain JSON-shaped input (dict/list/tuple): pass through directly.
    if isinstance(options, (dict, list, tuple)):
        return _coerce_jsonable(options)
    # Dataclass path
    try:
        if dataclasses.is_dataclass(options) and not isinstance(options, type):
            return _coerce_jsonable(dataclasses.asdict(options))
    except Exception:  # noqa: BLE001 — diagnostic-only path
        pass
    # Pydantic v2 path
    if hasattr(options, "model_dump"):
        try:
            return _coerce_jsonable(options.model_dump())
        except Exception:  # noqa: BLE001
            pass
    # Plain object path
    if hasattr(options, "__dict__"):
        try:
            return _coerce_jsonable(dict(options.__dict__))
        except Exception:  # noqa: BLE001
            pass
    return repr(options)


def _coerce_jsonable(obj: Any) -> Any:
    """Walk a structure and replace anything json.dumps would choke on with repr()."""
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, dict):
        return {str(k): _coerce_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [_coerce_jsonable(v) for v in obj]
    if isinstance(obj, Path):
        return str(obj)
    return repr(obj)


def _event_to_jsonable(event: Any) -> Any:
    """Convert a single SDK message event to a JSON-serialisable dict.

    SDK messages (AssistantMessage, ToolUseBlock, ToolResultBlock,
    ResultMessage, SystemMessage, UserMessage, etc.) are dataclasses or
    plain Python objects. This produces a defensive snapshot that always
    succeeds even for unknown types — diagnostic value over fidelity.

    HarnessEvent typed records (TASK-HMIG-006) carry an optional ``.raw``
    slot that holds the underlying substrate object (an SDK ``Message``
    on the SDK path, ``None`` on substrates with no useful raw form).
    When present, the raw slot is walked recursively so the JSONL line
    captures the full SDK message shape rather than the ``repr()`` that
    the dataclass-asdict + coerce path would otherwise emit — restoring
    parity with the pre-migration coach test stream preserved by
    TASK-DIAG-F4A2 (see TASK-HMIG-006.5).
    """
    if event is None:
        return {"type": "None"}

    type_name = type(event).__name__
    payload: dict[str, Any] = {"type": type_name}

    # Dataclass path (covers most SDK messages and all HarnessEvent variants)
    try:
        if dataclasses.is_dataclass(event) and not isinstance(event, type):
            payload.update(_coerce_jsonable(dataclasses.asdict(event)))
            # HarnessEvent variants carry a ``type: Literal[...]`` field
            # (e.g. ``"assistant_message"``) that ``asdict`` would write
            # over the class-name we set above. Re-impose the class
            # name so the JSONL line always identifies the wrapper type;
            # nested ``type`` literals on inner content blocks are
            # preserved by the asdict recursion regardless.
            payload["type"] = type_name
            _maybe_inline_raw(payload, event)
            return payload
    except Exception:  # noqa: BLE001
        pass

    # Pydantic-like path
    if hasattr(event, "model_dump"):
        try:
            payload.update(_coerce_jsonable(event.model_dump()))
            payload["type"] = type_name
            _maybe_inline_raw(payload, event)
            return payload
        except Exception:  # noqa: BLE001
            pass

    # Generic __dict__ path (handles content blocks built ad-hoc)
    if hasattr(event, "__dict__"):
        try:
            payload.update(_coerce_jsonable(dict(event.__dict__)))
            payload["type"] = type_name
            # Also walk a nested .content list of ContentBlocks if the
            # asdict path missed them (some SDK versions don't decorate
            # blocks as dataclasses).
            content = getattr(event, "content", None)
            if content is not None and "content" not in payload:
                payload["content"] = _coerce_jsonable(
                    [_event_to_jsonable(b) for b in content]
                    if isinstance(content, (list, tuple))
                    else _event_to_jsonable(content)
                )
            _maybe_inline_raw(payload, event)
            return payload
        except Exception:  # noqa: BLE001
            pass

    payload["repr"] = repr(event)
    return payload


def _maybe_inline_raw(payload: dict[str, Any], event: Any) -> None:
    """Replace ``payload["raw"]`` with a recursive walk when applicable.

    HarnessEvent dataclasses (AssistantMessageEvent, ResultMessageEvent)
    expose a ``raw`` slot that points at the underlying SDK ``Message``.
    The default ``dataclasses.asdict`` + ``_coerce_jsonable`` chain
    records that field as ``repr(message)`` because SDK messages are
    not themselves dataclasses understood by ``asdict``. To preserve
    the pre-migration diagnostic fidelity (TASK-HMIG-006.5 AC-002 — the
    "typed event class name plus underlying raw payload" contract),
    walk the raw object through :func:`_event_to_jsonable` so its full
    shape is captured.

    No-op when ``event.raw`` is missing, ``None``, or already a
    primitive (in which case the asdict pass already recorded it
    faithfully).
    """
    raw = getattr(event, "raw", None)
    if raw is None or isinstance(raw, (bool, int, float, str)):
        return
    try:
        payload["raw"] = _event_to_jsonable(raw)
    except Exception:  # noqa: BLE001 — diagnostic-only path
        # Fall back to repr; never raise into the caller.
        payload["raw"] = repr(raw)


#: The line added to a working copy's own git exclude file. With no leading
#: slash it matches every folder of that name, so a task's record, an earlier
#: round's ``round-<N>/sdk_debug/`` and the end review's kept record are all
#: covered by one line.
GIT_EXCLUDE_LINE = "sdk_debug/"

_git_exclude_lock = threading.Lock()


def exclude_record_folders_from_git(workspace_root: Union[str, Path]) -> None:
    """Make sure the working copy's own git exclude file holds ``sdk_debug/``.

    Decided on 5 December 2026: a builder that runs ``git add -A`` must not
    pick up its own attempt record. The exclude file is git's list of ignored
    paths kept inside the git folder and never committed; the tracked
    ``.gitignore`` is never touched. A linked working copy uses the main
    repository's shared exclude file, so the file is found with
    ``git rev-parse --git-path info/exclude``. It is created when missing, and
    the line is added only when it is not already there.

    A folder that is not a git working copy gets nothing written. This never
    raises: on any failure it logs a warning and recording carries on.
    """
    try:
        result = run_git(
            ["rev-parse", "--path-format=absolute", "--git-path", "info/exclude"],
            cwd=workspace_root,
            timeout=5,
            check=False,
        )
        answer = (result.stdout or "").strip() if result.returncode == 0 else ""
        if not answer:
            return  # not a git working copy: nothing to protect
        exclude = Path(answer)
        if not exclude.is_absolute():
            exclude = Path(workspace_root) / exclude
        with _git_exclude_lock:
            try:
                existing = exclude.read_text(encoding="utf-8", errors="replace")
            except FileNotFoundError:
                existing = ""
            if any(line.strip() == GIT_EXCLUDE_LINE for line in existing.splitlines()):
                return
            exclude.parent.mkdir(parents=True, exist_ok=True)
            with exclude.open("a", encoding="utf-8") as fh:
                if existing and not existing.endswith("\n"):
                    fh.write("\n")
                fh.write(GIT_EXCLUDE_LINE + "\n")
    except Exception as exc:  # noqa: BLE001 - never stop the recording
        logger.warning(
            "sdk_debug: could not add %s to the git exclude file for %s: %s",
            GIT_EXCLUDE_LINE,
            workspace_root,
            exc,
        )


def preserve_prompt(
    workspace_root: Union[str, Path],
    task_id: str,
    turn: int,
    role: str,
    prompt: str,
    options: Any,
) -> Optional[Path]:
    """Write prompt.txt and options.json for the given role/turn.

    Returns the directory written to, or None if preservation is disabled
    or failed. The returned path can be passed to subsequent
    :func:`preserve_event` calls. Idempotent: an existing turn directory
    is wiped and recreated to avoid stale state from interrupted runs.

    This function never raises into the caller. Secret redaction is applied
    to both the prompt and options before writing. If redaction fails, the
    [REDACTION-FAILED] marker is written instead of the raw payload.
    """
    # Decide using the tree we are about to WRITE INTO, not the directory the
    # process happens to be running from.
    #
    # This previously called preservation_enabled(), which consults
    # Path.cwd(). That made the answer depend on where the orchestrator was
    # launched rather than on the workspace being captured, with two real
    # consequences:
    #
    #   1. The keep-out-of-git safety check was run against the wrong tree.
    #      Its whole job is to guarantee captured prompts cannot be committed,
    #      and it was checking a directory we were not writing to.
    #   2. Behaviour changed with the NAME of the checkout directory. A
    #      checkout called "guardkit" is on the default-on allowlist, so the
    #      same commit behaved differently in a worktree than in the main
    #      checkout — including in the test suite.
    #
    # `workspace_root` is the directory this function writes to, so it is the
    # only correct input to the decision.
    try:
        debug_dir = compute_debug_dir(workspace_root, task_id, turn, role)
    except Exception as exc:  # noqa: BLE001 - never raise into the hot path
        logger.warning(
            "sdk_debug: could not compute debug dir for %s turn %s: %s",
            task_id,
            turn,
            exc,
        )
        return None

    if not preservation_enabled_for_repo(workspace_root, sdk_debug_dir=debug_dir):
        return None

    try:
        if debug_dir.exists():
            # Idempotent re-run: wipe any prior turn content. We do this
            # at the leaf (player/coach/test_run) so a new role write in
            # the same turn does not clobber a previously-written role.
            shutil.rmtree(debug_dir, ignore_errors=True)
        debug_dir.mkdir(parents=True, exist_ok=True)
        exclude_record_folders_from_git(workspace_root)

        # Redact prompt before writing (fail-closed: no raw payload on error)
        prompt_path = debug_dir / "prompt.txt"
        try:
            redacted_prompt = _get_redactor().redact(prompt or "")
            prompt_path.write_text(redacted_prompt, encoding="utf-8")
        except Exception as redact_exc:  # noqa: BLE001
            logger.warning(
                "sdk_debug: prompt redaction failed for %s turn %s: %s",
                task_id,
                turn,
                redact_exc,
            )
            # Write placeholder marker instead of raw payload
            prompt_path.write_text(_REDACTION_FAILED_MARKER, encoding="utf-8")

        # Redact options before writing (fail-closed: no raw payload on error)
        options_path = debug_dir / "options.json"
        try:
            options_payload = _options_to_jsonable(options)
            options_json = json.dumps(options_payload, indent=2, default=repr) + "\n"
            redacted_options = _get_redactor().redact(options_json)
            options_path.write_text(redacted_options, encoding="utf-8")
        except Exception as redact_exc:  # noqa: BLE001
            logger.warning(
                "sdk_debug: options redaction failed for %s turn %s: %s",
                task_id,
                turn,
                redact_exc,
            )
            # Write placeholder marker instead of raw payload
            options_path.write_text(_REDACTION_FAILED_MARKER, encoding="utf-8")

        # Pre-create empty messages.jsonl so a turn that crashes before
        # the first stream message still produces an artefact triple.
        messages_path = debug_dir / "messages.jsonl"
        if not messages_path.exists():
            messages_path.write_text("", encoding="utf-8")

        logger.info(
            "sdk_debug: preserved %s prompt for %s turn %s -> %s",
            role,
            task_id,
            turn,
            debug_dir,
        )
        return debug_dir
    except Exception as exc:  # noqa: BLE001 — diagnostic-only path
        logger.warning(
            "sdk_debug: failed to preserve prompt for %s turn %s role=%s: %s",
            task_id,
            turn,
            role,
            exc,
        )
        return None


def preserve_event(debug_dir: Optional[Path], event: Any) -> None:
    """Append one event to messages.jsonl as a single JSON line.

    TASK-OBS-396E Change 2: Size-capped rotation with truncation marker.

    No-op when ``debug_dir`` is None (preservation disabled or
    :func:`preserve_prompt` failed). Never raises. Secret redaction is
    applied to the JSON line before writing. If redaction fails, the
    [REDACTION-FAILED] marker is written instead of the raw payload.

    If appending would exceed PER_TURN_CAP_BYTES, writes truncation marker
    and stops appending. Rotation never makes capture silently absent.
    """
    if debug_dir is None:
        return
    try:
        messages_path = debug_dir / "messages.jsonl"

        # Check if already truncated
        if messages_path.exists():
            content = messages_path.read_text(encoding="utf-8")
            if "[TRUNCATED at" in content:
                # Already truncated — do not append further
                return

            # Check current size against cap
            current_size = messages_path.stat().st_size
            if current_size >= PER_TURN_CAP_BYTES:
                # Hit cap — write truncation marker and stop
                truncation_marker = _TRUNCATION_MARKER_TEMPLATE.format(
                    size=current_size
                )
                with messages_path.open("a", encoding="utf-8") as fh:
                    fh.write(truncation_marker)
                logger.info(
                    "sdk_debug: messages.jsonl truncated at %d bytes (cap: %d)",
                    current_size,
                    PER_TURN_CAP_BYTES,
                )
                return

        # Not yet at cap — append event
        line = json.dumps(_event_to_jsonable(event), default=repr)
        # Redact the JSON line before writing (fail-closed: no raw payload on error).
        # Text credentials in the event (a tool's file read, a repr) are masked
        # the way the failure record masks them, before the line redactor
        # (27 October 2026: a successful turn's skill read kept them).
        try:
            line = json.dumps(_event_text_credentials(json.loads(line)), default=repr)
            redacted_line = _get_redactor().redact(line)
        except Exception as redact_exc:  # noqa: BLE001
            logger.warning("sdk_debug: event redaction failed: %s", redact_exc)
            # Write placeholder marker instead of raw payload
            redacted_line = _REDACTION_FAILED_MARKER.rstrip("\n")

        with messages_path.open("a", encoding="utf-8") as fh:
            fh.write(redacted_line)
            fh.write("\n")

    except Exception as exc:  # noqa: BLE001 — diagnostic-only path
        logger.warning("sdk_debug: failed to preserve event: %s", exc)


# Failure snapshots deliberately do not use the repr-based SDK serializer.
_FAILURE_FIELD_BYTES = 4096
_FAILURE_ITEMS = 128
_FAILURE_SUMMARY_ITEMS = 16
_USAGE_FIELDS = frozenset({
    "input_tokens", "output_tokens", "total_tokens", "prompt_tokens",
    "completion_tokens", "reasoning_tokens", "cache_read", "cache_creation",
    "audio", "reasoning", "accepted_prediction_tokens", "rejected_prediction_tokens",
})
_USAGE_DETAILS = frozenset({
    "input_token_details", "output_token_details", "prompt_tokens_details",
    "completion_tokens_details",
})


def _credential_field(name: str) -> bool:
    compact = re.sub(r"[^a-z0-9]", "", name.casefold())
    return any(word in compact for word in (
        "password", "passwd", "secret", "token", "apikey", "accesskey",
        "privatekey", "authorization", "credential", "cookie",
    )) or compact in {"auth", "key", "pass"} or name.casefold().endswith("_key")


# File tools return numbered Markdown; JSON fields may occur anywhere in it.
# Recognize assignments without trying to parse the surrounding document.
_FAILURE_TEXT_FIELD = re.compile(
    r'''(?<![\w\\])(?P<key>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[A-Za-z_][\w.-]*)[ \t]*[:=][ \t]*'''
)
_FAILURE_TEXT_STRING = re.compile(r""""(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'""")


#: What a recorded event shows where the masking left out the rest of a text
#: (5 December 2026). The masking is unchanged; this only makes what it cost
#: countable in the record: one marker for every text it cut short. It starts
#: with the ordinary mask, so a reader looking for masked text still finds it.
MASKED_REST_MARKER = "[REDACTED] [the rest of this text was left out]"


def _failure_text_credentials(value: str, rest_marker: str = "[REDACTED]") -> str:
    """Mask textual credential assignments before any truncation.

    Keep unambiguous quoted values' surrounding text verbatim. For an unquoted,
    structured, incomplete or continued value, discard the remaining text: its endpoint
    cannot be established safely in numbered or partially returned file output.
    ``rest_marker`` stands in for the discarded text.
    """
    parts = []
    end = 0
    for field in _FAILURE_TEXT_FIELD.finditer(value):
        if field.start() < end:
            continue
        key = field["key"]
        if key.startswith('"'):
            try:
                key = json.loads(key)
            except ValueError:
                key = key[1:-1]
        elif key.startswith("'"):
            key = key[1:-1]
        if not _credential_field(key):
            continue
        parts.append(value[end:field.end()])
        quoted = _FAILURE_TEXT_STRING.match(value, field.end())
        # A closing quote alone is not an endpoint: YAML doubles apostrophes,
        # and Python/TOML can use triple quotes or concatenate quoted strings.
        # Trust only a line/end boundary or a double-quoted JSON field separator.
        tail = value[quoted.end():].lstrip(" \t") if quoted else ""
        json_boundary = (
            quoted is not None and quoted[0].startswith('"')
            and field["key"].startswith('"') and field[0].rstrip().endswith(":")
            and tail.startswith((",", "}", "]"))
        )
        if quoted is None or (tail and not tail.startswith(("\r", "\n")) and not json_boundary):
            parts.append(rest_marker)
            return "".join(parts)
        parts.append(quoted[0][0] + "[REDACTED]" + quoted[0][-1])
        end = quoted.end()
    parts.append(value[end:])
    return "".join(parts)


_PLAIN_NUMBER = re.compile(r"[0-9]+")


def _environment_secrets() -> list[str]:
    """The values of the process's credential-named settings, longest first,
    to be replaced wherever they appear in a recorded text.

    A value that is only digits is left out (5 December 2026). Such a
    setting is a plain number, not a credential: Forge hands every build
    container GUARDKIT_STAMP_MODEL_MAX_TOKENS, and the sandbox key sweep
    already allows that name. Replacing its value would rewrite every
    occurrence of that number, run ids and larger numbers included, without
    a marker, and a changed run id no longer pairs a call with its reply.
    """
    return sorted({
        item for key, item in os.environ.items()
        if item and _credential_field(key) and not _PLAIN_NUMBER.fullmatch(item)
    }, key=len, reverse=True)


def _event_text_credentials(value: Any) -> Any:
    """Mask credentials in every text of one recorded event, without the
    failure record's size limits: text assignments as
    :func:`_failure_text_credentials` finds them, the values of the
    process's own credential settings, and text values under
    credential-named keys (numbers such as token counts are kept). A text
    whose rest was left out ends with :data:`MASKED_REST_MARKER`."""
    setting_values = _environment_secrets()

    def walk(item: Any) -> Any:
        if type(item) is str:
            item = _failure_text_credentials(item, rest_marker=MASKED_REST_MARKER)
            for setting_value in setting_values:
                item = item.replace(setting_value, "[REDACTED]")
            return item
        if type(item) is dict:
            return {
                key: "[REDACTED]" if type(sub) is str and _credential_field(key)
                else walk(sub)
                for key, sub in item.items()
            }
        if type(item) is list:
            return [walk(sub) for sub in item]
        return item

    return walk(value)


class _FailureScrubber:
    """Bounded JSON-only walk; scrub before truncation, never stringify objects."""

    def __init__(self) -> None:
        self.secrets = _environment_secrets()
        self.truncated = False
        self.nodes = 0

    def text(self, value: str) -> str:
        value = _failure_text_credentials(value)
        for secret in self.secrets:
            value = value.replace(secret, "[REDACTED]")
        value = _get_redactor().redact(value)
        encoded = value.encode("utf-8")
        if len(encoded) > _FAILURE_FIELD_BYTES:
            self.truncated = True
            value = encoded[:_FAILURE_FIELD_BYTES - len("[TRUNCATED]")].decode("utf-8", errors="ignore")
            value += "[TRUNCATED]"
        return value

    def walk(self, value: Any, depth: int = 0) -> Any:
        self.nodes += 1
        if depth > 8 or self.nodes > _FAILURE_ITEMS:
            self.truncated = True
            return "[TRUNCATED]"
        if type(value) is str:
            # Tool output can itself be a JSON document with credential fields.
            if value.lstrip().startswith(("{", "[")):
                try:
                    parsed = json.loads(value)
                except (ValueError, RecursionError):
                    pass
                else:
                    return self.text(json.dumps(self.walk(parsed, depth + 1), ensure_ascii=False))
            return self.text(value)
        if value is None or type(value) in (bool, int):
            return value
        if type(value) is float:
            return value if math.isfinite(value) else None
        if type(value) is dict:
            result = {}
            for index, (key, item) in enumerate(value.items()):
                if index >= _FAILURE_ITEMS or self.nodes > _FAILURE_ITEMS:
                    self.truncated = True
                    result["__truncated__"] = True
                    break
                if type(key) is str:
                    result[self.text(key)] = (
                        "[REDACTED]" if _credential_field(key)
                        else self.walk(item, depth + 1)
                    )
            return result
        if type(value) in (list, tuple):
            result = []
            for item in value:
                if len(result) >= _FAILURE_ITEMS or self.nodes > _FAILURE_ITEMS:
                    self.truncated = True
                    result.append("[TRUNCATED]")
                    break
                result.append(self.walk(item, depth + 1))
            return result
        return {"status": "not_recorded"}


def _failure_usage(value: Any) -> Optional[dict]:
    if type(value) is not dict:
        return None
    result = {}
    for key, item in value.items():
        if key in _USAGE_FIELDS and type(item) in (int, float) and math.isfinite(item):
            result[key] = item
        elif key in _USAGE_DETAILS and type(item) is dict:
            result[key] = _failure_usage(item)
    return result


def _failure_json_type(value: Any) -> str:
    """Return a fixed JSON type label without consulting an arbitrary object."""
    if value is None:
        return "null"
    if type(value) is str:
        return "string"
    if type(value) is bool:
        return "boolean"
    if type(value) is int:
        return "integer"
    if type(value) is float:
        return "number"
    if type(value) is dict:
        return "object"
    if type(value) in (list, tuple):
        return "array"
    return "unknown"


def _failure_argument_summary(call: dict, key: str) -> dict | None:
    """Describe a raw argument field without retaining or stringifying it."""
    if key not in call:
        return None
    value = call[key]
    summary = {"present": True, "type": _failure_json_type(value)}
    if type(value) is str:
        summary.update(
            empty=value == "",
            characters=len(value),
            bytes=len(value.encode("utf-8")),
        )
    return summary


def _failure_call_summary(call: Any, *, raw: bool) -> dict | None:
    """Summarize one invalid/raw provider tool call using metadata only."""
    if type(call) is not dict:
        return None
    function = call.get("function") if raw else call
    if type(function) is not dict:
        function = {}
    result = {"name_present": "name" in function}
    name = function.get("name")
    if type(name) is str:
        result.update(name=name, name_empty=name == "")
    elif "name" in function:
        result["name_type"] = _failure_json_type(name)
    argument = _failure_argument_summary(function, "arguments" if raw else "args")
    if argument is not None:
        result["arguments"] = argument
    if not raw and "error" in call:
        result["error"] = {
            "present": True,
            "type": _failure_json_type(call["error"]),
        }
    return result


def _failure_calls_summary(value: Any, *, raw: bool) -> dict | None:
    """Build a bounded list of tool names and non-content call metadata."""
    if type(value) not in (list, tuple):
        return None
    calls = []
    unrecognized = 0
    for call in value[:_FAILURE_SUMMARY_ITEMS]:
        summary = _failure_call_summary(call, raw=raw)
        if summary is None:
            unrecognized += 1
        else:
            calls.append(summary)
    result = {
        "present": True,
        "count": len(value),
        "recorded_count": len(calls),
        "truncated": len(value) > _FAILURE_SUMMARY_ITEMS,
        "calls": calls,
    }
    if unrecognized:
        result["unrecognized_count"] = unrecognized
    return result


def _failure_reasoning_block(value: Any) -> bool:
    """Recognize an assistant reasoning carrier without reading its payload."""
    if type(value) is not dict:
        return False
    block_type = value.get("type")
    return (
        type(block_type) is str
        and block_type.casefold() in {"reasoning", "thinking"}
    )


def _failure_visible_content(value: Any) -> Any:
    """Remove reasoning blocks while retaining ordinary assistant content."""
    if type(value) is not list:
        return value
    return [block for block in value if not _failure_reasoning_block(block)]


def _failure_reasoning_summary(message: dict) -> dict | None:
    """Measure reasoning text without retaining the reasoning itself."""
    carrier_count = 0
    texts = []
    content = message.get("content")
    if type(content) is list:
        for block in content:
            if not _failure_reasoning_block(block):
                continue
            carrier_count += 1
            for key in ("text", "reasoning", "content", "thinking"):
                if key in block and type(block[key]) is str:
                    texts.append(block[key])

    additional = message.get("additional_kwargs")
    if type(additional) is dict:
        for key in ("reasoning_content", "reasoning_text", "reasoning"):
            if key not in additional:
                continue
            carrier_count += 1
            if type(additional[key]) is str:
                texts.append(additional[key])

    if carrier_count == 0:
        return None
    characters = sum(len(text) for text in texts)
    byte_length = sum(len(text.encode("utf-8")) for text in texts)
    result = {
        "present": True,
        "carrier_count": carrier_count,
        "text_count": len(texts),
        "nonempty_text_count": sum(bool(text) for text in texts),
        "characters": characters,
        "bytes": byte_length,
        "truncated": False,
    }
    if len(texts) == carrier_count:
        result["empty"] = characters == 0
    return result


def _failure_metadata(message: dict) -> dict:
    response_value = message.get("response_metadata")
    response = response_value if type(response_value) is dict else {}
    additional_value = message.get("additional_kwargs")
    additional = additional_value if type(additional_value) is dict else {}
    usage = message.get("usage_metadata")
    if type(usage) is not dict:
        usage = response.get("token_usage")
    finish = response.get("finish_reason")
    stop = response.get("stop_reason")
    if finish is None and not stop:
        finish = additional.get("finish_reason")
    result = {
        "finish_reason": finish if type(finish) is str else None,
        "stop_reason": stop if type(stop) is str else None,
        "usage": _failure_usage(usage),
    }
    if "token_usage" in response:
        result["provider_usage"] = _failure_usage(response["token_usage"])
    if "invalid_tool_calls" in message:
        invalid = _failure_calls_summary(message["invalid_tool_calls"], raw=False)
        if invalid is not None:
            result["invalid_tool_calls"] = invalid
    if "tool_calls" in additional:
        raw_calls = _failure_calls_summary(additional["tool_calls"], raw=True)
        if raw_calls is not None:
            result["raw_tool_calls"] = raw_calls
    reasoning = _failure_reasoning_summary(message)
    if reasoning is not None:
        result["reasoning_text"] = reasoning
    return result


def _failure_skill_entry(entry: Any) -> dict:
    if type(entry) is dict:
        return {key: entry[key] for key in ("name", "path") if key in entry}
    # Deep Agents 0.7.14 stores source errors as strings, not metadata maps.
    # Retain only the source path; never retain the free-form backend error.
    if type(entry) is str:
        match = re.match(r"^Cannot load skills from '([^'\r\n]*)':", entry)
        if match:
            return {"path": match.group(1)}
    return {"path": None, "status": "not_recorded"}


def _failure_records(exc: Exception):
    raw = getattr(exc, "raw_result", None)
    available = type(raw) is dict
    # An SDK-only installation can still record an absent graph result.
    ai_types = tool_types = ()
    if available:
        from langchain_core.messages import AIMessage, ToolMessage
        ai_types, tool_types = (AIMessage,), (ToolMessage,)
    messages = raw.get("messages", []) if available else []
    if type(messages) not in (list, tuple):
        messages = []
    terminal_index = next((
        i for i in range(len(messages) - 1, -1, -1)
        if isinstance(messages[i], ai_types)
    ), None)
    terminal = messages[terminal_index].model_dump() if terminal_index is not None else {}
    content = terminal.get("content")
    text = (content if content.strip() else "") if type(content) is str else None
    if type(content) is list:
        # Match the harness's visible-text extraction: output/text blocks and
        # bare strings, separated by newlines, excluding reasoning and blanks.
        parts = []
        for block in content:
            part = block if type(block) is str else (
                block.get("text") if type(block) is dict
                and block.get("type") in {"text", "output_text"} else None
            )
            if type(part) is str and part.strip():
                parts.append(part)
        text = "\n".join(parts)
    metadata = _failure_metadata(terminal)
    reason = metadata["finish_reason"] or metadata["stop_reason"]
    category = "graph_failure"
    if text is not None and not text.strip():
        category = "empty_terminal"
    elif type(reason) is str and reason.casefold() == "length":
        category = "truncated_terminal"
    yield {
        "type": "GraphFailure", "version": 1, "outcome": "failed",
        "exception_class": type(exc).__name__, "failure_category": category,
        "graph_result_available": available, "terminal_graph_index": terminal_index,
        "text_length": len(text) if text is not None else None,
        "text_empty": not text.strip() if text is not None else None,
        **metadata,
    }
    for index, message in enumerate(messages):
        if not isinstance(message, ai_types + tool_types):
            continue
        data = message.model_dump()
        ai_message = isinstance(message, ai_types)
        content = data.get("content")
        if ai_message:
            content = _failure_visible_content(content)
        record = {
            "type": "AIMessage" if ai_message else "ToolMessage",
            "graph_index": index, "id": data.get("id"), "name": data.get("name"),
            "content": content,
        }
        if ai_message:
            record["tool_calls"] = [
                {key: call.get(key) for key in ("id", "name", "args")}
                for call in data.get("tool_calls", [])
            ]
            record.update(_failure_metadata(data))
        else:
            record.update(tool_call_id=data.get("tool_call_id"), status=data.get("status"))
        yield record
    state = {"type": "GraphFailureState", "state_truncated": False}
    for field in ("skills_metadata", "skills_load_errors"):
        entries = raw.get(field) if available else None
        if type(entries) is list and len(entries) > _FAILURE_ITEMS:
            state["state_truncated"] = True
        state[field] = [
            _failure_skill_entry(entry) for entry in entries[:_FAILURE_ITEMS]
        ] if type(entries) is list else "not_recorded"
    memory = raw.get("memory_contents") if available else None
    if type(memory) is dict and len(memory) > _FAILURE_ITEMS:
        state["state_truncated"] = True
    state["memory"] = [
        {"path": path, "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
         "bytes": len(content.encode("utf-8"))}
        for path, content in list(memory.items())[:_FAILURE_ITEMS]
        if type(path) is str and type(content) is str
    ] if type(memory) is dict else "not_recorded"
    yield state


def preserve_failure(debug_dir: Optional[Path], exc: Exception) -> None:
    """Save returned failed graph evidence without influencing invocation outcome.

    A None directory carries preserve_prompt's enable/disable decision. This
    narrow serializer leaves ordinary SDK capture unchanged. Each append checks
    prospective UTF-8 turn and task bytes, reserving a JSON truncation marker.
    Missing mid-graph state is explicitly unknown; exception text is never saved.
    """
    if debug_dir is None:
        return
    try:
        path = debug_dir / "messages.jsonl"
        if path.exists() and "[TRUNCATED at" in path.read_text(encoding="utf-8"):
            return
        task_dir = next((p for p in debug_dir.parents if p.name == "sdk_debug"), debug_dir)
        current = path.stat().st_size if path.exists() else 0
        total = sum(p.stat().st_size for p in task_dir.rglob("*") if p.is_file())
        room = min(PER_TURN_CAP_BYTES - current, PER_TASK_CAP_BYTES - total)
        marker = b'{"type":"GraphFailureTruncated","message":"[TRUNCATED at byte cap]"}\n'
        if room < len(marker):
            return  # Existing bytes leave no room even for an honest marker.
        try:
            scrubber = _FailureScrubber()
            records = _failure_records(exc)
            for record in records:
                scrubber.nodes = 0
                scrubber.truncated = False
                # Metadata has its own numeric allowlist: token counts are not credentials.
                provider_usage_present = "provider_usage" in record
                provider_usage = record.pop("provider_usage", None)
                usage = record.pop("usage", None)
                safe = scrubber.walk(record)
                if "usage" not in safe and record["type"] in ("GraphFailure", "AIMessage"):
                    safe["usage"] = usage
                if provider_usage_present and "provider_usage" not in safe:
                    safe["provider_usage"] = provider_usage
                safe["truncated"] = scrubber.truncated
                line = (json.dumps(safe, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
                if len(line) + len(marker) > room:
                    with path.open("ab") as stream:
                        stream.write(marker)
                    return
                with path.open("ab") as stream:
                    stream.write(line)
                room -= len(line)
        except Exception:  # Fail closed; never log a payload-bearing exception.
            marker = b'{"type":"GraphFailureRedactionError","message":"[REDACTION-FAILED]"}\n'
            # A failed write may already have appended bytes. Recheck the
            # actual sizes before attempting the fail-closed marker.
            current = path.stat().st_size if path.exists() else 0
            total = sum(p.stat().st_size for p in task_dir.rglob("*") if p.is_file())
            room = min(PER_TURN_CAP_BYTES - current, PER_TASK_CAP_BYTES - total)
            if len(marker) <= room:
                with path.open("ab") as stream:
                    stream.write(marker)
    except Exception:
        logger.warning("sdk_debug: failed to preserve graph failure")


def prune_old_turns_if_needed(task_sdk_debug_dir: Path) -> None:
    """Prune oldest turns if per-task total exceeds PER_TASK_CAP_BYTES.

    TASK-OBS-396E Change 2: Per-task cap with PRUNED.marker.

    Args:
        task_sdk_debug_dir: Path to .guardkit/autobuild/<task_id>/sdk_debug/

    Oldest turns are deleted first. A pruned turn leaves PRUNED.marker naming
    what was dropped. Never raises — diagnostic-only path.
    """
    try:
        if not task_sdk_debug_dir.exists():
            return

        # Collect all turn_* directories
        turn_dirs = sorted(
            [d for d in task_sdk_debug_dir.iterdir() if d.is_dir() and d.name.startswith("turn_")],
            key=lambda d: d.name,  # turn_1, turn_2, ...
        )

        if not turn_dirs:
            return

        # Calculate total size
        total_size = 0
        turn_sizes: list[tuple[Path, int]] = []
        for turn_dir in turn_dirs:
            size = sum(f.stat().st_size for f in turn_dir.rglob("*") if f.is_file())
            turn_sizes.append((turn_dir, size))
            total_size += size

        # Check if over cap
        if total_size <= PER_TASK_CAP_BYTES:
            return

        # Prune oldest turns until under cap
        pruned_turns: list[str] = []
        for turn_dir, turn_size in turn_sizes:
            if total_size <= PER_TASK_CAP_BYTES:
                break

            # Remove this turn
            shutil.rmtree(turn_dir, ignore_errors=True)
            pruned_turns.append(turn_dir.name)
            total_size -= turn_size
            logger.info(
                "sdk_debug: pruned %s (%d bytes) to stay under cap (%d bytes)",
                turn_dir.name,
                turn_size,
                PER_TASK_CAP_BYTES,
            )

        # Write PRUNED.marker
        if pruned_turns:
            marker_path = task_sdk_debug_dir / "PRUNED.marker"
            marker_content = (
                f"Pruned turns (oldest-first, per-task cap {PER_TASK_CAP_BYTES} bytes):\n"
                + "\n".join(f"  - {t}" for t in pruned_turns)
                + "\n"
            )
            marker_path.write_text(marker_content, encoding="utf-8")

    except Exception as exc:  # noqa: BLE001 — diagnostic-only path
        logger.warning("sdk_debug: failed to prune old turns: %s", exc)


__all__ = [
    "ENV_VAR",
    "MASKED_REST_MARKER",
    "preservation_enabled",
    "preservation_enabled_for_repo",
    "compute_debug_dir",
    "preserve_prompt",
    "exclude_record_folders_from_git",
    "GIT_EXCLUDE_LINE",
    "preserve_event",
    "preserve_event_checked",
    "SdkDebugPreservationError",
    "preserve_failure",
    "prune_old_turns_if_needed",
    "DEFAULT_ON_REPOS",
    "PER_TURN_CAP_BYTES",
    "PER_TASK_CAP_BYTES",
]


_PROGRESSIVE_EVENT_LOCK = threading.Lock()

class SdkDebugPreservationError(RuntimeError):
    """An enabled debug recorder could not durably append an event."""


def preserve_event_checked(debug_dir: Path, event: Any) -> None:
    """Serialise and verify one progressive callback record."""
    with _PROGRESSIVE_EVENT_LOCK:
        _preserve_event_checked(debug_dir, event)


def _preserve_event_checked(debug_dir: Path, event: Any) -> None:
    """Append an event and fail visibly if no durable record is produced.

    This is the progressive native-callback variant of :func:`preserve_event`.
    Ordinary SDK stream preservation keeps its historical best-effort contract;
    a caller that explicitly enables in-flight evidence uses this function so
    a recorder failure cannot be mistaken for proof that no tool ran.
    """
    messages_path = debug_dir / "messages.jsonl"
    try:
        before = messages_path.stat().st_size
    except Exception as exc:  # noqa: BLE001 -- named evidence failure
        raise SdkDebugPreservationError(
            f"sdk_debug progressive recorder is unavailable: {messages_path}"
        ) from exc

    if before >= PER_TURN_CAP_BYTES:
        raise SdkDebugPreservationError(
            "sdk_debug progressive recorder reached its per-turn cap; "
            f"no complete event can be claimed: {messages_path}"
        )

    preserve_event(debug_dir, event)

    try:
        after = messages_path.stat().st_size
        if after <= before:
            raise SdkDebugPreservationError(
                f"sdk_debug progressive recorder appended no evidence: {messages_path}"
            )
        # Read only bytes appended by this callback. A truncation marker is
        # explicit incompleteness, not proof of this event's payload.
        with messages_path.open("rb") as stream:
            stream.seek(before)
            appended = stream.read(after - before)
    except SdkDebugPreservationError:
        raise
    except Exception as exc:  # noqa: BLE001 -- named evidence failure
        raise SdkDebugPreservationError(
            f"sdk_debug progressive record could not be verified: {messages_path}"
        ) from exc

    if b"[TRUNCATED at" in appended or b"[REDACTION-FAILED]" in appended:
        raise SdkDebugPreservationError(
            "sdk_debug progressive recorder did not retain the event payload: "
            f"{messages_path}"
        )
    try:
        record = json.loads(appended.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SdkDebugPreservationError(
            f"sdk_debug progressive record is not valid JSON: {messages_path}"
        ) from exc
    if not isinstance(record, dict):
        raise SdkDebugPreservationError(
            f"sdk_debug progressive record is not an event object: {messages_path}"
        )
