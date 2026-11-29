"""Morning wake-up: start the droid at a set time on weekdays and another on weekends.

While the app runs, nothing here does any work. When the app stops (the owner said goodnight, or it was stopped from
the dashboard), it launches this module as a small detached process, the same way updates run. The process sleeps
until the next wake time, then asks the daemon to start the droid unless another app is already running. Starting
the app wakes the robot from its sleep pose, and a flag file makes the droid open with a good-morning greeting.

Before starting, it checks the update Space: a newer version is installed while the droid is still off, then must
report a healthy boot within five minutes or the previous version is reinstalled (``update_helper``). The flag tells
the morning greeting how that went.
"""

import os
import sys
import json
import time
import signal
import logging
import argparse
import subprocess
from pathlib import Path
from datetime import tzinfo, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from dataclasses import asdict, dataclass

import httpx

from k3_droid.droid.updater import latest_revision, load_update_state, installed_revision
from k3_droid.droid.update_helper import Daemon, run_update


logger = logging.getLogger(__name__)

WAKE_FILENAME = "wake.json"
PID_FILENAME = "wake.pid"
MORNING_FLAG_FILENAME = "morning_wake"
_ACTIVE_APP_STATES = ("starting", "running", "stopping")
_MODULE = "k3_droid.droid.wake"


@dataclass
class WakeSchedule:
    """When the droid wakes up by itself, in the owner's time zone."""

    enabled: bool = True
    weekdays: str = "07:30"
    weekends: str = "09:30"
    timezone: str = "Europe/London"
    update_overnight: bool = True

    def describe(self) -> str:
        """Return a one-line summary for the control page and the tool."""
        if not self.enabled:
            return "off"
        return f"weekdays {self.weekdays}, weekends {self.weekends} ({self.timezone})"


def parse_clock(text: str) -> tuple[int, int] | None:
    """Parse "7:30" or "07:30" into (hour, minute); anything else is None."""
    try:
        hour, minute = (int(part) for part in str(text).strip().split(":"))
    except ValueError:
        return None
    return (hour, minute) if 0 <= hour <= 23 and 0 <= minute <= 59 else None


