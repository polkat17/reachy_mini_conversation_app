import asyncio
import logging
from typing import TYPE_CHECKING, Any

from k3_droid.tools.core_tools import Tool, ToolDependencies


if TYPE_CHECKING:
    from k3_droid.droid.runtime import DroidRuntime


logger = logging.getLogger(__name__)


class SoftwareVersion(Tool):
    """Check the droid's own software version, and install the newest one on request."""

    name = "software_version"
    description = (
        "Check your own software version: when it was published, whether a newer version exists, and what the "
        "newer versions changed. Use it when your owner asks about your version or updates. Set install to true "
        "only when your owner clearly asks you to update now: you restart for about a minute, and if the new version "
        "fails its self-check the previous one is put back."
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "install": {"type": "boolean", "description": "Install the newest version now (restarts you)."},
        },
        "required": [],
    }

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> dict[str, Any]:
        """Return the version report, or start the update."""
        droid: "DroidRuntime | None" = deps.droid
        if droid is None:
            return {"error": "the software version is only available in the droid profile"}
        logger.info("Tool call: software_version install=%s", kwargs.get("install"))
        if kwargs.get("install") is True:
            return {"status": await asyncio.to_thread(droid.check_for_update)}
        return await asyncio.to_thread(droid.version_info)
