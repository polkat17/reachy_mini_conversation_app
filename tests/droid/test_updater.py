import argparse
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from k3_droid.droid import updater as updater_mod
from k3_droid.droid import update_helper as helper_mod
from k3_droid.droid.updater import (
    UpdateState,
    load_update_state,
    save_update_state,
    health_beacon_time,
    write_health_beacon,
    take_boot_dormant_flag,
)


def test_state_beacon_and_boot_flag(tmp_path: Path) -> None:
    """Update state round-trips, the beacon records boot time, and the boot flag is consumed once."""
    save_update_state(tmp_path, UpdateState(installed_revision="abc", announce=["New: trains"]))
    write_health_beacon(tmp_path)
    (tmp_path / updater_mod.BOOT_DORMANT_FILENAME).touch()

    assert load_update_state(tmp_path).announce == ["New: trains"]
    assert health_beacon_time(tmp_path) > 0
    assert take_boot_dormant_flag(tmp_path) is True and take_boot_dormant_flag(tmp_path) is False


class _FakeDaemon:
    def __init__(self, data_dir: Path, healthy_revisions: set[str], installed: list[str]) -> None:
        self.running = True
        self.data_dir = data_dir
        self.healthy_revisions = healthy_revisions
        self.installed = installed
        self.starts = 0

    def app_running(self, _app: str) -> bool:
        return self.running

    def stop(self) -> None:
        self.running = False

    def start(self, _app: str) -> None:
        self.running = True
        self.starts += 1
        if self.installed[-1] in self.healthy_revisions:
            write_health_beacon(self.data_dir)


def _args(tmp_path: Path, boot_dormant: str = "1") -> argparse.Namespace:
    return argparse.Namespace(
        boot_dormant=boot_dormant,
        space="owner/droid",
        revision="new-sha",
        previous="old-sha",
        app="droid_app",
        data_dir=str(tmp_path),
        hf_token="",
        ntfy_server="https://ntfy.sh",
        ntfy_topic="",
    )


