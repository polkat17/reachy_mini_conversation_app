"""Self-development, part 2: install merged upgrades from the droid's Hugging Face Space, with rollback.

The fork's ``droid-sync-space`` workflow mirrors ``main`` to a Space. While the droid is dormant at night, it
compares the Space's latest revision with the installed one and, when they differ, starts ``update_helper`` as a
detached process. The helper stops the app through the daemon, installs the new revision, starts the app again,
and waits for the new version's health beacon; without one it reinstalls the previous revision.
"""

import os
import sys
import json
import time
import logging
import subprocess
from typing import Any
from pathlib import Path
from datetime import datetime
from dataclasses import field, asdict, dataclass

from huggingface_hub import HfApi
from huggingface_hub.errors import HfHubHTTPError


logger = logging.getLogger(__name__)

UPDATE_STATE_FILENAME = "update.json"
HEALTH_FILENAME = "health.json"
BOOT_DORMANT_FILENAME = "boot_dormant"


@dataclass
class UpdateState:
    """What is installed, what was installed before, and how the last update went."""

    installed_revision: str = ""
    previous_revision: str = ""
    last_result: str = ""
    last_checked_at: float = 0.0
    announce: list[str] = field(default_factory=list)


def load_update_state(data_dir: Path) -> UpdateState:
    """Read ``update.json``; missing or unreadable files give an empty state."""
    try:
        raw = json.loads((data_dir / UPDATE_STATE_FILENAME).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return UpdateState()
    except (OSError, json.JSONDecodeError) as e:
        logger.warning("Ignoring unreadable update state: %s", e)
        return UpdateState()
    if not isinstance(raw, dict):
        return UpdateState()
    known = {key: raw[key] for key in UpdateState.__dataclass_fields__ if key in raw}
    return UpdateState(**known)


def save_update_state(data_dir: Path, state: UpdateState) -> None:
    """Write ``update.json``."""
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / UPDATE_STATE_FILENAME).write_text(json.dumps(asdict(state)), encoding="utf-8")


def write_health_beacon(data_dir: Path) -> None:
    """Record that this version booted and runs its main loop (the helper's success signal)."""
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / HEALTH_FILENAME).write_text(
        json.dumps({"booted_at": time.time(), "pid": os.getpid()}), encoding="utf-8"
    )


def health_beacon_time(data_dir: Path) -> float:
    """Return when the last health beacon was written, or 0."""
    try:
        return float(json.loads((data_dir / HEALTH_FILENAME).read_text(encoding="utf-8"))["booted_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return 0.0


def take_boot_dormant_flag(data_dir: Path) -> bool:
    """Return whether the app was restarted by an update (and should stay dormant), clearing the flag."""
    flag = data_dir / BOOT_DORMANT_FILENAME
    if not flag.exists():
        return False
    flag.unlink(missing_ok=True)
    return True


def latest_revision(space: str, token: str | None) -> tuple[str | None, str]:
    """Return the Space's current commit sha (or None) and, when it cannot be read, why.

    A public Space needs no token, so a broken or too narrow token is retried anonymously.
    """
    error = ""
    for attempt_token in (token or None, False):
        try:
            return HfApi(token=attempt_token).space_info(space).sha, ""
        except (HfHubHTTPError, OSError, ValueError) as e:
            error = f"{type(e).__name__}: {e}"
            logger.warning("Could not check %s for updates (token=%s): %s", space, attempt_token is not False, e)
    return None, error.splitlines()[0][:200]


@dataclass(frozen=True)
class VersionStatus:
    """The installed version against the newest one in the update Space."""

    installed: str  # Space commit sha, "" when unknown
    installed_at: datetime | None
    latest: str
    latest_at: datetime | None
    newer: list[str] | None  # titles of the versions newer than the installed one, newest first; None if unknown
    error: str = ""


def version_status(space: str, installed: str, token: str | None = None) -> VersionStatus:
    """Compare ``installed`` with the Space's history (anonymous read as a fallback, the Space is public)."""
    error = ""
    for attempt_token in (token or None, False):
        try:
            commits = HfApi(token=attempt_token).list_repo_commits(space, repo_type="space")
            break
        except (HfHubHTTPError, OSError, ValueError) as e:
            error = f"{type(e).__name__}: {e}".splitlines()[0][:200]
    else:
        return VersionStatus(installed, None, "", None, None, error)
    if not commits:
        return VersionStatus(installed, None, "", None, None, "the update Space has no versions")
    ids = [commit.commit_id for commit in commits]
    index = ids.index(installed) if installed in ids else None
    return VersionStatus(
        installed=installed,
        installed_at=commits[index].created_at if index is not None else None,
        latest=commits[0].commit_id,
        latest_at=commits[0].created_at,
        newer=[commit.title for commit in commits[:index]] if index is not None else None,
    )


def installed_revision(app_name: str, space: str) -> str | None:
    """Return the Space revision this app was installed from, as pip recorded it, or None when unknown."""
    try:
        from reachy_mini.apps.sources.app_update_checker import get_hf_install_info

        # Inside the app the current environment is the apps venv, so the default flags look in the right place.
        info = get_hf_install_info(app_name)
    except Exception as e:
        logger.warning("Could not read how %s was installed: %s", app_name, e)
        return None
    if info is None or str(info.space_id).lower() != space.lower():
        return None
    return str(info.installed_sha)


def change_titles(space: str, token: str | None, since_revision: str, limit: int = 5) -> list[str]:
    """Return commit titles newer than ``since_revision``, newest first."""
    try:
        commits = HfApi(token=token).list_repo_commits(space, repo_type="space")
    except (HfHubHTTPError, OSError) as e:
        logger.warning("Could not list changes in %s: %s", space, e)
        return []
    titles: list[str] = []
    for commit in commits:
        if commit.commit_id == since_revision:
            break
        titles.append(commit.title)
    return titles[:limit]


def launch_update_helper(args: dict[str, Any]) -> None:
    """Start ``update_helper`` detached from this process, so it survives the app being stopped."""
    command = [sys.executable, "-m", "k3_droid.droid.update_helper"]
    for key, value in args.items():
        command += [f"--{key.replace('_', '-')}", str(value)]
    logger.info("Launching update helper: %s", " ".join(command))
    subprocess.Popen(command, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
