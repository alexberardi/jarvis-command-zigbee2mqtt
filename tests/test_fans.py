"""A light + fan canopy module splits into two Jarvis devices; a fan-only switch is a fan."""

import asyncio

from jarvis_command_sdk import DiscoveredDevice

from device_families.zigbee2mqtt import protocol as proto
from zigbee2mqtt_shared.service import (
    Zigbee2MqttService,
    classify_device,
    device_parts,
    domain_for_entity,
    entity_id_for,
    extract_state,
    ieee_from_entity_id,
    sub_from_entity_id,
)

FAN = {"type": "fan", "features": [
    {"property": "fan_state", "type": "binary"},
    {"property": "fan_mode", "type": "enum", "values": ["off", "low", "smart", "medium", "high", "on"]},
]}
CANOPY = {"ieee_address": "0x00000000000000aa", "friendly_name": "Bedroom", "type": "Router", "supported": True,
          "definition": {"vendor": "Inovelli", "model": "VZM36", "exposes": [
              {"type": "light", "features": [{"property": "state"}, {"property": "brightness", "value_max": 254}]},
              FAN]}}
SWITCH = {"ieee_address": "0x00000000000000bb", "friendly_name": "Bedroom Switch", "type": "Router",
          "supported": True, "definition": {"vendor": "Inovelli", "model": "VZM35-SN", "exposes": [FAN]}}


def test_parts():
    assert device_parts(CANOPY) == [("light", None), ("fan", "fan")]
    assert device_parts(SWITCH) == [("fan", None)]
    assert classify_device(CANOPY) == "light"


def test_entity_ids_round_trip():
    fan_id = entity_id_for("0x00000000000000AA", "fan")
    assert fan_id == "zigbee_00000000000000aa_fan"
    assert ieee_from_entity_id("fan." + fan_id) == "0x00000000000000aa"
    assert sub_from_entity_id(fan_id) == "fan"
    assert sub_from_entity_id("zigbee_00000000000000aa") is None
    assert ieee_from_entity_id("zigbee_00000000000000aa") == "0x00000000000000aa"
    assert domain_for_entity(CANOPY, fan_id) == "fan"
    assert domain_for_entity(CANOPY, "light.zigbee_00000000000000aa") == "light"


def test_fan_actions():
    assert proto._resolve_action("fan", "turn_on", {}, CANOPY) == ({"fan_state": "ON"}, None)
    assert proto._resolve_action("fan", "turn_off", {}, CANOPY) == ({"fan_state": "OFF"}, None)
    assert proto._resolve_action("fan", "set_mode", {"value": "High"}, CANOPY) == ({"fan_mode": "high"}, None)
    payload, err = proto._resolve_action("fan", "set_mode", {"value": "turbo"}, CANOPY)
    assert payload is None and "not supported" in err


def test_fan_state():
    raw = {"fan_state": "ON", "fan_mode": "medium", "state": "OFF", "brightness": 127}
    assert extract_state(CANOPY, "fan", raw, True) == {
        "state": "on", "mode": "medium", "modes": ["low", "medium", "high", "smart"]}
    assert extract_state(CANOPY, "light", raw, True)["state"] == "off"


def _seed(devices, states):
    svc = Zigbee2MqttService()
    svc._apply_dump(devices, states, {})
    return svc


def test_discover_and_control_split_device(monkeypatch):
    svc = _seed([CANOPY, SWITCH], {})

    async def no_refresh(self, max_age_seconds=0):
        return None

    sent = []

    async def publish(self, name, payload):
        sent.append((name, payload))
        return True, None

    monkeypatch.setattr(Zigbee2MqttService, "refresh_if_stale", no_refresh)
    monkeypatch.setattr(Zigbee2MqttService, "publish_set", publish)

    p = proto.Zigbee2MqttProtocol()
    found = {d.entity_id: d for d in asyncio.run(p.discover())}
    assert {(d.name, d.domain) for d in found.values()} == {
        ("Bedroom Light", "light"), ("Bedroom Fan", "fan"), ("Bedroom Switch", "fan")}

    # The sidecar rebuilds the device from stored fields only (no extra).
    fan = DiscoveredDevice(entity_id="zigbee_00000000000000aa_fan", name="Bedroom Fan", domain="fan",
                           protocol="zigbee2mqtt", manufacturer="", model="")
    light = DiscoveredDevice(entity_id="zigbee_00000000000000aa", name="Bedroom Light", domain="light",
                             protocol="zigbee2mqtt", manufacturer="", model="")
    assert asyncio.run(p.control(fan, "turn_on")).success
    assert asyncio.run(p.control(light, "set_brightness", {"brightness": 50})).success
    assert sent == [("Bedroom", {"fan_state": "ON"}), ("Bedroom", {"state": "ON", "brightness": 127})]

    svc._states["Bedroom"] = {"fan_state": "ON", "fan_mode": "high", "state": "OFF"}
    assert asyncio.run(p.get_state(fan))["state"] == "on"
    assert asyncio.run(p.get_state(light))["state"] == "off"
    names = {d["name"]: d["state"] for d in svc.get_context_data()["devices"]}
    assert names["Bedroom Fan"] == "on (high)"
