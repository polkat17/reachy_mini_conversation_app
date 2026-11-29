from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
from unittest.mock import MagicMock

import httpx
import pytest

from k3_droid.droid import wake as wake_mod
from k3_droid.droid.wake import (
    WakeSchedule,
    wake_app,
    next_wake,
    parse_clock,
    take_morning_flag,
    load_wake_schedule,
    save_wake_schedule,
)
from k3_droid.droid.context import build_droid_greeting
from k3_droid.tools.core_tools import ToolDependencies
from k3_droid.tools.wake_schedule import WakeSchedule as WakeScheduleTool


LONDON = ZoneInfo("Europe/London")


def test_parse_clock() -> None:
    """Times are 24-hour H:MM or HH:MM."""
    assert parse_clock("7:05") == (7, 5)
    assert parse_clock("23:59") == (23, 59)
    assert parse_clock("24:00") is None and parse_clock("soon") is None and parse_clock("") is None


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (datetime(2026, 11, 30, 6, 0, tzinfo=LONDON), datetime(2026, 11, 30, 7, 30, tzinfo=LONDON)),  # Mon early
        (datetime(2026, 11, 30, 8, 0, tzinfo=LONDON), datetime(2026, 12, 1, 7, 30, tzinfo=LONDON)),  # Mon late
        (datetime(2026, 12, 4, 23, 0, tzinfo=LONDON), datetime(2026, 12, 5, 9, 30, tzinfo=LONDON)),  # Fri night
        (datetime(2026, 12, 6, 10, 0, tzinfo=LONDON), datetime(2026, 12, 7, 7, 30, tzinfo=LONDON)),  # Sun late
    ],
)
def test_next_wake_uses_weekday_and_weekend_times(now: datetime, expected: datetime) -> None:
    """Monday to Friday use the weekday time, Saturday and Sunday the weekend time."""
    assert next_wake(WakeSchedule(), now) == expected


def test_next_wake_is_none_when_off() -> None:
    """A switched-off schedule never wakes."""
    assert next_wake(WakeSchedule(enabled=False), datetime(2026, 11, 30, 6, 0, tzinfo=LONDON)) is None


def test_schedule_round_trips_and_ignores_bad_values(tmp_path: Path) -> None:
    """Saved times come back; a hand-broken file falls back to the defaults."""
    save_wake_schedule(tmp_path, WakeSchedule(weekdays="06:45", weekends="10:00"))
    assert load_wake_schedule(tmp_path).weekdays == "06:45"
    (tmp_path / wake_mod.WAKE_FILENAME).write_text('{"weekdays": "nope", "enabled": "yes"}', encoding="utf-8")
    assert load_wake_schedule(tmp_path) == WakeSchedule()


def _client(app_state: str | None) -> tuple[httpx.Client, list[str]]:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.url.path == "/api/apps/current-app-status":
            if app_state is None:
                return httpx.Response(200, content=b"null", headers={"content-type": "application/json"})
            return httpx.Response(200, json={"info": {"name": "other"}, "state": app_state})
        return httpx.Response(200, json={"info": {"name": "k3_droid"}, "state": "starting"})

    return httpx.Client(base_url="http://daemon", transport=httpx.MockTransport(handler)), calls


@pytest.mark.parametrize("app_state", [None, "done", "error"])
def test_wake_app_starts_the_droid_when_nothing_runs(tmp_path: Path, app_state: str | None) -> None:
    """With no app running the droid is started and told it is a morning wake-up."""
    client, calls = _client(app_state)

    assert wake_app(client, "k3_droid", tmp_path)

    assert "POST /api/apps/start-app/k3_droid/no-evict" in calls
    assert take_morning_flag(tmp_path) and not take_morning_flag(tmp_path)


def test_wake_app_leaves_a_running_app_alone(tmp_path: Path) -> None:
    """If the owner started something else, the morning wake-up does nothing."""
    client, calls = _client("running")

    assert not wake_app(client, "k3_droid", tmp_path)

    assert calls == ["GET /api/apps/current-app-status"]
    assert not take_morning_flag(tmp_path)


def test_morning_greeting_is_used_once(tmp_path: Path) -> None:
    """A scheduled start opens with good morning; the next start is an ordinary power-up."""
    data_dir = tmp_path / "droid"
    data_dir.mkdir()
    (data_dir / wake_mod.MORNING_FLAG_FILENAME).touch()

    assert "Morning wake-up" in build_droid_greeting(tmp_path)
    assert "You just powered up" in build_droid_greeting(tmp_path)


@pytest.mark.asyncio
async def test_wake_schedule_tool_reads_and_changes_times(tmp_path: Path) -> None:
    """The droid can tell and change its wake-up times by voice."""
    deps = ToolDependencies(reachy_mini=MagicMock(), movement_manager=MagicMock(), droid=MagicMock(data_dir=tmp_path))
    tool = WakeScheduleTool()

    assert (await tool(deps))["schedule"] == "weekdays 07:30, weekends 09:30 (Europe/London)"
    assert (await tool(deps, weekdays="6:45"))["schedule"].startswith("weekdays 06:45")
    assert "error" in await tool(deps, weekends="noon")
    assert (await tool(deps, enabled=False))["schedule"] == "off"
