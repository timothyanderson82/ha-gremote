"""Setup, the gate cover, buttons and sensors."""

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.button import SERVICE_PRESS
from homeassistant.components.cover import (
    DOMAIN as COVER_DOMAIN,
    SERVICE_CLOSE_COVER,
    SERVICE_OPEN_COVER,
    CoverState,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID, STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.gremote.api import (
    DeviceOfflineError,
    GRemoteError,
    InvalidCredentialsError,
)

from .conftest import CLOSED, KEEP_OPEN, OPEN, RUNNING

GATE = "cover.gate"


async def _states(hass: HomeAssistant, client: AsyncMock, states: list[int]) -> None:
    client.io_states.return_value = list(states)
    await hass.config_entries.async_entries("gremote")[0].runtime_data.async_refresh()
    await hass.async_block_till_done()


async def _cover(hass: HomeAssistant, service: str) -> None:
    await hass.services.async_call(COVER_DOMAIN, service, {ATTR_ENTITY_ID: GATE}, blocking=True)


async def test_entities(hass: HomeAssistant, setup_integration: MockConfigEntry) -> None:
    assert setup_integration.state is ConfigEntryState.LOADED
    assert hass.states.get(GATE).state == CoverState.CLOSED
    assert hass.states.get(GATE).attributes["device_class"] == "gate"
    assert hass.states.get("button.gate_pedestrian")
    assert hass.states.get("button.gate_keep_open")
    assert not hass.states.get("button.gate_open")  # the cover runs output 1
    assert hass.states.get("binary_sensor.gate_keep_open_output").state == STATE_OFF
    assert hass.states.get("binary_sensor.gate_connectivity").state == STATE_ON
    assert hass.states.get("sensor.gate_voltage").state == "27.4"
    assert hass.states.get("sensor.gate_call_tokens_remaining").state == "40"


@pytest.mark.parametrize(
    ("states", "service", "pulsed"),
    [
        (None, SERVICE_OPEN_COVER, True),
        (None, SERVICE_CLOSE_COVER, False),
        (OPEN, SERVICE_CLOSE_COVER, True),
        (OPEN, SERVICE_OPEN_COVER, False),
    ],
)
async def test_cover_only_pulses_when_needed(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    client: AsyncMock,
    states: list[int] | None,
    service: str,
    pulsed: bool,
) -> None:
    if states:
        await _states(hass, client, states)
    await _cover(hass, service)
    if pulsed:
        client.trigger.assert_awaited_once_with(1)
    else:
        client.trigger.assert_not_awaited()


async def _tick(
    hass: HomeAssistant, client: AsyncMock, freezer: FrozenDateTimeFactory, states: list[int]
) -> None:
    """Let the next fast poll happen and see ``states``."""
    client.io_states.return_value = list(states)
    freezer.tick(timedelta(seconds=2))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def test_close_while_opening_is_queued(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    client: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Pulling out of the driveway: close is pressed before the gate is fully open."""
    await _states(hass, client, RUNNING)
    assert hass.states.get(GATE).state == CoverState.OPENING
    await _cover(hass, SERVICE_CLOSE_COVER)  # returns at once, without error
    client.trigger.assert_not_awaited()  # a pulse now would stop the gate

    await _tick(hass, client, freezer, RUNNING)
    client.trigger.assert_not_awaited()
    await _tick(hass, client, freezer, OPEN)
    client.trigger.assert_awaited_once_with(1)


async def test_open_while_opening_does_nothing(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    client: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _states(hass, client, RUNNING)
    await _cover(hass, SERVICE_OPEN_COVER)  # already on its way
    await _tick(hass, client, freezer, OPEN)
    client.trigger.assert_not_awaited()


async def test_latest_request_wins(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    client: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _states(hass, client, RUNNING)  # opening
    await _cover(hass, SERVICE_CLOSE_COVER)
    await _cover(hass, SERVICE_OPEN_COVER)  # changed my mind
    await _tick(hass, client, freezer, OPEN)
    client.trigger.assert_not_awaited()


async def test_queued_request_gives_up(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    client: AsyncMock,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _states(hass, client, RUNNING)
    await _cover(hass, SERVICE_CLOSE_COVER)
    for _ in range(35):  # 70 s, still moving
        await _tick(hass, client, freezer, RUNNING)
    await _tick(hass, client, freezer, OPEN)
    client.trigger.assert_not_awaited()
    assert "still moving after 60 s" in caplog.text


async def test_decides_on_live_state(
    hass: HomeAssistant, setup_integration: MockConfigEntry, client: AsyncMock
) -> None:
    """The gate opened by a remote since the last poll: close must still pulse."""
    assert hass.states.get(GATE).state == CoverState.CLOSED
    client.io_states.return_value = list(OPEN)  # not polled yet
    await _cover(hass, SERVICE_CLOSE_COVER)
    client.trigger.assert_awaited_once_with(1)


async def test_direction_from_last_resting_state(
    hass: HomeAssistant, setup_integration: MockConfigEntry, client: AsyncMock
) -> None:
    """The sequence recorded on the real gate: one running code both ways."""
    seen = []
    for states in (CLOSED, RUNNING, OPEN, RUNNING, CLOSED):
        await _states(hass, client, states)
        seen.append(hass.states.get(GATE).state)
    assert seen == ["closed", "opening", "open", "closing", "closed"]


async def test_running_after_startup_is_unknown(
    hass: HomeAssistant, config_entry: MockConfigEntry, client: AsyncMock
) -> None:
    """Moving when HA starts: the direction cannot be known yet."""
    client.io_states.return_value = list(RUNNING)
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(GATE).state == "unknown"


async def test_trigger_polls_fast_then_settles(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    client: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = setup_integration.runtime_data
    await _cover(hass, SERVICE_OPEN_COVER)
    assert coordinator.update_interval == timedelta(seconds=2)
    client.io_states.return_value = list(OPEN)
    freezer.tick(timedelta(seconds=4))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get(GATE).state == CoverState.OPEN
    freezer.tick(timedelta(seconds=90))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert coordinator.update_interval == timedelta(seconds=30)


async def test_button_and_output_state(
    hass: HomeAssistant, setup_integration: MockConfigEntry, client: AsyncMock
) -> None:
    await hass.services.async_call(
        "button", SERVICE_PRESS, {ATTR_ENTITY_ID: "button.gate_pedestrian"}, blocking=True
    )
    client.trigger.assert_awaited_once_with(2)
    await _states(hass, client, KEEP_OPEN)
    assert hass.states.get("binary_sensor.gate_keep_open_output").state == STATE_ON


async def test_trigger_failure_is_reported(
    hass: HomeAssistant, setup_integration: MockConfigEntry, client: AsyncMock
) -> None:
    client.trigger.side_effect = GRemoteError("boom")
    with pytest.raises(HomeAssistantError, match="Could not reach the gate"):
        await _cover(hass, SERVICE_OPEN_COVER)


async def test_offline(
    hass: HomeAssistant, setup_integration: MockConfigEntry, client: AsyncMock
) -> None:
    client.io_states.side_effect = DeviceOfflineError("Device is Offline")
    await setup_integration.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(GATE).state == STATE_UNAVAILABLE
    assert hass.states.get("button.gate_pedestrian").state == STATE_UNAVAILABLE
    assert hass.states.get("binary_sensor.gate_connectivity").state == STATE_OFF


async def test_cannot_connect_retries(
    hass: HomeAssistant, config_entry: MockConfigEntry, client: AsyncMock
) -> None:
    client.io_states.side_effect = GRemoteError("down")
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_bad_token_starts_reauth(
    hass: HomeAssistant, config_entry: MockConfigEntry, client: AsyncMock
) -> None:
    client.status.side_effect = InvalidCredentialsError("nope")
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert [f["context"]["source"] for f in flows] == ["reauth"]
