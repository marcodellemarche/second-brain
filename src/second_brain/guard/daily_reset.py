"""A fresh conversation every morning, on the owner's first message after the reset hour.

Hermes loads memory and the soul when a conversation starts and no longer rotates gateway
conversations on a timer, so a chat left open grows for weeks and never sees what was learned.
The reset goes through the gateway's own `/new` path, the same one a typed `/new` takes.
"""

from __future__ import annotations

import dataclasses
import logging
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

log = logging.getLogger("brain_guard")


def last_boundary(now: datetime, hour: int) -> datetime:
    """The most recent moment the clock passed `hour`, in `now`'s timezone."""
    today = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    return today if now >= today else today - timedelta(days=1)


def crossed(last: datetime | None, now: datetime, hour: int) -> bool:
    """True when a reset boundary lies between the previous message and this one."""
    if last is None:
        return False
    return last < last_boundary(now, hour) <= now


class DailyReset:
    def __init__(self, hour: int, timezone: str, owners: tuple[str, ...]) -> None:
        self.hour = hour
        self.zone = ZoneInfo(timezone)
        self.owners = frozenset(owners)
        self._last: dict[str, datetime] = {}

    async def __call__(self, event: Any = None, gateway: Any = None, **_kwargs: Any) -> None:
        """Never raises and never changes the message: a failed reset only means no reset."""
        try:
            await self._maybe_reset(event, gateway)
        except Exception:  # noqa: BLE001 - dispatch must go on whatever happens here
            log.exception("daily reset failed")

    async def _maybe_reset(self, event: Any, gateway: Any) -> None:
        source = getattr(event, "source", None)
        if source is None or gateway is None or str(getattr(source, "user_id", "")) not in self.owners:
            return
        # A group or thread conversation is shared: the owner's morning must not wipe it for others.
        if getattr(source, "chat_type", "dm") != "dm":
            return
        text = getattr(event, "text", "")
        if isinstance(text, str) and text.lstrip().startswith("/"):
            return
        key = gateway._session_key_for_source(source)
        now = datetime.now(self.zone)
        last = self._last.get(key) or _entry_time(gateway, key, self.zone)
        if crossed(last, now, self.hour) and not gateway._is_session_running(key):
            await gateway._handle_reset_command(dataclasses.replace(event, text=""))
            log.info("daily reset of %s", key)
        self._last[key] = now


def _entry_time(gateway: Any, key: str, zone: ZoneInfo) -> datetime | None:
    """After a restart the guard has no clock of its own: the store's last update stands in."""
    entry = getattr(getattr(gateway, "session_store", None), "_entries", {}).get(key)
    updated = getattr(entry, "updated_at", None)
    if not isinstance(updated, datetime):
        return None
    # Hermes stamps the store with a naive local time, which astimezone reads as the host's zone.
    return updated.astimezone(zone)