@pytest.fixture
def fast_helper(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Make the helper poll quickly and record installs instead of running pip; returns the install log."""
    installed: list[str] = []
    monkeypatch.setattr(helper_mod, "_POLL_S", 0.01)
    monkeypatch.setattr(helper_mod, "_HEALTH_TIMEOUT_S", 0.2)
    monkeypatch.setattr(helper_mod, "install_revision", lambda _space, revision, _token: installed.append(revision))
    monkeypatch.setattr(helper_mod, "change_titles", lambda *_args: ["Add train announcements"])
    return installed


def test_healthy_update_is_kept(tmp_path: Path, fast_helper: list[str]) -> None:
    """A new version that reports healthy becomes the installed revision and is announced on wake."""
    daemon = _FakeDaemon(tmp_path, {"new-sha"}, fast_helper)

    assert helper_mod.run_update(_args(tmp_path), daemon) is True  # type: ignore[arg-type]

    state = load_update_state(tmp_path)
    assert fast_helper == ["new-sha"] and state.installed_revision == "new-sha"
    assert state.previous_revision == "old-sha" and state.announce == ["Add train announcements"]
    assert (tmp_path / updater_mod.BOOT_DORMANT_FILENAME).exists()


def test_update_the_owner_asked_for_restarts_awake(tmp_path: Path, fast_helper: list[str]) -> None:
    """An update started while awake (the control page button) does not send the droid back to sleep."""
    daemon = _FakeDaemon(tmp_path, {"new-sha"}, fast_helper)

    assert helper_mod.run_update(_args(tmp_path, boot_dormant="0"), daemon) is True  # type: ignore[arg-type]

    assert not (tmp_path / updater_mod.BOOT_DORMANT_FILENAME).exists()


def test_unhealthy_update_rolls_back(tmp_path: Path, fast_helper: list[str]) -> None:
    """Without a health beacon the previous revision is reinstalled and restarted."""
    daemon = _FakeDaemon(tmp_path, {"old-sha"}, fast_helper)

    assert helper_mod.run_update(_args(tmp_path), daemon) is False  # type: ignore[arg-type]

    assert fast_helper == ["new-sha", "old-sha"] and daemon.starts == 2
    assert load_update_state(tmp_path).last_result.startswith("rolled back")


def test_failed_install_rolls_back(tmp_path: Path, fast_helper: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """A pip failure on the new revision also rolls back."""

    def install(_space: str, revision: str, _token: str | None) -> None:
        fast_helper.append(revision)
        if revision == "new-sha":
            raise subprocess.CalledProcessError(1, "pip")

    monkeypatch.setattr(helper_mod, "install_revision", install)
    daemon = _FakeDaemon(tmp_path, {"old-sha"}, fast_helper)

    assert helper_mod.run_update(_args(tmp_path), daemon) is False  # type: ignore[arg-type]
    assert fast_helper == ["new-sha", "old-sha"]


def test_launch_helper_is_detached(monkeypatch: pytest.MonkeyPatch) -> None:
    """The helper runs in its own session so stopping the app does not kill it."""
    popen = MagicMock()
    monkeypatch.setattr(updater_mod.subprocess, "Popen", popen)

    updater_mod.launch_update_helper({"space": "owner/droid", "data_dir": "/tmp/x"})

    command = popen.call_args.args[0]
    assert command[1:3] == ["-m", "k3_droid.droid.update_helper"]
    assert "--data-dir" in command and popen.call_args.kwargs["start_new_session"] is True


def test_stale_beacon_from_old_version_does_not_count(tmp_path: Path, fast_helper: list[str]) -> None:
    """Regression: a beacon left by the previous version must not make a broken new version look healthy."""
    write_health_beacon(tmp_path)
    daemon = _FakeDaemon(tmp_path, {"old-sha"}, fast_helper)

    assert helper_mod.run_update(_args(tmp_path), daemon) is False  # type: ignore[arg-type]
    assert fast_helper == ["new-sha", "old-sha"]


def test_installed_revision_reads_pips_record_for_the_right_space(monkeypatch: pytest.MonkeyPatch) -> None:
    """The installed snapshot counts only when it came from the update Space."""
    from reachy_mini.apps.sources import app_update_checker
    from k3_droid.droid.updater import installed_revision

    info = app_update_checker.HfInstallInfo(space_id="Polkat/k3-droid", installed_sha="a" * 40)
    monkeypatch.setattr(app_update_checker, "get_hf_install_info", lambda app_name: info)
    assert installed_revision("k3_droid", "polkat/K3-droid") == "a" * 40
    assert installed_revision("k3_droid", "someone/else") is None

    monkeypatch.setattr(app_update_checker, "get_hf_install_info", lambda app_name: None)
    assert installed_revision("k3_droid", "Polkat/k3-droid") is None


def test_latest_revision_retries_without_a_broken_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Space is public: a rejected token falls back to an anonymous read, and a total failure says why."""
    seen: list[object] = []

    class _Api:
        def __init__(self, token: object = None) -> None:
            self.token = token

        def space_info(self, space: str) -> object:
            seen.append(self.token)
            if self.token is not False:
                raise OSError("401 Unauthorized")
            return type("Info", (), {"sha": "sha-9"})()

    monkeypatch.setattr(updater_mod, "HfApi", _Api)
    assert updater_mod.latest_revision("owner/space", "bad-token") == ("sha-9", "")
    assert seen == ["bad-token", False]

    class _DownApi(_Api):
        def space_info(self, space: str) -> object:
            raise OSError("Name or service not known")

    monkeypatch.setattr(updater_mod, "HfApi", _DownApi)
    assert updater_mod.latest_revision("owner/space", None) == (None, "OSError: Name or service not known")


def test_a_failed_rollback_still_leaves_the_droid_running(
    tmp_path: Path, fast_helper: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Offline at night: both downloads fail, but the droid is started on what is on disk instead of staying off."""

    def install(_space: str, revision: str, _token: str | None) -> None:
        raise OSError("Name or service not known")

    monkeypatch.setattr(helper_mod, "install_revision", install)
    daemon = _FakeDaemon(tmp_path, set(), ["old-sha"])
    daemon.running = False  # the overnight wake-up runs while the droid is off
    outcomes: list[str] = []

    assert helper_mod.run_update(_args(tmp_path, "0"), daemon, before_start=outcomes.append) is False  # type: ignore[arg-type]

    assert daemon.running and daemon.starts == 1 and outcomes == ["rolled_back"]


def test_before_start_reports_each_outcome(tmp_path: Path, fast_helper: list[str]) -> None:
    """The morning greeting learns whether the new version stayed or was rolled back."""
    outcomes: list[str] = []
    daemon = _FakeDaemon(tmp_path, {"old-sha"}, fast_helper)
    daemon.running = False

    helper_mod.run_update(_args(tmp_path, "0"), daemon, before_start=outcomes.append)  # type: ignore[arg-type]

    assert outcomes == ["updated", "rolled_back"]


def test_version_status_counts_newer_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    """The installed version is found in the Space's history; everything above it is newer."""
    from datetime import datetime, timezone

    def commit(sha: str, title: str, day: int) -> object:
        return type(
            "Commit",
            (),
            {"commit_id": sha, "title": title, "created_at": datetime(2026, 11, day, tzinfo=timezone.utc)},
        )()

    history = [
        commit("c3", "Morning wake-up", 29),
        commit("c2", "Emotions while speaking", 20),
        commit("c1", "Slim", 10),
    ]

    class _Api:
        def __init__(self, token: object = None) -> None:
            pass

        def list_repo_commits(self, space: str, repo_type: str) -> list[object]:
            return history

    monkeypatch.setattr(updater_mod, "HfApi", _Api)

    old = updater_mod.version_status("owner/space", "c1")
    assert old.latest == "c3" and old.newer == ["Morning wake-up", "Emotions while speaking"]
    assert old.installed_at is not None and old.installed_at.day == 10
    assert updater_mod.version_status("owner/space", "c3").newer == []
    assert updater_mod.version_status("owner/space", "").newer is None
