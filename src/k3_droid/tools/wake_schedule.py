import logging
from typing import TYPE_CHECKING, Any

from k3_droid.droid.wake import parse_clock, load_wake_schedule, save_wake_schedule
from k3_droid.tools.core_tools import Tool, ToolDependencies


if TYPE_CHECKING:
    from k3_droid.droid.runtime import DroidRuntime


logger = logging.getLogger(__name__)


class WakeSchedule(Tool):
    """Read or change when the droid wakes up by itself in the morning."""

    name = "wake_schedule"
    description = (
        "Read or change your morning wake-up: after you are switched off for the night you start by yourself at "
        "these times. Call it with no arguments to read the schedule. Times are 24-hour HH:MM in your owner's time "
        "zone; weekdays are Monday to Friday. Set enabled to false to stop waking up by yourself."
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "weekdays": {"type": "string", "description": "Wake-up time Monday to Friday, e.g. 07:00."},
            "weekends": {"type": "string", "description": "Wake-up time on Saturday and Sunday, e.g. 09:30."},
            "enabled": {"type": "boolean", "description": "Whether to wake up by yourself at all."},
        },
        "required": [],
    }

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> dict[str, Any]:
        """Apply the given changes and return the schedule."""
        droid: "DroidRuntime | None" = deps.droid
        if droid is None:
            return {"error": "the wake-up schedule is only available in the droid profile"}
        logger.info("Tool call: wake_schedule %s", kwargs)
        schedule = load_wake_schedule(droid.data_dir)
        for key in ("weekdays", "weekends"):
            if kwargs.get(key):
                clock = parse_clock(str(kwargs[key]))
                if clock is None:
                    return {"error": f"{key} must be a time like 07:30"}
                setattr(schedule, key, f"{clock[0]:02d}:{clock[1]:02d}")
        if isinstance(kwargs.get("enabled"), bool):
            schedule.enabled = kwargs["enabled"]
        save_wake_schedule(droid.data_dir, schedule)
        return {"schedule": schedule.describe()}
