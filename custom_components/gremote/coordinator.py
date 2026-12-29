"""Polls G-Web for a module's live IO states and its diagnostics."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    DeviceOfflineError,
    GRemoteClient,
    GRemoteError,
    InvalidCredentialsError,
    Status,
    gate_state,
)
from .const import (
    DOMAIN,
    FAST_POLL_DURATION,
    FAST_POLL_INTERVAL,
    POLL_INTERVAL,
    QUEUE_TIMEOUT,
    STATUS_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)

MOVING = ("opening", "closing", "running")
# The moving state that already heads for each resting state
HEADING_FOR = {"open": "opening", "closed": "closing"}

type GRemoteConfigEntry = ConfigEntry[GRemoteCoordinator]


@dataclass
class GRemoteData:
    """What the entities read."""

    status: Status
    states: list[int]  # empty while the module is offline
    online: bool
    gate_state: str | None = None


class GRemoteCoordinator(DataUpdateCoordinator[GRemoteData]):
    """One coordinator per module."""

    config_entry: GRemoteConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: GRemoteConfigEntry, client: GRemoteClient
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=POLL_INTERVAL,
        )
        self.client = client
        self._status: Status | None = None
        self._status_at = dt_util.utcnow()
        self._fast_until = dt_util.utcnow()
        self._last_stopped: str | None = None  # "open" or "closed"
        self._queued: asyncio.Task[None] | None = None

    async def _fetch_status(self) -> Status:
        try:
            status = await self.client.status()
        except InvalidCredentialsError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        self._status, self._status_at = status, dt_util.utcnow()
        return status

    async def _async_update_data(self) -> GRemoteData:
        now = dt_util.utcnow()
        try:
            if self._status is None:
                status = await self._fetch_status()
            elif now - self._status_at >= STATUS_INTERVAL:
                try:
                    status = await self._fetch_status()
                except GRemoteError as err:
                    # Diagnostics can wait; keep the gate state live
                    _LOGGER.debug("Keeping old diagnostics: %s", err)
                    status = self._status
            else:
                status = self._status
            try:
                states, online = await self.client.io_states(), True
            except DeviceOfflineError:
                states, online = [], False
        except GRemoteError as err:
            raise UpdateFailed(str(err)) from err

        if now >= self._fast_until:
            self.update_interval = POLL_INTERVAL
        return GRemoteData(
            status=status,
            states=states,
            online=online,
            gate_state=self._direction(gate_state(states, status.feedback_io)),
        )

    def _direction(self, state: str | None) -> str | None:
        """Tell opening from closing.

        The module reports one "running" code whichever way the gate moves, so
        the direction comes from where the gate last stood still.
        """
        if state in ("open", "closed"):
            self._last_stopped = state
        elif state == "running":
            return {"closed": "opening", "open": "closing"}.get(self._last_stopped, state)
        return state

    def _watch(self) -> None:
        """Poll quickly for a while."""
        self._fast_until = dt_util.utcnow() + FAST_POLL_DURATION
        self.update_interval = FAST_POLL_INTERVAL

    async def async_trigger(self, io_number: int) -> None:
        """Pulse an output, then watch closely while the gate moves."""
        await self.client.trigger(io_number)
        self._watch()
        await self.async_request_refresh()

    async def async_move_gate(self, target: str, io_number: int) -> None:
        """Get the gate to ``target`` ("open" or "closed").

        A pulse moves the gate the other way when it stands still, but stops it
        mid-travel. So a request made while the gate still runs the other way
        is queued and sent once it stops. The call returns straight away.
        """
        if self._queued is not None:
            self._queued.cancel()  # the latest request wins
            self._queued = None
        # Decide on the live state: the last poll can be 30 s old
        self._watch()
        await self.async_refresh()
        state = self.data.gate_state
        if state in (target, HEADING_FOR[target]):
            return
        if state in MOVING:
            _LOGGER.debug("Gate is %s; queueing a pulse to get it %s", state, target)
            self._queued = self.config_entry.async_create_background_task(
                self.hass, self._pulse_once_stopped(target, io_number), f"{DOMAIN} queued {target}"
            )
            return
        await self.async_trigger(io_number)

    async def _pulse_once_stopped(self, target: str, io_number: int) -> None:
        try:
            async with asyncio.timeout(QUEUE_TIMEOUT.total_seconds()):
                while self.data.gate_state in MOVING:
                    self._watch()
                    await self._next_update()
        except TimeoutError:
            _LOGGER.warning(
                "Dropped the queued request to get the gate %s: it was still moving after %s s",
                target,
                int(QUEUE_TIMEOUT.total_seconds()),
            )
            return
        finally:
            if self._queued is asyncio.current_task():
                self._queued = None
        if not self.data.online or self.data.gate_state == target:
            return
        try:
            await self.async_trigger(io_number)
        except GRemoteError as err:
            _LOGGER.error("Could not send the queued request to get the gate %s: %s", target, err)

    async def _next_update(self) -> None:
        """Wait for the next poll's result."""
        updated = self.hass.loop.create_future()

        def _updated() -> None:
            if not updated.done():
                updated.set_result(None)

        remove = self.async_add_listener(_updated)
        try:
            await updated
        finally:
            remove()
