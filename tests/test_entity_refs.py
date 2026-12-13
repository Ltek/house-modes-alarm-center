"""Entity renames are followed everywhere; missing entities are reported (2026-12-13)."""

from typing import Any

import pytest
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from tests.helpers import advance_time
from tests.ext_helpers import load_fixture_envelope, setup_real_house_modes
from custom_components.house_modes.entity_refs import entity_ids
from custom_components.house_modes.house_checks import collect

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

OLD = "binary_sensor.gf_window_1"
NEW = "binary_sensor.kitchen_window_1"


async def _setup(hass, hass_storage, tmp_path):
    env = load_fixture_envelope()
    await setup_real_house_modes(hass, hass_storage, tmp_path, env)
    ext = hass.data["house_modes_ext"]
    # the window is also in a House Mode's readiness list (ext settings)
    house = dict(ext.house.settings)
    await ext.house.async_save_settings({"enabled": True, "modes": [
        {"id": "night", "name": "Night", "targets": {"1700000001": "armed_night"},
         "readiness": {"entities": [OLD], "action": "block"}},
    ], **{k: v for k, v in house.items() if k in ("input_select",)}})
    await hass.async_block_till_done()
    return ext


async def test_rename_is_followed_everywhere(hass: Any, hass_storage: Any, tmp_path: Any) -> None:
    """Renaming a zone's entity ID moves the zone (settings kept) and every other reference, after one backup."""
    ext = await _setup(hass, hass_storage, tmp_path)
    before = ext.store.async_get_sensors()[OLD]
    entry = MockConfigEntry(domain="test")
    entry.add_to_hass(hass)
    reg = er.async_get(hass)
    hass.states.async_remove(OLD)  # the fixture's plain state would take the ID
    made = reg.async_get_or_create("binary_sensor", "test", "w1", suggested_object_id="gf_window_1", config_entry=entry)
    assert made.entity_id == OLD
    renamed = []
    hass.bus.async_listen("house_modes_entities_renamed", lambda e: renamed.append(e.data))
    reg.async_update_entity(OLD, new_entity_id=NEW)
    await hass.async_block_till_done()
    await advance_time(hass, 6)  # renames are applied together after a short pause
    await hass.async_block_till_done()
    ext = hass.data["house_modes_ext"]
    sensors = ext.store.async_get_sensors()
    assert OLD not in sensors and NEW in sensors
    assert {k: v for k, v in sensors[NEW].items() if k != "entity_id"} == {
        k: v for k, v in before.items() if k != "entity_id"}
    assert ext.house.settings["modes"][0]["readiness"]["entities"] == [NEW]
    assert renamed and renamed[0]["pairs"] == {OLD: NEW} and renamed[0]["places"] >= 2
    names = [b["name"] for b in (await ext.backups.async_list())]
    assert any("entity-renamed" in n for n in names), names


async def test_missing_entity_reported_with_suggestion(hass: Any, hass_storage: Any, tmp_path: Any) -> None:
    """A zone whose entity no longer exists is an error on the status strip, with the likely new entity."""
    await _setup(hass, hass_storage, tmp_path)
    hass.states.async_remove(OLD)
    hass.states.async_set("binary_sensor.gf_window_1_contact", "off")
    await hass.async_block_till_done()
    w = [x for x in collect(hass) if x["id"] == f"missing_entity:{OLD}"]
    assert w and w[0]["level"] == "error" and w[0]["suggestion"] == "binary_sensor.gf_window_1_contact", w


def test_entity_ids_skip_services() -> None:
    """Action names (script.turn_on, notify.x) are not entities."""
    found = entity_ids({"actions": [{"service": "script.turn_on", "entity_id": "script.x"}],
                        "notify_service": "notify.phone", "mirrors": {"binary_sensor.a": {}}})
    assert found == {"script.x", "binary_sensor.a"}
