"""Morning wake-up: start the droid at a set time on weekdays and another on weekends.

While the app runs, nothing here does any work. When the app stops (the owner said goodnight, or it was stopped from
the dashboard), it launches this module as a small detached process, the same way updates run. The process sleeps
until the next wake time, then asks the daemon to start the droid unless another app is already running. Starting
the app wakes the robot from its sleep pose, and a flag file makes the droid open with a good-morning greeting.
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
    if isinstance(raw.get("enabled"), bool):
        schedule.enabled = raw["enabled"]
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


def take_morning_flag(data_dir: Path) -> bool:
    """Return whether this start is a scheduled morning wake-up, clearing the flag."""
    flag = data_dir / MORNING_FLAG_FILENAME
    if not flag.exists():
        return False
    flag.unlink(missing_ok=True)
    return True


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


def launch_wake_scheduler(app: str, daemon_url: str, data_dir: Path) -> None:
    """Start the wake-up process detached from this one, so it outlives the app."""
    stop_wake_scheduler(data_dir)
    command = [sys.executable, "-m", _MODULE, "--app", app, "--daemon-url", daemon_url, "--data-dir", str(data_dir)]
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
    (data_dir / MORNING_FLAG_FILENAME).touch()
    response = client.post(f"/api/apps/start-app/{app}/no-evict")
    if response.status_code in (404, 405):  # an older daemon without the no-evict route
        response = client.post(f"/api/apps/start-app/{app}")
    response.raise_for_status()
    logger.info("Started %s for the morning", app)
    return True


def run(app: str, daemon_url: str, data_dir: Path) -> None:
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
    args = parser.parse_args()
    data_dir = Path(args.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=str(data_dir / "wake.log"), level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    (data_dir / PID_FILENAME).write_text(str(os.getpid()), encoding="utf-8")
    try:
        run(args.app, args.daemon_url, data_dir)
    finally:
        pid_file = data_dir / PID_FILENAME
        try:
            if pid_file.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_file.unlink()
        except OSError:
            pass


if __name__ == "__main__":
    main()
