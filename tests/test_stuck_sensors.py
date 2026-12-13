"""Stuck motion / occupancy sensors (2026-12-13): "on" for over an hour with nobody home kept Away from arming."""

from typing import Any
from datetime import timedelta

import pytest
from freezegun.api import FrozenDateTimeFactory

from tests.helpers import (
    advance_time,
    assert_alarm_state,
    setup_house_modes_entry,
    patch_house_modes_integration_dependencies,
)
from tests.factories import AreaFactory, SensorFactory

ALARM = "alarm_control_panel.test_area_1"
MOTION = "binary_sensor.front_entry_motion"


async def _setup(hass, **motion):
    area = AreaFactory.create_area(area_id="area_1", modes=["armed_away"], armed_away_exit_time=0,
                                   armed_away_entry_time=0, armed_away_enabled=True)
    sensor = SensorFactory.create_motion_sensor(entity_id=MOTION, area="area_1", modes=["armed_away"],
                                                use_exit_delay=False, use_entry_delay=False)
    sensor.update(motion)
    storage, entry = setup_house_modes_entry(hass, areas=[area], sensors=[sensor], entry_id="stuck")
    return storage, entry


async def _arm(hass):
    await hass.services.async_call("house_modes", "arm", {"entity_id": ALARM, "code": "1234", "mode": "away"},
                                   blocking=True)
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_stuck_motion_does_not_block_arming(
    hass: Any, enable_custom_integrations: Any, freezer: FrozenDateTimeFactory
) -> None:
    """On for 5 min without a change: arms without it, says so, and watches it again from its next change."""
    storage, entry = await _setup(hass)
    stuck = []
    hass.bus.async_listen("house_modes_stuck_sensor", lambda e: stuck.append(e.data))
    with patch_house_modes_integration_dependencies(storage):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        hass.states.async_set(MOTION, "on", {"friendly_name": "Front Entry Motion"})
        freezer.tick(timedelta(minutes=5))
        await _arm(hass)
        assert_alarm_state(hass, ALARM, "armed_away")
        assert len(stuck) == 1 and stuck[0]["names"] == ["Front Entry Motion"] and stuck[0]["minutes"] == [5]
        # it resets, then real motion: the alarm goes off
        hass.states.async_set(MOTION, "off", {"friendly_name": "Front Entry Motion"})
        await hass.async_block_till_done()
        hass.states.async_set(MOTION, "on", {"friendly_name": "Front Entry Motion"})
        await hass.async_block_till_done()
        await advance_time(hass, 2)
        assert_alarm_state(hass, ALARM, "triggered")


@pytest.mark.asyncio
async def test_recent_motion_still_blocks(
    hass: Any, enable_custom_integrations: Any, freezer: FrozenDateTimeFactory
) -> None:
    """On for 2 min (someone moving): arming is refused, as before."""
    storage, entry = await _setup(hass)
    failed = []
    hass.bus.async_listen("house_modes_failed_to_arm", lambda e: failed.append(e.data))
    with patch_house_modes_integration_dependencies(storage):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        hass.states.async_set(MOTION, "on")
        freezer.tick(timedelta(minutes=2))
        await _arm(hass)
        assert_alarm_state(hass, ALARM, "disarmed")
        assert failed and failed[0]["sensors"] == [MOTION]


@pytest.mark.asyncio
async def test_stuck_time_per_zone_and_off(
    hass: Any, enable_custom_integrations: Any, freezer: FrozenDateTimeFactory
) -> None:
    """A zone's own stuck time wins; 0 turns it off (the sensor blocks however long it is on)."""
    storage, entry = await _setup(hass, stuck_after=0)
    with patch_house_modes_integration_dependencies(storage):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        hass.states.async_set(MOTION, "on")
        freezer.tick(timedelta(minutes=90))
        await _arm(hass)
        assert_alarm_state(hass, ALARM, "disarmed")