def load_wake_schedule(data_dir: Path) -> WakeSchedule:
    """Read ``wake.json``; missing or broken values fall back to the defaults."""
    schedule = WakeSchedule()
    try:
        raw = json.loads((data_dir / WAKE_FILENAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return schedule
    if not isinstance(raw, dict):
        return schedule
    for key in ("enabled", "update_overnight"):
        if isinstance(raw.get(key), bool):
            setattr(schedule, key, raw[key])
    for key in ("weekdays", "weekends"):
        clock = parse_clock(raw.get(key, ""))
        if clock is not None:
            setattr(schedule, key, f"{clock[0]:02d}:{clock[1]:02d}")
    if isinstance(raw.get("timezone"), str) and raw["timezone"].strip():
        schedule.timezone = raw["timezone"].strip()
    return schedule


def save_wake_schedule(data_dir: Path, schedule: WakeSchedule) -> None:
    """Write ``wake.json``."""
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / WAKE_FILENAME).write_text(json.dumps(asdict(schedule)), encoding="utf-8")


def schedule_zone(schedule: WakeSchedule) -> tzinfo | None:
    """Return the schedule's time zone, or None (the robot's local time) when it is unknown."""
    try:
        return ZoneInfo(schedule.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        logger.warning("Unknown time zone %r; using the robot's local time", schedule.timezone)
        return None


def next_wake(schedule: WakeSchedule, now: datetime) -> datetime | None:
    """Return the first wake time strictly after ``now`` (an aware datetime in the schedule's zone), or None."""
    if not schedule.enabled:
        return None
    for days_ahead in range(8):
        day = now + timedelta(days=days_ahead)
        clock = parse_clock(schedule.weekends if day.weekday() >= 5 else schedule.weekdays)
        if clock is None:
            continue
        candidate = day.replace(hour=clock[0], minute=clock[1], second=0, microsecond=0)
        if candidate > now:
            return candidate
    return None


def set_morning_flag(data_dir: Path, update_outcome: str = "") -> None:
    """Mark the next start as a morning wake-up; ``update_outcome`` is "", "updated" or "rolled_back"."""
    (data_dir / MORNING_FLAG_FILENAME).write_text(update_outcome, encoding="utf-8")


def take_morning_flag(data_dir: Path) -> str | None:
    """Return how the overnight update went if this start is a morning wake-up (else None), clearing the flag."""
    flag = data_dir / MORNING_FLAG_FILENAME
    try:
        outcome = flag.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    flag.unlink(missing_ok=True)
    return outcome


def stop_wake_scheduler(data_dir: Path) -> None:
    """Stop a waiting wake-up process, if one is running (the app is up, so it has nothing to do)."""
    pid_file = data_dir / PID_FILENAME
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="replace")
    except (OSError, ValueError):
        pid_file.unlink(missing_ok=True)
        return
    if _MODULE in cmdline:  # never signal a recycled pid that now belongs to something else
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    pid_file.unlink(missing_ok=True)


def launch_wake_scheduler(app: str, daemon_url: str, data_dir: Path, space: str = "") -> None:
    """Start the wake-up process detached from this one, so it outlives the app."""
    stop_wake_scheduler(data_dir)
    command = [sys.executable, "-m", _MODULE, "--app", app, "--daemon-url", daemon_url, "--data-dir", str(data_dir)]
    if space:
        command += ["--space", space]
    logger.info("Launching the morning wake-up process: %s", " ".join(command))
    subprocess.Popen(command, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _another_app_is_running(client: httpx.Client) -> bool:
    response = client.get("/api/apps/current-app-status")
    response.raise_for_status()
    status = response.json() if response.content.strip() else None  # null (or nothing) when no app runs
    return isinstance(status, dict) and status.get("state") in _ACTIVE_APP_STATES


def wake_app(client: httpx.Client, app: str, data_dir: Path) -> bool:
    """Start ``app`` for the morning unless an app is already running; returns whether it was started."""
    if _another_app_is_running(client):
        logger.info("An app is already running; nothing to wake")
        return False
    set_morning_flag(data_dir)
    response = client.post(f"/api/apps/start-app/{app}/no-evict")
    if response.status_code in (404, 405):  # an older daemon without the no-evict route
        response = client.post(f"/api/apps/start-app/{app}")
    response.raise_for_status()
    logger.info("Started %s for the morning", app)
    return True


def update_overnight(app: str, daemon_url: str, data_dir: Path, space: str) -> bool:
    """Install the Space's newer version, if any, and start the droid on it; returns whether the droid was started.

    The new version must report a healthy boot or the previous one is put back, and the droid is always left running.
    """
    latest, error = latest_revision(space, None)
    if latest is None:
        logger.warning("Could not check %s for an update: %s", space, error)
        return False
    installed = installed_revision(app, space) or load_update_state(data_dir).installed_revision
    if installed and latest == installed:
        logger.info("Already on the latest version %s", latest[:8])
        return False
    logger.info("Updating %s from %s to %s before the morning wake-up", app, installed[:8] or "unknown", latest[:8])
    args = argparse.Namespace(
        space=space,
        revision=latest,
        previous=installed,
        app=app,
        data_dir=str(data_dir),
        hf_token="",
        ntfy_server="",
        ntfy_topic="",
        boot_dormant="0",
    )
    run_update(args, Daemon(daemon_url), before_start=lambda outcome: set_morning_flag(data_dir, outcome))
    return True


def run(app: str, daemon_url: str, data_dir: Path, space: str = "") -> None:
    """Sleep until the next wake time, then start the droid (retrying for a few minutes if the daemon is busy)."""
    schedule = load_wake_schedule(data_dir)
    zone = schedule_zone(schedule)
    target = next_wake(schedule, datetime.now(zone).astimezone(zone))
    if target is None:
        logger.info("Morning wake-up is off")
        return
    logger.info("Waking %s at %s", app, target.isoformat())
    # Short sleeps keep the target right across clock corrections and daylight-saving changes.
    while (remaining := (target - datetime.now(target.tzinfo)).total_seconds()) > 0:
        time.sleep(min(60.0, remaining))
    client = httpx.Client(base_url=daemon_url, timeout=30.0)
    for _attempt in range(10):
        try:
            if _another_app_is_running(client):
                logger.info("An app is already running; nothing to wake")
                return
            if space and schedule.update_overnight and update_overnight(app, daemon_url, data_dir, space):
                return
            wake_app(client, app, data_dir)
            return
        except httpx.HTTPError as e:
            logger.warning("Could not start %s yet: %s", app, e)
            time.sleep(60.0)


def main() -> None:
    """Parse arguments and wait for one morning wake-up."""
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("app", "daemon-url", "data-dir"):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--space", default="")
    args = parser.parse_args()
    data_dir = Path(args.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=str(data_dir / "wake.log"), level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    (data_dir / PID_FILENAME).write_text(str(os.getpid()), encoding="utf-8")
    try:
        run(args.app, args.daemon_url, data_dir, args.space)
    finally:
        pid_file = data_dir / PID_FILENAME
        try:
            if pid_file.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_file.unlink()
        except OSError:
            pass


if __name__ == "__main__":
    main()
