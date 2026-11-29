"""Entry delay per arm mode (2026-11-29): e.g. the garage door 120 s at home, 60 s away."""

from types import SimpleNamespace

import attr

from custom_components.house_modes import yaml_io
from custom_components.house_modes.store import SensorEntry
from custom_components.house_modes.sensors import SensorHandler

DOOR = "cover.gdo2_garage_door"


def _delay(cfg: dict, arm_mode: str):
    me = SimpleNamespace(_config={DOOR: {"use_entry_delay": True, **cfg}})
    return SensorHandler.get_entry_delay_for_trigger(me, {DOOR: "open"}, "a1", arm_mode)


def test_per_mode_wins_then_sensor_then_area():
    """The mode's value, then the zone's override, then the partition (None)."""
    cfg = {"entry_delay": 45, "entry_delay_modes": {"armed_home": 120, "armed_night": 120}}
    assert _delay(cfg, "armed_home") == 120
    assert _delay(cfg, "armed_night") == 120
    assert _delay(cfg, "armed_away") == 45  # no per-mode value: the sensor's override
    assert _delay({"entry_delay_modes": {"armed_home": 120}}, "armed_away") is None  # the area's entry time
    assert _delay({"entry_delay_modes": None}, "armed_home") is None  # older storage / cleared


def test_per_mode_zero_and_no_entry_delay():
    """0 is instant; a zone without entry delay stays instant."""
    assert _delay({"entry_delay_modes": {"armed_away": 0}}, "armed_away") == 0  # instant in Away
    assert _delay({"use_entry_delay": False, "entry_delay_modes": {"armed_home": 120}}, "armed_home") == 0


def test_stored_and_validated():
    """Old zones get {}; the schema coerces numbers and refuses bad modes or values."""
    old = SensorEntry(entity_id=DOOR)  # a sensor saved before this field existed
    assert old.entry_delay_modes == {}
    new = attr.evolve(old, entry_delay_modes={"armed_home": 120})
    assert attr.asdict(new)["entry_delay_modes"] == {"armed_home": 120}
    import voluptuous as vol  # noqa: PLC0415

    schema = vol.Schema(yaml_io.SENSOR_FIELDS_SCHEMA)
    assert schema({"entry_delay_modes": {"armed_home": "120"}}) == {"entry_delay_modes": {"armed_home": 120}}
    for bad in ({"disarmed": 10}, {"armed_home": -1}):
        try:
            schema({"entry_delay_modes": bad})
        except vol.Invalid:
            continue
        raise AssertionError(bad)


async def test_alarm_uses_the_per_mode_delay(hass, enable_custom_integrations):
    """Armed away with an area entry time of 30 s: the door's Away value (5 s) is used."""
    import pytest  # noqa: PLC0415, F401

    from tests.helpers import (  # noqa: PLC0415
        advance_time,
        cleanup_timers,
        assert_alarm_state,
        setup_house_modes_entry,
        patch_house_modes_integration_dependencies,
    )
    from tests.factories import AreaFactory, SensorFactory  # noqa: PLC0415

    alarm = "alarm_control_panel.test_area_1"
    door = "binary_sensor.garage_door"
    area = AreaFactory.create_area(
        area_id="area_1", modes=["armed_away"], armed_away_exit_time=0, armed_away_entry_time=30,
        armed_away_enabled=True,
    )
    sensor = SensorFactory.create_door_sensor(entity_id=door, use_exit_delay=False, modes=["armed_away"])
    sensor["entry_delay_modes"] = {"armed_away": 5, "armed_home": 120}
    storage, entry = setup_house_modes_entry(hass, areas=[area], sensors=[sensor], entry_id="per_mode_delay")
    with patch_house_modes_integration_dependencies(storage):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        hass.states.async_set(door, "off")
        await hass.services.async_call("house_modes", "arm", {"entity_id": alarm, "code": "1234"}, blocking=True)
        await hass.async_block_till_done()
        assert_alarm_state(hass, alarm, "armed_away")
        hass.states.async_set(door, "on")
        await hass.async_block_till_done()
        await hass.async_block_till_done()
        assert hass.states.get(alarm).state == "pending"
        await advance_time(hass, 6)
        assert_alarm_state(hass, alarm, "triggered")
        await cleanup_timers(hass)
